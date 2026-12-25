"""WireGuard as a person uses it: the page's own requests, the real container, a real Home Assistant, and the official client on a “mobile” network."""
import asyncio, json, re, subprocess, time, aiohttp
U="http://127.0.0.1:19001/api/hassio_ingress/abc/api/"; CLI="/home/claude/tools/wireguard-go"; out=[]
def sh(c,t=60): return subprocess.run(c,shell=True,capture_output=True,text=True,timeout=t).stdout.strip()
def check(n,ok,d=""): out.append(bool(ok)); print(("PASS " if ok else "FAIL ")+n+(f"  [{str(d)[:230]}]" if d!="" else ""),flush=True)
def phone(n,addr,i):
    sh(f"ip netns pids {n} | xargs -r kill -9; ip netns del {n}; ip link del w{n}; sleep .3; ip netns add {n}; ip link add w{n} type veth peer name e0 netns {n}; ip addr add {addr}.1/24 dev w{n}; ip link set w{n} up; ip -n {n} link set lo up; ip -n {n} addr add {addr}.77/24 dev e0; ip -n {n} link set e0 up")
def connect(n,text):
    a=re.search("Address = ([^\n]+)",text)[1].split(", "); nets=re.search("AllowedIPs = ([^\n]+)",text)[1].split(", ")
    conf="\n".join(l for l in text.splitlines() if not re.match("Address|DNS|MTU",l)); open(f"/tmp/{n}.conf","w").write(conf)
    sh(f"ip netns pids {n} | xargs -r kill; sleep .5"); subprocess.Popen(["ip","netns","exec",n,CLI,"-f","wg"+n],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); time.sleep(1)
    e=sh(f"ip netns exec {n} wg setconf wg{n} /tmp/{n}.conf 2>&1; ip -n {n} link set wg{n} mtu 1280 up; ip -n {n} addr add {a[0]} dev wg{n}"); 
    for r in nets:
        if ":" not in r: sh(f"ip -n {n} route add {'default' if r=='0.0.0.0/0' else r} dev wg{n}")
    return e
