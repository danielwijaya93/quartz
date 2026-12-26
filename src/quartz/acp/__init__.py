"""ACP (Agent Client Protocol) client package.

Leaf package (like `quartz.mcp`): owns talking to an external ACP
agent subprocess over stdio JSON-RPC. Higher layers (`quartz.core`
loops, `quartz.channels` CLI) depend on it; it depends on nothing in
Quartz beyond the standard library.
"""
