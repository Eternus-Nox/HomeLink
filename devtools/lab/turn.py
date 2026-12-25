"""The TURN server as a person uses it: HomeLink's page on a phone with mobile internet only, the real container, real go2rtc on another home network, a real Home Assistant."""
import json, os, re, subprocess, time, urllib.request as u
from playwright.sync_api import sync_playwright
LOCAL="http://127.0.0.1:19001/api/hassio_ingress/abc/"; out=[]
def sh(c,t=60):
    try: return subprocess.run(c,shell=True,capture_output=True,text=True,timeout=t).stdout.strip()
    except subprocess.TimeoutExpired: return "TIMEOUT"
def check(n,ok,d=""): out.append(bool(ok)); print(("PASS " if ok else "FAIL ")+n+(f"  [{str(d)[:260]}]" if d!="" else ""),flush=True)
def ns(n,h,a): sh(f"ip netns pids {n} | xargs -r kill -9; ip netns del {n}; ip link del w{n}; sleep .3; ip netns add {n}; ip link add w{n} type veth peer name e0 netns {n}; ip addr add {h}/24 dev w{n}; ip link set w{n} up; ip -n {n} link set lo up; ip -n {n} addr add {a}/24 dev e0; ip -n {n} link set e0 up")
ns("mob","203.0.113.1","203.0.113.77"); ns("nvr","192.168.88.1","192.168.88.50"); os.makedirs("/tmp/tc",exist_ok=True)
open("/tmp/tc/n.yaml","w").write('api: {listen: ":1984"}\nrtsp: {listen: ":8554"}\nwebrtc: {listen: ":8555", ice_servers: []}\nstreams:\n  front_yard: "ffmpeg:virtual?video=testsrc&size=640x360#video=h264#hardware=none"\n')
P=[subprocess.Popen(["ip","netns","exec","nvr","/home/claude/tools/bin/go2rtc","-c","/tmp/tc/n.yaml"],stdout=open("/tmp/tc/n.log","w"),stderr=subprocess.STDOUT)]
open("/tmp/tc/px.py","w").write('''
import aiohttp
from aiohttp import web
async def go(r):
    async with aiohttp.ClientSession() as s, s.request(r.method,"http://127.0.0.1:19001"+r.raw_path,data=await r.read(),headers={k:v for k,v in r.headers.items() if k.lower() not in("host","content-length")}) as a: return web.Response(body=await a.read(),status=a.status,headers={k:v for k,v in a.headers.items() if k.lower() not in("content-length","transfer-encoding","content-encoding","connection")})
a=web.Application(); a.router.add_route("*","/{p:.*}",go); web.run_app(a,host="203.0.113.1",port=8081,print=None)''')
P.append(subprocess.Popen(["lanv/bin/python","/tmp/tc/px.py"],stderr=open("/tmp/tc/px.log","w")))
g=lambda p: json.load(u.urlopen(LOCAL+"api/"+p))
def ov():
    for _ in range(120):
        try: return g("overview")
        except Exception: time.sleep(.5)
C=[ov()["csrf"]]
def post(p,b=None):
    try: return json.load(u.urlopen(u.Request(LOCAL+"api/"+p,json.dumps(b or {}).encode(),{"Content-Type":"application/json","X-HomeLink-CSRF":C[0]})))
    except u.HTTPError as e: return json.load(e)
