"""The Assistant card, the way someone on a phone uses it. Run it on a fresh lab."""
import subprocess, time
from playwright.sync_api import sync_playwright
U="http://127.0.0.1:19001/api/hassio_ingress/abc/"; out=[]
def sh(c): return subprocess.run(c,shell=True,capture_output=True,text=True).stdout.strip()
def check(n,ok,d=""): out.append(bool(ok)); print(("PASS " if ok else "FAIL ")+n+(f" [{str(d)[:160]!r}]" if d!="" else ""),flush=True)
with sync_playwright() as p:
    b=p.chromium.launch(executable_path="/opt/pw-browsers/chromium-1243/chrome-linux64/chrome",args=["--no-sandbox"]); errs=[]
    pg=b.new_context(viewport={"width":390,"height":844},device_scale_factor=2,color_scheme="dark",has_touch=True,is_mobile=True).new_page(); pg.on("console",lambda m: m.type=="error" and errs.append(m.text)); pg.on("pageerror",lambda e: errs.append(str(e)))
    pg.goto(U+"#ai"); pg.wait_for_selector(".card"); a=pg.locator("section[aria-label^='Assistant']"); check("The card is on the AI page", a.count()==1)
    a.locator("summary",has_text="Settings").click() if not a.get_by_label("Who answers").is_visible() else None
    check("Three choices for who answers", a.get_by_label("Who answers").locator("option").all_inner_texts()==["Small AI inside HomeLink","My Ollama server, small AI as backup","Only my Ollama server"])
    a.get_by_role("switch").first.click(); pg.wait_for_function("()=>document.querySelector(\"section[aria-label^='Assistant']\").innerText.includes('Download small AI” once')",timeout=9000); check("Turned on, it says what to do", True); pg.screenshot(path="a1.png",full_page=True)
    a.get_by_role("button",name="Download small AI").click(); pg.wait_for_selector("dialog[open]"); check("The download asks first, with its size", "1.1 GB" in pg.inner_text("dialog"), pg.inner_text("dialog p")); pg.locator("dialog .btn.main").click(); time.sleep(4); t=a.inner_text(); check("Progress is shown", "Downloading Qwen3 1.7B" in t); pg.screenshot(path="a2.png",full_page=True)
    a.get_by_role("switch").first.click(); time.sleep(2); a.get_by_role("switch").first.click()
    sh("docker cp models/padded.gguf hl:/data/ai/Qwen3-1.7B-Q4_K_M.gguf; docker exec -u 0 hl sh -c 'rm -f /data/ai/*.part; chown -R homelink:homelink /data/ai'"); 
    a.get_by_role("switch").first.click(); time.sleep(2); a.get_by_role("switch").first.click()
    pg.wait_for_function("()=>document.querySelector(\"section[aria-label^='Assistant']\").innerText.includes('is ready')",timeout=60000); check("Ready shows by itself", True)
    a.get_by_role("button",name="Ask",exact=True).click(); pg.locator("dialog textarea, dialog input").first.fill("turn on the coffee machine"); pg.locator("dialog .btn.main").click(); pg.wait_for_function("()=>/Turned on/.test(document.querySelector('dialog').innerText)",timeout=15000); time.sleep(7); check("The answer stays until you close it", "Turned on" in pg.inner_text("dialog"), pg.inner_text("dialog")); pg.screenshot(path="a3.png")
    pg.keyboard.press("Escape"); w=pg.evaluate("document.documentElement.scrollWidth-innerWidth"); check("It fits a phone", w<=0, w); check("No errors in the page", not [e for e in errs if "favicon" not in e], errs[:2])
    print(f"{sum(out)} of {len(out)} passed")
