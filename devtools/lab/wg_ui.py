"""The WireGuard card the way someone on a phone uses it. Run on a fresh lab."""
import subprocess, time, re
from playwright.sync_api import sync_playwright
import sys; sys.argv=["x"]
out=[]
src=open("wg.py").read().split("async def main")[0]; exec(src.replace("out=[]","").replace(", aiohttp","")) 
U="http://127.0.0.1:19001/api/hassio_ingress/abc/"; 
with sync_playwright() as p:
    b=p.chromium.launch(executable_path="/opt/pw-browsers/chromium-1243/chrome-linux64/chrome",args=["--no-sandbox"]); errs=[]
    cx=b.new_context(viewport={"width":390,"height":844},device_scale_factor=2,color_scheme="dark",has_touch=True,is_mobile=True,accept_downloads=True); pg=cx.new_page(); pg.on("pageerror",lambda e: errs.append(str(e)))
    def card(): return pg.locator("section[data-card=wireguard]")
    def has(t,s=20): pg.wait_for_function("(t)=>document.querySelector('[data-card=wireguard]')?.innerText.includes(t)",arg=t,timeout=s*1000)
    pg.goto(U+"#networking"); pg.wait_for_timeout(3000); pg.wait_for_selector("section[data-card=wireguard]",timeout=20000); card().get_by_role("switch").click(); has("public address under Settings"); check("Turned on: it says what is missing and opens the settings", card().get_by_label("Your public address").is_visible()); pg.screenshot(path="w1.png")
    card().get_by_label("Your public address").fill("203.0.113.1"); card().get_by_role("button",name="Save").click(); has("Press “Open port” once"); card().get_by_role("button",name="Open port").click(); pg.wait_for_selector("dialog[open]"); check("Open port explains itself first","UDP port 51820" in pg.inner_text("dialog")); pg.screenshot(path="w2.png"); pg.locator("dialog .btn.main").click(); time.sleep(6)
    has("Ready. Press",60); check("The page comes back by itself after the restart", True); check("The buttons work again", card().get_by_role("button",name="Add device").is_enabled())
    card().get_by_role("button",name="Add device").click(); pg.locator("dialog input").first.fill("Sam's phone"); pg.locator("dialog .btn.main").click()
    try: pg.wait_for_selector("dialog canvas",timeout=9000)
    except Exception: print("   ",pg.inner_text("dialog"))
    pg.screenshot(path="w3.png"); check("A QR code appears", pg.locator("dialog canvas").count()==1); pg.locator("dialog canvas").screenshot(path="qr.png")
    with pg.expect_download() as d: pg.get_by_role("button",name="Save file").click()
    d.value.save_as("/tmp/got.conf"); text=open("/tmp/got.conf").read(); check("The profile downloads with a good name", d.value.suggested_filename=="Sam-s-phone.conf" and "PrivateKey" in text, d.value.suggested_filename)
    import cv2; im=cv2.imread("qr.png"); data=cv2.QRCodeDetector().detectAndDecode(im)[0]; check("A camera reads the QR code: the same profile", data==text, len(data))
    pg.get_by_text("Show it as text").click(); check("Also as text", text.strip() in pg.inner_text("dialog pre")); pg.get_by_role("button",name="Close",exact=True).click(); time.sleep(1); check("Closed: the key is gone from the page", re.search("PrivateKey = (.+)",text)[1] not in pg.content()); has("Not connected"); 
    dot=lambda: pg.eval_on_selector("[data-card=wireguard] td .dot","e=>getComputedStyle(e).backgroundColor"); red=dot(); card().locator("table").scroll_into_view_if_needed(); pg.screenshot(path="w4.png")
    phone("mob","203.0.113",1); connect("mob",text); sh("ip netns exec mob curl -s -m 5 http://192.168.77.1:8123/manifest.json"); pg.wait_for_function("()=>document.querySelector('[data-card=wireguard] td .dot.ok')",timeout=30000); green=dot(); check("The dot goes from red to green on the open page", red!=green, (red,green)); card().locator("table").scroll_into_view_if_needed(); pg.screenshot(path="w5.png")
    w=pg.evaluate("document.documentElement.scrollWidth-innerWidth"); check("It fits a phone", w<=0, w); check("No errors in the page", not errs, errs[:2])
    pg.set_viewport_size({"width":1280,"height":900}); time.sleep(1); pg.screenshot(path="w6.png")
sh("ip netns pids mob | xargs -r kill -9; ip netns del mob; ip link del wmob"); print(f"{sum(out)} of {len(out)} passed")
