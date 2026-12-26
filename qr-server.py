"""
Serves the WhatsApp bridge's pairing QR code as a localhost web page.

WhatsApp rotates the pairing code every ~20s, so this tails the container's
logs for the latest `QR_CODE_RAW:` line, renders it to a PNG server-side
(no third-party services involved), and the page refreshes the image.

Usage:  python qr-server.py   ->  open http://localhost:8765
"""
import http.server
import os
import time
from pathlib import Path
import socketserver
import queue
import socket
import select
import struct
import subprocess
import threading
import io
import json
import urllib.request
import qrcode
import mimetypes
import sqlite3
import urllib.parse
import secrets
import sys
import base64
import hashlib
import hmac
import ipaddress
import re
from contextlib import closing

sys.path.insert(0, str(Path(__file__).parent / "whatsapp-mcp-server"))
import dashboard_hooks
import mcp_client_registry

PORT = int(os.environ.get("WHATSAPP_QR_PORT", "8765"))
CONTAINER = "whatsapp-mcp"
CONTROL_URL = os.environ.get("WHATSAPP_CONTROL_URL", "http://localhost:8080/api")   # bridge login control API
STORE_DIR = Path(os.environ.get("WHATSAPP_STORE_DIR", str(Path(__file__).parent / "whatsapp-mcp-server" / "store"))).resolve()
MEDIA_DIR = Path(os.environ.get("WHATSAPP_MEDIA_DIR", str(STORE_DIR))).resolve()
DB_PATH = STORE_DIR / "messages.db"
WEB_HOST = os.environ.get("WHATSAPP_QR_HOST", "127.0.0.1")
WEB_TOKEN = os.environ.get("WHATSAPP_WEB_TOKEN", "")
_latest = {"code": ""}
_SENSITIVE_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".log", ".env", ".pem", ".key", ".p12", ".pfx"}
_BLOCKED_SUFFIXES = {
    ".html", ".htm", ".xhtml", ".svg", ".js", ".mjs", ".css", ".php", ".asp", ".aspx",
    ".exe", ".dll", ".com", ".scr", ".msi", ".bat", ".cmd", ".ps1", ".sh", ".py", ".jar",
}
_MEDIA_SECRET = secrets.token_bytes(32)
_MEDIA_INDEX = {}
_CHAT_INDEX = {}
_DOWNLOAD_INDEX = {}
_MEDIA_LOCK = threading.Lock()
_MEDIA_EXTENSIONS = {
    "image": {".jpg", ".jpeg", ".png", ".webp", ".gif"},
    "video": {".mp4", ".mov", ".mkv", ".avi", ".webm"},
    "audio": {".ogg", ".mp3", ".m4a", ".wav", ".aac", ".opus"},
}
_MEDIA_TYPE_EXT = {"image": ".jpg", "video": ".mp4", "audio": ".ogg", "sticker": ".webp"}
_IMAGE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


_LIVE_CLIENTS = set()
_LIVE_LOCK = threading.Lock()
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_LIVE_EVENT_KEY = os.environ.get("WHATSAPP_LIVE_EVENT_KEY", "").strip().encode("utf-8")


def _broadcast_live_event(event_name, details, received_at=None):
    if not isinstance(event_name, str) or event_name not in dashboard_hooks.EVENTS:
        raise ValueError("Evento no catalogado.")
    if not isinstance(details, dict):
        raise ValueError("Detalles de evento no válidos.")
    with _LIVE_LOCK:
        if not _LIVE_CLIENTS:
            return
        data = json.dumps({"event_name": event_name,
                           "received_at": received_at or time.time(),
                           "details": details}, ensure_ascii=False).encode("utf-8")
        for client in _LIVE_CLIENTS:
            try:
                client.put_nowait(data)
            except queue.Full:
                # A slow listener must not block HTTP delivery.
                try:
                    client.get_nowait()
                    client.put_nowait(data)
                except (queue.Empty, queue.Full):
                    pass


def _ws_frame(opcode, payload=b""):
    size = len(payload)
    if size < 126:
        header = bytes((0x80 | opcode, size))
    elif size <= 65535:
        header = bytes((0x80 | opcode, 126)) + struct.pack("!H", size)
    else:
        header = bytes((0x80 | opcode, 127)) + struct.pack("!Q", size)
    return header + payload


def _read_exact(sock, size):
    result = bytearray()
    while len(result) < size:
        chunk = sock.recv(size - len(result))
        if not chunk:
            raise ConnectionError("WebSocket closed")
        result.extend(chunk)
    return bytes(result)


def _ws_control(sock):
    first, second = _read_exact(sock, 2)
    opcode = first & 0x0F
    size = second & 0x7F
    # Listener has no data messages; only masked, bounded, final control frames.
    if first & 0xF0 != 0x80 or not second & 0x80 or size > 125 or opcode not in (8, 9, 10):
        sock.sendall(_ws_frame(8, struct.pack("!H", 1002)))
        return False
    mask = _read_exact(sock, 4)
    payload = bytes(v ^ mask[i % 4] for i, v in enumerate(_read_exact(sock, size)))
    if opcode == 8:
        sock.sendall(_ws_frame(8, payload))
        return False
    if opcode == 9:
        sock.sendall(_ws_frame(10, payload))
    return True


def _visible_file(path):
    try:
        rel = path.relative_to(MEDIA_DIR)
    except ValueError:
        return False
    return (path.is_file() and not path.is_symlink()
            and path.suffix.lower() not in _SENSITIVE_SUFFIXES
            and path.suffix.lower() not in _BLOCKED_SUFFIXES
            and not path.name.lower().startswith(("session.db", "messages.db"))
            and not any(part.startswith(".") for part in rel.parts))


def _file_kind(path):
    suffix = path.suffix.lower()
    if suffix in _MEDIA_EXTENSIONS["image"]:
        try:
            with path.open("rb") as source:
                head = source.read(16)
            if any(head.startswith(signature) for signature, _ in _IMAGE_SIGNATURES) or (
                len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"
            ):
                return "image"
        except OSError:
            return "document"
        return "document"
    return next((kind for kind, extensions in _MEDIA_EXTENSIONS.items() if suffix in extensions), "document")


def _safe_mime(path):
    """Only serve verified raster images inline; unknown documents stay opaque."""
    try:
        with path.open("rb") as source:
            head = source.read(16)
        for signature, mime in _IMAGE_SIGNATURES:
            if head.startswith(signature):
                return mime
        if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            return "image/webp"
    except OSError:
        pass
    if _file_kind(path) in {"audio", "video"}:
        return mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return "application/octet-stream"


def _clean_chat_name(name, jid=""):
    value = name if isinstance(name, str) else ""
    if value.strip() and value.strip() != jid:
        return "".join(ch for ch in value.strip() if ch.isprintable())[:100] or "Conversación"
    if jid.endswith("@g.us"):
        return "Grupo de WhatsApp"
    if jid.endswith("@newsletter"):
        return "Canal de WhatsApp"
    if jid.endswith("@broadcast"):
        return "Lista de difusión"
    if jid.endswith("@s.whatsapp.net") or jid.endswith("@lid"):
        return "Sin identificar"
    return "Conversación"


def _chat_display_name(db, jid, stored_name, tables):
    """Resolve only this chat's own identity, including WhatsApp LID mappings."""
    valid_stored = stored_name if isinstance(stored_name, str) and stored_name.strip() and stored_name.strip() != jid else ""
    candidates = [jid]
    verified_phone_jids = []
    if "lid_mappings" in tables:
        mapping_columns = {row[1] for row in db.execute("PRAGMA table_info(lid_mappings)")}
        if {"lid_jid", "phone_jid"}.issubset(mapping_columns):
            mapped = db.execute("SELECT phone_jid FROM lid_mappings WHERE lid_jid=?", (jid,)).fetchone()
            if mapped and mapped[0]:
                candidates.append(mapped[0])
                if mapped[0].endswith("@s.whatsapp.net"):
                    verified_phone_jids.append(mapped[0])
            inverse = db.execute("SELECT lid_jid FROM lid_mappings WHERE phone_jid=?", (jid,)).fetchone()
            if inverse and inverse[0]:
                candidates.append(inverse[0])

    contacts = {}
    if "contacts" in tables:
        contact_columns = {row[1] for row in db.execute("PRAGMA table_info(contacts)")}
        if "jid" in contact_columns:
            fields = ["jid"]
            if "name" in contact_columns:
                fields.append("name")
            if "phone_number" in contact_columns:
                fields.append("phone_number")
            placeholders = ",".join("?" for _ in set(candidates))
            rows = db.execute(
                f"SELECT {','.join(fields)} FROM contacts WHERE jid IN ({placeholders})",
                tuple(dict.fromkeys(candidates)),
            ).fetchall()
            for row in rows:
                contacts[row[0]] = dict(zip(fields, row))

    def usable_contact_name(record):
        value = record.get("name") if record else None
        return value.strip() if isinstance(value, str) and value.strip() and value.strip() not in candidates else ""

    if valid_stored:
        return _clean_chat_name(valid_stored, jid)
    for candidate in candidates:
        name = usable_contact_name(contacts.get(candidate))
        if name:
            return _clean_chat_name(name, jid)

    is_direct = jid.endswith("@lid") or jid.endswith("@s.whatsapp.net")
    if is_direct:
        verified_numbers = []
        for candidate in candidates:
            record = contacts.get(candidate) or {}
            number = record.get("phone_number")
            if isinstance(number, str) and re.fullmatch(r"\+?[\d ()-]{5,24}", number.strip()):
                digits = re.sub(r"\D", "", number)
                if 5 <= len(digits) <= 15:
                    verified_numbers.append(("+" if number.strip().startswith("+") else "") + digits)
        verified_phone_jids.extend(
            candidate for candidate in candidates if candidate.endswith("@s.whatsapp.net")
        )
        for phone_jid in verified_phone_jids:
            number = phone_jid.split("@", 1)[0].split(":", 1)[0]
            if number.isdigit() and 5 <= len(number) <= 15:
                verified_numbers.append(number)
        if verified_numbers:
            return f"Contacto · número verificado {verified_numbers[0]}"
    return _clean_chat_name("", jid)


def _raw_message_info(raw):
    """Return local preview metadata/text only; never expose protobuf identifiers."""
    if not raw:
        return "unknown", "", ""
    try:
        from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message
        message = Message.FromString(bytes(raw))
    except Exception:
        return "unknown", "", ""
    if message.HasField("protocolMessage"):
        protocol = message.protocolMessage
        field = protocol.DESCRIPTOR.fields_by_name.get("type")
        enum_value = field.enum_type.values_by_number.get(protocol.type) if field and field.enum_type else None
        return "protocol", "", enum_value.name.lower() if enum_value else "unknown"
    if message.HasField("conversation"):
        return "text", message.conversation, ""
    if message.HasField("extendedTextMessage"):
        return "text", message.extendedTextMessage.text, ""
    for field, kind, text_field in (
        ("imageMessage", "image", "caption"),
        ("videoMessage", "video", "caption"),
        ("audioMessage", "audio", ""),
        ("documentMessage", "document", "caption"),
        ("stickerMessage", "sticker", ""),
    ):
        if message.HasField(field):
            value = getattr(message, field)
            return kind, getattr(value, text_field) if text_field else "", ""
    fields = [field.name for field, _ in message.ListFields() if field.name != "messageContextInfo"]
    return (fields[0], "", "") if fields else ("unknown", "", "")


def _is_nonhuman_protocol_event(raw):
    """Classify protocol/system-only records using protobuf metadata only."""
    if not raw:
        return False
    try:
        from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message
        message = Message.FromString(bytes(raw))
    except Exception:
        return False
    fields = {field.name for field, _ in message.ListFields()}
    if "protocolMessage" in fields:
        return True
    system_only = {
        "messageContextInfo",
        "senderKeyDistributionMessage",
        "messageHistoryBundle",
        "messageHistoryNotice",
        "placeholderMessage",
    }
    return bool(fields) and fields.issubset(system_only)


