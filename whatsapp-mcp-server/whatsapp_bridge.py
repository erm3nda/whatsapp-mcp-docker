"""
WhatsApp bridge powered by neonize (whatsmeow under the hood).

Replaces the separate Go bridge: it runs the WhatsApp connection in a
background thread, persists incoming messages to the same SQLite schema the
MCP server reads, and exposes send/download helpers plus an on-demand login
control HTTP API (so the bridge never generates QR codes until asked).

Everything runs inside the MCP server process — one language, one container.
"""
import json
import ipaddress
import hashlib
import hmac
import os
import re
import sqlite3
import threading
import time
import traceback
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import dashboard_hooks

_download_lock = threading.Lock()
_downloads_in_progress = set()

from neonize.client import NewClient
from neonize.events import (
    ConnectedEv,
    MessageEv,
    PairStatusEv,
    LoggedOutEv,
    HistorySyncEv,
)
from neonize.utils import build_jid, Jid2String
from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message as WAMessage

# ---------------------------------------------------------------------------
# Paths / config
# ---------------------------------------------------------------------------
STORE_DIR = os.environ.get(
    "WHATSAPP_STORE_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "store"),
)
os.makedirs(STORE_DIR, exist_ok=True)
MESSAGES_DB_PATH = os.path.join(STORE_DIR, "messages.db")
SESSION_DB_PATH = os.path.join(STORE_DIR, "session.db")
CONTROL_PORT = int(os.environ.get("WHATSAPP_CONTROL_PORT", "8080"))
LIVE_EVENT_URL = os.environ.get("WHATSAPP_LIVE_EVENT_URL", "").strip()
LIVE_EVENT_KEY = os.environ.get("WHATSAPP_LIVE_EVENT_KEY", "").strip().encode("utf-8")
WEBHOOK_URL = os.environ.get("WHATSAPP_WEBHOOK_URL", "").strip()
WEBHOOK_API_KEY = os.environ.get("WHATSAPP_WEBHOOK_API_KEY", "").strip()
_webhook_wakeup = threading.Event()

# ---------------------------------------------------------------------------
# Module state
# ---------------------------------------------------------------------------
_client: "NewClient | None" = None
_db_lock = threading.Lock()
_conn_lock = threading.Lock()
_connect_thread: "threading.Thread | None" = None
_login_in_progress = False
_connected = False


def _verified_account_phone(device) -> str | None:
    """Return only the phone from the authenticated device's phone JID.

    Never resolve an account through address-book or LID data: those identify
    contacts, not necessarily the account paired to this bridge.
    """
    jid = getattr(device, "JID", None)
    if jid is None or getattr(jid, "Server", "") != "s.whatsapp.net":
        return None
    user = getattr(jid, "User", "")
    if not isinstance(user, str) or not re.fullmatch(r"[1-9][0-9]{6,14}", user):
        return None
    return f"+{user}"


# jid string -> display name (contacts + group subjects + pushnames)
_names: "dict[str, str]" = {}


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
def _init_db():
    conn = sqlite3.connect(MESSAGES_DB_PATH)
    try:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS chats (
                jid TEXT PRIMARY KEY,
                name TEXT,
                last_message_time TIMESTAMP
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS contacts (
                jid TEXT PRIMARY KEY,
                name TEXT,
                phone_number TEXT
            )"""
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(contacts)")}
        if "phone_number" not in columns:
            conn.execute("ALTER TABLE contacts ADD COLUMN phone_number TEXT")
        conn.execute("""CREATE TABLE IF NOT EXISTS lid_mappings (
            lid_jid TEXT PRIMARY KEY, phone_jid TEXT NOT NULL)""")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS messages (
                id TEXT,
                chat_jid TEXT,
                sender TEXT,
                content TEXT,
                timestamp TIMESTAMP,
                is_from_me BOOLEAN,
                media_type TEXT,
                filename TEXT,
                raw_message BLOB,
                PRIMARY KEY (id, chat_jid),
                FOREIGN KEY (chat_jid) REFERENCES chats(jid)
            )"""
        )
        conn.commit()
    finally:
        conn.close()
    dashboard_hooks.init_db(MESSAGES_DB_PATH, WEBHOOK_URL, WEBHOOK_API_KEY)


