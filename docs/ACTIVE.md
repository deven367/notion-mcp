# ACTIVE — notion-mcp

- **Status:** Core stack implemented, tested (`uv run pytest -q`), and published as a public repository.
- **Components:**
  - Incremental Notion sync + recursive Tweetsmash callout/thread parser (`src/notion_mcp/notion_sync.py`)
  - Local SQLite + FTS5 cache (`src/notion_mcp/db.py`)
  - External link unfurler for arXiv, HuggingFace Papers, alphaXiv, GitHub, and articles (`src/notion_mcp/unfurl.py`)
  - Batch LLM enrichment via Codex CLI (`gpt-6.2-sol`) or Claude Code CLI (`claude-opus-5-5`) (`src/notion_mcp/enrich.py`)
  - Readwise-style local triage dashboard with keyboard shortcuts and reader font switcher (`src/notion_mcp/web.py`, `src/notion_mcp/static/index.html`)
  - Weekend (Fri–Sat–Sun) HTML/Markdown digest builder + optional OpenMail delivery (`src/notion_mcp/curation.py`)
  - Stdio MCP server (`src/notion_mcp/mcp_server.py`)

## Next Ideas
1. Support custom Notion property-name mapping in `config.toml` for non-Tweetsmash bookmark databases.
2. Add optional webhook / one-click email triage links when running behind a private tunnel (e.g. Tailscale).
3. Add semantic embeddings alongside FTS5 for conceptual search across bookmarks.
