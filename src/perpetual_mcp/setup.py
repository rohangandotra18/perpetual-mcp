"""Move the MCP servers you already have behind Perpetual, and put them back with undo."""
import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from .connect import NeedsSignIn, is_perpetual, open_client, root_cause, sign_in

SOURCE = "git+https://github.com/rohangandotra18/perpetual-mcp"
TEST_TIMEOUT = 40


def apps(user_home: Path):
    """Where each app keeps the servers that apply to all your projects."""
    desktop = {"darwin": user_home / "Library/Application Support/Claude",
               "win32": Path(os.environ.get("APPDATA", user_home / "AppData/Roaming")) / "Claude"}
    return {"Claude Code": Path(os.environ.get("CLAUDE_CONFIG_DIR", user_home)) / ".claude.json",
            "Claude Desktop": desktop.get(sys.platform, user_home / ".config/Claude") / "claude_desktop_config.json",
            "Cursor": user_home / ".cursor/mcp.json"}


def read(path: Path):
    text = path.read_text() if path.exists() else ""
    data = json.loads(text) if text.strip() else {}
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers", {}), dict):
        raise ValueError(f"{path} is not in the expected format")
    return data


def write(path: Path, data):
    """Replace the file in one step, readable only by you, so a crash cannot leave half a file."""
    path = path.resolve()  # keep a symlink pointing at the real file
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def perpetual_entry():
    uvx = shutil.which("uvx")
    if not uvx:
        raise ValueError("uvx was not found. Install uv first: https://docs.astral.sh/uv/")
    return {"command": uvx, "args": ["--from", SOURCE, "perpetual-mcp"]}


async def test(cfg, home):
    """What happens when Perpetual connects to this server: (state, detail)."""
    try:
        async with asyncio.timeout(TEST_TIMEOUT):
            async with open_client(cfg, home) as client:
                return "works", f"{len((await client.list_tools()).tools)} tools"
    except TimeoutError:
        return "failed", f"no answer in {TEST_TIMEOUT} seconds"
    except Exception as e:  # noqa: BLE001
        e = root_cause(e)
        return ("sign-in", "needs a browser sign-in") if isinstance(e, NeedsSignIn) else ("failed", str(e) or type(e).__name__)


def ask(question):
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


async def setup(user_home: Path, home: Path, yes=False, entry=None):
    entry = entry or perpetual_entry()
    config, record = home / "config.json", home / "setup.json"
    mine = read(config).get("mcpServers", {})
    found, order = {}, []  # found: app -> {name: cfg}
    for app, path in apps(user_home).items():
        if path.exists():
            found[app] = {n: c for n, c in read(path).get("mcpServers", {}).items() if not is_perpetual(c)}
            order += [(app, n, c) for n, c in found[app].items()]
    if not found:
        print("No Claude Code, Claude Desktop or Cursor settings were found.")
        return 1
    if order:
        print(f"Testing {len(order)} server(s)...")
    results = await asyncio.gather(*(test(c, home) for _, _, c in order))

    move, planned = {app: {} for app in found}, dict(mine)
    for (app, name, cfg), (state, detail) in zip(order, results):
        if state == "sign-in" and not yes and ask(f"  {name} ({app}) needs a browser sign-in. Sign in now?"):
            try:
                await sign_in(cfg, home)
                state, detail = await test(cfg, home)
            except Exception as e:  # noqa: BLE001
                detail = f"sign-in failed: {root_cause(e)}"
        if state == "works" and planned.get(name, cfg) != cfg:
            state, detail = "failed", "Perpetual already has a different server with this name"
        if state == "works":
            move[app][name] = planned[name] = cfg
        print(f"  {'move' if state == 'works' else 'leave'}  {name} ({app}): {detail}")

    print("\nThis will:")
    for app, path in apps(user_home).items():
        if app in found:
            print(f"  - add Perpetual to {app}" + (f" and move {len(move[app])} server(s) behind it" if move[app] else ""))
    if any(move.values()):
        print("  - make moved servers available in every app listed above")
        print("  - change moved tool names, so any 'always allow' choices for them have to be made again")
    print("Undo it any time with: perpetual-mcp undo")
    if not yes and not ask("Go ahead?"):
        print("Nothing was changed.")
        return 1

    # Save what moved before touching any app, so undo works even if this stops halfway.
    done = read(record)
    for app, servers in move.items():
        done[app] = {**done.get(app, {}), **servers}
    write(record, done)
    write(config, {**read(config), "mcpServers": planned})
    for app, path in apps(user_home).items():
        if app in found:
            data = read(path)  # read again: the app may have saved something since
            left = {n: c for n, c in data.get("mcpServers", {}).items() if move[app].get(n) != c and not is_perpetual(c)}
            write(path, {**data, "mcpServers": {**left, "perpetual": entry}})
    print("\nDone. Restart the apps listed above to use it.")
    return 0


def undo(user_home: Path, home: Path):
    config, record = home / "config.json", home / "setup.json"
    done = read(record)
    if not done:
        print("Nothing to undo.")
        return 1
    returned = {}
    for app, path in apps(user_home).items():
        if app in done:
            data = read(path)
            kept = {n: c for n, c in data.get("mcpServers", {}).items() if not is_perpetual(c)}
            write(path, {**data, "mcpServers": {**done[app], **kept}})
            returned.update(done[app])
            print(f"{app}: removed Perpetual and put back {len(done[app])} server(s)")
    data = read(config)
    write(config, {**data, "mcpServers": {n: c for n, c in data.get("mcpServers", {}).items() if returned.get(n) != c}})
    record.unlink()
    print("Your call log and combined tools are still in", home)
    return 0