def _emit_event(event_name, payload, dedupe_key):
    try:
        if dashboard_hooks.enqueue(MESSAGES_DB_PATH, event_name, payload, dedupe_key):
            _webhook_wakeup.set()
    except Exception as exc:
        print(f"[bridge] event enqueue failed ({type(exc).__name__})", flush=True)
    if LIVE_EVENT_URL and LIVE_EVENT_KEY:
        threading.Thread(
            target=_forward_live_event,
            args=(event_name, payload),
            daemon=True,
        ).start()


def _forward_live_event(event_name, payload):
    """Forward real bridge events to the local UI without blocking reception."""
    packet = json.dumps({
        "event_name": event_name,
        "details": payload,
        "sent_at": time.time(),
    }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    signature = hmac.new(LIVE_EVENT_KEY, packet, hashlib.sha256).hexdigest()
    request = urllib.request.Request(
        LIVE_EVENT_URL,
        data=packet,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Wapp-Live-Signature": signature,
        },
    )
    for delay in (0, 0.25, 0.75):
        if delay:
            time.sleep(delay)
        try:
            with urllib.request.urlopen(request, timeout=1.5) as response:
                response.read(64)
            return
        except Exception:
            # The dashboard can start after the bridge; missing UI delivery
            # must never block persistence or webhook enqueueing.
            continue


def _ts_to_str(ts) -> str:
    """neonize Info.Timestamp -> ISO string consumed by whatsapp.py."""
    try:
        return datetime.fromtimestamp(int(ts)).isoformat(sep=" ")
    except Exception:
        return datetime.now().isoformat(sep=" ")


def _upsert_chat(jid: str, name: str, ts_str: str):
    with _db_lock:
        conn = sqlite3.connect(MESSAGES_DB_PATH)
        try:
            conn.execute(
                """INSERT INTO chats (jid, name, last_message_time)
                   VALUES (?, ?, ?)
                   ON CONFLICT(jid) DO UPDATE SET
                       last_message_time=MAX(excluded.last_message_time,
                                             chats.last_message_time),
                       name=COALESCE(NULLIF(excluded.name, ''), chats.name)""",
                (jid, name or jid, ts_str),
            )
            conn.commit()
        finally:
            conn.close()


def _store_message(mid, chat_jid, sender, content, ts_str, is_from_me,
                   media_type, filename, raw_blob):
    with _db_lock:
        conn = sqlite3.connect(MESSAGES_DB_PATH)
        try:
            conn.execute(
                """INSERT INTO messages
                   (id, chat_jid, sender, content, timestamp, is_from_me,
                    media_type, filename, raw_message)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id, chat_jid) DO UPDATE SET
                       content=excluded.content,
                       media_type=excluded.media_type,
                       filename=excluded.filename,
                       raw_message=excluded.raw_message""",
                (mid, chat_jid, sender, content, ts_str, 1 if is_from_me else 0,
                 media_type, filename, raw_blob),
            )
            conn.commit()
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Message parsing helpers
# ---------------------------------------------------------------------------
def _extract(msg: WAMessage):
    """Return (text, media_type, filename) from a waE2E Message."""
    if msg.conversation:
        return msg.conversation, None, None
    if msg.HasField("extendedTextMessage"):
        return msg.extendedTextMessage.text, None, None
    if msg.HasField("imageMessage"):
        return msg.imageMessage.caption, "image", None
    if msg.HasField("videoMessage"):
        return msg.videoMessage.caption, "video", None
    if msg.HasField("audioMessage"):
        return "", "audio", None
    if msg.HasField("documentMessage"):
        return msg.documentMessage.caption, "document", msg.documentMessage.fileName
    if msg.HasField("stickerMessage"):
        return "", "sticker", None
    return "", None, None


# ---------------------------------------------------------------------------
# Name resolution (contacts + group subjects + pushnames)
# ---------------------------------------------------------------------------
def _best_contact_name(info) -> str:
    for attr in ("FullName", "FirstName", "PushName", "BusinessName"):
        v = getattr(info, attr, "")
        if v:
            return v
    return ""


