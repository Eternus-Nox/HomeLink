"""HomeLink's bridges on a real Home Assistant: 360 devices in 8 rooms, six bridges, and a stand-in iPhone that looks for them on the network."""
import asyncio, json, sys, time, aiohttp, re
U="http://127.0.0.1:19001/api/hassio_ingress/abc/api/"; H="http://127.0.0.1:8123/api"; out=[]
def check(n,ok,d=""): out.append(bool(ok)); print(("PASS " if ok else "FAIL ")+n+(f" [{str(d)[:230]}]" if d!="" else ""),flush=True)
async def main():
    tok=json.load(open("ids.json"))["token"]
    async with aiohttp.ClientSession() as s:
        async def get(p): return await (await s.get(U+p)).json()
        csrf=(await get("overview"))["csrf"]
        async def post(p,b):
            r=await s.post(U+p,json=b,headers={"X-HomeLink-CSRF":csrf}); return r.status,await r.json()
        async def act(a,params):
            st,d=await post(f"modules/homekit/actions/{a}",{"params":params})
            if "confirm" not in d: return st,d,""
            text=d["summary"]; st,d=await post(f"modules/homekit/actions/{a}",{"params":params,"confirm":d["confirm"]}); return st,d,text
        async def ha(p): return await (await s.get(H+p,headers={"Authorization":"Bearer "+tok})).json()
        ws=await s.ws_connect(H+"/websocket"); await ws.receive_json(); await ws.send_json({"type":"auth","access_token":tok}); await ws.receive_json(); n=[0]
        async def w(**k):
            n[0]+=1; await ws.send_json({"id":n[0],**k})
            while True:
                m=await ws.receive_json()
                if m.get("id")==n[0]: return m.get("result")
        while (await ha("/config"))["state"]!="RUNNING": await asyncio.sleep(1)
        areas=[(await w(type="config/area_registry/create",name=f"Room {r}"))["area_id"] for r in range(8)]
        for r in range(8):
            for i in range(45): await w(type="config/entity_registry/update",entity_id=f"input_boolean.room{r}_{i}",area_id=areas[r])
        await post("modules/homekit/settings",{"values":{},"enabled":True}); await asyncio.sleep(1)
        ask=lambda **k:{"count":1,"domains":"input_boolean","split":"rooms","skip":True,**k}
        st,d,_=await act("create",ask(count=2)); check("Too many for two bridges is explained",st==400 and "Choose 3 bridges" in d["error"],d)
        st,d,_=await act("create",ask(count=7)); check("Seven bridges is refused",st==400,d)
        t=time.time(); st,d,text=await act("create",ask(count=5)); took=round(time.time()-t,1); print(text); check("Five bridges at once",st==200,(d,took))
        async def look():
            r={}
            for e in await w(type="config_entries/get",domain="homekit"):
                x=(await ha(f"/diagnostics/config_entry/{e['entry_id']}"))["data"]; r[e["title"]]=(e,{a["entity_id"] for a in x.get("bridge",{}).values()},x)
            return r
        await asyncio.sleep(3); b=await look(); items=[e for _,sh,_ in b.values() for e in sh]
        check("Every device is on one bridge, none twice",len(items)==len(set(items))==366,(len(items),{t:len(x[1]) for t,x in b.items()}))
        check("No bridge is too full, and all run",all(len(x[1])<150 and x[0]["state"]=="loaded" for x in b.values()))
        check("Rooms stay together",all(sum(f"room{r}_" in " ".join(x[1]) for x in b.values())==1 for r in range(8)),list(b))
        ports=[x[2]["config-entry"]["data"]["port"] for x in b.values()]; check("Each has its own port",len(set(ports))==5,ports)
        notes=[x for x in await w(type="persistent_notification/get") if x["title"]=="HomeKit Pairing"]; codes={re.search(r"### (\S+)",x["message"])[1] for x in notes}; check("Home Assistant shows a pairing code for each",len(notes)==len(codes)==5,len(notes))
        # what an iPhone sees
        try:
            up=[]
            for p in ports:
                r,wr=await asyncio.wait_for(asyncio.open_connection("127.0.0.1",p),5); wr.write(b"GET /accessories HTTP/1.1\r\nHost: x\r\n\r\n"); await wr.drain(); up.append((await asyncio.wait_for(r.readline(),5)).decode().strip()); wr.close()
            check("All answer like a HomeKit bridge, and refuse strangers",all("401" in x or "470" in x for x in up),up)
        except Exception as e: check("All answer like a HomeKit bridge",False,repr(e))
        m={**await get("modules/homekit"),**await get("modules/homekit/details")}; T=m["details"]["tables"][0]; check("The card lists them",T["title"]=="Bridges (5 of 6)" and len(T["rows"])==5 and all(r["cells"][2]=="Not yet" for r in T["rows"]),[r["cells"] for r in T["rows"]]); check("The card shows no codes",not any(c in json.dumps(m) for c in codes))
        st,d,_=await act("create",ask()); check("Nothing is shared twice",st==400 and "already" in d["error"],d)
        # a new device
        await w(type="input_boolean/create",name="Later"); await asyncio.sleep(1); await w(type="config/entity_registry/update",entity_id="input_boolean.later",area_id=areas[3]); st,d,text=await act("add_new",{}); await asyncio.sleep(3); b2=await look(); home=[t for t,x in b2.items() if "input_boolean.later" in x[1]]
        check("A new device goes to the bridge of its room",st==200 and len(home)==1 and "input_boolean.room3_1" in b2[home[0]][1] and len(b2[home[0]][1])==len(b[home[0]][1])+1,(d,home)); check("The bridge stays the same one for Apple",b2[home[0]][2]["pairing_id"]==b[home[0]][2]["pairing_id"])
        # one by kind, with a lock and a climate-free home
        st,d,text=await act("create",ask(domains="light, switch, cover, lock",split="kinds")); print(text); await asyncio.sleep(4); b3=await look(); new={t:x for t,x in b3.items() if t not in b2}
        check("A sixth bridge by kind, and the lock on its own",st==200 and len(new)==2 and sorted(x[2]["config-entry"]["options"].get("mode") for x in new.values())==["accessory","bridge"],{t:(x[2]["config-entry"]["options"].get("mode"),sorted(x[1])) for t,x in new.items()})
        st,d,_=await act("create",ask(domains="script")); check("A seventh is refused",st==400 and "already have 6" in d["error"],d)
        gone=next(e for t,(e,_,_) in b3.items() if t==home[0]); st,d,text=await act("delete",{"id":gone["entry_id"]}); await asyncio.sleep(1); b4=await look(); check("Delete says what is lost, and deletes only that one",st==200 and "can't be undone" in text and set(b3)-set(b4)=={home[0]},text)
        st,d,text=await act("create",ask()); await asyncio.sleep(3); b5=await look(); check("Its devices can go on a new bridge",st==200 and sum(len(x[1]) for x in b5.values())==sum(len(x[1]) for x in b3.values()),text)
        st,d,_=await act("reload",{"id":next(iter(b5.values()))[0]["entry_id"]}); check("Restart",st==200,d)
        t=await post("modules/homekit/test",{}); check("Test",t[0]==200 and all(x["ok"] is not False for x in t[1]["steps"]),[(x["name"][:22],x["ok"]) for x in t[1]["steps"]][:5])
        log=open("/tmp/ha.out").read(); bad=[l for l in log.splitlines() if ("ERROR" in l or "exceed" in l) and "homekit" in l.lower()]; check("No HomeKit errors in Home Assistant's log",not bad,bad[:3])
    print(f"{sum(out)} of {len(out)} passed"); sys.exit(not all(out))
asyncio.run(main())
