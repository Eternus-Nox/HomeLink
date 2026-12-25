from mcp.server.mcpserver import MCPServer
s = MCPServer("lab")
@s.tool()
def add(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b
s.run(transport="streamable-http", host="192.168.77.1", port=3000)