def _group_subject(gi) -> str:
    try:
        return gi.GroupName.Name
    except Exception:
        return ""


def _resolve_name(jid_str: str) -> str:
    return _names.get(jid_str, "")


def _apply_names_to_db():
    if not _names:
        return
    with _db_lock:
        conn = sqlite3.connect(MESSAGES_DB_PATH)
        try:
            conn.executemany(
                "UPDATE chats SET name=? WHERE jid=? AND (name IS NULL OR name='' OR name=jid)",
                [(n, j) for j, n in _names.items() if n],
            )
            conn.commit()
        finally:
            conn.close()


def _load_directory():
    """Pull the address book + joined groups so chats show real names."""
    if not _client:
        return
    try:
        for c in _client.contact.get_all_contacts():
            jid = Jid2String(c.JID)
            name = _best_contact_name(c.Info)
            if name:
                _names[jid] = name
    except Exception:
        print("[bridge] contact load error:\n" + traceback.format_exc(), flush=True)
    try:
        for g in _client.get_joined_groups():
            jid = Jid2String(g.JID)
            name = _group_subject(g)
            if name:
                _names[jid] = name
    except Exception:
        print("[bridge] group load error:\n" + traceback.format_exc(), flush=True)
    _apply_names_to_db()
    # Persist the full address book so contacts are searchable even if they
    # have never sent us a message (i.e. have no chat row yet).
    with _db_lock:
        conn = sqlite3.connect(MESSAGES_DB_PATH)
        try:
            conn.executemany(
                "INSERT INTO contacts (jid, name) VALUES (?, ?) "
                "ON CONFLICT(jid) DO UPDATE SET name=excluded.name",
                [(j, n) for j, n in _names.items() if n],
            )
            conn.commit()
        finally:
            conn.close()
    print(f"[bridge] resolved {len(_names)} contact/group names", flush=True)


# ---------------------------------------------------------------------------
# History sync (backfill of messages + media from before we connected)
# ---------------------------------------------------------------------------
def _handle_history_sync(client, event: HistorySyncEv):
    try:
        convs = event.Data.conversations
        total = 0
        for conv in convs:
            chat_jid = conv.ID
            if not chat_jid:
                continue
            chat_name = _resolve_name(chat_jid) or conv.name or conv.displayName or ""
            latest_raw_ts = None
            for hsm in conv.messages:
                wmi = hsm.message
                inner = wmi.message
                if not inner or not inner.ByteSize():
                    continue
                ts_str = _ts_to_str(wmi.messageTimestamp)
                # History-sync messages are not guaranteed to be in
                # chronological order, so keep the maximum timestamp rather
                # than whatever happens to be iterated last.
                try:
                    raw_ts = int(wmi.messageTimestamp)
                    if latest_raw_ts is None or raw_ts > latest_raw_ts:
                        latest_raw_ts = raw_ts
                except (TypeError, ValueError):
                    pass
                key = wmi.key
                is_from_me = bool(key.fromMe)
                sender = key.participant or chat_jid
                text, media_type, filename = _extract(inner)
                if not text and not media_type:
                    continue
                raw_blob = inner.SerializeToString()
                # capture pushname for direct chats if we have nothing better
                if wmi.pushName and sender not in _names:
                    _names[sender] = wmi.pushName
                _store_message(key.ID, chat_jid, sender, text or "", ts_str,
                               is_from_me, media_type, filename, raw_blob)
                total += 1
            if latest_raw_ts is not None:
                _upsert_chat(chat_jid, chat_name, _ts_to_str(latest_raw_ts))
        if total:
            print(f"[bridge] history sync: stored {total} messages "
                  f"across {len(convs)} conversations", flush=True)
            _apply_names_to_db()
            _emit_event("message.history_imported", {
                "event": "message.history_imported", "message_count": total,
                "conversation_count": len(convs), "timestamp": datetime.now().isoformat(),
            }, f"history:{total}:{int(time.time() // 300)}")
    except Exception:
        print("[bridge] history sync error:\n" + traceback.format_exc(), flush=True)


