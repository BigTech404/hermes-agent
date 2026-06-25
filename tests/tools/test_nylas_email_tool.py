"""Tests for the multi-account Nylas email tool + the NylasMail management methods.

No network: NylasMail's HTTP is exercised against an httpx MockTransport, and the tool's
actions run against a FakeMail injected in place of the real client. Covers the account
resolver, the action dispatch, and the "no delete" guarantee.
"""

import asyncio
import json
import os
import unittest
from unittest.mock import patch

import httpx

from gateway.platforms._nylas_mail import NylasMail
import tools.nylas_email_tool as et

ENV = {
    "NYLAS_API_KEY": "nyk_test",
    "NYLAS_GRANT_ID": "grant-hermes",
    "NYLAS_ACCOUNTS": "work:grant-work, personal:grant-personal",
}


def _run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------- resolver
class TestResolver(unittest.TestCase):
    def test_account_map_and_default(self):
        with patch.dict(os.environ, ENV, clear=False):
            m = et._account_map()
            self.assertEqual(m["hermes"], "grant-hermes")
            self.assertEqual(m["work"], "grant-work")
            self.assertEqual(m["personal"], "grant-personal")
            self.assertEqual(et._default_account_name(m), "hermes")

    def test_resolve_named_and_default(self):
        with patch.dict(os.environ, ENV, clear=False):
            self.assertEqual(et._resolve("work"), ("grant-work", "work"))
            self.assertEqual(et._resolve(None), ("grant-hermes", "hermes"))
            self.assertEqual(et._resolve("WORK"), ("grant-work", "work"))  # case-insensitive

    def test_resolve_unknown_raises(self):
        with patch.dict(os.environ, ENV, clear=False):
            with self.assertRaises(ValueError):
                et._resolve("nope")

    def test_default_falls_back_to_first_when_no_own_inbox(self):
        env = {"NYLAS_API_KEY": "k", "NYLAS_ACCOUNTS": "work:g1"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(et._resolve(None), ("g1", "work"))

    def test_check_requirements(self):
        with patch.dict(os.environ, {"NYLAS_API_KEY": "", "NYLAS_GRANT_ID": "", "NYLAS_ACCOUNTS": ""}, clear=True):
            self.assertFalse(et.check_email_requirements())
        with patch.dict(os.environ, ENV, clear=False):
            self.assertTrue(et.check_email_requirements())


# --------------------------------------------------------------------------- fake mail
class FakeMail:
    def __init__(self):
        self.sent, self.drafts, self.updates = [], [], []
        self.messages, self.folders = {}, []

    async def list_messages(self, *, limit=10, folder=None, unread=None, search_query=None):
        vals = list(self.messages.values())
        if folder is not None:
            vals = [m for m in vals if folder in (m.get("folders") or [])]
        if unread is not None:
            vals = [m for m in vals if bool(m.get("unread")) is unread]
        if search_query:
            q = search_query.lower()
            vals = [m for m in vals if q in (m.get("subject", "") + m.get("snippet", "")).lower()]
        return vals[:limit]

    async def get_message(self, mid):
        return self.messages[mid]

    async def list_folders(self):
        return self.folders

    async def create_draft(self, *, to, subject, body, cc=None, bcc=None):
        self.drafts.append({"to": to, "subject": subject, "body": body})
        return {"id": "draft-1"}

    async def update_message(self, mid, *, folders=None, unread=None, starred=None):
        self.updates.append({"id": mid, "folders": folders, "unread": unread, "starred": starred})
        return {"id": mid}

    async def send(self, *, to, subject, body, reply_to_message_id=None, attachments=None):
        self.sent.append({"to": to, "subject": subject, "body": body, "reply": reply_to_message_id})
        return "sent-1"

    async def aclose(self):
        pass


def _seeded() -> FakeMail:
    fake = FakeMail()
    fake.messages = {
        "m1": {"id": "m1", "from": [{"email": "amy@x.com", "name": "Amy"}], "subject": "Invoice 42",
               "snippet": "please pay", "body": "<p>Please <b>pay</b>.</p>", "folders": ["INBOX"], "unread": True},
    }
    fake.folders = [{"id": "Archive", "name": "Archive"}, {"id": "INBOX", "name": "Inbox", "unread_count": 1}]
    return fake


class TestToolActions(unittest.TestCase):
    def _call(self, args, fake=None):
        fake = fake or _seeded()
        with patch.dict(os.environ, ENV, clear=False), patch.object(et, "_mail", return_value=fake):
            return json.loads(_run(et.nylas_email_tool(args))), fake

    def test_accounts_action(self):
        with patch.dict(os.environ, ENV, clear=False):
            res = json.loads(_run(et.nylas_email_tool({"action": "accounts"})))
        self.assertTrue(res["success"])
        self.assertEqual(set(res["accounts"]), {"hermes", "work", "personal"})
        self.assertEqual(res["default"], "hermes")

    def test_list(self):
        res, _ = self._call({"action": "list"})
        self.assertTrue(res["success"])
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["messages"][0]["subject"], "Invoice 42")

    def test_read_strips_html(self):
        res, _ = self._call({"action": "read", "message_id": "m1"})
        body = res["message"]["body"]
        self.assertIn("Please", body)
        self.assertIn("pay", body)
        self.assertNotIn("<", body)  # html stripped

    def test_search(self):
        res, _ = self._call({"action": "search", "query": "invoice"})
        self.assertEqual(res["count"], 1)

    def test_send_from_chosen_account(self):
        fake = _seeded()
        captured = {}

        def fake_mail(grant):
            captured["grant"] = grant
            return fake

        with patch.dict(os.environ, ENV, clear=False), patch.object(et, "_mail", side_effect=fake_mail):
            res = json.loads(_run(et.nylas_email_tool(
                {"action": "send", "account": "work", "to": ["x@y.com"], "subject": "Hi", "body": "yo"}
            )))
        self.assertTrue(res["success"])
        self.assertEqual(res["account"], "work")
        self.assertEqual(captured["grant"], "grant-work")  # routed to the right mailbox
        self.assertEqual(fake.sent[0]["to"], ["x@y.com"])

    def test_send_requires_to_and_body(self):
        res, _ = self._call({"action": "send", "subject": "no body"})
        self.assertIn("error", res)

    def test_draft(self):
        res, fake = self._call({"action": "draft", "to": "a@b.com", "body": "draft me"})
        self.assertTrue(res["success"])
        self.assertEqual(fake.drafts[0]["body"], "draft me")

    def test_folders(self):
        res, _ = self._call({"action": "folders"})
        ids = [f["id"] for f in res["folders"]]
        self.assertEqual(set(ids), {"Archive", "INBOX"})

    def test_move(self):
        res, fake = self._call({"action": "move", "message_id": "m1", "folders": ["Archive"]})
        self.assertTrue(res["success"])
        self.assertEqual(fake.updates[0]["folders"], ["Archive"])

    def test_mark(self):
        res, fake = self._call({"action": "mark", "message_id": "m1", "unread": False})
        self.assertTrue(res["success"])
        self.assertIs(fake.updates[0]["unread"], False)

    def test_unknown_account_is_clean_error(self):
        res, _ = self._call({"action": "list", "account": "nope"})
        self.assertIn("error", res)

    def test_no_delete_action(self):
        enum = et.EMAIL_SCHEMA["parameters"]["properties"]["action"]["enum"]
        self.assertNotIn("delete", enum)
        res, _ = self._call({"action": "delete", "message_id": "m1"})
        self.assertIn("error", res)


