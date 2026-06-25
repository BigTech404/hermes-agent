"""Tests for the Email gateway platform adapter (Nylas v3 transport).

This adapter was migrated from IMAP/SMTP to the Nylas unified API; these tests cover the
Nylas implementation: the thin ``NylasMail`` HTTP client (against an httpx MockTransport),
the body/address helpers, config gating, message dispatch + threading, the unread→read
fetch loop, and the send methods. No network and no real Nylas grant required.
"""

import asyncio
import base64
import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from gateway.config import PlatformConfig
from gateway.platforms.base import SendResult
from gateway.platforms._nylas_mail import NylasMail, NylasMailError
from gateway.platforms import email as email_mod
from gateway.platforms.email import (
    EmailAdapter,
    check_email_requirements,
    _addr,
    _body_to_text,
    _headers_map,
    _is_automated_sender,
    _name,
    _strip_html,
)

NYLAS_ENV = {"NYLAS_API_KEY": "nyk_test", "NYLAS_GRANT_ID": "grant-1", "EMAIL_ADDRESS": "hermes@test.com"}


def _run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------- helpers
class TestCheckRequirements(unittest.TestCase):
    def test_true_with_nylas(self):
        with patch.dict(os.environ, {"NYLAS_API_KEY": "k", "NYLAS_GRANT_ID": "g"}, clear=False):
            self.assertTrue(check_email_requirements())

    def test_false_without(self):
        with patch.dict(os.environ, {"NYLAS_API_KEY": "", "NYLAS_GRANT_ID": ""}, clear=False):
            self.assertFalse(check_email_requirements())


class TestConfigEnvOverrides(unittest.TestCase):
    def test_email_channel_enabled_only_with_autoreply_optin(self):
        from gateway.config import GatewayConfig, Platform, _apply_env_overrides

        # Auto-reply channel is OPT-IN: Nylas creds alone do NOT start the gateway channel
        # (the `email` tool still works on demand — that's gated separately).
        with patch.dict(os.environ, {**NYLAS_ENV, "EMAIL_AUTOREPLY": ""}, clear=False):
            config = GatewayConfig()
            _apply_env_overrides(config)
        enabled = Platform.EMAIL in config.platforms and config.platforms[Platform.EMAIL].enabled
        self.assertFalse(enabled)

        # With the opt-in flag, the channel comes up.
        with patch.dict(os.environ, {**NYLAS_ENV, "EMAIL_AUTOREPLY": "1"}, clear=False):
            config = GatewayConfig()
            _apply_env_overrides(config)
        self.assertTrue(config.platforms[Platform.EMAIL].enabled)
        self.assertEqual(config.platforms[Platform.EMAIL].extra["address"], "hermes@test.com")
        self.assertIn("api_uri", config.platforms[Platform.EMAIL].extra)

    def test_email_not_enabled_without_nylas(self):
        from gateway.config import GatewayConfig, Platform, _apply_env_overrides

        with patch.dict(os.environ, {"NYLAS_API_KEY": "", "NYLAS_GRANT_ID": "", "EMAIL_ADDRESS": "", "EMAIL_AUTOREPLY": "1"}, clear=False):
            config = GatewayConfig()
            _apply_env_overrides(config)
        enabled = Platform.EMAIL in config.platforms and config.platforms[Platform.EMAIL].enabled
        self.assertFalse(enabled)


class TestHelpers(unittest.TestCase):
    def test_strip_html(self):
        self.assertEqual(_strip_html("<p>Hi</p><b>there</b>"), "Hi\nthere")
        self.assertEqual(_strip_html("a<br>b"), "a\nb")

    def test_body_to_text_html_vs_plain(self):
        self.assertEqual(_body_to_text("<div>Pay <b>now</b></div>"), "Pay now")
        self.assertEqual(_body_to_text("just text"), "just text")
        self.assertEqual(_body_to_text(""), "")

    def test_addr_and_name_from_dict_and_list(self):
        self.assertEqual(_addr({"email": "A@B.com", "name": "A"}), "a@b.com")
        self.assertEqual(_addr([{"email": "X@Y.com"}]), "x@y.com")
        self.assertEqual(_name([{"email": "x@y.com", "name": "Xavier"}]), "Xavier")
        self.assertEqual(_addr([]), "")

    def test_headers_map(self):
        m = _headers_map([{"name": "Precedence", "value": "bulk"}])
        self.assertEqual(m["Precedence"], "bulk")
        self.assertEqual(_headers_map(None), {})

    def test_is_automated_sender(self):
        self.assertTrue(_is_automated_sender("noreply@shop.com", {}))
        self.assertTrue(_is_automated_sender("a@b.com", {"Precedence": "bulk"}))
        self.assertFalse(_is_automated_sender("amy@b.com", {}))


