"""Persistent, allow-listed webhook registry and retryable delivery outbox.

No user-provided code is evaluated. Destinations are validated before storage
and again before delivery; secrets are never returned by the management API.
"""
from __future__ import annotations

import json
import sqlite3
import time
import urllib.request
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

EVENTS = {
    "message.received": "Incoming message stored",
    "message.sent": "Outgoing message stored",
    "message.history_imported": "History message imported",
    "message.media_downloaded": "Media downloaded",
    "group.created": "Group created",
    "channel.created": "Channel created",
    "group.participants_updated": "Group participants changed",
    "pairing.started": "Pairing started",
    "connection.connected": "WhatsApp connected",
    "connection.logged_out": "WhatsApp logged out",
}
MAX_URL = 2048
MAX_SECRET = 4096


class _Connection(sqlite3.Connection):
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def connect(path):
    conn = sqlite3.connect(path, timeout=10, factory=_Connection)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(path, legacy_url="", legacy_key=""):
    """Create tables and idempotently import the legacy environment hook."""
    with connect(path) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS webhook_events (
            name TEXT PRIMARY KEY, label TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS webhooks (
            id TEXT PRIMARY KEY, event_name TEXT NOT NULL, url TEXT NOT NULL,
            secret TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL, updated_at REAL NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS webhook_outbox (
            id TEXT PRIMARY KEY, dedupe_key TEXT NOT NULL UNIQUE,
            webhook_id TEXT NOT NULL, event_name TEXT NOT NULL,
            payload TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL)""")
        for name, label in EVENTS.items():
            db.execute("INSERT OR IGNORE INTO webhook_events(name,label) VALUES (?,?)", (name, label))
        if legacy_url and not db.execute("SELECT 1 FROM webhooks WHERE id='legacy-env'").fetchone():
            # Preserve the old configured value without resolving or calling it
            # during migration. Delivery validates URL syntax.
            legacy = urlsplit(legacy_url)
            if legacy.scheme not in ("http", "https") or not legacy.hostname:
                raise ValueError("Configuración heredada de webhook no válida.")
            db.execute("""INSERT INTO webhooks
                (id,event_name,url,secret,enabled,created_at,updated_at)
                VALUES ('legacy-env','message.received',?,?,1,?,?)""",
                       (legacy_url, legacy_key, time.time(), time.time()))
            db.execute("""INSERT INTO webhooks
                (id,event_name,url,secret,enabled,created_at,updated_at)
                VALUES ('legacy-env-sent','message.sent',?,?,1,?,?)""",
                       (legacy_url, legacy_key, time.time(), time.time()))
        # A development DB may have the old message-specific outbox table.
        old = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='legacy_message_outbox'").fetchone()
        if not old:
            cols = {r["name"] for r in db.execute("PRAGMA table_info(webhook_outbox)")}
            # Migrate old schema only when the old table has its historic shape.
            if {"message_id", "chat_jid", "payload"}.issubset(cols):
                db.execute("ALTER TABLE webhook_outbox RENAME TO legacy_message_outbox")
                db.execute("""CREATE TABLE webhook_outbox (
                    id TEXT PRIMARY KEY, dedupe_key TEXT NOT NULL UNIQUE,
                    webhook_id TEXT NOT NULL, event_name TEXT NOT NULL,
                    payload TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL)""")
                for old_row in db.execute("SELECT message_id,chat_jid,payload,attempts,next_attempt FROM legacy_message_outbox"):
                    try:
                        legacy_payload = json.loads(old_row["payload"])
                        event_name = legacy_payload.get("event")
                        webhook_id = "legacy-env-sent" if event_name == "message.sent" else "legacy-env"
                        if event_name in ("message.sent", "message.received") and db.execute(
                                "SELECT 1 FROM webhooks WHERE id=?", (webhook_id,)).fetchone():
                            dedupe = f"{old_row['message_id']}:{old_row['chat_jid']}:{webhook_id}"
                            db.execute("""INSERT OR IGNORE INTO webhook_outbox
                                (id,dedupe_key,webhook_id,event_name,payload,attempts,next_attempt,created_at)
                                VALUES (?,?,?,?,?,?,?,?)""",
                                (uuid4().hex, dedupe, webhook_id, event_name, old_row["payload"],
                                 old_row["attempts"], old_row["next_attempt"], time.time()))
                    except (ValueError, TypeError):
                        continue


def validate_url(url):
    if not isinstance(url, str) or not url or len(url) > MAX_URL:
        raise ValueError("Destino HTTP inválido.")
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url)):
            raise ValueError
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("El destino debe ser una URL HTTP(S) válida.") from exc
    return url


def list_events(path):
    with connect(path) as db:
        return [dict(r) for r in db.execute("SELECT name,label FROM webhook_events ORDER BY name")]


def list_hooks(path):
    with connect(path) as db:
        rows = db.execute("""SELECT id,event_name,url,enabled,created_at,updated_at,
            CASE WHEN secret='' THEN 0 ELSE 1 END AS has_secret FROM webhooks ORDER BY created_at,id""")
        result = []
        for row in rows:
            item = dict(row)
            parsed = urlsplit(item["url"])
            if parsed.query or parsed.fragment or parsed.username or parsed.password:
                hostname = parsed.hostname or ""
                if ":" in hostname and not hostname.startswith("["):
                    hostname = f"[{hostname}]"
                try:
                    port = f":{parsed.port}" if parsed.port else ""
                except ValueError:
                    port = ""
                item["url"] = urlunsplit((parsed.scheme, hostname + port, parsed.path, "__hidden__", ""))
                item["url_redacted"] = True
            else:
                item["url_redacted"] = False
            result.append(item)
        return result


def save_hook(path, data, hook_id=None):
    event = data.get("event_name")
    if event not in EVENTS:
        raise ValueError("Evento no catalogado.")
    url = data.get("url")
    secret = data.get("secret", "")
    enabled = data.get("enabled", True)
    if not isinstance(secret, str) or len(secret) > MAX_SECRET:
        raise ValueError("Secreto inválido.")
    if type(enabled) is not bool:
        raise ValueError("enabled debe ser booleano.")
    now = time.time()
    with connect(path) as db:
        if hook_id:
            old = db.execute("SELECT secret,url FROM webhooks WHERE id=?", (hook_id,)).fetchone()
            if not old:
                raise KeyError("Webhook no encontrado.")
            if urlsplit(url or "").query == "__hidden__":
                url = old["url"]
            else:
                url = validate_url(url)
            if secret == "":
                secret = old["secret"]
            db.execute("""UPDATE webhooks SET event_name=?,url=?,secret=?,enabled=?,updated_at=?
                          WHERE id=?""", (event, url, secret, int(enabled), now, hook_id))
            return hook_id
        hook_id = uuid4().hex
        url = validate_url(url)
        db.execute("""INSERT INTO webhooks
            (id,event_name,url,secret,enabled,created_at,updated_at) VALUES (?,?,?,?,?,?,?)""",
                   (hook_id, event, url, secret, int(enabled), now, now))
    return hook_id


def set_enabled(path, hook_id, enabled):
    if type(enabled) is not bool:
        raise ValueError("enabled debe ser booleano.")
    with connect(path) as db:
        cur = db.execute("UPDATE webhooks SET enabled=?,updated_at=? WHERE id=?",
                         (int(enabled), time.time(), hook_id))
        return cur.rowcount == 1


def delete_hook(path, hook_id):
    with connect(path) as db:
        db.execute("DELETE FROM webhooks WHERE id=?", (hook_id,))
        db.execute("DELETE FROM webhook_outbox WHERE webhook_id=?", (hook_id,))


def enqueue(path, event_name, payload, dedupe_key):
    if event_name not in EVENTS:
        return 0
    now = time.time()
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    count = 0
    with connect(path) as db:
        hooks = db.execute("SELECT id FROM webhooks WHERE event_name=? AND enabled=1", (event_name,)).fetchall()
        for hook in hooks:
            cur = db.execute("""INSERT OR IGNORE INTO webhook_outbox
                (id,dedupe_key,webhook_id,event_name,payload,created_at)
                VALUES (?,?,?,?,?,?)""",
                             (uuid4().hex, f"{dedupe_key}:{hook['id']}", hook["id"], event_name, encoded, now))
            count += cur.rowcount
    return count


def deliver_one(path, opener=None):
    """Attempt one due delivery. Returns False if no work; isolates failures."""
    with connect(path) as db:
        row = db.execute("""SELECT o.*,w.url,w.secret FROM webhook_outbox o
            JOIN webhooks w ON w.id=o.webhook_id
            WHERE o.next_attempt<=? AND w.enabled=1 ORDER BY o.created_at LIMIT 1""", (time.time(),)).fetchone()
        if not row:
            return False
        # Claim row to avoid two workers sending it simultaneously.
        changed = db.execute("UPDATE webhook_outbox SET next_attempt=? WHERE id=? AND next_attempt<=?",
                             (time.time() + 30, row["id"], time.time())).rowcount
        if not changed:
            return True
        item = dict(row)
    try:
        validate_url(item["url"])
        headers = {"Content-Type": "application/json", "Idempotency-Key": item["dedupe_key"]}
        if item["secret"]:
            headers["x-api-key"] = item["secret"]
        req = urllib.request.Request(item["url"], data=item["payload"].encode("utf-8"), headers=headers, method="POST")
        sender = opener or _urlopen_no_redirect
        with sender(req, timeout=10) as response:
            if not 200 <= response.status < 300:
                raise OSError("HTTP delivery failed")
    except Exception:
        delay = min(300, 2 ** min(item["attempts"] + 1, 8))
        with connect(path) as db:
            db.execute("UPDATE webhook_outbox SET attempts=attempts+1,next_attempt=? WHERE id=?",
                       (time.time() + delay, item["id"]))
    else:
        with connect(path) as db:
            db.execute("DELETE FROM webhook_outbox WHERE id=?", (item["id"],))
    return True


def _urlopen_no_redirect(request, timeout=10):
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    return opener.open(request, timeout=timeout)
