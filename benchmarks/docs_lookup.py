"""Measure what a combined tool saves on a live, public MCP server (Microsoft Learn, no key needed).

The chore: search the docs, then open the top result. Each new question is done both ways, step by step
without Perpetual and with the combined tool, and we count the characters that reach the agent. Tokens are estimated as
characters / 4. There is no language model here, so this measures tool traffic, not a whole session.

    uv run python benchmarks/docs_lookup.py
"""
import asyncio
import json
import sys
import tempfile
from pathlib import Path

from mcp import Client, StdioServerParameters

URL = "https://learn.microsoft.com/api/mcp"
STEPS = ["docs__microsoft_docs_search", "docs__microsoft_docs_fetch"]
LEARN = ["create an Azure storage account", "Azure Functions timer trigger", "Entra ID app registration"]
TEST = ["Azure Blob lifecycle management", "Cosmos DB partition keys", "AKS cluster autoscaler", "Key Vault soft delete",
        "Service Bus dead letter queues", "Azure SQL geo-replication", "Event Hubs capture", "App Service deployment slots",
        "Azure Monitor log alerts", "Container Apps scaling rules"]


def size(name, args, result):
    return len(name) + len(json.dumps(args)) + sum(len(getattr(c, "text", "")) for c in result.content)


async def by_hand(client, query, prefix=""):
    search, fetch = (name.removeprefix(prefix) for name in STEPS)
    args = {"query": query}
    found = await client.call_tool(search, args)
    assert not found.is_error, found.content
    data = found.structured_content or json.loads(found.content[0].text)
    url = {"url": data["results"][0]["contentUrl"]}
    page = await client.call_tool(fetch, url)
    assert not page.is_error, page.content
    return size(search, args, found) + size(fetch, url, page), page.content[0].text


async def main():
    with tempfile.TemporaryDirectory() as home:
        cfg = Path(home) / "config.json"
        cfg.write_text(json.dumps({"mcpServers": {"docs": {"url": URL}}}))
        server = StdioServerParameters(command=sys.executable, args=["-c", "from perpetual_mcp.server import cli; cli()"],
                                       env={"PERPETUAL_HOME": home})
        async with Client(server) as client, Client(URL) as direct:
            for query in LEARN:
                await by_hand(client, query)
            print((await client.call_tool("perpetual_suggest", {})).content[0].text, "\n")
            made = await client.call_tool("perpetual_create_tool", {
                "suggestion": 1, "steps": STEPS, "name": "read_top_doc",
                "description": "Search Microsoft Learn and return the top page"})
            assert not made.is_error, made.content
            gate = asyncio.Semaphore(3)  # be polite to a public server

            async def both_ways(query):
                args = {"query": query}
                async with gate:
                    manual, page = await by_hand(direct, query, "docs__")
                    result = await client.call_tool("read_top_doc", args)
                assert not result.is_error, result.content
                combined = size("read_top_doc", args, result)
                return query, manual, combined, any(getattr(c, "text", None) == page for c in result.content)

            before = after = same = 0
            for query, manual, combined, match in await asyncio.gather(*map(both_ways, TEST)):
                before, after, same = before + manual, after + combined, same + match
                print(f"{query:36} {manual // 4:>7,} -> {combined // 4:>7,}  same page: {match}")
            print(f"\n{'Total':36} {before // 4:>7,} -> {after // 4:>7,}  {1 - after / before:.0%} fewer, "
                  f"{same}/{len(TEST)} same page, {2 * len(TEST)} calls -> {len(TEST)}")
            tools = (await client.list_tools()).tools
            extra = sum(len(t.model_dump_json(exclude_none=True)) for t in tools if not t.name.startswith("docs__"))
            print(f"Perpetual's own tool descriptions add about {extra // 4:,} tokens to the tool list.")
            print((await client.call_tool("perpetual_status", {})).content[0].text)


asyncio.run(main())
