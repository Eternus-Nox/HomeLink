import json, subprocess, time, urllib.request as u
U="http://127.0.0.1:19001/api/hassio_ingress/abc/api/"
def sh(c): return subprocess.run(c,shell=True,capture_output=True,text=True).stdout.strip()
def get(p): return json.load(u.urlopen(U+p))
def run(img):
    sh("docker rm -f hl"); sh(f"docker run -d --name hl --network hassio --ip 172.30.33.5 --add-host supervisor:172.30.32.2 -e SUPERVISOR_TOKEN=lab-supervisor-token -v /tmp/upg:/data {img}")
    for _ in range(40):
        try: return get("overview")
        except Exception: time.sleep(.5)
sh("rm -rf /tmp/upg; mkdir /tmp/upg"); o=run("homelink:0.6.0"); C=o["csrf"]
def post(p,b): return json.load(u.urlopen(u.Request(U+p,json.dumps(b).encode(),{"Content-Type":"application/json","X-HomeLink-CSRF":C})))
post("modules/backups/settings",{"values":{"schedule":True,"time":"04:10","keep":5},"secrets":{"password":"lab backup pass"},"enabled":True})
post("modules/voice/settings",{"values":{"stt_main":"tcp://192.168.77.1:10300","tts_main":"tcp://192.168.77.1:10200","timeout":12},"enabled":True})
post("modules/vpn/settings",{"values":{"use":"wireguard"} if get("overview")["version"]<"0.10" and "0.9" in get("overview")["version"] else {},"enabled":True}); post("modules/webhooks/settings",{"enabled":True}); h=post("modules/webhooks/actions/add",{"params":{"name":"Old","auth":"bearer"}})
post("modules/wireguard/settings",{"values":{"host":"203.0.113.1"},"enabled":True}); time.sleep(2)
c=u.Request  # wgdev: devices made by the old version keep their keys
dev=post("modules/wireguard/actions/add",{"params":{"name":"Phone","access":"home"}}); key=lambda: json.load(open("/tmp/upg/state/wireguard.json")); k0=key()
time.sleep(1); a=get("overview"); f=lambda m:{x["key"]:(x["value"],x.get("saved")) for x in get("modules/"+m)["fields"]}; before={m:f(m) for m in("backups","voice","vpn","webhooks")}
ver=lambda o:next(m["message"] for m in o["modules"] if m["id"]=="administration"); print(ver(a))
b=run("homelink:lab"); time.sleep(4); b=get("overview"); print(ver(b)); after={m:f(m) for m in before}
k1=key(); print("WireGuard devices and keys kept", k0["public"]==k1["public"] and k0["devices"]==k1["devices"], [d["name"] for d in k1["devices"]]); print("same settings", before==after, {k:(before[k],after[k]) for k in before if before[k]!=after[k]}); print("same modules on", {m["id"]:m["on"] for m in a["modules"]}, {m["id"]:m["on"] for m in b["modules"]})
r=u.urlopen(u.Request("http://172.30.33.5:8098/hook/"+h["link"].rsplit("/",1)[1],b"{}",{"Authorization":"Bearer "+h["secret"]})); print("old webhook link works", r.status)
print([ (m["name"],m["state"],m["message"]) for m in b["modules"] if m["on"]]); print(get("modules/backups/details")["details"]["facts"]); print("errors in log:", "Traceback" in sh("docker logs hl 2>&1"))
