"""Setup, undo and sign-in, always in a temporary home folder."""
import asyncio
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx2
import pytest

from perpetual_mcp import setup
from perpetual_mcp.connect import expand, open_client, sign_in

HERE = Path(__file__).parent
OFFICE = {"command": sys.executable, "args": [str(HERE / "office_server.py")]}
BROKEN = {"command": "/no/such/program"}
ENTRY = {"command": "uvx", "args": ["--from", "x", "perpetual-mcp"]}


@pytest.fixture
def homes(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    user, home = tmp_path / "user", tmp_path / "perpetual"
    paths = setup.apps(user)
    save(paths["Claude Code"], {"numStartups": 7, "mcpServers": {"office": OFFICE, "broken": BROKEN}})
    save(paths["Cursor"], {"mcpServers": {"office": OFFICE, "other": {**OFFICE, "env": {"A": "1"}}}})
    return user, home, paths


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def load(path):
    return json.loads(path.read_text())


def run(user, home, yes=True):
    return asyncio.run(setup.setup(user, home, yes, ENTRY))


def test_moves_only_working_servers_and_undo_restores_them(homes):
    user, home, paths = homes
    before = {app: load(p) for app, p in paths.items() if p.exists()}
    assert run(user, home) == 0
    code = load(paths["Claude Code"])
    assert code["numStartups"] == 7 and code["mcpServers"] == {"broken": BROKEN, "perpetual": ENTRY}
    assert load(paths["Cursor"])["mcpServers"] == {"perpetual": ENTRY}
    assert set(load(home / "config.json")["mcpServers"]) == {"office", "other"}
    assert not paths["Claude Desktop"].exists()
    assert (home / "config.json").stat().st_mode & 0o077 == 0 or sys.platform == "win32"

    assert run(user, home) == 0  # running it twice changes nothing
    assert load(paths["Claude Code"]) == code
    code["mcpServers"]["added_later"] = BROKEN
    save(paths["Claude Code"], code)
    assert setup.undo(user, home) == 0
    before["Claude Code"]["mcpServers"]["added_later"] = BROKEN
    assert {app: load(p) for app, p in paths.items() if p.exists()} == before
    assert load(home / "config.json")["mcpServers"] == {}
    assert setup.undo(user, home) == 1


def test_changes_nothing_without_a_yes(homes, monkeypatch):
    user, home, paths = homes
    before = paths["Claude Code"].read_text()
    monkeypatch.setattr("builtins.input", lambda _: "")
    assert run(user, home, yes=False) == 1
    assert paths["Claude Code"].read_text() == before and not (home / "config.json").exists()


def test_same_name_different_server_stays_where_it_is(homes):
    user, home, paths = homes
    different = {**OFFICE, "env": {"B": "2"}}
    save(paths["Cursor"], {"mcpServers": {"office": different}})
    assert run(user, home) == 0
    assert load(paths["Cursor"])["mcpServers"] == {"office": different, "perpetual": ENTRY}
    assert load(home / "config.json")["mcpServers"] == {"office": OFFICE}


def test_a_settings_file_it_cannot_read_stops_it(homes):
    user, home, paths = homes
    paths["Cursor"].write_text("{not json")
    before = paths["Claude Code"].read_text()
    with pytest.raises(ValueError):
        run(user, home)
    assert paths["Claude Code"].read_text() == before


def test_variables(monkeypatch):
    monkeypatch.setenv("PERPETUAL_TEST_SET", "yes")
    assert expand(["${PERPETUAL_TEST_SET}", "${PERPETUAL_TEST_UNSET:-no}/x"]) == ["yes", "no/x"]
    with pytest.raises(ValueError):
        expand("${PERPETUAL_TEST_UNSET}")


def test_browser_sign_in(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = subprocess.Popen([sys.executable, str(HERE / "signin_server.py"), str(port)], stderr=subprocess.DEVNULL)
    cfg = {"url": f"http://127.0.0.1:{port}/mcp"}

    async def browser(url):
        async def visit():
            async with httpx2.AsyncClient(follow_redirects=True) as http:
                await http.get(url)
        browser.task = asyncio.create_task(visit())

    async def go():
        assert await setup.test(cfg, tmp_path) == ("sign-in", "needs a browser sign-in")
        await sign_in(cfg, tmp_path, browser)
        async with open_client(cfg, tmp_path) as client:  # a new connection uses the saved sign-in
            assert (await client.call_tool("secret_word", {})).content[0].text == "marmalade"
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        asyncio.run(asyncio.wait_for(go(), 40))
        assert (tmp_path / "oauth.sqlite3").stat().st_mode & 0o077 == 0 or sys.platform == "win32"
    finally:
        server.terminate()
        server.wait()
