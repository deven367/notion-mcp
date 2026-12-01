# AGENTS.md — notion-mcp

> Readwise-style bookmark triage dashboard, Fri–Sat–Sun push email digest, and MCP server for Notion bookmark databases (Tweetsmash schema).

## Working Rules
1. **Never commit secrets or personal state:** Keep `~/.config/notion-mcp/notion.env`, `~/.config/notion-mcp/config.toml`, OpenMail env files, and `~/.local/state/notion-mcp/bookmarks.sqlite3` strictly outside Git. Never print API keys in logs or stdout.
2. **Safe Notion write-back only:** Only write to the existing **`Done Reading?`** (`Done` / `Pending`) and **`Tags`** (multi-select) properties in Notion so upstream bookmark exporters stay unaffected. Local review states (`deep_read`, `snoozed`, `archived`, `user_note`, `tldr`, `signal_score`) live exclusively in SQLite.
3. **Email safety:** `notion-mcp digest` defaults to dry-run preview (`status = preview`). Only pass `--send` when explicitly sending, always with a per-date idempotency key (`notion-bookmark-digest-YYYY-MM-DD`).
4. **Verification:** Run `uv run pytest -q` after changes and validate any inline JS in `src/notion_mcp/static/index.html` with `node --check`.
