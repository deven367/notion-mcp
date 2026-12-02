.PHONY: install test sync unfurl enrich transcribe serve digest-preview digest-send stats mcp

install:
	uv sync --extra dev --extra transcribe

test:
	uv run pytest -q

sync:
	uv run notion-mcp sync

unfurl:
	uv run notion-mcp unfurl

enrich:
	uv run notion-mcp enrich --provider codex --model gpt-6.2-sol

enrich-opus:
	uv run notion-mcp enrich --provider claude --model claude-opus-5-5

push-tags:
	uv run notion-mcp push-tags

transcribe:
	uv run notion-mcp transcribe

serve:
	uv run notion-mcp serve --host 127.0.0.1 --port 8765

digest-preview:
	uv run notion-mcp digest

digest-send:
	uv run notion-mcp digest --send

stats:
	uv run notion-mcp stats

mcp:
	uv run notion-mcp mcp
