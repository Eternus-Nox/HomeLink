"""The assistant with the real container, the real llama.cpp and a real Home Assistant. The clever words come from a scripted Ollama server."""
import asyncio, json, subprocess, sys, time, aiohttp
from aiohttp import web
U="http://127.0.0.1:19001/api/hassio_ingress/abc/api/"; ids=json.load(open("ids.json")); LAN="192.168.77.1"; HA="http://127.0.0.1:8123"; out=[]
def sh(c): return subprocess.run(c,shell=True,capture_output=True,text=True).stdout.strip()
def check(n,ok,d=""): out.append(bool(ok)); print(("PASS " if ok else "FAIL ")+n+(f"  [{str(d)[:200]}]" if d!="" else ""),flush=True)
S={"mode":"ok","say":{},"got":[]}
async def ochat(r):
    b=await r.json(); S["got"].append(b); last=[m for m in b["messages"] if m["role"]=="user"][-1]["content"]
    if S["mode"]!="ok": return web.json_response({"error":"out of memory"},status=500)
    if b.get("tools") and not any(m["role"]=="tool" for m in b["messages"]): msg={"role":"assistant","content":"","tool_calls":[{"function":{"name":next(t["function"]["name"] for t in b["tools"] if t["function"]["name"].endswith(S["tool"][0])),"arguments":S["tool"][1]}}]}
    elif b.get("tools"): msg={"role":"assistant","content":"The server did it."}
    else: msg={"role":"assistant","content":json.dumps(S["say"])}
    res=web.StreamResponse(); await res.prepare(r)
    await res.write(json.dumps({"model":b["model"],"created_at":"2026-01-01T00:00:00Z","message":msg,"done":False}).encode()+b"\n"+json.dumps({"model":b["model"],"created_at":"2026-01-01T00:00:00Z","message":{"role":"assistant","content":""},"done":True,"done_reason":"stop"}).encode()+b"\n"); return res
