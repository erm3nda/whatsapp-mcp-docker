import json
import sqlite3
from contextlib import closing
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import dashboard_hooks as hooks


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "registry.sqlite")
        with patch.object(hooks, "validate_url", side_effect=lambda u: u):
            hooks.init_db(self.db, "https://example.org/hook", "never-return-this")

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, event="message.received", url="https://example.org/hook", secret=""):
        with patch.object(hooks, "validate_url", side_effect=lambda u: u):
            return hooks.save_hook(self.db, {"event_name": event, "url": url, "secret": secret, "enabled": True})

    def test_idempotent_legacy_migration_and_secret_redaction(self):
        with patch.object(hooks, "validate_url", side_effect=lambda u: u):
            hooks.init_db(self.db, "https://example.org/hook", "never-return-this")
            hooks.init_db(self.db, "https://example.org/hook", "never-return-this")
        entries = hooks.list_hooks(self.db)
        self.assertEqual(len(entries), 2)
        self.assertTrue(all("secret" not in item for item in entries))
        self.assertTrue(all(item["has_secret"] for item in entries))

    def test_multiple_destinations_and_deduplication(self):
        first = self.add("group.created")
        second = self.add("group.created")
        payload = {"event": "group.created"}
        self.assertEqual(hooks.enqueue(self.db, "group.created", payload, "group:g1"), 2)
        self.assertEqual(hooks.enqueue(self.db, "group.created", payload, "group:g1"), 0)
        with hooks.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM webhook_outbox").fetchone()[0], 2)
            self.assertEqual({r[0] for r in db.execute("SELECT webhook_id FROM webhook_outbox")},
                             {first, second})

    def test_failure_isolated_and_retry_then_success(self):
        self.add("group.created")
        hooks.enqueue(self.db, "group.created", {"event": "group.created"}, "x")
        with patch("dashboard_hooks._urlopen_no_redirect", side_effect=OSError("offline")):
            self.assertTrue(hooks.deliver_one(self.db))
        with hooks.connect(self.db) as db:
            row = db.execute("SELECT attempts,next_attempt FROM webhook_outbox").fetchone()
            self.assertEqual(row["attempts"], 1)
            db.execute("UPDATE webhook_outbox SET next_attempt=0")
        class Response:
            status = 204
            def __enter__(self): return self
            def __exit__(self, *args): pass
        with patch("dashboard_hooks._urlopen_no_redirect", return_value=Response()) as send:
            self.assertTrue(hooks.deliver_one(self.db))
            self.assertEqual(send.call_count, 1)
        with hooks.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM webhook_outbox").fetchone()[0], 0)

    def test_validation_and_toggle_delete(self):
        for url in ("http://127.0.0.1/hook", "http://localhost:9000/hook",
                    "http://192.168.1.3/hook", "http://10.0.0.2/hook",
                    "http://[::1]:9000/hook", "http://host.internal/hook",
                    "http://example.invalid/hook"):
            self.assertEqual(hooks.validate_url(url), url)
        for url in ("ftp://localhost/file", "http://", "http://localhost:999999/",
                    "http://localhost:bad/", "http://white space/hook"):
            with self.assertRaises(ValueError, msg=url):
                hooks.validate_url(url)
        hook_id = self.add()
        self.assertTrue(hooks.set_enabled(self.db, hook_id, False))
        self.assertEqual(hooks.enqueue(self.db, "message.received", {}, "disabled"), 1)  # legacy active destination
        hooks.delete_hook(self.db, hook_id)
        self.assertNotIn(hook_id, {x["id"] for x in hooks.list_hooks(self.db)})

    def test_local_receiver_gets_only_enqueued_synthetic_delivery(self):
        received = []
        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self):
                data = self.rfile.read(int(self.headers["Content-Length"]))
                received.append((self.path, json.loads(data)))
                self.send_response(204)
                self.end_headers()
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/synthetic"
            with patch("socket.getaddrinfo", side_effect=AssertionError("DNS during save")):
                hooks.save_hook(self.db, {"event_name": "group.created", "url": url, "enabled": True})
            self.assertEqual(received, [])
            payload = {"event": "group.created", "fixture": "synthetic"}
            self.assertEqual(hooks.enqueue(self.db, "group.created", payload, "local-test"), 1)
            self.assertTrue(hooks.deliver_one(self.db))
            self.assertEqual(received, [("/synthetic", payload)])
            self.assertFalse(hooks.deliver_one(self.db))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_query_tokens_are_redacted_and_preserved_on_edit(self):
        hook_id = self.add("group.created", "https://8.8.8.8/hook?token=private")
        public = next(item for item in hooks.list_hooks(self.db) if item["id"] == hook_id)
        self.assertNotIn("private", public["url"])
        self.assertTrue(public["url_redacted"])
        with patch.object(hooks, "validate_url", side_effect=lambda u: u):
            hooks.save_hook(self.db, {"event_name":"group.created","url":public["url"],
                                      "secret":"","enabled":True}, hook_id)
        with hooks.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT url FROM webhooks WHERE id=?", (hook_id,)).fetchone()[0],
                             "https://8.8.8.8/hook?token=private")
        credential_db = str(Path(self.tmp.name) / "legacy-credentials.sqlite")
        hooks.init_db(credential_db, "https://user:password@8.8.8.8/hook")
        public_legacy = hooks.list_hooks(credential_db)
        self.assertNotIn("password", json.dumps(public_legacy))
        self.assertNotIn("user@", json.dumps(public_legacy))

    def test_old_outbox_schema_migrates_idempotently(self):
        legacy = str(Path(self.tmp.name) / "legacy.sqlite")
        with closing(sqlite3.connect(legacy)) as db, db:
            db.execute("CREATE TABLE webhook_outbox(message_id TEXT,chat_jid TEXT,payload TEXT,attempts INTEGER,next_attempt REAL,PRIMARY KEY(message_id,chat_jid))")
            db.execute("INSERT INTO webhook_outbox VALUES('m','c',?,2,0)",
                       (json.dumps({"event":"message.received","message_id":"m"}),))
        with patch.object(hooks, "validate_url", side_effect=lambda u: u):
            hooks.init_db(legacy, "https://example.org/hook")
            hooks.init_db(legacy, "https://example.org/hook")
        with hooks.connect(legacy) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM webhook_outbox").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT attempts FROM webhook_outbox").fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
