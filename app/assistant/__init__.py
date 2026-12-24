"""Headless assistant interface of Manta Layers: a document service, a CLI and a local MCP server.

Nothing here opens a window or a network port. The package only reuses the editor's own model,
storage, rendering and export code: there is no second reader or writer of the .manta format.
"""
# Bumped when a tool, a parameter or a result changes in a way assistants or ReefKit Tools must notice.
CONTRACT_VERSION = 1