def _handle_message(client, event: MessageEv):
    try:
        src = event.Info.MessageSource
        chat_jid = Jid2String(src.Chat)
        sender = Jid2String(src.Sender) if src.Sender.User else chat_jid
        alternate = getattr(src, "SenderAlt", None)
        sender_alt = Jid2String(alternate) if alternate is not None and alternate.User else ""
        sender_phone = (sender if sender.endswith("@s.whatsapp.net") else
                        sender_alt if sender_alt.endswith("@s.whatsapp.net") else "")
        if sender.endswith("@lid") and sender_phone:
            _persist_contact(sender, sender_phone, _resolve_name(sender) or event.Info.Pushname or "")
        ts_str = _ts_to_str(event.Info.Timestamp)
        text, media_type, filename = _extract(event.Message)
        pushname = event.Info.Pushname or ""
        # Prefer a resolved contact/group name; fall back to live pushname.
        chat_name = _resolve_name(chat_jid)
        if not chat_name and not src.IsGroup:
            chat_name = pushname
        if pushname and sender not in _names:
            _names[sender] = pushname
        raw_blob = event.Message.SerializeToString()
        message_type = _message_type(event.Message, text, media_type)

        _upsert_chat(chat_jid, chat_name, ts_str)
        _store_message(
            event.Info.ID, chat_jid, sender, text or "", ts_str,
            src.IsFromMe, media_type, filename, raw_blob,
        )
        if media_type in {"image", "video", "audio", "document", "sticker"} and _auto_download_attachments():
            threading.Thread(target=download_media,args=(event.Info.ID,chat_jid),daemon=True).start()
        if not message_type.startswith("protocol."):
            _emit_event("message.sent" if src.IsFromMe else "message.received", {
                "event": "message.sent" if src.IsFromMe else "message.received",
                "message_id": event.Info.ID, "chat_jid": chat_jid, "sender_jid": sender,
                "timestamp": ts_str, "name": pushname or _resolve_name(sender) or None,
                "phone": sender_phone.split("@", 1)[0] if sender_phone else None,
                "message_type": message_type, "is_from_me": bool(src.IsFromMe),
                "text": text or "",
            }, f"message:{event.Info.ID}:{chat_jid}")
    except Exception:
        print("[bridge] error handling message:\n" + traceback.format_exc(), flush=True)


# ---------------------------------------------------------------------------
# Client setup / connection
# ---------------------------------------------------------------------------
def _build_client() -> NewClient:
    client = NewClient(SESSION_DB_PATH)

    @client.qr
    def _on_qr(_c, data_qr: bytes):
        code = data_qr.decode() if isinstance(data_qr, (bytes, bytearray)) else str(data_qr)
        print("\nScan this QR code with your WhatsApp app:", flush=True)
        print(f"QR_CODE_RAW:{code}", flush=True)

    @client.event(ConnectedEv)
    def _on_connected(_c, _e):
        global _connected, _login_in_progress
        _connected = True
        _login_in_progress = False
        print("[bridge] connected to WhatsApp", flush=True)
        _emit_event("connection.connected", {"event": "connection.connected",
                    "timestamp": datetime.now().isoformat()}, f"connected:{int(time.time() // 60)}")
        # Load contacts + group names in the background once connected.
        threading.Thread(target=_load_directory, daemon=True).start()

    @client.event(HistorySyncEv)
    def _on_history(c, e):
        _handle_history_sync(c, e)

    @client.event(PairStatusEv)
    def _on_pair(_c, e: PairStatusEv):
        print(f"[bridge] paired/logged in as {e.ID.User}", flush=True)
        print("QR_CODE_RAW:PAIRED", flush=True)

    @client.event(LoggedOutEv)
    def _on_logout(_c, _e):
        global _connected
        _connected = False
        print("[bridge] logged out — re-pair required", flush=True)
        _emit_event("connection.logged_out", {"event": "connection.logged_out",
                    "timestamp": datetime.now().isoformat()}, f"logout:{int(time.time() // 60)}")

    @client.event(MessageEv)
    def _on_message(c, e):
        _handle_message(c, e)

    return client


