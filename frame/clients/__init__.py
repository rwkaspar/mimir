"""Photo source clients: Synology, Google Photos, Immich, iCloud, Nextcloud, Amazon Photos."""

from .synology import SynologyPhotosClient
from .google_photos import GooglePhotosClient
from .immich import ImmichClient
from .icloud import ICloudSharedAlbumClient
from .nextcloud import NextcloudClient
from .amazon_photos import AmazonPhotosClient

__all__ = [
    'SynologyPhotosClient',
    'GooglePhotosClient',
    'ImmichClient',
    'ICloudSharedAlbumClient',
    'NextcloudClient',
    'AmazonPhotosClient',
]
