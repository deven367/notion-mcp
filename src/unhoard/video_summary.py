"""Long-video (>30 min) duration probing, local transcription (faster-whisper / yt-dlp), and LLM summarization."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from typing import Any
from urllib.parse import urlparse
import wave

from .config import AppConfig
from .db import BookmarkStore

LOG = logging.getLogger("unhoard.video")

YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}

SUMMARY_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "key_points", "chapters"],
    "properties": {
        "summary": {"type": "string"},
        "key_points": {
            "type": "array",
            "items": {"type": "string"},
        },
        "chapters": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["timestamp", "seconds", "title", "takeaway"],
                "properties": {
                    "timestamp": {"type": "string"},
                    "seconds": {"type": "integer", "minimum": 0},
                    "title": {"type": "string"},
                    "takeaway": {"type": "string"},
                },
            },
        },
    },
}

SUMMARY_PROMPT = """You are summarizing a long talk, lecture, or podcast video from a researcher/engineer's bookmark vault.

Given the video metadata and timestamped transcript (with [MM:SS] or [H:MM:SS] markers), return ONLY valid JSON matching the schema:
- `summary`: A crisp 3-5 sentence executive summary covering the core thesis, main evidence/methods, and why it matters. No filler ("In this video, the speaker discusses...").
- `key_points`: 5-7 concrete, high-signal takeaways, formulas/ideas, or actionable lessons from the talk.
- `chapters`: 5-10 chronological sections covering the full talk from start to finish, each with:
  - `timestamp`: Human-readable timestamp like "04:15" or "1:12:30" taken from the transcript markers
  - `seconds`: Integer timestamp in seconds matching `timestamp`
  - `title`: Crisp 3-8 word section heading
  - `takeaway`: 1 concise sentence summarizing what is covered in that section."""

_ACTIVE_PROCS: dict[str, subprocess.Popen[Any]] = {}
_JOBS_LOCK = threading.Lock()
_WHISPER_LOCK = threading.Lock()
_WHISPER_CACHE: dict[str, Any] = {}


def is_youtube_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in YOUTUBE_HOSTS


def format_timestamp(seconds: float | int) -> str:
    sec = max(0, int(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_duration_human(seconds: float | None) -> str:
    if seconds is None or seconds <= 0:
        return "unknown"
    sec = int(round(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m:02d}m"
    return f"{m}m {s:02d}s"


def probe_duration(video_url: str, *, timeout: int = 25) -> float | None:
    """Return video duration in seconds using ffprobe (or yt-dlp for YouTube)."""
    if is_youtube_url(video_url):
        if shutil.which("yt-dlp"):
            proc = subprocess.run(
                ["yt-dlp", "--dump-single-json", "--skip-download", "--no-warnings", video_url],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                try:
                    data = json.loads(proc.stdout)
                    dur = data.get("duration")
                    if dur is not None:
                        return float(dur)
                except (ValueError, TypeError):
                    pass
        return None

    if not shutil.which("ffprobe"):
        raise RuntimeError("ffprobe not found on PATH (install ffmpeg)")
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            video_url,
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        return None
    val = proc.stdout.strip()
    try:
        return float(val) if val else None
    except ValueError:
        return None


def _parse_vtt_to_timestamped_text(vtt_text: str) -> str:
    """Convert WebVTT subtitle file into compact [MM:SS] deduplicated lines."""
    lines_out: list[str] = []
    cur_ts = ""
    last_text = ""
    ts_re = re.compile(r"^(\d{2}):(\d{2}):(\d{2})\.\d+\s+-->")
    tag_re = re.compile(r"<[^>]+>")

    for raw in vtt_text.splitlines():
        line = raw.strip()
        m = ts_re.match(line)
        if m:
            h, mi, s = int(m.group(1)), int(m.group(2)), int(m.group(3))
            cur_ts = format_timestamp(h * 3600 + mi * 60 + s)
            continue
        if not line or line.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")) or line.isdigit():
            continue
        cleaned = re.sub(r"\s+", " ", tag_re.sub("", line)).strip()
        if not cleaned or cleaned == last_text:
            continue
        last_text = cleaned
        if cur_ts:
            lines_out.append(f"[{cur_ts}] {cleaned}")
            cur_ts = ""
        else:
            lines_out.append(cleaned)
    return "\n".join(lines_out)


def _try_youtube_subtitles(video_url: str, tmp_dir: Path) -> str | None:
    if not shutil.which("yt-dlp"):
        return None
    out_tpl = str(tmp_dir / "subs.%(ext)s")
    proc = subprocess.run(
        [
            "yt-dlp",
            "--skip-download",
            "--write-sub",
            "--write-auto-sub",
            "--sub-lang",
            "en.*,en",
            "--sub-format",
            "vtt",
            "--no-warnings",
            "-o",
            out_tpl,
            video_url,
        ],
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    if proc.returncode != 0:
        return None
    vtts = sorted(tmp_dir.glob("subs*.vtt"))
    if not vtts:
        return None
    text = _parse_vtt_to_timestamped_text(vtts[0].read_text(encoding="utf-8", errors="ignore"))
    return text if len(text) > 200 else None


def _get_whisper_model(model_name: str):
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError(
            "faster-whisper is not installed. Run `uv sync --extra transcribe` to enable local transcription."
        ) from exc

    with _WHISPER_LOCK:
        if model_name not in _WHISPER_CACHE:
            threads = min(max(os.cpu_count() or 4, 2), 12)
            LOG.info("Loading faster-whisper model %s (int8, cpu_threads=%d)", model_name, threads)
            _WHISPER_CACHE[model_name] = WhisperModel(
                model_name,
                device="cpu",
                compute_type="int8",
                cpu_threads=threads,
            )
        return _WHISPER_CACHE[model_name]


def _extract_audio_wav(video_url: str, wav_path: Path) -> None:
    if is_youtube_url(video_url):
        if not shutil.which("yt-dlp"):
            raise RuntimeError("yt-dlp is required to download YouTube audio")
        raw_audio = wav_path.with_suffix(".m4a")
        proc = subprocess.run(
            [
                "yt-dlp",
                "-f",
                "bestaudio/best",
                "--no-warnings",
                "-o",
                str(raw_audio),
                video_url,
            ],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        if proc.returncode != 0 or not raw_audio.exists():
            raise RuntimeError(f"yt-dlp audio fetch failed: {proc.stderr[-300:]}")
        src = str(raw_audio)
    else:
        src = video_url

    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg not found on PATH")

    proc = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-i",
            src,
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(wav_path),
        ],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    if proc.returncode != 0 or not wav_path.exists():
        raise RuntimeError(f"ffmpeg audio extraction failed: {proc.stderr[-300:]}")


def _load_wav_float32(wav_path: Path):
    """Load 16kHz mono PCM16 WAV as float32 numpy array (bypasses PyAV version quirks)."""
    import numpy as np

    with wave.open(str(wav_path), "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def transcribe_video_url(
    video_url: str,
    *,
    whisper_model: str = "base.en",
    status_cb=None,
) -> tuple[str, str]:
    """Return (timestamped_transcript, engine_label)."""
    with tempfile.TemporaryDirectory(prefix="unhoard-video-") as tmp:
        tmp_dir = Path(tmp)

        if is_youtube_url(video_url):
            if status_cb:
                status_cb("Checking YouTube captions…")
            subs = _try_youtube_subtitles(video_url, tmp_dir)
            if subs:
                return subs, "yt-dlp:captions"

        wav_path = tmp_dir / "audio.wav"
        if status_cb:
            status_cb("Extracting 16kHz mono audio with ffmpeg…")
        _extract_audio_wav(video_url, wav_path)

        if status_cb:
            status_cb(f"Transcribing locally with faster-whisper ({whisper_model})…")
        model = _get_whisper_model(whisper_model)
        audio = _load_wav_float32(wav_path)
        segments, _info = model.transcribe(
            audio,
            beam_size=1,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 600},
        )
        out_lines: list[str] = []
        last_stamp = -999.0
        for seg in segments:
            text = seg.text.strip()
            if not text:
                continue
            # Stamp every ~25 seconds so transcripts stay readable & compact for the LLM
            if seg.start - last_stamp >= 25.0:
                out_lines.append(f"[{format_timestamp(seg.start)}] {text}")
                last_stamp = seg.start
            else:
                out_lines.append(text)
        transcript = "\n".join(out_lines).strip()
        if not transcript:
            raise RuntimeError("Transcription produced empty text")
        return transcript, f"faster-whisper:{whisper_model}"


def _sample_long_transcript(transcript: str, max_chars: int = 58_000) -> str:
    """Keep full transcript if within budget, otherwise sample evenly across the entire talk."""
    if len(transcript) <= max_chars:
        return transcript
    lines = transcript.splitlines()
    n_chunks = 12
    chunk_budget = max_chars // n_chunks
    step = max(1, len(lines) // n_chunks)
    sampled: list[str] = []
    for i in range(0, len(lines), step):
        block: list[str] = []
        chars = 0
        for ln in lines[i : i + step]:
            if chars + len(ln) > chunk_budget:
                break
            block.append(ln)
            chars += len(ln) + 1
        if block:
            sampled.append("\n".join(block))
    return "\n\n[...]\n\n".join(sampled)


def _extract_summary_json(raw: str) -> dict[str, Any]:
    s = raw.strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[1] if "\n" in s else s
        if s.endswith("```"):
            s = s[:-3].strip()
    data = json.loads(s)
    if isinstance(data, dict) and "summary" in data:
        return data
    if isinstance(data, dict) and isinstance(data.get("structured_output"), dict):
        return data["structured_output"]
    if isinstance(data, dict) and isinstance(data.get("result"), str):
        return _extract_summary_json(data["result"])
    raise ValueError("Model summary JSON missing expected fields")


def summarize_transcript(
    *,
    title: str,
    author: str,
    duration_seconds: float | None,
    transcript: str,
    provider: str = "codex",
    model: str = "gpt-6.2-sol",
    timeout: int = 240,
) -> dict[str, Any]:
    excerpt = _sample_long_transcript(transcript)
    prompt = (
        f"{SUMMARY_PROMPT}\n\n"
        f"TITLE: {title}\n"
        f"AUTHOR: {author}\n"
        f"DURATION: {format_duration_human(duration_seconds)}\n\n"
        f"TRANSCRIPT:\n{excerpt}"
    )

    with tempfile.TemporaryDirectory(prefix="unhoard-vsum-") as tmp:
        tmp_path = Path(tmp)
        schema_path = tmp_path / "schema.json"
        schema_path.write_text(json.dumps(SUMMARY_JSON_SCHEMA), encoding="utf-8")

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
            proc = subprocess.run(cmd, input=prompt, text=True, capture_output=True, timeout=timeout, check=False)
            if proc.returncode != 0 or not out_path.exists():
                raise RuntimeError(f"codex exec failed (rc={proc.returncode}): {proc.stderr[-300:] or proc.stdout[-300:]}")
            return _extract_summary_json(out_path.read_text(encoding="utf-8"))

        if provider == "claude":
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
                json.dumps(SUMMARY_JSON_SCHEMA),
            ]
            proc = subprocess.run(cmd, input=prompt, text=True, capture_output=True, timeout=timeout, check=False)
            if proc.returncode != 0:
                raise RuntimeError(f"claude -p failed (rc={proc.returncode}): {proc.stderr[-300:] or proc.stdout[-300:]}")
            return _extract_summary_json(proc.stdout)

        raise ValueError(f"Unsupported provider: {provider!r}")


def process_video_for_bookmark(
    config: AppConfig,
    store: BookmarkStore,
    *,
    page_id: str,
    video_url: str,
    duration_seconds: float | None = None,
    force: bool = False,
    min_seconds: int | None = None,
) -> dict[str, Any]:
    """Synchronously check duration (>30m rule), transcribe, and summarize a video."""
    threshold = min_seconds if min_seconds is not None else config.long_video_minutes * 60
    existing = store.get_video_transcript(video_url)
    if existing and existing["status"] == "done" and not force:
        return existing

    bm = store.get_bookmark(page_id)
    if not bm:
        raise ValueError(f"Bookmark not found: {page_id}")

    try:
        store.upsert_video_transcript(
            video_url=video_url,
            page_id=page_id,
            status="probing",
            status_detail="Checking video duration…",
            duration_seconds=duration_seconds,
        )
        dur = duration_seconds if (duration_seconds and duration_seconds > 0) else probe_duration(video_url)

        if dur is not None and dur < threshold and not force:
            return store.upsert_video_transcript(
                video_url=video_url,
                page_id=page_id,
                status="skipped_short",
                status_detail=f"Video is {format_duration_human(dur)} (under {threshold // 60}m auto-transcribe threshold).",
                duration_seconds=dur,
            )

        def on_status(msg: str) -> None:
            store.upsert_video_transcript(
                video_url=video_url,
                page_id=page_id,
                status="transcribing",
                status_detail=msg,
                duration_seconds=dur,
            )

        transcript, engine = transcribe_video_url(
            video_url,
            whisper_model=config.whisper_model,
            status_cb=on_status,
        )

        store.upsert_video_transcript(
            video_url=video_url,
            page_id=page_id,
            status="summarizing",
            status_detail=f"Summarizing {len(transcript.split()):,}-word transcript with {config.enrich_model}…",
            duration_seconds=dur,
            transcript=transcript,
            whisper_model=engine,
        )

        result = summarize_transcript(
            title=bm["display_title"],
            author=bm["author"],
            duration_seconds=dur,
            transcript=transcript,
            provider=config.enrich_provider,
            model=config.enrich_model,
        )

        return store.upsert_video_transcript(
            video_url=video_url,
            page_id=page_id,
            status="done",
            status_detail=f"Transcribed & summarized ({len(transcript.split()):,} words)",
            duration_seconds=dur,
            transcript=transcript,
            summary=str(result.get("summary") or "").strip(),
            key_points=[str(x).strip() for x in (result.get("key_points") or []) if str(x).strip()][:8],
            chapters=list(result.get("chapters") or [])[:12],
            whisper_model=engine,
            summary_model=f"{config.enrich_provider}:{config.enrich_model}",
        )
    except Exception as exc:  # noqa: BLE001
        LOG.exception("Video transcription/summary failed for %s", video_url)
        return store.upsert_video_transcript(
            video_url=video_url,
            page_id=page_id,
            status="error",
            status_detail=str(exc)[:400],
            duration_seconds=duration_seconds,
        )


def _reap_finished_procs_locked() -> None:
    done_urls = [u for u, p in _ACTIVE_PROCS.items() if p.poll() is not None]
    for u in done_urls:
        _ACTIVE_PROCS.pop(u, None)


def start_transcription_job(
    config: AppConfig,
    store: BookmarkStore,
    *,
    page_id: str,
    video_url: str,
    duration_seconds: float | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Spawn a single-flight child subprocess to transcribe & summarize a video.

    Running faster-whisper in a short-lived subprocess ensures the OS reclaims
    100% of Whisper/CTranslate2/ONNX memory once the job completes.
    """
    existing = store.get_video_transcript(video_url)
    if existing and existing["status"] == "done" and not force:
        return existing

    with _JOBS_LOCK:
        _reap_finished_procs_locked()
        if video_url in _ACTIVE_PROCS:
            return existing or store.upsert_video_transcript(
                video_url=video_url,
                page_id=page_id,
                status="transcribing",
                status_detail="Transcription already running…",
                duration_seconds=duration_seconds,
            )

        record = store.upsert_video_transcript(
            video_url=video_url,
            page_id=page_id,
            status="probing",
            status_detail="Queued for transcription & summary…",
            duration_seconds=duration_seconds,
        )

        cmd = [sys.executable, "-m", "unhoard.cli"]
        if config.config_path is not None:
            cmd.extend(["--config", str(config.config_path)])
        cmd.extend(["transcribe", "--page-id", page_id, "--video-url", video_url])
        if duration_seconds and duration_seconds > 0:
            cmd.extend(["--duration-seconds", str(duration_seconds)])
        if force:
            cmd.append("--force")

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        _ACTIVE_PROCS[video_url] = proc
        return record


def bookmark_video_urls(bm: dict[str, Any]) -> list[str]:
    """Collect direct video media URLs and YouTube URLs attached to a bookmark."""
    urls: list[str] = []
    seen: set[str] = set()
    for m in bm.get("media") or []:
        if m.get("type") == "video" and m.get("url") and m["url"] not in seen:
            seen.add(m["url"])
            urls.append(m["url"])
    for u in bm.get("external_urls") or []:
        if is_youtube_url(u) and u not in seen:
            seen.add(u)
            urls.append(u)
    return urls
