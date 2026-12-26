"""Observe Streamable HTTP initialize/session lifecycle without retaining IDs."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
import threading
from contextlib import closing
from pathlib import Path


_SESSION_HEADER = b"mcp-session-id"
_STATE_LABEL = "Sesión registrada en el servidor (no confirma conexión TCP abierta)"


def _clean(value, default, limit=100):
    if not isinstance(value, str):
        return default
    value = "".join(ch for ch in value.strip() if ch.isprintable())
    return value[:limit] or default


def init_registry(db_path: str, transport: str, stateful: bool) -> None:
    with closing(sqlite3.connect(db_path, timeout=10)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS mcp_dashboard_state (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            transport TEXT NOT NULL, stateful INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS mcp_dashboard_sessions (
            session_key TEXT PRIMARY KEY, client_name TEXT NOT NULL,
            client_version TEXT, transport TEXT NOT NULL, synthetic INTEGER NOT NULL DEFAULT 0)""")
        db.execute("""CREATE TABLE IF NOT EXISTS mcp_dashboard_catalog (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), tools_json TEXT NOT NULL)""")
        db.execute("DELETE FROM mcp_dashboard_sessions")
        db.execute("DELETE FROM mcp_dashboard_catalog")
        db.execute("""INSERT INTO mcp_dashboard_state(singleton,transport,stateful) VALUES (1,?,?)
            ON CONFLICT(singleton) DO UPDATE SET transport=excluded.transport,stateful=excluded.stateful""",
                   (transport, int(stateful)))


def sync_sessions(db_path: str, live: dict[str, dict], transport="streamable-http") -> None:
    """Persist only server-registered session metadata; never persist raw IDs."""
    entries = []
    for session_id, info in live.items():
        key = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
        entries.append((key, _clean(info.get("name"), "Cliente MCP"), _clean(info.get("version"), "", 64) or None,
                        "Streamable HTTP", int(bool(info.get("synthetic")))))
    with closing(sqlite3.connect(db_path, timeout=10)) as db, db:
        if entries:
            db.executemany("""INSERT INTO mcp_dashboard_sessions
                (session_key,client_name,client_version,transport,synthetic) VALUES (?,?,?,?,?)
                ON CONFLICT(session_key) DO UPDATE SET client_name=excluded.client_name,
                    client_version=excluded.client_version,transport=excluded.transport,
                    synthetic=excluded.synthetic""", entries)
        keys = [entry[0] for entry in entries]
        if keys:
            placeholders = ",".join("?" for _ in keys)
            db.execute(f"DELETE FROM mcp_dashboard_sessions WHERE session_key NOT IN ({placeholders})", keys)
        else:
            db.execute("DELETE FROM mcp_dashboard_sessions")


