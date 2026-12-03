"""Command-line interface for unhoard (with lazy imports per subcommand)."""

from __future__ import annotations

import argparse
from datetime import date
import json
import logging
import os
from pathlib import Path
import sys


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    if not verbose:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)


def cmd_init(args: argparse.Namespace) -> int:
    from .config import DEFAULT_CONFIG_PATH, ensure_private_dir

    cfg_path = Path(args.config or DEFAULT_CONFIG_PATH).expanduser().resolve()
    cfg_dir = ensure_private_dir(cfg_path.parent)
    env_path = cfg_dir / "notion.env"

    if not env_path.exists() or args.force:
        fd = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("# Notion Internal Integration Secret (starts with ntn_ or secret_)\n")
            f.write("NOTION_API_KEY=\n")
            f.write("# 32-character database ID from your Notion bookmarks database URL\n")
            f.write("NOTION_DATABASE_ID=\n")
        print(f"Created {env_path} (mode 0600)")
    else:
        print(f"Kept existing {env_path}")

    if not cfg_path.exists() or args.force:
        fd = os.open(cfg_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(
                f'notion_env = "{env_path}"\n'
                'state_dir = "~/.local/state/unhoard"\n'
                'dashboard_url = "http://127.0.0.1:8765"\n'
                "daily_deck_size = 5\n"
                "digest_items = 4\n"
                'enrich_provider = "codex"\n'
                'enrich_model = "gpt-6.2-sol"\n'
                "long_video_minutes = 30\n"
                'whisper_model = "base.en"\n'
                "\n"
                "# Optional: uncomment for Fri-Sat-Sun push email digests via OpenMail\n"
                '# openmail_env = "~/.config/unhoard/openmail.env"\n'
                '# recipient_email = "you@example.com"\n'
            )
        print(f"Created {cfg_path} (mode 0600)")
    else:
        print(f"Kept existing {cfg_path}")

    print("\nNext steps:")
    print(f"  1. Add NOTION_API_KEY and NOTION_DATABASE_ID to {env_path}")
    print("  2. Share your Notion database with your integration (··· -> Connections)")
    print("  3. Run: unhoard sync --limit 30 && unhoard unfurl && unhoard enrich")
    print("  4. Run: unhoard serve")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    from .config import AppConfig
    from .db import BookmarkStore
    from .notion_sync import NotionClient, sync_database

    cfg = AppConfig.load(args.config)
    store = BookmarkStore(cfg.db_path)
    api_key, db_id = cfg.notion_credentials()
    client = NotionClient(api_key, db_id)
    try:
        def progress(done: int, total: int) -> None:
            print(f"[sync] blocks fetched: {done}/{total}", file=sys.stderr, flush=True)

        report = sync_database(
            client,
            store,
            full_blocks=args.full,
            max_block_fetches=args.limit,
            progress_cb=progress,
        )
        print(json.dumps(report.__dict__, indent=2))
        return 0
    finally:
        client.close()
        store.close()


def cmd_unfurl(args: argparse.Namespace) -> int:
    from .config import AppConfig
    from .db import BookmarkStore
    from .unfurl import unfurl_pending

    cfg = AppConfig.load(args.config)
    store = BookmarkStore(cfg.db_path)
    try:
        def progress(done: int, total: int) -> None:
            print(f"[unfurl] {done}/{total}", file=sys.stderr, flush=True)

        count = unfurl_pending(store, limit=args.limit, workers=args.workers, progress_cb=progress)
        print(json.dumps({"unfurled": count}, indent=2))
        return 0
    finally:
        store.close()


def cmd_enrich(args: argparse.Namespace) -> int:
    from .config import AppConfig
    from .db import BookmarkStore
    from .enrich import enrich_bookmarks

    cfg = AppConfig.load(args.config)
    store = BookmarkStore(cfg.db_path)
    provider = args.provider or cfg.enrich_provider
    if args.model:
        model = args.model
    elif provider == cfg.enrich_provider:
        model = cfg.enrich_model
    else:
        model = "claude-opus-5-5" if provider == "claude" else "gpt-6.2-sol"
    client = None
    if args.push_tags:
        from .notion_sync import NotionClient

        api_key, db_id = cfg.notion_credentials()
        client = NotionClient(api_key, db_id)
    try:
        def progress(done: int, total: int, enriched: int) -> None:
            print(
                f"[enrich:{provider}:{model}] processed {done}/{total} (enriched={enriched})",
                file=sys.stderr,
                flush=True,
            )

        report = enrich_bookmarks(
            store,
            provider=provider,
            model=model,
            batch_size=args.batch_size,
            limit=args.limit,
            force=args.force,
            notion_client=client,
            push_tags=args.push_tags,
            progress_cb=progress,
        )
        print(json.dumps(report.__dict__, indent=2))
        return 0
    finally:
        if client:
            client.close()
        store.close()


def cmd_push_tags(args: argparse.Namespace) -> int:
    from .config import AppConfig
    from .db import BookmarkStore
    from .enrich import push_pending_tags
    from .notion_sync import NotionClient

    cfg = AppConfig.load(args.config)
    store = BookmarkStore(cfg.db_path)
    api_key, db_id = cfg.notion_credentials()
    client = NotionClient(api_key, db_id)
    try:
        def progress(done: int, total: int) -> None:
            print(f"[push-tags] {done}/{total}", file=sys.stderr, flush=True)

        pushed = push_pending_tags(store, client, limit=args.limit, progress_cb=progress)
        print(json.dumps({"tags_pushed": pushed}, indent=2))
        return 0
    finally:
        client.close()
        store.close()


def cmd_digest(args: argparse.Namespace) -> int:
    from .config import AppConfig
    from .curation import generate_digest
    from .db import BookmarkStore

    cfg = AppConfig.load(args.config)
    store = BookmarkStore(cfg.db_path)
    try:
        if args.sync_first:
            from .enrich import enrich_bookmarks
            from .notion_sync import NotionClient, sync_database
            from .unfurl import unfurl_pending

            api_key, db_id = cfg.notion_credentials()
            client = NotionClient(api_key, db_id)
            try:
                sync_database(client, store, full_blocks=False, max_block_fetches=30)
            finally:
                client.close()
            unfurl_pending(store, limit=30)
            enrich_bookmarks(
                store,
                provider=cfg.enrich_provider,
                model=cfg.enrich_model,
                batch_size=12,
                limit=30,
            )

        target = date.fromisoformat(args.date) if args.date else date.today()
        res = generate_digest(cfg, store, target_date=target, send=args.send)
        print(json.dumps(res, indent=2))
        return 0
    finally:
        store.close()


def cmd_daily(args: argparse.Namespace) -> int:
    from .config import AppConfig
    from .curation import get_or_create_daily_deck
    from .db import BookmarkStore

    cfg = AppConfig.load(args.config)
    store = BookmarkStore(cfg.db_path)
    try:
        items = get_or_create_daily_deck(
            store, size=args.size or cfg.daily_deck_size, reshuffle=args.reshuffle
        )
        for i, b in enumerate(items, start=1):
            print(f"{i}. [{b.get('kind') or b['bookmark_type']}] {b['display_title']} ({b['author']})")
            if b.get("tldr"):
                print(f"   {b['tldr']}")
            if b.get("external_urls"):
                print(f"   {b['external_urls'][0]}")
        return 0
    finally:
        store.close()


def cmd_transcribe(args: argparse.Namespace) -> int:
    from .config import AppConfig
    from .db import BookmarkStore
    from .video_summary import bookmark_video_urls, process_video_for_bookmark

    cfg = AppConfig.load(args.config)
    store = BookmarkStore(cfg.db_path)
    min_seconds = int((args.min_minutes if args.min_minutes is not None else cfg.long_video_minutes) * 60)
    try:
        if args.page_id:
            bm = store.get_bookmark(args.page_id)
            if not bm:
                print(f"Bookmark not found: {args.page_id}", file=sys.stderr)
                return 1
            targets = [bm]
        else:
            rows = store.conn.execute(
                "SELECT * FROM bookmarks WHERE blocks_fetched_at IS NOT NULL "
                "AND (media_json LIKE '%\"video\"%' OR external_urls_json LIKE '%youtu%') "
                "ORDER BY imported_at DESC"
            ).fetchall()
            targets = [store._row_to_dict(r) for r in rows]
            if args.limit:
                targets = targets[: args.limit]

        results = []
        for bm in targets:
            urls = [args.video_url] if args.video_url else bookmark_video_urls(bm)
            for url in urls:
                print(f"[transcribe] checking {bm['display_title'][:60]} ({url[:60]}...)", file=sys.stderr, flush=True)
                rec = process_video_for_bookmark(
                    cfg,
                    store,
                    page_id=bm["page_id"],
                    video_url=url,
                    duration_seconds=args.duration_seconds,
                    force=args.force,
                    min_seconds=min_seconds,
                )
                results.append(
                    {
                        "page_id": bm["page_id"],
                        "title": bm["display_title"],
                        "video_url": url,
                        "status": rec["status"],
                        "duration_seconds": rec["duration_seconds"],
                        "status_detail": rec["status_detail"],
                    }
                )
        print(json.dumps(results, indent=2))
        return 0
    finally:
        store.close()


def cmd_stats(args: argparse.Namespace) -> int:
    from .config import AppConfig
    from .db import BookmarkStore

    cfg = AppConfig.load(args.config)
    store = BookmarkStore(cfg.db_path)
    try:
        print(json.dumps(store.get_stats(), indent=2))
        return 0
    finally:
        store.close()


def cmd_serve(args: argparse.Namespace) -> int:
    from .config import AppConfig
    from .web import run_server

    cfg = AppConfig.load(args.config)
    run_server(cfg, host=args.host, port=args.port)
    return 0


def cmd_mcp(_args: argparse.Namespace) -> int:
    from .mcp_server import run_mcp_server

    run_mcp_server()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="unhoard", description="Notion Tweetsmash Readwise dashboard, weekend digest & MCP server")
    p.add_argument("--config", default=None, help="Path to config.toml (default ~/.config/unhoard/config.toml)")
    p.add_argument("-v", "--verbose", action="store_true")

    sub = p.add_subparsers(dest="command", required=True)

    ini = sub.add_parser("init", help="Create private config.toml and notion.env templates in ~/.config/unhoard/")
    ini.add_argument("--force", action="store_true", help="Overwrite existing config files")
    ini.set_defaults(func=cmd_init)

    s = sub.add_parser("sync", help="Sync bookmarks and nested thread blocks from Notion")
    s.add_argument("--full", action="store_true", help="Re-fetch blocks for all rows")
    s.add_argument("--limit", type=int, default=None, help="Max pages to fetch blocks for")
    s.set_defaults(func=cmd_sync)

    u = sub.add_parser("unfurl", help="Fetch titles & abstracts for arXiv, HF Papers, GitHub, and article links")
    u.add_argument("--limit", type=int, default=None)
    u.add_argument("--workers", type=int, default=8)
    u.set_defaults(func=cmd_unfurl)

    e = sub.add_parser("enrich", help="Enrich bookmarks with TL;DR, tags, kind, and signal score via gpt-6.2-sol or claude-opus-5-5")
    e.add_argument("--provider", choices=["codex", "claude"], default=None)
    e.add_argument("--model", default=None, help="e.g. gpt-6.2-sol or claude-opus-5-5")
    e.add_argument("--batch-size", type=int, default=12)
    e.add_argument("--limit", type=int, default=None)
    e.add_argument("--force", action="store_true")
    e.add_argument("--push-tags", action="store_true", help="Write generated Tags back to Notion")
    e.set_defaults(func=cmd_enrich)

    pt = sub.add_parser("push-tags", help="Write locally generated Tags back to Notion's Tags multi-select")
    pt.add_argument("--limit", type=int, default=None)
    pt.set_defaults(func=cmd_push_tags)

    d = sub.add_parser("digest", help="Generate (and optionally email via OpenMail) a Fri-Sat-Sun bookmark digest")
    d.add_argument("--send", action="store_true", help="Actually send via OpenMail (default is dry-run preview)")
    d.add_argument("--date", default=None, help="Override digest date YYYY-MM-DD")
    d.add_argument("--sync-first", action="store_true", help="Sync + unfurl + enrich recent bookmarks before building digest")
    d.set_defaults(func=cmd_digest)

    dl = sub.add_parser("daily", help="Print today's Readwise-style daily review deck")
    dl.add_argument("--size", type=int, default=None)
    dl.add_argument("--reshuffle", action="store_true")
    dl.set_defaults(func=cmd_daily)

    tr = sub.add_parser("transcribe", help="Transcribe and summarize bookmarked videos longer than 30 minutes")
    tr.add_argument("--page-id", default=None, help="Transcribe a specific bookmark page ID")
    tr.add_argument("--video-url", default=None, help="Specific video URL to transcribe")
    tr.add_argument("--duration-seconds", type=float, default=None, help="Known video duration in seconds")
    tr.add_argument("--min-minutes", type=int, default=None, help="Minimum duration in minutes (default 30)")
    tr.add_argument("--limit", type=int, default=None, help="Max bookmarks to inspect")
    tr.add_argument("--force", action="store_true", help="Transcribe even if shorter than threshold or already cached")
    tr.set_defaults(func=cmd_transcribe)

    st = sub.add_parser("stats", help="Show vault statistics")
    st.set_defaults(func=cmd_stats)

    sv = sub.add_parser("serve", help="Run the Readwise-style local triage dashboard")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8765)
    sv.set_defaults(func=cmd_serve)

    m = sub.add_parser("mcp", help="Run the stdio MCP server")
    m.set_defaults(func=cmd_mcp)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