def act(m,x,p=None): d=post(f"modules/{m}/actions/{x}",{"params":p or {}}); return post(f"modules/{m}/actions/{x}",{"params":p or {},"confirm":d["confirm"]}) if "confirm" in d else d
post("modules/cameras/settings",{"values":{"go2rtc":"http://192.168.88.50:1984","streams":["all"],"stun":""},"enabled":True})
open("/tmp/tc/chrome","w").write('#!/bin/sh\nexec ip netns exec mob /opt/pw-browsers/chromium-1243/chrome-linux64/chrome "$@"\n'); os.chmod("/tmp/tc/chrome",0o755)
AWAY="http://203.0.113.1:8081/api/hassio_ingress/abc/"
with sync_playwright() as p:
    b=p.chromium.launch(executable_path="/tmp/tc/chrome",args=["--no-sandbox","--no-proxy-server"]); errs=[]
    pg=b.new_context(viewport={"width":390,"height":844},device_scale_factor=2,color_scheme="dark",is_mobile=True,has_touch=True).new_page(); pg.on("pageerror",lambda e: errs.append(str(e)))
    def watch(sec=14):
        pg.goto(AWAY+"#cameras"); pg.reload(); pg.get_by_role("button",name="Watch: front_yard").click(timeout=20000); t=time.time()
        try: pg.wait_for_function("()=>{const v=document.querySelector('dialog video'); return v&&v.videoWidth>0&&v.currentTime>0.3}",timeout=sec*1000); return round(time.time()-t,1)
        except Exception: return None
    x=watch(9); check("Before: on mobile internet the camera stays black", x is None, pg.locator("dialog [role=status]").inner_text()); pg.keyboard.press("Escape")
    c=pg.locator("[data-card=turn]"); check("There is a TURN server card under Cameras", c.count()==1); c.get_by_role("switch").click(); pg.wait_for_function("()=>document.querySelector('[data-card=turn]').innerText.includes('public address under Settings')",timeout=9000)
    c.get_by_label("Your public address").fill("203.0.113.1"); c.get_by_role("button",name="Save").click(); pg.wait_for_function("()=>document.querySelector('[data-card=turn]').innerText.includes('Press “Open port” once')",timeout=15000)
    c.get_by_role("button",name="Open port").click(); pg.wait_for_selector("dialog[open]"); check("Open port explains itself", "UDP and TCP" in pg.inner_text("dialog"), pg.inner_text("dialog p")[:120]); pg.locator("dialog .btn.main").click(); time.sleep(6); C[0]=ov()["csrf"]; pg.reload(); pg.wait_for_function("()=>document.querySelector('[data-state=turn]')?.innerText.includes('Ready')",timeout=60000)
    check("HomeLink restarted itself with both ports open", "3478/udp" in sh("docker port hl") and "3478/tcp" in sh("docker port hl"), sh("docker port hl").replace("\n","; ")); pg.locator("[data-card=turn]").scroll_into_view_if_needed(); pg.evaluate("document.querySelector('[data-card=turn]').scrollIntoView()"); pg.evaluate("scrollBy(0,-110)"); time.sleep(1); pg.screenshot(path="t1.png")
    x=watch(); check("After: live camera on the same mobile internet, by itself", x is not None, x); time.sleep(5); pg.screenshot(path="t2.png"); d=g("modules/turn/details"); check("The card shows the connection", "connection" in d["message"] or any("Video passed on"==f[0] and f[1]!="0 B" for f in d["details"]["facts"]), (d["message"],d["details"]["facts"])); a=pg.evaluate("document.querySelector('dialog video').currentTime"); time.sleep(3); check("It keeps playing", pg.evaluate("document.querySelector('dialog video').currentTime")>a+2)
    pg.keyboard.press("Escape"); time.sleep(1)
    sh("iptables -I DOCKER-USER -p udp --dport 3478 -j DROP"); x=watch(18); check("Also where UDP is blocked", x is not None, (x, sh("iptables -L DOCKER-USER -vn | grep 3478"))); pg.keyboard.press("Escape"); sh("iptables -D DOCKER-USER -p udp --dport 3478 -j DROP")
    steps=post("modules/turn/test")["steps"]; st={q["name"]:q["ok"] for q in steps}; check("Test connects like a real device and tries a wrong password", st.get("At home") and st.get("Strangers"), [(q["name"],q["ok"],q["detail"][:60]) for q in steps])
    top=sh("docker top hl -o pid,user,args"); check("The program runs without root and shows no password", any("homelink-turn" in l and l.split()[1]!="root" and len(l.split())==3 for l in top.splitlines()))
    # Home Assistant
    f=dict((k,v) for k,v in g("modules/turn/details")["details"]["facts"]); check("It knows that Home Assistant doesn't use it yet", f["Home Assistant's dashboards"]=="Don't use it yet"); text=act("turn","ha")["text"]; conf=open("ha/configuration.yaml").read(); open("ha/configuration.yaml","w").write(conf+"\n"+text+"\n")
    try:
        r=sh("/home/claude/hatest/bin/hass --script check_config -c ha 2>&1 | tail -3"); sh("pkill -f bin/hass"); time.sleep(3); subprocess.Popen("setsid nohup bash runha.sh > /tmp/ha.out 2>&1 < /dev/null &",shell=True)
        for _ in range(90):
            if sh("curl -s -m 2 -o /dev/null -w '%{http_code}' http://127.0.0.1:8123/manifest.json")=="200": break
            time.sleep(1)
        ok=None
        for _ in range(50):
            time.sleep(3); f=dict((k,v) for k,v in g("modules/turn/details")["details"].get("facts",[]))
            if f.get("Home Assistant's dashboards")=="Use it": ok=True; break
        check("The lines work in a real Home Assistant, and HomeLink sees it", ok, (f.get("Home Assistant's dashboards"), r[-150:]))
    finally: open("ha/configuration.yaml","w").write(conf)
    log=sh("docker logs hl 2>&1"); sec=json.load(open("hldata/secrets.json"))["turn"]; check("No password in the log","Traceback" not in log and not any(v in log for v in sec.values()))
    pw=re.search('credential: "(.+)"',text)[1]; cl=lambda: "1" if "reserved" in sh(f"cd ../HomeLink/homelink; ip netns exec mob {os.getcwd()}/lanv/bin/python -c \"import asyncio; from hl import stun; from hl.net import Guard; print(asyncio.run(stun.probe(Guard(['203.0.113.0/24']),'turn:203.0.113.1:3478','local','homeassistant','{pw}')))\" 2>&1") else "0"; check("The fixed password lets a client in", cl()=="1"); act("turn","password"); check("New password: the old one is out", cl()=="0")
    act("turn","close_port"); time.sleep(6); C[0]=ov()["csrf"]; check("Close port closes both", "3478" not in sh("docker port hl")); check("No errors in the page", not errs, errs[:2]); b.close()
for x in P: x.kill()
sh("for n in mob nvr; do ip netns pids $n | xargs -r kill -9; ip netns del $n; ip link del w$n; done"); print(f"{sum(out)} of {len(out)} passed")
