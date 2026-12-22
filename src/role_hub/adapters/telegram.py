"""Telegram Bot API adapter: single-bot long polling + display-name prefix (C08, C12)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from role_hub.adapters import tg_media
from role_hub.core.models import ROLE_DISPLAY_NAMES
from role_hub.core.parsers import redact_secrets

HttpPostFn = Callable[[str, dict[str, Any], float], dict[str, Any]]
HttpGetFn = Callable[[str, float, int], bytes]
HttpPostRawFn = tg_media.HttpPostRawFn
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]")


def _build_ssl_context() -> ssl.SSLContext | None:
    """Use macOS system CA bundle when Python.org framework lacks a default cafile (TLS stays verified)."""
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        return None
    paths = ssl.get_default_verify_paths()
    if paths.cafile and Path(paths.cafile).is_file():
        return None
    for candidate in (paths.openssl_cafile, "/etc/ssl/cert.pem"):
        if candidate and Path(candidate).is_file():
            return ssl.create_default_context(cafile=candidate)
    return None


def _default_http_post(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_build_ssl_context()) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _default_http_get(url: str, timeout: float, max_bytes: int) -> bytes:
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout, context=_build_ssl_context()) as resp:
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("file exceeds max size")
            chunks.append(chunk)
        return b"".join(chunks)


class TelegramAdapter:
    """Thin Telegram Bot API wrapper with pluggable transport and strict secret redaction."""

    def __init__(
        self,
        bot_token: str,
        *,
        role_tokens: dict[str, str] | None = None,
        http_post: HttpPostFn | None = None,
        http_get: HttpGetFn | None = None,
        http_post_raw: HttpPostRawFn | None = None,
        api_base: str = "https://api.telegram.org",
    ) -> None:
        self._bot_token = bot_token
        self._role_tokens = dict(role_tokens or {})
        self._http_post = http_post or _default_http_post
        self._http_get = http_get or _default_http_get
        self._http_post_raw = http_post_raw or (
            lambda u, b, ct, to: tg_media.default_http_post_raw(u, b, ct, to, _build_ssl_context())
        )
        self._api_base = api_base.rstrip("/")

    def _secrets(self) -> tuple[str, ...]:
        return tuple(t for t in [self._bot_token, *self._role_tokens.values()] if t)

    def _call_api(
        self, method: str, payload: dict[str, Any], *, token: str | None = None, timeout: float = 30.0
    ) -> dict[str, Any]:
        use_token = token or self._bot_token
        if not use_token:
            raise RuntimeError("telegram bot token is not configured")
        url = f"{self._api_base}/bot{use_token}/{method}"
        try:
            body = self._http_post(url, payload, timeout)
        except (OSError, urllib.error.URLError, ValueError) as exc:
            safe_msg = redact_secrets(str(exc), self._secrets())
            raise RuntimeError(f"telegram API {method} failed: {safe_msg}") from None
        if not isinstance(body, dict) or not body.get("ok"):
            desc = redact_secrets(
                str(body.get("description", "unknown error")) if isinstance(body, dict) else "invalid body",
                self._secrets(),
            )
            raise RuntimeError(f"telegram API {method} rejected: {desc}")
        return body

    def format_role_message(self, role_id: str, text: str) -> str:
        """Prefix outbound text with the V1 single-bot role display name."""
        display = ROLE_DISPLAY_NAMES.get(role_id, role_id)
        safe_text = redact_secrets(text, self._secrets())
        return f"【{display}】{safe_text}"

    def get_me(self) -> dict[str, Any]:
        return self._call_api("getMe", {}, timeout=10.0).get("result", {})

    async def aget_me(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.get_me)

    def get_updates(
        self,
        *,
        offset: int = 0,
        timeout: int = 25,
        limit: int = 50,
        allowed_updates: tuple[str, ...] | list[str] = ("message", "callback_query"),
    ) -> list[dict[str, Any]]:
        payload = {"offset": offset, "timeout": timeout, "limit": limit, "allowed_updates": list(allowed_updates)}
        result = self._call_api("getUpdates", payload, timeout=timeout + 5.0).get("result", [])
        return result if isinstance(result, list) else []

    async def aget_updates(
        self,
        *,
        offset: int = 0,
        timeout: int = 25,
        limit: int = 50,
        allowed_updates: tuple[str, ...] | list[str] = ("message", "callback_query"),
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            self.get_updates, offset=offset, timeout=timeout, limit=limit, allowed_updates=allowed_updates
        )

    def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        role_id: str | None = None,
        thread_id: int | None = None,
        disable_notification: bool = False,
        parse_mode: str | None = None,
        disable_web_page_preview: bool = False,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        use_token = self._role_tokens.get(role_id, self._bot_token) if role_id else self._bot_token
        body_text = (
            self.format_role_message(role_id, text)
            if (role_id and role_id not in self._role_tokens)
            else redact_secrets(text, self._secrets())
        )
        payload: dict[str, Any] = {"chat_id": chat_id, "text": body_text}
        if thread_id is not None:
            payload["message_thread_id"] = thread_id
        if disable_notification:
            payload["disable_notification"] = True
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if disable_web_page_preview:
            payload["link_preview_options"] = {"is_disabled": True}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self._call_api("sendMessage", payload, token=use_token, timeout=15.0).get("result", {})

    async def asend_message(
        self,
        chat_id: int,
        text: str,
        *,
        role_id: str | None = None,
        thread_id: int | None = None,
        disable_notification: bool = False,
        parse_mode: str | None = None,
        disable_web_page_preview: bool = False,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.send_message,
            chat_id,
            text,
            role_id=role_id,
            thread_id=thread_id,
            disable_notification=disable_notification,
            parse_mode=parse_mode,
            disable_web_page_preview=disable_web_page_preview,
            reply_markup=reply_markup,
        )

    def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        role_id: str | None = None,
        parse_mode: str | None = None,
        disable_web_page_preview: bool = False,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        use_token = self._role_tokens.get(role_id, self._bot_token) if role_id else self._bot_token
        body_text = (
            self.format_role_message(role_id, text)
            if (role_id and role_id not in self._role_tokens)
            else redact_secrets(text, self._secrets())
        )
        payload: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id, "text": body_text}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if disable_web_page_preview:
            payload["link_preview_options"] = {"is_disabled": True}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            return self._call_api("editMessageText", payload, token=use_token, timeout=15.0).get("result", {})
        except RuntimeError as exc:
            if "message is not modified" in str(exc).lower():
                return {"message_id": message_id, "unchanged": True}
            raise

    async def aedit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        role_id: str | None = None,
        parse_mode: str | None = None,
        disable_web_page_preview: bool = False,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.edit_message_text,
            chat_id,
            message_id,
            text,
            role_id=role_id,
            parse_mode=parse_mode,
            disable_web_page_preview=disable_web_page_preview,
            reply_markup=reply_markup,
        )

    def edit_message_reply_markup(
        self,
        chat_id: int,
        message_id: int,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            return self._call_api("editMessageReplyMarkup", payload, timeout=15.0).get("result", {})
        except RuntimeError as exc:
            if "message is not modified" in str(exc).lower():
                return {"message_id": message_id, "unchanged": True}
            raise

    async def aedit_message_reply_markup(
        self,
        chat_id: int,
        message_id: int,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self.edit_message_reply_markup, chat_id, message_id, reply_markup)

    def answer_callback_query(
        self,
        callback_query_id: str,
        *,
        text: str = "",
        show_alert: bool = False,
    ) -> bool:
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = redact_secrets(text, self._secrets())[:200]
        if show_alert:
            payload["show_alert"] = True
        return bool(self._call_api("answerCallbackQuery", payload, timeout=10.0).get("result", True))

    async def aanswer_callback_query(
        self,
        callback_query_id: str,
        *,
        text: str = "",
        show_alert: bool = False,
    ) -> bool:
        return await asyncio.to_thread(
            self.answer_callback_query, callback_query_id, text=text, show_alert=show_alert
        )

    def set_message_reaction(
        self,
        chat_id: int,
        message_id: int,
        emoji: str,
    ) -> bool:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "reaction": [{"type": "emoji", "emoji": emoji}],
        }
        return bool(self._call_api("setMessageReaction", payload, timeout=10.0).get("result", True))

    async def aset_message_reaction(self, chat_id: int, message_id: int, emoji: str) -> bool:
        return await asyncio.to_thread(self.set_message_reaction, chat_id, message_id, emoji)

    def pin_chat_message(
        self,
        chat_id: int,
        message_id: int,
        *,
        disable_notification: bool = True,
    ) -> bool:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "disable_notification": disable_notification,
        }
        return bool(self._call_api("pinChatMessage", payload, timeout=10.0).get("result", True))

    async def apin_chat_message(
        self,
        chat_id: int,
        message_id: int,
        *,
        disable_notification: bool = True,
    ) -> bool:
        return await asyncio.to_thread(
            self.pin_chat_message, chat_id, message_id, disable_notification=disable_notification
        )

    def create_forum_topic(self, chat_id: int, name: str) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": chat_id, "name": redact_secrets(name, self._secrets())[:128]}
        return self._call_api("createForumTopic", payload, timeout=15.0).get("result", {})

    async def acreate_forum_topic(self, chat_id: int, name: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.create_forum_topic, chat_id, name)

    def edit_forum_topic(self, chat_id: int, thread_id: int, name: str) -> bool:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_thread_id": thread_id,
            "name": redact_secrets(name, self._secrets())[:128],
        }
        return bool(self._call_api("editForumTopic", payload, timeout=15.0).get("result", True))

    async def aedit_forum_topic(self, chat_id: int, thread_id: int, name: str) -> bool:
        return await asyncio.to_thread(self.edit_forum_topic, chat_id, thread_id, name)

    def close_forum_topic(self, chat_id: int, thread_id: int) -> bool:
        payload: dict[str, Any] = {"chat_id": chat_id, "message_thread_id": thread_id}
        return bool(self._call_api("closeForumTopic", payload, timeout=15.0).get("result", True))

    async def aclose_forum_topic(self, chat_id: int, thread_id: int) -> bool:
        return await asyncio.to_thread(self.close_forum_topic, chat_id, thread_id)

    def get_file(self, file_id: str) -> dict[str, Any]:
        return self._call_api("getFile", {"file_id": file_id}, timeout=15.0).get("result", {})

    async def aget_file(self, file_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.get_file, file_id)

    def download_file(
        self, file_id: str, dest_dir: Path, *, max_bytes: int = 10 * 1024 * 1024
    ) -> Path:
        """Download a TG attachment into an isolated directory with path-escape & secret guards."""
        info = self.get_file(file_id)
        remote_path = str(info.get("file_path") or "")
        if (
            not remote_path
            or remote_path.startswith(("/", "\\"))
            or ".." in remote_path.replace("\\", "/").split("/")
            or any(ord(ch) < 32 or ch in "?#" for ch in remote_path)
        ):
            raise RuntimeError("telegram file download rejected unsafe file_path")
        raw_name = Path(remote_path.replace("\\", "/")).name
        safe_name = _SAFE_FILENAME_RE.sub("_", raw_name).strip("._") or "file.bin"
        safe_id = _SAFE_FILENAME_RE.sub("_", file_id)[:24] or "f"
        dest_root = Path(dest_dir).resolve()
        dest_root.mkdir(parents=True, exist_ok=True)
        target = (dest_root / f"tg_{safe_id}_{safe_name}").resolve()
        if not target.is_relative_to(dest_root):
            raise RuntimeError("telegram file download path escapes destination")
        encoded_path = urllib.parse.quote(remote_path.replace("\\", "/"), safe="/")
        url = f"{self._api_base}/file/bot{self._bot_token}/{encoded_path}"
        try:
            data = self._http_get(url, 30.0, max_bytes)
        except Exception as exc:
            safe_msg = redact_secrets(str(exc), self._secrets())
            raise RuntimeError(f"telegram file download failed: {safe_msg}") from None
        if len(data) > max_bytes:
            raise RuntimeError("telegram file download exceeded max_bytes")
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        return target

    async def adownload_file(
        self, file_id: str, dest_dir: Path, *, max_bytes: int = 10 * 1024 * 1024
    ) -> Path:
        return await asyncio.to_thread(self.download_file, file_id, dest_dir, max_bytes=max_bytes)

    def set_my_commands(self, commands: list[dict[str, str]] | tuple[dict[str, str], ...]) -> bool:
        return bool(self._call_api("setMyCommands", {"commands": list(commands)}, timeout=10.0).get("result", True))

    async def aset_my_commands(self, commands: list[dict[str, str]] | tuple[dict[str, str], ...]) -> bool:
        return await asyncio.to_thread(self.set_my_commands, commands)

    def send_photo(self, chat_id: int, photo_path: str | Path, allowed_root: str | Path, **kw: Any) -> dict[str, Any]:
        return tg_media.send_photo_file(
            self._api_base, self._bot_token, chat_id, photo_path, allowed_root,
            http_post_raw=self._http_post_raw, secrets=self._secrets(), **kw,
        )

    async def asend_photo(
        self, chat_id: int, photo_path: str | Path, allowed_root: str | Path, **kw: Any
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self.send_photo, chat_id, photo_path, allowed_root, **kw)

    def send_media_group(
        self,
        chat_id: int,
        photo_paths: list[str | Path] | tuple[str | Path, ...],
        allowed_root: str | Path,
        **kw: Any,
    ) -> list[dict[str, Any]]:
        return tg_media.send_media_group_files(
            self._api_base, self._bot_token, chat_id, photo_paths, allowed_root,
            http_post_raw=self._http_post_raw, secrets=self._secrets(), **kw,
        )

    async def asend_media_group(
        self,
        chat_id: int,
        photo_paths: list[str | Path] | tuple[str | Path, ...],
        allowed_root: str | Path,
        **kw: Any,
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.send_media_group, chat_id, photo_paths, allowed_root, **kw)