# --------------------------------------------------------------------------- NylasMail
class TestNylasMail(unittest.TestCase):
    def _mail(self, handler):
        return NylasMail(api_key="nyk", grant_id="g1", transport=httpx.MockTransport(handler))

    def test_list_unread_params(self):
        seen = {}

        def handler(req):
            seen["url"] = req.url
            return httpx.Response(200, json={"data": [{"id": "m1"}]})

        msgs = _run(self._mail(handler).list_unread(limit=10))
        self.assertEqual(seen["url"].params["unread"], "true")
        self.assertEqual(seen["url"].params["in"], "INBOX")
        self.assertEqual(seen["url"].params["limit"], "10")
        self.assertEqual(msgs[0]["id"], "m1")

    def test_send_json_and_returns_id(self):
        seen = {}

        def handler(req):
            seen["method"] = req.method
            seen["path"] = req.url.path
            seen["auth"] = req.headers["authorization"]
            seen["body"] = json.loads(req.content)
            return httpx.Response(200, json={"data": {"id": "sent-1"}})

        mid = _run(
            self._mail(handler).send(
                to=["u@x.com"], subject="Re: Hi", body="hello", reply_to_message_id="orig"
            )
        )
        self.assertEqual(mid, "sent-1")
        self.assertEqual(seen["method"], "POST")
        self.assertTrue(seen["path"].endswith("/messages/send"))
        self.assertEqual(seen["auth"], "Bearer nyk")
        self.assertEqual(seen["body"]["to"], [{"email": "u@x.com"}])
        self.assertEqual(seen["body"]["reply_to_message_id"], "orig")

    def test_send_inlines_small_attachment_base64(self):
        seen = {}

        def handler(req):
            seen["body"] = json.loads(req.content)
            return httpx.Response(200, json={"data": {"id": "s"}})

        _run(
            self._mail(handler).send(
                to=["u@x.com"], subject="s", body="b",
                attachments=[{"filename": "a.txt", "content_type": "text/plain", "content": b"hello"}],
            )
        )
        att = seen["body"]["attachments"][0]
        self.assertEqual(att["filename"], "a.txt")
        self.assertEqual(base64.b64decode(att["content"]), b"hello")

    def test_send_skips_oversized_attachment(self):
        seen = {}

        def handler(req):
            seen["body"] = json.loads(req.content)
            return httpx.Response(200, json={"data": {"id": "s"}})

        big = b"x" * (3 * 1024 * 1024 + 1)
        _run(self._mail(handler).send(to=["u@x.com"], subject="s", body="b",
             attachments=[{"filename": "big.bin", "content": big}]))
        self.assertNotIn("attachments", seen["body"])  # dropped, not inlined

    def test_mark_read_puts_unread_false(self):
        seen = {}

        def handler(req):
            seen["method"] = req.method
            seen["path"] = req.url.path
            seen["body"] = json.loads(req.content)
            return httpx.Response(200, json={"data": {"id": "m1"}})

        _run(self._mail(handler).mark_read("m1"))
        self.assertEqual(seen["method"], "PUT")
        self.assertTrue(seen["path"].endswith("/messages/m1"))
        self.assertEqual(seen["body"], {"unread": False})

    def test_download_attachment(self):
        seen = {}

        def handler(req):
            seen["path"] = req.url.path
            seen["mid"] = req.url.params.get("message_id")
            return httpx.Response(200, content=b"\x89PNGdata")

        data = _run(self._mail(handler).download_attachment("att-9", "m1"))
        self.assertEqual(data, b"\x89PNGdata")
        self.assertTrue(seen["path"].endswith("/attachments/att-9/download"))
        self.assertEqual(seen["mid"], "m1")

    def test_validate_true_false(self):
        self.assertTrue(_run(self._mail(lambda r: httpx.Response(200, json={"data": []})).validate()))
        self.assertFalse(_run(self._mail(lambda r: httpx.Response(401, json={"error": {"message": "no"}})).validate()))

    def test_error_raises(self):
        mail = self._mail(lambda r: httpx.Response(404, json={"error": {"message": "nope"}}))
        with self.assertRaises(NylasMailError):
            _run(mail.get_message("x"))


# --------------------------------------------------------------------------- adapter
class _FakeMail:
    """Records calls; stands in for NylasMail on the adapter."""

    def __init__(self):
        self.sent = []
        self.read = []
        self.messages = []
        self.attachments = {}

    async def list_unread(self, *, limit=25, folder="INBOX"):
        return list(self.messages)

    async def download_attachment(self, attachment_id, message_id):
        return self.attachments.get(attachment_id, b"")

    async def send(self, *, to, subject, body, reply_to_message_id=None, attachments=None):
        self.sent.append({"to": to, "subject": subject, "body": body,
                          "reply_to_message_id": reply_to_message_id, "attachments": attachments})
        return f"sent-{len(self.sent)}"

    async def mark_read(self, message_id):
        self.read.append(message_id)

    async def validate(self):
        return True

    async def aclose(self):
        pass


def _adapter(fake_mail=None):
    with patch.dict(os.environ, NYLAS_ENV, clear=False):
        a = EmailAdapter(PlatformConfig(enabled=True))
    a._mail = fake_mail or _FakeMail()
    a.handle_message = AsyncMock()
    a.build_source = MagicMock(return_value=MagicMock())
    return a


