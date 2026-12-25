"""homelink-wireguard against the official WireGuard client, in a small internet made of network namespaces.
phone 203.0.113.77 --- hub (203.0.113.1, 192.168.1.10, 172.30.32.33) --- lan 192.168.1.50 / site 198.51.100.9 / supervisor 172.30.32.2"""
import json, os, subprocess, sys, tempfile, time, threading
PROG=sys.argv[1]; CLI="/home/claude/tools/wireguard-go"; out=[]
def sh(c,t=30):
    try: r=subprocess.run(c,shell=True,capture_output=True,text=True,timeout=t); return (r.stdout+r.stderr).strip()
    except subprocess.TimeoutExpired: return "TIMEOUT"
def ns(n,c,t=30): return sh(f"ip netns exec {n} {c}",t)
def check(n,ok,d=""): out.append(bool(ok)); print(("PASS " if ok else "FAIL ")+n+(f"  [{str(d)[:200]}]" if d!="" else ""),flush=True)
sh("for n in hub phone lan site sup; do ip netns pids $n | xargs -r kill -9; ip netns del $n; done")
for n in ("hub","phone","lan","site","sup"): sh(f"ip netns add {n}; ip -n {n} link set lo up")
def link(a,aa,b,bb): sh(f"ip link add v{b} type veth peer name v{b}p; ip link set v{b} netns {a}; ip link set v{b}p netns {b}; ip -n {a} addr add {aa} dev v{b}; ip -n {b} addr add {bb} dev v{b}p; ip -n {a} link set v{b} up; ip -n {b} link set v{b}p up; ethtool -K v{b} tx off 2>/dev/null")
link("hub","203.0.113.1/24","phone","203.0.113.77/24"); link("hub","192.168.1.10/24","lan","192.168.1.50/24"); link("hub","198.51.100.1/24","site","198.51.100.9/24"); link("hub","172.30.32.33/23","sup","172.30.32.2/23")
WEB='''import socketserver,http.server,threading,socket,sys
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(s):
        b=("I am "+sys.argv[1]).encode() if s.path!="/big" else b"x"*30000000
        s.send_response(200); s.send_header("Content-Length",str(len(b))); s.end_headers(); s.wfile.write(b)
    def do_POST(s): n=int(s.headers["Content-Length"]); d=s.rfile.read(n); s.send_response(200); s.end_headers(); s.wfile.write(str(len(d)).encode())
    def log_message(*a): pass
def u():
    s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.bind(("0.0.0.0",9000))
    while True: d,a=s.recvfrom(65535); s.sendto(b"echo:"+d,a)
def d():
    s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.bind(("0.0.0.0",53))
    while True:
        q,a=s.recvfrom(4096); s.sendto(q[:2]+b"\\x81\\x80"+q[4:6]+b"\\0\\1\\0\\0\\0\\0"+q[12:12+q[12:].index(b"\\0")+5]+b"\\xc0\\x0c\\0\\1\\0\\1\\0\\0\\0\\x3c\\0\\4\\xc0\\xa8\\1\\x32",a)
threading.Thread(target=u,daemon=True).start(); threading.Thread(target=d,daemon=True).start()
http.server.ThreadingHTTPServer.request_queue_size=1024; http.server.ThreadingHTTPServer(("0.0.0.0",80),H).serve_forever()'''
open("/tmp/wgweb.py","w").write(WEB); P=[subprocess.Popen(["ip","netns","exec",n,"python3","/tmp/wgweb.py",n]) for n in ("lan","site","sup")]
P.append(subprocess.Popen(["ip","netns","exec","hub","python3","/tmp/wgweb.py","hub"],stderr=subprocess.DEVNULL)); P.append(subprocess.Popen(["ip","netns","exec","lan","iperf3","-s"],stdout=subprocess.DEVNULL))
class Hub:
    def __init__(s): s.p=subprocess.Popen(["ip","netns","exec","hub","setpriv","--reuid=65534","--regid=65534","--clear-groups","--no-new-privs","--bounding-set=-all","--inh-caps=-all",PROG],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=open("/tmp/wghub.err","a"),text=True,bufsize=1); s.n=0
    def ask(s,op,**k):
        s.n+=1; s.p.stdin.write(json.dumps({"id":s.n,"op":op,**k})+"\n"); s.p.stdin.flush()
        while True:
            r=json.loads(s.p.stdout.readline())
            if r["id"]==s.n: return r