def _is_paired() -> bool:
    """True if a device session already exists (so we can auto-resume)."""
    try:
        from neonize.client import ClientFactory
        return len(ClientFactory.get_all_devices_from_db(SESSION_DB_PATH)) > 0
    except Exception:
        return os.path.exists(SESSION_DB_PATH) and os.path.getsize(SESSION_DB_PATH) > 0


def _run_connection():
    global _login_in_progress, _connected
    try:
        _client.connect()  # blocks until disconnected
    except Exception:
        print("[bridge] connection ended:\n" + traceback.format_exc(), flush=True)
    finally:
        _login_in_progress = False
        _connected = False


def start_login() -> tuple[bool, str]:
    """Begin pairing / connecting on demand without overlapping clients."""
    global _client, _connect_thread, _login_in_progress
    with _conn_lock:
        if _connect_thread and _connect_thread.is_alive():
            if _connected or _login_in_progress:
                return False, "already connecting or connected"
            return False, "previous attempt still stopping; retry shortly"
        if _client is None:
            _client = _build_client()
        _login_in_progress = not _is_paired()
        _connect_thread = threading.Thread(target=_run_connection, daemon=True)
        _connect_thread.start()
    _emit_event("pairing.started", {"event": "pairing.started",
                "timestamp": datetime.now().isoformat()}, f"pairing:{time.time_ns()}")
    return True, "login started - watch for the QR code" if _login_in_progress else "resuming existing session"


def stop_login() -> tuple[bool, str]:
    """Stop an unpaired attempt and wait for the blocking connect to return."""
    global _client, _connect_thread, _login_in_progress
    with _conn_lock:
        if _is_paired() or _connected:
            return False, "already paired; refusing to disconnect a live session"
        try:
            if _client and _connect_thread and _connect_thread.is_alive():
                # Modern Neonize's disconnect alone does not end blocking connect.
                stop = getattr(_client, 'stop', _client.disconnect)
                stop()
                _connect_thread.join(timeout=5)
                if _connect_thread.is_alive():
                    return False, "previous attempt still stopping"
            _connect_thread = None
            _client = None
            _login_in_progress = False
            return True, "login stopped"
        except Exception as e:
            return False, f"error: {e}"


def status() -> dict:
    account_phone = None
    if _connected and _client is not None:
        try:
            device = _client.me or _client.get_me()
            account_phone = _verified_account_phone(device)
        except Exception:
            # Connection state remains useful even when Neonize has not yet
            # exposed an authenticated device identity.
            account_phone = None
    return {
        "paired": _is_paired(),
        "connected": _connected,
        "login_in_progress": _login_in_progress,
        "account_phone": account_phone,
    }


def status_for_peer(address: str) -> dict:
    result = status()
    try:
        is_loopback = ipaddress.ip_address(address).is_loopback
    except ValueError:
        is_loopback = False
    if not is_loopback:
        result["account_phone"] = None
    return result


# ---------------------------------------------------------------------------
# Sending / downloading (called by the MCP tools)
# ---------------------------------------------------------------------------
def _to_jid(recipient: str):
    if "@" in recipient:
        user, server = recipient.split("@", 1)
        return build_jid(user, server)
    return build_jid(recipient)


def _record_outgoing(resp, jid_str, content, media_type=None, filename=None):
    try:
        mid = getattr(resp, "ID", "") or ""
        ts = getattr(resp, "Timestamp", None)
        ts_str = _ts_to_str(ts) if ts else datetime.now().isoformat(sep=" ")
        _upsert_chat(jid_str, "", ts_str)
        _store_message(mid, jid_str, jid_str, content or "", ts_str, True,
                       media_type, filename, b"")
        _emit_event("message.sent", {"event": "message.sent", "message_id": mid,
                    "chat_jid": jid_str, "sender_jid": jid_str, "timestamp": ts_str,
                    "message_type": media_type or ("text" if content else "unknown"),
                    "is_from_me": True, "text": content or ""}, f"message:{mid}:{jid_str}")
    except Exception:
        print("[bridge] error recording outgoing:\n" + traceback.format_exc(), flush=True)