async def main():
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=100)) as s:
        async def ov():
            for _ in range(120):
                try: return await (await s.get(U+"overview")).json(content_type=None)
                except Exception: await asyncio.sleep(.5)
        csrf=(await ov())["csrf"]
        async def post(p,b=None):
            async with s.post(U+p,json=b or {},headers={"X-HomeLink-CSRF":csrf}) as r: return r.status,await r.json()
        async def mod(): return {**await (await s.get(U+"modules/wireguard")).json(),**await (await s.get(U+"modules/wireguard/details")).json()}
        async def act(x,p=None):
            c,d=await post(f"modules/wireguard/actions/{x}",{"params":p or {}})
            return (c,d) if "confirm" not in d else await post(f"modules/wireguard/actions/{x}",{"params":p or {},"confirm":d["confirm"]})
        async def row(name): return next(r for r in (await mod())["details"]["tables"][0]["rows"] if r["cells"][0]==name)
        async def wait(name,dot,sec):
            t=time.time()
            while time.time()-t<sec:
                if (r:=(await row(name)))["cells"][1]["dot"]==dot: return time.time()-t,r["cells"]
                await asyncio.sleep(1)
            return None,(await row(name))["cells"]
        sh("curl -s http://172.30.32.2/lab/state")
        c,d=await post("modules/wireguard/settings",{"values":{"host":"203.0.113.1","port":51820},"enabled":True}); await asyncio.sleep(3); m=await mod(); check("Turned on, it asks for the port", m["state"]=="needs_setup" and "Open port" in m["message"], m["message"])
        t=time.time(); c,d=await act("open_port"); check("Open port", c==200, d); await asyncio.sleep(4); csrf=(await ov())["csrf"]; await asyncio.sleep(3); m=await mod(); check("HomeLink restarted itself with the port open", m["state"]=="ok" and "51820" in sh("docker port hl"), f"{time.time()-t:.0f} s, {m['message']}, {sh('docker port hl')}")
        lab=json.loads(sh("curl -s http://172.30.32.2/lab/state")); check("Other ports stayed as they were, nothing was refused", lab["ports"]["8098/tcp"]==8098 and not [l for l in lab["log"] if "DENIED" in l], lab["log"])
        top=sh("docker top hl -o pid,user,args"); check("The WireGuard program runs without root and shows no key", any("homelink-wireguard" in l and l.split()[1]!="root" and len(l.split())==3 for l in top.splitlines()), [l for l in top.splitlines() if "wireg" in l]); caps=sh("docker exec hl sh -c 'for p in /proc/[0-9]*; do grep -q wireguard $p/comm 2>/dev/null; grep -H CapEff $p/status; done' | sort -u -k2"); check("And without any special right", "0000000000000000" in caps)
        c,phone1=await act("add",{"name":"Sam's phone","access":"ha"}); c2,lap=await act("add",{"name":"Laptop","access":"all"}); check("Two devices added, each with a QR code and a profile", c==c2==200 and len(phone1["qr"])>40 and phone1["file"]["name"].endswith(".conf"), phone1["file"]["name"])
        phone("mob","203.0.113",1); phone("caf","198.51.100",2)
        lap["file"]["text"]=lap["file"]["text"].replace("203.0.113.1:","198.51.100.1:"); e=connect("mob",phone1["file"]["text"]); check("The official tool accepts the profile", e=="", e)
        ha=sh("ip netns exec mob curl -s -m 8 -o /dev/null -w '%{http_code}' http://192.168.77.1:8123/manifest.json"); check("From “mobile”, Home Assistant opens", ha=="200", ha)
        w=sh("""ip netns exec mob /home/claude/homelink/lab/lanv/bin/python -c "
import asyncio,aiohttp
async def f():
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect('ws://192.168.77.1:8123/api/websocket') as w: print((await w.receive_json())['type'])
asyncio.run(f())" 2>&1 | tail -1"""); check("With its live connection, as the phone app uses it", w=="auth_required", w)
        t,cells=await wait("Sam's phone","ok",20); check("The dot turns green", t is not None, (t,cells)); check("The other one is red", (await row("Laptop"))["cells"][1]=={"dot":"error","text":"Not connected"}); print("    overview says:",next(m["message"] for m in (await ov())["modules"] if m["id"]=="wireguard"))
        g=lambda n,u: sh(f"ip netns exec {n} curl -s -m 5 -o /dev/null -w '%{{http_code}}' {u}")
        check("The Supervisor can't be reached", g("mob","--interface wgmob http://172.30.32.2/supervisor/ping")=="000"); sh("ip -n mob route add 172.30.32.0/23 dev wgmob"); check("Not even with a route to it", g("mob","http://172.30.32.2/supervisor/ping")=="000" and g("mob","http://172.30.33.5:8099/")=="000" and g("mob","http://172.30.32.1:8123/")=="000")
        connect("caf",lap["file"]["text"]); check("“Everything” reaches Home Assistant too", g("caf","http://192.168.77.1:8123/manifest.json")=="200"); check("And another device at home", g("caf","http://192.168.77.1:8123/manifest.json")=="200"); check("But not the Supervisor", g("caf","http://172.30.32.2/supervisor/ping")=="000" and g("caf","http://172.30.33.5:8099/")=="000"); t,cells=await wait("Laptop","ok",20); check("Both are green", t is not None and "2 of 2" in (await ov())["modules"][2]["message"], (await ov())["modules"][2])
        x=sh("ip netns exec caf dig +short +tries=1 +time=4 @10.66.0.1 supervisor"); print("    names through the VPN answer:",x[:60])
        steps=(await post("modules/wireguard/test"))[1]["steps"]; check("Test connects like a real device", any(q["name"]=="At home" and q["ok"] for q in steps), [(q["name"],q["ok"],q["detail"]) for q in steps])
        sh("ip netns pids mob | xargs -r kill"); t0=time.time(); t,cells=await wait("Sam's phone","error",120); check("The phone leaves: red within a minute and a half", t is not None and time.time()-t0<95, (t and round(t),cells))
        connect("mob",phone1["file"]["text"]); g("mob","http://192.168.77.1:8123/manifest.json"); t,_=await wait("Sam's phone","ok",20); check("It comes back: green again", t is not None, t)
        sh("docker kill hl; docker start hl"); csrf=(await ov())["csrf"]; t0=time.time()
        while g("mob","http://192.168.77.1:8123/manifest.json")!="200" or g("caf","http://192.168.77.1:8123/manifest.json")!="200" and time.time()-t0<60: pass
        check("After a power cut both are back at once, without doing anything", time.time()-t0<9, f"{time.time()-t0:.0f} s")
        c,new=await act("profile",{"id":(await row("Sam's phone"))["actions"][0]["params"]["id"]}); check("New profile: the old one stops at once", g("mob","http://192.168.77.1:8123/manifest.json")=="000"); connect("mob",new["file"]["text"]); check("And the new one works", g("mob","http://192.168.77.1:8123/manifest.json")=="200")
        c,d=await act("remove",{"id":(await row("Sam's phone"))["actions"][0]["params"]["id"]}); check("Removed means out", g("mob","http://192.168.77.1:8123/manifest.json")=="000" and g("caf","http://192.168.77.1:8123/manifest.json")=="200", d)
        c,d=await act("close_port"); await asyncio.sleep(5); csrf=(await ov())["csrf"]; check("Close port closes it", sh("docker port hl")=="" and g("caf","http://192.168.77.1:8123/manifest.json")=="000")
        log=sh("docker logs hl 2>&1"); files=sh("cat hldata/*.json hldata/state/*.json hldata/history/*.json"); priv=[re.search("PrivateKey = (.+)",p["file"]["text"])[1] for p in (phone1,lap,new)]; psk=[re.search("PresharedKey = (.+)",p["file"]["text"])[1] for p in (phone1,lap,new)]
        check("No key in the log, and no private key of a device anywhere", not any(k in log for k in priv+psk) and not any(k in files for k in priv)); check("No program errors","Traceback" not in log, log[-300:] if "Traceback" in log else "")
        await post("modules/wireguard/settings",{"enabled":False})
    sh("for n in mob caf; do ip netns pids $n | xargs -r kill -9; ip netns del $n; ip link del w$n; done"); print(f"{sum(out)} of {len(out)} passed")
asyncio.run(main())
