"""Real nginx with Vigilume's own rules, real go2rtc 1.9.14 and a real browser, through HomeLink's page."""
import asyncio, os, subprocess, sys, json
sys.path.insert(0, sys.argv[1])
from aiohttp import web
from hl.server import Dashboard
from tests.helpers import Case, ADMIN
SRC = "/home/claude/eternus-nox/vigilumenvr/frontend/nginx.conf.template"
class T(Case):
    async def test_it(self):
        t = open(SRC).read().replace("${GO2RTC_UPSTREAM}", "http://127.0.0.1:21984").replace("http://backend:8000", "http://127.0.0.1:28000").replace("listen 80;", "listen 28080;").replace("resolver 127.0.0.11 valid=30s ipv6=off;", "").replace("/var/log/nginx", "/tmp/vig").replace("/var/run", "/tmp/vig")
        open("/tmp/vig/nginx.conf", "w").write(t)
        open("/tmp/vig/go2rtc.yaml", "w").write('api: {listen: "127.0.0.1:21984"}\nrtsp: {listen: "127.0.0.1:28554"}\nwebrtc: {listen: ":28555", candidates: ["127.0.0.1:28555"]}\nstreams:\n  front_yard: "ffmpeg:virtual?video=testsrc&size=640x360#video=vp8"\n  kitchen: "ffmpeg:virtual?video=testsrc#video=vp8"\nffmpeg: {vp8: "-codec:v libvpx -g 25 -deadline realtime -cpu-used 8 -b:v 500k -pix_fmt yuv420p"}\n')
        async def login(r):
            b = await r.json(); ok = b == {"username": "homelink", "password": "vig-secret-1"}
            return web.json_response({"token": "tok.en-1", "role": "viewer", "username": "homelink"} if ok else {"detail": "Invalid username or password"}, status=200 if ok else 401)
        async def cams(r):
            if r.headers.get("Authorization") != "Bearer tok.en-1": return web.json_response({"detail": "x"}, status=401)
            return web.json_response([{"name": "front_yard", "friendly_name": "Front Yard", "online": True, "private": False}, {"name": "kitchen", "friendly_name": "Kitchen", "online": False, "private": True}])
        app = web.Application(); app.router.add_post("/api/auth/login", login); app.router.add_get("/api/cameras", cams)
        run = web.AppRunner(app); await run.setup(); await web.TCPSite(run, "127.0.0.1", 28000).start()
        g = subprocess.Popen(["/home/claude/tools/bin/go2rtc", "-c", "/tmp/vig/go2rtc.yaml"], stdout=open("/tmp/vig/g.log", "w"), stderr=subprocess.STDOUT)
        n = subprocess.Popen(["nginx", "-c", "/tmp/vig/nginx.conf", "-g", "daemon off;"], stdout=open("/tmp/vig/n.log", "w"), stderr=subprocess.STDOUT)
        try:
            await asyncio.sleep(1.5); await self.core.start(); port = await self.host(Dashboard(self.core).app())
            env = {**os.environ, "U": f"http://127.0.0.1:{port}/", "H": json.dumps(ADMIN)}
            p = await asyncio.create_subprocess_exec("python3", "/home/claude/homelink/lab/vigilume_ui.py", env=env); await asyncio.wait_for(p.wait(), 100)
            self.assertEqual(p.returncode, 0); self.assertEqual(self.world.refused, [])
        finally: n.terminate(); g.terminate(); await run.cleanup()
import unittest; unittest.main(argv=["x", "T"])