def send_text(recipient: str, message: str) -> tuple[bool, str]:
    if not _client or not _connected:
        return False, "WhatsApp not connected (pair first via the login page)"
    try:
        jid = _to_jid(recipient)
        resp = _client.send_message(jid, message)
        _record_outgoing(resp, Jid2String(jid), message)
        return True, "message sent"
    except Exception as e:
        return False, f"send failed: {e}"


def send_file(recipient: str, media_path: str) -> tuple[bool, str]:
    if not _client or not _connected:
        return False, "WhatsApp not connected (pair first via the login page)"
    if not os.path.isfile(media_path):
        return False, f"file not found: {media_path}"
    try:
        jid = _to_jid(recipient)
        ext = os.path.splitext(media_path)[1].lower()
        images = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
        videos = {".mp4", ".mov", ".mkv", ".avi", ".webm"}
        audios = {".ogg", ".mp3", ".m4a", ".wav", ".aac", ".opus"}
        if ext in images:
            resp = _client.send_image(jid, media_path)
            mtype = "image"
        elif ext in videos:
            resp = _client.send_video(jid, media_path)
            mtype = "video"
        elif ext in audios:
            resp = _client.send_audio(jid, media_path)
            mtype = "audio"
        else:
            resp = _client.send_document(
                jid, media_path, filename=os.path.basename(media_path)
            )
            mtype = "document"
        _record_outgoing(resp, Jid2String(jid), "", mtype, os.path.basename(media_path))
        return True, "file sent"
    except Exception as e:
        return False, f"send failed: {e}"


def send_audio_msg(recipient: str, media_path: str) -> tuple[bool, str]:
    if not _client or not _connected:
        return False, "WhatsApp not connected (pair first via the login page)"
    if not os.path.isfile(media_path):
        return False, f"file not found: {media_path}"
    try:
        jid = _to_jid(recipient)
        # ptt=True => playable voice message; neonize transcodes via ffmpeg.
        resp = _client.send_audio(jid, media_path, ptt=True)
        _record_outgoing(resp, Jid2String(jid), "", "audio", os.path.basename(media_path))
        return True, "voice message sent"
    except Exception as e:
        return False, f"send failed: {e} (is ffmpeg installed?)"


def create_group(recipient_name: str, participants=None) -> tuple[bool, str, "dict | None"]:
    """Create a new WhatsApp group. participants is an optional list of phone
    numbers / JIDs; if empty the group is created with just you (the admin),
    and an invite link is returned so nobody is added without consent."""
    if not _client or not _connected:
        return False, "WhatsApp not connected (pair first via the login page)", None
    if not recipient_name:
        return False, "group name must be provided", None
    try:
        jids = [_to_jid(p) for p in (participants or []) if p]
        info = _client.create_group(recipient_name, jids)
        gjid = Jid2String(info.JID)
        _upsert_chat(gjid, recipient_name, datetime.now().isoformat(sep=" "))
        _emit_event("group.created", {"event": "group.created", "jid": gjid,
                    "name": recipient_name, "participants_added": len(jids)}, f"group:{gjid}")
        invite = ""
        try:
            invite = _client.get_group_invite_link(info.JID)
        except Exception:
            print("[bridge] invite-link fetch failed:\n" + traceback.format_exc(), flush=True)
        return True, "group created", {
            "jid": gjid,
            "name": recipient_name,
            "invite_link": invite,
            "participants_added": len(jids),
        }
    except Exception as e:
        return False, f"create failed: {e}", None


def create_channel(recipient_name: str, description: str = "") -> tuple[bool, str, "dict | None"]:
    """Create a new WhatsApp Channel (newsletter) — a one-way broadcast feed."""
    if not _client or not _connected:
        return False, "WhatsApp not connected (pair first via the login page)", None
    if not recipient_name:
        return False, "channel name must be provided", None
    try:
        meta = _client.create_newsletter(recipient_name, description or "", b"")
        cid = getattr(meta, "ID", "") or getattr(meta, "id", "") or ""
        _emit_event("channel.created", {"event": "channel.created", "id": str(cid),
                    "name": recipient_name}, f"channel:{cid}")
        return True, "channel created", {"id": str(cid), "name": recipient_name}
    except Exception as e:
        return False, f"create failed: {e}", None


