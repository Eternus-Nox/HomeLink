"""Stands in for the Supervisor: real permission rules and request schemas from its source, real encrypted
backup files made with its securetar library, and pass-through to a real Home Assistant."""
import asyncio, io, json, re, sys, tarfile, tempfile, uuid, datetime as dt
from pathlib import Path
sys.path.insert(0, "/home/claude/ref/supervisor")
import aiohttp, yaml, securetar
from aiohttp import web, WSMsgType
from supervisor.api.middleware.security import _V1_PATTERNS as P, BLACKLIST
from supervisor.api import backups as B
from supervisor.apps.validate import SCHEMA_APP_CONFIG
ids = json.load(open("ids.json")); TOKEN = "lab-supervisor-token"
CONFIG = SCHEMA_APP_CONFIG(yaml.safe_load(open("/home/claude/homelink/HomeLink/homelink/config.yaml")))
HA, APP = "http://172.30.32.1:8123", sys.argv[1]
S = {"backups": [], "files": {}, "jobs": {}, "addons": {"a0d7b954_tailscale": {"state": "stopped", "version": "0.32.3"}, "core_piper": {"state": "started", "version": "2.1.0", "options": {}}, "a0d7b954_wireguard": {"state": "stopped", "version": "0.12.0", "options": {"server": {"host": "", "addresses": ["172.27.66.1/24"]}, "peers": [{"name": "laptop", "addresses": ["172.27.66.2"], "allowed_ips": [], "client_allowed_ips": []}]}}}, "log": [], "restores": [], "ports": dict(CONFIG["ports"]) | {"8098/tcp": 8098}, "restarts": 0}  # PORTS
def ok(d=None): return web.json_response({"result": "ok", "data": d if d is not None else {}})
def err(m, s=400): return web.json_response({"result": "error", "message": m}, status=s)
def make(name, password):
    slug = uuid.uuid4().hex[:8]; path = Path(tempfile.mkdtemp()) / f"{slug}.tar"
    info = {"slug": slug, "version": 2, "name": name, "date": dt.datetime.now(dt.UTC).isoformat(), "type": "full", "protected": bool(password), "crypto": "aes128", "compressed": True, "homeassistant": {"version": "2026.12.3"}, "addons": [], "folders": ["ssl"]}
    with securetar.SecureTarArchive(path, "w", password=password) as arc:
        raw = json.dumps(info).encode(); item = tarfile.TarInfo("./backup.json"); item.size = len(raw); arc.tar.addfile(item, io.BytesIO(raw))
        for part in ("homeassistant.tar.gz", "ssl.tar.gz"):
            with arc.create_tar(part, gzip=True) as inner: inner.add("ha/configuration.yaml", "data/configuration.yaml"); inner.add("ha/.storage", "data/.storage") if part[0] == "h" else None
    S["files"][slug] = path; S["backups"].append({**info, "size_bytes": path.stat().st_size, "location": None, "locations": [None]})
    return slug