class TestDispatch(unittest.TestCase):
    def _msg(self, **kw):
        base = {
            "id": "m1", "sender_addr": "user@x.com", "sender_name": "User",
            "subject": "Help", "message_id": "m1", "in_reply_to": "m1",
            "body": "please help", "attachments": [], "date": "",
        }
        base.update(kw)
        return base

    def test_self_message_skipped(self):
        a = _adapter()
        _run(a._dispatch_message(self._msg(sender_addr="hermes@test.com")))
        a.handle_message.assert_not_called()

    def test_automated_skipped(self):
        a = _adapter()
        _run(a._dispatch_message(self._msg(sender_addr="noreply@x.com")))
        a.handle_message.assert_not_called()

    def test_allowlist_drops_outsiders(self):
        a = _adapter()
        with patch.dict(os.environ, {"EMAIL_ALLOWED_USERS": "friend@x.com"}, clear=False):
            _run(a._dispatch_message(self._msg(sender_addr="stranger@x.com")))
        a.handle_message.assert_not_called()

    def test_dispatch_builds_event_and_thread_context(self):
        a = _adapter()
        _run(a._dispatch_message(self._msg()))
        a.handle_message.assert_called_once()
        event = a.handle_message.call_args[0][0]
        self.assertIn("[Subject: Help]", event.text)
        self.assertIn("please help", event.text)
        self.assertEqual(a._thread_context["user@x.com"]["message_id"], "m1")


class TestFetch(unittest.TestCase):
    def test_fetch_dedups_marks_read_skips_automated(self):
        fake = _FakeMail()
        fake.messages = [
            {"id": "m1", "from": [{"email": "amy@x.com", "name": "Amy"}], "subject": "Hi", "body": "<p>hey</p>"},
            {"id": "m1", "from": [{"email": "amy@x.com"}], "subject": "dup", "body": "again"},  # duplicate id
            {"id": "m2", "from": [{"email": "noreply@x.com"}], "subject": "Receipt", "body": "x"},  # automated
        ]
        a = _adapter(fake)
        results = _run(a._fetch_new_messages())
        ids = [r["id"] for r in results]
        self.assertEqual(ids, ["m1"])  # dup dropped, automated dropped
        self.assertEqual(results[0]["body"], "hey")  # html stripped
        self.assertIn("m1", fake.read)  # handled msg marked read
        self.assertIn("m2", fake.read)  # automated also marked read (so it won't redeliver)

    def test_fetch_downloads_attachments(self):
        fake = _FakeMail()
        fake.attachments = {"att1": b"\xff\xd8\xffDATA"}  # jpeg-ish bytes
        fake.messages = [{
            "id": "m9", "from": [{"email": "amy@x.com"}], "subject": "pic", "body": "see attached",
            "attachments": [{"id": "att1", "filename": "photo.jpg", "content_type": "image/jpeg"}],
        }]
        a = _adapter(fake)
        with patch.object(email_mod, "cache_image_from_bytes", return_value="/cache/photo.jpg") as cache:
            results = _run(a._fetch_new_messages())
        cache.assert_called_once()
        self.assertEqual(results[0]["attachments"][0]["type"], "image")
        self.assertEqual(results[0]["attachments"][0]["path"], "/cache/photo.jpg")


class TestSendMethods(unittest.TestCase):
    def test_send_uses_re_subject_and_reply_id(self):
        a = _adapter()
        a._thread_context["user@x.com"] = {"subject": "Question", "message_id": "orig-1"}
        result = _run(a.send("user@x.com", "Here's the answer"))
        self.assertTrue(result.success)
        sent = a._mail.sent[0]
        self.assertEqual(sent["to"], ["user@x.com"])
        self.assertEqual(sent["subject"], "Re: Question")
        self.assertEqual(sent["reply_to_message_id"], "orig-1")

    def test_send_image_remote_url_goes_in_body(self):
        a = _adapter()
        _run(a.send_image("user@x.com", "https://img.com/p.jpg", "caption"))
        self.assertIn("https://img.com/p.jpg", a._mail.sent[0]["body"])

    def test_send_document_attaches_local_file(self):
        a = _adapter()
        with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as f:
            f.write(b"doc content")
            tmp = f.name
        try:
            result = _run(a.send_document("user@x.com", tmp, "here"))
        finally:
            os.unlink(tmp)
        self.assertTrue(result.success)
        atts = a._mail.sent[0]["attachments"]
        self.assertEqual(atts[0]["content"], b"doc content")

    def test_send_multiple_images_local_and_remote(self):
        a = _adapter()
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(b"\x89PNG")
            tmp = f.name
        try:
            _run(a.send_multiple_images("user@x.com", [(f"file://{tmp}", "local"), ("https://img/x.jpg", "remote")]))
        finally:
            os.unlink(tmp)
        sent = a._mail.sent[0]
        self.assertEqual(len(sent["attachments"]), 1)  # only the local file attached
        self.assertIn("Image: https://img/x.jpg", sent["body"])  # remote linked


if __name__ == "__main__":
    unittest.main()