def update_group_participants(group_jid: str, participants, action: str) -> tuple[bool, str, "dict | None"]:
    """Add / remove / promote / demote participants in a group.
    action is one of: add, remove, promote, demote."""
    if not _client or not _connected:
        return False, "WhatsApp not connected (pair first via the login page)", None
    if not group_jid or not participants:
        return False, "group_jid and participants are required", None
    action = (action or "").lower().strip()
    if action not in ("add", "remove", "promote", "demote"):
        return False, f"invalid action '{action}' (use add/remove/promote/demote)", None
    try:
        from neonize.utils.enum import ParticipantChange
        gjid = _to_jid(group_jid)
        jids = [_to_jid(p) for p in participants if p]
        _client.update_group_participants(gjid, jids, ParticipantChange(action))
        _emit_event("group.participants_updated", {"event": "group.participants_updated",
                    "group_jid": Jid2String(gjid), "action": action, "count": len(jids)},
                    f"participants:{Jid2String(gjid)}:{action}:{time.time_ns()}")
        return True, f"{action} applied to {len(jids)} participant(s)", {
            "group_jid": Jid2String(gjid),
            "action": action,
            "count": len(jids),
        }
    except Exception as e:
        return False, f"update failed: {e}", None


def download_media(message_id: str, chat_jid: str) -> "str | None":
    if not _client:
        return None
    with _db_lock:
        conn = sqlite3.connect(MESSAGES_DB_PATH)
        try:
            row = conn.execute(
                "SELECT raw_message, media_type, filename FROM messages "
                "WHERE id=? AND chat_jid=?",
                (message_id, chat_jid),
            ).fetchone()
        finally:
            conn.close()
    if not row or not row[0]:
        return None
    raw_blob, media_type, filename = row
    if not media_type:
        return None
    try:
        msg = WAMessage()
        msg.ParseFromString(raw_blob)
        ext = {"image": ".jpg", "video": ".mp4", "audio": ".ogg",
               "document": "", "sticker": ".webp"}.get(media_type, "")
        chat_dir_name = re.sub(r"[^A-Za-z0-9._-]", "_", chat_jid)
        if chat_dir_name in ("", ".", ".."):
            return None
        store_root = os.path.realpath(STORE_DIR)
        chat_dir = os.path.realpath(os.path.join(store_root, chat_dir_name))
        if os.path.commonpath((store_root, chat_dir)) != store_root:
            return None
        os.makedirs(chat_dir, exist_ok=True)
        name = os.path.basename((filename or f"{message_id}{ext}").replace("\\", "/"))
        if not name or name in (".", ".."):
            return None
        out_path = os.path.realpath(os.path.join(chat_dir, name))
        if os.path.commonpath((chat_dir, out_path)) != chat_dir:
            return None
        key=(message_id,chat_jid)
        with _download_lock:
            if key in _downloads_in_progress:
                return None
            if os.path.isfile(out_path) and os.path.getsize(out_path)>0:
                return out_path
            _downloads_in_progress.add(key)
        try:
            _client.download_any(msg, out_path)
        finally:
            with _download_lock:
                _downloads_in_progress.discard(key)
        _emit_event("message.media_downloaded", {"event": "message.media_downloaded",
                    "message_id": message_id, "chat_jid": chat_jid,
                    "filename": os.path.basename(out_path)}, f"download:{message_id}:{chat_jid}")
        return out_path
    except Exception:
        print("[bridge] download error:\n" + traceback.format_exc(), flush=True)
        return None


def _auto_download_attachments() -> bool:
    conn=None
    try:
        conn=sqlite3.connect(f"file:{MESSAGES_DB_PATH}?mode=ro",uri=True,timeout=1)
        row=conn.execute("SELECT value FROM panel_settings WHERE key='auto_download_media'").fetchone()
        return bool(row and row[0]=="1")
    except sqlite3.Error:
        return False
    finally:
        if conn: conn.close()


def _auto_download_images() -> bool:
    """Compatibility alias for older callers; the persisted flag covers all attachments."""
    return _auto_download_attachments()


