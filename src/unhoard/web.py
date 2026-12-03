"""FastAPI Readwise-style local triage dashboard for unhoard."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from . import __version__
from .config import AppConfig
from .curation import generate_digest, get_or_create_daily_deck
from .db import REVIEW_STATES, BookmarkStore
from .notion_sync import NotionClient, sync_database
from .video_summary import start_transcription_job

STATIC_DIR = Path(__file__).parent / "static"


class TriageRequest(BaseModel):
    state: str
    snooze_days: int = 14
    sync_to_notion: bool = True


class NoteRequest(BaseModel):
    note: str


class VideoTranscribeRequest(BaseModel):
    video_url: str
    duration_seconds: float | None = None
    force: bool = False


def create_app(config: AppConfig | None = None) -> FastAPI:
    cfg = config or AppConfig.load()
    store = BookmarkStore(cfg.db_path)

    app = FastAPI(title="unhoard Readwise Dashboard", version=__version__)
    app.state.config = cfg
    app.state.store = store

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        html_file = STATIC_DIR / "index.html"
        return HTMLResponse(html_file.read_text(encoding="utf-8"))

    @app.get("/api/stats")
    def api_stats() -> dict[str, Any]:
        stats = store.get_stats()
        stats["long_video_minutes"] = cfg.long_video_minutes
        return stats

    @app.get("/api/daily")
    def api_daily(
        size: int = Query(default=cfg.daily_deck_size, ge=1, le=20),
        reshuffle: bool = Query(default=False),
    ) -> dict[str, Any]:
        items = get_or_create_daily_deck(store, size=size, reshuffle=reshuffle)
        reviewed = sum(1 for b in items if b["review_state"] != "unread")
        return {
            "date": date.today().isoformat(),
            "total": len(items),
            "reviewed": reviewed,
            "items": items,
        }

    @app.get("/api/bookmarks")
    def api_bookmarks(
        q: str = "",
        review_state: str = "all",
        kind: str = "all",
        tag: str = "",
        author: str = "",
        year: str = "",
        bookmark_type: str = "all",
        min_signal: int = 0,
        sort: str = "imported_desc",
        limit: int = Query(default=30, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        items, total = store.search_bookmarks(
            query=q,
            review_state=review_state,
            kind=kind,
            tag=tag or None,
            author=author or None,
            year=year or None,
            bookmark_type=bookmark_type,
            min_signal=min_signal if min_signal > 0 else None,
            sort="relevance" if q.strip() and sort == "imported_desc" else sort,
            limit=limit,
            offset=offset,
        )
        return {"total": total, "items": items}

    @app.get("/api/bookmarks/{page_id}")
    def api_get_bookmark(page_id: str) -> dict[str, Any]:
        bm = store.get_bookmark(page_id)
        if not bm:
            raise HTTPException(status_code=404, detail="Bookmark not found")
        return bm

    @app.post("/api/bookmarks/{page_id}/triage")
    def api_triage(page_id: str, body: TriageRequest) -> dict[str, Any]:
        if body.state not in REVIEW_STATES:
            raise HTTPException(status_code=400, detail=f"Invalid state: {body.state}")
        existing = store.get_bookmark(page_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Bookmark not found")

        snooze_until = (
            (date.today() + timedelta(days=body.snooze_days)).isoformat()
            if body.state == "snoozed"
            else None
        )

        notion_synced = False
        notion_done_val: str | None = None
        notion_error: str | None = None

        if body.sync_to_notion and (body.state == "done" or existing["review_state"] == "done"):
            try:
                api_key, db_id = cfg.notion_credentials()
                client = NotionClient(api_key, db_id)
                try:
                    is_done = body.state == "done"
                    client.update_done_reading(page_id, is_done)
                    notion_done_val = "Done" if is_done else "Pending"
                    notion_synced = True
                finally:
                    client.close()
            except Exception as exc:  # noqa: BLE001
                notion_error = str(exc)

        updated = store.update_review_state(
            page_id,
            body.state,
            snooze_until=snooze_until,
            notion_done_reading=notion_done_val,
        )
        return {
            "ok": True,
            "notion_synced": notion_synced,
            "notion_error": notion_error,
            "bookmark": updated,
        }

    @app.post("/api/bookmarks/{page_id}/note")
    def api_note(page_id: str, body: NoteRequest) -> dict[str, Any]:
        updated = store.update_note(page_id, body.note)
        if not updated:
            raise HTTPException(status_code=404, detail="Bookmark not found")
        return {"ok": True, "bookmark": updated}

    @app.post("/api/bookmarks/{page_id}/video/transcribe")
    def api_video_transcribe(page_id: str, body: VideoTranscribeRequest) -> dict[str, Any]:
        bm = store.get_bookmark(page_id)
        if not bm:
            raise HTTPException(status_code=404, detail="Bookmark not found")
        record = start_transcription_job(
            cfg,
            store,
            page_id=page_id,
            video_url=body.video_url,
            duration_seconds=body.duration_seconds,
            force=body.force,
        )
        return {"ok": True, "transcript": record}

    @app.get("/api/bookmarks/{page_id}/video/status")
    def api_video_status(page_id: str) -> dict[str, Any]:
        bm = store.get_bookmark(page_id)
        if not bm:
            raise HTTPException(status_code=404, detail="Bookmark not found")
        return {"page_id": page_id, "video_transcripts": store.get_video_transcripts_for_page(page_id)}

    @app.post("/api/sync")
    def api_sync(max_blocks: int = Query(default=25, ge=1, le=200)) -> dict[str, Any]:
        api_key, db_id = cfg.notion_credentials()
        client = NotionClient(api_key, db_id)
        try:
            report = sync_database(client, store, full_blocks=False, max_block_fetches=max_blocks)
            return {
                "ok": True,
                "rows_seen": report.rows_seen,
                "rows_needing_blocks": report.rows_needing_blocks,
                "blocks_fetched": report.blocks_fetched,
                "block_errors": report.block_errors,
            }
        finally:
            client.close()

    @app.post("/api/digest/preview")
    def api_digest_preview(target_date: str | None = None) -> dict[str, Any]:
        d = date.fromisoformat(target_date) if target_date else date.today()
        res = generate_digest(cfg, store, target_date=d, send=False)
        html_text = Path(res["html_path"]).read_text(encoding="utf-8")
        return {**res, "html": html_text}

    @app.get("/api/digests")
    def api_digests() -> dict[str, Any]:
        return {"digests": store.list_digests(limit=15)}

    return app
