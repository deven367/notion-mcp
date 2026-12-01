"""Notion API client and recursive Tweetsmash block parser + selective write-back."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import re
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from .db import BookmarkStore, utc_now

LOG = logging.getLogger("notion_mcp.sync")
NOTION_BASE = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"

TWITTER_HOSTS = {
    "twitter.com",
    "www.twitter.com",
    "mobile.twitter.com",
    "x.com",
    "www.x.com",
    "mobile.x.com",
    "t.co",
    "pic.twitter.com",
    "pbs.twimg.com",
    "video.twimg.com",
    "media.tweetsmash.com",
}

URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.I)
HANDLE_RE = re.compile(r"@([A-Za-z0-9_]{1,20})")


def _is_external_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    if not host or host in TWITTER_HOSTS:
        return False
    return True


def _clean_url(url: str) -> str:
    return url.rstrip(".,;:!?)\"'")


def _prop_text(prop: dict[str, Any] | None) -> str:
    if not prop:
        return ""
    ptype = prop.get("type")
    items = prop.get(ptype) or []
    return "".join(x.get("plain_text", "") for x in items).strip()


def _prop_select(prop: dict[str, Any] | None) -> str | None:
    if not prop:
        return None
    val = prop.get("select")
    return val.get("name") if isinstance(val, dict) else None


def _prop_multi_select(prop: dict[str, Any] | None) -> list[str]:
    if not prop:
        return []
    return [o["name"] for o in (prop.get("multi_select") or []) if o.get("name")]


def _prop_date(prop: dict[str, Any] | None) -> str | None:
    if not prop:
        return None
    val = prop.get("date")
    return val.get("start") if isinstance(val, dict) else None


def parse_notion_row(row: dict[str, Any]) -> dict[str, Any]:
    props = row.get("properties") or {}
    tweet_url = (props.get("Tweet Link") or {}).get("url") or ""
    author_handle = ""
    if tweet_url:
        m = re.search(r"(?:twitter|x)\.com/([^/]+)/status/", tweet_url)
        if m:
            author_handle = f"@{m.group(1)}"
    return {
        "page_id": row["id"],
        "internal_id": _prop_text(props.get("_internal_id")) or None,
        "internal_tweet_id": _prop_text(props.get("_internal_tweet_id")) or None,
        "author": _prop_text(props.get("Author")),
        "author_handle": author_handle,
        "tweet_title": _prop_text(props.get("Tweet")),
        "tweet_url": tweet_url,
        "notion_url": row.get("url") or "",
        "bookmark_type": _prop_select(props.get("Type")) or "Tweet",
        "posted_at": _prop_date(props.get("Tweet Posted At")),
        "imported_at": _prop_date(props.get("App Imported Time")) or row.get("created_time"),
        "notion_created_at": row.get("created_time"),
        "notion_last_edited_at": row.get("last_edited_time"),
        "notion_done_reading": _prop_select(props.get("Done Reading?")),
        "notion_tags": _prop_multi_select(props.get("Tags")),
    }


def _extract_rich_text(rich_text: list[dict[str, Any]]) -> tuple[str, list[dict[str, str]]]:
    parts: list[str] = []
    links: list[dict[str, str]] = []
    for seg in rich_text:
        text = seg.get("plain_text", "")
        href = seg.get("href") or (seg.get("text", {}).get("link") or {}).get("url")
        parts.append(text)
        if href:
            links.append({"text": text.strip(), "url": _clean_url(href)})
    return "".join(parts), links


def simplify_block_tree(blocks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str, str, list[str], list[dict[str, Any]]]:
    """Flatten Tweetsmash blocks into clean structured JSON + plain_text + external URLs + media."""
    external_urls: list[str] = []
    seen_urls: set[str] = set()
    media: list[dict[str, Any]] = []
    plain_lines: list[str] = []
    first_handle = ""

    def add_url(url: str) -> None:
        u = _clean_url(url)
        if _is_external_url(u) and u not in seen_urls:
            seen_urls.add(u)
            external_urls.append(u)

    def walk(nodes: list[dict[str, Any]], depth: int = 0) -> list[dict[str, Any]]:
        nonlocal first_handle
        out: list[dict[str, Any]] = []
        for b in nodes:
            bt = b.get("type", "")
            content = b.get(bt) or {}
            raw_children = b.get("_children") or []

            if "rich_text" in content:
                text, links = _extract_rich_text(content.get("rich_text") or [])
                for lk in links:
                    add_url(lk["url"])
                for raw_u in URL_RE.findall(text):
                    add_url(raw_u)
                if not first_handle and depth == 0:
                    m = HANDLE_RE.search(text.splitlines()[0] if text else "")
                    if m:
                        first_handle = f"@{m.group(1)}"
                prefix = "  " * depth + ("> " if depth > 0 else "")
                cleaned = text.strip()
                if cleaned and cleaned != "Bookmarked Replies":
                    plain_lines.append(f"{prefix}{cleaned}")
                children = walk(raw_children, depth + 1)
                out.append(
                    {
                        "type": bt,
                        "text": cleaned,
                        "links": links,
                        "children": children,
                    }
                )
            elif bt == "image":
                url = (content.get("external") or {}).get("url") or (content.get("file") or {}).get("url") or ""
                if url:
                    media.append({"type": "image", "url": url})
                    out.append({"type": "image", "url": url, "children": []})
            elif bt == "video":
                url = (content.get("external") or {}).get("url") or (content.get("file") or {}).get("url") or ""
                if url:
                    media.append({"type": "video", "url": url})
                    out.append({"type": "video", "url": url, "children": []})
            elif bt in ("bookmark", "embed", "link_preview"):
                url = content.get("url") or ""
                if url:
                    add_url(url)
                    out.append({"type": bt, "url": url, "children": []})
            else:
                children = walk(raw_children, depth + 1)
                if children:
                    out.append({"type": bt, "text": "", "links": [], "children": children})
        return out

    structured = walk(blocks, 0)
    plain_text = "\n\n".join(plain_lines)
    return structured, plain_text, first_handle, external_urls, media


@dataclass
class SyncReport:
    rows_seen: int = 0
    rows_needing_blocks: int = 0
    blocks_fetched: int = 0
    block_errors: int = 0


class NotionClient:
    def __init__(self, api_key: str, database_id: str, *, min_interval: float = 0.34) -> None:
        self.database_id = database_id.replace("-", "")
        self.min_interval = min_interval
        self._last_req = 0.0
        self._client = httpx.Client(
            base_url=NOTION_BASE,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Notion-Version": NOTION_VERSION,
                "Content-Type": "application/json",
            },
            timeout=30.0,
        )

    def close(self) -> None:
        self._client.close()

    def _throttle(self) -> None:
        now = time.monotonic()
        wait = self.min_interval - (now - self._last_req)
        if wait > 0:
            time.sleep(wait)
        self._last_req = time.monotonic()

    def request(self, method: str, path: str, *, json_body: dict[str, Any] | None = None, params: dict[str, Any] | None = None) -> dict[str, Any]:
        for attempt in range(5):
            self._throttle()
            resp = self._client.request(method, path, json=json_body, params=params)
            if resp.status_code == 429:
                retry_after = float(resp.headers.get("Retry-After", "1.5"))
                LOG.warning("Notion 429 rate limit, sleeping %.1fs", retry_after)
                time.sleep(retry_after + 0.2)
                continue
            if resp.status_code >= 500 and attempt < 4:
                time.sleep(1.0 * (attempt + 1))
                continue
            resp.raise_for_status()
            return resp.json()
        raise RuntimeError(f"Notion request failed after retries: {method} {path}")

    def query_all_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            body: dict[str, Any] = {
                "page_size": 100,
                "sorts": [{"timestamp": "created_time", "direction": "descending"}],
            }
            if cursor:
                body["start_cursor"] = cursor
            res = self.request("POST", f"/databases/{self.database_id}/query", json_body=body)
            rows.extend(res.get("results") or [])
            if not res.get("has_more"):
                break
            cursor = res.get("next_cursor")
        return rows

    def fetch_block_tree(self, block_id: str, *, max_depth: int = 3) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"page_size": 100}
            if cursor:
                params["start_cursor"] = cursor
            res = self.request("GET", f"/blocks/{block_id}/children", params=params)
            page_blocks = res.get("results") or []
            for b in page_blocks:
                if b.get("has_children") and max_depth > 0:
                    b["_children"] = self.fetch_block_tree(b["id"], max_depth=max_depth - 1)
                else:
                    b["_children"] = []
                blocks.append(b)
            if not res.get("has_more"):
                break
            cursor = res.get("next_cursor")
        return blocks

    def update_done_reading(self, page_id: str, done: bool) -> None:
        """Write-back ONLY to the existing 'Done Reading?' select column."""
        val = "Done" if done else "Pending"
        self.request(
            "PATCH",
            f"/pages/{page_id}",
            json_body={"properties": {"Done Reading?": {"select": {"name": val}}}},
        )

    def update_tags(self, page_id: str, tags: list[str]) -> None:
        """Write-back ONLY to the existing 'Tags' multi_select column."""
        # Notion multi_select disallows commas in option names
        clean = [{"name": t.replace(",", "").strip()[:48]} for t in tags if t.strip()]
        self.request(
            "PATCH",
            f"/pages/{page_id}",
            json_body={"properties": {"Tags": {"multi_select": clean[:8]}}},
        )


def sync_database(
    client: NotionClient,
    store: BookmarkStore,
    *,
    full_blocks: bool = False,
    max_block_fetches: int | None = None,
    progress_cb=None,
) -> SyncReport:
    report = SyncReport()
    rows = client.query_all_rows()
    report.rows_seen = len(rows)

    to_fetch: list[str] = []
    for raw in rows:
        parsed = parse_notion_row(raw)
        needs_blocks = store.upsert_notion_row(parsed)
        if full_blocks or needs_blocks:
            to_fetch.append(parsed["page_id"])

    report.rows_needing_blocks = len(to_fetch)
    if max_block_fetches is not None:
        to_fetch = to_fetch[:max_block_fetches]

    for idx, page_id in enumerate(to_fetch, start=1):
        try:
            tree = client.fetch_block_tree(page_id, max_depth=3)
            structured, plain_text, handle, external_urls, media = simplify_block_tree(tree)
            store.save_page_blocks(
                page_id,
                raw_blocks=structured,
                plain_text=plain_text,
                author_handle=handle,
                external_urls=external_urls,
                media=media,
            )
            report.blocks_fetched += 1
        except Exception as exc:  # noqa: BLE001
            LOG.warning("Failed fetching blocks for %s: %s", page_id, exc)
            report.block_errors += 1
        if progress_cb and (idx % 20 == 0 or idx == len(to_fetch)):
            progress_cb(idx, len(to_fetch))

    store.set_meta("last_sync_at", utc_now())
    return report
