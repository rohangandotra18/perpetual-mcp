"""End to end: a real client talks to Perpetual over stdio, which talks to a real server over stdio."""
import asyncio
import json
import sqlite3
import sys
from pathlib import Path

from mcp import Client, StdioServerParameters

from perpetual_mcp.server import load_servers
from perpetual_mcp.store import Store

OFFICE = str(Path(__file__).with_name("office_server.py"))
STEPS = ["office__find_ticket", "office__ticket_history", "office__post_note"]


def params(tmp_path, **extra):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"mcpServers": {"office": {"command": sys.executable, "args": [OFFICE]}, **extra}}))
    return StdioServerParameters(command=sys.executable, args=["-c", "from perpetual_mcp.server import cli; cli()",
                                 "--config", str(cfg)], env={"PERPETUAL_HOME": str(tmp_path)})


def text(result):
    return "\n".join(c.text for c in result.content)


async def chore(client, customer):
    found = await client.call_tool("office__find_ticket", {"customer": customer})
    ticket = json.loads(text(found))["ticket"]["id"]
    history = json.loads(text(await client.call_tool("office__ticket_history", {"ticket_id": ticket, "limit": 3})))
    await client.call_tool("office__post_note", {"channel": "support", "text": history["summary"]})


def test_repeated_steps_become_a_tool(tmp_path):
    async def go():
        changed = asyncio.Event()

        async def on_message(message):
            if "list_changed" in str(getattr(message, "method", "")):
                changed.set()

        async with Client(params(tmp_path), mode="legacy", message_handler=on_message) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            assert set(STEPS) <= names and "perpetual_suggest" in names
            for customer in ("acme", "globex"):
                await chore(client, customer)
            assert "Nothing" in text(await client.call_tool("perpetual_suggest", {}))
            await chore(client, "initech")
            shown = text(await client.call_tool("perpetual_suggest", {}))
            assert "from step 1, ticket.id" in shown and 'always "support"' in shown

            made = await client.call_tool("perpetual_create_tool", {
                "suggestion": 1, "steps": STEPS, "name": "post_ticket_history",
                "description": "Post a customer's ticket history", "ask_for": ["3.channel"]})
            assert not made.is_error, text(made)
            await asyncio.wait_for(changed.wait(), 5)
            tool = next(t for t in (await client.list_tools()).tools if t.name == "post_ticket_history")
            assert tool.input_schema["required"] == ["customer"] and "channel" in tool.input_schema["properties"]
            assert tool.annotations.read_only_hint is False and tool.annotations.destructive_hint is True

            out = text(await client.call_tool("post_ticket_history", {"customer": "umbrella", "channel": "vip"}))
            ticket = f"TICKET-{sum(map(ord, 'umbrella'))}"
            assert f"History of {ticket}, last 3" in out.split("Step 3")[1] and '"vip"' in out
            assert (await client.call_tool("post_ticket_history", {})).is_error
            assert "used 2 times, 1 failed" in text(await client.call_tool("perpetual_status", {}))

        async with Client(params(tmp_path)) as later:  # a new session, newest protocol
            assert "post_ticket_history" in {t.name for t in (await later.list_tools()).tools}
            assert not (await later.call_tool("perpetual_delete_tool", {"name": "post_ticket_history"})).is_error
            assert (await later.call_tool("post_ticket_history", {"customer": "x"})).is_error
    asyncio.run(asyncio.wait_for(go(), 50))


def test_one_broken_server_does_not_stop_the_rest(tmp_path):
    async def go():
        async with Client(params(tmp_path, broken={"command": "/no/such/program"})) as client:
            assert "office__find_ticket" in {t.name for t in (await client.list_tools()).tools}
            status = text(await client.call_tool("perpetual_status", {}))
            assert "office: connected" in status and "broken: " in status and "broken: connected" not in status
            bad = await client.call_tool("office__ticket_history", {"ticket_id": "nope"})
            assert bad.is_error
    asyncio.run(asyncio.wait_for(go(), 50))


