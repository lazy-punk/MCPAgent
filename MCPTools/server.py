
import hmac
import os

from pydantic import AnyHttpUrl
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env"))


class ApiKeyVerifier(TokenVerifier):
    def __init__(self, api_key: str):
        self.api_key = api_key

    async def verify_token(self, token: str) -> AccessToken | None:
        if hmac.compare_digest(token, self.api_key):  # constant-time compare
            return AccessToken(token=token, client_id="api-key-client", scopes=["user"])
        return None


PUBLIC_URL = os.getenv("MCP_PUBLIC_URL", "http://localhost:8000")

mcp = FastMCP(
    name="mcp_tools",
    instructions="You are a helpful assistant that can answer questions and help with tasks.",
    host=os.getenv("MCP_HOST", "127.0.0.1"),
    port=int(os.getenv("MCP_PORT", "8000")),
    stateless_http=True,
    token_verifier=ApiKeyVerifier(os.environ["MCP_API_KEY"]),
    auth=AuthSettings(
            issuer_url=AnyHttpUrl(
                os.getenv("MCP_ISSUER_URL", PUBLIC_URL)
            ),
            resource_server_url=AnyHttpUrl(PUBLIC_URL),
            required_scopes=["user"],
        ),
)

print("AUTH ENABLED:", mcp._token_verifier is not None, flush=True)


# Import all tools to register them with MCP
# sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# from .tools.ping import *
# from .tools.trade import *
# from .tools.utils import *
# from .tools.weather import *
# from .tools.web_search import *
# from .tools.wiki import *
# from .tools.manga import *
from .tools import *

def run_server(transport: str = 'stdio'):
    """
    Run the MCP server with all tools loaded
    Args:
        transport (str): The transport to use ('streamable-http' or 'stdio')
    """
    print("Starting MCP server with the following tools:")
    # tools = mcp.list_tools()
    # for tool in tools:
    #     print(f"- {tool.name}")
    
    mcp.run(transport=transport)

if __name__ == "__main__":
    run_server("streamable-http")