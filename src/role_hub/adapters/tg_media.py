"""Stdlib-only Telegram multipart image upload helpers with path-escape guards (C08, C10)."""

from __future__ import annotations

import json
import mimetypes
import ssl
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from role_hub.core.media_cards import IMAGE_EXTS
from role_hub.core.parsers import redact_secrets

HttpPostRawFn = Callable[[str, bytes, str, float], dict[str, Any]]

_EXT_MIME: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def _sanitize_header_token(val: str) -> str:
    return val.replace("\r", "").replace("\n", "").replace("\\", "_").replace('"', "_")


def _sanitize_mime(val: str) -> str:
    cleaned = val.replace("\r", "").replace("\n", "").strip()
    if not cleaned or any(ord(ch) < 32 for ch in cleaned):
        return "application/octet-stream"
    return cleaned


def build_multipart_body(
    fields: dict[str, str],
    files: list[tuple[str, str, str, bytes]],
) -> tuple[bytes, str]:
    """Encode multipart/form-data payload using Python stdlib only."""
    boundary = f"----rolehub{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        safe_name = _sanitize_header_token(name)
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{safe_name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    for field_name, filename, mime_type, raw_bytes in files:
        safe_field = _sanitize_header_token(field_name)
        safe_fn = _sanitize_header_token(filename)
        safe_mime = _sanitize_mime(mime_type)
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{safe_field}"; filename="{safe_fn}"\r\n'
                f"Content-Type: {safe_mime}\r\n\r\n"
            ).encode("utf-8")
        )
        chunks.append(raw_bytes)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def validate_local_image(
    path: str | Path,
    allowed_root: str | Path,
    *,
    max_bytes: int = 10 * 1024 * 1024,
) -> tuple[Path, str, str, bytes]:
    """Validate an image sits strictly inside allowed_root and meets size/type rules."""
    root = Path(allowed_root).resolve()
    raw_path = Path(path)
    candidate = (raw_path if raw_path.is_absolute() else (root / raw_path)).resolve()
    if not candidate.is_relative_to(root):
        raise RuntimeError("image path escapes allowed workspace root")
    if not candidate.is_file():
        raise RuntimeError("image file does not exist")
    ext = candidate.suffix.lower()
    if ext not in IMAGE_EXTS:
        raise RuntimeError(f"unsupported image extension: {ext or 'none'}")
    with candidate.open("rb") as fh:
        raw_bytes = fh.read(max_bytes + 1)
    if len(raw_bytes) <= 0 or len(raw_bytes) > max_bytes:
        raise RuntimeError("image file size out of allowed bounds")
    mime = _EXT_MIME.get(ext) or mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
    return candidate, candidate.name, mime, raw_bytes


def default_http_post_raw(
    url: str,
    body: bytes,
    content_type: str,
    timeout: float,
    ssl_context: ssl.SSLContext | None = None,
) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": content_type},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout, context=ssl_context) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _post_multipart(
    api_base: str,
    token: str,
    method: str,
    fields: dict[str, str],
    files: list[tuple[str, str, str, bytes]],
    *,
    http_post_raw: HttpPostRawFn,
    secrets: tuple[str, ...],
    timeout: float = 30.0,
) -> dict[str, Any]:
    if not token:
        raise RuntimeError("telegram bot token is not configured")
    body, content_type = build_multipart_body(fields, files)
    url = f"{api_base.rstrip('/')}/bot{token}/{method}"
    try:
        resp = http_post_raw(url, body, content_type, timeout)
    except (OSError, urllib.error.URLError, ValueError) as exc:
        safe_msg = redact_secrets(str(exc), secrets)
        raise RuntimeError(f"telegram API {method} failed: {safe_msg}") from None
    if not isinstance(resp, dict) or not resp.get("ok"):
        desc = redact_secrets(
            str(resp.get("description", "unknown error")) if isinstance(resp, dict) else "invalid body",
            secrets,
        )
        raise RuntimeError(f"telegram API {method} rejected: {desc}")
    return resp


def send_photo_file(
    api_base: str,
    token: str,
    chat_id: int,
    photo_path: str | Path,
    allowed_root: str | Path,
    *,
    http_post_raw: HttpPostRawFn,
    secrets: tuple[str, ...],
    caption: str = "",
    parse_mode: str | None = None,
    thread_id: int | None = None,
    disable_notification: bool = True,
    max_bytes: int = 10 * 1024 * 1024,
) -> dict[str, Any]:
    _, filename, mime, raw_bytes = validate_local_image(photo_path, allowed_root, max_bytes=max_bytes)
    fields: dict[str, str] = {"chat_id": str(chat_id)}
    if thread_id is not None:
        fields["message_thread_id"] = str(thread_id)
    if disable_notification:
        fields["disable_notification"] = "true"
    if caption:
        fields["caption"] = redact_secrets(caption, secrets)[:1024]
    if parse_mode:
        fields["parse_mode"] = parse_mode
    resp = _post_multipart(
        api_base,
        token,
        "sendPhoto",
        fields,
        [("photo", filename, mime, raw_bytes)],
        http_post_raw=http_post_raw,
        secrets=secrets,
    )
    res = resp.get("result")
    return res if isinstance(res, dict) else {}


def send_media_group_files(
    api_base: str,
    token: str,
    chat_id: int,
    photo_paths: list[str | Path] | tuple[str | Path, ...],
    allowed_root: str | Path,
    *,
    http_post_raw: HttpPostRawFn,
    secrets: tuple[str, ...],
    caption: str = "",
    parse_mode: str | None = None,
    thread_id: int | None = None,
    disable_notification: bool = True,
    max_bytes: int = 10 * 1024 * 1024,
) -> list[dict[str, Any]]:
    if not (2 <= len(photo_paths) <= 10):
        raise RuntimeError("sendMediaGroup requires 2 to 10 images")
    media_items: list[dict[str, str]] = []
    files: list[tuple[str, str, str, bytes]] = []
    for idx, p in enumerate(photo_paths):
        _, filename, mime, raw_bytes = validate_local_image(p, allowed_root, max_bytes=max_bytes)
        attach_key = f"photo{idx}"
        item: dict[str, str] = {"type": "photo", "media": f"attach://{attach_key}"}
        if idx == 0 and caption:
            item["caption"] = redact_secrets(caption, secrets)[:1024]
            if parse_mode:
                item["parse_mode"] = parse_mode
        media_items.append(item)
        files.append((attach_key, filename, mime, raw_bytes))
    fields: dict[str, str] = {
        "chat_id": str(chat_id),
        "media": json.dumps(media_items, ensure_ascii=False),
    }
    if thread_id is not None:
        fields["message_thread_id"] = str(thread_id)
    if disable_notification:
        fields["disable_notification"] = "true"
    resp = _post_multipart(
        api_base,
        token,
        "sendMediaGroup",
        fields,
        files,
        http_post_raw=http_post_raw,
        secrets=secrets,
    )
    res = resp.get("result")
    return res if isinstance(res, list) else []
