#!/bin/bash
# Run the whole test suite the way CI does: unit tests, the static guards,
# the HTTP tests and the phone pages in a real (headless, mobile) browser.
#
#   scripts/test.sh              everything
#   scripts/test.sh tests/browser -k library     pytest arguments pass through
#   scripts/test.sh --frame frame@192.168.1.50   everything, then the frame
#                                                itself (scripts/frame_test.py
#                                                on the device, read-only)
#
# Screenshots of every page land in tests/browser/shots/ — look at them.
set -e
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FRAME=""
if [ "$1" = "--frame" ]; then
    FRAME="$2"
    shift 2
fi
IMAGE="${MIMIR_TEST_IMAGE:-mimir-test-full}"
if [ -z "$MIMIR_TEST_NO_BUILD" ]; then
    docker build -q -t "$IMAGE" -f "$REPO/tests/Dockerfile" "$REPO" >/dev/null
fi
[ $# -gt 0 ] || set -- tests
if [ -z "$FRAME" ]; then
    exec timeout -k 10 1200 docker run --rm --init --ipc=host -v "$REPO":/repo "$IMAGE" python -m pytest -q "$@"
fi
timeout -k 10 1200 docker run --rm --init --ipc=host -v "$REPO":/repo "$IMAGE" python -m pytest -q "$@"
echo
echo "== on the frame: $FRAME =="
# The frame tests the code it runs: deploy first, then this.
exec ssh -o ConnectTimeout=15 "$FRAME" \
    'python3 "${MIMIR_REPO:-$HOME/digital_photo_frame}/scripts/frame_test.py"'
