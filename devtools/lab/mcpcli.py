import asyncio, sys, httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
async def main():
    async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + sys.argv[1]}) as h:
        async with Client(streamable_http_client("http://172.30.33.5:8098/mcp", http_client=h)) as c:
            names = [t.name for t in (await c.list_tools()).tools]; assert "homelink_status" in names, names
            r = await c.call_tool("homelink_status", {}); assert "tunnel" in r.content[0].text
            r = await c.call_tool("homelink_backup_now", {}); assert "not happened yet" in r.content[0].text
            print(len(names), "tools, status read, change asked for")
asyncio.run(main())
