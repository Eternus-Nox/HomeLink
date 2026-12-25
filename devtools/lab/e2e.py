"""Every module, end to end: ingress -> container -> real Home Assistant and real services."""
import asyncio, json, time, hmac, hashlib, sys, aiohttp
U="http://127.0.0.1:19001/api/hassio_ingress/abc/api/"; HA="http://127.0.0.1:8123/api"; ids=json.load(open("ids.json")); LAN="192.168.77.1"
res=[]
def check(name, ok, detail=""):
    res.append(bool(ok)); print(("PASS " if ok else "FAIL ")+name+(f"  [{str(detail)[:150]}]" if detail!="" else ""), flush=True)
async def main():
    async with aiohttp.ClientSession() as s:
        csrf=(await (await s.get(U+"overview")).json())["csrf"]
        async def post(p,b=None):
            async with s.post(U+p,json=b or {},headers={"X-HomeLink-CSRF":csrf}) as r: return r.status,await r.json()
        async def mod(m):
            a=await (await s.get(U+"modules/"+m)).json(); return {**a,**(await (await s.get(U+"modules/"+m+"/details")).json())}
        async def save(m,values=None,secrets=None,on=True):
            st,d=await post(f"modules/{m}/settings",{"values":values or {},"secrets":secrets or {},"enabled":on}); assert st==200,(m,d); return d
        async def act(m,a,params=None,confirm=False):
            st,d=await post(f"modules/{m}/actions/{a}",{"params":params or {}})
            if confirm and st==200: st,d=await post(f"modules/{m}/actions/{a}",{"params":params or {},"confirm":d["confirm"]})
            return st,d
        async def test(m): return (await post(f"modules/{m}/test"))[1].get("steps",[])
        async def state(m,want,secs=30):
            for _ in range(secs*2):
                d=await mod(m)
                if d["state"]==want: return d
                await asyncio.sleep(.5)
            return d
        async def ha(p): return await (await s.get(HA+p,headers={"Authorization":"Bearer "+ids["token"]})).json()
        async def sup(): return await (await s.get("http://172.30.32.2/lab/state")).json()
        bad=lambda st:[x for x in st if x["ok"] is False]
        # diagnostics + security against real HA
        st=await test("diagnostics"); check("Diagnostics: Supervisor, REST and WebSocket of real Home Assistant", st and not bad(st), [x["detail"] for x in st])
        st=await test("security"); check("Security review reads the real user list", any("Sam" in x["detail"] for x in st), st[0]["detail"])
        # voice + HA wyoming integration
        await save("voice",{"stt_main":f"tcp://{LAN}:10300","tts_main":f"tcp://{LAN}:10200","tts_main_voice":"en_GB-alan-medium","tts_backup":"tcp://192.168.77.1:9","language":"en"})
        st=await test("voice"); check("Voice round trip with the official Wyoming library", len(st)==2 and not bad(st), [x["detail"] for x in st])
        st,d=await act("voice","connect",confirm=True); check("Home Assistant accepts HomeLink as speech service", st==200, d); st,d=await act("voice","connect",confirm=True); check("Pressing it twice does not add it twice", st==400, d)
        for _ in range(40):
            e=[x["entity_id"] for x in await ha("/states") if x["entity_id"].split(".")[0] in("tts","stt")]
            if len(e)>=2: break
            await asyncio.sleep(.5)
        check("Real tts and stt entities appear in Home Assistant", len(e)>=2, e)
        t="tts.homelink" if "tts.homelink" in e else None
        if t:
            async with s.post(HA+"/tts_get_url",json={"engine_id":t,"message":"Timer set for ten minutes"},headers={"Authorization":"Bearer "+ids["token"]}) as r: url=await r.json()
            async with s.get("http://127.0.0.1:8123"+url.get("path","/x")) as r: snd=await r.read(); check("Home Assistant plays speech made through HomeLink", r.status==200 and len(snd)>5000, f"{r.status} {len(snd)} bytes")
        # webhook -> event -> real automation
        await save("webhooks",{"per_minute":60})
        _,d=await act("webhooks","add",{"name":"Lamp hook","auth":"hmac"}); path="/hook/"+d["link"].rsplit("/",1)[1]; sec=d["secret"]
        body=b'{"room":"kitchen"}'; ts=str(int(time.time())); sig="sha256="+hmac.new(sec.encode(),ts.encode()+b"."+body,hashlib.sha256).hexdigest()
        H={"X-HomeLink-Timestamp":ts,"X-HomeLink-Signature":sig}
        async with s.post("http://172.30.33.5:8098"+path,data=body,headers=H) as r: a=r.status
        async with s.post("http://172.30.33.5:8098"+path,data=body,headers=H) as r: b=r.status
        async with s.post("http://172.30.33.5:8098"+path,data=body) as r: c=r.status
        lamp='off'
        for _ in range(60):
            lamp=(await ha("/states/input_boolean.lamp"))["state"]
            if lamp=='on': break
            await asyncio.sleep(.5)
        check("Signed webhook runs a real automation; replay and unsigned are refused",(a,b,c,lamp)==(202,409,401,"on"),(a,b,c,lamp))
        # ollama
        await save("ollama",{"url":f"http://{LAN}:11434"}); st=await test("ollama"); check("Ollama connection and answer", not bad(st),[x["detail"] for x in st])
        st,d=await act("ollama","connect",confirm=True); en=await ha("/config/config_entries/entry"); check("Home Assistant's own Ollama integration is added", st==200 and any(x["domain"]=="ollama" for x in en), d)
        st,d=await act("ollama","connect",confirm=True); check("Adding it twice is explained", st==400 and "already" in d["error"], d)
        await save("gpu"); st=await test("gpu"); check("Graphics card report", not bad(st),[x["detail"] for x in st][:3])
        # homekit
        await save("homekit"); st,d=await act("homekit","create",{"domains":"light, input_boolean"},True); check("Real HomeKit Bridge is created", st==200, d)
        d=await state("homekit","ok",40); check("HomeKit Bridge runs in Home Assistant", d["state"]=="ok", d["message"])
        # companion
        await save("companion"); d=await mod("companion"); check("Reads the real internal and external address", any("ha.example.com" in str(f[1]) for f in d["details"]["facts"]), d["details"]["facts"])
        # mcp server with the official client, and client with the official server
        await save("mcp",{"server":True}); _,d=await act("mcp","add_key",{"name":"lab","scope":"ask"}); key=d["secret"]
        p=await asyncio.create_subprocess_exec("lanv/bin/python","mcpcli.py",key,stdout=-1,stderr=-1); o,e2=await p.communicate(); check("Official MCP client works with HomeLink", p.returncode==0, (o or e2).decode()[-140:])
        d=await mod("mcp"); w=[r for t_ in d["details"]["tables"] if t_["title"]=="Waiting for you" for r in t_["rows"]]; check("An AI's change waits for approval", len(w)==1, w[0]["cells"] if w else "")
        st,d=await act("mcp","add_server",{"name":"Lab","url":f"http://{LAN}:3000/mcp","token":""}); check("HomeLink works with an official MCP server", st==200, d)
        st,d=await act("mcp","call_tool",{"server":"Lab","tool":"add","arguments":'{"a":2,"b":3}'},True); check("Uses a tool there after confirmation", st==200 and "5" in d.get("text",""), d)
        # backups: real encrypted files, WebDAV
        await save("backups",{"offsite_url":f"http://{LAN}:8088/","offsite_user":"me","keep":2,"time":"03:40","schedule":True},{"password":"lab backup pass","offsite_password":"dav-pass-1"})
        st=await test("backups"); check("Backup test incl. real WebDAV write and read", not bad(st),[x["detail"] for x in st])
        st,_=await act("backups","run")
        for _ in range(60):
            d=await mod("backups"); rows=d["details"]["tables"][0]["rows"]; mine=[r for r in rows if r["cells"][0].startswith("HomeLink")]
            if mine and mine[0]["cells"][4]=="Yes": break
            await asyncio.sleep(.5)
        check("Backup is made, checked as encrypted and copied offsite", mine and mine[0]["cells"][3:]==["Good, encrypted","Yes"], mine and mine[0]["cells"])
        for _ in range(3):
            await act("backups","run"); await asyncio.sleep(4.5)
        st,d=await act("backups","clean",{},True); left=[b["name"] for b in (await sup())["backups"]]; check("Cleaning keeps 2 and never touches Home Assistant's own", len([n for n in left if n.startswith("HomeLink")])==2 and "Automatic backup 2026.12.3" in left, d)
        slug=next(b["slug"] for b in (await sup())["backups"] if b["name"].startswith("HomeLink"))
        st,d=await act("backups","restore",{"slug":slug,"homeassistant":True,"apps":"","folders":"ssl"}); check("Restore is refused until you allow it", st==400, d)
        await save("backups",{"allow_restore":True}); st,d=await act("backups","restore",{"slug":slug,"homeassistant":True,"apps":"","folders":"ssl"},True); check("Restore request passes the real Supervisor's own check", st==200 and len((await sup())["restores"])==1, d)
        # vpn
        await save("vpn",{}); await act("vpn","start",{}); on=(await sup())["addons"]["a0d7b954_tailscale"]["state"]; await act("vpn","restart",{},True); check("Tailscale is started and restarted without manager rights", on=="started", on)
        async with s.get(U+"modules/voice/choices/tts_main_voice") as r: ch=(await r.json())["choices"]
        check("The voice list has all of the real Piper's voices, English first", len(ch)==193 and ch[0]["group"].startswith("en"), (len(ch), ch[:2]))
        # cameras
        await save("cameras",{"go2rtc":f"http://{LAN}:1984","streams":["nursery"],"stun":""}); st=await test("cameras"); check("Camera server", not bad(st), st and st[0]["detail"])
        blob=json.dumps([await mod(m) for m in ("cameras","tunnel","backups","mcp","diagnostics","security")]); check("No password or key in anything the page gets", not any(x in blob for x in ("cam-secret","lab backup pass","dav-pass-1",key,sec,"lab-supervisor-token")))
        # tunnel with the real program and a made-up token
        import base64
        tok=base64.b64encode(json.dumps({"a":"0"*32,"t":"11111111-1111-1111-1111-111111111111","s":base64.b64encode(b"x"*32).decode()}).encode()).decode()
        await save("tunnel",{"hostname":"ha.example.com"},{"token":tok}); await asyncio.sleep(6); d=await mod("tunnel"); check("Real cloudflared starts, and its log has no token", d["details"]["log"] and tok not in json.dumps(d), d["state"]+": "+d["message"])
        # SSRF through the settings
        out=[(await post("modules/ollama/settings",{"values":{"url":u}}))[0] for u in ("http://supervisor","http://172.30.32.2","http://127.0.0.1:8099","http://169.254.169.254","http://homeassistant:8123")]; check("Internal addresses are refused", out==[400]*5, out)
        log=(await sup())["log"]; check("The Supervisor never had to refuse HomeLink", not log, log)
        full=await (await s.get(U+"overview")).json(); print("\n".join(f"   {m['name']}: {m['state']} – {m['message'][:110]}" for m in full["modules"]))
    print(f"\n{sum(res)} of {len(res)} passed"); sys.exit(0 if all(res) else 1)
asyncio.run(main())
