"""Batch LLM enrichment via gpt-6.2-sol (codex exec) or claude-opus-5-5 (claude -p)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from pathlib import Path
import subprocess
import tempfile
from typing import Any

from .db import BookmarkStore
from .notion_sync import NotionClient

LOG = logging.getLogger("notion_mcp.enrich")

ALLOWED_KINDS = ["Paper", "Repo", "Article", "Thread", "Talk", "Tool", "Note"]
ALLOWED_EFFORTS = ["Quick", "Medium", "Deep Read"]

BATCH_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items"],
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "page_id",
                    "clean_title",
                    "tldr",
                    "key_takeaways",
                    "kind",
                    "effort",
                    "signal_score",
                    "tags",
                ],
                "properties": {
                    "page_id": {"type": "string"},
                    "clean_title": {"type": "string"},
                    "tldr": {"type": "string"},
                    "key_takeaways": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "kind": {"type": "string", "enum": ALLOWED_KINDS},
                    "effort": {"type": "string", "enum": ALLOWED_EFFORTS},
                    "signal_score": {"type": "integer", "minimum": 1, "maximum": 5},
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
            },
        }
    },
}

SYSTEM_INSTRUCTIONS = """You curate a researcher/engineer's Twitter/X bookmark vault (mostly ML/AI papers, repos, engineering threads, systems, and essays).

For each bookmark in the input JSON list, produce ONE object with the exact same `page_id`:
- `clean_title`: Crisp, descriptive 5-12 word title that names the actual paper, repo, tool, talk, or core idea (replace vague tweet titles like "Here is the full talk:" or "This is huge").
- `tldr`: 2 concise sentences capturing WHAT this is and WHY it's worth reading (include concrete claims, results, or repo purpose—not generic fluff like "This tweet discusses...").
- `key_takeaways`: 2-3 tight, concrete bullet points (no leading bullet chars) extracted from the thread/abstract/repo description.
- `kind`: One of Paper, Repo, Article, Thread, Talk, Tool, Note.
- `effort`: Quick (<2 min), Medium (3-10 min), or Deep Read (paper/long talk/repo to study).
- `signal_score`: Integer 1 to 5:
  - 5 = landmark paper, deep original technical thread, or standout open-source repo
  - 4 = solid paper/article/tool/insightful thread worth resurfacing
  - 3 = useful reference or decent tip
  - 2 = light hot-take, minor announcement, or sparse link
  - 1 = ephemeral noise, meme, or broken/empty link
- `tags`: 2-4 concise lowercase kebab-case tags (no commas), preferring consistent canonical tags like:
  llm, interpretability, reasoning, agents, rl, inference, cuda-kernels, training, architecture,
  vision, robotics, open-source, python, systems, web-dev, papers, repos, career, writing, productivity, science.

