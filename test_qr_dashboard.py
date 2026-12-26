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
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).parent
import sys
sys.path.insert(0, str(ROOT / "whatsapp-mcp-server"))
import dashboard_hooks
import whatsapp_bridge as bridge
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
            db.execute("CREATE TABLE contacts(jid TEXT PRIMARY KEY,name TEXT,phone_number TEXT)")
            db.execute("CREATE TABLE lid_mappings(lid_jid TEXT PRIMARY KEY,phone_jid TEXT NOT NULL)")
            db.executemany("INSERT INTO chats VALUES(?,?,?)", [("a","A","x"),("b","B","y")])
            db.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)", [
                (str(i),"a","synthetic",f"2026-01-0{i+1} 10:00:00",0,None,None,b"") for i in range(3)])
            db.commit()
        dashboard_hooks.init_db(str(db_path))
        qr.mcp_client_registry.init_registry(str(db_path), "streamable-http", True)
        media = self.store / "media"
        media.mkdir()
        fixture_png=b"\x89PNG\r\n\x1a\n"+b"\x00"*8+b"IEND\xaeB`\x82"
        for i in range(25):
            (media / f"image-{i:02}.png").write_bytes(fixture_png)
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
        state={"available":True,"paired":False,"connected":False,"login_in_progress":False,"account_phone":None}
        with patch.object(qr,"_bridge_status",return_value=state):
            status,body,_=self.request("/api/connection")
            self.assertEqual(status,200);self.assertEqual(json.loads(body),state)
        _,page,_=self.request("/qr")
        self.assertIn(b"qr-disconnected",page);self.assertIn(b"connection-state",page)
        self.assertIn(b"account-phone",page);self.assertIn("Número no disponible".encode(),page)
        self.assertIn(b".text()).trim()",page)
        self.assertIn(b"setInterval(refreshConnection,2500)",page)

    def test_summary_has_no_graphs_and_keeps_numeric_counters_and_recent_chats(self):
        _, body, _ = self.request("/dashboard")
        html = body.decode()
        self.assertIn('id="metrics"', html)
        self.assertIn("Chats recientes", html)
        self.assertNotIn("chart-grid", html)
        self.assertNotIn("drawCharts", html)
        _, body, _ = self.request("/api/dashboard")
        self.assertEqual(json.loads(body)["messages"], 3)

    def test_local_delete_ui_is_per_item_confirmed_and_ajax_only(self):
        _, body, _ = self.request("/mensajes")
        html = body.decode()
        self.assertIn("confirm(confirmation)", html)
        self.assertIn("SQLite local de WhatsApp MCP", html)
        self.assertIn("No se borrar" + chr(225) + " nada en WhatsApp", html)
        self.assertIn("method:'DELETE'", html)
        self.assertIn("schedulePeriodicRefresh(()=>dataPage(kind,page))", html)
        self.assertNotIn("location.reload", html)

    def test_authenticated_account_phone_not_contacts_and_session_changes(self):
        # The authenticated device JID is the source. Contact entries are
        # intentionally unrelated and are never consulted by this API.
        first = SimpleNamespace(JID=SimpleNamespace(
            User="14155550123", Server="s.whatsapp.net"))
        second = SimpleNamespace(JID=SimpleNamespace(
            User="442079460123", Server="s.whatsapp.net"))
        contacts = {"phone_number": "19995550111"}
        self.assertNotEqual(first.JID.User, contacts["phone_number"])
        client = SimpleNamespace(me=first)
        with patch.object(bridge, "_client", client), \
             patch.object(bridge, "_connected", True), \
             patch.object(bridge, "_is_paired", return_value=True):
            self.assertEqual(bridge.status()["account_phone"], "+14155550123")
            client.me = second
            self.assertEqual(bridge.status()["account_phone"], "+442079460123")
            with patch.object(bridge, "_connected", False):
                self.assertIsNone(bridge.status()["account_phone"])
            self.assertIsNone(bridge.status_for_peer("203.0.113.8")["account_phone"])
            self.assertEqual(
                bridge.status_for_peer("127.0.0.1")["account_phone"],
                "+442079460123",
            )

    def test_account_phone_requires_verified_phone_jid(self):
        invalid_devices = (
            SimpleNamespace(JID=SimpleNamespace(User="14155550123", Server="lid")),
            SimpleNamespace(JID=SimpleNamespace(User="not-a-number", Server="s.whatsapp.net")),
            SimpleNamespace(JID=SimpleNamespace(User="123456", Server="s.whatsapp.net")),
            SimpleNamespace(JID=None),
            None,
        )
        for device in invalid_devices:
            with self.subTest(device=device):
                self.assertIsNone(bridge._verified_account_phone(device))

    def test_connection_api_drops_unverified_or_disconnected_account_phone(self):
        for state, expected in (
            ({"available": True, "paired": True, "connected": False,
              "login_in_progress": False, "account_phone": "+14155550123"}, None),
            ({"available": True, "paired": True, "connected": True,
              "login_in_progress": False, "account_phone": "not-verified"}, None),
            ({"available": True, "paired": True, "connected": True,
              "login_in_progress": False, "account_phone": "+14155550123"}, "+14155550123"),
        ):
            with self.subTest(state=state), patch.object(qr, "_bridge_status", return_value=state):
                _, body, _ = self.request("/api/connection")
                self.assertEqual(json.loads(body)["account_phone"], expected)

    def test_protocol_filter_uses_protobuf_and_keeps_unknown_sender_and_captionless_media(self):
        from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message
        chat = "fixture-unidentified@lid"
        protocol = Message()
        protocol.protocolMessage.type = 5
        protocol_raw = protocol.SerializeToString()
        image = Message()
        image.imageMessage.caption = ""
        image_raw = image.SerializeToString()
        with closing(sqlite3.connect(self.store / "messages.db")) as db:
            db.execute("INSERT INTO chats VALUES(?,?,?)", (chat, "", "ignored"))
            db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)",
                       ("protocol-only", chat, "", "2027-03-01 10:00:00", 0, None, None, protocol_raw))
            for i in range(19):
                db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)",
                           (f"text-{i}", chat, "synthetic fixture text",
                            f"2027-03-01 10:{i+1:02}:00", 0, None, None, b""))
            db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)",
                       ("image-only", chat, "", "2027-03-01 11:00:00", 0,
                        "image", None, image_raw))
            db.commit()
        pages = []
        for page in range(4):
            _, body, _ = self.request(f"/api/messages?page={page}&size=7")
            pages.append(json.loads(body))
        self.assertEqual([x["total"] for x in pages], [23, 23, 23, 23])
        self.assertEqual([len(x["items"]) for x in pages], [7, 7, 7, 2])
        visible = [item for result in pages for item in result["items"]]
        self.assertEqual(len(visible), 23)
        self.assertTrue(all(item["text"] != "Evento de sincronización del historial" for item in visible))
        self.assertTrue(any(item["text"] == "Imagen adjunta" for item in visible))
        self.assertTrue(any(item["chat"] == "Sin identificar" for item in visible))
        _, body, _ = self.request("/api/dashboard")
        self.assertEqual(json.loads(body)["messages"], 23)

    def test_local_delete_tokens_are_scoped_and_chat_deletes_only_its_messages(self):
        with closing(sqlite3.connect(self.store / "messages.db")) as db:
            db.execute("INSERT INTO contacts VALUES(?,?,?)", ("fixture-a@s.whatsapp.net", "Fixture A", "15550000001"))
            db.execute("INSERT INTO contacts VALUES(?,?,?)", ("fixture-b@s.whatsapp.net", "Fixture B", "15550000002"))
            db.commit()
        _, body, _ = self.request("/api/chats")
        chats = json.loads(body)["items"]
        selected = next(item for item in chats if item["name"] == "A")
        status, body, _ = self.request("/api/local-record", "DELETE",
            {"kind": "chat", "token": selected["delete_token"]})
        result = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(result["messages_deleted"], 3)
        with closing(sqlite3.connect(self.store / "messages.db")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM chats").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT name FROM chats").fetchone()[0], "B")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM contacts").fetchone()[0], 2)
        _, body, _ = self.request("/api/contacts")
        contact = json.loads(body)["items"][0]
        self.request("/api/local-record", "DELETE",
            {"kind": "contact", "token": contact["delete_token"]})
        with closing(sqlite3.connect(self.store / "messages.db")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM contacts").fetchone()[0], 1)
        with self.assertRaises(urllib.error.HTTPError) as err:
            self.request("/api/local-record", "DELETE", {"kind": "contact", "token": selected["delete_token"]})
        self.assertEqual(err.exception.code, 404)

    def test_message_delete_removes_exact_local_row_and_refreshes_total(self):
        _, body, _ = self.request("/api/messages?page=0&size=2")
        listing = json.loads(body)
        self.assertEqual(listing["total"], 3)
        self.request("/api/local-record", "DELETE",
            {"kind": "message", "token": listing["items"][0]["delete_token"]})
        _, body, _ = self.request("/api/messages?page=0&size=2")
        updated = json.loads(body)
        self.assertEqual(updated["total"], 2)
        self.assertEqual(len(updated["items"]), 2)
        self.assertTrue(all("delete_token" in item for item in updated["items"]))

    def test_routes_dashboard_gallery_pagination_and_sensitive_file_guard(self):
        for route in ("/", "/dashboard", "/qr", "/hooks", "/galeria", "/mcp-panel"):
            status, body, ctype = self.request(route)
            self.assertEqual(status, 200)
            self.assertIn("text/html", ctype)
            self.assertIn(b"WhatsApp MCP", body)
        _,page,_=self.request("/dashboard")
        self.assertEqual(page.count(b"<style>"),1)
        self.assertEqual(page.count(b"<header>"),1)
        links=[b"href=\"/"+name+b"\"" for name in
               (b"dashboard",b"chats",b"mensajes",b"contactos",b"galeria",
                b"mcp-panel",b"hooks",b"configuracion",b"qr")]
        self.assertTrue(all(link in page for link in links))
        self.assertLess(page.index(b"href=\"/galeria\""),page.index(b"href=\"/mcp-panel\""))
        _, body, _ = self.request("/api/dashboard")
        counts=json.loads(body)
        self.assertEqual({k:counts[k] for k in ("chats","messages","files","media")},
                         {"chats":2,"messages":3,"files":25,"media":25})
        self.assertNotIn("message_activity",counts)
        self.assertNotIn(b"chart-grid",page)
        self.assertNotIn(b"drawCharts",page)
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

    def test_paginated_information_routes_and_persistent_download_setting(self):
        for route in ("/chats","/mensajes","/contactos","/configuracion"):
            status,page,ctype=self.request(route)
            self.assertEqual((status,ctype),(200,"text/html"))
            self.assertIn(b"pushState",page)
        _,body,_=self.request("/api/chats?page=0&size=1")
        chats=json.loads(body)
        self.assertEqual((chats["total"],len(chats["items"]),chats["more"]),(2,1,True))
        _,body,_=self.request("/api/messages?page=0&size=2")
        self.assertEqual((json.loads(body)["total"],len(json.loads(body)["items"])),(3,2))
        _,body,_=self.request("/api/contacts?page=0&size=2")
        self.assertEqual(json.loads(body)["total"],0)
        _,body,_=self.request("/api/settings")
        self.assertFalse(json.loads(body)["auto_download_media"])
        self.request("/api/settings",method="PUT",body={"auto_download_media":True})
        _,body,_=self.request("/api/settings")
        self.assertTrue(json.loads(body)["auto_download_media"])
        with self.assertRaises(urllib.error.HTTPError):
            self.request("/api/settings",method="PUT",body={"auto_download_media":"yes"})
        with closing(sqlite3.connect(self.store/"messages.db")) as db:
            db.execute("UPDATE panel_settings SET value='1' WHERE key='auto_download_media'")
            db.commit()
        _,body,_=self.request("/api/settings")
        self.assertTrue(json.loads(body)["auto_download_media"])
        _,page,_=self.request("/configuracion")
        self.assertIn("Descargar adjuntos autom&aacute;ticamente".encode(),page)

    def test_manual_gallery_download_is_fixture_only_and_refreshes_to_available(self):
        with closing(sqlite3.connect(self.store/"messages.db")) as db:
            db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)",
                       ("fixture-image","a","A caption","2026-03-01 09:00:00",0,"video","manual-fixture.mp4",b""))
            db.commit()
        _,body,_=self.request("/api/gallery?page=0&type=video")
        item=json.loads(body)["items"][0]
        self.assertFalse(item["available"])
        self.assertEqual(item["caption"],"A caption")
        self.assertRegex(item["download_id"],r"^[a-f0-9]{64}$")
        def fake_download(message_id,chat_jid):
            self.assertEqual((message_id,chat_jid),("fixture-image","a"))
            (self.store/"a").mkdir(exist_ok=True)
            (self.store/"a"/"manual-fixture.mp4").write_bytes(b"fixture video")
            return {"success":True}
        with patch.object(qr,"_request_media_download",side_effect=fake_download) as download:
            status,body,_=self.request("/api/media/download",method="POST",body={"id":item["download_id"]})
            self.assertEqual(status,200)
            self.assertTrue(json.loads(body)["success"])
            download.assert_called_once()
        _,body,_=self.request("/api/gallery?page=0&type=video")
        self.assertTrue(json.loads(body)["items"][0]["available"])

    def test_manual_download_failure_stays_retryable_and_returns_no_private_details(self):
        with closing(sqlite3.connect(self.store/"messages.db")) as db:
            db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)",
                       ("fixture-error","a","","2026-03-01 09:00:00",0,"document","private-name.pdf",b""))
            db.commit()
        _,body,_=self.request("/api/gallery?page=0&type=document")
        item=next(x for x in json.loads(body)["items"] if x["name"]=="private-name.pdf")
        with patch.object(qr,"_request_media_download",return_value={"success":False}):
            with self.assertRaises(urllib.error.HTTPError) as err:
                self.request("/api/media/download",method="POST",body={"id":item["download_id"]})
        self.assertEqual(err.exception.code,502)
        self.assertNotIn("private-name",err.exception.read().decode())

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
        self.assertEqual(headers.get_content_type(), "image/png")
        self.assertIn("inline", headers["Content-Disposition"])
        status, part, headers = self.request_with_headers(item["url"], {"Range":"bytes=1-3"})
        file_size=(self.store/"media"/"image-00.png").stat().st_size
        self.assertEqual((status, len(part), headers["Content-Range"]), (206, 3, f"bytes 1-3/{file_size}"))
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

    def test_chat_lists_choose_latest_human_after_protocol_and_sort_newest_first(self):
        from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message
        protocol=Message();protocol.protocolMessage.type=5
        image=Message();image.imageMessage.SetInParent()
        # Chat A's latest row is protocol-only; its genuine captionless image
        # is the preview/activity. The device-suffixed message JID must map to
        # the same base chat JID for both list and summary queries.
        with closing(sqlite3.connect(self.store/"messages.db")) as db:
            db.execute("UPDATE chats SET jid=? WHERE jid='a'",("15550000001@s.whatsapp.net",))
            db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)",
                ("device-image","15550000001:77@s.whatsapp.net","","2027-04-01 12:00:00",0,"image","",image.SerializeToString()))
            db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)",
                ("later-protocol","15550000001@s.whatsapp.net","", "2027-04-01 13:00:00",0,None,None,protocol.SerializeToString()))
            db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)",
                ("newer-human","b","latest fixture text","2027-04-01 12:30:00",0,None,None,b""))
            db.commit()
        _,body,_=self.request("/api/chats?page=0&size=10")
        chats=json.loads(body)["items"]
        self.assertEqual(chats[0]["name"],"B")
        a=next(row for row in chats if row["name"]=="A")
        self.assertEqual(a["preview"],"Imagen adjunta")
        self.assertEqual(a["timestamp"],"2027-04-01 12:00:00")
        _,body,_=self.request("/api/recent-chats?limit=10")
        recent=json.loads(body)["items"]
        self.assertEqual(recent[0]["name"],"B")
        a=next(row for row in recent if row["name"]=="A")
        self.assertEqual((a["snippet"],a["timestamp"]),("Imagen adjunta","2027-04-01 12:00:00"))

    def test_contact_phones_normalize_device_jid_and_never_expose_unresolved_lid(self):
        with closing(sqlite3.connect(self.store/"messages.db")) as db:
            db.executemany("INSERT INTO contacts VALUES(?,?,?)",[
                ("15550000001:77@s.whatsapp.net","Phone device",""),
                ("fixture-known@lid","Mapped LID",""),
                ("fixture-unknown@lid","Unknown LID","15559999999"),
            ])
            db.execute("INSERT INTO lid_mappings VALUES(?,?)",
                       ("fixture-known@lid","15550000002:77@s.whatsapp.net"))
            db.commit()
        _,body,_=self.request("/api/contacts?page=0&size=10")
        items=json.loads(body)["items"]
        by_name={x["name"]:x["phone"] for x in items}
        self.assertEqual(by_name["Phone device"],"15550000001")
        self.assertEqual(by_name["Mapped LID"],"15550000002")
        self.assertEqual(by_name["Unknown LID"],"")

    def test_gallery_document_image_preview_is_signature_checked_and_other_docs_download_only(self):
        png=(b"\x89PNG\r\n\x1a\n"+b"\x00"*8+b"IEND\xaeB`\x82")
        with closing(sqlite3.connect(self.store/"messages.db")) as db:
            db.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)",[
                ("document-png","a","","2026-03-02 09:00:00",0,"document","original-name.png",b""),
                ("pending-document","b","","2026-03-02 09:01:00",0,"document","pending.pdf",b""),
                ("fake-png","a","","2026-03-02 09:02:00",0,"document","fake.png",b""),
            ])
            db.commit()
        (self.store/"a").mkdir(exist_ok=True)
        (self.store/"a"/"original-name.png").write_bytes(png)
        (self.store/"a"/"fake.png").write_text("<html>not an image</html>",encoding="utf-8")
        _,body,_=self.request("/api/gallery?page=0&type=all")
        items=json.loads(body)["items"]
        actual=next(item for item in items if item.get("name")=="original-name.png")
        self.assertTrue(actual["available"])
        self.assertEqual((actual["kind"],actual["mime_type"]),("image","image/png"))
        fake=next(item for item in items if item.get("name")=="fake.png")
        self.assertEqual((fake["kind"],fake["mime_type"]),("document","application/octet-stream"))
        self.assertTrue(fake["available"])
        _,body,_=self.request("/api/gallery?page=0&type=document")
        pending=next(item for item in json.loads(body)["items"] if item.get("name")=="pending.pdf")
        self.assertFalse(pending["available"])
        self.assertRegex(pending["download_id"],r"^[a-f0-9]{64}$")
        status,_,headers=self.request_with_headers(fake["url"],{})
        self.assertEqual(status,200)
        self.assertEqual(headers.get_content_type(),"application/octet-stream")
        self.assertIn("attachment",headers["Content-Disposition"])

    def test_gallery_markup_uses_accessible_wrapping_filter_pills_and_fast_ajax(self):
        _,page,_=self.request("/galeria")
        html=page.decode()
        self.assertIn('role="group" aria-label="Filtrar archivos"',html)
        self.assertIn('aria-pressed="${value===type}"',html)
        self.assertIn("gallery-filters",html)
        self.assertIn("setInterval(()=>{if(!document.hidden",html)
        self.assertNotIn('<select id="type">',html)
        self.assertIn("gallery(0,b.dataset.type)",html)
        self.assertIn("gallery(page-1,type)",html)
        self.assertIn("gallery(page+1,type)",html)
        self.assertIn("`${page}:${type}:${JSON.stringify(d)}`",html)
        self.assertIn("if(requestId!==galleryRequestId)return",html)
        self.assertIn(".gallery-controls{gap:8px 12px;margin-bottom:12px}",html)
        self.assertIn(".filter-pill{padding:6px 8px;border:1px solid transparent;border-radius:6px",html)
        self.assertNotIn(".filter-pill{padding:7px 12px;border:1px solid #405045;border-radius:999px",html)

    def test_recent_chat_resolves_lid_to_contact_without_exposing_ids(self):
        lid = "synthetic-contact@lid"
        phone_jid = "15550001111@s.whatsapp.net"
        with closing(sqlite3.connect(self.store / "messages.db")) as db:
            db.execute("INSERT INTO chats VALUES(?,?,?)", (lid, lid, "ignored"))
            db.execute("INSERT INTO contacts VALUES(?,?,?)", (phone_jid, "Synthetic Contact", "15550001111"))
            db.execute("INSERT INTO lid_mappings VALUES(?,?)", (lid, phone_jid))
            db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)",
                       ("lid-message", lid, "synthetic preview", "2027-02-01 10:00:00", 0, None, None, b""))
            db.commit()
        _, body, _ = self.request("/api/recent-chats?limit=20")
        items = json.loads(body)["items"]
        resolved = next(item for item in items if item["name"] == "Synthetic Contact")
        self.assertEqual(resolved["snippet"], "synthetic preview")
        self.assertNotIn(lid, body.decode())
        self.assertNotIn(phone_jid, body.decode())
        self.assertNotIn("15550001111", body.decode())

    def test_verified_phone_is_used_only_when_contact_name_is_unavailable(self):
        lid = "synthetic-phone@lid"
        phone_jid = "15550002222@s.whatsapp.net"
        with closing(sqlite3.connect(self.store / "messages.db")) as db:
            db.execute("INSERT INTO chats VALUES(?,?,?)", (lid, lid, "ignored"))
            db.execute("INSERT INTO contacts VALUES(?,?,?)", (phone_jid, "", "15550002222"))
            db.execute("INSERT INTO lid_mappings VALUES(?,?)", (lid, phone_jid))
            db.commit()
        _, body, _ = self.request("/api/recent-chats?limit=20")
        item = next(item for item in json.loads(body)["items"] if "número verificado" in item["name"])
        self.assertEqual(item["name"], "Contacto · número verificado 15550002222")
        self.assertNotIn(lid, body.decode())
        self.assertNotIn(phone_jid, body.decode())

    def test_unresolved_lid_and_empty_chat_use_nonmisleading_fallbacks(self):
        lid = "synthetic-unresolved@lid"
        with closing(sqlite3.connect(self.store / "messages.db")) as db:
            db.execute("INSERT INTO chats VALUES(?,?,?)", (lid, lid, "ignored"))
            db.commit()
        _, body, _ = self.request("/api/recent-chats?limit=20")
        item = next(item for item in json.loads(body)["items"] if item["name"] == "Sin identificar")
        self.assertEqual(item["snippet"], "Sin mensajes registrados")
        self.assertEqual(item["timestamp"], "")
        self.assertFalse(item["has_messages"])
        self.assertNotIn(lid, body.decode())

    def test_latest_protocol_events_keep_last_useful_preview_and_real_activity_time(self):
        from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message
        chat = "synthetic-events@g.us"
        protocol = Message()
        protocol.protocolMessage.type = 5  # HISTORY_SYNC_NOTIFICATION
        raw_event = protocol.SerializeToString()
        with closing(sqlite3.connect(self.store / "messages.db")) as db:
            db.execute("INSERT INTO chats VALUES(?,?,?)", (chat, "Synthetic Event Group", "ignored"))
            db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)",
                       ("useful", chat, "synthetic useful text", "2027-02-01 10:00:00", 0, None, None, b""))
            for i in range(5):
                db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)",
                           (f"event-{i}", chat, "", f"2027-02-01 10:0{i+1}:00", 0, None, None, raw_event))
            db.commit()
        _, body, _ = self.request("/api/recent-chats?limit=20")
        card = next(item for item in json.loads(body)["items"] if item["name"] == "Synthetic Event Group")
        self.assertEqual(card["snippet"], "synthetic useful text")
        self.assertEqual(card["timestamp"], "2027-02-01 10:00:00")
        self.assertEqual(card["preview_timestamp"], "2027-02-01 10:00:00")
        self.assertFalse(card["preview_is_older"])
        self.assertNotEqual(card["activity_kind"], "protocol")

        _, expanded_body, _ = self.request("/api/chat-messages?id=" + card["id"])
        expanded = json.loads(expanded_body)["items"]
        self.assertEqual(len(expanded), 1)
        self.assertTrue(all(item["kind"] != "event" for item in expanded))

    def test_latest_empty_record_keeps_previous_preview_and_media_gets_type_label(self):
        chat = "synthetic-empty@g.us"
        media_chat = "synthetic-media@g.us"
        with closing(sqlite3.connect(self.store / "messages.db")) as db:
            db.executemany("INSERT INTO chats VALUES(?,?,?)", [
                (chat, "Synthetic Empty Group", "ignored"),
                (media_chat, "Synthetic Media Group", "ignored"),
            ])
            db.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)", [
                ("prior", chat, "synthetic prior text", "2027-02-02 10:00:00", 0, None, None, b""),
                ("blank", chat, "", "2027-02-02 10:01:00", 0, None, None, b""),
                ("video", media_chat, "", "2027-02-02 10:02:00", 0, "video", "clip.mp4", b""),
            ])
            db.commit()
        _, body, _ = self.request("/api/recent-chats?limit=20")
        items = json.loads(body)["items"]
        empty = next(item for item in items if item["name"] == "Synthetic Empty Group")
        media = next(item for item in items if item["name"] == "Synthetic Media Group")
        self.assertEqual(empty["snippet"], "synthetic prior text")
        self.assertEqual(empty["timestamp"], "2027-02-02 10:01:00")
        self.assertEqual(empty["preview_timestamp"], "2027-02-02 10:00:00")
        self.assertTrue(empty["preview_is_older"])
        self.assertEqual(media["snippet"], "Vídeo adjunto")
        self.assertEqual(media["preview_kind"], "media")

    def test_raw_message_can_supply_text_or_media_when_columns_are_empty(self):
        from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message
        text_chat = "synthetic-raw-text@g.us"
        image_chat = "synthetic-raw-image@g.us"
        raw_text = Message()
        raw_text.extendedTextMessage.text = "synthetic raw preview"
        raw_image = Message()
        raw_image.imageMessage.width = 12
        raw_image.imageMessage.height = 9
        with closing(sqlite3.connect(self.store / "messages.db")) as db:
            db.executemany("INSERT INTO chats VALUES(?,?,?)", [
                (text_chat, "Synthetic Raw Text", "ignored"),
                (image_chat, "Synthetic Raw Image", "ignored"),
            ])
            db.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)", [
                ("raw-text", text_chat, "", "2027-02-03 10:00:00", 0, None, None, raw_text.SerializeToString()),
                ("raw-image", image_chat, "", "2027-02-03 10:01:00", 0, None, None, raw_image.SerializeToString()),
            ])
            db.commit()
        _, body, _ = self.request("/api/recent-chats?limit=20")
        items = json.loads(body)["items"]
        text = next(item for item in items if item["name"] == "Synthetic Raw Text")
        image = next(item for item in items if item["name"] == "Synthetic Raw Image")
        self.assertEqual(text["snippet"], "synthetic raw preview")
        self.assertEqual(image["snippet"], "Imagen adjunta")
        self.assertEqual(image["preview_kind"], "media")

    def test_mcp_client_api_is_compact_and_does_not_expose_session_id(self):
        qr.mcp_client_registry.sync_sessions(str(self.store / "messages.db"), {
            "secret-synthetic-session-id": {"name":"Fixture Client","version":"1.0"}})
        _, body, _ = self.request("/api/mcp-clients")
        clients = json.loads(body)
        self.assertEqual(clients["clients"][0]["name"], "Fixture Client")
        self.assertEqual(clients["clients"][0]["version"], "1.0")
        self.assertNotIn("secret-synthetic-session-id", body.decode())
        self.assertNotIn("last_activity", body.decode())
        qr.mcp_client_registry.sync_sessions(str(self.store / "messages.db"), {})
        _, body, _ = self.request("/api/mcp-clients")
        self.assertEqual(json.loads(body)["clients"], [])
        self.assertNotIn("secret-synthetic-session-id", body.decode())

    def test_dynamic_lists_poll_existing_apis_without_replacing_forms(self):
        _, body, _ = self.request("/mcp-panel")
        html = body.decode()
        self.assertIn("schedulePeriodicRefresh(refreshMcp)", html)
        self.assertIn("Promise.allSettled([req('/api/mcp-clients'),req('/api/mcp-catalog')])", html)
        self.assertIn("setInterval(run,30000)", html)

        _, body, _ = self.request("/hooks")
        html = body.decode()
        self.assertIn("schedulePeriodicRefresh(refreshHooksLists)", html)
        self.assertIn("req('/api/events'),req('/api/hooks')", html)
        refresh = html.split("async function refreshHooksLists()", 1)[1].split("async function qr()", 1)[0]
        self.assertIn("hooks-list-body", refresh)
        self.assertNotIn("app.innerHTML", refresh)
        self.assertNotIn("location.reload", refresh)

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

    def test_hooks_live_separates_real_event_stream_subscriptions_and_original_json(self):
        path = str(self.store / "messages.db")
        _, admin, _ = self.request("/hooks")
        admin_source=admin.decode()
        hooks_start=admin_source.index("async function hooks(){")
        hooks_end=admin_source.index("async function hooksLive",hooks_start)
        self.assertNotIn("received-events",admin_source[hooks_start:hooks_end])
        self.assertNotIn("connectLiveEvents()",admin_source[hooks_start:hooks_end])
        _, html, _ = self.request("/hooks-live")
        live_source=html.decode()
        live_start=live_source.index("async function hooksLive(){")
        live_end=live_source.index("window.addEventListener('pagehide'",live_start)
        live_code=live_source[live_start:live_end]
        self.assertIn('id="live-subscriptions"',live_code)
        self.assertIn("connectLiveEvents()",live_code)
        ws_start=live_source.index("function connectLiveEvents(){")
        ws_end=live_source.index("async function hooks(){",ws_start)
        self.assertIn("new WebSocket",live_source[ws_start:ws_end])
        self.assertIn('type="checkbox"',live_code)
        paint_start=live_source.index("function paintLiveEvents(){")
        paint_end=live_source.index("function connectLiveEvents(){",paint_start)
        self.assertIn("JSON",live_source[paint_start:paint_end])
        self.assertNotIn("hooks-list-body",live_code)
        self.assertNotIn("schedulePeriodicRefresh",live_code)
        self.assertIn("liveRows.filter(e=>liveSelected.has(e.event_name))",live_source)
        self.assertIn("liveRows.unshift(item)",live_source)
        self.assertNotIn("location.reload",live_code)
        payload = {"event": "message.received", "message_type": "text",
                   "message_id": "private-message-id", "phone": "private-phone",
                   "text": "synthetic message", "nested": {"array": [1, {"ok": True}] }}
        # Webhook test payloads never enter the real-event stream.
        self.request("/api/hooks/test", "POST", payload)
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
        key=b"fixture-live-key"
        with patch.object(qr,"_LIVE_EVENT_KEY",key),connect_ws() as first,connect_ws() as second:
            first.settimeout(0.25)
            with self.assertRaises(socket.timeout):
                first.recv(1)
            first.settimeout(3)
            packet={"event_name":"message.received","details":payload,"sent_at":time.time()}
            raw=json.dumps(packet,separators=(",",":")).encode()
            signature=__import__("hmac").new(key,raw,__import__("hashlib").sha256).hexdigest()
            req=urllib.request.Request(self.base+"/api/internal/live-event",data=raw,method="POST",
                headers={"Content-Type":"application/json","X-Wapp-Live-Signature":signature})
            with urllib.request.urlopen(req) as response:
                self.assertEqual(response.status,202)
            for sock in (first, second):
                opcode, size = qr._read_exact(sock, 2)
                self.assertEqual(opcode, 0x81)
                if size == 126:
                    size = int.from_bytes(qr._read_exact(sock, 2), "big")
                data = qr._read_exact(sock, size)
                self.assertEqual(json.loads(data)["event_name"], "message.received")
                self.assertEqual(json.loads(data)["details"], payload)
            next_payload={**payload,"event":"message.sent"}
            qr._broadcast_live_event("message.sent",next_payload,time.time())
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
            req=urllib.request.Request(self.base+"/api/internal/live-event",data=raw,method="POST",
                headers={"Content-Type":"application/json","X-Wapp-Live-Signature":"0"*64})
            urllib.request.urlopen(req)
        self.assertEqual(err.exception.code,403)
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
        req = urllib.request.Request(self.base + "/api/local-record", data=b'{"kind":"message","token":"x"}',
                                     method="DELETE", headers={
                                         "Content-Type":"application/json","Origin":"http://evil.example"})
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
