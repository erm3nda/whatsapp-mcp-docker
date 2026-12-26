import importlib.util
import json
import socket
import time
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from http.server import ThreadingHTTPServer
from unittest.mock import patch

ROOT = Path(__file__).parent
import sys
sys.path.insert(0, str(ROOT / "whatsapp-mcp-server"))
import dashboard_hooks
spec = importlib.util.spec_from_file_location("qr_server", ROOT / "qr-server.py")
qr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qr)


class DashboardRoutesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Path(self.tmp.name)
        db_path = self.store / "messages.db"
        with closing(sqlite3.connect(db_path)) as db:
            db.execute("CREATE TABLE chats(jid TEXT PRIMARY KEY,name TEXT,last_message_time TEXT)")
            db.execute("""CREATE TABLE messages(
                id TEXT,chat_jid TEXT,content TEXT,timestamp TEXT,is_from_me INTEGER,
                media_type TEXT,filename TEXT,raw_message BLOB)""")
            db.executemany("INSERT INTO chats VALUES(?,?,?)", [("a","A","x"),("b","B","y")])
            db.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)", [
                (str(i),"a","synthetic",f"2026-01-0{i+1} 10:00:00",0,None,None,b"") for i in range(3)])
            db.commit()
        dashboard_hooks.init_db(str(db_path))
        qr.mcp_client_registry.init_registry(str(db_path), "streamable-http", True)
        media = self.store / "media"
        media.mkdir()
        for i in range(25):
            (media / f"image-{i:02}.jpg").write_bytes(b"synthetic-image")
        (self.store / "session.db").write_bytes(b"do not serve")
        self.patch_store = patch.object(qr, "STORE_DIR", self.store)
        self.patch_media = patch.object(qr, "MEDIA_DIR", self.store)
        self.patch_db = patch.object(qr, "DB_PATH", db_path)
        self.patch_host = patch.object(qr, "WEB_HOST", "127.0.0.1")
        self.patch_token = patch.object(qr, "WEB_TOKEN", "")
        for p in (self.patch_store, self.patch_media, self.patch_db, self.patch_host, self.patch_token): p.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), qr.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        for p in (self.patch_store, self.patch_media, self.patch_db, self.patch_host, self.patch_token): p.stop()
        self.tmp.cleanup()

    def request(self, path, method="GET", body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type":"application/json"} if data else {})
        with urllib.request.urlopen(req) as r:
            return r.status, r.read(), r.headers.get_content_type()

    def request_with_headers(self, path, headers):
        req = urllib.request.Request(self.base + path, headers=headers)
        with urllib.request.urlopen(req) as r:
            return r.status, r.read(), r.headers

    def test_connection_status_and_qr_indicators(self):
        state={"available":True,"paired":False,"connected":False,"login_in_progress":False}
        with patch.object(qr,"_bridge_status",return_value=state):
            status,body,_=self.request("/api/connection")
            self.assertEqual(status,200);self.assertEqual(json.loads(body),state)
        _,page,_=self.request("/qr")
        self.assertIn(b"qr-disconnected",page);self.assertIn(b"connection-state",page)
        self.assertIn(b".text()).trim()",page)

    def test_routes_dashboard_gallery_pagination_and_sensitive_file_guard(self):
        for route in ("/", "/dashboard", "/qr", "/hooks", "/galeria", "/mcp-panel"):
            status, body, ctype = self.request(route)
            self.assertEqual(status, 200)
            self.assertIn("text/html", ctype)
            self.assertIn(b"WhatsApp MCP", body)
        _, body, _ = self.request("/api/dashboard")
        self.assertEqual(json.loads(body), {"chats":2,"messages":3,"files":25,"media":25})
        _, body, _ = self.request("/api/gallery?page=0&type=image")
        first = json.loads(body)
        self.assertEqual((len(first["items"]), first["total"], first["more"]), (24,25,True))
        _, body, _ = self.request("/api/gallery?page=1&type=image")
        second = json.loads(body)
        self.assertEqual((len(second["items"]), second["more"]), (1,False))
        with self.assertRaises(urllib.error.HTTPError) as err:
            self.request("/media/session.db")
        self.assertEqual(err.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError):
            self.request("/media/../messages.db")

    def test_mcp_catalog_unavailable_and_separate_protocol_path(self):
        _, body, _ = self.request("/api/mcp-catalog")
        self.assertEqual(json.loads(body), {"available": False, "routes": [], "tools": []})
        with self.assertRaises(urllib.error.HTTPError) as err:
            self.request("/mcp")
        self.assertEqual(err.exception.code, 404)

    def test_panel_saves_local_hook_without_request_or_dns(self):
        with patch("dashboard_hooks._urlopen_no_redirect") as deliver:
            status, body, _ = self.request("/api/hooks", method="POST", body={
                "event_name": "group.created", "url": "http://127.0.0.1:8123/fixture",
                "secret": "", "enabled": True})
            self.assertEqual(status, 201)
            self.assertTrue(json.loads(body)["id"])
            deliver.assert_not_called()
        _, body, _ = self.request("/api/hooks")
        self.assertIn("http://127.0.0.1:8123/fixture", body.decode())

    def test_gallery_capability_mime_range_download_and_missing_files(self):
        with closing(sqlite3.connect(self.store / "messages.db")) as db:
            db.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)", [
                ("missing-video","a","","2026-03-01 09:00:00",0,"video","unavailable.mp4",b""),
                ("missing-audio","b","","2026-03-01 09:01:00",0,"audio","",b""),
            ])
            db.commit()
        _, body, _ = self.request("/api/gallery?page=0&type=video")
        unavailable = json.loads(body)
        self.assertEqual(unavailable["not_downloaded"], 1)
        self.assertFalse(unavailable["items"][0]["available"])
        self.assertIn("No descargado localmente", unavailable["items"][0]["status"])
        self.assertNotIn("url", unavailable["items"][0])

        _, body, _ = self.request("/api/gallery?page=0&type=image")
        item = json.loads(body)["items"][0]
        self.assertTrue(item["available"])
        self.assertNotIn(str(self.store), json.dumps(item))
        self.assertRegex(item["url"], r"^/media/[a-f0-9]{32}\?cap=[a-f0-9]{64}$")
        status, content, headers = self.request_with_headers(item["url"], {})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "image/jpeg")
        self.assertIn("inline", headers["Content-Disposition"])
        status, part, headers = self.request_with_headers(item["url"], {"Range":"bytes=1-3"})
        self.assertEqual((status, len(part), headers["Content-Range"]), (206, 3, f"bytes 1-3/15"))
        status, _, headers = self.request_with_headers(item["download_url"], {})
        self.assertEqual(status, 200)
        self.assertIn("attachment", headers["Content-Disposition"])

        from urllib.parse import urlsplit, parse_qs
        parts = urlsplit(item["url"])
        query = parse_qs(parts.query)
        with self.assertRaises(urllib.error.HTTPError) as err:
            self.request(f"{parts.path}?cap=wrong")
        self.assertEqual(err.exception.code, 404)

    def test_recent_chat_activity_and_expansion_are_read_only(self):
        _, body, _ = self.request("/api/recent-chats?limit=20")
        initial = json.loads(body)["items"]
        self.assertEqual(initial[0]["name"], "A")
        self.assertEqual(initial[0]["snippet"], "synthetic")
        self.assertNotIn('"jid"', body.decode())
        chat_id = initial[0]["id"]
        with closing(sqlite3.connect(self.store / "messages.db")) as db:
            db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)",
                       ("synthetic-new","b","a newer synthetic activity","2027-01-01 12:34:00",0,None,None,b""))
            db.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)", [
                (f"extra-{i}","b",f"expanded sample {i}",f"2027-01-01 12:{i:02}:00",0,None,None,b"")
                for i in range(6)])
            db.commit()
        _, body, _ = self.request("/api/recent-chats?limit=20")
        updated = json.loads(body)["items"]
        self.assertEqual(updated[0]["name"], "B")
        self.assertEqual(updated[0]["snippet"], "a newer synthetic activity")
        updated_id = updated[0]["id"]
        _, body, _ = self.request("/api/chat-messages?id="+updated_id)
        messages = json.loads(body)["items"]
        self.assertEqual(len(messages), 5)
        self.assertNotIn('"chat_jid"', body.decode())
        self.assertNotIn("synthetic-session", body.decode())
        self.assertNotIn("send_message", body.decode())
        with self.assertRaises(urllib.error.HTTPError) as err:
            self.request("/api/chat-messages?id=invalid")
        self.assertEqual(err.exception.code, 404)

    def test_mcp_client_api_is_compact_and_does_not_expose_session_id(self):
        qr.mcp_client_registry.sync_sessions(str(self.store / "messages.db"), {
            "secret-synthetic-session-id": {"name":"Fixture Client","version":"1.0"}})
        _, body, _ = self.request("/api/mcp-clients")
        clients = json.loads(body)
        self.assertEqual(clients["clients"][0]["name"], "Fixture Client")
        self.assertEqual(clients["clients"][0]["version"], "1.0")
        self.assertNotIn("secret-synthetic-session-id", body.decode())
        self.assertNotIn("last_activity", body.decode())

    def test_hooks_crud_persistence_and_no_delivery_in_ui_tests(self):
        status, body, _ = self.request("/api/hooks", "POST", {
            "event_name":"message.received", "url":"https://8.8.8.8/hook",
            "secret":"test-secret", "enabled":True})
        self.assertEqual(status, 201)
        hook_id = json.loads(body)["id"]
        _, body, _ = self.request("/api/hooks")
        listing = json.loads(body)
        entry = next(h for h in listing if h["id"] == hook_id)
        self.assertTrue(entry["has_secret"])
        self.assertNotIn("test-secret", body.decode())
        self.request("/api/hooks/" + hook_id, "PATCH", {"enabled":False})
        self.request("/api/hooks/" + hook_id, "PUT", {
            "event_name":"message.sent","url":"https://8.8.8.8/changed",
            "secret":"","enabled":True})
        _, body, _ = self.request("/api/hooks")
        updated = next(h for h in json.loads(body) if h["id"] == hook_id)
        self.assertEqual(updated["event_name"], "message.sent")
        self.assertTrue(updated["has_secret"])
        self.request("/api/hooks/" + hook_id, "DELETE")
        _, body, _ = self.request("/api/hooks")
        self.assertNotIn(hook_id, {x["id"] for x in json.loads(body)})

    def test_live_hook_monitor_roundtrip_full_payload_and_multiple_events(self):
        path = str(self.store / "messages.db")
        _, html, _ = self.request("/hooks")
        self.assertIn(b'id="received-events"', html)
        self.assertIn(b'new WebSocket', html)
        self.assertIn(b'/hooks/test', html)
        payload = {"event": "message.received", "message_type": "text",
                   "message_id": "private-message-id", "phone": "private-phone",
                   "text": "synthetic message", "nested": {"array": [1, {"ok": True}] }}
        # No subscribers: receive without persisting or dispatching.
        self.request("/api/hooks/test", "POST", payload)
        self.request("/api/hooks", "POST", {"event_name":"message.received",
                      "url": self.base + "/api/hooks/test", "enabled": True})
        def connect_ws():
            sock = socket.create_connection(("127.0.0.1", self.server.server_port), timeout=3)
            request = ("GET /api/hooks/live HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.server.server_port}\r\n"
                f"Origin: {self.base}\r\n"
                "Connection: Upgrade\r\nUpgrade: websocket\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n")
            sock.sendall(request.encode())
            response = bytearray()
            while not response.endswith(b"\r\n\r\n"):
                response.extend(sock.recv(1))
            self.assertIn(b"101 Switching Protocols", response)
            self.assertIn(b"s3pPLMBiTxaQ9kYGzzhZRbK+xOo=", response)
            return sock
        with connect_ws() as first, connect_ws() as second:
            # There is no replay of the previously received event.
            first.settimeout(0.25)
            with self.assertRaises(socket.timeout):
                first.recv(1)
            first.settimeout(3)
            self.assertEqual(dashboard_hooks.enqueue(path, "message.received", payload, "event-2"), 1)
            self.assertTrue(dashboard_hooks.deliver_one(path))
            self.assertFalse(dashboard_hooks.deliver_one(path))
            for sock in (first, second):
                opcode, size = qr._read_exact(sock, 2)
                self.assertEqual(opcode, 0x81)
                if size == 126:
                    size = int.from_bytes(qr._read_exact(sock, 2), "big")
                data = qr._read_exact(sock, size)
                self.assertEqual(json.loads(data)["event_name"], "message.received")
                self.assertEqual(json.loads(data)["details"], payload)
            next_payload={**payload,"text":"second synthetic message"}
            self.request("/hooks/test", "POST", next_payload)
            for sock in (first,second):
                opcode,size=qr._read_exact(sock,2)
                self.assertEqual(opcode,0x81)
                if size==126:size=int.from_bytes(qr._read_exact(sock,2),"big")
                self.assertEqual(json.loads(qr._read_exact(sock,size))["details"],next_payload)
                # Masked, empty close frame.
                sock.sendall(b"\x88\x80ABCD")
                self.assertEqual(qr._read_exact(sock, 2), b"\x88\x00")
        with dashboard_hooks.connect(path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM webhook_outbox").fetchone()[0], 0)
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='webhook_received_events'").fetchone())
        with self.assertRaises(urllib.error.HTTPError) as err:
            self.request("/api/hooks/test", "POST", {"event": "not-a-real-event"})
        self.assertEqual(err.exception.code, 400)
        with self.assertRaises(urllib.error.HTTPError) as err:
            self.request("/api/hooks/live")
        self.assertEqual(err.exception.code, 400)

    def test_bad_host_and_untrusted_origin_blocked(self):
        req = urllib.request.Request(self.base + "/api/dashboard", headers={"Host":"attacker.example"})
        with self.assertRaises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req)
        self.assertEqual(err.exception.code, 401)
        req = urllib.request.Request(self.base + "/api/hooks", data=b"{}", method="POST",
                                     headers={"Content-Type":"application/json","Origin":"http://evil.example"})
        with self.assertRaises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req)
        self.assertEqual(err.exception.code, 403)

    def test_existing_qr_code_and_pairing_controls_keep_routes(self):
        qr._latest["code"] = "synthetic-qr"
        _, body, _ = self.request("/code")
        self.assertEqual(body.decode(), "synthetic-qr")
        _, png, kind = self.request("/qr.png")
        self.assertEqual(kind, "image/png")
        self.assertTrue(png.startswith(b"\x89PNG"))
        with patch.object(qr, "_bridge_post", return_value=(200, b'{"success":true,"message":"ok"}')) as post:
            status, body, _ = self.request("/start", "POST")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["success"], True)
            self.assertEqual(post.call_args.args[0], "/login")
            self.assertEqual(qr._latest["code"], "")
            qr._latest["code"] = "synthetic-qr"
            self.request("/stop", "POST")
            self.assertEqual(post.call_args.args[0], "/logout")
            self.assertEqual(qr._latest["code"], "")

    def test_non_loopback_bind_requires_token(self):
        with patch.object(qr, "WEB_HOST", "0.0.0.0"), patch.object(qr, "WEB_TOKEN", "synthetic-token"):
            req = urllib.request.Request(self.base + "/api/dashboard", headers={"Host":"192.0.2.15:18765"})
            with self.assertRaises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(req)
            self.assertEqual(err.exception.code, 401)
            req = urllib.request.Request(self.base + "/api/dashboard", headers={
                "Host":"192.0.2.15:18765", "Authorization":"Bearer synthetic-token"})
            with urllib.request.urlopen(req) as response:
                self.assertEqual(response.status, 200)
        req = urllib.request.Request(self.base + "/api/hooks", data=b"{}", method="POST",
                                     headers={"Content-Type":"application/json","Origin":"http://evil.example"})
        with self.assertRaises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req)
        self.assertEqual(err.exception.code, 403)


if __name__ == "__main__":
    unittest.main()
