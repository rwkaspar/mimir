"""Video processing: transcode to H.264 at screen resolution with blur-fill."""

import os
import re
import json
import signal
import logging
import subprocess
import time
from pathlib import Path
from typing import Tuple, Optional

from frame.hardware import transcode_profile

logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS = {'.mp4', '.mov', '.m4v', '.webm', '.mkv', '.avi', '.wmv', '.3gp'}
VIDEO_MIME_PREFIXES = ('video/',)


def is_video_filename(filename: str) -> bool:
    return Path(filename).suffix.lower() in VIDEO_EXTENSIONS


def is_video_mime(mime: str) -> bool:
    return bool(mime) and mime.lower().startswith(VIDEO_MIME_PREFIXES)


# Where the phone recorded a clip. Android and ffmpeg write 'location';
# an iPhone often writes only the QuickTime key, which the conversion did
# not carry over, so its clips had no place.
LOCATION_TAGS = ('location', 'com.apple.quicktime.location.ISO6709')


def probe_video(path: Path) -> Optional[dict]:
    """Return {width, height, fps, duration, rotation, location} or None if
    not a video (location: the ISO 6709 string, '' when there is none).

    Uses -analyzeduration/-probesize limits so ffprobe doesn't scan the
    entire file on slow SD cards (Pi Zero often hits 30s timeout otherwise).
    """
    try:
        result = subprocess.run(
            ['ffprobe', '-v', 'error',
             '-analyzeduration', '2000000',  # 2 s
             '-probesize', '5000000',         # 5 MB
             '-print_format', 'json',
             '-show_streams', '-show_format', str(path)],
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode != 0:
            logger.warning(f"ffprobe failed for {path.name}: {result.stderr[:200]}")
            return None
        data = json.loads(result.stdout)
        v_stream = next((s for s in data.get('streams', [])
                         if s.get('codec_type') == 'video'), None)
        if not v_stream:
            return None
        width = int(v_stream.get('width', 0))
        height = int(v_stream.get('height', 0))
        duration = float(data.get('format', {}).get('duration', 0))
        fps = 30.0
        for key in ('avg_frame_rate', 'r_frame_rate'):
            try:
                num, den = (v_stream.get(key) or '0/0').split('/')
                if float(den) > 0 and 1 <= float(num) / float(den) <= 240:
                    fps = float(num) / float(den)
                    break
            except ValueError:
                pass

        rotation = 0
        for tag_src in (v_stream.get('tags', {}), v_stream.get('side_data_list', [{}])[0]):
            r = tag_src.get('rotate') or tag_src.get('rotation')
            if r is not None:
                try:
                    rotation = int(float(r)) % 360
                    break
                except (ValueError, TypeError):
                    pass

        tags = {str(k).lower(): v for k, v in
                (data.get('format', {}).get('tags') or {}).items()}
        location = next((str(tags[k.lower()]).strip() for k in LOCATION_TAGS
                         if tags.get(k.lower())), '')

        return {'width': width, 'height': height, 'fps': fps,
                'duration': duration, 'rotation': rotation,
                'location': location}
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as e:
        logger.warning(f"ffprobe error for {path.name}: {e}")
        return None


# Colour tags every converted clip gets. The Pi's hardware decoder turns a
# stream down ("not-linked", 22 Dec 2026: 3 of 4 clips on a frame) when the
# container says BT.2020/HLG (HDR phone clips), full range or a BT.601 matrix
# with BT.470BG primaries — and the clips used to keep the phone's tags. Each
# refusal cost a failed start and a second black gap before the clip.
# The same on the pictures themselves, last in every filter graph. ffmpeg 7.1
# (Raspberry Pi OS trixie) takes primaries and transfer for the H.264 stream
# from the decoded frames, not from -color_primaries/-color_trc: a 2023
# Android clip (BT.470BG, BT.601) came out BT.709 in the container but 5/6 in
# the stream, and the Pi decoder refused it ("not-linked") on 19 of 26 plays
# (25 Dec 2026). Matrix and range need no relabel: 7.1 converts them in the
# scaler to what -colorspace/-color_range ask for.
COLOUR_TAIL = ',setparams=color_primaries=bt709:color_trc=bt709'
STD_COLOUR_ARGS = ['-color_range', 'tv', '-colorspace', 'bt709',
                   '-color_primaries', 'bt709', '-color_trc', 'bt709']
_COLOUR_OK = {
    'color_range': {'tv', 'unknown'},
    'color_space': {'bt709', 'unknown'},
    'color_primaries': {'bt709', 'unknown'},
    'color_transfer': {'bt709', 'unknown'},
}


def colour_tags(path: Path) -> Optional[dict]:
    """The first video stream's colour tags (missing ones as 'unknown'),
    None if the file cannot be read."""
    try:
        res = subprocess.run(
            ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
             '-show_entries', 'stream=' + ','.join(_COLOUR_OK),
             '-print_format', 'json', str(path)],
            capture_output=True, text=True, timeout=60)
        if res.returncode != 0:
            return None
        streams = json.loads(res.stdout).get('streams') or []
    except (subprocess.TimeoutExpired, ValueError, OSError):
        return None
    if not streams:
        return None
    return {k: str(streams[0].get(k) or 'unknown') for k in _COLOUR_OK}


