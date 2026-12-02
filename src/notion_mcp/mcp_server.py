"""FastMCP stdio server exposing your synced & enriched Notion bookmark vault to coding agents."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from mcp.server.mcpserver import MCPServer

from .config import AppConfig
from .curation import get_or_create_daily_deck
from .db import REVIEW_STATES, BookmarkStore
from .notion_sync import NotionClient, sync_database
from .video_summary import bookmark_video_urls, process_video_for_bookmark

mcp = MCPServer("notion-mcp")


def _open_store() -> tuple[AppConfig, BookmarkStore]:
    cfg = AppConfig.load()
    return cfg, BookmarkStore(cfg.db_path)


def _compact_bookmark(b: dict[str, Any], *, include_full_text: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "page_id": b["page_id"],
        "title": b["display_title"],
        "author": b["author"],
        "author_handle": b["author_handle"],
        "bookmark_type": b["bookmark_type"],
        "kind": b.get("kind"),
        "effort": b.get("effort"),
        "signal_score": b.get("signal_score"),
        "tags": b.get("tags") or [],
        "review_state": b["review_state"],
        "posted_at": (b.get("posted_at") or "")[:10],
        "imported_at": (b.get("imported_at") or "")[:10],
        "tldr": b.get("tldr") or "",
        "key_takeaways": b.get("key_takeaways") or [],
        "external_urls": b.get("external_urls") or [],
        "tweet_url": b.get("tweet_url") or "",
        "user_note": b.get("user_note") or "",
    }
    if include_full_text:
        out["plain_text"] = b.get("plain_text") or ""
        out["unfurled"] = b.get("unfurled") or {}
        out["media"] = b.get("media") or []
        out["video_transcripts"] = b.get("video_transcripts") or {}
    return out


@mcp.tool()
def search_bookmarks(
    query: str = "",
    kind: str = "",
    tag: str = "",
    author: str = "",
    review_state: str = "all",
    year: str = "",
    min_signal: int = 0,
    limit: int = 15,
) -> dict[str, Any]:
    """Full-text & facet search across all synced Notion bookmarks (including full threads & quote-tweets).

    Args:
        query: Keyword or topic search query (searches titles, TL;DRs, full thread text, linked paper/repo titles, notes).
        kind: Filter by kind (Paper, Repo, Article, Thread, Talk, Tool, Note).
        tag: Filter by lowercase tag (e.g. interpretability, llm, cuda-kernels, agents).
        author: Filter by author name or handle substring.
        review_state: One of all, unread, done, deep_read, snoozed, archived.
        year: 4-digit year filter (e.g. 2026, 2025, 2024).
        min_signal: Minimum signal score (1-5).
        limit: Max results (1-50).
    """
    _, store = _open_store()
    try:
        rows, total = store.search_bookmarks(
            query=query,
            kind=kind or None,
            tag=tag or None,
            author=author or None,
            review_state=review_state or "all",
            year=year or None,
            min_signal=min_signal if min_signal > 0 else None,
            sort="relevance" if query.strip() else "signal_desc",
            limit=max(1, min(limit, 50)),
        )
        return {
            "total_matches": total,
            "returned": len(rows),
            "bookmarks": [_compact_bookmark(r) for r in rows],
        }
    finally:
        store.close()


@mcp.tool()
def get_bookmark(page_id: str) -> dict[str, Any]:
    """Read a single bookmark in full: thread text, nested quote-tweets, unfurled paper/repo metadata, and notes."""
    _, store = _open_store()
    try:
        bm = store.get_bookmark(page_id)
        if not bm:
            return {"error": f"Bookmark not found: {page_id}"}
        return _compact_bookmark(bm, include_full_text=True)
    finally:
        store.close()


@mcp.tool()
def get_daily_review(count: int = 5, reshuffle: bool = False) -> dict[str, Any]:
    """Return today's Readwise-style daily review deck (Fresh + Vault Gems + Quick Hit)."""
    _, store = _open_store()
    try:
        items = get_or_create_daily_deck(store, size=max(1, min(count, 15)), reshuffle=reshuffle)
        return {
            "date": date.today().isoformat(),
            "count": len(items),
            "bookmarks": [_compact_bookmark(r) for r in items],
        }
    finally:
        store.close()


