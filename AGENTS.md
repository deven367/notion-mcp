# AGENTS.md — unhoard (`unhoard-cli`)

> Standing maintenance instructions for agents working on **`unhoard`** — a Readwise-style bookmark triage dashboard, Fri–Sat–Sun push email digest, >30 min local video transcriber/summarizer, and stdio MCP server for Notion bookmark databases (Tweetsmash schema).
>
> - **Repository (public):** `https://github.com/deven367/unhoard`
> - **PyPI package:** `unhoard-cli` (`https://pypi.org/project/unhoard-cli/`) — installs CLI command `unhoard`

---

## Maintenance Loop: Track → Fix → Release

Every bug fix or improvement follows this three-step lifecycle:

### 1. Track
- Log bugs, UX rough edges, and planned improvements as **GitHub Issues** on `deven367/unhoard` (`gh issue create` / `create_issue`) so work is traceable across sessions.
- Keep [`docs/ACTIVE.md`](docs/ACTIVE.md) updated with the latest released version, active bugs/priorities, and next actions.

### 2. Fix & Verify
- Keep changes minimal, cohesive, and covered by regression tests in [`tests/test_core.py`](tests/test_core.py).
- Before committing, run the full verification checklist:
  1. **Unit & API tests:** `uv run pytest -q`
  2. **Inline JS syntax check** (whenever `src/unhoard/static/index.html` changes): extract `<script>` and run `node --check`.
  3. **Public-repo privacy audit:** verify zero personal emails, Notion database IDs, API tokens, Tailscale URLs, or hardcoded home paths entered tracked files.
  4. **Local runtime verification:** restart `unhoard-web.service` (if installed) and verify `http://127.0.0.1:8765/api/stats` responds cleanly.
- Reference the issue in the commit message (e.g. `fix: ... (#12)`).

### 3. Release
- Bump version in **both** [`pyproject.toml`](pyproject.toml) (`version = "X.Y.Z"`) and [`src/unhoard/__init__.py`](src/unhoard/__init__.py) (`__version__ = "X.Y.Z"`) using SemVer (`0.1.x` for bug fixes, `0.x.0` for new features).
- Refresh lockfile (`uv sync --extra dev --extra transcribe`), update [`docs/ACTIVE.md`](docs/ACTIVE.md), and commit the release prep.
- Push `main` and an annotated Git tag `vX.Y.Z`:
  ```bash
  git tag -a vX.Y.Z -m "unhoard-cli vX.Y.Z"
  git push origin main --tags
  ```
- [`.github/workflows/publish.yml`](.github/workflows/publish.yml) automatically verifies tag/version parity, runs pytest + inline JS syntax checks, builds wheel/sdist, publishes `unhoard-cli` to PyPI via OIDC Trusted Publishing (`pypi` environment), and creates the GitHub Release with attached dists. *(Fallback manual publish if ever needed: `rm -rf dist && uv build && uv publish dist/*`.)*
- After the workflow succeeds, verify live and close resolved GitHub issues:
  ```bash
  uvx --from "unhoard-cli==X.Y.Z" unhoard --help
  ```

---

## Invariants & Safety Rules
1. **Public repo — zero secrets or personal data:** Never commit `~/.config/unhoard/notion.env`, `~/.config/unhoard/config.toml`, OpenMail env files, or `~/.local/state/unhoard/bookmarks.sqlite3`. Never print API keys in logs or stdout.
2. **Safe Notion write-back only:** Only write to the existing **`Done Reading?`** (`Done` / `Pending`) and **`Tags`** (multi-select) properties in Notion so upstream bookmark exporters stay unaffected. Local review states (`deep_read`, `snoozed`, `archived`, `user_note`, `tldr`, `signal_score`, `video_transcripts`) live exclusively in SQLite.
3. **Email safety:** `unhoard digest` defaults to dry-run preview (`status = preview`). Only pass `--send` when explicitly sending, always with a per-date idempotency key (`unhoard-digest-YYYY-MM-DD`).
4. **Media & transcription:** Keep `<meta name="referrer" content="no-referrer">` and `rel="noopener noreferrer"` on external/media links (required for `video.twimg.com`). Load 16kHz PCM WAV via `wave` + `numpy` for `faster-whisper` rather than PyAV path decoding.