def dashboard_clients(db_path: str) -> dict:
    try:
        uri_path = Path(db_path).resolve().as_posix()
        with closing(sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            state = db.execute("SELECT transport,stateful FROM mcp_dashboard_state WHERE singleton=1").fetchone()
            rows = db.execute("""SELECT client_name,client_version,transport,synthetic
                FROM mcp_dashboard_sessions ORDER BY client_name COLLATE NOCASE""").fetchall()
    except sqlite3.Error:
        return {"transport": "unknown", "observation": "Transporte MCP no observable desde este panel.", "clients": []}
    if not state:
        return {"transport": "unknown", "observation": "No hay metadatos de transporte disponibles.", "clients": []}
    transport = state["transport"]
    if transport != "streamable-http":
        label = {"stdio": "stdio", "sse": "SSE"}.get(transport, transport)
        return {"transport": label, "observation": f"{label}: el dashboard no observa sesiones MCP persistentes.", "clients": []}
    if not state["stateful"]:
        return {"transport": "Streamable HTTP (sin estado)", "observation": "Transporte sin sesiones persistentes; no se puede afirmar que haya clientes conectados.", "clients": []}
    clients = [{
        "name": row["client_name"],
        "version": row["client_version"],
        "transport": row["transport"],
        "state": "Fixture sintético; no es una conexión real." if row["synthetic"] else _STATE_LABEL,
        "synthetic": bool(row["synthetic"]),
    } for row in rows]
    return {
        "transport": "Streamable HTTP (sesiones con estado)",
        "observation": _STATE_LABEL if clients else "No hay sesiones Streamable HTTP registradas.",
        "clients": clients,
    }


async def publish_catalog(db_path: str, server, transport: str = "stdio", app=None, *, preview=False) -> None:
    """Snapshot the running FastMCP instance's public tool registry."""
    tools = await server.list_tools()
    items = [{"name": t.name, "description": (t.description or "").split("\n\n", 1)[0].strip()}
             for t in tools]
    routes = []
    if transport == "streamable-http" and app is not None:
        for route in app.routes:
            if type(getattr(route, "app", None)).__name__ == "StreamableHTTPASGIApp":
                routes.append({"path": route.path, "methods": ["GET", "POST", "DELETE"]})
            elif getattr(route, "methods", None):
                routes.append({"path": route.path, "methods": sorted(route.methods)})
    elif transport == "sse" and app is not None:
        for route in app.routes:
            if getattr(route, "methods", None):
                routes.append({"path": route.path, "methods": sorted(route.methods)})
            elif type(route).__name__ == "Mount" and getattr(route, "path", ""):
                routes.append({"path": route.path + "/", "methods": ["POST"]})
    catalog = {"available": True, "transport": transport, "routes": routes, "tools": items,
               "preview": preview}
    with closing(sqlite3.connect(db_path, timeout=10)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS mcp_dashboard_catalog (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), tools_json TEXT NOT NULL)""")
        db.execute("""INSERT INTO mcp_dashboard_catalog VALUES (1,?)
            ON CONFLICT(singleton) DO UPDATE SET tools_json=excluded.tools_json""",
                   (json.dumps(catalog, ensure_ascii=False),))


def dashboard_catalog(db_path: str) -> dict:
    try:
        uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
            row = db.execute("SELECT tools_json FROM mcp_dashboard_catalog WHERE singleton=1").fetchone()
        if row is not None:
            catalog = json.loads(row[0])
            if isinstance(catalog, dict) and isinstance(catalog.get("tools"), list) and isinstance(catalog.get("routes"), list):
                return catalog
    except (sqlite3.Error, ValueError, TypeError):
        pass
    return {"available": False, "routes": [], "tools": []}


class MCPClientObserver:
    """ASGI wrapper around FastMCP's HTTP app, observing initialize + DELETE."""

    def __init__(self, app, server, db_path: str, route="/mcp"):
        self.app = app
        self.server = server
        self.db_path = db_path
        self.route = route
        self._clients: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._stop = asyncio.Event()

    @staticmethod
    def _initialize_info(body: bytes) -> dict | None:
        try:
            request = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return None
        candidates = request if isinstance(request, list) else [request]
        for item in candidates:
            if not isinstance(item, dict) or item.get("method") != "initialize":
                continue
            params = item.get("params") or {}
            info = params.get("clientInfo") if isinstance(params, dict) else None
            info = info if isinstance(info, dict) else {}
            return {"name": _clean(info.get("name"), "Cliente MCP"), "version": _clean(info.get("version"), "", 64)}
        return None

    async def _sync(self):
        try:
            manager = self.server.session_manager
            registered = set(manager._server_instances.keys())
        except Exception:
            registered = set()
        with self._lock:
            live = {sid: self._clients.get(sid, {"name": "Cliente MCP", "version": ""})
                    for sid in registered}
            self._clients = live
        await asyncio.to_thread(sync_sessions, self.db_path, live)

    async def _reconcile(self):
        while not self._stop.is_set():
            await self._sync()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=2)
            except asyncio.TimeoutError:
                pass

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            task = None

            async def wrapped_send(message):
                nonlocal task
                if message["type"] == "lifespan.startup.complete":
                    self._stop.clear()
                    task = asyncio.create_task(self._reconcile())
                elif message["type"] == "lifespan.shutdown.complete":
                    self._stop.set()
                    if task:
                        await task
                await send(message)
            await self.app(scope, receive, wrapped_send)
            return
        if scope["type"] != "http" or scope.get("path") != self.route:
            await self.app(scope, receive, send)
            return

        chunks = []
        async def wrapped_receive():
            message = await receive()
            if message["type"] == "http.request":
                chunks.append(message.get("body", b""))
            return message

        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        requested_sid = headers.get(_SESSION_HEADER, b"").decode("latin-1")
        method = scope.get("method", "GET").upper()
        async def wrapped_send(message):
            if message["type"] == "http.response.start":
                response_headers = {key.lower(): value for key, value in message.get("headers", [])}
                session_id = response_headers.get(_SESSION_HEADER, b"").decode("latin-1")
                if method == "POST" and session_id:
                    info = self._initialize_info(b"".join(chunks))
                    if info is not None:
                        with self._lock:
                            self._clients[session_id] = info
                if method == "DELETE" and message.get("status", 500) == 200 and requested_sid:
                    with self._lock:
                        self._clients.pop(requested_sid, None)
                if method == "POST" and message.get("status", 500) == 404 and requested_sid:
                    with self._lock:
                        self._clients.pop(requested_sid, None)
            await send(message)
        await self.app(scope, wrapped_receive, wrapped_send)
