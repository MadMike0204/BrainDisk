"""Paths and runtime configuration for BrainDisk."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

REPO_ROOT = Path(os.environ.get("BRAINDISK_ROOT", Path(__file__).resolve().parents[2])).resolve()

AUTH_DIR = REPO_ROOT / ".auth"
PROFILE_DIR = AUTH_DIR / "browser_profile"
QR_IMAGE_PATH = AUTH_DIR / "login_qr.png"
AUTH_META_PATH = AUTH_DIR / "auth_state.json"

STATE_DIR = REPO_ROOT / "state"
LEDGER_PATH = STATE_DIR / "task_ledger.json"
PENDING_QUEUE_PATH = STATE_DIR / "pending_queue.json"
SNAPSHOT_PATH = STATE_DIR / "latest_snapshot.json"
RAW_CAPTURE_PATH = STATE_DIR / "raw_latest.json"

INBOX_DIR = REPO_ROOT / "inbox"
INCUBATOR_DIR = REPO_ROOT / "incubator"
DAILY_DIR = REPO_ROOT / "daily"
ROUTINES_DIR = REPO_ROOT / "routines"

# Quadrant canonical mapping
QUADRANT_ALIASES: dict[str, str] = {
    "I": "重要且紧急",
    "1": "重要且紧急",
    "!!!!": "重要且紧急",
    "重要且紧急": "重要且紧急",
    "II": "重要不紧急",
    "2": "重要不紧急",
    "!!": "重要不紧急",
    "重要不紧急": "重要不紧急",
    "III": "紧急不重要",
    "3": "紧急不重要",
    "!!!": "紧急不重要",
    "紧急不重要": "紧急不重要",
    "IV": "不重要不紧急",
    "4": "不重要不紧急",
    "!": "不重要不紧急",
    "不重要不紧急": "不重要不紧急",
}


def resolve_default_config_path() -> Path:
    """Locate runtime config.json from env override, repo root, or sibling server folder."""
    env_override = os.environ.get("BRAINDISK_CONFIG") or os.environ.get("BRAINDISK_BRIDGE_CONFIG")
    if env_override:
        return Path(env_override).expanduser().resolve()
    local_cfg = REPO_ROOT / "config.json"
    if local_cfg.exists():
        return local_cfg
    sibling_server_cfg = REPO_ROOT.parent / "server" / "BrainDiskBridge" / "config.json"
    if sibling_server_cfg.exists():
        return sibling_server_cfg
    return local_cfg


def load_app_config(config_path: Path | None = None) -> dict[str, Any]:
    """Load runtime config dict if present, otherwise return empty dict."""
    path = config_path or resolve_default_config_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_todo_app_name(cfg: dict[str, Any] | None = None) -> str:
    """Return configured display name for the target web todo app."""
    active = cfg if cfg is not None else load_app_config()
    return str(active.get("todo_app_name") or os.environ.get("BRAINDISK_TODO_APP_NAME") or "Web 待办平台").strip()


def get_todo_endpoints(cfg: dict[str, Any] | None = None) -> dict[str, str]:
    """Resolve target web todo URLs and API path markers from config.json or environment."""
    active = cfg if cfg is not None else load_app_config()
    base_url = str(active.get("todo_base_url") or os.environ.get("BRAINDISK_TODO_BASE_URL") or "").strip().rstrip("/")
    if not base_url or "example.com" in base_url:
        raise RuntimeError(
            "未配置有效的目标 Web 待办地址：请在 config.json 中设置 `todo_base_url`（参考 config.example.json）。"
        )

    raw_pc_path = str(active.get("todo_pc_path") if active.get("todo_pc_path") is not None else (os.environ.get("BRAINDISK_TODO_PC_PATH") or "/pc/")).strip()
    clean_seg = raw_pc_path.strip("/")
    pc_url = f"{base_url}/{clean_seg}/" if clean_seg else f"{base_url}/"

    routes = active.get("todo_routes") if isinstance(active.get("todo_routes"), dict) else {}
    return {
        "app_name": get_todo_app_name(active),
        "base_url": base_url,
        "pc_url": pc_url,
        "login_url": f"{pc_url}{routes.get('login', '#/login')}",
        "home_url": f"{pc_url}{routes.get('home', '#/home')}",
        "view_url": f"{pc_url}{routes.get('view', '#/view')}",
        "focus_url": f"{pc_url}{routes.get('focus', '#/attention')}",
        "api_index_path": str(routes.get("api_index_path") or "/api/v3/todolist/index.html"),
        "api_undated_path": str(routes.get("api_undated_path") or "/api/v3/todolist/undated.html"),
    }


def ensure_dirs() -> None:
    """Create all standard workspace directories if missing."""
    for directory in (
        AUTH_DIR,
        PROFILE_DIR,
        STATE_DIR,
        INBOX_DIR,
        INCUBATOR_DIR,
        DAILY_DIR,
        ROUTINES_DIR,
    ):
        directory.mkdir(parents=True, exist_ok=True)


def find_browser_executable() -> str | None:
    """Locate local Chrome or Edge binary on Windows to avoid downloading Chromium."""
    env_override = os.environ.get("BRAINDISK_BROWSER_PATH")
    if env_override and Path(env_override).exists():
        return env_override

    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for candidate in candidates:
        if Path(candidate).exists():
            return candidate
    return None
