"""homelink-turn against coturn's own client, a real browser and the real go2rtc.
phone 203.0.113.77 --- hub (203.0.113.1, 192.168.1.10, 172.30.32.33) --- nvr 192.168.1.50 / other 192.168.1.60 / supervisor 172.30.32.2. The phone has no route to home."""
import json, os, subprocess, sys, time, hmac, hashlib, base64, socket, struct
PROG=sys.argv[1]; out=[]
def sh(c,t=40):
    try: r=subprocess.run(c,shell=True,capture_output=True,text=True,timeout=t); return (r.stdout+r.stderr).strip()
    except subprocess.TimeoutExpired: return "TIMEOUT"
def ns(n,c,t=40): return sh(f"ip netns exec {n} {c}",t)
def check(n,ok,d=""): out.append(bool(ok)); print(("PASS " if ok else "FAIL ")+n+(f"  [{str(d)[:220]}]" if d!="" else ""),flush=True)
NS=("hub","phone","nvr","sup")
sh("for n in "+" ".join(NS)+"; do ip netns pids $n | xargs -r kill -9; ip netns del $n; done")
for n in NS: sh(f"ip netns add {n}; ip -n {n} link set lo up")
def link(aa,b,bb): sh(f"ip link add v{b} type veth peer name v{b}p; ip link set v{b} netns hub; ip link set v{b}p netns {b}; ip -n hub addr add {aa} dev v{b}; ip -n {b} addr add {bb} dev v{b}p; ip -n hub link set v{b} up; ip -n {b} link set v{b}p up")
link("172.30.32.33/23","sup","172.30.32.2/23"); link("203.0.113.1/24","phone","203.0.113.77/24"); link("192.168.1.10/24","nvr","192.168.1.50/24"); sh("ip -n nvr addr add 192.168.1.60/24 dev vnvrp")
os.makedirs("/tmp/tc",exist_ok=True); SRCV="ffmpeg:virtual?video=testsrc&size=640x360#video=h264#hardware=none"
open("/tmp/tc/nvr.yaml","w").write(f'api: {{listen: ":1984"}}\nrtsp: {{listen: ":8554"}}\nwebrtc: {{listen: ":8555", ice_servers: []}}\nstreams:\n  cam: "{SRCV}"\n')
open("/tmp/tc/ha.yaml","w").write(f'api: {{listen: "127.0.0.1:11984"}}\nrtsp: {{listen: "127.0.0.1:18554"}}\nwebrtc: {{listen: ":18555/tcp", ice_servers: []}}\nstreams:\n  cam: "{SRCV}"\n')
P=[subprocess.Popen(["ip","netns","exec",n,"/home/claude/tools/bin/go2rtc","-c",f"/tmp/tc/{f}.yaml"],stdout=open(f"/tmp/tc/{f}.log","w"),stderr=subprocess.STDOUT) for n,f in (("nvr","nvr"),("hub","ha"))]
open("/tmp/tc/web.py","w").write('''
import asyncio,aiohttp
from aiohttp import web
async def page(r): return web.Response(text="<video autoplay muted playsinline></video>",content_type="text/html")
async def offer(r):
    base={"nvr":"http://192.168.1.50:1984","ha":"http://127.0.0.1:11984"}[r.query["at"]]
    async with aiohttp.ClientSession() as s, s.post(base+"/api/webrtc?src=cam",data=await r.read(),headers={"Content-Type":"application/sdp"}) as a: return web.Response(text=await a.text())
a=web.Application(); a.router.add_get("/",page); a.router.add_post("/offer",offer); web.run_app(a,host="203.0.113.1",port=8080,print=None)''')
P.append(subprocess.Popen(["ip","netns","exec","hub","/home/claude/homelink/lab/lanv/bin/python","/tmp/tc/web.py"],stderr=open("/tmp/tc/web.log","w")))
P+= [subprocess.Popen(["ip","netns","exec",n,"turnutils_peer","-L",a,"-p","3480"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL) for n,a in (("nvr","192.168.1.50"),("nvr","192.168.1.60"),("sup","172.30.32.2"),("hub","172.30.32.33"),("hub","192.168.1.10"))]
SEC="lab-turn-secret-0123456789"
class Prog:
    def __init__(s): s.p=subprocess.Popen(["ip","netns","exec","hub","setpriv","--reuid=65534","--regid=65534","--clear-groups","--no-new-privs","--bounding-set=-all","--inh-caps=-all",PROG],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=open("/tmp/tc/turn.err","a"),text=True,bufsize=1); s.n=0
    def ask(s,op,**k):
        s.n+=1; s.p.stdin.write(json.dumps({"id":s.n,"op":op,**k})+"\n"); s.p.stdin.flush(); return json.loads(s.p.stdout.readline())
t=Prog(); r=t.ask("apply",port=3478,secret=SEC,users={"homeassistant":"fixed-pass-1"},peers=["192.168.1.50","172.30.32.2","172.30.32.33","127.0.0.1"]); check("It starts without any rights","error" not in r,r); time.sleep(3)
def cred(sec=SEC,left=600): u=f"{int(time.time())+left}:sam"; return u,base64.b64encode(hmac.new(sec.encode(),u.encode(),hashlib.sha1).digest()).decode()
def uc(user,pw,peer="192.168.1.50",x="",n=20,l=900,m=1,t=25): return ns("phone",f"turnutils_uclient -u '{user}' -w '{pw}' -e {peer} -r 3480 -n {n} -l {l} -m {m} -c {x} 203.0.113.1",t)
lost=lambda o: next((l.split("(")[1].split("%")[0] for l in o.splitlines() if "Total lost packets" in l),"none")
o=uc(*cred()); check("coturn's own client: UDP, nothing lost", float(lost(o) if lost(o)!="none" else 100)==0, lost(o)); o=uc(*cred(),x="-t"); check("The same over TCP", lost(o).startswith("0"), lost(o)); o=uc("homeassistant","fixed-pass-1"); check("Home Assistant's fixed password works", lost(o).startswith("0"), lost(o))
bad=lambda o: "none"==lost(o) or float(lost(o))==100
check("Wrong password: no", bad(uc(cred()[0],"wrong",t=15))); check("Password from another secret: no", bad(uc(*cred("other"),t=15))); check("Expired password: no", bad(uc(*cred(left=-5),t=15))); check("A password that claims to last a year: no", bad(uc(*cred(left=31536000),t=15))); check("Unknown user: no", bad(uc("root","x",t=15))); check("Empty password: no", bad(uc("homeassistant","",t=15)))
check("Another device at home: no", bad(uc(*cred(),peer="192.168.1.60",t=15))); check("The Supervisor: no, even when it is asked to allow it", bad(uc(*cred(),peer="172.30.32.2",t=15))); check("This container itself: no", bad(uc(*cred(),peer="172.30.32.33",t=15)) and bad(uc(*cred(),peer="127.0.0.1",t=15)))
o=uc(*cred(),x="-T",t=15); check("TCP to a camera server: no, only video", bad(o))
t.ask("apply",port=3478,secret=SEC,peers=["192.168.1.60"]); check("The list can change while it runs", not bad(uc(*cred(),peer="192.168.1.60")) and bad(uc(*cred(),t=15))); t.ask("apply",port=3478,secret=SEC,peers=["192.168.1.50","192.168.1.10"])
o=uc(*cred(),m=60,n=100,l=1100,x="-z 10",t=60); check("60 streams at once, nothing lost", lost(o) in("0.000000","0"), lost(o)); 
# the browser
from playwright.sync_api import sync_playwright
open("/tmp/tc/chrome","w").write('#!/bin/sh\nexec ip netns exec phone /opt/pw-browsers/chromium-1243/chrome-linux64/chrome "$@"\n'); os.chmod("/tmp/tc/chrome",0o755)
JS='''async ([at,ice,policy])=>{const pc=new RTCPeerConnection({iceServers:ice,iceTransportPolicy:policy}); window.pc=pc; pc.addTransceiver("video",{direction:"recvonly"}); const v=document.querySelector("video"); pc.ontrack=e=>{v.srcObject=new MediaStream([e.track])};
 await pc.setLocalDescription(await pc.createOffer()); await new Promise(d=>{pc.onicegatheringstatechange=()=>pc.iceGatheringState==="complete"&&d(); setTimeout(d,4000)});
 const a=await (await fetch("/offer?at="+at,{method:"POST",body:pc.localDescription.sdp})).text(); await pc.setRemoteDescription({type:"answer",sdp:a});
 const t0=performance.now(); while(performance.now()-t0<12000){ if(v.videoWidth>0&&v.currentTime>0.5){const s=[...(await pc.getStats()).values()]; const p=s.find(x=>x.type==="candidate-pair"&&x.nominated&&x.state==="succeeded"); const l=s.find(x=>x.id===p?.localCandidateId), r=s.find(x=>x.id===p?.remoteCandidateId); return {ok:true,ms:Math.round(performance.now()-t0),local:l?.candidateType,proto:l?.relayProtocol,remote:r?.address+":"+r?.port,size:v.videoWidth}} await new Promise(r=>setTimeout(r,100)); } return {ok:false,state:pc.connectionState,answer:a.slice(0,300)} }'''
with sync_playwright() as p:
    b=p.chromium.launch(executable_path="/tmp/tc/chrome",args=["--no-sandbox","--no-proxy-server"]); 
    def watch(at,urls,u=None,policy="all"):
        pg=b.new_page(); pg.goto("http://203.0.113.1:8080/"); us,pw=u or cred(); r=pg.evaluate(JS,[at,[{"urls":urls,"username":us,"credential":pw}] if urls else [],policy]); return r,pg
    r,g=watch("nvr",None); check("Without TURN there is no picture (so the test means something)", not r["ok"], r.get("state")); g.close()
    U,T="turn:203.0.113.1:3478?transport=udp","turn:203.0.113.1:3478?transport=tcp"
    r,g=watch("nvr",[U,T]); check("With TURN: live video from the camera server", r["ok"] and r["proto"]=="udp" and r["remote"]=="192.168.1.50:8555", r); s=t.ask("status"); check("The status counts it", s["open"]>=1 and s["last"]=="203.0.113.77" and s["bytes"]>0, s); g.close()
    r,g=watch("nvr",[T]); check("On a network that blocks UDP: over TCP", r["ok"] and r["proto"]=="tcp", r); g.close()
    r,g=watch("ha",[U],("homeassistant","fixed-pass-1"),"relay"); check("Home Assistant's own go2rtc settings (:18555/tcp) work too", r["ok"], r)
    time.sleep(6); f=g.evaluate("document.querySelector('video').getVideoPlaybackQuality().totalVideoFrames"); time.sleep(2); f2=g.evaluate("document.querySelector('video').getVideoPlaybackQuality().totalVideoFrames"); check("The picture keeps running", f2>f, (f,f2)); g.evaluate("pc.close()"); g.close(); time.sleep(1); n0=t.ask("status")["users"].get("homeassistant",0); check("A closed page gives its place back", n0<=1, n0)
    b.close()
# strangers
FL='''import socket,struct,os,time
s=socket.socket(2,2); s.bind(("203.0.113.78",0)); s.settimeout(.02); n=0
t=time.time()
for i in range(5000):
    s.sendto(struct.pack("!HHI",3,8,0x2112A442)+os.urandom(12)+b"\\0\\x19\\0\\4\\x11\\0\\0\\0",("203.0.113.1",3478))
    if i%50==0:
        try:
            while True: s.recvfrom(2000); n+=1
        except OSError: pass
print(n)'''
open("/tmp/tc/fl.py","w").write(FL); sh("ip -n phone addr add 203.0.113.78/24 dev vphonep"); x=ns("phone","python3 /tmp/tc/fl.py"); s=t.ask("status"); check("A flood of 5,000 questions gets few answers", int(x)<400 and s["refused"]>4000, (x,s["refused"])); time.sleep(4); check("And afterwards it works again", not bad(uc(*cred())))
HO='''import socket,time
c=[]
for i in range(150):
    try: c.append(socket.create_connection(("203.0.113.1",3478),2))
    except OSError: break
time.sleep(17); d=0
for s in c:
    s.settimeout(.1)
    try: d+= s.recv(1)==b""
    except ConnectionError: d+=1
    except OSError: pass
print(len(c),d)'''
open("/tmp/tc/ho.py","w").write(HO); x=ns("phone","python3 /tmp/tc/ho.py"); a,d=map(int,x.split()); check("Connections that never sign in are closed", a==d, x)
import random
random.seed(1); G='''import socket,os,random
s=socket.socket(2,2)
for i in range(3000): s.sendto(os.urandom(random.randint(0,1500)),("203.0.113.1",3478))
for i in range(60):
    c=socket.create_connection(("203.0.113.1",3478)); c.sendall(os.urandom(3000)); c.close()'''
open("/tmp/tc/g.py","w").write(G); ns("phone","python3 /tmp/tc/g.py"); time.sleep(5); check("Rubbish doesn't stop it", t.p.poll() is None and not bad(uc(*cred())))
rss=int(sh("grep VmRSS /proc/$(pgrep -x homelink-turn-a | head -1)/status | tr -dc 0-9") or 0)//1024; check("Memory stays modest", 0<rss<150, f"{rss} MB"); t.p.stdin.close(); t.p.wait(5); check("It ends when HomeLink ends", True); print("    errors:",sh("sort /tmp/tc/turn.err | uniq -c | tail -4"))
for x in P: x.kill()
sh("for n in "+" ".join(NS)+"; do ip netns pids $n | xargs -r kill -9; ip netns del $n; done"); print(f"{sum(out)} of {len(out)} passed")
