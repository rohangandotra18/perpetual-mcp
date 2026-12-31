"""The MCP server: passes calls to your other MCP servers, logs them, and serves compiled tools."""
import argparse
import asyncio
import json
import os
import re
import sys
import uuid
from pathlib import Path

import mcp.types as t
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.stdio import stdio_server

from . import miner
from .connect import NeedsSignIn, is_perpetual, open_client, root_cause, sign_in
from .store import Store

START_TIMEOUT, MAX_STEP_TEXT, MAX_NAME = 25, 8_000, 48  # 48 leaves room for a client's own prefix
OFFER_CALLS, OFFER_SESSIONS = 2_000, 3  # how much log to check at startup; how many sessions hear about a sequence

INSTRUCTIONS = """Perpetual passes calls through to the user's other MCP servers and remembers them.
When the same steps have been repeated at least 3 times, perpetual_suggest shows them and
perpetual_create_tool turns them into one tool. Show the user the steps and the fixed values, and
get their agreement, before creating a tool. After finishing a multi-step chore you have done before,
check perpetual_suggest. Prefer an existing compiled tool over repeating its steps."""


REVIEW = t.Prompt(name="review", description="See which steps you keep repeating, and combine them into one tool")


def text_result(text, error=False):
    return t.CallToolResult(content=[t.TextContent(type="text", text=text)], is_error=error)


def output_of(result):
    """A tool result as plain data, so later steps can read values out of it."""
    if result.structured_content is not None:
        return result.structured_content
    text = "\n".join(c.text for c in result.content if isinstance(c, t.TextContent))
    try:
        data = json.loads(text)
        return data if isinstance(data, (dict, list)) else {"text": text}
    except ValueError:
        return {"text": text}


def own_tools():
    def tool(name, description, props=None, required=(), **hints):
        return t.Tool(name=name, description=description, annotations=t.ToolAnnotations(**hints),
                      input_schema={"type": "object", "properties": props or {}, "required": list(required)})
    return [
        tool("perpetual_suggest", "List sequences of tool calls that were repeated 3 or more times and could become "
             "one tool. Shows each step, what stays fixed and what would be an input. Changes nothing.",
             read_only_hint=True),
        tool("perpetual_create_tool", "Turn a suggestion into a new tool, available right away. Show the user the "
             "steps and fixed values first, and only call this once they agree.",
             {"suggestion": {"type": "integer", "description": "Number from perpetual_suggest"},
              "steps": {"type": "array", "items": {"type": "string"},
                        "description": "The step names of that suggestion, in order, copied from perpetual_suggest"},
              "name": {"type": "string", "description": "snake_case name, such as weekly_status_report"},
              "description": {"type": "string", "description": "What the tool does and when to use it"},
              "ask_for": {"type": "array", "items": {"type": "string"},
                          "description": "Fixed values to make inputs instead, such as '2.since' for argument "
                                         "'since' of step 2. Use this for dates."},
              "show_steps": {"type": "array", "items": {"type": "integer"},
                             "description": "Step numbers whose results the tool returns. Default: only the last. "
                                            "Add a step if its result is needed to answer the user."}},
             ("suggestion", "steps", "name", "description"), read_only_hint=False, destructive_hint=False),
        tool("perpetual_delete_tool", "Delete a compiled tool.", {"name": {"type": "string"}}, ("name",),
             read_only_hint=False, destructive_hint=True),
        tool("perpetual_status", "Show connected servers, compiled tools and how often each was used.",
             read_only_hint=True),
        tool("perpetual_forget", "Delete the whole log of past tool calls. Compiled tools stay.",
             read_only_hint=False, destructive_hint=True),
    ]


