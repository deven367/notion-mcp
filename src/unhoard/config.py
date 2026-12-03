"""Configuration loading and private secret file helpers."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import stat
import tomllib

DEFAULT_CONFIG_PATH = Path("~/.config/unhoard/config.toml")


def load_env_file(path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE env file without printing or leaking values."""
    path = path.expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(f"Env file not found: {path}")
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key] = val
    return values


def ensure_private_dir(path: Path) -> Path:
    path = path.expanduser().resolve()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def check_private_file(path: Path) -> None:
    st = path.stat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
        raise PermissionError(f"Secret file must be owned by current user: {path}")


@dataclass(frozen=True)
class AppConfig:
    notion_env: Path
    state_dir: Path
    openmail_env: Path | None = None
    recipient_email: str = ""
    dashboard_url: str = "http://127.0.0.1:8765"
    daily_deck_size: int = 5
    digest_items: int = 4
    enrich_provider: str = "codex"
    enrich_model: str = "gpt-6.2-sol"
    long_video_minutes: int = 30
    whisper_model: str = "base.en"
    config_path: Path | None = None

    @property
    def db_path(self) -> Path:
        return ensure_private_dir(self.state_dir) / "bookmarks.sqlite3"

    @property
    def digests_dir(self) -> Path:
        return ensure_private_dir(self.state_dir / "digests")

    def notion_credentials(self) -> tuple[str, str]:
        """Return (api_key, database_id) from env vars or notion_env file."""
        api_key = os.environ.get("NOTION_API_KEY")
        db_id = os.environ.get("NOTION_DATABASE_ID")
        if api_key and db_id:
            return api_key.strip(), db_id.strip().replace("-", "")
        check_private_file(self.notion_env)
        env = load_env_file(self.notion_env)
        api_key = api_key or env.get("NOTION_API_KEY", "")
        db_id = db_id or env.get("NOTION_DATABASE_ID", "")
        if not api_key or not db_id:
            raise RuntimeError("Missing NOTION_API_KEY or NOTION_DATABASE_ID in notion.env")
        return api_key.strip(), db_id.strip().replace("-", "")

    def openmail_environment(self) -> dict[str, str]:
        """Return a subprocess environment dict containing OpenMail credentials."""
        if self.openmail_env is None:
            raise RuntimeError("openmail_env is not configured in config.toml")
        check_private_file(self.openmail_env)
        extra = load_env_file(self.openmail_env)
        if "OPENMAIL_API_KEY" not in extra or "OPENMAIL_INBOX_ID" not in extra:
            raise RuntimeError("Missing OPENMAIL_API_KEY or OPENMAIL_INBOX_ID in openmail.env")
        env = dict(os.environ)
        env.update(extra)
        return env

    @classmethod
    def load(cls, path: Path | str | None = None) -> "AppConfig":
        cfg_path = Path(path or os.environ.get("UNHOARD_CONFIG") or DEFAULT_CONFIG_PATH).expanduser().resolve()
        if not cfg_path.exists():
            raise FileNotFoundError(
                f"Config file not found at {cfg_path}. Run `unhoard init` or set UNHOARD_CONFIG."
            )
        with cfg_path.open("rb") as f:
            raw = tomllib.load(f)
        openmail_raw = raw.get("openmail_env")
        openmail_path = Path(openmail_raw).expanduser().resolve() if openmail_raw else None
        return cls(
            notion_env=Path(raw["notion_env"]).expanduser().resolve(),
            state_dir=Path(raw.get("state_dir", "~/.local/state/unhoard")).expanduser().resolve(),
            openmail_env=openmail_path,
            recipient_email=str(raw.get("recipient_email", "")).strip(),
            dashboard_url=raw.get("dashboard_url", "http://127.0.0.1:8765").rstrip("/"),
            daily_deck_size=int(raw.get("daily_deck_size", 5)),
            digest_items=int(raw.get("digest_items", 4)),
            enrich_provider=str(raw.get("enrich_provider", "codex")),
            enrich_model=str(raw.get("enrich_model", "gpt-6.2-sol")),
            long_video_minutes=int(raw.get("long_video_minutes", 30)),
            whisper_model=str(raw.get("whisper_model", "base.en")),
            config_path=cfg_path,
        )
