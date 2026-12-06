import asyncio, json, sys
from mcp.client.streamable_http import streamable_http_client
from mcp import ClientSession
URL = sys.argv[1]   # e.g. https://lantern.<tailnet>.ts.net/mcp
async def main():
    async with streamable_http_client(URL) as streams:
        read, write = streams[0], streams[1]
        async with ClientSession(read, write) as s:
            await s.initialize()
            tools = await s.list_tools()
            for t in tools.tools:
                print("TOOL", t.name, "| readOnly:", getattr(t.annotations, "readOnlyHint", None))
            calls = [("library_search", {"query": "tourniquet", "limit": 3}),
                     ("places_search", {"query": "200 N Spring St Los Angeles"}),
                     ("route", {"origin": "200 N Spring St Los Angeles", "destination": "Union Station Los Angeles", "max_steps": 5}),
                     ("supplies_lookup", {"query": "insulin", "limit": 3}),
                     ("prep_gaps", {"scenario": "outage_short", "limit": 3}),
                     ("status", {})]
            first = None
            for n, a in calls:
                r = await s.call_tool(n, a)
                txt = r.content[0].text
                d = json.loads(txt)
                if n == "library_search": first = d["results"][0]["link"]
                print("CALL", n, "err" if r.is_error else "ok", len(txt), "bytes:", json.dumps(d)[:260].replace("\n"," "))
            r = await s.call_tool("read_article", {"link": first, "max_chars": 500})
            d = json.loads(r.content[0].text); print("CALL read_article", len(r.content[0].text), "bytes:", d["title"], d["total_chars"], d["next_offset"], repr(d["text"][:150]))
            r = await s.call_tool("read_article", {"link": first, "offset": d["next_offset"], "max_chars": 300})
            d2 = json.loads(r.content[0].text); print("CALL read_article page2 offset", d2["offset"], repr(d2["text"][:100]))
            r = await s.call_tool("read_article", {"link": "/library/content/../../etc/passwd"}); print("traversal ->", r.content[0].text[:100])
            r = await s.call_tool("read_article", {"link": "http://example.com/x"}); print("external ->", r.content[0].text[:100])
asyncio.run(main())