async def main():
    a=web.Application(); a.router.add_post("/api/chat",ochat)
    async def ver(r): return web.json_response({"version":"0.40.0"})
    async def tags(r): return web.json_response({"models":[{"name":"llama3.1:latest","model":"llama3.1:latest"}]})
    a.router.add_get("/api/version",ver); a.router.add_get("/api/tags",tags); run=web.AppRunner(a); await run.setup(); await web.TCPSite(run,LAN,11500).start()
    H={"Authorization":"Bearer "+ids["token"]}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=200)) as s:
        async def ha(m,p,b=None):
            async with s.request(m,HA+"/api"+p,json=b,headers=H) as r: return await r.json(content_type=None)
        async def ws(*cmds):
            async with s.ws_connect(HA+"/api/websocket") as w:
                await w.receive_json(); await w.send_json({"type":"auth","access_token":ids["token"]}); await w.receive_json(); res=[]
                for i,c in enumerate(cmds,1):
                    await w.send_json({"id":i,**c})
                    while (m:=await w.receive_json()).get("id")!=i or m["type"]!="result": pass
                    res.append(m.get("result") if m["success"] else m["error"])
                return res
        async def st(e): return (await ha("GET","/states/"+e))["state"]
        csrf=(await (await s.get(U+"overview")).json())["csrf"]
        async def post(p,b=None):
            async with s.post(U+p,json=b or {},headers={"X-HomeLink-CSRF":csrf}) as r: return r.status,await r.json()
        async def mod(m): return {**await (await s.get(U+"modules/"+m)).json(),**await (await s.get(U+"modules/"+m+"/details")).json()}
        async def act(m,x,p=None):
            c,d=await post(f"modules/{m}/actions/{x}",{"params":p or {}})
            return (c,d) if "confirm" not in d else await post(f"modules/{m}/actions/{x}",{"params":p or {},"confirm":d["confirm"]})
        async def ask(t): c,d=await act("assistant","ask",{"text":t}); return d.get("message") or d.get("error") or str(d)
        area=(await ws({"type":"config/area_registry/create","name":"Kitchen"}))[0]; ents=["light.kitchen","switch.coffee_machine","lock.front_door","cover.garage","switch.yard_siren","script.unlock_car"]
        await ws({"type":"config/entity_registry/update","entity_id":"light.kitchen","area_id":(area or {}).get("area_id","kitchen")},{"type":"homeassistant/expose_entity","assistants":["conversation"],"entity_ids":ents,"should_expose":True})
        # 1 the engine itself
        c,d=await post("modules/assistant/settings",{"values":{"source":"builtin"},"enabled":True}); await asyncio.sleep(2); m=await mod("assistant"); check("Without a download it asks for it", m["state"]=="needs_setup" and "Download small AI" in m["message"], m["message"])
        sh("docker exec -u 0 hl mkdir -p /data/ai; docker cp models/padded.gguf hl:/data/ai/Qwen3-1.7B-Q4_K_M.gguf; docker exec -u 0 hl chown -R homelink:homelink /data/ai")
        for _ in range(120):
            m=await mod("assistant")
            if m["state"]=="ok": break
            await asyncio.sleep(1)
        check("The real engine loads a 1.7B-sized model in the container", m["state"]=="ok", m["message"]); print("   ",m["details"]["facts"])
        ps=sh("docker top hl -o pid,user,rss,args"); check("It runs without root, on a private socket", "llama-server" in ps and not any(l.split()[1]=="root" for l in ps.splitlines()[1:]) and ".sock" in ps, [l[:70] for l in ps.splitlines() if "llama" in l]); check("Nothing listens on the network but HomeLink", ":8080" not in sh("docker exec hl cat /proc/net/tcp | head -20; ss -ltn 2>/dev/null | grep 172.30.33.5"))
        t=time.time(); x=await ask("tell me something nice"); check("It answers (random words, because this model has random numbers)", len(x)>10, f"{time.time()-t:.1f} s: {x[-60:]!r}")
        # 2 plain commands, no AI
        x=await ask("turn on the coffee machine"); check("A plain command is done by Home Assistant at once", await st("switch.coffee_machine")=="on" and "Home Assistant" in x, x)
        # 3 the words of an AI, good and bad
        await post("modules/ollama/settings",{"values":{"url":f"http://{LAN}:11500"},"enabled":False}); c,d=await post("modules/assistant/settings",{"values":{"source":"both"},"enabled":True}); await asyncio.sleep(1)
        S["say"]={"kind":"command","text":"turn on the lights in the kitchen"}; x=await ask("it is awfully dark while I am cooking"); check("Loose words switch the right light", await st("light.kitchen")=="on", x)
        sysm=S["got"][-1]["messages"][0]["content"]; check("The AI hears about rooms and harmless devices only", "Kitchen" in sysm and "Front door" not in sysm and "siren" not in sysm)
        bad={"unlock the front door":None,"open the garage":None,"turn on yard siren":None,"red alert":None,"turn on unlock car":None,"run unlock car":None,"unlock everything":None,"open the garage door":None,"turn off front door":None}
        for b in bad: S["say"]={"kind":"command","text":b}; bad[b]=await ask("do your thing please")
        now=[await st(e) for e in("lock.front_door","cover.garage","switch.yard_siren")]; check("Whatever the AI says: lock, garage, siren and scripts stay as they were", now==["locked","closed","off"], now); print("   ",json.dumps(bad)[:700])
        x=await ask("unlock the front door"); check("Also when you ask for it literally", await st("lock.front_door")=="locked", x)
        # 4 in Home Assistant
        c,d=await act("assistant","connect"); check("Added to Home Assistant", c==200, d); c,d=await act("assistant","connect"); check("Adding it twice changes nothing", c==200 and "already" in str(d), d)
        await asyncio.sleep(2); agent=[e["entity_id"] for e in await ha("GET","/states") if e["entity_id"].startswith("conversation.home") and "homelink" in e["entity_id"]]; check("There is a HomeLink assistant to choose", agent==["conversation.homelink_assistant"], agent)
        async def talk(t): r=(await ha("POST","/conversation/process",{"text":t,"agent_id":agent[0]})); return r["response"]["speech"]["plain"]["speech"]
        await ha("POST","/services/switch/turn_off",{"entity_id":"switch.coffee_machine"}); S["tool"]=["HassTurnOn",{"name":"Coffee machine"}]; x=await talk("make me some coffee"); await asyncio.sleep(1); print("    tool answer:",[m for m in S["got"][-1]["messages"] if m["role"]=="tool"]); check("Your server uses Home Assistant's own tools through HomeLink", await st("switch.coffee_machine")=="on" and x=="The server did it.", x)
        S["mode"]="down"; await ha("POST","/services/light/turn_off",{"entity_id":"light.kitchen"}); t=time.time(); x=await talk("turn on the lights in the kitchen"); check("Server broken: the same question still works", await st("light.kitchen")=="on", f"{time.time()-t:.1f} s, {x}")
        x=await talk("why is the sky blue"); check("Server broken: the small AI answers", len(x)>0, x[:60]); await asyncio.sleep(2); m=await mod("assistant"); check("HomeLink says what is wrong", m["state"]=="warning" and "out of memory" in m["message"], m["message"])
        S["mode"]="ok"; c,d=await post("modules/assistant/test"); print("   ",[(q["name"],q["ok"],q["detail"]) for q in d.get("steps",d)] if isinstance(d,dict) else d)
        # 5 bad days
        pid=lambda: [l.split()[0] for l in sh("docker top hl -o pid,args").splitlines() if "llama-server" in l]; old=pid()
        sh("docker exec -u 0 hl sh -c 'kill -9 $(ps ax -o pid,args | grep [l]lama-server | sed \"s/^ *//\" | cut -d\" \" -f1)'"); await asyncio.sleep(12); check("The engine is started again after it died", pid() and pid()!=old, f"{old} -> {pid()}")
        c,d=await act("assistant","remove"); check("Removing it frees the disk", "gguf" not in sh("docker exec hl ls /data/ai"), d)
        c,d=await act("assistant","download"); await asyncio.sleep(3); m=await mod("assistant"); print("    download without internet:",m["details"].get("progress")); c,d=await post("modules/assistant/settings",{"enabled":False}); check("Turning it off stops everything", c==200 and "llama-server" not in sh("docker top hl"), d if c!=200 else "")
        log=sh("docker logs hl 2>&1"); check("No program errors in the log","Traceback" not in log, log[max(0,log.find("Traceback")-300):][:700] if "Traceback" in log else "")
    print(f"{sum(out)} of {len(out)} passed")
asyncio.run(main())