class Perpetual:
    def __init__(self, servers: dict, store: Store):
        self.store, self.session_id = store, uuid.uuid4().hex
        self.clients, self.errors, self.routes = {}, {}, {}  # routes: public name -> (server, tool)
        self.servers, self.stop = servers, asyncio.Event()
        self.ready = {name: asyncio.Event() for name in servers}
        self.own = {tool.name: tool for tool in own_tools()}
        self.client_session, self.known = None, set(store.tools())
        self.mcp = Server("perpetual", version="0.3.0", instructions=INSTRUCTIONS + self.offers(),
                          on_list_tools=self.on_list, on_call_tool=self.on_call,
                          on_list_prompts=self.on_list_prompts, on_get_prompt=self.on_get_prompt)

    # ---- the user's other servers ----

    async def connect(self, name, cfg):
        """Each server lives in its own task, so one that breaks cannot take the others down."""
        try:
            async with open_client(cfg, self.store.home) as client:
                cursor = None
                while True:
                    page = await client.list_tools(cursor=cursor)
                    for tool in page.tools:
                        public = re.sub(r"[^A-Za-z0-9_-]", "_", f"{name}__{tool.name}")
                        if len(public) > MAX_NAME:
                            public = public[:MAX_NAME - 7] + "_" + uuid.uuid5(uuid.NAMESPACE_OID, public).hex[:6]
                        self.routes[public] = (name, tool)
                    cursor = page.next_cursor
                    if not cursor:
                        break
                self.clients[name] = client
                self.ready[name].set()
                await self.stop.wait()
        except Exception as e:  # noqa: BLE001
            e = root_cause(e)
            self.errors[name] = (f"needs a sign-in. Run: perpetual-mcp login {name}" if isinstance(e, NeedsSignIn)
                                 else f"{type(e).__name__}: {e}")
            print(f"[perpetual] {name}: {self.errors[name]}", file=sys.stderr, flush=True)
        finally:
            self.clients.pop(name, None)
            self.ready[name].set()

    async def wait_ready(self):
        if self.ready:
            await asyncio.wait([asyncio.ensure_future(e.wait()) for e in self.ready.values()], timeout=START_TIMEOUT)

    async def forward(self, public, args):
        server, tool = self.routes[public]
        if server not in self.clients:
            return text_result(f"The '{server}' server is not connected: {self.errors.get(server, 'stopped')}", True)
        try:
            return await self.clients[server].call_tool(tool.name, args)
        except Exception as e:  # noqa: BLE001
            return text_result(f"{server} failed: {e}", True)

    # ---- MCP handlers ----

    async def on_list(self, ctx, params):
        self.client_session = ctx.session
        await self.wait_ready()
        passed = [tool.model_copy(update={"name": name}) for name, (_, tool) in self.routes.items()]
        return t.ListToolsResult(tools=[*self.own.values(), *map(self.compiled_tool, self.store.tools().items()), *passed])

    async def on_list_prompts(self, ctx, params):
        return t.ListPromptsResult(prompts=[REVIEW])

    async def on_get_prompt(self, ctx, params):
        if params.name != REVIEW.name:
            raise ValueError(f"Unknown prompt: {params.name}")
        return t.GetPromptResult(messages=[t.PromptMessage(role="user", content=t.TextContent(type="text", text=(
            "Call perpetual_suggest and show me which steps I keep repeating: what stays fixed, what I would type in, "
            "and whether any step sends, changes or deletes something. Say which are worth combining. "
            "Don't create a tool until I pick one.")))])

    def compiled_tool(self, item):
        name, row = item
        spec = row["spec"]
        hints = [getattr(self.routes[s["tool"]][1], "annotations", None) if s["tool"] in self.routes else None
                 for s in spec["steps"]]
        read_only = all(h and h.read_only_hint for h in hints)
        steps = " -> ".join(s["tool"] for s in spec["steps"])
        return t.Tool(
            name=name, description=f"{spec['description']}\n\nRuns in one call: {steps}",
            input_schema={"type": "object", "properties": {k: v["schema"] for k, v in spec["inputs"].items()},
                          "required": [k for k, v in spec["inputs"].items() if v["required"]]},
            annotations=t.ToolAnnotations(
                read_only_hint=read_only,
                destructive_hint=not read_only and any(
                    not h or (not h.read_only_hint and h.destructive_hint is not False) for h in hints)))

    async def on_call(self, ctx, params):
        self.client_session = ctx.session
        await self.wait_ready()
        name, args = params.name, params.arguments or {}
        if name in self.own:
            try:
                return await getattr(self, name)(**args)
            except (TypeError, ValueError) as e:
                return text_result(str(e), True)
        compiled = self.store.tools().get(name)
        if compiled:
            result, hidden_chars = await self.run_compiled(compiled["spec"], args)
            self.store.record_use(name, not result.is_error, hidden_chars)
            return result
        if name not in self.routes:
            return text_result(f"Unknown tool: {name}", True)
        result = await self.forward(name, args)
        self.store.log(self.session_id, name, args, output_of(result), not result.is_error)
        return result

    def offers(self):
        """Repeated steps to mention, as part of this server's own instructions.

        Never put this in another server's result: agents rightly read that as a prompt injection."""
        servers = tuple(re.sub(r"[^A-Za-z0-9_-]", "_", f"{name}__") for name in self.servers)
        calls = self.store.calls(limit=OFFER_CALLS)
        schemas = {c["tool"]: {} for c in calls if c["tool"].startswith(servers)}
        lines = []
        for s in miner.suggest(calls, schemas, [r["spec"] for r in self.store.tools().values()])[:3]:
            steps = [step["tool"] for step in s["steps"]]
            if self.store.count_offer(steps) <= OFFER_SESSIONS:
                lines.append(f"- {' -> '.join(steps)} (repeated {s['repeats']} times)")
        if not lines:
            return ""
        return ("\n\nSteps from earlier sessions that could become one tool:\n" + "\n".join(lines) +
                "\nAfter finishing the user's request, mention this once and offer to show them with perpetual_suggest.")

    async def run_compiled(self, spec, given):
        """Run every step. Returns the result and how many characters of step output were left out of it."""
        missing = [k for k, v in spec["inputs"].items() if v["required"] and k not in given]
        if missing:
            return text_result(f"Missing input: {', '.join(missing)}", True), 0
        outputs, report, content, hidden_chars = [], [], [], 0
        show = spec.get("show", range(1, len(spec["steps"]) + 1))  # tools made before 0.2 show every step

        def stopped(why):
            done = "\n\n".join(report) or "No step ran."
            return text_result(f"Stopped at step {len(outputs) + 1} of {len(spec['steps'])}: {why}\n"
                               f"Steps already done were not undone.\n\n{done}", True), 0

        for n, step in enumerate(spec["steps"], 1):
            if step["tool"] not in self.routes:
                return stopped(f"{step['tool']} is not available")
            args = {}
            for key, src in step["args"].items():
                if "value" in src:
                    args[key] = src["value"]
                elif "input" in src:
                    if src["input"] in given:
                        args[key] = given[src["input"]]
                    elif "default" in spec["inputs"][src["input"]]:
                        args[key] = spec["inputs"][src["input"]]["default"]
                else:
                    args[key] = miner.read(outputs[src["from_step"]], src)
                    if args[key] is miner.MISSING:
                        where = ".".join(map(str, src["path"]))
                        return stopped(f"step {src['from_step'] + 1} returned no '{where}' to use as '{key}'")
            result = await self.forward(step["tool"], args)
            text = "\n".join(c.text for c in result.content if isinstance(c, t.TextContent))
            if result.is_error:
                return stopped(text)
            outputs.append(output_of(result))
            if n in show:
                content += [t.TextContent(type="text", text=f"Step {n}, {step['tool']}:"), *result.content]
            else:
                hidden_chars += len(text)
            if len(text) > MAX_STEP_TEXT:
                text = text[:MAX_STEP_TEXT] + " [cut]"
            report.append(f"Step {n}, {step['tool']}:\n{text}")  # only shown if a later step fails
        if len(show) < len(spec["steps"]):
            content.insert(0, t.TextContent(type="text", text=f"All {len(spec['steps'])} steps ran."))
        return t.CallToolResult(content=content), hidden_chars

    # ---- Perpetual's own tools ----

    def suggestions(self):
        schemas = {name: tool.input_schema or {} for name, (_, tool) in self.routes.items()}
        return miner.suggest(self.store.calls(), schemas, [r["spec"] for r in self.store.tools().values()])

    async def perpetual_suggest(self):
        found = self.suggestions()
        if not found:
            return text_result("Nothing has been repeated 3 times yet.")
        out = []
        for i, s in enumerate(found, 1):
            lines = [f"Suggestion {i}, repeated {s['repeats']} times:"]
            for n, step in enumerate(s["steps"], 1):
                lines.append(f"  {n}. {step['tool']}")
                for key, src in step["args"].items():
                    if "value" in src:
                        lines.append(f"       {key}: always {json.dumps(src['value'])}")
                    elif "input" in src:
                        lines.append(f"       {key}: input '{src['input']}'")
                    else:
                        lines.append(f"       {key}: from step {src['from_step'] + 1}, {'.'.join(map(str, src['path']))}"
                                     + (", without its #section" if src.get("drop_section") else ""))
            out.append("\n".join(lines))
        return text_result("\n\n".join(out))

    async def perpetual_create_tool(self, suggestion, steps, name, description, ask_for=(), show_steps=()):
        found = self.suggestions()
        if not 1 <= suggestion <= len(found):
            raise ValueError("No such suggestion. Call perpetual_suggest again.")
        spec = found[suggestion - 1]
        if [s["tool"] for s in spec["steps"]] != list(steps):
            raise ValueError("The suggestions changed since you listed them. Call perpetual_suggest again.")
        if not re.fullmatch(r"[a-z][a-z0-9_]{2,40}", name):
            raise ValueError("name must be snake_case, 3 to 41 characters")
        if name in self.own or name in self.routes or name in self.store.tools():
            raise ValueError(f"A tool named {name} already exists")
        count = len(spec["steps"])
        if not all(isinstance(n, int) and 1 <= n <= count for n in show_steps):
            raise ValueError(f"show_steps must be step numbers from 1 to {count}")
        spec["show"] = sorted(set(show_steps)) or [count]
        for item in ask_for:
            n, _, key = item.partition(".")
            step = spec["steps"][int(n) - 1] if n.isdigit() and 1 <= int(n) <= len(spec["steps"]) else None
            if not step or "value" not in step["args"].get(key, {}):
                raise ValueError(f"'{item}' is not a fixed value in this suggestion")
            label = key if key not in spec["inputs"] else f"{key}_{n}"
            schema = miner.plain_schema(self.routes[step["tool"]][1].input_schema or {}, key)
            spec["inputs"][label] = {"schema": schema, "required": False, "default": step["args"][key]["value"]}
            step["args"][key] = {"input": label}
        self.store.add_tool(name, {**spec, "description": description})
        await self.announce()
        return text_result(f"Created {name}. It runs {len(spec['steps'])} steps in one call and is available now.")

    async def perpetual_delete_tool(self, name):
        if not self.store.delete_tool(name):
            raise ValueError(f"No compiled tool named {name}")
        await self.announce()
        return text_result(f"Deleted {name}.")

    async def perpetual_status(self):
        lines = [f"{n}: " + ("connected" if n in self.clients else self.errors.get(n, "still starting"))
                 for n in self.servers] or ["No servers configured."]
        for name, row in self.store.tools().items():
            lines.append(f"{name}: {len(row['spec']['steps'])} steps, used {row['calls']} times, {row['failures']} failed, "
                         f"kept about {row['hidden_chars'] // 4:,} tokens of step output out of the conversation")
        return text_result("\n".join(lines))

    async def perpetual_forget(self):
        return text_result(f"Deleted {self.store.forget_calls()} logged calls.")

    # ---- telling clients about new tools ----

    async def announce(self):
        self.known = set(self.store.tools())
        if self.client_session:
            try:
                await self.client_session.send_tool_list_changed()
            except Exception as e:  # noqa: BLE001
                print(f"[perpetual] could not announce tools: {e}", file=sys.stderr)

    async def watch(self):
        """Another session may create a tool. Tell this session's client about it."""
        while True:
            await asyncio.sleep(2)
            if set(self.store.tools()) != self.known:
                await self.announce()

    async def run_with(self, serve):
        """Connect everything, run serve(), then shut down cleanly."""
        tasks = [asyncio.create_task(self.connect(n, c)) for n, c in self.servers.items()]
        watcher = asyncio.create_task(self.watch())
        try:
            return await serve()
        finally:
            watcher.cancel()
            self.stop.set()
            await asyncio.wait(tasks, timeout=5) if tasks else None


