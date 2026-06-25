"""email — read, search, send, draft, label, sort, and manage email via Nylas.

Multi-account by design: one Nylas API key (``NYLAS_API_KEY``) can reach many connected
mailboxes, each addressed by a *grant id*. Hermes's own inbox is ``NYLAS_GRANT_ID`` (also
the default account and the address his gateway channel auto-replies on). The owner's other
mailboxes — e.g. several Gmail accounts — are mapped by friendly name in ``NYLAS_ACCOUNTS``:

    NYLAS_ACCOUNTS=personal:grant_aaa,work:grant_bbb

Every action takes an optional ``account`` (a name from that map, or omitted for the
default). This is **manage-on-demand**: the tool only acts when called — it does not watch
or auto-reply to those mailboxes. And it is **non-destructive**: list/read/search/send/
draft/folders/move/mark, but never delete.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from gateway.platforms._nylas_mail import DEFAULT_API_URI, NylasMail
from tools.registry import registry, tool_error

DEFAULT_ACCOUNT = "hermes"  # the name for NYLAS_GRANT_ID (Hermes's own inbox)


# --------------------------------------------------------------------------- accounts
def _account_map() -> Dict[str, str]:
    """name(lower) -> grant id. Hermes's own inbox (NYLAS_GRANT_ID) plus the owner's
    mailboxes from NYLAS_ACCOUNTS ("name:grant,name:grant")."""
    out: Dict[str, str] = {}
    own = os.getenv("NYLAS_GRANT_ID", "").strip()
    if own:
        out[DEFAULT_ACCOUNT] = own
    for pair in os.getenv("NYLAS_ACCOUNTS", "").split(","):
        pair = pair.strip()
        if not pair or ":" not in pair:
            continue
        name, _, grant = pair.partition(":")
        name, grant = name.strip().lower(), grant.strip()
        if name and grant:
            out[name] = grant
    return out


def _default_account_name(accounts: Dict[str, str]) -> Optional[str]:
    if DEFAULT_ACCOUNT in accounts:
        return DEFAULT_ACCOUNT
    return next(iter(accounts), None)  # else first configured, else None


def _resolve(account: Optional[str]) -> Tuple[str, str]:
    """(grant_id, account_name) for the requested account, or raise ValueError listing the
    known names. None/empty -> the default account."""
    accounts = _account_map()
    if not accounts:
        raise ValueError("no mailboxes configured (set NYLAS_GRANT_ID and/or NYLAS_ACCOUNTS)")
    name = (account or "").strip().lower() or _default_account_name(accounts)
    grant = accounts.get(name)
    if not grant:
        raise ValueError(f"unknown account {account!r}; known: {', '.join(sorted(accounts))}")
    return grant, name


def _mail(grant_id: str) -> NylasMail:
    return NylasMail(
        api_key=os.getenv("NYLAS_API_KEY", ""),
        grant_id=grant_id,
        api_uri=os.getenv("NYLAS_API_URI", DEFAULT_API_URI),
    )


def check_email_requirements() -> bool:
    """Available when a Nylas key + at least one mailbox is configured."""
    return bool(os.getenv("NYLAS_API_KEY") and (os.getenv("NYLAS_GRANT_ID") or os.getenv("NYLAS_ACCOUNTS")))


# --------------------------------------------------------------------------- formatting
_TAG_RE = re.compile(r"<[^>]+>")


def _plain(body: str, limit: int = 4000) -> str:
    text = _TAG_RE.sub(" ", body or "")
    text = text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    text = re.sub(r"\s*\n\s*(\n\s*)+", "\n\n", text)
    text = re.sub(r"[ \t]{2,}", " ", text).strip()
    return text[:limit]


def _addr_one(raw: Any) -> str:
    if isinstance(raw, list):
        raw = raw[0] if raw else {}
    if isinstance(raw, dict):
        name, email = raw.get("name", ""), raw.get("email", "")
        return f"{name} <{email}>" if name else str(email)
    return str(raw or "")


def _addr_list_field(raw: Any) -> str:
    if not isinstance(raw, list):
        return ""
    return ", ".join(_addr_one(a) for a in raw)


def _when(date: Any) -> str:
    if not isinstance(date, int):
        return ""
    return datetime.fromtimestamp(date, tz=timezone.utc).isoformat(timespec="minutes")


def _summary(msg: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": msg.get("id"),
        "from": _addr_one(msg.get("from")),
        "subject": msg.get("subject") or "(no subject)",
        "date": _when(msg.get("date")),
        "unread": bool(msg.get("unread", False)),
        "snippet": (msg.get("snippet") or "")[:200],
    }


# --------------------------------------------------------------------------- arg coercion
def _recipients(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return []


def _opt_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def _opt_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "yes", "1"}:
            return True
        if low in {"false", "no", "0"}:
            return False
    return None


# --------------------------------------------------------------------------- tool
async def nylas_email_tool(args: Dict[str, Any]) -> str:
    action = str(args.get("action", "")).strip().lower()

    if action == "accounts":
        accounts = _account_map()
        return json.dumps({
            "success": True,
            "accounts": sorted(accounts),
            "default": _default_account_name(accounts),
        }, ensure_ascii=False)

    if action not in _ACTIONS:
        return tool_error(f"Unknown action {action!r}. Known: {', '.join(['accounts', *_ACTIONS])}")

    try:
        grant, account_name = _resolve(args.get("account"))
    except ValueError as exc:
        return tool_error(str(exc))

    mail = _mail(grant)
    try:
        return await _ACTIONS[action](mail, account_name, args)
    except Exception as exc:  # noqa: BLE001 — surface a clean tool error, never raise into the loop
        return tool_error(f"email {action} failed: {exc}", account=account_name)
    finally:
        await mail.aclose()


async def _act_list(mail: NylasMail, account: str, args: Dict[str, Any]) -> str:
    msgs = await mail.list_messages(
        limit=int(args.get("limit") or 10),
        folder=_opt_str(args.get("folder")),
        unread=_opt_bool(args.get("unread")),
    )
    return json.dumps({"success": True, "account": account, "count": len(msgs),
                       "messages": [_summary(m) for m in msgs]}, ensure_ascii=False)


async def _act_search(mail: NylasMail, account: str, args: Dict[str, Any]) -> str:
    query = _opt_str(args.get("query"))
    if not query:
        return tool_error("search needs a query")
    msgs = await mail.list_messages(limit=int(args.get("limit") or 20), search_query=query)
    return json.dumps({"success": True, "account": account, "query": query, "count": len(msgs),
                       "messages": [_summary(m) for m in msgs]}, ensure_ascii=False)


async def _act_read(mail: NylasMail, account: str, args: Dict[str, Any]) -> str:
    mid = _opt_str(args.get("message_id"))
    if not mid:
        return tool_error("read needs a message_id")
    m = await mail.get_message(mid)
    return json.dumps({"success": True, "account": account, "message": {
        "id": m.get("id"),
        "from": _addr_one(m.get("from")),
        "to": _addr_list_field(m.get("to")),
        "cc": _addr_list_field(m.get("cc")),
        "subject": m.get("subject") or "(no subject)",
        "date": _when(m.get("date")),
        "unread": bool(m.get("unread", False)),
        "body": _plain(m.get("body") or m.get("snippet") or ""),
    }}, ensure_ascii=False)


async def _act_send(mail: NylasMail, account: str, args: Dict[str, Any]) -> str:
    to = _recipients(args.get("to"))
    body = _opt_str(args.get("body"))
    if not to or body is None:
        return tool_error("send needs at least 'to' and 'body'")
    mid = await mail.send(
        to=to,
        subject=str(args.get("subject") or ""),
        body=body,
        reply_to_message_id=_opt_str(args.get("reply_to_message_id")),
    )
    return json.dumps({"success": True, "account": account, "sent_to": to, "message_id": mid},
                      ensure_ascii=False)


async def _act_draft(mail: NylasMail, account: str, args: Dict[str, Any]) -> str:
    draft = await mail.create_draft(
        to=_recipients(args.get("to")),
        subject=str(args.get("subject") or ""),
        body=str(args.get("body") or ""),
        cc=_recipients(args.get("cc")) or None,
        bcc=_recipients(args.get("bcc")) or None,
    )
    return json.dumps({"success": True, "account": account, "draft_id": draft.get("id")},
                      ensure_ascii=False)


async def _act_folders(mail: NylasMail, account: str, args: Dict[str, Any]) -> str:
    folders = await mail.list_folders()
    return json.dumps({"success": True, "account": account, "folders": [
        {"id": f.get("id"), "name": f.get("name"), "unread": f.get("unread_count")} for f in folders
    ]}, ensure_ascii=False)


async def _act_move(mail: NylasMail, account: str, args: Dict[str, Any]) -> str:
    mid = _opt_str(args.get("message_id"))
    folders = _recipients(args.get("folders"))
    if not mid or not folders:
        return tool_error("move needs a message_id and folder/label id(s)")
    await mail.update_message(mid, folders=folders)
    return json.dumps({"success": True, "account": account, "message_id": mid, "folders": folders},
                      ensure_ascii=False)


async def _act_mark(mail: NylasMail, account: str, args: Dict[str, Any]) -> str:
    mid = _opt_str(args.get("message_id"))
    unread = _opt_bool(args.get("unread"))
    starred = _opt_bool(args.get("starred"))
    if not mid or (unread is None and starred is None):
        return tool_error("mark needs a message_id and a flag (unread and/or starred)")
    await mail.update_message(mid, unread=unread, starred=starred)
    return json.dumps({"success": True, "account": account, "message_id": mid,
                       "unread": unread, "starred": starred}, ensure_ascii=False)


_ACTIONS = {
    "list": _act_list,
    "read": _act_read,
    "search": _act_search,
    "send": _act_send,
    "draft": _act_draft,
    "folders": _act_folders,
    "move": _act_move,
    "mark": _act_mark,
}


EMAIL_SCHEMA = {
    "name": "email",
    "description": (
        "Read, search, send, draft, label, sort, and manage email across the owner's connected "
        "mailboxes via Nylas. Use `account` to choose a mailbox by name (call action 'accounts' to "
        "list them); omit it to use the default (Hermes's own inbox). Actions: "
        "'accounts' (list connected mailboxes), "
        "'list' (recent messages; optional folder/unread), "
        "'read' (full message by message_id), "
        "'search' (provider-native query, e.g. 'from:amy subject:invoice'), "
        "'send' (to/subject/body, optional cc/bcc, reply_to_message_id to reply in-thread — sends "
        "FROM the chosen account), 'draft' (save without sending), "
        "'folders' (list folder/label ids), 'move' (set a message's folders/labels — file/label/sort), "
        "'mark' (set unread and/or starred). There is no delete — never claim a message was deleted."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["accounts", "list", "read", "search", "send", "draft", "folders", "move", "mark"],
                "description": "What to do.",
            },
            "account": {
                "type": "string",
                "description": "Which mailbox (a name from 'accounts'); omit for the default inbox.",
            },
            "message_id": {"type": "string", "description": "Target message (read/move/mark)."},
            "query": {"type": "string", "description": "Search query (provider-native syntax)."},
            "folder": {"type": "string", "description": "Folder/label id to scope a 'list'."},
            "folders": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Folder/label id(s) to set on 'move'.",
            },
            "unread": {"type": "boolean", "description": "Filter ('list') or set ('mark')."},
            "starred": {"type": "boolean", "description": "Set the starred flag ('mark')."},
            "to": {"type": "array", "items": {"type": "string"}, "description": "Recipient(s) for send/draft."},
            "cc": {"type": "array", "items": {"type": "string"}},
            "bcc": {"type": "array", "items": {"type": "string"}},
            "subject": {"type": "string"},
            "body": {"type": "string", "description": "Email body (send/draft)."},
            "reply_to_message_id": {"type": "string", "description": "Reply within this message's thread."},
            "limit": {"type": "integer", "description": "Max results for list/search."},
        },
        "required": ["action"],
    },
}


registry.register(
    name="email",
    toolset="email",
    schema=EMAIL_SCHEMA,
    handler=lambda args, **kw: nylas_email_tool(args),
    check_fn=check_email_requirements,
    requires_env=["NYLAS_API_KEY"],
    is_async=True,
    emoji="📧",
    description="Read, search, send, draft, label, sort, and manage email across connected mailboxes (Nylas).",
)
