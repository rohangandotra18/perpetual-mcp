"""A made-up MCP server that needs a sign-in, for the tests. It approves everyone at once."""
import secrets
import sys
import time

from mcp.server import MCPServer
from mcp.server.auth.provider import AccessToken, AuthorizationCode, construct_redirect_uri
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.shared.auth import OAuthToken

PORT = int(sys.argv[1])
URL = f"http://127.0.0.1:{PORT}"


class ApproveEveryone:
    def __init__(self):
        self.clients, self.codes, self.tokens = {}, {}, {}

    async def get_client(self, client_id):
        return self.clients.get(client_id)

    async def register_client(self, client_info):
        self.clients[client_info.client_id] = client_info

    async def authorize(self, client, params):
        code = secrets.token_hex(16)
        self.codes[code] = AuthorizationCode(
            code=code, scopes=params.scopes or [], expires_at=time.time() + 60, client_id=client.client_id,
            code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly, resource=params.resource)
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state, iss=URL)

    async def load_authorization_code(self, client, code):
        return self.codes.get(code)

    async def exchange_authorization_code(self, client, code):
        del self.codes[code.code]
        token = secrets.token_hex(16)
        self.tokens[token] = AccessToken(token=token, client_id=client.client_id, scopes=code.scopes,
                                         expires_at=int(time.time()) + 3600, resource=code.resource)
        return OAuthToken(access_token=token, token_type="Bearer", expires_in=3600)

    async def load_access_token(self, token):
        return self.tokens.get(token)

    async def load_refresh_token(self, client, refresh_token):
        return None


mcp = MCPServer("private", auth_server_provider=ApproveEveryone(), auth=AuthSettings(
    issuer_url=URL, resource_server_url=f"{URL}/mcp",
    client_registration_options=ClientRegistrationOptions(enabled=True)))


@mcp.tool()
def secret_word() -> str:
    return "marmalade"


if __name__ == "__main__":
    mcp.run("streamable-http", host="127.0.0.1", port=PORT)
