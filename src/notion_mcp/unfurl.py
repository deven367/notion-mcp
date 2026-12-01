"""Lightweight URL metadata unfurler for arXiv, HuggingFace Papers, GitHub, and articles."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import html
import logging
import re
from typing import Any
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

import httpx

from .db import BookmarkStore

LOG = logging.getLogger("notion_mcp.unfurl")

ARXIV_RE = re.compile(r"arxiv\.org/(?:abs|pdf|html)/([0-9]{4}\.[0-9]{4,5}(?:v\d+)?)", re.I)
HF_PAPER_RE = re.compile(r"huggingface\.co/papers/([0-9]{4}\.[0-9]{4,5})", re.I)
ALPHAXIV_RE = re.compile(r"alphaxiv\.org/(?:abs|overview|pdf)/([0-9]{4}\.[0-9]{4,5})", re.I)
GITHUB_REPO_RE = re.compile(r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)(?:/|$)")
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
META_DESC_RE = re.compile(
    r'<meta[^>]+(?:name=["\']description["\']|property=["\']og:description["\'])[^>]+content=["\'](.*?)["\']',
    re.I | re.S,
)
OG_TITLE_RE = re.compile(
    r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\'](.*?)["\']',
    re.I | re.S,
)


def _clean_text(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def _extract_arxiv_id(url: str) -> str | None:
    for rx in (ARXIV_RE, HF_PAPER_RE, ALPHAXIV_RE):
        m = rx.search(url)
        if m:
            return m.group(1)
    return None


def unfurl_url(url: str, client: httpx.Client) -> dict[str, Any]:
    host = (urlparse(url).hostname or "").lower()
    arxiv_id = _extract_arxiv_id(url)
    if arxiv_id:
        try:
            resp = client.get(f"https://export.arxiv.org/api/query?id_list={arxiv_id}")
            if resp.status_code == 200:
                root = ET.fromstring(resp.text)
                ns = {"a": "http://www.w3.org/2005/Atom"}
                entry = root.find("a:entry", ns)
                if entry is not None:
                    title = _clean_text(entry.findtext("a:title", "", ns))
                    summary = _clean_text(entry.findtext("a:summary", "", ns))
                    return {
                        "source": "arxiv",
                        "arxiv_id": arxiv_id,
                        "title": title[:240],
                        "description": summary[:500],
                    }
        except Exception as exc:  # noqa: BLE001
            LOG.debug("arXiv unfurl failed for %s: %s", url, exc)

    gh = GITHUB_REPO_RE.search(url)
    if gh and gh.group(1).lower() not in {"topics", "search", "explore", "settings", "orgs"}:
        owner, repo = gh.group(1), gh.group(2).removesuffix(".git")
        try:
            resp = client.get(
                f"https://api.github.com/repos/{owner}/{repo}",
                headers={"Accept": "application/vnd.github+json"},
            )
            if resp.status_code == 200:
                data = resp.json()
                desc = data.get("description") or ""
                stars = data.get("stargazers_count")
                lang = data.get("language") or ""
                return {
                    "source": "github",
                    "title": f"{owner}/{repo}",
                    "description": desc[:400],
                    "stars": stars,
                    "language": lang,
                    "topics": (data.get("topics") or [])[:6],
                }
        except Exception as exc:  # noqa: BLE001
            LOG.debug("GitHub unfurl failed for %s: %s", url, exc)

    # Generic HTML title + meta description (read only first ~48KB)
    try:
        with client.stream("GET", url, follow_redirects=True) as resp:
            ctype = resp.headers.get("content-type", "")
            if resp.status_code >= 400 or "html" not in ctype.lower():
                return {"source": host, "title": "", "description": ""}
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_bytes():
                chunks.append(chunk)
                total += len(chunk)
                if total >= 48_000:
                    break
            body = b"".join(chunks).decode("utf-8", errors="ignore")
            og = OG_TITLE_RE.search(body)
            tt = TITLE_RE.search(body)
            dd = META_DESC_RE.search(body)
            title = _clean_text(og.group(1) if og else (tt.group(1) if tt else ""))
            desc = _clean_text(dd.group(1)) if dd else ""
            return {"source": host, "title": title[:240], "description": desc[:400]}
    except Exception as exc:  # noqa: BLE001
        LOG.debug("HTML unfurl failed for %s: %s", url, exc)
        return {"source": host, "title": "", "description": ""}


def unfurl_pending(
    store: BookmarkStore,
    *,
    limit: int | None = None,
    workers: int = 8,
    progress_cb=None,
) -> int:
    rows = store.list_needing_unfurl(limit=limit)
    if not rows:
        return 0

    def process_row(row: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        urls = row["external_urls"][:3]  # cap per bookmark
        result: dict[str, Any] = {}
        with httpx.Client(
            timeout=8.0,
            headers={"User-Agent": "notion-mcp/0.1 (bookmark metadata fetcher)"},
        ) as client:
            for u in urls:
                result[u] = unfurl_url(u, client)
        return row["page_id"], result

    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(process_row, r) for r in rows]
        for fut in as_completed(futures):
            pid, meta = fut.result()
            store.save_unfurled(pid, meta)
            done += 1
            if progress_cb and (done % 20 == 0 or done == len(rows)):
                progress_cb(done, len(rows))
    return done
