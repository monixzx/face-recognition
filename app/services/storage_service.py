"""Persistent student photograph storage abstraction (Local Disk for dev, Vercel Blob for serverless)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional, Tuple
from urllib.parse import urlparse

from flask import current_app

VERCEL_BLOB_API_BASE = "https://blob.vercel-storage.com"
BLOB_REF_PREFIX = "blob:"


def _is_allowed_blob_url(blob_url: str) -> bool:
    """Restrict proxy fetches/deletes strictly to HTTPS Vercel Blob storage hosts."""
    parsed = urlparse(blob_url)
    host = (parsed.hostname or "").lower()
    return (
        parsed.scheme == "https"
        and bool(host)
        and (host == "blob.vercel-storage.com" or host.endswith(".blob.vercel-storage.com"))
    )


def _get_blob_token() -> str:
    return (current_app.config.get("BLOB_READ_WRITE_TOKEN") or "").strip()


def is_object_storage_configured() -> bool:
    """Return True when persistent cloud object storage credentials are configured."""
    return bool(_get_blob_token())


def save_student_photo_bytes(jpeg_bytes: bytes, filename: str) -> Tuple[bool, str, Optional[str]]:
    """
    Persist optimized JPEG bytes for a student photograph.
    Uses Vercel Blob when BLOB_READ_WRITE_TOKEN is set; otherwise local UPLOAD_FOLDER in dev.
    Fails loudly on serverless platforms when no persistent object storage is configured.
    """
    token = _get_blob_token()
    if token:
        object_path = f"student-photos/{filename}"
        req = urllib.request.Request(
            f"{VERCEL_BLOB_API_BASE}/{object_path}",
            data=jpeg_bytes,
            method="PUT",
            headers={
                "Authorization": f"Bearer {token}",
                "x-api-version": "7",
                "x-content-type": "image/jpeg",
                "x-add-random-suffix": "0",
                "Content-Type": "image/jpeg",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            blob_url = (body.get("url") or "").strip()
            if not blob_url:
                return False, "Object storage returned an empty URL for the uploaded photograph.", None
            return True, "", f"{BLOB_REF_PREFIX}{blob_url}"
        except (urllib.error.HTTPError, urllib.error.URLError, ValueError, OSError) as exc:
            return False, f"Failed to upload photograph to object storage: {exc}", None

    if current_app.config.get("IS_VERCEL"):
        return (
            False,
            "Student photograph upload on Vercel requires persistent object storage. "
            "Configure BLOB_READ_WRITE_TOKEN in Vercel Environment Variables, or register without a photograph.",
            None,
        )

    upload_dir = Path(current_app.config["UPLOAD_FOLDER"]).resolve()
    upload_dir.mkdir(parents=True, exist_ok=True)
    target = (upload_dir / Path(filename).name).resolve()
    if target.parent != upload_dir:
        return False, "Invalid photograph filename.", None
    target.write_bytes(jpeg_bytes)
    return True, "", target.name


def read_student_photo(stored_ref: str) -> Optional[Tuple[bytes, str]]:
    """Load student photograph bytes for authorized staff proxy serving."""
    if not stored_ref:
        return None

    if stored_ref.startswith(BLOB_REF_PREFIX):
        blob_url = stored_ref[len(BLOB_REF_PREFIX):].strip()
        if not _is_allowed_blob_url(blob_url):
            return None
        headers = {}
        token = _get_blob_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(blob_url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                content_type = resp.headers.get("Content-Type", "image/jpeg")
                return resp.read(), content_type
        except (urllib.error.HTTPError, urllib.error.URLError, OSError):
            return None

    upload_dir = Path(current_app.config["UPLOAD_FOLDER"]).resolve()
    candidate = (upload_dir / Path(stored_ref).name).resolve()
    if candidate.parent != upload_dir or not candidate.is_file():
        return None
    return candidate.read_bytes(), "image/jpeg"


def delete_student_photo(stored_ref: Optional[str]) -> None:
    """Safely remove a stored student photograph from local disk or object storage."""
    if not stored_ref:
        return

    if stored_ref.startswith(BLOB_REF_PREFIX):
        token = _get_blob_token()
        blob_url = stored_ref[len(BLOB_REF_PREFIX):].strip()
        if not token or not _is_allowed_blob_url(blob_url):
            return
        payload = json.dumps({"urls": [blob_url]}).encode("utf-8")
        req = urllib.request.Request(
            f"{VERCEL_BLOB_API_BASE}/delete",
            data=payload,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "x-api-version": "7",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=10):
                pass
        except (urllib.error.HTTPError, urllib.error.URLError, OSError):
            pass
        return

    if current_app.config.get("IS_VERCEL"):
        return

    upload_dir = Path(current_app.config["UPLOAD_FOLDER"]).resolve()
    candidate = (upload_dir / Path(stored_ref).name).resolve()
    if candidate.parent == upload_dir:
        candidate.unlink(missing_ok=True)
