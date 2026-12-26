import asyncio
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from mcp_client_registry import MCPClientObserver, dashboard_clients, dashboard_catalog, init_registry, publish_catalog


class FakeManager:
    def __init__(self):
        self._server_instances = {}


class FakeServer:
    def __init__(self, manager):
        self.session_manager = manager


class FakeASGI:
    async def __call__(self, scope, receive, send):
        if scope["method"] == "POST":
            await receive()
            await send({"type":"http.response.start","status":200,
                        "headers":[(b"mcp-session-id",b"synthetic-session-secret")]})
        else:
            await send({"type":"http.response.start","status":200,"headers":[]})
        await send({"type":"http.response.body","body":b"{}"})


class MCPClientRegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "clients.sqlite")
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("CREATE TABLE fixture(id INTEGER)")
            db.commit()
        init_registry(self.db, "streamable-http", True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_initialize_and_delete_observe_stateful_session_without_leaking_id(self):
        manager = FakeManager()
        manager._server_instances["synthetic-session-secret"] = object()
        observer = MCPClientObserver(FakeASGI(), FakeServer(manager), self.db)

        async def request(method, body=b""):
            incoming = [{"type":"http.request","body":body,"more_body":False}]
            async def receive(): return incoming.pop(0)
            async def send(_message): return None
            await observer({"type":"http","method":method,"path":"/mcp","headers":[]}, receive, send)

        async def run():
            payload = json.dumps({"jsonrpc":"2.0","id":1,"method":"initialize","params":{
                "protocolVersion":"2025-03-26","clientInfo":{"name":"Synthetic Client","version":"2.4"}}}).encode()
            await request("POST", payload)
            await observer._sync()
            visible = dashboard_clients(self.db)
            self.assertEqual(visible["clients"][0]["name"], "Synthetic Client")
            self.assertEqual(visible["clients"][0]["version"], "2.4")
            self.assertIn("no confirma conexión TCP", visible["clients"][0]["state"])
            public = json.dumps(visible, ensure_ascii=False)
            self.assertNotIn("synthetic-session-secret", public)
            self.assertNotIn("session_key", public)
            with closing(sqlite3.connect(self.db)) as db:
                stored = db.execute("SELECT session_key FROM mcp_dashboard_sessions").fetchone()[0]
            self.assertNotEqual(stored, "synthetic-session-secret")
            manager._server_instances.clear()
            await request("DELETE")
            await observer._sync()
            self.assertEqual(dashboard_clients(self.db)["clients"], [])

        asyncio.run(run())

    def test_stdio_and_stateless_http_do_not_claim_connected_clients(self):
        init_registry(self.db, "stdio", False)
        stdio = dashboard_clients(self.db)
        self.assertEqual(stdio["clients"], [])
        self.assertIn("stdio", stdio["observation"])
        init_registry(self.db, "streamable-http", False)
        stateless = dashboard_clients(self.db)
        self.assertEqual(stateless["clients"], [])
        self.assertIn("sin sesiones persistentes", stateless["observation"])

    def test_real_fastmcp_registry_snapshot(self):
        from mcp.server.fastmcp import FastMCP
        server = FastMCP("fixture")
        @server.tool()
        def fixture_tool() -> str:
            """Fixture description."""
            return "fixture"
        app = server.streamable_http_app()
        asyncio.run(publish_catalog(self.db, server, "streamable-http", app))
        catalog = dashboard_catalog(self.db)
        self.assertEqual(catalog["routes"], [{"path": "/mcp", "methods": ["GET", "POST", "DELETE"]}])
        self.assertEqual(catalog["tools"], [{"name": "fixture_tool", "description": "Fixture description."}])
        init_registry(self.db, "stdio", False)
        self.assertFalse(dashboard_catalog(self.db)["available"])
        asyncio.run(publish_catalog(self.db, server, "stdio"))
        self.assertEqual(dashboard_catalog(self.db)["routes"], [])


if __name__ == "__main__":
    unittest.main()
