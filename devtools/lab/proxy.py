import asyncio, json, subprocess, aiohttp
T=json.load(open("ids.json"))["token"]
async def ws(*cmds):
    async with aiohttp.ClientSession() as s, s.ws_connect("http://127.0.0.1:8123/api/websocket") as w:
        await w.receive_json(); await w.send_json({"type":"auth","access_token":T}); await w.receive_json(); out=[]
        for i,c in enumerate(cmds,1):
            await w.send_json({"id":i,**c}); out.append(await w.receive_json())
        return out
def like_tunnel(): return subprocess.run(["docker","exec","hl","python","-c","""
import urllib.request as u
r=u.Request('http://172.30.32.1:8123/manifest.json',headers={'X-Forwarded-For':'203.0.113.7','X-Forwarded-Proto':'https','Host':'ha.example.com'})
try: print(u.urlopen(r).status)
except Exception as e: print(e)"""],capture_output=True,text=True).stdout.strip()
print("before:",like_tunnel())
print(asyncio.run(ws({"type":"http/config"},{"type":"http/config/get"},{"type":"http/get_config"})))
import time
c=asyncio.run(ws({"type":"http/config"}))[0]["result"]["stable"]; conf={k:v for k,v in c.items() if k not in("created_at","error","error_message")}
conf.update(use_x_forwarded_for=True,trusted_proxies=["172.30.33.0/24"])
print(str(asyncio.run(ws({"type":"http/config/configure","config":conf}))[0])[:300]); time.sleep(3)
try: asyncio.run(ws({"type":"call_service","domain":"homeassistant","service":"restart"}))
except Exception as e: print("restarting",type(e).__name__)
for _ in range(60):
    time.sleep(2)
    try: r=asyncio.run(ws({"type":"http/config"}))[0]["result"]; break
    except Exception: pass
print(r["active_config_type"], r["revert_at"]); print("promote",str(asyncio.run(ws({"type":"http/config/promote"}))[0])[:120]); print("after:",like_tunnel())