def test_a_second_open_session_hears_about_a_new_tool(tmp_path):
    async def go():
        heard = asyncio.Event()

        async def on_message(message):
            if "list_changed" in str(getattr(message, "method", "")):
                heard.set()

        async with Client(params(tmp_path), mode="legacy", message_handler=on_message) as watcher, \
                Client(params(tmp_path), mode="legacy") as worker:
            await watcher.list_tools()
            for customer in ("acme", "globex", "initech"):
                await chore(worker, customer)
            made = await worker.call_tool("perpetual_create_tool", {
                "suggestion": 1, "steps": STEPS, "name": "shared_tool", "description": "Shared"})
            assert not made.is_error, text(made)
            await asyncio.wait_for(heard.wait(), 8)
            assert not (await watcher.call_tool("shared_tool", {"customer": "hooli"})).is_error
    asyncio.run(asyncio.wait_for(go(), 50))


def test_config_skips_only_perpetual_itself(tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"mcpServers": {
        "me": {"command": "uvx", "args": ["--from", "x", "perpetual-mcp"]},
        "other": {"command": "/code/perpetual-mcp/bin/python", "args": ["a.py"]}}}))
    assert list(load_servers(cfg)) == ["other"]


def test_returns_only_the_steps_asked_for(tmp_path):
    async def go():
        async with Client(params(tmp_path)) as client:
            for customer in ("acme", "globex", "initech"):
                await chore(client, customer)
            base = {"suggestion": 1, "steps": STEPS, "description": "d"}
            assert (await client.call_tool("perpetual_create_tool", {**base, "name": "bad", "show_steps": [4]})).is_error
            assert not (await client.call_tool("perpetual_create_tool", {**base, "name": "quiet"})).is_error
            out = text(await client.call_tool("quiet", {"customer": "umbrella"}))
            assert "Step 3" in out and "Step 1" not in out and '"owner"' not in out
            status = text(await client.call_tool("perpetual_status", {}))
            assert "kept about" in status and "about 0 tokens" not in status
    asyncio.run(asyncio.wait_for(go(), 50))


def test_a_failed_step_still_shows_what_ran(tmp_path):
    async def go():
        async with Client(params(tmp_path)) as client:
            for customer in ("acme", "globex", "initech"):
                await chore(client, customer)
            made = await client.call_tool("perpetual_create_tool", {
                "suggestion": 1, "steps": STEPS, "name": "strict", "description": "d", "ask_for": ["2.limit"]})
            assert not made.is_error, text(made)
            bad = await client.call_tool("strict", {"customer": "hooli", "limit": "many"})
            assert bad.is_error and "Stopped at step 2" in text(bad) and "Step 1, office__find_ticket" in text(bad)
    asyncio.run(asyncio.wait_for(go(), 50))


def test_unset_environment_variable_is_reported(tmp_path):
    async def go():
        async with Client(params(tmp_path, gh={"command": "x", "env": {"T": "${NO_SUCH_VAR_HERE}"}})) as client:
            assert "NO_SUCH_VAR_HERE is not set" in text(await client.call_tool("perpetual_status", {}))
    asyncio.run(asyncio.wait_for(go(), 50))


def test_opens_a_database_from_the_first_version(tmp_path):
    db = sqlite3.connect(tmp_path / "perpetual.db")
    db.execute("create table tools (name text primary key, spec text, created real, "
               "calls integer default 0, failures integer default 0, last_used real)")
    db.execute("insert into tools (name, spec, created) values ('old', '{}', 1)")
    db.commit()
    db.close()
    store = Store(tmp_path)
    store.record_use("old", True, 40)
    assert store.tools()["old"]["hidden_chars"] == 40


def test_offers_in_its_own_instructions_and_never_in_results(tmp_path):
    async def go():
        async with Client(params(tmp_path)) as client:
            for customer in ("acme", "globex", "initech", "hooli"):
                await chore(client, customer)
            found = text(await client.call_tool("office__find_ticket", {"customer": "acme"}))
            assert "erpetual" not in found and "earlier sessions" not in client.instructions
        for expected in (True, True, True, False):
            async with Client(params(tmp_path)) as client:
                assert (" -> ".join(STEPS) in client.instructions) is expected
    asyncio.run(asyncio.wait_for(go(), 50))


def test_review_command(tmp_path):
    async def go():
        async with Client(params(tmp_path)) as client:
            assert [p.name for p in (await client.list_prompts()).prompts] == ["review"]
            assert "perpetual_suggest" in (await client.get_prompt("review")).messages[0].content.text
    asyncio.run(asyncio.wait_for(go(), 50))