def colour_ok(tags: dict) -> bool:
    return all(tags.get(k, 'unknown') in ok for k, ok in _COLOUR_OK.items())


def retag_clip(path: Path) -> Optional[bool]:
    """Give a converted clip the standard colour tags, in the stream and in
    the container (GStreamer reads the container's), without converting the
    pictures again. True: retagged, False: its tags were fine, None: could
    not be read or written."""
    tags = colour_tags(path)
    if tags is None:
        return None
    if colour_ok(tags):
        return False
    part = path.with_name(path.name + '.part')
    st = path.stat()
    try:
        res = subprocess.run(
            ['ffmpeg', '-y', '-loglevel', 'error', '-i', str(path),
             '-map', '0', '-c', 'copy',
             '-bsf:v', 'h264_metadata=colour_primaries=1:transfer_characteristics=1:'
                       'matrix_coefficients=1:video_full_range_flag=0',
             *STD_COLOUR_ARGS,
             '-movflags', '+faststart', '-f', 'mp4', str(part)],
            capture_output=True, text=True, timeout=300)
        if res.returncode != 0 or not part.exists() or part.stat().st_size < 10 * 1024:
            logger.warning(f"Could not retag {path.name}: {res.stderr[:200]}")
            part.unlink(missing_ok=True)
            return None
        os.replace(part, path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))   # see trim_clip
        return True
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning(f"Could not retag {path.name}: {e}")
        part.unlink(missing_ok=True)
        return None


def work_seconds(probe: dict, max_duration: float) -> int:
    """How long one ffmpeg pass over this clip may take before it counts as
    stuck. Measured on a Pi Zero 2 W: a 4K HEVC phone clip decodes at about
    1.6-1.8 pictures a second (all four cores), so a minute of 4K at 60 fps
    is half an hour or more; Full HD and smaller go several times faster."""
    from frame.hardware import is_low_memory
    dur = min(probe.get('duration') or 60, max_duration)
    frames = dur * max(probe.get('fps') or 30, 1)
    big = max(probe.get('width', 0), probe.get('height', 0)) > 1920
    if is_low_memory():
        per_frame = 1.0 if big else 0.3
    else:
        per_frame = 0.15 if big else 0.05
    return int(frames * per_frame) + 600


