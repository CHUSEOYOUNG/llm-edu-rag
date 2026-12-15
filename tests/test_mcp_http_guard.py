"""MCP HTTP transport: bearer token and per-client rate limit."""

from pathlib import Path
import sys
import unittest

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from mcp_server import HttpGuard, create_http_app, create_server

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}


async def ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def client_for(app, address="10.0.0.1"):
    transport = httpx.ASGITransport(app=app, client=(address, 50000))
    return httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000")


class TokenTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_or_wrong_token_is_rejected(self):
        guard = HttpGuard(ok_app, TOKEN)
        cases = {
            "없음": {},
            "다른 토큰": {"Authorization": "Bearer " + "x" * 40},
            "Bearer 아님": {"Authorization": f"Basic {TOKEN}"},
            "앞부분만 일치": {"Authorization": f"Bearer {TOKEN[:-1]}"},
        }
        async with client_for(guard) as client:
            for name, headers in cases.items():
                with self.subTest(name):
                    response = await client.post("/mcp", headers=headers)
                    self.assertEqual(response.status_code, 401)
                    self.assertEqual(response.headers["www-authenticate"], "Bearer")
                    self.assertNotIn(TOKEN, response.text)

    async def test_correct_token_reaches_the_app(self):
        async with client_for(HttpGuard(ok_app, TOKEN)) as client:
            response = await client.post("/mcp", headers=AUTH)
        self.assertEqual((response.status_code, response.text), (200, "ok"))

    def test_short_token_is_refused_at_startup(self):
        with self.assertRaises(ValueError):
            HttpGuard(ok_app, "short-token")


class RateLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_requests_over_the_limit_wait_until_the_window_passes(self):
        clock = FakeClock()
        guard = HttpGuard(ok_app, TOKEN, limit_per_minute=2, clock=clock)
        async with client_for(guard) as client:
            first = [(await client.post("/mcp", headers=AUTH)).status_code for _ in range(2)]
            blocked = await client.post("/mcp", headers=AUTH)
            clock.now += 61
            after = await client.post("/mcp", headers=AUTH)

        self.assertEqual(first, [200, 200])
        self.assertEqual(blocked.status_code, 429)
        self.assertGreaterEqual(int(blocked.headers["retry-after"]), 1)
        self.assertEqual(after.status_code, 200)

    async def test_wrong_tokens_also_count_toward_the_limit(self):
        guard = HttpGuard(ok_app, TOKEN, limit_per_minute=2, clock=FakeClock())
        async with client_for(guard) as client:
            for _ in range(2):
                await client.post("/mcp", headers={"Authorization": "Bearer " + "x" * 40})
            response = await client.post("/mcp", headers=AUTH)
        self.assertEqual(response.status_code, 429)

    async def test_each_client_has_its_own_limit(self):
        guard = HttpGuard(ok_app, TOKEN, limit_per_minute=1, clock=FakeClock())
        async with client_for(guard, "10.0.0.1") as first, client_for(guard, "10.0.0.2") as second:
            self.assertEqual((await first.post("/mcp", headers=AUTH)).status_code, 200)
            self.assertEqual((await first.post("/mcp", headers=AUTH)).status_code, 429)
            self.assertEqual((await second.post("/mcp", headers=AUTH)).status_code, 200)


class StreamableHttpAppTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_mcp_endpoint_requires_token_and_then_initializes(self):
        app = create_http_app(create_server("http://127.0.0.1:8765"), TOKEN)
        initialize = {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "test", "version": "0"}},
        }
        headers = {"Accept": "application/json, text/event-stream",
                   "Content-Type": "application/json"}
        async with app.app.router.lifespan_context(app.app):
            async with client_for(app) as client:
                denied = await client.post("/mcp", json=initialize, headers=headers)
                allowed = await client.post("/mcp", json=initialize, headers={**headers, **AUTH})

        self.assertEqual(denied.status_code, 401)
        self.assertEqual(allowed.status_code, 200)
        self.assertIn("llm-edu-rag", allowed.text)


if __name__ == "__main__":
    unittest.main()