def _delete_token(table, rowid, identity):
    identity_bytes=json.dumps(identity,ensure_ascii=False,separators=(",",":"),default=str).encode("utf-8")
    digest = hmac.new(
        _MEDIA_SECRET, f"local-delete:{table}:{int(rowid)}\0".encode("ascii")+identity_bytes,
        hashlib.sha256,
    ).hexdigest()
    return f"{int(rowid)}.{digest}"


def _delete_token_rowid(token):
    if not isinstance(token, str):
        return None
    match = re.fullmatch(r"([1-9][0-9]{0,18})\.([a-f0-9]{64})", token)
    if not match:
        return None
    return int(match.group(1))


def _jid_query_variants(jid):
    """Include phone-device JIDs that resolve to the same account/chat JID."""
    variants = [jid]
    if isinstance(jid, str) and jid.endswith("@s.whatsapp.net"):
        user = jid.split("@", 1)[0].split(":", 1)[0]
        if user.isdigit():
            base = f"{user}@s.whatsapp.net"
            if base not in variants:
                variants.append(base)
            return variants, f"{user}:*@s.whatsapp.net"
    return variants, None


def _contact_phone(jid, stored_phone, db, tables):
    """Expose a phone only when backed by a phone JID or explicit LID mapping."""
    def clean(value):
        if not isinstance(value, str):
            return ""
        digits = re.sub(r"\D", "", value)
        return digits if 5 <= len(digits) <= 15 else ""

    if isinstance(jid, str) and jid.endswith("@s.whatsapp.net"):
        number = clean(jid.split("@", 1)[0].split(":", 1)[0])
        if number:
            return number
    if isinstance(jid, str) and jid.endswith("@lid") and "lid_mappings" in tables:
        mapped = db.execute(
            "SELECT phone_jid FROM lid_mappings WHERE lid_jid=?", (jid,)
        ).fetchone()
        if mapped and isinstance(mapped[0], str) and mapped[0].endswith("@s.whatsapp.net"):
            number = clean(mapped[0].split("@", 1)[0].split(":", 1)[0])
            if number:
                return number
    # A phone_number column is accepted only for a phone-addressed contact;
    # it is not sufficient to turn an unresolved LID into a phone number.
    return clean(stored_phone) if isinstance(jid, str) and jid.endswith("@s.whatsapp.net") else ""


def _latest_nonprotocol_message(db, jid, columns):
    if not {"chat_jid", "timestamp"}.issubset(columns):
        return None
    raw_expr = "raw_message" if "raw_message" in columns else "NULL"
    content_expr = "content" if "content" in columns else "NULL"
    media_expr = "media_type" if "media_type" in columns else "NULL"
    filename_expr = "filename" if "filename" in columns else "NULL"
    variants, device_pattern = _jid_query_variants(jid)
    clauses = ["chat_jid IN (" + ",".join("?" for _ in variants) + ")"]
    params = list(variants)
    if device_pattern:
        clauses.append("chat_jid GLOB ?")
        params.append(device_pattern)
    rows = db.execute(
        f"""SELECT rowid,timestamp,{content_expr},{media_expr},{filename_expr},{raw_expr}
            FROM messages WHERE {' OR '.join(clauses)}
            ORDER BY timestamp DESC,rowid DESC""",
        params,
    )
    for row in rows:
        if not _is_nonhuman_protocol_event(row[5]):
            return row
    return None


def _chat_display_for_message(db, chat_jid, stored_name, tables):
    if not chat_jid:
        return stored_name or "Chat"
    variants, device_pattern = _jid_query_variants(chat_jid)
    clauses = ["jid IN (" + ",".join("?" for _ in variants) + ")"]
    params = list(variants)
    if device_pattern:
        clauses.append("jid GLOB ?")
        params.append(device_pattern)
    row = db.execute(
        f"SELECT jid,name FROM chats WHERE {' OR '.join(clauses)} LIMIT 1", params
    ).fetchone()
    return _chat_display_name(db, row[0], row[1], tables) if row else _chat_display_name(
        db, chat_jid, stored_name, tables
    )


def _resolve_delete_token(table, token, identity):
    rowid=_delete_token_rowid(token)
    if rowid is None:
        return None
    expected = _delete_token(table, rowid, identity).split(".", 1)[1]
    match=re.fullmatch(r"[1-9][0-9]{0,18}\.([a-f0-9]{64})",token)
    if not match:
        return None
    return rowid if hmac.compare_digest(match.group(1), expected) else None


def _preview_for_record(content, media_type, filename, raw_message):
    raw_kind, raw_text, protocol_kind = _raw_message_info(raw_message)
    text = (content or "").strip() or (raw_text or "").strip()
    media = (media_type or "").strip().lower() or (
        raw_kind if raw_kind in {"image", "video", "audio", "document", "sticker"} else ""
    )
    if text:
        return text, "text", raw_kind, protocol_kind
    labels = {
        "image": "Imagen adjunta",
        "video": "Vídeo adjunto",
        "audio": "Audio adjunto",
        "document": "Documento adjunto",
        "sticker": "Sticker",
    }
    if media:
        label = labels.get(media, "Adjunto")
        if filename and media == "document":
            label = f"{label}: {Path(filename).name[:80]}"
        return label, "media", raw_kind, protocol_kind
    return "", "empty", raw_kind, protocol_kind


def _event_label(protocol_kind):
    known = {
        "history_sync_notification": "Evento de sincronización del historial",
        "message_revoke": "Evento de mensaje",
        "ephemeral_setting": "Evento de configuración del chat",
        "app_state_sync_key_share": "Evento de sincronización",
    }
    return known.get(protocol_kind, "Evento de protocolo")


def _media_capability(path):
    relative = path.relative_to(MEDIA_DIR).as_posix()
    stat = path.stat()
    file_id = hmac.new(_MEDIA_SECRET, f"{relative}\0{stat.st_size}\0{stat.st_mtime_ns}".encode(), hashlib.sha256).hexdigest()[:32]
    token = hmac.new(_MEDIA_SECRET, f"serve:{file_id}".encode(), hashlib.sha256).hexdigest()
    with _MEDIA_LOCK:
        _MEDIA_INDEX[file_id] = relative
    return file_id, token


def _resolve_media(file_id, token):
    if not re.fullmatch(r"[a-f0-9]{32}", file_id or ""):
        return None
    expected = hmac.new(_MEDIA_SECRET, f"serve:{file_id}".encode(), hashlib.sha256).hexdigest()
    if not token or not hmac.compare_digest(token, expected):
        return None
    with _MEDIA_LOCK:
        relative = _MEDIA_INDEX.get(file_id)
    if not relative:
        return None
    try:
        path = (MEDIA_DIR / relative).resolve(strict=True)
        if not path.is_relative_to(MEDIA_DIR) or not _visible_file(path):
            return None
        # Reject a changed/replaced file; refresh the gallery to issue a fresh capability.
        current_id, _ = _media_capability(path)
        if current_id != file_id:
            return None
        return path
    except (OSError, RuntimeError, ValueError):
        return None


def _bridge_status():
    try:
        with urllib.request.urlopen(CONTROL_URL + "/status", timeout=3) as r:
            data=json.load(r)
        connected=bool(data.get("connected"))
        phone=data.get("account_phone")
        if (not connected or not isinstance(phone,str)
                or not re.fullmatch(r"\+[1-9][0-9]{6,14}",phone)):
            phone=None
        return {"available":True,"paired":bool(data.get("paired")),"connected":connected,"login_in_progress":bool(data.get("login_in_progress")),"account_phone":phone}
    except (OSError,ValueError,TypeError):
        return {"available":False,"paired":False,"connected":False,"login_in_progress":False,"account_phone":None}


