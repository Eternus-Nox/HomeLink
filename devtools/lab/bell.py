import json, subprocess, sys, time, urllib.request as u, asyncio, aiohttp
from playwright.sync_api import sync_playwright
U="http://127.0.0.1:19001/api/hassio_ingress/abc/"; T=json.load(open("ids.json"))["token"]; out=[]
def check(n,ok,d=""): out.append(bool(ok)); print(("PASS " if ok else "FAIL ")+n+(f" [{str(d)[:300]}]" if d!="" else ""),flush=True)
def sh(c): return subprocess.run(c,shell=True,capture_output=True,text=True).stdout
def ha(p,b): return u.urlopen(u.Request("http://127.0.0.1:8123/api/"+p,json.dumps(b).encode(),{"Authorization":"Bearer "+T,"Content-Type":"application/json"})).read()
def notes():
    async def go():
        async with aiohttp.ClientSession() as s, s.ws_connect("http://127.0.0.1:8123/api/websocket") as w:
            await w.receive_json(); await w.send_json({"type":"auth","access_token":T}); await w.receive_json(); await w.send_json({"id":1,"type":"persistent_notification/get"}); return sorted(n["notification_id"] for n in (await w.receive_json())["result"])
    return asyncio.run(go())
def inbox(): return json.load(u.urlopen(U+"api/inbox"))["messages"]
def wait(f,s=200):
    end=time.time()+s
    while time.time()<end:
        try:
            if f(): return True
        except Exception: pass
        time.sleep(1)
    return False
for i in ("homelink_cameras","homelink_voice_ok","somebody_else"): ha("services/persistent_notification/create",{"title":i,"message":"x","notification_id":i})
sh("docker stop hl; rm -f hldata/state/security.json; docker start hl"); check("What older versions left in Home Assistant is taken away, the rest stays", wait(lambda: "homelink_cameras" not in notes() and "somebody_else" in notes(),40), notes())
check("A lasting problem arrives behind the bell", wait(lambda: any(m["state"]=="open" for m in inbox())), [(m["title"],m["state"],m["count"]) for m in inbox()])
check("Nothing of it in Home Assistant's notifications", not [n for n in notes() if n.startswith("homelink")], notes())
with sync_playwright() as p:
    b=p.chromium.launch(executable_path="/opt/pw-browsers/chromium-1243/chrome-linux64/chrome",args=["--no-sandbox"]); errs=[]
    pg=b.new_context(viewport={"width":1280,"height":900}).new_page(); pg.on("pageerror",lambda e: errs.append(str(e))); pg.on("console",lambda m: m.type=="error" and errs.append(m.text)); pg.goto(U); pg.wait_for_selector(".overview li")
    n=json.load(u.urlopen(U+"api/overview"))["unread"]; check("The bell counts new messages", pg.inner_text("#unread")==str(n) and n>0, n); pg.screenshot(path="b1.png")
    m=b.new_context(viewport={"width":390,"height":844},device_scale_factor=2,has_touch=True,is_mobile=True,color_scheme="dark").new_page(); m.goto(U); m.wait_for_selector(".overview li"); check("Phone: the page still fits", m.evaluate("document.documentElement.scrollWidth-innerWidth")<=0); m.click("#bell"); m.wait_for_selector("dialog .inbox li"); m.screenshot(path="b2.png"); check("Phone: buttons are big enough", m.evaluate("[...document.querySelectorAll('dialog button, #bell')].filter(e=>e.getBoundingClientRect().height<40).map(e=>e.textContent)")==[])
    pg.click("#bell"); pg.wait_for_selector("dialog .inbox li"); time.sleep(1); check("Opening it marks them as read", not pg.locator("#unread").is_visible() and json.load(u.urlopen(U+"api/overview"))["unread"]==0); pg.screenshot(path="b3.png")
    pg.get_by_role("button",name="Take a look").first.click(); time.sleep(1.5); check("Take a look opens the section", pg.inner_text("h1")!="Overview" and not pg.evaluate("document.querySelector('dialog').open"), pg.inner_text("h1"))
    before=[(x["id"],x["state"],x["count"],x["new"]) for x in inbox()]
    sh("docker restart hl"); check("It's back after a restart", wait(lambda: inbox() is not None,40)); time.sleep(200)
    check("A restart brings no new messages", [(x["id"],x["state"],x["count"],x["new"]) for x in inbox()]==before and json.load(u.urlopen(U+"api/overview"))["unread"]==0, inbox())
    pg.goto(U); pg.wait_for_selector(".overview li"); errs2=[e for e in errs if "502" not in e and "Failed to load" not in e]
    pg.click("#bell"); pg.wait_for_selector("dialog .inbox li"); pg.get_by_role("button",name="Clear all").click(); time.sleep(1); check("Clear all empties the list", "Nothing here" in pg.inner_text("dialog"), pg.inner_text("dialog")); check("No errors in the browser", not errs2, errs2); b.close()
check("Still nothing in Home Assistant's notifications", not [n for n in notes() if n.startswith("homelink")], notes())
print(f"{sum(out)} of {len(out)} passed")
