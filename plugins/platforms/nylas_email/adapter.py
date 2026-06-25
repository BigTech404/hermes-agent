"""
Email platform adapter for the Hermes gateway.

Allows users to interact with Hermes by sending emails. Uses the **Nylas v3** unified
API (one connected mailbox = one grant) for both receive and send — replacing the old
IMAP-poll / SMTP-send transport. Receiving is still a poll loop, but it polls Nylas for
unread INBOX messages instead of speaking IMAP, and marks each handled message read (the
server-side equivalent of the old IMAP-seen flag). Sending is a Nylas ``messages/send``
call, which sets the In-Reply-To / References threading headers for us.

Environment variables:
    NYLAS_API_KEY       — Nylas application API key (required)
    NYLAS_GRANT_ID      — the connected mailbox's grant id (required)
    NYLAS_API_URI       — data region base (default: https://api.us.nylas.com; EU: api.eu.nylas.com)
    EMAIL_ADDRESS       — the mailbox address (used to skip self-mail; optional but recommended)
    EMAIL_POLL_INTERVAL — Seconds between mailbox checks (default: 15)
    EMAIL_ALLOWED_USERS — Comma-separated list of allowed sender addresses
    EMAIL_AUTOREPLY     — set to 1 to enable the inbound auto-reply channel (default: off;
                          the `email` tool and one-shot sends work without it)
"""

import asyncio
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
    cache_document_from_bytes,
    cache_image_from_bytes,
)
from gateway.config import Platform, PlatformConfig
from gateway.platforms._nylas_mail import DEFAULT_API_URI, NylasMail

logger = logging.getLogger(__name__)
# Automated sender patterns — emails from these are silently ignored
_NOREPLY_PATTERNS = (
    "noreply", "no-reply", "no_reply", "donotreply", "do-not-reply",
    "mailer-daemon", "postmaster", "bounce", "notifications@",
    "automated@", "auto-confirm", "auto-reply", "automailer",
)

# RFC headers that indicate bulk/automated mail (checked when Nylas surfaces headers)
_AUTOMATED_HEADERS = {
    "Auto-Submitted": lambda v: v.lower() != "no",
    "Precedence": lambda v: v.lower() in {"bulk", "list", "junk"},
    "X-Auto-Response-Suppress": lambda v: bool(v),
    "List-Unsubscribe": lambda v: bool(v),
}

# Gmail-safe max length per email body
MAX_MESSAGE_LENGTH = 50_000

# Supported image extensions for inline detection
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}


def _is_automated_sender(address: str, headers: dict) -> bool:
    """Return True if this email is from an automated/noreply source."""
    addr = address.lower()
    if any(pattern in addr for pattern in _NOREPLY_PATTERNS):
        return True
    for header, check in _AUTOMATED_HEADERS.items():
        value = headers.get(header, "")
        if value and check(value):
            return True
    return False


def check_email_requirements() -> bool:
    """Check if the email platform is configured (Nylas grant present)."""
    return bool(os.getenv("NYLAS_API_KEY") and os.getenv("NYLAS_GRANT_ID"))