def load_servers(path: Path):
    if not path.exists():
        print(f"[perpetual] no config at {path}; starting with no servers", file=sys.stderr)
        return {}
    servers = json.loads(path.read_text()).get("mcpServers", {})
    # Never start Perpetual inside itself.
    return {n: c for n, c in servers.items() if not is_perpetual(c)}


async def main(config: Path, home: Path):
    app = Perpetual(load_servers(config), Store(home))

    async def serve():
        async with stdio_server() as (read, write):
            await app.mcp.run(read, write, app.mcp.create_initialization_options(NotificationOptions(tools_changed=True)))
    await app.run_with(serve)


def cli():
    home = Path(os.environ.get("PERPETUAL_HOME", "~/.perpetual")).expanduser()
    p = argparse.ArgumentParser(prog="perpetual-mcp", description="MCP server that turns repeated tool calls into new tools")
    p.add_argument("--config", type=Path, default=home / "config.json", help="JSON file with an mcpServers section")
    sub = p.add_subparsers(dest="command", title="commands", description="With no command, it runs as an MCP server.")
    sub.add_parser("setup", help="move the servers you already use behind Perpetual").add_argument(
        "--yes", action="store_true", help="don't ask before making the changes")
    sub.add_parser("undo", help="put everything back the way it was before setup")
    sub.add_parser("login", help="sign in to a server in your browser").add_argument("server")
    args = p.parse_args()
    if not args.command:
        return asyncio.run(main(args.config.expanduser(), home))
    from . import setup
    try:
        if args.command == "setup":
            code = asyncio.run(setup.setup(Path.home(), home, args.yes))
        elif args.command == "undo":
            code = setup.undo(Path.home(), home)
        else:
            servers = load_servers(args.config.expanduser())
            if args.server not in servers:
                raise ValueError(f"No server named {args.server}. You have: {', '.join(servers) or 'none'}")
            asyncio.run(sign_in(servers[args.server], home))
            print(f"Signed in to {args.server}. Restart your agent to use it.")
            code = 0
    except KeyboardInterrupt:
        code = 130
    except Exception as e:  # noqa: BLE001
        print(f"Error: {root_cause(e)}", file=sys.stderr)
        code = 1
    sys.exit(code)
