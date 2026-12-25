import json, subprocess, time, urllib.request as u, os
U="http://127.0.0.1:19001/api/hassio_ingress/abc/api/"; out=[]
def sh(c): return subprocess.run(c,shell=True,capture_output=True,text=True).stdout.strip()
def get(p): return json.load(u.urlopen(U+p+("/details" if p.startswith("modules/") else "")))
def check(n,ok,d=""): out.append(bool(ok)); print(("PASS " if ok else "FAIL ")+n+(f" [{d}]" if d!="" else ""))
def wait():
    for _ in range(40):
        try: return get("overview")
        except Exception: time.sleep(.5)
a={m["id"]:m["on"] for m in get("overview")["modules"]}; hooks=json.dumps(get("modules/webhooks")["details"]["tables"][0]["rows"])[:200]
check("Runs without root", "homelink" in sh("docker exec hl ps -eo user,args | grep hl.main | head -1"), sh("docker exec hl ps -eo user,args | grep -v ps | tail -n +2 | awk '{print $1,$2,$3,$4}' | sort -u | tr '\\n' ';'"))
check("No extra Linux privileges", sh("docker exec hl grep CapEff /proc/1/status").split()[-1]=="0"*16, sh("docker exec hl grep -E 'CapEff|NoNewPrivs' /proc/1/status").replace("\n"," "))
check("Token isn't visible in the process list", "eyJ" not in sh("docker exec hl ps -eo args") and "--token" not in sh("docker exec hl ps -eo args"))
check("App code can't be changed from inside", "denied" in subprocess.run("docker exec -u homelink hl sh -c 'echo x > /app/hl/main.py'",shell=True,capture_output=True,text=True).stderr)
t=time.time(); sh("docker stop hl"); d=time.time()-t; check("Stops cleanly and quickly", d<6 and sh("docker inspect hl -f '{{.State.ExitCode}}'")=="0", f"{d:.1f} s, "+sh("docker logs hl 2>&1 | tail -1"))
sh("docker start hl"); b=wait(); check("Everything is still set up after a restart", {m["id"]:m["on"] for m in b["modules"]}==a and json.dumps(get("modules/webhooks")["details"]["tables"][0]["rows"])[:200]==hooks)
sh("docker kill hl"); sh("docker start hl"); b=wait(); check("Survives a sudden power cut", {m["id"]:m["on"] for m in b["modules"]}==a)
time.sleep(6); before=sh("docker logs hl 2>&1 | tail -400")
sh("pkill -f gateway.py"); time.sleep(8); sh("cd /home/claude/homelink/lab && setsid nohup /home/claude/supvenv/bin/python gateway.py http://172.30.33.5:8099 > /tmp/lab-gw.log 2>&1 < /dev/null &"); time.sleep(6)
check("Keeps running while the Supervisor is away", sh("docker inspect hl -f '{{.State.Running}} {{.RestartCount}}'")=="true 0" and wait())
check("Settings and keys can't be read by other users", all((os.stat(os.path.join(r,f)).st_mode&0o77)==0 for r,_,fs in os.walk("hldata") for f in fs))
log=sh("docker logs hl 2>&1"); check("No password, key or program error in the log", not any(x in log for x in ("lab backup pass","dav-pass-1","lab-supervisor-token","Traceback")), f"{len(log.splitlines())} lines")
print("     memory:", sh("docker stats --no-stream --format '{{.MemUsage}} {{.CPUPerc}}' hl")); print(f"{sum(out)} of {len(out)} passed")
