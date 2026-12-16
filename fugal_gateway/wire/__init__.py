"""Wire shapes: OpenAI Chat Completions and Anthropic Messages, in and out.

Pure translation. Nothing here talks to a supplier, a database or the ledger. The only
I/O is ``middleware.read_json`` (reads a request body) and the ASGI middleware.
"""