async def sup(request):
    path = request.path
    if request.headers.get("Authorization") != f"Bearer {TOKEN}": return err("unauthorized", 401)
    if BLACKLIST.match(path): return err("blocked", 403)
    if not (P.no_security_check.match(path) or P.api_bypass.match(path) or P.role_access[CONFIG["hassio_role"]].match(path)):
        S["log"].append("DENIED " + path); return err("", 403)
    if path == "/core/websocket": return await ws(request)
    if path == "/core/api/services":  # the lab's Home Assistant has no Supervisor integration, so its actions are added here
        async with request.app["c"].get(HA + "/api/services", headers={"Authorization": "Bearer " + ids["token"]}) as r:
            return web.json_response([*(await r.json()), {"domain": "hassio", "services": {f"app_{w}": {} for w in ("start", "stop", "restart")}}])
    if m := re.fullmatch(r"/core/api/services/hassio/app_(start|stop|restart)", path):
        body = await request.json()
        if list(body) != ["app"] or body["app"] not in S["addons"]: return web.json_response({"message": "400: Bad Request"}, status=400)
        S["addons"][body["app"]]["state"] = "stopped" if m[1] == "stop" else "started"; return web.json_response([])
    if path.startswith("/core/api"):
        async with request.app["c"].request(request.method, HA + path[5:], data=await request.read(), headers={"Authorization": "Bearer " + ids["token"], "Content-Type": "application/json"}) as r:
            return web.Response(body=await r.read(), status=r.status, content_type=r.content_type)
    body = await request.json() if request.can_read_body else {}
    if path == "/supervisor/ping": return ok()
    if path == "/addons/self/info": return ok({"hostname": "172.30.33.5", "network": S["ports"], "protected": True, "apparmor": "profile", "slug": "local_homelink"})
    if path == "/network/info": return ok({"interfaces": [{"interface": "enp6s18", "type": "ethernet", "primary": True, "enabled": True, "connected": True, "ipv4": {"method": "auto", "address": ["192.168.77.1/24"], "gateway": "192.168.77.254", "nameservers": []}}]})
    if path == "/addons/self/options" and request.method == "POST":
        from supervisor.api.apps import SCHEMA_OPTIONS
        body = SCHEMA_OPTIONS(body); S["ports"] = {k: v for k, v in body["network"].items() if k in CONFIG["ports"]}; return ok()
    if path == "/addons/self/restart" and request.method == "POST":
        S["restarts"] += 1; pub = " ".join(f"-p {v}:{k}" for k, v in S["ports"].items() if v and k[:4] in ("5182", "3478"))
        import subprocess
        await asyncio.to_thread(subprocess.run, f"docker stop hl; docker rm -f hl; docker run -d --name hl --network hassio --ip 172.30.33.5 --add-host supervisor:172.30.32.2 {pub} -e SUPERVISOR_TOKEN={TOKEN} -v $PWD/hldata:/data homelink:lab", shell=True, capture_output=True); return ok()
    if m := re.fullmatch(r"/addons/(\w+)/(\w+)", path):
        a = S["addons"].get(m[1]); 
        return ok({**a, "options": {}}) if a else err("App is not installed", 400)
    if path == "/hardware/info": return ok({"devices": [{"name": "renderD128", "dev_path": "/dev/dri/renderD128", "subsystem": "drm", "attributes": {}, "by_id": None, "children": [], "sysfs": ""}], "drives": []})
    if path == "/backups": return ok({"backups": [{k: v for k, v in b.items() if k != "crypto"} for b in S["backups"]]})
    if path == "/backups/new/full":
        body = B.SCHEMA_BACKUP_FULL(body); job = uuid.uuid4().hex; S["jobs"][job] = {"done": False, "progress": 40.0, "stage": "home_assistant", "errors": [], "reference": None}
        async def run():
            await asyncio.sleep(1.5); await asyncio.to_thread(make, body["name"], body.get("password")); S["jobs"][job].update(done=True, progress=100)
        request.app["t"] = asyncio.create_task(run()); return ok({"job_id": job})
    if path == "/jobs/info": return ok({"ignore_conditions": [], "jobs": [{"uuid": k, "name": "backup_manager_full_backup", "child_jobs": [], **v} for k, v in S["jobs"].items()]})
    if m := re.fullmatch(r"/backups/(\w+)/restore/partial", path):
        S["restores"].append(B.SCHEMA_RESTORE_PARTIAL_V1(body)); job = uuid.uuid4().hex; S["jobs"][job] = {"done": True, "progress": 100, "errors": []}; return ok({"job_id": job})
    if m := re.fullmatch(r"/backups/(\w+)/download", path): return web.FileResponse(S["files"][m[1]])
    if (m := re.fullmatch(r"/backups/(\w+)", path)) and request.method == "DELETE": S["backups"] = [b for b in S["backups"] if b["slug"] != m[1]]; return ok()
    S["log"].append("UNKNOWN " + path); return err("not found", 404)
async def ws(request):
    out = web.WebSocketResponse(); await out.prepare(request); await out.send_json({"type": "auth_required", "ha_version": "x"})
    if (await out.receive_json()).get("access_token") != TOKEN: await out.send_json({"type": "auth_invalid"}); return out
    async with request.app["c"].ws_connect(HA + "/api/websocket", max_msg_size=0) as ha:
        await ha.receive_json(); await ha.send_json({"type": "auth", "access_token": ids["token"]}); await out.send_json(await ha.receive_json())
        async def pump(a, b):
            async for m in a:
                if m.type == WSMsgType.TEXT: await b.send_str(m.data)
            await b.close()
        await asyncio.gather(pump(out, ha), pump(ha, out))
    return out
DROP = {"x-remote-user-id", "x-remote-user-name", "x-remote-user-display-name", "x-remote-user-groups", "host", "content-length", "transfer-encoding", "connection"}
def ingress(user, name, groups):
    async def go(request):
        if not request.path.startswith("/api/hassio_ingress/abc/"): return web.Response(status=404)
        h = {k: v for k, v in request.headers.items() if k.lower() not in DROP}
        h.update({"X-Remote-User-Id": user, "X-Remote-User-Display-Name": name, "X-Remote-User-Groups": groups})
        async with request.app["c"].request(request.method, APP + request.rel_url.raw_path_qs.removeprefix("/api/hassio_ingress/abc"), data=await request.read(), headers=h) as r:
            return web.Response(body=await r.read(), status=r.status, headers={k: v for k, v in r.headers.items() if k.lower() not in ("content-length", "transfer-encoding", "content-encoding", "connection")})
    return go
async def state(_r): return web.json_response({k: v for k, v in S.items() if k != "files"}, dumps=lambda x: json.dumps(x, default=str))
async def main():
    c = aiohttp.ClientSession(connector=aiohttp.TCPConnector(local_addr=("172.30.32.2", 0)))
    for port, handler in ((80, sup), (19001, ingress(ids["admin"], "Sam", "system-admin")), (19002, ingress(ids["kid"], "Kid", "system-users"))):
        app = web.Application(client_max_size=1 << 28); app["c"] = c
        if port == 80: app.router.add_get("/lab/state", state)
        app.router.add_route("*", "/{p:.*}", handler); r = web.AppRunner(app, access_log=None); await r.setup(); await web.TCPSite(r, "172.30.32.2" if port == 80 else "127.0.0.1", port).start()
    make("Automatic backup 2026.12.3", "another-password"); print("ready", flush=True); await asyncio.Event().wait()
asyncio.run(main())
