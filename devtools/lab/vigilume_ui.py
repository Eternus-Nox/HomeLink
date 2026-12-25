import json, os, sys
from playwright.sync_api import sync_playwright
bad = 0
def check(n, ok, d=""):
    global bad; bad += not ok; print("PASS" if ok else "FAIL", n, f"[{str(d)[:200]}]" if d != "" else "", flush=True)
with sync_playwright() as p:
    b = p.chromium.launch(executable_path="/opt/pw-browsers/chromium-1243/chrome-linux64/chrome", args=["--no-sandbox", "--disable-features=WebRtcHideLocalIpsWithMdns"])
    pg = b.new_page(viewport={"width": 390, "height": 844}, extra_http_headers=json.loads(os.environ["H"])); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(os.environ["U"] + "#cameras"); c = pg.locator("[data-card=cameras]"); c.wait_for()
    if not c.get_by_label("Vigilume address").is_visible(): c.locator("summary", has_text="Settings").click()
    # what Sam typed
    c.get_by_label("go2rtc address").fill("http://192.168.1.60:8555"); c.get_by_role("button", name="Save").click(); pg.wait_for_timeout(1200)
    t = pg.locator("body").inner_text(); check("8555 is explained when you save", "only carries the video" in t, t[t.find("Port 8555"):][:120]); pg.screenshot(path="/tmp/vig/a.png")
    c.get_by_label("go2rtc address").fill(""); c.get_by_label("Vigilume address").fill("http://127.0.0.1:28080"); c.get_by_label("Vigilume user name").fill("homelink"); c.get_by_label("Vigilume password").fill("vig-secret-1"); c.get_by_label("Cameras you may watch here").fill("all"); c.get_by_role("button", name="Save").click(); pg.wait_for_timeout(1500)
    c = pg.locator("[data-card=cameras]"); sw = c.get_by_role("switch")
    if not sw.is_checked(): sw.click()
    w = c.get_by_role("button", name="Watch"); w.first.wait_for(timeout=15000); check("The cameras are listed; privacy mode has no Watch button", w.count() == 1 and "Privacy mode" in c.inner_text(), w.count()); pg.screenshot(path="/tmp/vig/b.png", full_page=True)
    w.first.click(); pg.wait_for_selector("dialog video")
    try: pg.wait_for_function("()=>{const v=document.querySelector('dialog video');return v.videoWidth>0&&v.currentTime>1}", timeout=25000); ok = True
    except Exception as e: ok = False
    check("Live video plays through Vigilume's own nginx rules", ok, pg.evaluate("()=>{const v=document.querySelector('dialog video');return v.videoWidth+'x'+v.videoHeight+' '+v.currentTime.toFixed(1)+' s'}")); pg.screenshot(path="/tmp/vig/c.png")
    check("No errors on the page", not errs, errs)
sys.exit(bad)
