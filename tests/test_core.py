"""Unit & API tests for notion-mcp."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient

from notion_mcp.config import AppConfig
from notion_mcp.curation import generate_digest, get_or_create_daily_deck
from notion_mcp.db import BookmarkStore
from notion_mcp.notion_sync import parse_notion_row, simplify_block_tree
from notion_mcp.web import create_app


def _sample_blocks():
    return [
        {
            "type": "callout",
            "callout": {
                "rich_text": [
                    {"plain_text": "AK @_akhaliq \nThinking Inertia paper: ", "href": None},
                    {"plain_text": "huggingface.co/papers/2610.11765", "href": "https://huggingface.co/papers/2610.11765"},
                ]
            },
            "_children": [
                {
                    "type": "callout",
                    "callout": {
                        "rich_text": [
                            {"plain_text": "Quote author @q \nCode: ", "href": None},
                            {"plain_text": "github.com/org/inertia", "href": "https://github.com/org/inertia"},
                        ]
                    },
                    "_children": [
                        {"type": "image", "image": {"external": {"url": "https://media.tweetsmash.com/img.png"}}, "_children": []}
                    ],
                }
            ],
        }
    ]


def test_simplify_block_tree_extracts_nested_urls_and_media():
    structured, plain, handle, urls, media = simplify_block_tree(_sample_blocks())
    assert len(structured) == 1
    assert handle == "@_akhaliq"
    assert "Thinking Inertia" in plain
    assert "Quote author" in plain
    assert urls == [
        "https://huggingface.co/papers/2610.11765",
        "https://github.com/org/inertia",
    ]
    assert media == [{"type": "image", "url": "https://media.tweetsmash.com/img.png"}]


def test_store_fts_daily_deck_and_digest(tmp_path: Path):
    db_path = tmp_path / "bookmarks.sqlite3"
    store = BookmarkStore(db_path)

    for i in range(10):
        pid = f"page-{i:02d}"
        store.upsert_notion_row(
            {
                "page_id": pid,
                "author": f"Author {i}",
                "author_handle": f"@author{i}",
                "tweet_title": f"Raw title {i}",
                "tweet_url": f"https://twitter.com/author{i}/status/{1000 + i}",
                "notion_url": f"https://notion.so/{pid}",
                "bookmark_type": "Thread" if i % 2 == 0 else "Tweet",
                "posted_at": f"2024-05-0{(i % 9) + 1}T12:00:00Z" if i >= 4 else f"2026-10-1{i}T12:00:00Z",
                "imported_at": f"2024-06-0{(i % 9) + 1}T12:00:00Z" if i >= 4 else f"2026-10-2{i}T12:00:00Z",
                "notion_created_at": "2026-10-20T00:00:00Z",
                "notion_last_edited_at": "2026-10-20T00:00:00Z",
                "notion_done_reading": "Pending",
                "notion_tags": [],
            }
        )
        store.save_page_blocks(
            pid,
            raw_blocks=[{"type": "callout", "text": f"Full thread text about interpretability and cuda kernels {i}", "links": [], "children": []}],
            plain_text=f"Full thread text about interpretability and cuda kernels {i}",
            author_handle=f"@author{i}",
            external_urls=[f"https://arxiv.org/abs/2610.000{i:02d}"],
            media=[],
        )
        store.save_enrichment(
            pid,
            clean_title=f"Interpretability & Kernel Paper #{i}",
            tldr=f"Concrete takeaway about sparse features and fast CUDA kernels for item {i}.",
            key_takeaways=[f"Finding A-{i}", f"Finding B-{i}"],
            kind="Paper" if i % 2 == 0 else "Repo",
            effort="Deep Read" if i % 3 == 0 else "Quick",
            signal_score=5 if i % 2 == 0 else 4,
            tags=["interpretability", "cuda-kernels"],
            model="codex:gpt-6.2-sol",
        )

    # FTS5 search works
    hits, total = store.search_bookmarks(query="interpretability")
    assert total == 10
    assert len(hits) == 10

    # Daily deck is deterministic for a date and capped
    deck = get_or_create_daily_deck(store, deck_date=date(2026, 12, 4), size=5)
    assert len(deck) == 5
    deck_again = get_or_create_daily_deck(store, deck_date=date(2026, 12, 4), size=5)
    assert [b["page_id"] for b in deck] == [b["page_id"] for b in deck_again]

    # Dry-run Fri digest produces valid HTML + MD files
    cfg = AppConfig(
        notion_env=tmp_path / "notion.env",
        state_dir=tmp_path,
        openmail_env=tmp_path / "openmail.env",
        recipient_email="user@example.edu",
        dashboard_url="http://127.0.0.1:8765",
    )
    digest = generate_digest(cfg, store, target_date=date(2026, 12, 4), send=False)
    assert digest["status"] == "preview"
    assert digest["day_theme"] == "Friday Warmup"
    assert Path(digest["html_path"]).exists()
    assert "Interpretability" in Path(digest["html_path"]).read_text(encoding="utf-8")

    # FastAPI endpoints work
    app = create_app(cfg)
    client = TestClient(app)
    assert client.get("/").status_code == 200
    assert client.get("/api/stats").json()["total"] == 10
    assert len(client.get("/api/daily").json()["items"]) == 5

    # Local triage works (with sync_to_notion=False in unit test)
    r = client.post(
        "/api/bookmarks/page-00/triage",
        json={"state": "deep_read", "sync_to_notion": False},
    )
    assert r.status_code == 200
    assert r.json()["bookmark"]["review_state"] == "deep_read"

    # Video transcript persistence, FTS indexing, and status API work
    vurl = "https://video.twimg.com/example-talk.mp4"
    store.upsert_video_transcript(
        video_url=vurl,
        page_id="page-00",
        status="done",
        duration_seconds=3300.0,
        transcript="[00:00] Quantum error correction and cognitive atrophy.",
        summary="Talk on preventing skill atrophy while using AI assistants.",
        key_points=["Stay hands-on on core derivations."],
        chapters=[{"timestamp": "00:00", "seconds": 0, "title": "Intro", "takeaway": "Opening thesis"}],
        whisper_model="faster-whisper:base.en",
        summary_model="codex:gpt-6.2-sol",
    )
    st_resp = client.get("/api/bookmarks/page-00/video/status")
    assert st_resp.status_code == 200
    assert st_resp.json()["video_transcripts"][vurl]["status"] == "done"
    hits_vid, _ = store.search_bookmarks(query="cognitive atrophy")
    assert any(h["page_id"] == "page-00" for h in hits_vid)
    store.close()


def test_parse_notion_row_handles_empty_optional_fields():
    raw = {
        "id": "abc-123",
        "url": "https://notion.so/abc123",
        "created_time": "2026-10-01T00:00:00Z",
        "last_edited_time": "2026-10-01T00:00:00Z",
        "properties": {
            "Tweet": {"type": "title", "title": [{"plain_text": "Hello"}]},
            "Author": {"type": "rich_text", "rich_text": [{"plain_text": "Alice"}]},
            "Tweet Link": {"type": "url", "url": "https://twitter.com/alice/status/42"},
            "Type": {"type": "select", "select": {"name": "Thread"}},
            "Done Reading?": {"type": "select", "select": None},
            "Tags": {"type": "multi_select", "multi_select": []},
        },
    }
    parsed = parse_notion_row(raw)
    assert parsed["author_handle"] == "@alice"
    assert parsed["bookmark_type"] == "Thread"
    assert parsed["notion_done_reading"] is None


def test_mcp_server_registers_expected_tools():
    from notion_mcp.mcp_server import mcp

    names = {t.name for t in mcp._tool_manager.list_tools()}
    assert {
        "search_bookmarks",
        "get_bookmark",
        "get_daily_review",
        "list_deep_reads",
        "mark_bookmark",
        "get_vault_stats",
        "sync_notion",
        "transcribe_long_video",
    } <= names

