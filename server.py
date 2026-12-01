from MCPTools import mcp

print("verifier:", getattr(mcp, "_token_verifier", "MISSING"))
print("auth settings:", getattr(mcp.settings, "auth", "MISSING"))
print("defined in:", type(mcp).__module__, "| id:", id(mcp))

mcp.run(transport='streamable-http')