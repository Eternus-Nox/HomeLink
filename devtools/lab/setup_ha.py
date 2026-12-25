"""Create an owner, a second person and a token in the test Home Assistant."""
import asyncio, json, aiohttp
B="http://127.0.0.1:8123"
async def main():
    async with aiohttp.ClientSession() as s:
        r=await (await s.post(B+"/api/onboarding/users",json={"client_id":B+"/","name":"Sam","username":"sam","password":"lab-only-pass","language":"en"})).json()
        t=await (await s.post(B+"/auth/token",data={"grant_type":"authorization_code","code":r["auth_code"],"client_id":B+"/"})).json()
        async with s.ws_connect(B+"/api/websocket") as w:
            await w.receive_json(); await w.send_json({"type":"auth","access_token":t["access_token"]}); await w.receive_json()
            async def c(i,**k):
                await w.send_json({"id":i,**k}); return (await w.receive_json())["result"]
            tok=await c(1,type="auth/long_lived_access_token",client_name="lab",lifespan=30)
            kid=await c(2,type="config/auth/create",name="Kid",group_ids=["system-users"])
            me=await c(3,type="auth/current_user")
        json.dump({"token":tok,"admin":me["id"],"kid":kid["user"]["id"]},open("ids.json","w"))
        for step in ("core_config","analytics"): await s.post(B+"/api/onboarding/"+step,headers={"Authorization":"Bearer "+tok},json={})
        print(open("ids.json").read()[:60],"…")
asyncio.run(main())