# ---------------------------------------------------------------------------
# Control HTTP API (used by the QR login page)
# ---------------------------------------------------------------------------
class _ControlHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/status":
            # The control API listens on all interfaces in some deployments.
            self._json(200, status_for_peer(self.client_address[0]))
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/api/login":
            ok, msg = start_login()
            self._json(200, {"success": ok, "message": msg})
        elif self.path == "/api/logout":
            ok, msg = stop_login()
            self._json(200, {"success": ok, "message": msg})
        elif self.path == "/api/media/download":
            try:
                length=int(self.headers.get("Content-Length","0"))
                if length<1 or length>4096: raise ValueError
                body=json.loads(self.rfile.read(length).decode("utf-8"))
                message_id,chat_jid=body.get("message_id"),body.get("chat_jid")
                if not isinstance(message_id,str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,256}",message_id):
                    raise ValueError
                if not isinstance(chat_jid,str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,256}@[A-Za-z0-9._:-]{1,64}",chat_jid):
                    raise ValueError
                result=download_media(message_id,chat_jid)
                self._json(200 if result else 502,{"success":bool(result)})
            except (ValueError,TypeError,json.JSONDecodeError):
                self._json(400,{"success":False,"error":"invalid request"})
        else:
            self._json(404, {"error": "not found"})


def _start_control_server():
    srv = ThreadingHTTPServer((os.environ.get("WHATSAPP_CONTROL_HOST", "0.0.0.0"), CONTROL_PORT), _ControlHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"[bridge] control API on :{CONTROL_PORT} (/api/login, /api/logout, /api/status)", flush=True)


# ---------------------------------------------------------------------------
# Public bootstrap
# ---------------------------------------------------------------------------
def start():
    """Initialize DB + client + control server. Auto-resume only if paired;
    otherwise wait for an explicit /api/login (no QR codes on idle)."""
    global _client
    _init_db()
    threading.Thread(target=_webhook_worker, daemon=True).start()
    _client = _build_client()
    _start_control_server()
    if _is_paired():
        print("[bridge] existing session found — resuming connection", flush=True)
        start_login()
    else:
        print("[bridge] no session yet — POST /api/login to pair "
              "(no QR codes generated until then)", flush=True)


def _message_type(msg: WAMessage, text: str, media_type: str | None) -> str:
    if media_type:
        return media_type
    if text:
        return "text"
    if msg.HasField("protocolMessage"):
        protocol = msg.protocolMessage
        field = protocol.DESCRIPTOR.fields_by_name["type"]
        enum_value = field.enum_type.values_by_number.get(protocol.type)
        return "protocol." + (enum_value.name.lower() if enum_value else str(protocol.type))
    fields = [field.name for field, _ in msg.ListFields() if field.name != "messageContextInfo"]
    return fields[0] if fields else "unknown"


def _persist_contact(jid: str, phone_jid: str = "", name: str = "") -> None:
    phone = phone_jid.split("@", 1)[0] if phone_jid.endswith("@s.whatsapp.net") else ""
    with _db_lock:
        conn = sqlite3.connect(MESSAGES_DB_PATH)
        try:
            conn.execute("""INSERT INTO contacts (jid,name,phone_number) VALUES (?,?,?)
                ON CONFLICT(jid) DO UPDATE SET
                name=COALESCE(NULLIF(excluded.name,''),contacts.name),
                phone_number=COALESCE(NULLIF(excluded.phone_number,''),contacts.phone_number)""",
                         (jid, name or None, phone or None))
            if jid.endswith("@lid") and phone_jid:
                conn.execute("""INSERT INTO lid_mappings(lid_jid,phone_jid) VALUES (?,?)
                    ON CONFLICT(lid_jid) DO UPDATE SET phone_jid=excluded.phone_jid""",
                             (jid, phone_jid))
            conn.commit()
        finally:
            conn.close()


def _webhook_worker():
    while True:
        try:
            if dashboard_hooks.deliver_one(MESSAGES_DB_PATH):
                continue
        except Exception as exc:
            print(f"[bridge] webhook worker error ({type(exc).__name__})", flush=True)
        _webhook_wakeup.wait(2)
        _webhook_wakeup.clear()