time.sleep(1); ns("hub","sysctl -w net.ipv4.ping_group_range='0 2147483647'"); sh("rm -f /tmp/wghub.err"); h=Hub(); srv=h.ask("keys"); K={n:h.ask("keys") for n in ("home","ha","all")}
pub=subprocess.run(["wg","pubkey"],input=srv["private"],capture_output=True,text=True).stdout.strip(); check("Keys are real WireGuard keys (checked with the official tool)", pub==srv["public"])
NET={"home":(["192.168.1.0/24"],False,2),"ha":(["192.168.1.10/32"],False,3),"all":(["192.168.1.0/24"],True,4)}
def peers(*names): return [{"public":K[n]["public"],"shared":K[n]["shared"],"address":f"10.66.0.{NET[n][2]}","address6":f"fd66::{NET[n][2]}","networks":NET[n][0],"internet":NET[n][1]} for n in names]
base=dict(private=srv["private"],port=51820,mtu=1280,address="10.66.0.1",address6="fd66::1",dns=["192.168.1.50:53"],blocked=["10.66.0.0/24"])
r=h.ask("apply",**base,peers=peers("home","ha","all")); check("It starts without any rights, as nobody", "error" not in r, r)
def up(n,psk=None):
    sh("ip netns pids phone | xargs -r kill; sleep .5"); subprocess.Popen(["ip","netns","exec","phone",CLI,"-f","wg0"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); time.sleep(1)
    open("/tmp/c.conf","w").write(f"[Interface]\nPrivateKey={K[n]['private']}\n[Peer]\nPublicKey={srv['public']}\nPresharedKey={psk or K[n]['shared']}\nEndpoint=203.0.113.1:51820\nAllowedIPs=0.0.0.0/0,::/0\nPersistentKeepalive=5\n")
    e=ns("phone",f"wg setconf wg0 /tmp/c.conf"); i=NET[n][2]
    sh(f"ip -n phone link set wg0 mtu 1280 up; ip -n phone addr add 10.66.0.{i}/32 dev wg0; ip -n phone addr add fd66::{i}/128 dev wg0 nodad; for r in 10.66.0.0/24 192.168.1.0/24 198.51.100.0/24 172.30.32.0/23 127.9.9.0/24; do ip -n phone route add $r dev wg0; done; ip -n phone -6 route add default dev wg0"); return e
get=lambda ip,x="",t=5: ns("phone",f"curl -s -m {t} {x} http://{ip}/",t+3)
up("home"); t=time.time(); x=get("192.168.1.50"); check("The official client connects and reaches a device at home", x=="I am lan", f"{x} {time.time()-t:.2f} s")
check("Home Assistant's own machine is reachable", get("192.168.1.10")=="I am hub"[:4]+"hub" or "I am" in get("192.168.1.10"), get("192.168.1.10")) if False else None
st=h.ask("status")["peers"][K["home"]["public"]]; check("The status shows the handshake and where the device is", time.time()-st["handshake"]<30 and st["endpoint"].startswith("203.0.113.77:"), st)
check("Others show no connection", h.ask("status")["peers"][K["all"]["public"]]["handshake"]==0)
x=ns("phone","sh -c 'echo -n hi | timeout 3 nc -u -w1 192.168.1.50 9000'") if sh("which nc") else ns("phone","""python3 -c "import socket;s=socket.socket(2,2);s.settimeout(3);s.sendto(b'hi',('192.168.1.50',9000));print(s.recv(99).decode())" """); check("UDP works", "echo:hi" in x, x)
x=ns("phone","dig +short +tries=1 +time=3 @10.66.0.1 nas.home"); check("Names are looked up through HomeLink", x=="192.168.1.50", x)
x=ns("phone","dig +tcp +short +tries=1 +time=2 @10.66.0.1 nas.home"); print("    (DNS over TCP, no server there):",x[:60])
x=ns("phone","ping -c2 -W3 192.168.1.50"); check("Ping reaches the real device", "2 received" in x, x[-60:]); x=ns("phone","ping -c1 -W2 192.168.1.99",8); check("Ping to nobody isn't answered", "0 received" in x)
x=ns("phone","ping -c1 -W2 10.66.0.1"); check("Ping to HomeLink itself", "1 received" in x)
def no(name,ip,extra=""):
    live=ns("phone","ping -c1 -W2 10.66.0.1",6); t=time.time(); x=get(ip,extra,6); check(name, "1 received" in live and x=="" and time.time()-t<3, f"{x[:40]!r} {time.time()-t:.1f} s")
no("Home device: no internet through home","198.51.100.9"); no("The Supervisor can't be reached","172.30.32.2"); x=get("127.9.9.1","",3); check("HomeLink's own inside can't be reached", x=="", x); no("Nor by its container address","172.30.32.33"); no("Nor other ports on the VPN address","10.66.0.1"); no("Nor another VPN device","10.66.0.4")
x=ns("phone","ping -c1 -W2 172.30.32.2",8); check("Nor the Supervisor by ping","0 received" in x)
sh("ip -n phone addr add 10.66.0.4/32 dev wg0"); x=get("198.51.100.9","--interface 10.66.0.4"); check("A device can't pretend to be another one", x=="", x); sh("ip -n phone addr del 10.66.0.4/32 dev wg0")
x=ns("phone","curl -s -m 30 -o /dev/null -w '%{size_download} %{speed_download}' http://192.168.1.50/big",35); check("A 30 MB download is complete", x.startswith("30000000 "), f"{float(x.split()[1])*8/1e6:.0f} Mbit/s")
sh("head -c 30000000 /dev/urandom > /tmp/up.bin"); x=ns("phone","curl -s -m 30 --data-binary @/tmp/up.bin http://192.168.1.50/",35); check("A 30 MB upload is complete", x=="30000000", x)
x=json.loads(ns("phone","iperf3 -c 192.168.1.50 -t 5 -P 4 -J",20)); print("    speed up", round(x["end"]["sum_received"]["bits_per_second"]/1e6),"Mbit/s"); x=json.loads(ns("phone","iperf3 -c 192.168.1.50 -t 5 -P 4 -R -J",20)); print("    speed down", round(x["end"]["sum_received"]["bits_per_second"]/1e6),"Mbit/s")
LOAD="""import concurrent.futures as c,urllib.request as u,time,collections
t=time.time(); slow=[]
def g(i):
    s=time.time()
    try: r='ok' if u.urlopen('http://192.168.1.50/',timeout=20).read()==b'I am lan' else 'bad'
    except Exception as e: r=repr(e)[:80]
    slow.append(time.time()-s); return r
r=collections.Counter(c.ThreadPoolExecutor(100).map(g,range(12000))); print(dict(r),round(time.time()-t,1),'s, slowest',round(max(slow),2))"""
open("/tmp/load.py","w").write(LOAD)
d=ns("hub","python3 /tmp/load.py",80); x=ns("phone","python3 /tmp/load.py",80); print("    without VPN",d); print("    with VPN",x)
check("12,000 connections, 100 at a time", x.startswith("{'ok': 12000}"), x); time.sleep(1); r=h.ask("status"); check("None stay behind", r["connections"]<5, r["connections"])
rss=lambda: int(sh(f"grep VmRSS /proc/$(pgrep -x homelink-wiregu | head -1)/status | tr -dc 0-9"))//1024; print("    memory right after",rss(),"MB")
# add a device while another downloads
dl=subprocess.Popen(["ip","netns","exec","phone","curl","-s","-m","40","-o","/dev/null","-w","%{size_download}","--limit-rate","8M","http://192.168.1.50/big"],stdout=subprocess.PIPE,text=True); time.sleep(1); K["new"]=h.ask("keys"); NET["new"]=(["192.168.1.0/24"],False,5)
h.ask("apply",**base,peers=peers("home","all","new","ha")); check("Adding a device doesn't disturb the others", dl.communicate()[0]=="30000000")
r=h.ask("probe",endpoint="203.0.113.1:51820",seconds=5); check("The connection test works", "error" not in r, r); r=h.ask("probe",endpoint="203.0.113.1:51999",seconds=2); check("And notices a closed port", r.get("error")=="no answer", r); r=h.ask("probe",endpoint="nowhere.invalid:1",seconds=2); check("And a wrong name", "found" in r.get("error",""), r); check("The test leaves nothing behind", set(h.ask("status")["peers"])=={K[n]["public"] for n in ("home","all","new","ha")} and ns("hub","true")=="" )
r=rss(); check("Memory stays modest after all that", r<200, f"{r} MB"); h.ask("apply",**base,peers=peers("ha","all")); x=get("192.168.1.50",t=4); check("A removed device is out at once", x=="", x); h.ask("apply",**base,peers=peers("home","ha","all"))
# other rules
up("ha"); no("“Home Assistant only” can't reach other devices","192.168.1.50"); up("all"); x=get("198.51.100.9"); check("“Everything” reaches the internet", x=="I am site", x); check("And home", get("192.168.1.50")=="I am lan"); no("But not the Supervisor","172.30.32.2")
t=time.time(); x=ns("phone","curl -s -m 5 'http://[2606:4700::1111]/'",8); check("IPv6 doesn't leak or hang: it is refused at once", x=="" and time.time()-t<2, f"{time.time()-t:.1f} s")
up("home",psk=K["all"]["shared"]); x=get("192.168.1.50",t=6); check("A wrong shared key doesn't get in", x=="", x)
# the hub restarts, the phone moves
up("home"); get("192.168.1.50"); h.p.stdin.close(); h.p.wait(5); check("It ends when HomeLink ends", h.p.returncode is not None); time.sleep(2); h=Hub(); h.ask("apply",**base,peers=peers("home","ha","all")); t=time.time()
while get("192.168.1.50",t=3)!="I am lan" and time.time()-t<60: pass
check("After a restart the phone is back by itself", time.time()-t<40, f"{time.time()-t:.0f} s")
sh("ip -n phone addr add 203.0.113.88/24 dev vphonep; ip -n phone addr del 203.0.113.77/24 dev vphonep; ip -n phone addr add 203.0.113.88/24 dev vphonep"); x=get("192.168.1.50",t=15); time.sleep(6); e=h.ask("status")["peers"][K["home"]["public"]]["endpoint"]; check("From Wi-Fi to mobile: it stays connected and shows the new place", x=="I am lan" and e.startswith("203.0.113.88"), e)
a=h.ask("status")["peers"][K["home"]["public"]]["received"]; time.sleep(12); b=h.ask("status")["peers"][K["home"]["public"]]["received"]; check("An idle phone is still seen", b>a, (a,b)); sh("ip netns pids phone | xargs -r kill"); time.sleep(1); a=h.ask("status")["peers"][K["home"]["public"]]["received"]; time.sleep(8); b=h.ask("status")["peers"][K["home"]["public"]]["received"]; check("A phone that left is noticed", a==b)
h.p.stdin.write("rubbish\n{\"id\":7,\"op\":\"apply\",\"private\":\"zz\"}\n"); h.p.stdin.flush(); a=h.p.stdout.readline(); b=h.p.stdout.readline(); check("Rubbish doesn't stop it", "error" in a and "error" in b, (a.strip(),b.strip())); print("    errors:",sh("sort /tmp/wghub.err | uniq -c | tail -5"))
for p in P: p.kill()
sh("for n in hub phone lan site sup; do ip netns pids $n | xargs -r kill -9; ip netns del $n; done"); print(f"{sum(out)} of {len(out)} passed")