Return ONLY valid JSON matching the schema."""


def _build_batch_payload(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    payload = []
    for r in rows:
        unfurled_summary = []
        for url, meta in (r.get("unfurled") or {}).items():
            if isinstance(meta, dict) and (meta.get("title") or meta.get("description")):
                unfurled_summary.append(
                    {
                        "url": url,
                        "title": meta.get("title", ""),
                        "description": meta.get("description", "")[:350],
                        "stars": meta.get("stars"),
                    }
                )
        payload.append(
            {
                "page_id": r["page_id"],
                "author": r["author"],
                "bookmark_type": r["bookmark_type"],
                "posted_at": (r.get("posted_at") or "")[:10],
                "raw_title": r["tweet_title"][:200],
                "text": (r.get("plain_text") or r["tweet_title"])[:2200],
                "external_urls": (r.get("external_urls") or [])[:4],
                "unfurled": unfurled_summary[:3],
            }
        )
    return payload


def _extract_json_obj(raw: str) -> dict[str, Any]:
    s = raw.strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[1] if "\n" in s else s
        if s.endswith("```"):
            s = s[:-3].strip()
    data = json.loads(s)
    # claude -p --output-format json wraps structured_output or result
    if isinstance(data, dict) and "items" in data:
        return data
    if isinstance(data, dict) and isinstance(data.get("structured_output"), dict):
        return data["structured_output"]
    if isinstance(data, dict) and isinstance(data.get("result"), str):
        return _extract_json_obj(data["result"])
    raise ValueError("Model output did not contain expected 'items' JSON object")


def call_llm_batch(
    rows: list[dict[str, Any]],
    *,
    provider: str = "codex",
    model: str = "gpt-6.2-sol",
    timeout: int = 180,
) -> list[dict[str, Any]]:
    payload = _build_batch_payload(rows)
    prompt = f"{SYSTEM_INSTRUCTIONS}\n\nINPUT BOOKMARKS:\n{json.dumps(payload, ensure_ascii=False)}"

    with tempfile.TemporaryDirectory(prefix="notion-mcp-enrich-") as tmp:
        tmp_path = Path(tmp)
        schema_path = tmp_path / "schema.json"
        schema_path.write_text(json.dumps(BATCH_JSON_SCHEMA), encoding="utf-8")

        if provider == "codex":
            out_path = tmp_path / "out.json"
            cmd = [
                "codex",
                "exec",
                "--model",
                model,
                "-c",
                "model_reasoning_effort=low",
                "--ephemeral",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "--output-schema",
                str(schema_path),
                "-o",
                str(out_path),
                "-",
            ]
            proc = subprocess.run(
                cmd,
                input=prompt,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
            if proc.returncode != 0 or not out_path.exists():
                raise RuntimeError(
                    f"codex exec failed (rc={proc.returncode}): {proc.stderr[-400:] or proc.stdout[-400:]}"
                )
            parsed = _extract_json_obj(out_path.read_text(encoding="utf-8"))
        elif provider == "claude":
            cmd = [
                "claude",
                "-p",
                "--model",
                model,
                "--effort",
                "low",
                "--no-session-persistence",
                "--output-format",
                "json",
                "--json-schema",
                json.dumps(BATCH_JSON_SCHEMA),
            ]
            proc = subprocess.run(
                cmd,
                input=prompt,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(
                    f"claude -p failed (rc={proc.returncode}): {proc.stderr[-400:] or proc.stdout[-400:]}"
                )
            parsed = _extract_json_obj(proc.stdout)
        else:
            raise ValueError(f"Unsupported provider: {provider!r} (expected 'codex' or 'claude')")

    items = parsed.get("items")
    if not isinstance(items, list):
        raise ValueError("Parsed enrichment JSON missing 'items' list")
    return items


@dataclass
class EnrichReport:
    enriched: int = 0
    failed_batches: int = 0
    tags_pushed: int = 0


def _normalize_tags(tags: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for t in tags:
        clean = t.lower().replace(",", "").replace(" ", "-").strip("- ")
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean[:36])
    return out[:5]


def enrich_bookmarks(
    store: BookmarkStore,
    *,
    provider: str = "codex",
    model: str = "gpt-6.2-sol",
    batch_size: int = 12,
    limit: int | None = None,
    force: bool = False,
    notion_client: NotionClient | None = None,
    push_tags: bool = False,
    progress_cb=None,
) -> EnrichReport:
    report = EnrichReport()
    rows = store.list_needing_enrichment(limit=limit, force=force)
    if not rows:
        return report

    model_label = f"{provider}:{model}"
    total = len(rows)

    for start in range(0, total, batch_size):
        batch = rows[start : start + batch_size]
        valid_ids = {r["page_id"] for r in batch}
        try:
            results = call_llm_batch(batch, provider=provider, model=model)
            for item in results:
                pid = item.get("page_id")
                if pid not in valid_ids:
                    continue
                kind = item.get("kind") if item.get("kind") in ALLOWED_KINDS else "Note"
                effort = item.get("effort") if item.get("effort") in ALLOWED_EFFORTS else "Quick"
                score = max(1, min(5, int(item.get("signal_score", 3))))
                tags = _normalize_tags(item.get("tags") or [])
                takeaways = [str(x).strip() for x in (item.get("key_takeaways") or []) if str(x).strip()][:4]
                store.save_enrichment(
                    pid,
                    clean_title=str(item.get("clean_title") or "").strip()[:220],
                    tldr=str(item.get("tldr") or "").strip()[:600],
                    key_takeaways=takeaways,
                    kind=kind,
                    effort=effort,
                    signal_score=score,
                    tags=tags,
                    model=model_label,
                )
                report.enriched += 1
                if push_tags and notion_client is not None and tags:
                    try:
                        notion_client.update_tags(pid, tags)
                        store.mark_tags_synced(pid, tags)
                        report.tags_pushed += 1
                    except Exception as exc:  # noqa: BLE001
                        LOG.warning("Tag push failed for %s: %s", pid, exc)
        except Exception as exc:  # noqa: BLE001
            LOG.error("Batch %d..%d failed: %s", start, start + len(batch), exc)
            report.failed_batches += 1

        if progress_cb:
            progress_cb(min(start + len(batch), total), total, report.enriched)

    return report


def push_pending_tags(store: BookmarkStore, notion_client: NotionClient, *, limit: int | None = None, progress_cb=None) -> int:
    rows = store.list_needing_tag_sync(limit=limit)
    pushed = 0
    for idx, row in enumerate(rows, start=1):
        tags = row["tags"]
        if not tags:
            continue
        notion_client.update_tags(row["page_id"], tags)
        store.mark_tags_synced(row["page_id"], tags)
        pushed += 1
        if progress_cb and (idx % 20 == 0 or idx == len(rows)):
            progress_cb(idx, len(rows))
    return pushed
