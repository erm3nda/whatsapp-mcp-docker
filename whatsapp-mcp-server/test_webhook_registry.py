import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import dashboard_hooks
import whatsapp_bridge as bridge


class BridgeWebhookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "messages.sqlite")
        self.path_patch = patch.object(bridge, "MESSAGES_DB_PATH", self.db)
        self.path_patch.start()
        self.url_patch = patch.object(bridge, "WEBHOOK_URL", "")
        self.url_patch.start()
        bridge._init_db()
        dashboard_hooks.save_hook(self.db, {
            "event_name":"message.received", "url":"https://8.8.8.8/hook",
            "secret":"test-only", "enabled":True})

    def tearDown(self):
        self.url_patch.stop()
        self.path_patch.stop()
        self.tmp.cleanup()

    def test_message_classification_and_deduplicated_payload_with_text(self):
        text = bridge.WAMessage(conversation="synthetic private text")
        audio = bridge.WAMessage()
        audio.audioMessage.SetInParent()
        protocol = bridge.WAMessage()
        protocol.protocolMessage.type = 4
        self.assertEqual(bridge._message_type(text, *bridge._extract(text)[:2]), "text")
        self.assertEqual(bridge._message_type(audio, *bridge._extract(audio)[:2]), "audio")
        self.assertEqual(bridge._message_type(protocol, *bridge._extract(protocol)[:2]),
                         "protocol.ephemeral_sync_response")

        jid = bridge.build_jid("123", "s.whatsapp.net")
        event = SimpleNamespace(
            Message=text,
            Info=SimpleNamespace(
                MessageSource=SimpleNamespace(Chat=jid, Sender=jid, IsGroup=False, IsFromMe=False),
                ID="synthetic-id", Timestamp=1, Pushname="Sample Sender"))
        bridge._handle_message(None, event)
        bridge._handle_message(None, event)
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute("SELECT event_name,payload FROM webhook_outbox").fetchone()
            self.assertEqual(db.execute("SELECT COUNT(*) FROM webhook_outbox").fetchone()[0], 1)
        self.assertEqual(row[0], "message.received")
        self.assertEqual(json.loads(row[1])["text"], "synthetic private text")
        payload = json.loads(row[1])
        self.assertEqual(payload["message_type"], "text")
        self.assertEqual(payload["message_id"], "synthetic-id")
        self.assertFalse(payload["is_from_me"])

    def test_auto_image_download_is_disabled_by_default_and_persisted_setting_is_read(self):
        self.assertFalse(bridge._auto_download_images())
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("CREATE TABLE panel_settings (key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            db.execute("INSERT INTO panel_settings VALUES('auto_download_media','1')")
            db.commit()
        self.assertTrue(bridge._auto_download_images())

    def test_auto_image_download_dispatches_only_after_enabled_fixture_message(self):
        image=bridge.WAMessage()
        image.imageMessage.SetInParent()
        jid=bridge.build_jid("456","s.whatsapp.net")
        event=SimpleNamespace(Message=image,Info=SimpleNamespace(
            MessageSource=SimpleNamespace(Chat=jid,Sender=jid,IsGroup=False,IsFromMe=False),
            ID="fixture-image",Timestamp=2,Pushname="Fixture"))
        with patch.object(bridge,"_auto_download_images",return_value=False), \
             patch("whatsapp_bridge.threading.Thread") as thread:
            bridge._handle_message(None,event)
            thread.assert_not_called()
        with patch.object(bridge,"_auto_download_images",return_value=True), \
             patch("whatsapp_bridge.threading.Thread") as thread:
            bridge._handle_message(None,event)
            thread.assert_called_once()
            self.assertEqual(thread.call_args.kwargs["target"],bridge.download_media)


if __name__ == "__main__":
    unittest.main()
