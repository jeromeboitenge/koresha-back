"""Photo validation and storage (Cloudinary, or inline data URLs when not configured): profile photos
and photos attached to repair requests."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from fastapi import HTTPException, status

from app.core.config import get_settings

log = logging.getLogger("koresha.media")

_DATA_URL = re.compile(r"^data:(image/(?:jpeg|png|webp));base64,([A-Za-z0-9+/=\s]+)$")
# File signatures, so the declared type has to match the actual bytes.
_SIGNATURES = {
    "image/jpeg": lambda b: b[:3] == b"\xff\xd8\xff",
    "image/png": lambda b: b[:8] == b"\x89PNG\r\n\x1a\n",
    "image/webp": lambda b: b[:4] == b"RIFF" and b[8:12] == b"WEBP",
}


class MediaUploadError(RuntimeError):
    """The image host refused or could not be reached."""


@dataclass(frozen=True)
class Photo:
    mime: str
    data: bytes

    def as_data_url(self) -> str:
        return f"data:{self.mime};base64,{base64.b64encode(self.data).decode()}"


def parse_photo(data_url: str) -> Photo:
    """Decode and validate a `data:image/...;base64,...` upload."""
    settings = get_settings()
    match = _DATA_URL.match(data_url.strip())
    if not match:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Upload a JPEG, PNG or WebP image")
    mime, payload = match.groups()
    try:
        data = base64.b64decode(payload, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The image could not be read") from exc
    if not data or len(data) > settings.photo_max_bytes:
        limit_mb = settings.photo_max_bytes / 1_000_000
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, f"The photo must be smaller than {limit_mb:g} MB")
    if not _SIGNATURES[mime](data):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The file is not a valid image")
    return Photo(mime=mime, data=data)


def _cloudinary_credentials() -> tuple[str, str, str] | None:
    url = get_settings().cloudinary_url.strip()
    if not url:
        return None
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "cloudinary" or not (parsed.username and parsed.password and parsed.hostname):
        raise MediaUploadError("CLOUDINARY_URL must look like cloudinary://<api_key>:<api_secret>@<cloud_name>")
    return parsed.username, urllib.parse.unquote(parsed.password), parsed.hostname


def store_profile_photo(user_id: str, photo: Photo) -> str:
    """Store the photo and return the URL to save on the user. One image per user, overwritten on change."""
    # Serve a square, face-centred 400px version: small and consistent everywhere it appears.
    return _store(photo, "koresha/profiles", user_id, "c_fill,g_face,w_400,h_400,q_auto,f_auto")


def store_request_photo(request_id: str, photo_id: str, photo: Photo) -> str:
    """Store a photo of the device being repaired; served at most 1600px wide."""
    return _store(photo, f"koresha/requests/{request_id}", photo_id, "c_limit,w_1600,h_1600,q_auto,f_auto")


def store_review_photo(review_id: str, photo_id: str, photo: Photo) -> str:
    """Store a customer's photo of the repaired device, shown with their review."""
    return _store(photo, f"koresha/reviews/{review_id}", photo_id, "c_limit,w_1600,h_1600,q_auto,f_auto")


def _store(photo: Photo, folder: str, public_id: str, transformation: str) -> str:
    credentials = _cloudinary_credentials()
    if credentials is None:
        if get_settings().is_production:
            raise MediaUploadError("Photo storage is not configured")
        return photo.as_data_url()

    api_key, api_secret, cloud_name = credentials
    params = {
        "folder": folder,
        "public_id": public_id,
        "overwrite": "true",
        "invalidate": "true",
        "timestamp": str(int(time.time())),
    }
    # Signed upload: SHA-1 over the sorted parameters followed by the API secret.
    to_sign = "&".join(f"{key}={params[key]}" for key in sorted(params)) + api_secret
    body = {**params, "api_key": api_key, "signature": hashlib.sha1(to_sign.encode()).hexdigest(), "file": photo.as_data_url()}
    request = urllib.request.Request(
        f"https://api.cloudinary.com/v1_1/{cloud_name}/image/upload",
        data=urllib.parse.urlencode(body).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        log.error("Cloudinary rejected upload for %s/%s: %s %s", folder, public_id, exc.code, detail)
        raise MediaUploadError(f"Cloudinary answered {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        log.error("Cloudinary upload failed: %s", exc)
        raise MediaUploadError("Image host unreachable") from exc

    url = result.get("secure_url")
    if not url:
        raise MediaUploadError("Cloudinary did not return an image URL")
    return url.replace("/image/upload/", f"/image/upload/{transformation}/", 1)
