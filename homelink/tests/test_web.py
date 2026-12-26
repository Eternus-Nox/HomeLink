"""The dashboard: who gets in, and what each request may do."""
import json
import unittest

import aiohttp

from hl.server import Dashboard

from .helpers import ADMIN, Case


class Web(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.dash = Dashboard(self.core)
        self.port = await self.host(self.dash.app())
        self.client = aiohttp.ClientSession(f"http://127.0.0.1:{self.port}")
        await self.core.start()

    async def asyncTearDown(self):
        await self.client.close()
        await super().asyncTearDown()

    async def get(self, path, headers=ADMIN):
        async with self.client.get(path, headers=headers) as r:
            return r.status, (await r.json() if "json" in r.content_type else await r.text()), r.headers

    async def post(self, path, body=None, headers=None, csrf=None):
        token = csrf if csrf is not None else self.dash._csrf("u-admin")
        async with self.client.post(path, json=body or {}, headers={**ADMIN, "X-HomeLink-CSRF": token, **(headers or {})}) as r:
            return r.status, await r.json()

    async def test_only_administrators_get_in(self):
        self.assertEqual((await self.get("/api/overview"))[0], 200)
        for headers in ({}, {"X-Remote-User-Id": "u-kid", "X-Remote-User-Groups": "system-users"}, {"X-Remote-User-Id": "u-admin", "X-Remote-User-Groups": ""},
                        {"X-Remote-User-Id": "x", "X-Remote-User-Groups": "not-system-admin"}):
            for path in ("/", "/app.js", "/api/overview", "/api/modules/tunnel", "/api/modules/tunnel/details"):
                self.assertEqual((await self.get(path, headers))[0], 403, (headers, path))
        self.assertTrue(any(e["action"] == "dashboard.refused" for e in self.core.audit.tail()))

    async def test_a_made_up_group_header_is_not_enough(self):
        self.assertEqual((await self.get("/api/overview", {"X-Remote-User-Id": "u-kid", "X-Remote-User-Groups": "system-admin"}))[0], 403)

    async def test_older_supervisors_without_groups_are_looked_up(self):
        self.assertEqual((await self.get("/api/overview", {"X-Remote-User-Id": "u-admin"}))[0], 200)
        self.assertEqual((await self.get("/api/overview", {"X-Remote-User-Id": "u-kid"}))[0], 403)
        self.assertEqual((await self.get("/api/overview", {"X-Remote-User-Id": "nobody"}))[0], 403)
        self.dash._admins.clear()
        self.core.sup.token = ""  # Home Assistant can't be asked: then the answer is no
        self.assertEqual((await self.get("/api/overview", {"X-Remote-User-Id": "u-admin"}))[0], 403)

    async def test_other_computers_are_refused(self):
        import ipaddress
        self.dash.peers = [ipaddress.ip_network("172.30.32.2/32")]
        self.assertEqual((await self.get("/api/overview"))[0], 403)

    async def test_forged_requests_are_refused(self):
        path, body = "/api/modules/vpn/settings", {"enabled": True, "values": {}}
        self.assertEqual((await self.post(path, body, csrf="wrong"))[0], 403)
        self.assertEqual((await self.post(path, body, csrf=self.dash._csrf("u-kid")))[0], 403)
        self.assertEqual((await self.post(path, body, headers={"Sec-Fetch-Site": "cross-site"}))[0], 403)
        async with self.client.post(path, data=json.dumps(body), headers={**ADMIN, "Content-Type": "text/plain", "X-HomeLink-CSRF": self.dash._csrf("u-admin")}) as r:
            self.assertEqual(r.status, 403)
        self.assertFalse(self.core.store.enabled("vpn"))
        self.assertEqual((await self.post(path, body, headers={"Sec-Fetch-Site": "same-origin"}))[0], 200)
        self.assertTrue(self.core.store.enabled("vpn"))

    async def test_page_has_strict_browser_rules(self):
        status, text, headers = await self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        self.assertNotIn("unsafe", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertNotIn("innerHTML", (await self.get("/app.js"))[1])
        self.assertNotIn("<script>", text)

    async def test_paths_outside_the_page_are_not_served(self):
        for path in ("/../hl/core.py", "/%2e%2e/hl/core.py", "/hl/core.py", "/config.yaml", "/api/modules/../../x"):
            self.assertEqual((await self.get(path))[0], 404, path)

    async def test_secrets_never_come_back(self):
        await self.post("/api/modules/tunnel/settings", {"values": {"hostname": "ha.example.com"}, "secrets": {"token": "eyJ-tunnel-secret-value"}})
        for path in ("/api/overview", *(f"/api/modules/{m}{part}" for m in ("tunnel", "diagnostics", "security", "administration") for part in ("", "/details"))):
            self.assertNotIn("tunnel-secret-value", json.dumps((await self.get(path))[1]), path)
        field = next(f for f in (await self.get("/api/modules/tunnel"))[1]["fields"] if f["key"] == "token")
        self.assertEqual((field["value"], field["saved"]), ("", True))
        report = (await self.post("/api/modules/diagnostics/actions/report"))[1]["file"]["text"]
        export = (await self.post("/api/modules/administration/actions/export"))[1]["file"]["text"]
        self.assertNotIn("tunnel-secret-value", report + export)
        self.assertIn("ha.example.com", export)

    async def test_the_bell(self):
        self.core.notify("ollama_pull", "Model ready", "x is downloaded")
        self.core.notify("ollama_pull", "Model ready", "y is downloaded")
        self.assertEqual((await self.get("/api/overview"))[1]["unread"], 2)
        first = (await self.get("/api/inbox"))[1]["messages"]
        self.assertEqual({(m["text"], m["tab"], m["new"]) for m in first}, {("x is downloaded", "ai", True), ("y is downloaded", "ai", True)})
        self.assertEqual((await self.post("/api/inbox/seen", csrf="wrong"))[0], 403)
        self.assertEqual((await self.get("/api/inbox", {"X-Remote-User-Id": "u-kid", "X-Remote-User-Groups": "system-users"}))[0], 403)
        await self.post("/api/inbox/seen")
        self.assertEqual((await self.get("/api/overview"))[1]["unread"], 0)
        self.assertEqual([m["id"] for m in (await self.post("/api/inbox/clear", {"id": first[0]["id"]}))[1]["messages"]], [first[1]["id"]])
        self.assertEqual((await self.post("/api/inbox/clear", {"id": 5}))[0], 400)
        self.assertEqual((await self.post("/api/inbox/clear"))[1]["messages"], [])
        self.assertEqual((await self.post("/api/inbox/other"))[0], 404)

    async def test_lists_for_drop_downs(self):
        await self.setup("voice", {"stt_main": "", "tts_main": "tcp://127.0.0.1:1"})
        status, body = (await self.get("/api/modules/voice/choices/tts_main_voice"))[:2]
        self.assertEqual((status, "error" in body), (400, True))
        for path in ("voice/choices/language", "voice/choices/nothing", "nothing/choices/x", "ollama/choices/url"):
            self.assertEqual((await self.get(f"/api/modules/{path}"))[0], 400, path)

    async def test_confirmation_works_once_for_the_same_thing_only(self):
        self.core.store.set_secret("domains", "cf_token", "cf-secret-token")
        self.world.addons["a0d7b954_tailscale"] = {"state": "started", "version": "1", "options": {}}
        await self.setup("vpn")
        path = "/api/modules/vpn/actions/stop"
        _, first = await self.post(path, {})
        self.assertIn("Everyone connected", first["summary"])
        self.assertEqual(self.world.addons["a0d7b954_tailscale"]["state"], "started")
        self.assertEqual((await self.post("/api/modules/vpn/actions/restart", {"confirm": first["confirm"]}))[0], 400)
        self.assertEqual((await self.post(path, {"confirm": first["confirm"]}))[0], 400)  # a wrong try uses it up
        _, second = await self.post(path, {})
        self.assertEqual((await self.post(path, {"confirm": second["confirm"]}))[0], 200)
        self.assertEqual(self.world.addons["a0d7b954_tailscale"]["state"], "stopped")
        self.assertEqual((await self.post(path, {"confirm": second["confirm"]}))[0], 400)

    async def test_every_destructive_action_asks_first(self):
        for module in self.core.modules.values():
            for action in module.actions:
                if action.danger or action.id in ("restore", "import", "rollback", "switch", "set_record", "pull", "delete", "call_tool", "connect", "create"):
                    self.assertTrue(action.confirm, f"{module.id}.{action.id}")
                self.assertTrue(module.rollback and module.about)

    async def test_strange_requests_get_a_calm_answer(self):
        for path, body, status in [("/api/modules/nope/settings", {}, 400), ("/api/modules/vpn/settings", {"values": []}, 400), ("/api/modules/vpn/settings", {"enabled": "yes"}, 400),
                                   ("/api/modules/vpn/actions/nope", {}, 400), ("/api/modules/ollama/actions/ask", {"params": {}}, 400), ("/api/modules/security/settings", {"enabled": False}, 400),
                                   ("/api/modules/administration/actions/export", {"params": {"x": 1}}, 400), ("/api/cameras/webrtc", {"stream": "x", "sdp": "v=0"}, 400)]:
            got, data = await self.post(path, body)
            self.assertEqual(got, status, path)
            self.assertTrue(data["error"])
            self.assertNotIn("Traceback", data["error"])

    async def test_unexpected_errors_show_no_internals(self):
        async def broken(*_a):
            raise RuntimeError("secret internals /data/x")
        self.core.module("diagnostics").details = broken
        status, data, _ = await self.get("/api/modules/diagnostics/details")
        self.assertEqual(status, 500)
        self.assertNotIn("internals", data["error"])

    async def test_settings_can_be_moved_and_undone(self):
        await self.post("/api/modules/ollama/settings", {"values": {"url": "http://192.168.1.50:11434"}, "enabled": False})
        export = (await self.post("/api/modules/administration/actions/export"))[1]["file"]["text"]
        await self.post("/api/modules/ollama/settings", {"values": {"url": "http://192.168.1.99:11434"}})
        path = "/api/modules/administration/actions/import"
        _, asked = await self.post(path, {"params": {"text": export}})
        self.assertIn("Ollama settings", asked["summary"])
        self.assertEqual(self.core.module("ollama").cfg["url"], "http://192.168.1.99:11434")  # a dry run changes nothing
        await self.post(path, {"params": {"text": export}, "confirm": asked["confirm"]})
        self.assertEqual(self.core.module("ollama").cfg["url"], "http://192.168.1.50:11434")
        version = self.core.store.history()[0]
        path = "/api/modules/administration/actions/rollback"
        _, asked = await self.post(path, {"params": {"version": version}})
        await self.post(path, {"params": {"version": version}, "confirm": asked["confirm"]})
        self.assertEqual(self.core.module("ollama").cfg["url"], "http://192.168.1.99:11434")
        bad = [("nonsense", "isn't"), (json.dumps({"kind": "homelink-settings", "settings": {"schema": 99}}), "newer"),
               (json.dumps({"kind": "homelink-settings", "settings": {"schema": 2, "modules": {"ollama": {"config": {"url": "http://127.0.0.2.nip:x"}}}}}), "")]
        for text, why in bad:
            status, data = await self.post("/api/modules/administration/actions/import", {"params": {"text": text}})
            self.assertEqual(status, 400, text)
            self.assertIn(why, data["error"])
        status, _ = await self.post("/api/modules/administration/actions/rollback", {"params": {"version": "../../secrets"}})
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