# --------------------------------------------------------------------------- NylasMail mgmt methods
class TestNylasMailManagement(unittest.TestCase):
    def _mail(self, handler):
        return NylasMail(api_key="k", grant_id="g", transport=httpx.MockTransport(handler))

    def test_list_messages_search_param(self):
        seen = {}

        def handler(req):
            seen["url"] = req.url
            return httpx.Response(200, json={"data": []})

        _run(self._mail(handler).list_messages(limit=5, folder="INBOX", search_query="from:amy"))
        self.assertEqual(seen["url"].params["limit"], "5")
        self.assertEqual(seen["url"].params["in"], "INBOX")
        self.assertEqual(seen["url"].params["search_query_native"], "from:amy")

    def test_update_message_puts_only_folders(self):
        seen = {}

        def handler(req):
            seen["method"] = req.method
            seen["body"] = json.loads(req.content)
            return httpx.Response(200, json={"data": {"id": "m1"}})

        _run(self._mail(handler).update_message("m1", folders=["Archive"]))
        self.assertEqual(seen["method"], "PUT")
        self.assertEqual(seen["body"], {"folders": ["Archive"]})  # unread/starred dropped

    def test_list_folders_and_create_draft(self):
        def handler(req):
            if req.url.path.endswith("/folders"):
                return httpx.Response(200, json={"data": [{"id": "INBOX", "name": "Inbox"}]})
            return httpx.Response(200, json={"data": {"id": "draft-9"}})

        folders = _run(self._mail(handler).list_folders())
        self.assertEqual(folders[0]["id"], "INBOX")
        draft = _run(self._mail(handler).create_draft(to=["a@b.com"], subject="s", body="b"))
        self.assertEqual(draft["id"], "draft-9")


if __name__ == "__main__":
    unittest.main()
