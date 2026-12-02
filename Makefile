.PHONY: install test sync unfurl enrich transcribe serve digest-preview digest-send stats mcp

install:
	uv sync --extra dev --extra transcribe

test:
	uv run pytest -q

sync:
	uv run unhoard sync

unfurl:
	uv run unhoard unfurl

enrich:
	uv run unhoard enrich --provider codex --model gpt-6.2-sol

enrich-opus:
	uv run unhoard enrich --provider claude --model claude-opus-5-5

push-tags:
	uv run unhoard push-tags

transcribe:
	uv run unhoard transcribe

serve:
	uv run unhoard serve --host 127.0.0.1 --port 8765

digest-preview:
	uv run unhoard digest

digest-send:
	uv run unhoard digest --send

stats:
	uv run unhoard stats

mcp:
	uv run unhoard mcp