def _bridge_post(path):
    try:
        req = urllib.request.Request(CONTROL_URL + path, data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except Exception as e:
        return 502, json.dumps({"success": False, "message": str(e)}).encode()


def _request_media_download(message_id, chat_jid):
    data=json.dumps({"message_id":message_id,"chat_jid":chat_jid}).encode()
    req=urllib.request.Request(CONTROL_URL+"/media/download",data=data,method="POST",
        headers={"Content-Type":"application/json"})
    with urllib.request.urlopen(req,timeout=60) as response:
        return json.load(response)

def tail_logs():
    # In native mode, follow the private local process log instead of Docker.
    log_path = os.environ.get("WHATSAPP_LOCAL_LOG")
    if log_path:
        path = Path(log_path)
        while not path.exists():
            time.sleep(0.2)
        with path.open(encoding="utf-8", errors="replace") as log:
            log.seek(0, 2)  # discard old/expired pairing codes
            while True:
                line = log.readline()
                if not line:
                    time.sleep(0.15)
                    continue
                if "QR_CODE_RAW:" in line:
                    _latest["code"] = line.split("QR_CODE_RAW:", 1)[1].strip()
        return
    # Follow the container's stdout and keep the most recent QR code.
    proc = subprocess.Popen(
        ["docker", "logs", "-f", "--tail", "50", CONTAINER],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1,
    )
    for line in proc.stdout:
        marker = "QR_CODE_RAW:"
        if marker in line:
            _latest["code"] = line.split(marker, 1)[1].strip()

def render_png(code):
    qr = qrcode.QRCode(box_size=8, border=2)
    qr.add_data(code)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()

PAGE = """<!doctype html><html lang="es"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>WhatsApp &#183; Panel local</title><style>
:root{color-scheme:dark;--bg:#101511;--panel:#1a211c;--line:#2b382f;--green:#57d68d;--muted:#9eaaa2}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:#eaf1eb;font:13px system-ui,Segoe UI,sans-serif;overflow-x:hidden}
header{display:flex;align-items:center;gap:16px;padding:7px max(12px,calc((100vw - 1120px)/2));border-bottom:1px solid var(--line);background:#141b16}
header strong{color:var(--green);font-size:15px;white-space:nowrap}nav{display:flex;gap:4px;flex-wrap:wrap}a{color:inherit;text-decoration:none;padding:6px 8px;border-radius:6px}a:hover,.active{background:#26372c;color:var(--green)}
main{max-width:1120px;margin:14px auto;padding:0 12px}.card{background:var(--panel);border:1px solid var(--line);border-radius:9px;padding:10px;margin:7px 0}
h1{font-size:19px;margin:0 0 10px}h2{font-size:14px;margin:0 0 7px}.muted{color:var(--muted)}.metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:7px}
.metric-card{margin:0;padding:8px 10px}.metric{font-size:22px;font-weight:700;color:var(--green);line-height:1.1}.section{margin-top:10px}
button,input,select{font:inherit;color:inherit;background:#101712;border:1px solid #405045;border-radius:6px;padding:6px 8px;min-width:0}button{cursor:pointer;background:#254331;color:#dff8e7}button.secondary{background:#242d27}button.danger{background:#512d2d}
label{display:grid;gap:3px}.row{display:flex;gap:7px;align-items:center;flex-wrap:wrap}.notice{color:#f3cc89}.chat-list{border-top:1px solid var(--line)}
.chat-row{border-bottom:1px solid var(--line)}.chat-row summary{list-style:none;cursor:pointer;display:grid;grid-template-columns:minmax(120px,1fr) minmax(150px,2fr) minmax(105px,auto);gap:10px;align-items:center;padding:7px 2px}
.chat-row summary::-webkit-details-marker{display:none}.chat-name{font-weight:650}.chat-snippet{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:#c4cec6}.chat-time{color:var(--muted);text-align:right;font-size:11px;white-space:nowrap}.preview-time{color:#bdc9c0;font-size:11px}.chat-detail{padding:2px 6px 7px 14px}.message-line{display:grid;grid-template-columns:50px minmax(0,1fr) auto;gap:8px;padding:4px 0;border-top:1px solid #263129}.message-from{color:var(--green);font-size:12px}.message-text{overflow-wrap:anywhere}.message-time{color:var(--muted);font-size:11px}
.client-line{display:grid;grid-template-columns:minmax(130px,1fr) minmax(140px,2fr);gap:8px;padding:5px 2px;border-top:1px solid var(--line)}
.mcp-view{overflow-y:scroll;scrollbar-color:#668675 #1a211c;scrollbar-width:auto}
.mcp-view body{overflow-x:clip}
.mcp-view::-webkit-scrollbar{width:12px}.mcp-view::-webkit-scrollbar-track{background:#1a211c}.mcp-view::-webkit-scrollbar-thumb{background:#668675;border:2px solid #1a211c;border-radius:8px}
.mcp-view header{position:sticky;top:0;z-index:10}
.mcp-grid{display:grid;grid-template-columns:minmax(0,1fr) minmax(170px,220px);gap:9px;align-items:start}
.mcp-main,.mcp-clients{min-width:0}.mcp-main .card,.mcp-clients.card{margin-top:0}
.mcp-clients{grid-column:2;grid-row:1}.mcp-main{grid-column:1;grid-row:1}
.mcp-client{padding:4px 2px;border-top:1px solid var(--line);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mcp-status{font-size:11px;line-height:1.35;margin-bottom:5px;overflow-wrap:anywhere}
.mcp-route{font-size:12px;line-height:1.5;overflow-wrap:anywhere}.mcp-note{font-size:11px;color:var(--muted)}
.mcp-main code{overflow-wrap:anywhere}
.hook-form{display:grid;grid-template-columns:minmax(145px,1.1fr) minmax(200px,2fr) minmax(150px,1.3fr) auto auto;gap:7px;align-items:end}.hook-form label{font-size:11px;color:var(--muted)}.hook-form input,.hook-form select{width:100%;font-size:12px}
.table-wrap{width:100%;overflow-x:auto}table{width:100%;border-collapse:collapse;table-layout:fixed}th,td{text-align:left;vertical-align:middle;border-top:1px solid var(--line);padding:6px 5px;overflow-wrap:anywhere}th{font-size:11px;color:var(--muted);font-weight:600}td.actions{white-space:nowrap}td.actions button{padding:4px 6px;margin:1px;font-size:11px}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(155px,1fr));gap:8px}.file-card{padding:8px;margin:0;min-width:0}.file-name{font-weight:600;overflow-wrap:anywhere}.file-meta{font-size:11px;color:var(--muted);overflow-wrap:anywhere;margin-top:3px}
.preview{width:100%;aspect-ratio:16/10;display:flex;align-items:center;justify-content:center;background:#0d120e;border-radius:6px;overflow:hidden;margin-bottom:6px}.preview img,.preview video{width:100%;height:100%;object-fit:cover}.preview video{background:#000}.preview.missing{flex-direction:column;gap:4px;color:#c2c9c3;text-align:center;padding:8px}.file-icon{font-size:27px;color:var(--green);font-weight:750}.audio-preview{width:100%;margin:7px 0}.file-actions{display:flex;gap:6px;margin-top:7px}.file-actions a{padding:4px 7px;border:1px solid #405045;border-radius:6px;font-size:11px}.gallery-filters{display:flex;flex-wrap:wrap;gap:7px;min-width:0;max-width:100%}.filter-pill{padding:6px 8px;border:1px solid transparent;border-radius:6px;background:transparent;color:#eaf1eb;cursor:pointer}.filter-pill:hover,.filter-pill.active{background:#26372c;color:var(--green)}.filter-pill.active{font-weight:650}.filter-pill:focus-visible{outline:2px solid #b5f7c5;outline-offset:2px}.gallery-controls{gap:8px 12px;margin-bottom:12px}.pager{margin-top:8px}
.live-toolbar{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:12px;align-items:start}.live-subscriptions{display:flex;flex-wrap:wrap;gap:5px 12px;margin-top:8px}.live-subscription{display:inline-flex;grid-template-columns:auto 1fr;align-items:center;gap:5px;white-space:nowrap;font-size:11px}.live-subscription input{margin:0}.live-state{display:grid;gap:5px;justify-items:end;font-size:11px}.live-events{table-layout:auto}.live-events td:first-child{white-space:nowrap}.live-summary{max-width:520px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:11px;margin-top:2px}.live-details{min-width:52px}.live-details pre{max-width:min(65vw,650px);max-height:300px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;font:11px/1.35 Consolas,monospace;margin:5px 0 0}.live-details summary{cursor:pointer;color:var(--green)}
#qr{background:white;padding:8px;border-radius:8px;max-width:100%;height:auto}.qr-copy{margin:4px 0 8px;color:var(--muted)}
@media(max-width:720px){.chat-time{white-space:normal;max-width:110px}.live-toolbar{grid-template-columns:minmax(0,1fr)}.live-state{justify-items:start}header{display:block}nav{margin-top:5px}.hook-form{grid-template-columns:repeat(2,minmax(0,1fr))}.hook-form .wide{grid-column:1/-1}.metrics{grid-template-columns:repeat(2,minmax(0,1fr))}.chat-row summary{grid-template-columns:minmax(0,1fr) auto}.chat-snippet{grid-column:1/-1;grid-row:2}.chat-time{grid-column:2;grid-row:1}.tiles{grid-template-columns:repeat(auto-fill,minmax(135px,1fr))}.mcp-grid{grid-template-columns:minmax(0,1fr)}.mcp-clients{grid-column:1;grid-row:1}.mcp-main{grid-column:1;grid-row:2}}
@media(max-width:420px){main{padding:0 8px}.hook-form{grid-template-columns:1fr}.hook-form .wide{grid-column:auto}.client-line{grid-template-columns:1fr;gap:2px}td.actions button{padding:3px 4px}th,td{padding:5px 3px}}
.received-events summary{cursor:pointer}.received-events .table-wrap{max-height:300px;overflow:auto;margin-top:8px}.event-meta{font-size:11px;overflow-wrap:anywhere}.event-status{margin:6px 0;font-size:11px}
.json-node{display:block;font:12px/1.5 Consolas,monospace;overflow-wrap:anywhere;white-space:pre-wrap}.json-branch>summary{cursor:pointer;color:#85c9f0}.json-children{margin-left:14px;padding-left:9px;border-left:1px solid #365246}.json-value{color:#c3dfec}.event-meta{min-width:180px;max-width:640px}nav a.qr-disconnected{background:#562c31;color:#ffd2d4;font-weight:700}nav a.qr-connected{color:var(--green)}nav a.qr-pending{background:#584927;color:#ffe0a2}.connection-indicator{font-weight:700;padding:8px 0}.qr-disconnected.connection-indicator{color:#ff9797}.qr-connected.connection-indicator{color:var(--green)}.qr-pending.connection-indicator{color:#ffd47d}
 nav{width:100%;align-items:center}nav .nav-spacer{flex:1}nav .nav-group{display:flex;gap:4px;flex-wrap:wrap;align-items:center}.nav-link{white-space:nowrap}.qr-indicator{display:inline-block;width:9px;height:9px;border-radius:50%;background:#a2a9a4;margin-right:5px;vertical-align:1px}.qr-connected .qr-indicator{background:#57d68d;box-shadow:0 0 7px #57d68d}.qr-pending .qr-indicator{background:#ffcb66;box-shadow:0 0 7px #ffcb66}.qr-disconnected .qr-indicator{background:#ff6b6b;box-shadow:0 0 7px #ff6b6b}.list-table{width:100%}.list-table td{padding:7px 5px}.toggle-setting{display:flex;align-items:center;gap:8px}.gallery-caption{margin-top:5px;color:#d4e0d6;overflow-wrap:anywhere}.gallery-card{min-height:100%}.small-note{font-size:11px;color:var(--muted)}
</style><header><strong>WhatsApp MCP</strong><nav><span class="nav-group"><a class="nav-link" href="/dashboard">Resumen</a><a class="nav-link" href="/chats">Chats</a><a class="nav-link" href="/mensajes">Mensajes</a><a class="nav-link" href="/contactos">Contactos</a><a class="nav-link" href="/galeria">Galer&#237;a</a></span><span class="nav-spacer"></span><span class="nav-group"><a class="nav-link" href="/mcp-panel">MCP</a><a class="nav-link" href="/hooks">Hooks</a><a class="nav-link" href="/hooks-live">Hooks Live</a><a class="nav-link" href="/configuracion">Configuraci&#243;n</a><a class="nav-link qr-ind-link" href="/qr"><span class="qr-indicator" aria-hidden="true"></span><span class="qr-label" aria-live="polite">QR</span></a></span></nav></header>
<main id="app"><p class="muted">Cargando panel local...</p></main>
<script>
const app=document.querySelector('#app');let path=location.pathname;
if(path==='/mcp-panel')document.documentElement.classList.add('mcp-view');
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const req=async(url,opt={})=>{let r=await fetch(url,{cache:'no-store',...opt});let d=await r.json();if(!r.ok){let e=Error(d.error||'Error');e.status=r.status;throw e}return d};
function markNav(){document.querySelectorAll('nav a').forEach(a=>a.classList.toggle('active',a.getAttribute('href')===path||(path==='/'&&a.getAttribute('href')==='/dashboard')))}
document.querySelectorAll('nav a').forEach(a=>a.addEventListener('click',e=>{if(e.button!==0||e.ctrlKey||e.metaKey||e.shiftKey||e.altKey)return;e.preventDefault();navigate(a.getAttribute('href'))}));
  let refreshTimer=null, refreshBusy=false, refreshVisibilityHandler=null;
  let hooksRefreshBusy=false, hookListSignature='', hookEventsSignature='';
let connectionBusy=false;
async function refreshConnection(){if(connectionBusy)return;connectionBusy=true;try{const st=await req('/api/connection');const state=!st.available?'No disponible':st.connected?'Conectado':st.login_in_progress?'Esperando escaneo':st.paired?'Vinculado, desconectado':'Sin vincular';const cls=st.connected?'qr-connected':st.login_in_progress?'qr-pending':'qr-disconnected';const link=document.querySelector('nav a[href="/qr"]');if(link){link.classList.remove('qr-connected','qr-pending','qr-disconnected');link.classList.add(cls);link.title='Estado de WhatsApp: '+state;link.setAttribute('aria-label','QR, '+state)}const badge=document.querySelector('#connection-state');if(badge){badge.className='connection-indicator '+cls;badge.textContent=state}const account=document.querySelector('#account-phone');if(account)account.textContent=st.connected&&st.account_phone?'Cuenta vinculada: '+st.account_phone:'N\u00famero no disponible';const gen=document.querySelector('#gen');if(gen){gen.disabled=st.connected||st.login_in_progress;gen.textContent=st.paired?'Reconectar':'Generar QR'}const stop=document.querySelector('#stop');if(stop)stop.disabled=!st.login_in_progress;return st}catch(e){const link=document.querySelector('nav a[href="/qr"]');if(link){link.classList.remove('qr-connected','qr-pending');link.classList.add('qr-disconnected');link.title='Estado de WhatsApp no disponible';link.setAttribute('aria-label','QR, estado no disponible')}const account=document.querySelector('#account-phone');if(account)account.textContent='N\u00famero no disponible'}finally{connectionBusy=false}}

const when=s=>{if(!s)return '?';const v=String(s).replace(' ','T');const d=new Date(v);return Number.isNaN(d.getTime())?String(s).slice(0,16):d.toLocaleString([], {dateStyle:'short',timeStyle:'short'})};
function schedulePeriodicRefresh(fn){if(refreshTimer!==null)clearInterval(refreshTimer);if(refreshVisibilityHandler)document.removeEventListener('visibilitychange',refreshVisibilityHandler);const run=()=>{if(!document.hidden)void fn()};refreshVisibilityHandler=run;document.addEventListener('visibilitychange',run);refreshTimer=setInterval(run,30000)}
function noAccess(){app.innerHTML='<h1>Resumen</h1><p class="notice">No se muestran datos porque el servidor no permite esta lectura.</p>'}
async function dashboard(){app.innerHTML=`<h1>Resumen</h1><section class="metrics" id="metrics"></section><section class="card section"><h2>Chats recientes</h2><div id="chat-list" class="chat-list"><p class="muted">Cargando...</p></div></section>`;await refreshDashboard();schedulePeriodicRefresh(refreshDashboard)}
async function refreshDashboard(){
 if(refreshBusy||!document.querySelector('#metrics'))return;
 refreshBusy=true;
 const expanded=new Set([...document.querySelectorAll('.chat-row[open]')].map(e=>e.dataset.chatId));
 const scrollY=window.scrollY;
 try{
  const [counts,chats]=await Promise.all([req('/api/dashboard'),req('/api/recent-chats?limit=20')]);
   document.querySelector('#metrics').innerHTML=[['Chats',counts.chats],['Mensajes',counts.messages],['Ficheros',counts.files],['Multimedia',counts.media]].map(x=>`<div class="card metric-card"><div class="muted">${x[0]}</div><div class="metric">${x[1]}</div></div>`).join('');
  const list=document.querySelector('#chat-list');
  list.innerHTML=chats.items.map(c=>`<details class="chat-row" data-chat-id="${esc(c.id)}" ${expanded.has(c.id)?'open':''}><summary><span class="chat-name">${esc(c.name)}</span><span class="chat-snippet">${c.preview_is_older?`<span class="preview-time">Contenido de ${esc(when(c.preview_timestamp))} &#183; </span>`:``}${esc(c.snippet)}</span><time class="chat-time">${c.timestamp?`${c.activity_kind==='protocol'?'Evento &#183; ':''}Actividad ${esc(when(c.timestamp))}`:``}</time></summary><div class="chat-detail"><span class="muted">Cargando unos pocos mensajes...</span></div></details>`).join('')||'<p class="muted">No hay chats para mostrar.</p>';
  list.dataset.loaded='1';
  list.querySelectorAll('.chat-row').forEach(row=>row.addEventListener('toggle',()=>{if(row.open)loadChat(row)}));
  for(const row of list.querySelectorAll('.chat-row[open]'))await loadChat(row,true);
  window.scrollTo(0,scrollY);
 }catch(e){
  const list=document.querySelector('#chat-list');
  if((e.status===401||e.status===403)&&!list?.dataset.loaded)noAccess();
  else if(list&&!list.dataset.loaded)list.innerHTML='<p class="notice">No se pudo actualizar este resumen.</p>';
 }finally{refreshBusy=false}
}
async function loadChat(row,force=false){if(row.dataset.loading==='1'||(row.dataset.loaded==='1'&&!force))return;row.dataset.loading='1';const area=row.querySelector('.chat-detail');try{const d=await req('/api/chat-messages?id='+encodeURIComponent(row.dataset.chatId));area.innerHTML=d.items.map(m=>`<div class="message-line"><span class="message-from">${esc(m.from)}</span><span class="message-text">${esc(m.text)}</span><time class="message-time">${esc(when(m.timestamp))}</time></div>`).join('')||'<span class="muted">Sin mensajes recientes.</span>';row.dataset.loaded='1'}catch(e){if(e.status===401||e.status===403)noAccess();else area.innerHTML='<span class="notice">No se pudo leer este chat.</span>'}finally{delete row.dataset.loading}}
async function mcpPanel(){app.innerHTML=`<h1>MCP</h1><div class="mcp-grid"><aside class="card mcp-clients" aria-labelledby="mcp-client-title"><h2 id="mcp-client-title">Clientes MCP <span id="client-count"></span></h2><div id="mcp-clients" class="muted">Consultando sesiones...</div></aside><div class="mcp-main"><section class="card"><h2>Rutas MCP</h2><div id="mcp-routes" class="mcp-route muted">Consultando cat&#225;logo...</div></section><section class="card"><h2>Herramientas MCP</h2><div id="mcp-tools" class="mcp-route muted">Consultando cat&#225;logo...</div></section></div></div>`;await refreshMcp();schedulePeriodicRefresh(refreshMcp)}
async function refreshMcp(){
 if(refreshBusy||!document.querySelector('#mcp-clients'))return;
 refreshBusy=true;
 try{
  const [mcpResult,catalogResult]=await Promise.allSettled([req('/api/mcp-clients'),req('/api/mcp-catalog')]);
  if(mcpResult.status==='fulfilled'){
   const mcp=mcpResult.value, clients=Array.isArray(mcp.clients)?mcp.clients:[], observable=mcp.transport==='Streamable HTTP (sesiones con estado)';
   const count=document.querySelector('#client-count'),list=document.querySelector('#mcp-clients');
   if(count)count.textContent=observable?`(${clients.length})`:'(no observable)';
   const note=observable?'Sesiones registradas; no confirma conexión abierta.':(mcp.observation||'Transporte MCP no observable.');
    const html=`<div class="mcp-status muted">${esc(note)}</div>${clients.map(c=>{const name=c.name.toLowerCase()==='opencode'?'OpenCode':c.name;return `<div class="mcp-client" title="${esc(name)}${c.synthetic?' (sintético)':''}"><b>${esc(name)}</b>${c.synthetic?' <span class="muted">(ejemplo)</span>':''}</div>`}).join('')}`;
   if(list&&list.innerHTML!==html)list.innerHTML=html;
  }
  if(catalogResult.status==='fulfilled'){
   const cat=catalogResult.value,routes=document.querySelector('#mcp-routes'),tools=document.querySelector('#mcp-tools');
   if(routes&&tools){
    if(!cat.available){routes.textContent='Catálogo no disponible desde este panel.';tools.textContent='Catálogo no disponible desde este panel.'}
    else{
     const routeHtml=(cat.routes.map(r=>`<div><b>${esc(r.methods.join(' / '))}</b> <code>${esc(r.path)}</code></div>`).join('')||'<div>Este transporte no expone rutas HTTP observables.</div>')+`<div class="mcp-note">${cat.preview?'Vista previa de desarrollo; no es el servidor activo.':'Cat&#225;logo al iniciar; puede desactualizarse tras una parada inesperada.'}</div>`;
     const toolHtml=cat.tools.map(t=>`<div class="client-line"><code>${esc(t.name)}</code><span>${esc(t.description)}</span></div>`).join('')||'<p class="muted">No hay tools registradas.</p>';
     if(routes.innerHTML!==routeHtml)routes.innerHTML=routeHtml;
     if(tools.innerHTML!==toolHtml)tools.innerHTML=toolHtml;
    }
   }
  }
 }finally{refreshBusy=false}
}
function galleryIcon(f){const ext=(f.name.split('.').pop()||'FILE').toUpperCase().slice(0,5);return f.kind==='document'?ext:f.kind.toUpperCase()}
 let gallerySignature='',galleryRefreshTimer=null,galleryBusy=false,galleryRequestId=0;function scheduleGalleryRefresh(page,type){if(galleryRefreshTimer!==null)clearInterval(galleryRefreshTimer);galleryRefreshTimer=setInterval(()=>{if(!document.hidden&&!galleryBusy&&location.pathname==='/galeria')void gallery(page,type,true)},4000)}async function gallery(page=0,type='all',poll=false){if(poll&&galleryBusy)return;const requestId=++galleryRequestId;galleryBusy=true;let d;try{d=await req(`/api/gallery?page=${page}&type=${encodeURIComponent(type)}`)}catch(e){if(requestId===galleryRequestId){galleryBusy=false;noAccess()}return}if(requestId!==galleryRequestId)return;galleryBusy=false;const signature=`${page}:${type}:${JSON.stringify(d)}`;if(signature===gallerySignature&&document.querySelector('.gallery-filters'))return;gallerySignature=signature;app.innerHTML=`<h1>Galer&#237;a local</h1><div class="row gallery-controls"><div class="gallery-filters" role="group" aria-label="Filtrar archivos">${[['all','Todos'],['image','Im&#225;genes'],['document','Documentos'],['audio','Audio'],['video','V&#237;deo']].map(([value,label])=>`<button type="button" class="filter-pill ${value===type?'active':''}" data-type="${value}" aria-pressed="${value===type}">${label}</button>`).join('')}</div><span class="muted">${d.total} archivos &#183; ${d.available} locales &#183; ${d.not_downloaded} no descargados &#183; p&#225;gina ${page+1}</span></div><div class="tiles">${d.items.map(f=>`<article class="card file-card gallery-card"><div class="file-name">${esc(f.caption||f.name)}</div>${f.caption?`<div class="gallery-caption">${esc(f.name)}</div>`:''}<div class="file-meta">${esc(f.kind)}${f.mime_type?` &#183; ${esc(f.mime_type)}`:''}</div>${!f.available?`<div class="preview missing"><span class="file-icon">${esc(galleryIcon(f))}</span><b>No descargado localmente</b></div>`:f.kind==='image'?`<a href="${esc(f.url)}" target="_blank" rel="noopener noreferrer"><div class="preview"><img loading="lazy" src="${esc(f.url)}" alt="${esc(f.caption||f.name)}"></div></a>`:f.kind==='video'?`<div class="preview"><video controls preload="metadata" playsinline src="${esc(f.url)}"></video></div>`:f.kind==='audio'?`<audio class="audio-preview" controls preload="none" src="${esc(f.url)}"></audio>`:`<div class="preview"><span class="file-icon">${esc(galleryIcon(f))}</span></div>`}${f.available?`<div class="file-meta">${esc(f.size_label)}</div><div class="file-actions">${f.kind!=='document'?`<a href="${esc(f.url)}" target="_blank" rel="noopener noreferrer">Abrir</a>`:''}<a href="${esc(f.download_url)}" download="${esc(f.download_name)}">Descargar</a></div>`:`<div class="file-meta">Vista previa y apertura no disponibles</div><button class="manual-download" data-download="${esc(f.download_id)}">Descargar</button>`}</article>`).join('')||'<p class="muted">No hay archivos para este filtro.</p>'}</div><div class="row pager"><button id="prev" ${page<=0?'disabled':''}>Anterior</button><button id="next" ${!d.more?'disabled':''}>Siguiente</button></div>`;document.querySelectorAll('.filter-pill').forEach(b=>b.onclick=()=>gallery(0,b.dataset.type));document.querySelector('#prev').onclick=()=>gallery(page-1,type);document.querySelector('#next').onclick=()=>gallery(page+1,type);document.querySelectorAll('.manual-download').forEach(b=>b.onclick=async()=>{b.disabled=true;b.textContent='Descargando…';try{await req('/api/media/download',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:b.dataset.download})});gallerySignature='';await gallery(page,type)}catch(e){b.disabled=false;b.textContent='Reintentar descarga';b.title=e.message}});scheduleGalleryRefresh(page,type)}
async function dataPage(kind,page=0,notice=''){const names={chats:['Chats','/api/chats'],messages:['Mensajes','/api/messages'],contacts:['Contactos','/api/contacts']},[title,endpoint]=names[kind];let d;try{d=await req(`${endpoint}?page=${page}&size=20`)}catch(e){noAccess();return}if(page>0&&!d.items.length&&d.total){return dataPage(kind,page-1,notice)}const cols=kind==='chats'?['Chat','Vista previa','Actividad','Acciones']:kind==='messages'?['Chat','Mensaje','Hora','Acciones']:['Contacto','Tel\u00e9fono','Acciones'];const scope=kind==='chats'?'Borrado local: elimina solo este chat y sus mensajes asociados; no afecta WhatsApp remoto.':kind==='messages'?'Borrado local: elimina solo el registro seleccionado de esta SQLite; no afecta WhatsApp remoto.':'Borrado local: elimina solo este contacto de esta SQLite; no afecta WhatsApp remoto.';app.innerHTML=`<h1>${title}</h1><p class="small-note">${scope}</p><p id="delete-result" class="small-note" aria-live="polite">${esc(notice)}</p><section class="card"><div class="table-wrap"><table><thead><tr>${cols.map(x=>`<th>${x}</th>`).join('')}</tr></thead><tbody>${d.items.map(x=>kind==='chats'?`<tr><td>${esc(x.name)}</td><td>${esc(x.preview)}</td><td>${esc(when(x.timestamp))}</td><td class="actions"><button class="danger local-delete" data-token="${esc(x.delete_token)}">Borrar</button></td></tr>`:kind==='messages'?`<tr><td>${esc(x.chat)}</td><td>${esc(x.text)}</td><td>${esc(when(x.timestamp))}</td><td class="actions"><button class="danger local-delete" data-token="${esc(x.delete_token)}">Borrar</button></td></tr>`:`<tr><td>${esc(x.name)}</td><td>${esc(x.phone||'?')}</td><td class="actions"><button class="danger local-delete" data-token="${esc(x.delete_token)}">Borrar</button></td></tr>`).join('')||`<tr><td colspan="${cols.length}" class="muted">No hay datos.</td></tr>`}</tbody></table></div><p class="small-note">${d.total} registros locales &#183; p&aacute;gina ${page+1}</p><div class="row pager"><button id="prev" ${page<=0?'disabled':''}>Anterior</button><button id="next" ${!d.more?'disabled':''}>Siguiente</button></div></section>`;document.querySelector('#prev').onclick=()=>dataPage(kind,page-1);document.querySelector('#next').onclick=()=>dataPage(kind,page+1);document.querySelectorAll('.local-delete').forEach(button=>button.onclick=async()=>{const confirmation=kind==='chats'?'Se borrar\u00e1 este chat y todos sus mensajes asociados \u00fanicamente de la SQLite local de WhatsApp MCP. No se borrar\u00e1 nada en WhatsApp. \u00bfContinuar?':kind==='messages'?'Se borrar\u00e1 \u00fanicamente este registro de la SQLite local de WhatsApp MCP. No se borrar\u00e1 nada en WhatsApp. \u00bfContinuar?':'Se borrar\u00e1 \u00fanicamente este contacto de la SQLite local de WhatsApp MCP. No se borrar\u00e1 nada en WhatsApp. \u00bfContinuar?';if(!confirm(confirmation))return;button.disabled=true;try{const result=await req('/api/local-record',{method:'DELETE',headers:{'Content-Type':'application/json'},body:JSON.stringify({kind:kind==='chats'?'chat':kind==='messages'?'message':'contact',token:button.dataset.token})});const detail=kind==='chats'?`Chat local borrado; mensajes asociados: ${result.messages_deleted}.`:'Registro local borrado.';await dataPage(kind,page,detail)}catch(e){button.disabled=false;const status=document.querySelector('#delete-result');if(status)status.textContent=e.message||'No se pudo borrar el registro local.'}});schedulePeriodicRefresh(()=>dataPage(kind,page))}
async function settings(){let d;try{d=await req('/api/settings')}catch(e){noAccess();return}app.innerHTML=`<h1>Configuración de WhatsApp MCP</h1><section class="card"><h2>Descarga de adjuntos</h2><label class="toggle-setting"><input id="auto-download" type="checkbox" ${d.auto_download_media?'checked':''}> Descargar adjuntos autom&aacute;ticamente</label><p class="small-note">Descarga autom&aacute;ticamente los adjuntos nuevos recibidos mientras est&aacute; activado. No descarga el historial anterior; los pendientes pueden descargarse manualmente desde Galer&iacute;a.</p><p id="settings-status" class="small-note" aria-live="polite"></p></section>`;document.querySelector('#auto-download').onchange=async e=>{const box=e.target;box.disabled=true;try{await req('/api/settings',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({auto_download_media:box.checked})});document.querySelector('#settings-status').textContent='Preferencia guardada.'}catch(err){box.checked=!box.checked;document.querySelector('#settings-status').textContent='No se pudo guardar; vuelve a intentarlo.'}finally{box.disabled=false}}}
let liveSocket=null,liveRetry=null,liveRows=[],liveSelected=new Set(),liveCount=0;
function stopLiveStream(){clearTimeout(liveRetry);liveRetry=null;if(liveSocket){const ws=liveSocket;liveSocket=null;ws.close()}liveRows=[];liveSelected.clear();liveCount=0}
function liveSummary(details){const d=details&&typeof details==='object'?details:{};const parts=[];if(d.name)parts.push(String(d.name));if(d.message_type)parts.push(String(d.message_type));if(d.text)parts.push(String(d.text).trim().slice(0,100));if(!parts.length&&d.action)parts.push(String(d.action));return parts.join(' / ')||'Evento recibido'}
function paintLiveEvents(){const body=document.querySelector('#live-events-body');if(!body)return;const visible=liveRows.filter(e=>liveSelected.has(e.event_name));body.innerHTML=visible.map(e=>`<tr><td class="live-time">${esc(when(new Date(e.received_at*1000).toISOString()))}</td><td><b>${esc(e.event_name)}</b><div class="muted live-summary">${esc(liveSummary(e.details))}</div></td><td><details class="live-details"><summary>JSON</summary><pre>${esc(JSON.stringify(e.details,null,2))}</pre></details></td></tr>`).join('')||'<tr><td colspan="3" class="muted">Sin eventos de los tipos seleccionados.</td></tr>';const count=document.querySelector('#live-event-count');if(count)count.textContent=`${visible.length} visibles / ${liveCount} recibidos`}
function connectLiveEvents(){const status=document.querySelector('#live-status');if(!status||liveSocket)return;status.textContent='Conectando al flujo de eventos reales...';const scheme=location.protocol==='https:'?'wss:':'ws:';const ws=new WebSocket(scheme+'//'+location.host+'/api/hooks/live');liveSocket=ws;ws.onopen=()=>{if(liveSocket===ws){const el=document.querySelector('#live-status');if(el)el.textContent='Conectado / esperando eventos reales'}};ws.onmessage=event=>{if(liveSocket!==ws)return;try{const item=JSON.parse(event.data);if(!item||typeof item.event_name!=='string')return;liveRows.unshift(item);liveRows=liveRows.slice(0,100);liveCount++;paintLiveEvents()}catch(e){}};ws.onerror=()=>{};ws.onclose=()=>{if(liveSocket!==ws)return;liveSocket=null;const el=document.querySelector('#live-status');if(el)el.textContent='Flujo desconectado / reconectando...';liveRetry=setTimeout(connectLiveEvents,2000)}}
async function hooks(){let events,items;try{[events,items]=await Promise.all([req('/api/events'),req('/api/hooks')])}catch(e){noAccess();return}hookEventsSignature=JSON.stringify(events);hookListSignature=JSON.stringify(items);app.innerHTML=`<h1>Eventos y webhooks</h1><section class="card"><form id="form" class="hook-form"><input type="hidden" name="id"><label>Evento<select name="event_name">${events.map(e=>`<option value="${esc(e.name)}">${esc(e.name)}</option>`).join('')}</select></label><label class="wide">Destino HTTP(S)<input required maxlength="2048" type="url" name="url" placeholder="https://&#8230;" autocomplete="url"></label><label>Clave (opcional)<input type="password" maxlength="4096" name="secret" autocomplete="new-password" placeholder="Vac&#237;a conserva la actual"></label><label><span>Estado</span><span><input type="checkbox" name="enabled" checked> Activo</span></label><div class="row"><button>Guardar</button><button type="button" class="secondary" id="cancel" hidden>Cancelar</button></div></form></section><section class="card"><div class="table-wrap"><table><thead><tr><th>Evento / destino</th><th>Estado</th><th>Clave</th><th>Acciones</th></tr></thead><tbody id="hooks-list-body">${items.map(h=>`<tr><td><b>${esc(h.event_name)}</b><br><span class="muted">${esc(h.url)}</span></td><td>${h.enabled?'Activo':'Inactivo'}</td><td>${h.has_secret?'Configurada':'?'}</td><td class="actions"><button class="secondary" data-edit="${esc(h.id)}">Editar</button><button class="secondary" data-toggle="${esc(h.id)}" data-on="${!h.enabled}">${h.enabled?'Pausar':'Activar'}</button><button class="danger" data-delete="${esc(h.id)}">Borrar</button></td></tr>`).join('')||'<tr><td colspan="4" class="muted">No hay destinos configurados.</td></tr>'}</tbody></table></div></section>`;let form=document.querySelector('#form');form.onsubmit=async e=>{e.preventDefault();let x=Object.fromEntries(new FormData(form));x.enabled=form.elements.enabled.checked;try{await req('/api/hooks'+(x.id?'/'+encodeURIComponent(x.id):''),{method:x.id?'PUT':'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(x)});hooks()}catch(err){alert(err.message)}};bindHookActions(items,form);schedulePeriodicRefresh(refreshHooksLists)}
async function hooksLive(){stopLiveStream();app.innerHTML=`<h1>Hooks Live</h1><section class="card live-toolbar"><div><b>Suscripciones de eventos</b><p class="muted">Solo muestra eventos reales recibidos por el flujo local; no lee destinos ni configuraciones de webhooks.</p><div id="live-subscriptions" class="live-subscriptions muted">Cargando tipos?</div></div><div class="live-state"><span id="live-status" role="status" aria-live="polite">Preparando flujo?</span><span id="live-event-count" class="muted"></span></div></section><section class="card"><div class="table-wrap"><table class="live-events"><thead><tr><th>Hora</th><th>Evento</th><th>Datos originales</th></tr></thead><tbody id="live-events-body"><tr><td colspan="3" class="muted">Conectando?</td></tr></tbody></table></div></section>`;let types;try{types=await req('/api/events')}catch(e){noAccess();return}const holder=document.querySelector('#live-subscriptions');if(!holder)return;holder.innerHTML=types.map(e=>`<label class="live-subscription"><input type="checkbox" value="${esc(e.name)}" checked><span>${esc(e.label)}</span></label>`).join('');liveSelected=new Set(types.map(e=>e.name));holder.querySelectorAll('input[type="checkbox"]').forEach(box=>box.onchange=()=>{if(box.checked)liveSelected.add(box.value);else liveSelected.delete(box.value);paintLiveEvents()});paintLiveEvents();connectLiveEvents()}
window.addEventListener('pagehide',stopLiveStream);
function bindHookActions(items,form){
 const cancel=document.querySelector('#cancel');if(cancel)cancel.onclick=()=>hooks();
 document.querySelectorAll('[data-edit]').forEach(b=>b.onclick=()=>{const h=items.find(z=>z.id===b.dataset.edit);if(!h)return;form.elements.id.value=h.id;form.elements.event_name.value=h.event_name;form.elements.url.value=h.url;form.elements.secret.value='';form.elements.enabled.checked=!!h.enabled;document.querySelector('#cancel').hidden=false;form.scrollIntoView({block:'nearest'})});
 document.querySelectorAll('[data-toggle]').forEach(b=>b.onclick=async()=>{try{await req('/api/hooks/'+encodeURIComponent(b.dataset.toggle),{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:b.dataset.on==='true'})});hooks()}catch(e){alert(e.message)}});
 document.querySelectorAll('[data-delete]').forEach(b=>b.onclick=async()=>{if(confirm('Borrar destino?')){try{await req('/api/hooks/'+encodeURIComponent(b.dataset.delete),{method:'DELETE'});hooks()}catch(e){alert(e.message)}}});
}
async function refreshHooksLists(){
 const form=document.querySelector('#form'),tbody=document.querySelector('#hooks-list-body');
 if(hooksRefreshBusy||!form||!tbody)return;
 hooksRefreshBusy=true;
 try{
  const [eventResult,hooksResult]=await Promise.allSettled([req('/api/events'),req('/api/hooks')]);
  if(eventResult.status==='fulfilled'){
   const events=Array.isArray(eventResult.value)?eventResult.value:[],signature=JSON.stringify(events),select=form.elements.event_name,current=select.value;
   const currentStillAvailable=events.some(e=>e.name===current);
   if(signature!==hookEventsSignature&&(!current||currentStillAvailable)){
    const options=events.map(e=>`<option value="${esc(e.name)}">${esc(e.name)}</option>`).join('');
    if(select.innerHTML!==options)select.innerHTML=options;
    if(currentStillAvailable)select.value=current;
    hookEventsSignature=signature;
   }
  }
  if(hooksResult.status==='fulfilled'){
   const items=Array.isArray(hooksResult.value)?hooksResult.value:[],signature=JSON.stringify(items);
   if(signature!==hookListSignature){
    tbody.innerHTML=items.map(h=>`<tr><td><b>${esc(h.event_name)}</b><br><span class="muted">${esc(h.url)}</span></td><td>${h.enabled?'Activo':'Inactivo'}</td><td>${h.has_secret?'Configurada':'?'}</td><td class="actions"><button class="secondary" data-edit="${esc(h.id)}">Editar</button><button class="secondary" data-toggle="${esc(h.id)}" data-on="${!h.enabled}">${h.enabled?'Pausar':'Activar'}</button><button class="danger" data-delete="${esc(h.id)}">Borrar</button></td></tr>`).join('')||'<tr><td colspan="4" class="muted">No hay destinos configurados.</td></tr>';
    bindHookActions(items,form);hookListSignature=signature;
   }
  }
 }finally{hooksRefreshBusy=false}
}
async function qr(){app.innerHTML=`<h1>Vincular dispositivo</h1><section class="card"><p class="qr-copy">El QR solo aparece despu&#233;s de solicitarlo. Det&#233;n pairing al terminar.</p><div class="row"><button id="gen">Generar QR</button><button id="stop" class="secondary">Detener</button></div><p id="connection-state" class="connection-indicator">Consultando estado...</p><p id="account-phone" class="muted" aria-live="polite">N&#250;mero no disponible</p><p id="status" class="muted"></p><img id="qr" width="240" hidden alt="QR de emparejamiento"></section>`;let active=false,last='';async function tick(){if(!active)return;let c=(await (await fetch('/code',{cache:'no-store'})).text()).trim();if(c==='PAIRED'){active=false;document.querySelector('#status').textContent='Dispositivo emparejado.';document.querySelector('#qr').hidden=true;refreshConnection()}else{document.querySelector('#status').textContent=c?'C\u00f3digo disponible; se actualizar\u00e1 al rotar.':'Esperando el c\u00f3digo...';if(c&&c!==last){last=c;document.querySelector('#qr').src='/qr.png?t='+Date.now();document.querySelector('#qr').hidden=false}if(active)setTimeout(tick,1000)}}document.querySelector('#gen').onclick=async()=>{active=true;last='';let r=await req('/start',{method:'POST'});document.querySelector('#status').textContent=r.message||'Iniciando...';tick()};document.querySelector('#stop').onclick=async()=>{active=false;await req('/stop',{method:'POST'});document.querySelector('#qr').hidden=true;document.querySelector('#status').textContent='Detenido.';refreshConnection()};refreshConnection();if((await req('/api/connection')).login_in_progress){active=true;tick()}}
const routes={"/":dashboard,"/dashboard":dashboard,"/chats":()=>dataPage('chats'),"/mensajes":()=>dataPage('messages'),"/contactos":()=>dataPage('contacts'),"/mcp-panel":mcpPanel,"/galeria":()=>gallery(),"/hooks":hooks,"/hooks-live":hooksLive,"/configuracion":settings,"/qr":qr};
async function loadRoute(){path=location.pathname;if(path!=='/hooks-live'&&liveSocket)stopLiveStream();document.documentElement.classList.toggle('mcp-view',path==='/mcp-panel');markNav();if(refreshTimer!==null){clearInterval(refreshTimer);refreshTimer=null}try{await(routes[path]||dashboard)()}catch(e){app.innerHTML=`<h1>No se pudo cargar</h1><p class="notice">${esc(e.message)}</p>`}}
function navigate(next){if(!routes[next])return;history.pushState({},'',next);void loadRoute()}
window.addEventListener('popstate',()=>void loadRoute());refreshConnection();setInterval(refreshConnection,2500);void loadRoute();
</script></main></html>"""

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, body, ctype, status=200):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' blob: data:; media-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
    def _authorized(self):
        try:
            host = (urllib.parse.urlsplit("//" + self.headers.get("Host", "")).hostname or "").lower()
        except ValueError:
            host = ""
        if WEB_HOST in ("127.0.0.1", "localhost", "::1"):
            return host in ("localhost", "127.0.0.1", "::1")
        if not WEB_TOKEN or not host:
            return False
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return secrets.compare_digest(auth[7:], WEB_TOKEN)
        if auth.startswith("Basic "):
            try:
                password = base64.b64decode(auth[6:], validate=True).decode("utf-8").split(":", 1)[1]
                return secrets.compare_digest(password, WEB_TOKEN)
            except (ValueError, UnicodeDecodeError, IndexError):
                return False
        return False

    def _deny(self):
        body = json.dumps({"error": "Autenticación requerida."}).encode("utf-8")
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="WhatsApp MCP local", charset="UTF-8"')
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, status=200):
        self._send(json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", status)

    def _send_file(self, path, download=False):
        size = path.stat().st_size
        start, end, status = 0, max(0, size - 1), 200
        range_header = self.headers.get("Range", "")
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
            if not match or size == 0:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            left, right = match.groups()
            if left:
                start = int(left)
                end = min(int(right), size - 1) if right else size - 1
            else:
                suffix = int(right or "0")
                start = max(0, size - suffix)
                end = size - 1
            if start >= size or end < start:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        name = path.name.replace("\r", "_").replace("\n", "_")
        safe_mime = _safe_mime(path)
        disposition = "attachment" if download or safe_mime == "application/octet-stream" else "inline"
        self.send_response(status)
        self.send_header("Content-Type", safe_mime)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Disposition",
                         f"{disposition}; filename=\"download\"; filename*=UTF-8''{urllib.parse.quote(name, safe='')}")
        self.send_header("Content-Length", str(max(0, end - start + 1)))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with path.open("rb") as source:
                source.seek(start)
                remaining = max(0, end - start + 1)
                while remaining and (chunk := source.read(min(64 * 1024, remaining))):
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _body(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length < 0 or length > 16384:
            raise ValueError("Tamaño de petición no válido.")
        raw = self.rfile.read(length)
        obj = json.loads(raw.decode("utf-8")) if raw else {}
        if not isinstance(obj, dict):
            raise ValueError("Se esperaba un objeto JSON.")
        return obj

    def _counts(self):
        if not DB_PATH.exists():
            return {"chats": 0, "messages": 0, "files": 0, "media": 0}
        with closing(sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            chats = db.execute("SELECT COUNT(*) FROM chats").fetchone()[0] if "chats" in tables else 0
            messages = 0
        files = [p for p in MEDIA_DIR.rglob("*") if _visible_file(p) and p != DB_PATH and not p.name.endswith(("-wal", "-shm"))]
        media = sum(p.suffix.lower() in {".jpg",".jpeg",".png",".webp",".gif",".mp4",".mov",".mkv",".webm",".ogg",".mp3",".m4a",".wav",".aac",".opus"} for p in files)
        with closing(sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)) as db:
            if "messages" in tables:
                cols={r[1] for r in db.execute("PRAGMA table_info(messages)")}
                raw_expr="raw_message" if "raw_message" in cols else "NULL"
                for (raw,) in db.execute(f"SELECT {raw_expr} FROM messages"):
                    if _is_nonhuman_protocol_event(raw):
                        continue
                    messages+=1
        return {"chats": chats, "messages": messages, "files": len(files), "media": media}

    def _list_page(self, query, kind):
        try:
            page=max(0,min(100000,int(query.get("page",["0"])[0])))
            size=max(1,min(50,int(query.get("size",["20"])[0])))
        except ValueError:
            self._json({"error":"Página no válida."},400);return
        if not DB_PATH.exists(): self._json({"items":[],"total":0,"page":page,"more":False});return
        try:
            with closing(sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro",uri=True,timeout=2)) as db:
                tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if kind=="contacts":
                    rows=db.execute("""SELECT rowid,jid,name,phone_number FROM contacts
                        ORDER BY COALESCE(NULLIF(name,''),phone_number,'Contacto') COLLATE NOCASE""").fetchall() if "contacts" in tables else []
                    total=db.execute("SELECT COUNT(*) FROM contacts").fetchone()[0] if "contacts" in tables else 0
                    items=[{"name":n or "Contacto","phone":_contact_phone(jid,p,db,tables),
                            "delete_token":_delete_token("contacts",rid,jid)}
                           for rid,jid,n,p in rows[page*size:page*size+size]]
                elif kind=="chats":
                    chat_rows=db.execute("SELECT rowid,jid,name FROM chats").fetchall()
                    message_columns={r[1] for r in db.execute("PRAGMA table_info(messages)")}
                    rows=[]
                    for rid,jid,name in chat_rows:
                        latest=_latest_nonprotocol_message(db,jid,message_columns)
                        rows.append((rid,jid,name,latest[2] if latest else None,
                                     latest[1] if latest else "",latest[3] if latest else None,
                                     latest[4] if latest else None,latest[5] if latest else None))
                    rows.sort(key=lambda r:(bool(r[4]),r[4] or "",-r[0]),reverse=True)
                    total=db.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
                    items=[{"name":_chat_display_name(db,jid,name,tables),
                            "preview":_preview_for_record(content,media,filename,raw)[0] if content or media or filename or raw else "Sin mensajes recientes",
                            "timestamp":stamp or "","delete_token":_delete_token("chats",rid,jid)}
                            for rid,jid,name,content,stamp,media,filename,raw in rows[page*size:page*size+size]]
                else:
                    columns={r[1] for r in db.execute("PRAGMA table_info(messages)")}
                    raw_expr="m.raw_message" if "raw_message" in columns else "NULL"
                    id_expr="m.id" if "id" in columns else "NULL"
                    content_expr="m.content" if "content" in columns else "NULL"
                    mine_expr="m.is_from_me" if "is_from_me" in columns else "0"
                    media_expr="m.media_type" if "media_type" in columns else "NULL"
                    filename_expr="m.filename" if "filename" in columns else "NULL"
                    rows=db.execute(f"""SELECT m.rowid,{id_expr},m.chat_jid,{content_expr},m.timestamp,{mine_expr},c.name,c.jid,
                                {media_expr},{filename_expr},{raw_expr}
                        FROM messages m LEFT JOIN chats c ON c.jid=m.chat_jid
                        ORDER BY m.timestamp DESC,m.rowid DESC""")
                    total=0
                    items=[]
                    start=page*size
                    for rowid,message_id,message_chat,content,stamp,mine,name,jid,media_type,filename,raw_message in rows:
                        if _is_nonhuman_protocol_event(raw_message):
                            continue
                        if start <= total < start+size:
                            text=str(content or "").strip()
                            if not text:
                                text=_preview_for_record(content,media_type,filename,raw_message)[0]
                            items.append({"text":text[:180],"timestamp":stamp or "",
                                "from":"Tú" if mine else "Chat",
                                "chat":_chat_display_for_message(db,message_chat,name or jid,tables),
                                "delete_token":_delete_token("messages",rowid,[message_id,message_chat])})
                        total+=1
            self._json({"items":items,"total":total,"page":page,"more":(page+1)*size<total})
        except sqlite3.Error:
            self._json({"error":"No se pudo leer la lista."},500)

    def _config(self, method):
        with closing(sqlite3.connect(DB_PATH,timeout=2)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS panel_settings (key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            if method=="GET":
                row=db.execute("SELECT value FROM panel_settings WHERE key='auto_download_media'").fetchone()
                self._json({"auto_download_media":bool(row and row[0]=="1")})
            else:
                body=self._body();value=body.get("auto_download_media")
                if not isinstance(value,bool): self._json({"error":"Valor no válido."},400);return
                db.execute("""INSERT INTO panel_settings(key,value) VALUES('auto_download_media',?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value""",("1" if value else "0",))
                db.commit();self._json({"auto_download_media":value})

    def _delete_local_record(self, body):
        kind=body.get("kind")
        table={"chat":"chats","message":"messages","contact":"contacts"}.get(kind)
        if table is None:
            self._json({"error":"Tipo de registro no válido."},400);return
        token=body.get("token")
        rowid=_delete_token_rowid(token)
        if rowid is None:
            self._json({"error":"Registro no válido o actualizado."},404);return
        try:
            with closing(sqlite3.connect(DB_PATH,timeout=2)) as db:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("BEGIN IMMEDIATE")
                if kind=="message":
                    row=db.execute("SELECT id,chat_jid FROM messages WHERE rowid=?",(rowid,)).fetchone()
                    identity=list(row) if row else None
                else:
                    row=db.execute(f"SELECT jid FROM {table} WHERE rowid=?",(rowid,)).fetchone()
                    identity=row[0] if row else None
                if row is None or _resolve_delete_token(table,token,identity) is None:
                    db.rollback();self._json({"error":"Registro no encontrado."},404);return
                associated=0
                if kind=="chat":
                    if db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages'"
                    ).fetchone():
                        associated=db.execute(
                            "DELETE FROM messages WHERE chat_jid=?",(identity,)
                        ).rowcount
                deleted=db.execute(f"DELETE FROM {table} WHERE rowid=?",(rowid,)).rowcount
                db.commit()
            self._json({"success":True,"deleted":bool(deleted),
                        "messages_deleted":associated if kind=="chat" else 0})
        except sqlite3.Error:
            self._json({"error":"No se pudo borrar el registro local."},500)

    def _recent_chats(self, query):
        try:
            limit = min(50, max(1, int(query.get("limit", ["20"])[0])))
        except ValueError:
            self._json({"error": "Límite no válido."}, 400); return
        if not DB_PATH.exists():
            self._json({"items": []}); return
        try:
            with closing(sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True, timeout=2)) as db:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {"chats", "messages"}.issubset(tables):
                    self._json({"items": []}); return
                message_columns = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
                if not {"chat_jid", "timestamp"}.issubset(message_columns):
                    self._json({"items": []}); return
                media_column = "media_type" if "media_type" in message_columns else "NULL"
                filename_column = "filename" if "filename" in message_columns else "NULL"
                raw_column = "raw_message" if "raw_message" in message_columns else "NULL"
                items, index = [], {}
                for jid, name in db.execute("SELECT jid,name FROM chats").fetchall():
                    latest = _latest_nonprotocol_message(db, jid, message_columns)
                    latest_rowid, timestamp = (latest[0],latest[1]) if latest else (None,"")
                    content,media_type,filename,raw_message = latest[2:6] if latest else (None,None,None,None)
                    cid = hmac.new(_MEDIA_SECRET, f"chat:{jid}".encode("utf-8"), hashlib.sha256).hexdigest()[:24]
                    index[cid] = jid
                    chat_name = _chat_display_name(db, jid, name, tables)
                    has_records = latest_rowid is not None
                    snippet, preview_kind, raw_kind, protocol_kind = _preview_for_record(
                        content, media_type, filename, raw_message
                    )
                    preview_timestamp = timestamp or ""
                    preview_is_older = False
                    if has_records and preview_kind == "empty":
                        variants,device_pattern=_jid_query_variants(jid)
                        where="chat_jid IN ("+",".join("?" for _ in variants)+")"
                        params=list(variants)
                        if device_pattern:
                            where+=" OR chat_jid GLOB ?"
                            params.append(device_pattern)
                        candidates = db.execute(f"""SELECT timestamp,content,{media_column},
                                    {filename_column},{raw_column}
                                FROM messages WHERE {where}
                                ORDER BY timestamp DESC,rowid DESC""",params)
                        for useful_time, useful_text, useful_media_type, useful_filename, useful_raw in candidates:
                            candidate_text, candidate_kind, _, _ = _preview_for_record(
                                useful_text, useful_media_type, useful_filename, useful_raw
                            )
                            if candidate_kind in {"text", "media"}:
                                snippet, preview_kind = candidate_text, candidate_kind
                                preview_timestamp = useful_time or ""
                                preview_is_older = bool(snippet and preview_timestamp != (timestamp or ""))
                                break
                    if not has_records:
                        snippet = "Sin mensajes humanos recientes" if latest_rowid is not None else "Sin mensajes registrados"
                        preview_kind = "none"
                    elif not snippet:
                        snippet = _event_label(protocol_kind) if raw_kind == "protocol" else "Último registro sin texto"
                        preview_kind = "event" if raw_kind == "protocol" else "empty"
                        preview_timestamp = timestamp or ""
                    if len(snippet) > 160:
                        snippet = snippet[:157].rstrip() + "…"
                    items.append({
                        "id": cid, "name": chat_name, "snippet": snippet,
                        "timestamp": timestamp or "", "activity_timestamp": timestamp or "",
                        "preview_timestamp": preview_timestamp,
                        "preview_is_older": preview_is_older,
                        "preview_kind": preview_kind,
                        "activity_kind": raw_kind,
                        "has_messages": has_records,
                    })
                items.sort(key=lambda x:(bool(x["activity_timestamp"]),x["activity_timestamp"],x["id"]),reverse=True)
                items=items[:limit]
                with _MEDIA_LOCK:
                    _CHAT_INDEX.clear()
                    _CHAT_INDEX.update(index)
                self._json({"items": items})
        except sqlite3.Error:
            self._json({"error": "No se pudo leer el resumen de chats."}, 500)

    def _chat_messages(self, query):
        chat_id = query.get("id", [""])[0]
        if not re.fullmatch(r"[a-f0-9]{24}", chat_id):
            self._json({"error": "Chat no disponible."}, 404); return
        with _MEDIA_LOCK:
            jid = _CHAT_INDEX.get(chat_id)
        if not jid or not DB_PATH.exists():
            self._json({"error": "Chat no disponible."}, 404); return
        try:
            with closing(sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True, timeout=2)) as db:
                columns = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
                required = {"chat_jid", "timestamp", "content", "is_from_me"}
                if not required.issubset(columns):
                    self._json({"items": []}); return
                media_expr = "media_type" if "media_type" in columns else "NULL"
                filename_expr = "filename" if "filename" in columns else "NULL"
                raw_expr = "raw_message" if "raw_message" in columns else "NULL"
                rows=[]
                variants,device_pattern=_jid_query_variants(jid)
                where="chat_jid IN ("+",".join("?" for _ in variants)+")"
                params=list(variants)
                if device_pattern:
                    where+=" OR chat_jid GLOB ?"
                    params.append(device_pattern)
                candidates=db.execute(f"""SELECT timestamp,content,is_from_me,{media_expr},
                                 {filename_expr},{raw_expr}
                    FROM messages WHERE {where} ORDER BY timestamp DESC,rowid DESC""", params)
                for candidate in candidates:
                    if _is_nonhuman_protocol_event(candidate[5]):
                        continue
                    rows.append(candidate)
                    if len(rows)==5:
                        break
            items = []
            for timestamp, content, is_from_me, media_type, filename, raw_message in reversed(rows):
                if _is_nonhuman_protocol_event(raw_message):
                    continue
                text, kind, raw_kind, protocol_kind = _preview_for_record(
                    content, media_type, filename, raw_message
                )
                if not text:
                    text = _event_label(protocol_kind) if raw_kind == "protocol" else "Registro sin texto"
                if len(text) > 180:
                    text = text[:177].rstrip() + "…"
                items.append({
                    "timestamp": timestamp or "",
                    "text": text,
                    "from": "Evento" if kind == "empty" and raw_kind == "protocol" else "Tú" if is_from_me else "Chat",
                    "kind": "event" if kind == "empty" and raw_kind == "protocol" else kind,
                })
            self._json({"items": items})
        except sqlite3.Error:
            self._json({"error": "No se pudo leer el chat."}, 500)

    def _gallery(self, query):
        try:
            page = int(query.get("page", ["0"])[0])
            kind = query.get("type", ["all"])[0]
            if not 0 <= page <= 100000 or kind not in {"all","image","video","audio","document"}:
                raise ValueError
        except ValueError:
            self._json({"error": "Filtro o página no válidos."}, 400); return
        local_files = {}
        if MEDIA_DIR.exists():
            for entry in MEDIA_DIR.rglob("*"):
                try:
                    if entry.is_symlink():
                        continue
                    resolved = entry.resolve(strict=True)
                    if _visible_file(resolved) and resolved != DB_PATH:
                        local_files[str(resolved)] = resolved
                except (OSError, RuntimeError):
                    continue

        items = []
        matched = set()
        if DB_PATH.exists():
            try:
                with closing(sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)) as db:
                    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    if "messages" in tables:
                        columns = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
                        if {"id", "chat_jid", "media_type", "filename"}.issubset(columns):
                            rows = db.execute("""SELECT id,chat_jid,media_type,filename,content FROM messages
                                WHERE COALESCE(media_type,'')<>'' OR COALESCE(filename,'')<>''
                                ORDER BY timestamp DESC""").fetchall()
                            for message_id, chat_jid, media_type, filename, caption in rows:
                                category = media_type if media_type in {"image","video","audio","document","sticker"} else "document"
                                if category == "sticker":
                                    category = "image"
                                ext = _MEDIA_TYPE_EXT.get(media_type, "")
                                safe_chat = re.sub(r"[^A-Za-z0-9._-]", "_", chat_jid or "")
                                legacy_chat = (chat_jid or "").replace(":", "_").replace("/", "_").replace("\\", "_")
                                raw_name = (filename or f"{re.sub(r'[^A-Za-z0-9._-]', '_', message_id or 'attachment')}{ext}").replace("\\", "/")
                                safe_name = Path(raw_name).name
                                candidates = [MEDIA_DIR / folder / safe_name for folder in dict.fromkeys((safe_chat, legacy_chat)) if folder]
                                found = None
                                for candidate in candidates:
                                    try:
                                        resolved = candidate.resolve(strict=True)
                                        if resolved.is_relative_to(MEDIA_DIR) and _visible_file(resolved):
                                            found = resolved
                                            break
                                    except (OSError, RuntimeError):
                                        continue
                                if found:
                                    if str(found) in matched:
                                        continue
                                    matched.add(str(found))
                                    category = _file_kind(found)
                                    if kind != "all" and kind != category:
                                        continue
                                    fid, cap = _media_capability(found)
                                    url = f"/media/{fid}?cap={cap}"
                                    items.append({"available": True, "name": found.name, "kind": category,
                                        "caption":str(caption or "")[:300],
                                         "mime_type": _safe_mime(found),
                                        "size_label": f"{found.stat().st_size:,} bytes",
                                        "url": url, "download_url": url + "&download=1",
                                        "download_name": found.name, "mtime": found.stat().st_mtime})
                                elif kind == "all" or kind == category:
                                    display_name = safe_name if filename else f"Adjunto sin descargar ({media_type or 'archivo'})"
                                    download_id=hmac.new(_MEDIA_SECRET,f"download:{message_id}:{chat_jid}".encode(),hashlib.sha256).hexdigest()
                                    with _MEDIA_LOCK: _DOWNLOAD_INDEX[download_id]=(message_id,chat_jid)
                                    items.append({"available": False, "name": display_name,"caption":str(caption or "")[:300],
                                        "download_id":download_id,
                                        "kind": category, "mime_type": mimetypes.guess_type(display_name)[0] or "application/octet-stream",
                                        "status": "No descargado localmente"})
            except sqlite3.Error:
                pass

        for resolved in local_files.values():
            if str(resolved) in matched:
                continue
            category = _file_kind(resolved)
            if kind != "all" and kind != category:
                continue
            fid, cap = _media_capability(resolved)
            url = f"/media/{fid}?cap={cap}"
            items.append({"available": True, "name": resolved.name, "kind": category,
                "mime_type": _safe_mime(resolved),
                "size_label": f"{resolved.stat().st_size:,} bytes",
                "url": url, "download_url": url + "&download=1",
                "download_name": resolved.name, "mtime": resolved.stat().st_mtime})
        items.sort(key=lambda item: (not item["available"], -item.get("mtime", 0), item["name"].casefold()))
        total = len(items)
        size = 24
        selected = items[page*size:(page+1)*size]
        self._json({"items": selected, "total": total,
                    "available": sum(1 for item in items if item["available"]),
                    "not_downloaded": sum(1 for item in items if not item["available"]),
                    "more": (page+1)*size < total})

    def _live_websocket(self):
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlsplit(origin).netloc.lower() != self.headers.get("Host", "").lower():
            self._json({"error":"Origen no permitido."},403); return
        key = self.headers.get("Sec-WebSocket-Key", "")
        try:
            valid_key = len(base64.b64decode(key, validate=True)) == 16
        except ValueError:
            valid_key = False
        if (self.headers.get("Upgrade", "").lower() != "websocket"
                or "upgrade" not in {x.strip().lower() for x in self.headers.get("Connection", "").split(",")}
                or self.headers.get("Sec-WebSocket-Version") != "13" or not valid_key):
            self._json({"error":"WebSocket requerido."},400); return
        peer = queue.Queue(maxsize=10)
        with _LIVE_LOCK:
            if len(_LIVE_CLIENTS) >= 16:
                self._json({"error":"Demasiadas conexiones."},503); return
            _LIVE_CLIENTS.add(peer)
        try:
            self.protocol_version = "HTTP/1.1"
            self.send_response_only(101, "Switching Protocols")
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
            self.send_header("Sec-WebSocket-Accept", accept)
            self.end_headers()
            self.wfile.flush()
            self.close_connection = True
            sock = self.connection
            sock.settimeout(3)
            last_ping = time.monotonic()
            while True:
                ready, _, _ = select.select([sock], [], [], 0.1)
                if ready and not _ws_control(sock):
                    break
                while True:
                    try:
                        data = peer.get_nowait()
                    except queue.Empty:
                        break
                    sock.sendall(_ws_frame(1, data))
                if time.monotonic() - last_ping >= 20:
                    sock.sendall(_ws_frame(9))
                    last_ping = time.monotonic()
        except (OSError, ConnectionError):
            pass
        finally:
            with _LIVE_LOCK:
                _LIVE_CLIENTS.discard(peer)

    def do_GET(self):
        if not self._authorized():
            self._deny(); return
        path, _, raw_query = self.path.partition("?")
        query = urllib.parse.parse_qs(raw_query)
        if path == "/code":
            self._send(_latest["code"].encode(), "text/plain; charset=utf-8")
        elif path == "/qr.png":
            code = _latest["code"]
            if not code:
                self._send(b"", "image/png", 404); return
            self._send(render_png(code), "image/png")
        elif path == "/api/connection":
            data=_bridge_status()
            connected=bool(data.get("connected"))
            phone=data.get("account_phone")
            if (not connected or not isinstance(phone,str)
                    or not re.fullmatch(r"\+[1-9][0-9]{6,14}",phone)):
                phone=None
            self._json({"available":bool(data.get("available")),
                "paired":bool(data.get("paired")),"connected":connected,
                "login_in_progress":bool(data.get("login_in_progress")),
                "account_phone":phone})
        elif path == "/api/dashboard":
            try: self._json(self._counts())
            except sqlite3.Error: self._json({"error":"No se pudo consultar la base local."},500)
        elif path == "/api/events":
            self._json(dashboard_hooks.list_events(str(DB_PATH)))
        elif path == "/api/hooks/live":
            self._live_websocket()
        elif path == "/api/hooks":
            self._json(dashboard_hooks.list_hooks(str(DB_PATH)))
        elif path == "/api/gallery":
            self._gallery(query)
        elif path == "/api/recent-chats":
            self._recent_chats(query)
        elif path == "/api/chats":
            self._list_page(query,"chats")
        elif path == "/api/messages":
            self._list_page(query,"messages")
        elif path == "/api/contacts":
            self._list_page(query,"contacts")
        elif path == "/api/settings":
            self._config("GET")
        elif path == "/api/chat-messages":
            self._chat_messages(query)
        elif path == "/api/mcp-clients":
            self._json(mcp_client_registry.dashboard_clients(str(DB_PATH)))
        elif path == "/api/mcp-catalog":
            self._json(mcp_client_registry.dashboard_catalog(str(DB_PATH)))
        elif path.startswith("/media/"):
            try:
                file_id = path[len("/media/"):]
                if "/" in file_id or "\\" in file_id:
                    raise ValueError
                caps = query.get("cap", [])
                if len(caps) != 1:
                    raise ValueError
                target = _resolve_media(file_id, caps[0])
                if target is None:
                    raise ValueError
                self._send_file(target, download=query.get("download") == ["1"])
            except (OSError, ValueError, RuntimeError):
                self._json({"error":"Archivo no encontrado."},404)
        else:
            if path in ("/", "/dashboard", "/chats", "/mensajes", "/contactos", "/qr", "/hooks", "/hooks-live", "/galeria", "/mcp-panel", "/configuracion"):
                self._send(PAGE.encode(), "text/html; charset=utf-8")
            else:
                self._json({"error":"No encontrado."},404)

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        test_key_ok = (path in ("/api/hooks/test", "/hooks/test") and bool(WEB_TOKEN)
                       and secrets.compare_digest(self.headers.get("x-api-key", ""), WEB_TOKEN))
        if not (self._authorized() or test_key_ok):
            self._deny(); return
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlsplit(origin).netloc.lower() != self.headers.get("Host", "").lower():
            self._json({"error":"Origen no permitido."},403); return
        path = urllib.parse.urlsplit(self.path).path
        if path in ("/api/hooks/test", "/hooks/test"):
            try:
                # This endpoint is a webhook receiver/test, never a real-event
                # source for the live monitor.
                body=self._body()
                if body.get("event") not in dashboard_hooks.EVENTS:
                    raise ValueError("Evento no catalogado.")
                self._json({"received": True}, 200)
            except ValueError as exc: self._json({"error":str(exc)},400)
        elif path == "/api/internal/live-event":
            try:
                peer = ipaddress.ip_address(self.client_address[0])
                if not peer.is_loopback or not _LIVE_EVENT_KEY:
                    self._json({"error":"No autorizado."},403);return
                length=int(self.headers.get("Content-Length","0"))
                if length<1 or length>32768:
                    self._json({"error":"Tamaño de evento no válido."},413);return
                raw=self.rfile.read(length)
                signature=self.headers.get("X-Wapp-Live-Signature","")
                expected=hmac.new(_LIVE_EVENT_KEY,raw,hashlib.sha256).hexdigest()
                if not re.fullmatch(r"[a-f0-9]{64}",signature) or not hmac.compare_digest(signature,expected):
                    self._json({"error":"No autorizado."},403);return
                body=json.loads(raw.decode("utf-8"))
                if not isinstance(body,dict):
                    self._json({"error":"Evento no válido."},400);return
                sent_at=body.get("sent_at")
                if (not isinstance(body,dict) or not isinstance(sent_at,(int,float))
                        or abs(time.time()-sent_at)>120):
                    self._json({"error":"Evento no válido."},400);return
                _broadcast_live_event(body.get("event_name"),body.get("details"),sent_at)
                self._json({"received":True},202)
            except (ValueError,TypeError,json.JSONDecodeError):
                self._json({"error":"Evento no válido."},400)
            except (OSError,OverflowError):
                self._json({"error":"No se pudo recibir el evento."},400)
        elif path == "/api/hooks":
            try:
                hook_id = dashboard_hooks.save_hook(str(DB_PATH), self._body())
                self._json({"id": hook_id}, 201)
            except (ValueError, KeyError) as exc: self._json({"error":str(exc)},400)
            except Exception: self._json({"error":"No se pudo guardar el webhook."},500)
        elif path == "/api/media/download":
            try:
                body=self._body();download_id=body.get("id","")
                if not isinstance(download_id,str) or not re.fullmatch(r"[a-f0-9]{64}",download_id):
                    self._json({"error":"Archivo no disponible."},404);return
                with _MEDIA_LOCK: target=_DOWNLOAD_INDEX.get(download_id)
                if not target: self._json({"error":"Actualiza la lista para reintentar."},404);return
                result=_request_media_download(*target)
                if not result.get("success"): self._json({"error":"No se pudo descargar el archivo; puedes reintentar."},502)
                else: self._json({"success":True})
            except (ValueError,KeyError): self._json({"error":"Petición no válida."},400)
            except (OSError,urllib.error.URLError): self._json({"error":"El servicio de WhatsApp no pudo descargarlo; puedes reintentar."},502)
        elif path == "/api/settings":
            try: self._config("PUT")
            except (ValueError,KeyError,json.JSONDecodeError): self._json({"error":"Preferencia no válida."},400)
            except sqlite3.Error: self._json({"error":"No se pudo guardar la preferencia."},500)
        elif path == "/start":
            try: length = int(self.headers.get("Content-Length", "0"))
            except ValueError: self._json({"error":"Content-Length no válido."},400); return
            if length < 0 or length > 16384:
                self._json({"error":"Petición demasiado grande."},413); return
            if length:
                self.rfile.read(length)
            _latest["code"] = ""          # drop any stale code before pairing
            status, body = _bridge_post("/login")
            self._send(body, "application/json")
        elif path == "/stop":
            try: length = int(self.headers.get("Content-Length", "0"))
            except ValueError: self._json({"error":"Content-Length no válido."},400); return
            if length < 0 or length > 16384:
                self._json({"error":"Petición demasiado grande."},413); return
            if length:
                self.rfile.read(length)
            status, body = _bridge_post("/logout")
            _latest["code"] = ""
            self._send(body, "application/json")
        else:
            self._json({"error":"No encontrado."},404)

    def do_PUT(self):
        if not self._authorized(): self._deny(); return
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlsplit(origin).netloc.lower() != self.headers.get("Host", "").lower():
            self._json({"error":"Origen no permitido."},403); return
        path = urllib.parse.urlsplit(self.path).path
        if path=="/api/settings":
            try:self._config("PUT")
            except (ValueError,KeyError,json.JSONDecodeError):self._json({"error":"Preferencia no válida."},400)
            except sqlite3.Error:self._json({"error":"No se pudo guardar la preferencia."},500)
            return
        if not path.startswith("/api/hooks/"): self._json({"error":"No encontrado."},404); return
        try: self._json({"id":dashboard_hooks.save_hook(str(DB_PATH),self._body(),urllib.parse.unquote(path.rsplit("/",1)[1]))})
        except (ValueError,KeyError) as exc: self._json({"error":str(exc)},400)
        except Exception: self._json({"error":"No se pudo actualizar el webhook."},500)

    def do_PATCH(self):
        if not self._authorized(): self._deny(); return
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlsplit(origin).netloc.lower() != self.headers.get("Host", "").lower():
            self._json({"error":"Origen no permitido."},403); return
        path = urllib.parse.urlsplit(self.path).path
        if not path.startswith("/api/hooks/"): self._json({"error":"No encontrado."},404); return
        try:
            ok=dashboard_hooks.set_enabled(str(DB_PATH),urllib.parse.unquote(path.rsplit("/",1)[1]),self._body().get("enabled"))
            self._json({"ok":ok},200 if ok else 404)
        except ValueError as exc: self._json({"error":str(exc)},400)

    def do_DELETE(self):
        if not self._authorized(): self._deny(); return
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlsplit(origin).netloc.lower() != self.headers.get("Host", "").lower():
            self._json({"error":"Origen no permitido."},403); return
        path=urllib.parse.urlsplit(self.path).path
        if path=="/api/local-record":
            try:
                self._delete_local_record(self._body())
            except (ValueError,TypeError,json.JSONDecodeError):
                self._json({"error":"Petición no válida."},400)
            return
        if not path.startswith("/api/hooks/"): self._json({"error":"No encontrado."},404); return
        dashboard_hooks.delete_hook(str(DB_PATH),urllib.parse.unquote(path.rsplit("/",1)[1]))
        self._json({"ok":True})

if __name__ == "__main__":
    if WEB_HOST not in ("127.0.0.1", "localhost", "::1") and not WEB_TOKEN:
        raise SystemExit("WHATSAPP_WEB_TOKEN is required when the dashboard is not loopback-only.")
    threading.Thread(target=tail_logs, daemon=True).start()
    print(f"Open http://localhost:{PORT} in your browser")
    with socketserver.ThreadingTCPServer((WEB_HOST, PORT), Handler) as httpd:
        httpd.serve_forever()