def _build_filter(src_w: int, src_h: int, tgt_w: int, tgt_h: int,
                  blur_radius: int, blur_fill: bool = True,
                  post_rotate: bool = False) -> str:
    """Build ffmpeg filter graph: same orientation = scale+crop, cross = blur-fill.

    To keep memory low on Pi Zero, we ALWAYS scale source to the target
    bounding box first (limits decoded YUV frame size). For cross-orientation
    we then split that smaller frame.

    blur_radius is the PIL Gaussian radius from photo config; map to ffmpeg
    boxblur luma_radius (rough ratio).

    tgt_w/tgt_h are the LOGICAL compose dimensions. For a vertical (portrait)
    mount that is portrait (e.g. 1200x1920); the Pi's vc4 can't rotate the
    framebuffer or a live kmssink stream, and the Zero can't software-rotate
    1080p30 in realtime — so when post_rotate is set we bake a 90° CCW
    transpose into the LAST step of every branch. The file then comes out at
    the physical landscape panel size (1920x1200) and plays upright on the
    panel that is physically turned 90°. This mirrors the photo path in
    slideshow._render_photo (transpose=2) exactly, so photos and videos share
    one rotation convention.
    """
    src_landscape = src_w >= src_h
    tgt_landscape = tgt_w >= tgt_h
    box_r = max(5, blur_radius // 2)
    # transpose=2 = 90° counter-clockwise, same as the photo compositor.
    rot = ",transpose=2" if post_rotate else ""
    tail = ",setsar=1" + COLOUR_TAIL

    # setsar=1 on every branch (kept LAST, after any transpose): a non-1:1
    # output SAR makes the Pi kmssink scanout show a band of green garbage along
    # the bottom edge (an inherited odd SAR from the source, or introduced by
    # scaling). Forcing square pixels keeps the HW-decoded frame clean on the
    # native player.
    if src_landscape == tgt_landscape:
        # Same orientation: scale to cover, center-crop
        return (f"scale={tgt_w}:{tgt_h}:force_original_aspect_ratio=increase,"
                f"crop={tgt_w}:{tgt_h}{rot}{tail}")

    if not blur_fill:
        # Letterbox fallback: scale to fit, pad with black. Lowest memory.
        return (f"scale={tgt_w}:{tgt_h}:force_original_aspect_ratio=decrease,"
                f"pad={tgt_w}:{tgt_h}:(ow-iw)/2:(oh-ih)/2:color=black{rot}{tail}")

    # Cross orientation blur-fill: scale source down FIRST so split copies
    # work on a small frame, then build the blur background + overlay.
    return (
        f"[0:v]scale={tgt_w}:{tgt_h}:force_original_aspect_ratio=decrease,split=2[bg][fg];"
        f"[bg]scale={tgt_w}:{tgt_h}:force_original_aspect_ratio=increase,"
        f"crop={tgt_w}:{tgt_h},boxblur={box_r}:1,eq=brightness=-0.2[bg2];"
        f"[bg2][fg]overlay=(W-w)/2:(H-h)/2{rot}{tail}"
    )


def _effective_dimensions(probe: dict) -> Tuple[int, int]:
    """Return (width, height) accounting for rotation metadata."""
    w = probe['width']
    h = probe['height']
    if probe.get('rotation', 0) in (90, 270):
        return h, w
    return w, h


def transcode_video(source_path: Path, output_dir: Path,
                    item_id: str, filename: str,
                    h_size: Tuple[int, int], v_size: Tuple[int, int],
                    blur_radius: int,
                    orientations: Tuple[str, ...] = ('horizontal', 'vertical'),
                    max_duration: int = 60,
                    max_filesize_mb: int = 4096,
                    full_power: bool = False,
                    ) -> Optional[Tuple[Optional[str], Optional[str]]]:
    """Transcode a video to H.264 .mp4 at the requested orientations.

    Returns (h_filename, v_filename) on success — either may be None if that
    orientation was not requested.  Returns None on failure or if rejected
    by size/duration limits.
    """
    if not source_path.exists():
        logger.error(f"Video source missing: {source_path}")
        return None

    size_mb = source_path.stat().st_size / (1024 * 1024)
    if size_mb > max_filesize_mb:
        logger.info(f"Skipping video {filename}: {size_mb:.1f}MB > {max_filesize_mb}MB")
        return None

    probe = probe_video(source_path)
    if not probe:
        logger.warning(f"Could not probe {filename}, skipping")
        return None

    # A longer clip is not left out but cut: its first max_duration seconds
    # are shown (a holiday clip of five minutes is still worth a minute on
    # the frame), and only that part is converted.
    cut = max_duration if probe['duration'] > max_duration else None
    if cut:
        logger.info(f"Video {filename}: {probe['duration']:.0f}s, "
                    f"showing the first {max_duration}s")
    work_s = work_seconds(probe, max_duration)

    src_w, src_h = _effective_dimensions(probe)
    if src_w == 0 or src_h == 0:
        logger.warning(f"Invalid video dimensions for {filename}, skipping")
        return None

    stem = Path(filename).stem
    out_name = f"{item_id}_{stem}.mp4"
    h_fn = v_fn = None
    # Adapt to the host board. On a RAM-constrained Pi Zero this stays at one
    # thread (libx264 buffers extra frames per thread) with a pre-scale pass
    # and conservative caps; on a Pi 4/5 it uses all cores, one pass and
    # higher quality. See frame/hardware.py.
    hw = transcode_profile(full_power)
    threads = str(hw['threads'])
    logger.info(f"Transcode profile: {hw['mem_mb']}MB RAM, {hw['cores']} cores, "
                f"full_power={full_power} -> threads={threads}, crf={hw['crf']}, "
                f"pre_scale={hw['pre_scale']}")

    # PASS 1: if source is large (4K HEVC, etc.), pre-scale to 1080p H.264
    # FIRST. Without this, the filter_complex blur-fill pass has to allocate
    # huge YUV decode buffers AND duplicate them via split= — hits OOM on
    # the Pi. The intermediate is small (~5MB), the second pass operates on
    # cheap H.264 frames.
    # Pre-scale target = the display's own resolution (largest output
    # dimension across the requested orientations, e.g. 1920 for a 1920x1200
    # screen), not a fixed 1080 — otherwise a >1080 source was needlessly
    # downscaled and then upscaled back up to fill the panel, losing detail.
    # Capped by the board's max_pre_scale so a weak board isn't overwhelmed by
    # an unusually large panel.
    screen_target = max(h_size[0], h_size[1], v_size[0], v_size[1])
    PRE_SCALE_TARGET = min(screen_target, hw['max_pre_scale'])
    if hw['pre_scale'] and max(src_w, src_h) > PRE_SCALE_TARGET:
        intermediate = source_path.parent / f"_scaled_{item_id}.mp4"
        # Fit within a TARGET×TARGET box (down-scale only, aspect preserved,
        # even dimensions for yuv420p).
        scale_filter = (f"scale={PRE_SCALE_TARGET}:{PRE_SCALE_TARGET}:"
                        f"force_original_aspect_ratio=decrease:force_divisible_by=2")
        cmd_pre = [
            'ffmpeg', '-y', '-loglevel', 'error',
            '-thread_type', hw['thread_type'], '-threads', threads,
            '-i', str(source_path),
            '-vf', scale_filter,
            # NOT 'ultrafast': this intermediate is the SOURCE for the final
            # encode, and ultrafast disables the in-loop deblocking filter, so
            # it bakes macroblock softening/smear into every later pass (the
            # visible "washed-out" look on portrait 4K phone clips that hit this
            # pre-scale path). The crf is near lossless, so the final encode
            # starts from what the phone recorded, only smaller.
            # 'zerolatency' = no lookahead, no B-frames, sliced threads: the
            # encoder then holds hardly a picture of its own, and the 4K
            # decoder gets the memory (measured 290 MB in all for a 4K HEVC
            # 10-bit clip, against 400 MB with the lookahead).
            # The frame rate is capped here already: a 60 fps phone clip
            # made a near-lossless 60 fps intermediate, twice the card space
            # and twice the pictures the final pass has to read.
            '-r', str(hw['fps_cap']),
            '-c:v', 'libx264', '-preset', 'superfast', '-tune', 'zerolatency',
            '-crf', '12',
            '-pix_fmt', 'yuv420p',
            '-x264-params', f'threads={threads}',
            *(['-t', str(cut)] if cut else []),
            '-an',
            str(intermediate),
        ]
        try:
            pre_timeout = work_s
            res = subprocess.run(cmd_pre, capture_output=True, text=True,
                                 timeout=pre_timeout)
            if res.returncode != 0:
                # Not the original instead: this pass is the leanest way to
                # read it, a pass straight from the original only ran the
                # board out of memory a second time.
                logger.warning(f"Pre-scale failed for {filename}: "
                               f"{res.stderr[:200] or 'killed (memory?)'}")
                intermediate.unlink(missing_ok=True)
                return None
            else:
                logger.info(f"Pre-scaled {filename} to {PRE_SCALE_TARGET}px intermediate")
                source_path = intermediate
                # Re-probe to update dimensions
                probe2 = probe_video(source_path)
                if probe2:
                    src_w, src_h = _effective_dimensions(probe2)
        except subprocess.TimeoutExpired:
            logger.warning(f"Pre-scale timeout for {filename}")
            intermediate.unlink(missing_ok=True)
            return None

    location = probe.get('location') or ''

    def _run(filter_str: str, complex_filter: bool, threads: str = threads) -> tuple:
        """Run ffmpeg with the given filter. Returns (returncode, stderr);
        returncode None when the pass ran out of time, negative when a signal
        ended it."""
        cmd = [
            'ffmpeg', '-y', '-loglevel', 'error',
            '-thread_type', hw['thread_type'], '-threads', threads,
            '-i', str(source_path),
        ]
        if complex_filter:
            cmd += ['-filter_complex', filter_str]
        else:
            cmd += ['-vf', filter_str]
        cmd += [
            # Cap framerate so playback stays smooth on the target board
            # (30 on a Pi Zero, 60 on a Pi 4/5).
            '-r', str(hw['fps_cap']),
            '-c:v', 'libx264',
            '-profile:v', 'baseline',
            '-level', hw['level'],
            '-pix_fmt', 'yuv420p',
            *STD_COLOUR_ARGS,
            '-preset', hw['preset'],
            '-crf', str(hw['crf']),
            '-maxrate', f"{hw['maxrate_k']}k",
            '-bufsize', f"{hw['bufsize_k']}k",
            '-x264-params', f'threads={threads}' + (
                ':sliced-threads=1:rc-lookahead=10' if hw['x264_lean'] else ''),
            # Fragmented MP4: each fragment is self-contained, so a partial
            # file from a SIGKILLed ffmpeg is still playable up to the last
            # complete fragment. Faststart would require a final rewrite that
            # never happens on timeout-kill.
            '-movflags', 'frag_keyframe+empty_moov+default_base_moof',
            *(['-t', str(cut)] if cut else []),
            # Where the clip was taken, as 'location' (what the slideshow
            # reads), also when the phone wrote only Apple's own key.
            *(['-metadata', f'location={location}'] if location else []),
            '-an',
            '-f', 'mp4',
            str(part),
        ]
        try:
            # HEVC software decode + libx264 on Pi Zero can run at 0.1-0.2× realtime
            # for 4K source. Be generous to avoid SIGKILL truncating output.
            timeout = work_s
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout,
            )
            return result.returncode, result.stderr or ''
        except subprocess.TimeoutExpired:
            return None, 'TIMEOUT'

    for orient in orientations:
        tgt_w, tgt_h = h_size if orient == 'horizontal' else v_size
        # Cap output resolution to the board's ceiling (panel-native 1920 on a
        # Pi Zero now that the native player decodes full-res cleanly; smaller
        # only if a weaker board ever needs it). Scale down proportionally,
        # keeping even dimensions for H.264.
        cap = hw.get('max_output')
        if cap and max(tgt_w, tgt_h) > cap:
            scale = cap / float(max(tgt_w, tgt_h))
            tgt_w = max(2, (int(tgt_w * scale) // 2) * 2)
            tgt_h = max(2, (int(tgt_h * scale) // 2) * 2)
        out_path = output_dir / orient / out_name
        # Written beside the clip and put in its place only when complete:
        # the slideshow never meets half a file, and a clip being replaced
        # by a better conversion stays playable until then.
        part = out_path.with_name(out_path.name + '.part')

        src_landscape = src_w >= src_h
        tgt_landscape = tgt_w >= tgt_h
        is_cross = (src_landscape != tgt_landscape)
        # Vertical (portrait) mount: compose in logical portrait (tgt_w/tgt_h
        # are already portrait here) then bake a 90° CCW transpose so the file
        # comes out landscape and plays upright on the physically-turned panel.
        # Matches slideshow._render_photo. See _build_filter.
        post_rotate = (orient == 'vertical')

        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)

            # Try blur-fill (cross-orient) or scale+crop (same-orient)
            vf = _build_filter(src_w, src_h, tgt_w, tgt_h, blur_radius,
                               blur_fill=True, post_rotate=post_rotate)
            rc, err = _run(vf, complex_filter=is_cross)

            # Which failures get another pass. Waking the frame used to kill
            # ffmpeg (SIGKILL), and this loop then ran the clip again with one
            # thread and again as letterbox, with the slideshow back on the
            # screen. Now:
            # - out of time (None): no other pass; one thread is slower and
            #   a letterbox decodes the same pictures.
            # - ended by a signal other than SIGKILL (someone stopping us):
            #   no other pass.
            # - SIGKILL is also what the kernel's out-of-memory killer sends:
            #   the letterbox, which needs the least memory, gets one try.
            #   (A wake now ends the whole conversion, see
            #   transcode_video_in_subprocess, so no pass follows it.)
            # - ffmpeg gave up by itself (rc > 0, e.g. "Cannot allocate
            #   memory"): one thread first, then the letterbox.
            if rc is not None and rc > 0 and is_cross and threads != '1':
                part.unlink(missing_ok=True)
                logger.warning(f"Blur-fill failed for {filename} ({orient}); "
                               f"retrying with one thread. err={err[:200]}")
                rc, err = _run(vf, complex_filter=is_cross, threads='1')

            if is_cross and rc is not None and (rc > 0 or rc == -signal.SIGKILL):
                part.unlink(missing_ok=True)
                logger.warning(f"Blur-fill failed for {filename} ({orient}, "
                               f"rc={rc}); retrying with letterbox. err={err[:200]}")
                vf_lb = _build_filter(src_w, src_h, tgt_w, tgt_h, blur_radius,
                                      blur_fill=False, post_rotate=post_rotate)
                rc, err = _run(vf_lb, complex_filter=False)

            if rc != 0:
                logger.error(f"ffmpeg failed for {filename} ({orient}): {err[:300]}")
                part.unlink(missing_ok=True)
                return None

            # Validate output: a killed/stalled ffmpeg can exit 0 yet leave a
            # tiny header-only file (e.g. 28 bytes) that plays as a black frame.
            # Reject anything implausibly small for a transcoded clip.
            MIN_VIDEO_BYTES = 10 * 1024
            actual = part.stat().st_size if part.exists() else 0
            if actual < MIN_VIDEO_BYTES:
                logger.error(f"Transcode output too small for {filename} "
                             f"({orient}): {actual} bytes — discarding")
                part.unlink(missing_ok=True)
                return None

            os.replace(part, out_path)

            if orient == 'horizontal':
                h_fn = out_name
            else:
                v_fn = out_name
            logger.debug(f"Transcoded {filename} -> {out_name} ({orient})")
        except OSError as e:
            logger.error(f"ffmpeg error for {filename}: {e}")
            part.unlink(missing_ok=True)
            return None

    # Clean up the pre-scaled intermediate if we created one
    if source_path.name.startswith('_scaled_'):
        source_path.unlink(missing_ok=True)

    return (h_fn, v_fn)


def trim_clip(path: Path, max_duration: float) -> Optional[int]:
    """Cut a converted clip that runs longer than `max_duration` down to its
    first `max_duration` seconds, without converting it again (the pictures
    are copied, which takes a second even on a Pi Zero). Clips from before
    the one-minute cut came in whole and took the card's room.

    Returns the bytes freed, 0 when the clip is short enough, None when it
    could not be read or cut."""
    probe = probe_video(path)
    if not probe:
        return None
    if probe['duration'] <= max_duration + 1:
        return 0
    part = path.with_name(path.name + '.part')
    st = path.stat()
    before = st.st_size
    try:
        res = subprocess.run(
            ['ffmpeg', '-y', '-loglevel', 'error', '-i', str(path),
             '-map', '0', '-c', 'copy', '-t', str(max_duration),
             '-movflags', '+faststart', '-f', 'mp4', str(part)],
            capture_output=True, text=True, timeout=300)
        if res.returncode != 0 or not part.exists() or part.stat().st_size < 10 * 1024:
            logger.warning(f"Could not cut {path.name}: {res.stderr[:200]}")
            part.unlink(missing_ok=True)
            return None
        after = part.stat().st_size
        os.replace(part, path)
        # The cut clip keeps the time it was written: the nightly redo tells
        # the album server's 720p clips (written 8-13 Dec) by that time, and
        # a clip cut on the 14th looked like one of them and was fetched
        # again whole.
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        return before - after
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning(f"Could not cut {path.name}: {e}")
        part.unlink(missing_ok=True)
        return None


def _transcode_worker(source_path, output_dir, item_id, filename,
                      h_size, v_size, blur_radius, orientations,
                      max_duration, max_filesize_mb, result_file,
                      full_power=False):
    """Subprocess target: transcode one video, write result to a temp file."""
    # A process group of its own, with the ffmpeg it starts: the parent ends
    # the group when the time is up or the frame wakes. Killing only this
    # process left ffmpeg running, converting for nobody.
    try:
        os.setsid()
    except OSError:
        pass
    try:
        with open('/proc/self/oom_score_adj', 'w') as f:
            f.write('800')
    except OSError:
        pass
    # With the display up (inline fallback) run at low CPU priority so
    # Chromium stays responsive; child ffmpeg inherits the niceness. During
    # sleep (full_power) the display is off, so encode at full speed.
    if not full_power:
        try:
            os.nice(15)
        except OSError:
            pass
    result = transcode_video(
        Path(source_path), Path(output_dir), item_id, filename,
        h_size, v_size, blur_radius,
        orientations=orientations,
        max_duration=max_duration, max_filesize_mb=max_filesize_mb,
        full_power=full_power,
    )
    with open(result_file, 'w') as f:
        json.dump(result, f)


SUBPROCESS_SLACK_S = 420


def _kill_group(p):
    """End the child and every ffmpeg it started."""
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        p.kill()
    except Exception:
        pass
    p.join()


def transcode_video_in_subprocess(source_path, output_dir, item_id, filename,
                                  h_size, v_size, blur_radius,
                                  orientations,
                                  max_duration=60, max_filesize_mb=4096,
                                  full_power=False, stop_event=None,
                                  ):
    """Run transcode_video in a child process for memory cleanup.

    Timeout: see work_seconds (a Pi Zero needs minutes per minute of 4K).
    stop_event: when it is set (the frame wakes, the sync is stopped) the
    conversion ends within a second, ffmpeg included, and None is returned.
    """
    import multiprocessing
    # Probe in parent first to set timeout (cheap, ~1s)
    probe = probe_video(Path(source_path))
    # The child's worst case: the pre-scale pass once, then per orientation
    # up to three final passes (blur-fill, one thread, letterbox), each
    # bounded by work_seconds; plus its two probes (60 s each) and slack.
    work = work_seconds(probe or {'duration': 60}, max_duration)
    timeout = work * (1 + 3 * len(orientations)) + SUBPROCESS_SLACK_S

    result_file = Path('/tmp') / f'frame_vproc_{os.getpid()}_{item_id}.json'
    try:
        p = multiprocessing.Process(
            target=_transcode_worker,
            args=(str(source_path), str(output_dir), item_id, filename,
                  h_size, v_size, blur_radius, orientations,
                  max_duration, max_filesize_mb, str(result_file), full_power),
        )
        p.start()
        deadline = time.monotonic() + timeout
        while p.is_alive() and time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                _kill_group(p)
                logger.info(f"Video conversion of {filename} stopped")
                return None
            p.join(timeout=1)
        if p.is_alive():
            _kill_group(p)
            logger.error(f"Video transcoding timed out for {filename}")
            return None
        if p.exitcode != 0:
            # The child itself was killed (memory): its ffmpeg may live on.
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
            logger.error(f"Video transcoding failed for {filename} (exit {p.exitcode})")
            return None
        if result_file.exists():
            with open(result_file) as f:
                data = json.load(f)
            return tuple(data) if data else None
        return None
    except Exception as e:
        logger.error(f"Video subprocess error for {filename}: {e}")
        return None
    finally:
        result_file.unlink(missing_ok=True)


def file_location(path):
    """(lat, lon) a phone wrote into a clip, or None."""
    # 'location', or the key an iPhone writes (clips converted before the
    # conversion copied it over, or not converted at all).
    try:
        out = subprocess.run(
            ['ffprobe', '-v', 'error', '-show_entries',
             'format_tags=location,com.apple.quicktime.location.ISO6709',
             '-of', 'default=nw=1:nk=1', path],
            capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.match(r'\s*([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)', out or '')
    if not m:
        return None
    lat, lon = float(m.group(1)), float(m.group(2))
    if (lat, lon) == (0.0, 0.0) or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon
