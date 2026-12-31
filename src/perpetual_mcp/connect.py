"""Connecting to the user's other MCP servers, including ones that need a browser sign-in."""
import os
import re
from pathlib import Path

import httpx2
from mcp import Client, StdioServerParameters
from mcp.client.oauth import AuthorizationRequiredError as NeedsSignIn
from mcp.client.oauth import BrowserAuth, FileOAuthStore, OAuthApp
from mcp.client.streamable_http import streamable_http_client

VARIABLE = re.compile(r"\$\{(\w+)(?::-([^}]*))?\}")


def expand(value):
    """Fill ${NAME} and ${NAME:-default} from the environment, so secrets can stay out of the config file."""
    def fill(m):
        if m[1] in os.environ:
            return os.environ[m[1]]
        if m[2] is None:
            raise ValueError(f"environment variable {m[1]} is not set")
        return m[2]
    if isinstance(value, str):
        return VARIABLE.sub(fill, value)
    if isinstance(value, dict):
        return {k: expand(v) for k, v in value.items()}
    return [expand(v) for v in value] if isinstance(value, list) else value


def is_perpetual(cfg):
    return "perpetual-mcp" in [Path(str(x)).name for x in [cfg.get("command"), *cfg.get("args", [])]]


def root_cause(e):
    while isinstance(e, BaseExceptionGroup):
        e = e.exceptions[0]
    return e


def store(home: Path):
    return FileOAuthStore(home, encryption_key=None)  # the file is readable only by the user


def open_client(cfg, home: Path):
    if not isinstance(cfg, dict):
        return Client(cfg)  # an in-process server
    if cfg.get("url"):
        url = expand(cfg["url"])
        if cfg.get("headers"):
            return Client(streamable_http_client(url, http_client=httpx2.AsyncClient(headers=expand(cfg["headers"]))))
        # No authorization handler: a background server must never open a browser by itself. It raises NeedsSignIn.
        return Client(url, auth=OAuthApp("Perpetual", store=store(home)).auth(url, user_id="local"))
    return Client(StdioServerParameters(command=expand(cfg["command"]), args=expand(cfg.get("args", [])),
                                        env={**os.environ, **expand(cfg.get("env", {}))}, cwd=cfg.get("cwd")))


async def sign_in(cfg, home: Path, open_url=None):
    if not cfg.get("url"):
        raise ValueError("only servers with a url use a browser sign-in")
    await BrowserAuth("Perpetual", store=store(home), open_url=open_url).for_server(expand(cfg["url"])).authorize()
