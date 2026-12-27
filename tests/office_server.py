"""A small, made-up MCP server for the tests: tickets, notes and messages."""
from mcp.server import MCPServer
from mcp.types import ToolAnnotations

mcp = MCPServer("office")
READ = ToolAnnotations(read_only_hint=True)


@mcp.tool(annotations=READ)
def find_ticket(customer: str) -> dict:
    return {"ticket": {"id": f"TICKET-{sum(map(ord, customer))}", "customer": customer}, "status": "open"}


@mcp.tool(annotations=READ)
def ticket_history(ticket_id: str, limit: int = 5) -> dict:
    if not ticket_id.startswith("TICKET-"):
        raise ValueError("bad ticket id")
    return {"summary": f"History of {ticket_id}, last {limit}", "owner": "dana"}


@mcp.tool()
def post_note(channel: str, text: str) -> dict:
    return {"posted": True, "channel": channel, "text": text}


if __name__ == "__main__":
    mcp.run()
