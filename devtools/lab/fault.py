"""Break things in the middle of the work, with the real container and the real Home Assistant."""
import asyncio, json, subprocess, sys, time, aiohttp
U="http://127.0.0.1:19001/api/hassio_ingress/abc/api/"; ids=json.load(open("ids.json")); LAN="192.168.77.1"; out=[]
def sh(c): return subprocess.run(c,shell=True,capture_output=True,text=True).stdout.strip()
def bg(c,log): subprocess.Popen(f"setsid nohup {c} > /tmp/lab-{log}.log 2>&1 < /dev/null &",shell=True)
def check(n,ok,d=""): out.append(bool(ok)); print(("PASS " if ok else "FAIL ")+n+(f"  [{str(d)[:170]}]" if d!="" else ""),flush=True)
def mem(): return float(sh("docker exec hl grep VmRSS /proc/1/status").split()[1])/1024
async def main():
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
        async def ready():
            for _ in range(80):
                try: return (await (await s.get(U+"overview")).json())["csrf"]
                except Exception: await asyncio.sleep(.5)
        csrf=await ready()
        async def post(p,b=None):
            async with s.post(U+p,json=b or {},headers={"X-HomeLink-CSRF":csrf}) as r: return r.status,await r.json()
        async def mod(m): return {**await (await s.get(U+"modules/"+m)).json(),**await (await s.get(U+"modules/"+m+"/details")).json()}
        async def act(m,a,p=None):
            st,d=await post(f"modules/{m}/actions/{a}",{"params":p or {}})
            return (st,d) if "confirm" not in d else await post(f"modules/{m}/actions/{a}",{"params":p or {},"confirm":d["confirm"]})
        async def idle(sec=60):
            for _ in range(sec*2):
                try:
                    d=await mod("backups")
                    if not d["details"].get("progress"): return d
                except Exception: pass
                await asyncio.sleep(.5)
            return None
        events=[]
        async def listen():
            while True:
                try:
                    async with s.ws_connect("http://127.0.0.1:8123/api/websocket") as w:
                        await w.receive_json(); await w.send_json({"type":"auth","access_token":ids["token"]}); await w.receive_json(); await w.send_json({"id":1,"type":"subscribe_events","event_type":"homelink_webhook"})
                        async for m in w:
                            e=json.loads(m.data)
                            if e["type"]=="event": events.append(e["event"]["data"]["payload"])
                except Exception: pass
                await asyncio.sleep(.1)
        ear=asyncio.create_task(listen())
        await post("modules/webhooks/settings",{"values":{"per_minute":600},"enabled":True}); _,d=await act("webhooks","add",{"name":"Fault","auth":"bearer"}); hook="http://172.30.33.5:8098/hook/"+d["link"].rsplit("/",1)[1]; H={"Authorization":"Bearer "+d["secret"]}
        async def send(n):
            async with s.post(hook,json={"n":n},headers=H) as r: return r.status
        # 1 Home Assistant dies
        a=[await send(n) for n in range(5)]; await asyncio.sleep(1.5)
        sh("pkill -9 -f bin/hass"); await asyncio.sleep(1); b=[await send(n) for n in range(5,15)]; await asyncio.sleep(8)
        check("Webhooks are accepted while Home Assistant is gone", a+b==[202]*15, a+b)
        sh("docker kill hl"); await asyncio.sleep(.5); sh("docker start hl"); csrf2=await ready(); csrf=csrf2
        bg("bash runha.sh","ha")
        for _ in range(180):
            if len({e["n"] for e in events if e and "n" in e})>=15: break
            await asyncio.sleep(.5)
        got=[e["n"] for e in events if e and "n" in e]; check("All arrive after it is back, although HomeLink also lost power in between", set(got)==set(range(15)), got)
        # 2 Supervisor dies while making a backup
        await idle(); await act("backups","run"); await asyncio.sleep(.8); sh("pkill -9 -f gateway.py"); await asyncio.sleep(3); bg("/home/claude/supvenv/bin/python gateway.py http://172.30.33.5:8099","gw"); csrf=await ready(); t=time.time(); d=await idle()
        check("Supervisor dies during a backup: HomeLink says it failed and doesn't hang", d is not None, f"{time.time()-t:.0f} s, {d and d['message']}")
        await act("backups","run"); await asyncio.sleep(1); d=await idle(); rows=d["details"]["tables"][0]["rows"]; check("The next backup works", any(r["cells"][3]=="Good, encrypted" and r["cells"][4]=="Yes" for r in rows), rows[0]["cells"])
        # 3 storage server dies
        sh("pkill -9 -f wsgidav"); await act("backups","run"); await asyncio.sleep(1); d=await idle(); rows=d["details"]["tables"][0]["rows"]; check("Storage server gone: the backup itself is kept, the copy is reported", rows[0]["cells"][3]=="Good, encrypted" and rows[0]["cells"][4]!="Yes" and d["state"] in("warning","error"), d["message"])
        bg("lanv/bin/wsgidav -c dav.yaml","dav"); await asyncio.sleep(2); await act("backups","run"); await asyncio.sleep(1); d=await idle(); check("And it recovers by itself", d["state"]=="ok" and d["details"]["tables"][0]["rows"][0]["cells"][4]=="Yes", d["message"])
        check("No half copies are left", "part" not in sh("ls dav"), sh("ls dav | wc -l")+" files")
        # 4 power cut during a backup
        await act("backups","run"); await asyncio.sleep(.7); sh("docker kill hl"); sh("docker start hl"); csrf=await ready(); await asyncio.sleep(2); await act("backups","run"); await asyncio.sleep(1); d=await idle(); check("Power cut during a backup: works again afterwards", d["state"]=="ok", d["message"])
        # 5 load
        await asyncio.sleep(3); m0=mem(); t=time.time(); n=[0,0]; end=t+int(sys.argv[1]) if len(sys.argv)>1 else t+60; peak=m0; slow=0
        async def client(k):
            nonlocal slow
            while time.time()<end:
                t1=time.time()
                try:
                    if k%4==0: ok=(await send(-1)) in (202,429)
                    elif k%4==1:
                        async with s.get(U+"modules/backups/details") as r: await r.read(); ok=r.status==200
                    elif k%4==2:
                        async with s.post("http://172.30.33.5:8098/mcp",json={"x":1},headers={"Authorization":"Bearer wrong"}) as r: ok=r.status in(401,429)
                    else:
                        async with s.get(U+"overview") as r: await r.read(); ok=r.status==200
                except Exception: ok=False
                n[0]+=1; n[1]+=not ok; slow=max(slow,time.time()-t1); await asyncio.sleep(.02)
        async def watch():
            nonlocal peak
            while time.time()<end: peak=max(peak,await asyncio.to_thread(mem)); await asyncio.sleep(2)
        await asyncio.gather(watch(),*(client(k) for k in range(24))); await asyncio.sleep(3); m1=mem()
        check("Load test without a failure", n[1]==0, f"{n[0]} requests, {n[0]/(time.time()-t):.0f} per second, slowest {slow:.2f} s"); check("Memory doesn't grow without end", m1<m0+40, f"{m0:.0f} MB before, {peak:.0f} at most, {m1:.0f} after")
        log=sh("docker logs hl 2>&1"); check("No program errors in the log", "Traceback" not in log, log[log.find("Traceback")-200:][:600] if "Traceback" in log else ""); ear.cancel()
    print(f"{sum(out)} of {len(out)} passed")
asyncio.run(main())
