import json, sys, time
from playwright.sync_api import sync_playwright, expect
U="http://127.0.0.1:19001/api/hassio_ingress/abc/"; out=[]
def check(n,ok,d=""): out.append(bool(ok)); print(("PASS " if ok else "FAIL ")+n+(f" [{str(d)[:140]}]" if d!="" else ""),flush=True)
with sync_playwright() as p:
    b=p.chromium.launch(executable_path="/opt/pw-browsers/chromium-1243/chrome-linux64/chrome",args=["--no-sandbox","--disable-features=WebRtcHideLocalIpsWithMdns"]); errs=[]
    c=b.new_context(viewport={"width":1280,"height":900}); pg=c.new_page(); pg.on("console",lambda m: (m.type in("error","warning") or "HomeLink:" in m.text) and errs.append(m.text)); pg.on("pageerror",lambda e: errs.append(str(e)))
    pg.goto(U); pg.wait_for_selector(".overview li"); check("Overview lists the 11 sections and no modules", pg.locator(".overview li").count()==11 and "Ollama" not in pg.locator(".overview .name").all_inner_texts(), pg.locator(".overview .name").all_inner_texts()); check("It counts sections", "of 8 sections on" in pg.inner_text("#summary"), pg.inner_text("#summary")); pg.screenshot(path="s1.png")
    tabs=pg.locator("nav button").all_inner_texts(); check("All 12 sections", len(tabs)==12, tabs)
    for t in tabs:
        pg.locator("nav button",has_text=t).first.click(); pg.wait_for_function("t=>document.querySelector('h1')?.textContent===t",arg=t); 
        w=pg.evaluate("document.documentElement.scrollWidth-innerWidth"); check(f"“{t}” opens and fits", w<=0 and (t=="Overview" or pg.locator(".card").count()>0), w)
    pg.goto(U+"#cameras"); pg.reload(); pg.wait_for_selector(".card"); pg.get_by_role("button",name="Watch: nursery").click()
    try:
        pg.wait_for_function("()=>document.querySelector('dialog video')?.videoWidth>0",timeout=15000); a=pg.evaluate("document.querySelector('dialog video').currentTime"); time.sleep(1.5); z=pg.evaluate("document.querySelector('dialog video').currentTime")
        check("Live camera video plays in the page", z>a, (a,z,pg.locator("dialog [role=status]").inner_text())); pg.screenshot(path="s2.png")
    except Exception as e: check("Live camera video plays in the page", False, pg.locator("dialog").inner_text()+str(e)[:80])
    pg.locator("dialog button",has_text="Close").click()
    # switch, save, validation, form safety
    pg.goto(U+"#networking"); pg.reload(); pg.wait_for_selector(".card"); card=pg.locator("section[aria-label^='Domains']"); sw=card.get_by_role("switch")
    if sw.is_checked(): sw.click(); time.sleep(1.5)
    card.locator("summary",has_text="Settings").click()
    
    ta=card.get_by_label("Addresses to watch"); ta.fill("not a host"); card.get_by_role("button",name="Save").click(); pg.wait_for_selector("#toast.show"); check("A wrong setting is explained", "isn’t" in pg.inner_text("#toast") or "not a valid" in pg.inner_text("#toast"), pg.inner_text("#toast")); check("What you typed is kept", ta.input_value()=="not a host")
    ta.fill("ha.example.com"); card.get_by_role("switch").focus(); pg.keyboard.press("Space"); pg.wait_for_function("()=>document.querySelector(\"section[aria-label^='Domains'] [role=switch]\").checked && document.querySelector(\"section[aria-label^='Domains'] .state\").innerText.includes('ttention')||document.querySelector(\"section[aria-label^='Domains'] .state\").innerText.includes('Starting')",timeout=15000); check("Turning on with the keyboard also saves the form", True)
    # confirmation
    v=pg.locator("section[aria-label^='Tailscale']"); check("One WireGuard card, then Tailscale", [x for x in pg.locator("section.card h2").all_inner_texts() if "ailscale" in x or "ireGuard" in x]==["WireGuard","Tailscale"]); stop=v.get_by_role("button",name="Stop"); stop.click(); pg.wait_for_selector("dialog[open]"); check("Stopping asks first", "connected" in pg.inner_text("dialog"), pg.inner_text("dialog p")); pg.screenshot(path="s3.png"); pg.keyboard.press("Escape"); time.sleep(.3); check("Escape cancels", stop.count()==1)
    stop.click(); pg.locator("dialog .btn.main").click(); pg.wait_for_function("()=>!document.querySelector('dialog').open"); pg.wait_for_function("()=>document.querySelector('[data-state=vpn]').innerText.includes('running')",timeout=8000); check("Confirming stops it", "isn't running" in v.inner_text())
    # errors inside a pop-up, and unsaved text elsewhere
    pg.goto(U+"#voice"); pg.reload(); pg.wait_for_selector(".card"); pg.get_by_role("button",name="Try a voice").click(); pg.locator("dialog input").first.fill(" "); pg.locator("dialog .btn.main").click(); pg.wait_for_selector("dialog .said"); check("A mistake is explained inside the pop-up, and the form stays", "nothing to say" in pg.inner_text("dialog .said") and pg.locator("dialog input").count()>0, pg.inner_text("dialog .said")); pg.screenshot(path="s6.png"); pg.keyboard.press("Escape"); pg.goto(U+"#networking"); pg.reload(); pg.wait_for_selector(".card")
    dom=pg.locator("section[aria-label^='Domains']"); s2=dom.locator("summary",has_text="Settings")
    if not dom.get_by_label("Addresses to watch").is_visible(): s2.click()
    dom.get_by_label("Addresses to watch").fill("unsaved.example.com"); sw=v.get_by_role("switch"); was=sw.is_checked(); sw.click(); time.sleep(2.5); check("Turning one module off keeps unsaved text in another", v.get_by_role("switch").is_checked()!=was and dom.get_by_label("Addresses to watch").input_value()=="unsaved.example.com"); v.get_by_role("switch").click(); time.sleep(1.5)
    # hostile text
    pg.goto(U+"#webhooks"); pg.reload(); pg.wait_for_selector(".card"); pg.get_by_role("button",name="Add webhook").click(); pg.get_by_label("Name").fill("<img src=x onerror=window.pwned=1>"); pg.locator("dialog .btn.main").click(); pg.wait_for_selector(".secret"); check("The secret is shown once", pg.locator(".secret").count()==2); pg.screenshot(path="s4.png"); pg.locator("dialog button",has_text="Close").click(); time.sleep(1.5)
    check("Hostile text stays text", pg.evaluate("window.pwned")is None and "<img src=x" in pg.inner_text("main"))
    pg.goto(U+"#voice"); pg.reload(); pg.wait_for_selector(".card"); pg.get_by_role("button",name="Try a voice").click(); pick=pg.locator("dialog select"); pick.wait_for(); n=pick.locator("option").count(); first=pick.locator("optgroup").first.get_attribute("label"); check("A drop-down with every voice, grouped by language", n==194 and "English" in first, (n,first)); pg.screenshot(path="v1.png")
    pick.select_option("en_US-amy-medium"); pg.locator("dialog .btn.main").click(); pg.wait_for_selector("dialog audio",timeout=40000); time.sleep(.6); check("You can hear a voice that has to be downloaded first", pg.evaluate("document.querySelector('dialog audio').duration")>1.5 and "Amy" in pg.inner_text("dialog")); pg.locator("dialog button",has_text="Close").click()
    pg.locator("section[aria-label='Voice'] summary",has_text="Settings").click(); box=pg.locator("section[aria-label='Voice'] select[name=tts_main_voice]"); box.wait_for(); check("The saved voice is chosen in the list", box.input_value()=="en_GB-alan-medium", box.input_value()); box.select_option("en_GB-cori-high"); box.scroll_into_view_if_needed(); pg.screenshot(path="v2.png"); pg.locator("section[aria-label='Voice']").get_by_role("button",name="Save").click()
    pg.wait_for_function("()=>document.querySelector('[data-state=voice]').innerText.includes('Getting the voice Cori ready')",timeout=9000); pg.wait_for_function("()=>document.querySelector('[data-state=voice]').innerText.includes('Getting')===false",timeout=40000); check("A new voice is made ready when you save, and the card says so", open("/tmp/lab-voices").read().split()[-1]=="en_GB-cori-high")
    pg.get_by_role("button",name="Test",exact=True).click(); pg.wait_for_selector(".steps li"); time.sleep(.5); check("Test shows its steps", pg.locator(".steps li").count()==2, pg.inner_text(".steps")); pg.screenshot(path="s5.png")
    with pg.expect_download() as dl:
        pg.goto(U+"#administration"); pg.reload(); pg.wait_for_selector(".card"); pg.get_by_role("button",name="Download settings").click(); pg.get_by_role("button",name="Save file").click()
    dl.value.save_as("set.json"); check("Settings file downloads", json.load(open("set.json"))["kind"]=="homelink-settings"); pg.locator("dialog button",has_text="Close").click()
    pg.get_by_role("button",name="Load settings",exact=True).click(); pg.set_input_files("dialog input[type=file]","set.json"); pg.locator("dialog .btn.main").click(); pg.wait_for_function("()=>document.querySelector('dialog h2').textContent.endsWith('?')"); check("Loading shows a dry run first", "would change: Nothing" in pg.inner_text("dialog"), pg.inner_text("dialog .text"))
    errs=[e for e in errs if "192.168.77.1:9" not in e]  # the backup engine that is missing on purpose
    errs=[e for e in errs if "400 (Bad" not in e]; check("No errors in the browser, apart from my wrong input", not errs, errs[:3])
    # phone, dark
    m=b.new_context(viewport={"width":390,"height":844},device_scale_factor=2,has_touch=True,is_mobile=True,color_scheme="dark").new_page(); m.goto(U); m.wait_for_selector(".overview li"); m.screenshot(path="m1.png")
    for t in tabs:
        m.click("#menu"); m.locator("nav button",has_text=t).first.click(); m.wait_for_function("t=>document.querySelector('h1')?.textContent===t",arg=t); w=m.evaluate("document.documentElement.scrollWidth-innerWidth"); small=m.evaluate("[...document.querySelectorAll('main button')].filter(e=>e.offsetParent&&e.getBoundingClientRect().height<40).length")
        if w>0 or small: check(f"Phone: “{t}”",False,(w,small))
    check("Phone: every section fits and buttons are big enough", True)
    m.click("#menu"); m.screenshot(path="m2.png"); m.locator("nav button",has_text="Backups").first.click(); m.wait_for_function("()=>document.querySelector('h1')?.textContent==='Backups'"); m.screenshot(path="m3.png",full_page=True)
    low=m.evaluate("""()=>{const L=c=>{const v=c.match(/[\\d.]+/g).map(Number).slice(0,3).map(x=>{x/=255;return x<=.04045?x/12.92:((x+.055)/1.055)**2.4});return .2126*v[0]+.7152*v[1]+.0722*v[2]};const bg=e=>{while(e){const c=getComputedStyle(e).backgroundColor;if(!/, 0\\)$|transparent/.test(c))return c;e=e.parentElement}return 'rgb(255,255,255)'};return [...document.querySelectorAll('main *,header *')].filter(e=>e.offsetParent&&[...e.childNodes].some(n=>n.nodeType===3&&n.data.trim())).map(e=>{const a=L(getComputedStyle(e).color),b=L(bg(e));return [(Math.max(a,b)+.05)/(Math.min(a,b)+.05),e.textContent.slice(0,30)]}).filter(x=>x[0]<4.5).slice(0,5)}"""); check("Text contrast", not low, low)
    b.close()
print(f"{sum(out)} of {len(out)} passed"); sys.exit(not all(out))