def _strip_html(html: str) -> str:
    """Naive HTML tag stripper for turning an HTML body into readable text."""
    text = re.sub(r"<br\s*/?>", "\n", html, flags=re.IGNORECASE)
    text = re.sub(r"<p[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</p>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"&lt;", "<", text)
    text = re.sub(r"&gt;", ">", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _looks_like_html(body: str) -> bool:
    return "<" in body and ">" in body and bool(re.search(r"<[a-zA-Z/!]", body))


def _body_to_text(body: str) -> str:
    """Nylas message bodies are usually HTML — render to plain text; pass text through."""
    if not body:
        return ""
    return _strip_html(body) if _looks_like_html(body) else body.strip()


def _addr(raw: Any) -> str:
    """Bare lowercase email from a Nylas ``{"email","name"}`` participant (or list head)."""
    if isinstance(raw, list):
        raw = raw[0] if raw else {}
    if isinstance(raw, dict):
        return str(raw.get("email", "")).strip().lower()
    return str(raw or "").strip().lower()


def _name(raw: Any) -> str:
    if isinstance(raw, list):
        raw = raw[0] if raw else {}
    if isinstance(raw, dict):
        return str(raw.get("name", "")).strip()
    return ""


class EmailAdapter(BasePlatformAdapter):
    """Email gateway adapter over Nylas v3 (unified receive + send)."""

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform.EMAIL)

        self._address = os.getenv("EMAIL_ADDRESS", "").strip()
        self._api_key = os.getenv("NYLAS_API_KEY", "")
        self._grant_id = os.getenv("NYLAS_GRANT_ID", "")
        self._api_uri = os.getenv("NYLAS_API_URI", DEFAULT_API_URI)
        self._poll_interval = int(os.getenv("EMAIL_POLL_INTERVAL", "15"))

        # Skip attachments — configured via config.yaml:
        #   platforms:
        #     email:
        #       skip_attachments: true
        extra = config.extra or {}
        self._skip_attachments = extra.get("skip_attachments", False)

        # Track message IDs we've already processed to avoid duplicates
        self._seen_ids: set = set()
        self._seen_ids_max: int = 2000   # cap to prevent unbounded memory growth
        self._poll_task: Optional[asyncio.Task] = None
        self._mail: Optional[NylasMail] = None

        # Map chat_id (sender email) -> last subject + message-id for threading
        self._thread_context: Dict[str, Dict[str, str]] = {}

        logger.info("[Email] Adapter initialized (Nylas) for %s", self._address or "<grant>")

    def _new_mail(self) -> NylasMail:
        return NylasMail(api_key=self._api_key, grant_id=self._grant_id, api_uri=self._api_uri)

    def _trim_seen_ids(self) -> None:
        """Bound the seen-id set. Nylas ids aren't ordered, so we just drop arbitrary old
        entries once over the cap — the server-side unread flag is the real dedupe."""
        if len(self._seen_ids) <= self._seen_ids_max:
            return
        keep = self._seen_ids_max // 2
        self._seen_ids = set(list(self._seen_ids)[-keep:])
        logger.debug("[Email] Trimmed seen ids to %d entries", len(self._seen_ids))

    async def connect(self) -> bool:
        """Validate the Nylas grant, skip the existing backlog, and start polling."""
        self._mail = self._new_mail()
        if not await self._mail.validate():
            logger.error("[Email] Nylas grant validation failed")
            await self._mail.aclose()
            self._mail = None
            return False

        # Seed seen-ids with current unread so we only reply to mail that arrives from now
        # on (parity with the old "mark existing as seen on connect"). Backlog is left unread.
        try:
            existing = await self._mail.list_unread(limit=200)
            for msg in existing:
                if msg.get("id"):
                    self._seen_ids.add(msg["id"])
            self._trim_seen_ids()
            logger.info("[Email] Connected. %d existing message(s) skipped.", len(self._seen_ids))
        except Exception as e:  # noqa: BLE001
            logger.warning("[Email] could not seed backlog (will process from empty): %s", e)

        self._running = True
        self._poll_task = asyncio.create_task(self._poll_loop())
        print(f"[Email] Connected via Nylas as {self._address or self._grant_id}")
        return True

    async def disconnect(self) -> None:
        """Stop polling and close the HTTP client."""
        self._running = False
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None
        if self._mail:
            await self._mail.aclose()
            self._mail = None
        logger.info("[Email] Disconnected.")

    async def _poll_loop(self) -> None:
        """Poll Nylas for new messages at regular intervals."""
        while self._running:
            try:
                await self._check_inbox()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("[Email] Poll error: %s", e)
            await asyncio.sleep(self._poll_interval)

    async def _check_inbox(self) -> None:
        """Fetch new unread messages and dispatch them."""
        for msg_data in await self._fetch_new_messages():
            await self._dispatch_message(msg_data)

    async def _fetch_new_messages(self) -> List[Dict[str, Any]]:
        """Fetch new (unread) messages from Nylas, download attachments, mark them read."""
        results: List[Dict[str, Any]] = []
        if not self._mail:
            return results
        try:
            messages = await self._mail.list_unread(limit=25)
        except Exception as e:  # noqa: BLE001
            logger.error("[Email] Nylas fetch error: %s", e)
            return results

        for msg in messages:
            mid = msg.get("id")
            if not mid or mid in self._seen_ids:
                continue
            self._seen_ids.add(mid)
            if len(self._seen_ids) > self._seen_ids_max:
                self._trim_seen_ids()

            sender_addr = _addr(msg.get("from"))
            sender_name = _name(msg.get("from")) or sender_addr
            subject = msg.get("subject") or "(no subject)"

            # Address-pattern automated filter (header-based checks apply only if Nylas
            # surfaced RFC headers on the message — it doesn't by default).
            headers = _headers_map(msg.get("headers"))
            if _is_automated_sender(sender_addr, headers):
                logger.debug("[Email] Skipping automated sender: %s", sender_addr)
                await self._mail.mark_read(mid)
                continue

            body = _body_to_text(msg.get("body") or msg.get("snippet") or "")
            attachments = await self._download_attachments(mid, msg.get("attachments"))

            results.append({
                "id": mid,
                "sender_addr": sender_addr,
                "sender_name": sender_name,
                "subject": subject,
                "message_id": mid,
                "in_reply_to": mid,  # Nylas threads replies off its own message id
                "body": body,
                "attachments": attachments,
                "date": msg.get("date", ""),
            })
            # Server-side "seen": don't redeliver across restarts / keep the unread query small.
            await self._mail.mark_read(mid)
        return results

    async def _download_attachments(
        self, message_id: str, raw_attachments: Any
    ) -> List[Dict[str, Any]]:
        """Download each attachment's bytes and cache locally (image vs document), mirroring
        the old IMAP path's output shape. Honors ``skip_attachments``."""
        out: List[Dict[str, Any]] = []
        if self._skip_attachments or not isinstance(raw_attachments, list) or not self._mail:
            return out

        for att in raw_attachments:
            if not isinstance(att, dict) or not att.get("id"):
                continue
            # Inline parts with a content_id are usually embedded images (signatures etc.) —
            # skip them like the old adapter skipped non-disposition inline body parts.
            if att.get("is_inline") and att.get("content_id"):
                continue
            filename = att.get("filename") or f"attachment.{(att.get('content_type') or 'bin').split('/')[-1]}"
            content_type = att.get("content_type") or "application/octet-stream"
            try:
                data = await self._mail.download_attachment(att["id"], message_id)
            except Exception as e:  # noqa: BLE001
                logger.warning("[Email] attachment download failed (%s): %s", filename, e)
                continue
            if not data:
                continue

            ext = Path(filename).suffix.lower()
            if ext in _IMAGE_EXTS:
                try:
                    cached_path = cache_image_from_bytes(data, ext)
                except ValueError:
                    logger.debug("Skipping non-image attachment %s (invalid magic bytes)", filename)
                    continue
                out.append({"path": cached_path, "filename": filename, "type": "image", "media_type": content_type})
            else:
                cached_path = cache_document_from_bytes(data, filename)
                out.append({"path": cached_path, "filename": filename, "type": "document", "media_type": content_type})
        return out

    async def _dispatch_message(self, msg_data: Dict[str, Any]) -> None:
        """Convert a fetched email into a MessageEvent and dispatch it."""
        sender_addr = msg_data["sender_addr"]

        # Skip self-messages
        if self._address and sender_addr == self._address.lower():
            return

        # Never reply to automated senders
        if _is_automated_sender(sender_addr, {}):
            logger.debug("[Email] Dropping automated sender at dispatch: %s", sender_addr)
            return

        # Skip senders not in EMAIL_ALLOWED_USERS — prevents the adapter from creating a
        # MessageEvent (and thus thread context) for senders the gateway will never authorize.
        allowed_raw = os.getenv("EMAIL_ALLOWED_USERS", "").strip()
        if allowed_raw:
            allowed = {addr.strip().lower() for addr in allowed_raw.split(",") if addr.strip()}
            if sender_addr.lower() not in allowed:
                logger.debug("[Email] Dropping non-allowlisted sender at dispatch: %s", sender_addr)
                return

        subject = msg_data["subject"]
        body = msg_data["body"].strip()
        attachments = msg_data["attachments"]

        # Build message text: include subject as context
        text = body
        if subject and not subject.startswith("Re:"):
            text = f"[Subject: {subject}]\n\n{body}"

        # Determine message type and media
        media_urls = []
        media_types = []
        msg_type = MessageType.TEXT

        for att in attachments:
            media_urls.append(att["path"])
            media_types.append(att["media_type"])
            if att["type"] == "image" and msg_type == MessageType.TEXT:
                msg_type = MessageType.PHOTO
            elif att["type"] == "document":
                # Document wins over PHOTO for mixed attachments: run.py's image handling
                # keys off the per-path image/* mime type regardless of message_type, but
                # document-context injection gates strictly on MessageType.DOCUMENT — so
                # DOCUMENT is the only classification that surfaces both.
                msg_type = MessageType.DOCUMENT

        # Store thread context for reply threading
        self._thread_context[sender_addr] = {
            "subject": subject,
            "message_id": msg_data["message_id"],
        }

        source = self.build_source(
            chat_id=sender_addr,
            chat_name=msg_data["sender_name"] or sender_addr,
            chat_type="dm",
            user_id=sender_addr,
            user_name=msg_data["sender_name"] or sender_addr,
        )

        event = MessageEvent(
            text=text or "(empty email)",
            message_type=msg_type,
            source=source,
            message_id=msg_data["message_id"],
            media_urls=media_urls,
            media_types=media_types,
            reply_to_message_id=msg_data["in_reply_to"] or None,
        )

        logger.info("[Email] New message from %s: %s", sender_addr, subject)
        await self.handle_message(event)

    def _reply_subject(self, to_addr: str) -> str:
        ctx = self._thread_context.get(to_addr, {})
        subject = ctx.get("subject", "Hermes Agent")
        return subject if subject.startswith("Re:") else f"Re: {subject}"

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Send an email reply to the given address."""
        if not self._mail:
            return SendResult(success=False, error="email adapter not connected")
        ctx = self._thread_context.get(chat_id, {})
        try:
            message_id = await self._mail.send(
                to=[chat_id],
                subject=self._reply_subject(chat_id),
                body=content,
                reply_to_message_id=reply_to or ctx.get("message_id"),
            )
            logger.info("[Email] Sent reply to %s", chat_id)
            return SendResult(success=True, message_id=message_id)
        except Exception as e:  # noqa: BLE001
            logger.error("[Email] Send failed to %s: %s", chat_id, e)
            return SendResult(success=False, error=str(e))

    async def send_typing(self, chat_id: str, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Email has no typing indicator — no-op."""

    async def _send_with_attachments(
        self, to_addr: str, body: str, file_paths: List[str]
    ) -> str:
        """Read local files and send them as Nylas attachments in one reply."""
        attachments: List[Dict[str, Any]] = []
        for fp in file_paths:
            p = Path(fp)
            try:
                attachments.append(
                    {
                        "filename": p.name,
                        "content_type": _guess_type(p),
                        "content": p.read_bytes(),
                    }
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("[Email] Failed to read attachment %s: %s", fp, e)
        if not self._mail:
            raise RuntimeError("email adapter not connected")
        ctx = self._thread_context.get(to_addr, {})
        return await self._mail.send(
            to=[to_addr],
            subject=self._reply_subject(to_addr),
            body=body,
            reply_to_message_id=ctx.get("message_id"),
            attachments=attachments,
        )

    async def send_image(
        self,
        chat_id: str,
        image_url: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
    ) -> SendResult:
        """Send an image: a local file is attached; a remote URL is linked in the body."""
        if image_url.startswith("file://"):
            from urllib.parse import unquote as _unquote

            local_path = _unquote(image_url[7:])
            if Path(local_path).exists():
                try:
                    mid = await self._send_with_attachments(chat_id, caption or "", [local_path])
                    return SendResult(success=True, message_id=mid)
                except Exception as e:  # noqa: BLE001
                    logger.error("[Email] image send failed: %s", e)
                    return SendResult(success=False, error=str(e))
        text = (caption or "") + f"\n\nImage: {image_url}"
        return await self.send(chat_id, text.strip(), reply_to)

    async def send_multiple_images(
        self,
        chat_id: str,
        images: List[Tuple[str, str]],
        metadata: Optional[Dict[str, Any]] = None,
        human_delay: float = 0.0,
    ) -> None:
        """Send a batch of images as a single email. Local files are attached; remote URLs
        are linked in the body."""
        if not images:
            return
        from urllib.parse import unquote as _unquote

        body_parts: List[str] = []
        local_paths: List[str] = []
        for image_url, alt_text in images:
            if alt_text:
                body_parts.append(alt_text)
            if image_url.startswith("file://"):
                local_path = _unquote(image_url[7:])
                if Path(local_path).exists():
                    local_paths.append(local_path)
                else:
                    logger.warning("[Email] Skipping missing image: %s", local_path)
            else:
                body_parts.append(f"Image: {image_url}")

        if not local_paths and not body_parts:
            return

        body = "\n\n".join(body_parts)
        try:
            await self._send_with_attachments(chat_id, body, local_paths)
        except Exception as e:
            logger.error("[Email] Multi-image send failed, falling back: %s", e, exc_info=True)
            await super().send_multiple_images(chat_id, images, metadata, human_delay)

    async def send_document(
        self,
        chat_id: str,
        file_path: str,
        caption: Optional[str] = None,
        file_name: Optional[str] = None,
        reply_to: Optional[str] = None,
        **kwargs,
    ) -> SendResult:
        """Send a file as an email attachment."""
        try:
            mid = await self._send_with_attachments(chat_id, caption or "", [file_path])
            return SendResult(success=True, message_id=mid)
        except Exception as e:  # noqa: BLE001
            logger.error("[Email] Send document failed: %s", e)
            return SendResult(success=False, error=str(e))

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        """Return basic info about the email chat."""
        ctx = self._thread_context.get(chat_id, {})
        return {
            "name": chat_id,
            "type": "dm",
            "chat_id": chat_id,
            "subject": ctx.get("subject", ""),
        }


def _headers_map(raw: Any) -> dict:
    """Nylas can return headers as a list of {name,value} (when requested) — normalize to a
    dict for the automated-sender check. Absent/!list → empty (only address patterns apply)."""
    if not isinstance(raw, list):
        return {}
    out = {}
    for h in raw:
        if isinstance(h, dict) and h.get("name"):
            out[str(h["name"])] = str(h.get("value", ""))
    return out


def _guess_type(path: Path) -> str:
    import mimetypes

    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


# ---------------------------------------------------------------------------
# Plugin glue (#41112 platform-plugin architecture)
# ---------------------------------------------------------------------------


def _channel_enabled() -> bool:
    """Gate for the inbound auto-reply *channel* (poll inbox → run agent → reply).

    OFF by default: Hermes stays read-only on email. The `email` tool and
    one-shot sends work whenever the Nylas grant is configured; inbound mail
    only runs the agent when EMAIL_AUTOREPLY=1.
    """
    return check_email_requirements() and os.getenv("EMAIL_AUTOREPLY") == "1"


def _is_connected(config) -> bool:
    """Connected when the Nylas grant is configured (send path usable)."""
    return check_email_requirements()


def _build_adapter(config):
    """Factory wrapper that constructs EmailAdapter from a PlatformConfig."""
    return EmailAdapter(config)


async def _standalone_send(
    pconfig,
    chat_id,
    message,
    *,
    thread_id=None,
    media_files=None,
    force_document=False,
):
    """Out-of-process email delivery via the Nylas v3 API (one-shot).

    Implements the standalone_sender_fn contract, so tool-initiated sends and
    cron delivery use the same transport as the gateway adapter.
    """
    extra = getattr(pconfig, "extra", {}) or {}
    api_key = os.getenv("NYLAS_API_KEY", "")
    grant_id = os.getenv("NYLAS_GRANT_ID", "")
    if not (api_key and grant_id):
        return {"error": "Email not configured (NYLAS_API_KEY and NYLAS_GRANT_ID required)"}

    api_uri = extra.get("api_uri") or os.getenv("NYLAS_API_URI", DEFAULT_API_URI)
    mail = NylasMail(api_key=api_key, grant_id=grant_id, api_uri=api_uri)
    try:
        message_id = await mail.send(to=[chat_id], subject="Hermes Agent", body=message)
        return {"success": True, "platform": "email", "chat_id": chat_id, "message_id": message_id}
    except Exception as e:
        return {"error": f"Email send failed: {e}"}
    finally:
        await mail.aclose()


def register(ctx) -> None:
    """Plugin entry point — called by the Hermes plugin system.

    Registers under the platform name ``email`` — the same name as the stock
    IMAP/SMTP email plugin — so send_message / cron email routing works
    unchanged. Enable ONE email plugin at a time: enabling both trips the
    registry's duplicate-name rejection by design.
    """
    ctx.register_platform(
        name="email",
        label="Email (Nylas)",
        adapter_factory=_build_adapter,
        check_fn=_channel_enabled,
        is_connected=_is_connected,
        required_env=["NYLAS_API_KEY", "NYLAS_GRANT_ID"],
        install_hint="Uses httpx against the Nylas v3 API — no extra deps",
        allowed_users_env="EMAIL_ALLOWED_USERS",
        allow_all_env="EMAIL_ALLOW_ALL_USERS",
        cron_deliver_env_var="EMAIL_HOME_ADDRESS",
        standalone_sender_fn=_standalone_send,
        max_message_length=MAX_MESSAGE_LENGTH,
        pii_safe=True,
        emoji="📧",
        allow_update_command=True,
    )
