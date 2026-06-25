"""Thin async Nylas v3 mail client for the email gateway adapter.

Replaces the adapter's old IMAP/SMTP transport with Nylas's unified REST API: one
``NYLAS_API_KEY`` + ``NYLAS_GRANT_ID`` (a single connected mailbox) instead of host/
port/password for two protocols. Kept deliberately small — list-unread, fetch, download
attachment, send, mark-read, validate — and dependency-light (httpx, already vendored), so
it's easy to keep working on Hermes' pinned runtime and unit-testable with a MockTransport.

All paths hang off ``{api_uri}/v3/grants/{grant_id}``; auth is ``Bearer {api_key}``; the v3
envelope is ``{"request_id": ..., "data": ...}``.
"""

from __future__ import annotations

import base64
import logging
from typing import Any, Dict, List, Optional

import httpx

logger = logging.getLogger(__name__)

DEFAULT_API_URI = "https://api.us.nylas.com"
# Nylas accepts base64 inline attachments while the whole JSON request stays under ~3 MB;
# above that it wants multipart. We inline up to this per-file size and skip larger ones.
_INLINE_ATTACHMENT_MAX = 3 * 1024 * 1024


class NylasMailError(RuntimeError):
    """A non-2xx Nylas response, carrying the provider's message when present."""


class NylasMail:
    """Async Nylas v3 mail transport for one grant."""

    def __init__(
        self,
        *,
        api_key: str,
        grant_id: str,
        api_uri: str = DEFAULT_API_URI,
        transport: Optional[httpx.BaseTransport] = None,
        timeout: float = 30.0,
    ) -> None:
        self._base = f"{api_uri.rstrip('/')}/v3/grants/{grant_id}"
        self._headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
        self._client = httpx.AsyncClient(timeout=timeout, transport=transport)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict] = None,
        json: Optional[dict] = None,
    ) -> Any:
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        clean_json = None if json is None else {k: v for k, v in json.items() if v is not None}
        resp = await self._client.request(
            method,
            f"{self._base}{path}",
            headers=self._headers,
            params=clean_params or None,
            json=clean_json,
        )
        if resp.status_code >= 400:
            raise NylasMailError(f"{method} {path} -> {resp.status_code}: {_err(resp)}")
        if not resp.content:
            return None
        return resp.json().get("data")

    # -- read ----------------------------------------------------------------
    async def validate(self) -> bool:
        """Cheap reachability/auth check: list a single message. False on any failure."""
        try:
            await self._request("GET", "/messages", params={"limit": 1})
            return True
        except Exception as exc:  # noqa: BLE001
            logger.error("[Email/Nylas] grant validation failed: %s", exc)
            return False

    async def list_unread(self, *, limit: int = 25, folder: str = "INBOX") -> List[Dict[str, Any]]:
        data = await self._request(
            "GET", "/messages", params={"limit": limit, "unread": "true", "in": folder}
        )
        return list(data or [])

    async def get_message(self, message_id: str) -> Dict[str, Any]:
        return await self._request("GET", f"/messages/{message_id}") or {}

    async def download_attachment(self, attachment_id: str, message_id: str) -> bytes:
        """Raw attachment bytes. Uses the dedicated /download endpoint (not the JSON API)."""
        resp = await self._client.get(
            f"{self._base}/attachments/{attachment_id}/download",
            headers={"Authorization": self._headers["Authorization"]},
            params={"message_id": message_id},
        )
        if resp.status_code >= 400:
            raise NylasMailError(f"attachment download -> {resp.status_code}: {_err(resp)}")
        return resp.content

    # -- write ---------------------------------------------------------------
    async def send(
        self,
        *,
        to: List[str],
        subject: str,
        body: str,
        reply_to_message_id: Optional[str] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        """Send a message; returns the new message id. ``attachments`` is a list of
        ``{"filename", "content_type", "content": bytes}`` — inlined as base64 when small
        enough, otherwise skipped with a warning (large files need multipart, not yet wired)."""
        payload: Dict[str, Any] = {
            "to": [{"email": a} for a in to if a],
            "subject": subject,
            "body": body,
            "reply_to_message_id": reply_to_message_id,
        }
        inline = _encode_attachments(attachments)
        if inline:
            payload["attachments"] = inline
        data = await self._request("POST", "/messages/send", json=payload)
        return str((data or {}).get("id") or "")

    async def mark_read(self, message_id: str) -> None:
        """Clear the unread flag so the unread poll doesn't redeliver it (the IMAP-seen
        equivalent). Best-effort: a failure here only risks one reprocess, so we don't raise."""
        try:
            await self._request("PUT", f"/messages/{message_id}", json={"unread": False})
        except Exception as exc:  # noqa: BLE001
            logger.warning("[Email/Nylas] could not mark %s read: %s", message_id, exc)

    # -- management (used by the email tool, not the gateway poll) ------------
    async def list_messages(
        self,
        *,
        limit: int = 10,
        folder: Optional[str] = None,
        unread: Optional[bool] = None,
        search_query: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """List messages with optional folder/unread filters or a provider-native search
        query (Gmail/IMAP syntax via ``search_query_native``)."""
        params = {
            "limit": limit,
            "in": folder,
            "unread": _bool_param(unread),
            "search_query_native": search_query,
        }
        data = await self._request("GET", "/messages", params=params)
        return list(data or [])

    async def list_folders(self) -> List[Dict[str, Any]]:
        return list(await self._request("GET", "/folders") or [])

    async def create_draft(
        self,
        *,
        to: List[str],
        subject: str,
        body: str,
        cc: Optional[List[str]] = None,
        bcc: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        payload = {
            "to": [{"email": a} for a in to if a],
            "cc": [{"email": a} for a in (cc or []) if a] or None,
            "bcc": [{"email": a} for a in (bcc or []) if a] or None,
            "subject": subject,
            "body": body,
        }
        return await self._request("POST", "/drafts", json=payload) or {}

    async def update_message(
        self,
        message_id: str,
        *,
        folders: Optional[List[str]] = None,
        unread: Optional[bool] = None,
        starred: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Change a message's folders/labels (move/file/label) and unread/starred flags.
        There is intentionally no delete."""
        payload = {"folders": folders, "unread": unread, "starred": starred}
        return await self._request("PUT", f"/messages/{message_id}", json=payload) or {}


def _encode_attachments(attachments: Optional[List[Dict[str, Any]]]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for att in attachments or []:
        content = att.get("content")
        if not isinstance(content, (bytes, bytearray)):
            continue
        if len(content) > _INLINE_ATTACHMENT_MAX:
            logger.warning(
                "[Email/Nylas] attachment %s is %d bytes (> %d inline cap); skipping",
                att.get("filename"), len(content), _INLINE_ATTACHMENT_MAX,
            )
            continue
        out.append(
            {
                "filename": str(att.get("filename") or "attachment"),
                "content_type": str(att.get("content_type") or "application/octet-stream"),
                "content": base64.b64encode(bytes(content)).decode("ascii"),
            }
        )
    return out


def _bool_param(value: Optional[bool]) -> Optional[str]:
    """Query params are strings; only emit the filter when the caller set it."""
    if value is None:
        return None
    return "true" if value else "false"


def _err(resp: httpx.Response) -> str:
    try:
        payload = resp.json()
    except ValueError:
        return resp.text[:300]
    err = payload.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err)
    return str(err or payload)[:300]