@mcp.tool()
def list_deep_reads(limit: int = 20) -> dict[str, Any]:
    """List bookmarks saved to your Deep Read queue."""
    _, store = _open_store()
    try:
        rows, total = store.search_bookmarks(
            review_state="deep_read",
            sort="signal_desc",
            limit=max(1, min(limit, 50)),
        )
        return {"total": total, "bookmarks": [_compact_bookmark(r) for r in rows]}
    finally:
        store.close()


@mcp.tool()
def mark_bookmark(
    page_id: str,
    state: str,
    note: str | None = None,
    snooze_days: int = 14,
    sync_to_notion: bool = True,
) -> dict[str, Any]:
    """Update a bookmark's triage state (unread, done, deep_read, snoozed, archived) and optional note.

    When state is 'done' (or moved off 'done'), syncs ONLY the 'Done Reading?' column back to Notion.
    """
    if state not in REVIEW_STATES:
        return {"error": f"state must be one of {REVIEW_STATES}"}
    cfg, store = _open_store()
    try:
        existing = store.get_bookmark(page_id)
        if not existing:
            return {"error": f"Bookmark not found: {page_id}"}
        snooze_until = (date.today() + timedelta(days=snooze_days)).isoformat() if state == "snoozed" else None
        notion_done_val: str | None = None
        notion_synced = False
        if sync_to_notion and (state == "done" or existing["review_state"] == "done"):
            api_key, db_id = cfg.notion_credentials()
            client = NotionClient(api_key, db_id)
            try:
                is_done = state == "done"
                client.update_done_reading(page_id, is_done)
                notion_done_val = "Done" if is_done else "Pending"
                notion_synced = True
            finally:
                client.close()
        updated = store.update_review_state(
            page_id,
            state,
            snooze_until=snooze_until,
            user_note=note,
            notion_done_reading=notion_done_val,
        )
        return {"ok": True, "notion_synced": notion_synced, "bookmark": _compact_bookmark(updated)}
    finally:
        store.close()


@mcp.tool()
def get_vault_stats() -> dict[str, Any]:
    """Return high-level counts of your Notion bookmark vault (by status, kind, year, top tags, top authors)."""
    _, store = _open_store()
    try:
        return store.get_stats()
    finally:
        store.close()


@mcp.tool()
def sync_notion(max_block_fetches: int = 25) -> dict[str, Any]:
    """Incrementally sync new/edited rows and their thread blocks from Notion into the local SQLite cache."""
    cfg, store = _open_store()
    api_key, db_id = cfg.notion_credentials()
    client = NotionClient(api_key, db_id)
    try:
        report = sync_database(client, store, full_blocks=False, max_block_fetches=max_block_fetches)
        return {
            "rows_seen": report.rows_seen,
            "rows_needing_blocks": report.rows_needing_blocks,
            "blocks_fetched": report.blocks_fetched,
            "block_errors": report.block_errors,
        }
    finally:
        client.close()
        store.close()


@mcp.tool()
def transcribe_long_video(page_id: str, force: bool = False) -> dict[str, Any]:
    """Check embedded video duration for a bookmark; if > 30 minutes (or force=True), transcribe locally and generate a structured summary with chapters."""
    cfg, store = _open_store()
    try:
        bm = store.get_bookmark(page_id)
        if not bm:
            return {"error": f"Bookmark not found: {page_id}"}
        urls = bookmark_video_urls(bm)
        if not urls:
            return {"error": "No video or YouTube link found on this bookmark"}
        results = [
            process_video_for_bookmark(cfg, store, page_id=page_id, video_url=u, force=force)
            for u in urls
        ]
        return {"page_id": page_id, "results": results}
    finally:
        store.close()


def run_mcp_server() -> None:
    mcp.run(transport="stdio")
