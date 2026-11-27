"""Local sandbox systems Hearth acts on: mock supplier portals, a bank and a mail server.

Agent tools never import this package; they reach it over HTTP through the egress
allowlist like any other system. Only the CLI starts it.
"""
