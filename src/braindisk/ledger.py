"""Local task baseline ledger and offline pending-sync queue.

Why this exists:
1. The remote web todo platform does not expose how many times/days an overdue task has been
   postponed once its deadline is pushed forward. Recording `initial_deadline` and
   `postpone_history` locally lets nightly reports accurately track cumulative delay.
2. When `authtoken` expires, confirmed tasks are queued in `pending_queue.json` instead of
   failing or getting lost, then flushed automatically right after re-login.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .config import LEDGER_PATH, PENDING_QUEUE_PATH, ensure_dirs


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return default


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_ledger() -> dict[str, Any]:
    ensure_dirs()
    data = _read_json(LEDGER_PATH, {"version": 1, "tasks": {}})
    if "tasks" not in data or not isinstance(data["tasks"], dict):
        data["tasks"] = {}
    return data


def save_ledger(ledger: dict[str, Any]) -> None:
    ledger["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    _write_json(LEDGER_PATH, ledger)


def sync_tasks_into_ledger(normalized_tasks: list[dict[str, Any]], today_str: str | None = None) -> dict[str, Any]:
    """Upsert normalized tasks pulled from the configured web todo app into the local baseline ledger."""
    today_val = today_str or date.today().isoformat()
    ledger = load_ledger()
    tasks_map: dict[str, dict[str, Any]] = ledger["tasks"]

    # Index any pre-seeded entries (keyed by seed:<title>) for seamless ID binding on first pull
    seed_by_title: dict[str, str] = {}
    for key, entry in list(tasks_map.items()):
        if key.startswith("seed:") and entry.get("title"):
            seed_by_title[entry["title"].strip()] = key

    for task in normalized_tasks:
        raw_id = str(task.get("id") or "").strip()
        title = str(task.get("title") or "").strip()
        if not title and not raw_id:
            continue

        key = raw_id if raw_id else f"seed:{title}"
        existing = tasks_map.get(key)

        # Migrate pre-seeded entry to real server ID if matched by title
        if existing is None and raw_id and title in seed_by_title:
            seed_key = seed_by_title.pop(title)
            existing = tasks_map.pop(seed_key)

        start_date = task.get("start_date")
        end_date = task.get("end_date")
        completed = bool(task.get("completed", False))

        if existing is None:
            entry: dict[str, Any] = {
                "task_id": raw_id or None,
                "title": title,
                "location": task.get("location", "quadrant"),
                "quadrant": task.get("quadrant"),
                "category": task.get("category"),
                "first_seen_date": today_val,
                "initial_start_date": start_date,
                "initial_deadline": end_date,
                "current_start_date": start_date,
                "current_deadline": end_date,
                "postpone_count": 0,
                "postpone_history": [],
                "completed": completed,
                "completed_date": (task.get("completed_date") or today_val) if completed else None,
                "last_seen_date": today_val,
            }
        else:
            entry = existing
            if raw_id:
                entry["task_id"] = raw_id
            entry["title"] = title
            entry["location"] = task.get("location", entry.get("location", "quadrant"))
            entry["quadrant"] = task.get("quadrant") or entry.get("quadrant")
            entry["category"] = task.get("category") or entry.get("category")
            if not entry.get("initial_start_date") and start_date:
                entry["initial_start_date"] = start_date
            if not entry.get("initial_deadline") and end_date:
                entry["initial_deadline"] = end_date

            prev_deadline = entry.get("current_deadline")
            if (
                prev_deadline
                and end_date
                and end_date > prev_deadline
                and not _already_recorded_postpone(entry.get("postpone_history", []), prev_deadline, end_date)
            ):
                entry["postpone_count"] = int(entry.get("postpone_count", 0)) + 1
                entry.setdefault("postpone_history", []).append(
                    {
                        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                        "from": prev_deadline,
                        "to": end_date,
                        "reason": "detected-shift",
                    }
                )

            entry["current_start_date"] = start_date
            entry["current_deadline"] = end_date

            was_completed = bool(entry.get("completed", False))
            entry["completed"] = completed
            if completed and not was_completed:
                entry["completed_date"] = task.get("completed_date") or today_val
            elif not completed:
                entry["completed_date"] = None
            entry["last_seen_date"] = today_val

        # Compute cumulative delay days relative to initial_deadline
        init_dl = entry.get("initial_deadline")
        curr_dl = entry.get("current_deadline")
        if init_dl and curr_dl:
            try:
                delta = (date.fromisoformat(curr_dl) - date.fromisoformat(init_dl)).days
                entry["cumulative_delay_days"] = max(0, delta)
            except ValueError:
                entry["cumulative_delay_days"] = 0
        else:
            entry["cumulative_delay_days"] = 0

        tasks_map[key] = entry

    save_ledger(ledger)
    return ledger


def record_explicit_postpone(task_id_or_title: str, old_deadline: str, new_deadline: str, reason: str = "auto-overdue") -> None:
    ledger = load_ledger()
    tasks_map = ledger["tasks"]
    target = tasks_map.get(task_id_or_title)
    if target is None:
        for entry in tasks_map.values():
            if entry.get("title") == task_id_or_title:
                target = entry
                break
    if target is None:
        return

    if not _already_recorded_postpone(target.get("postpone_history", []), old_deadline, new_deadline):
        target["postpone_count"] = int(target.get("postpone_count", 0)) + 1
        target.setdefault("postpone_history", []).append(
            {
                "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "from": old_deadline,
                "to": new_deadline,
                "reason": reason,
            }
        )
    target["current_deadline"] = new_deadline
    init_dl = target.get("initial_deadline")
    if init_dl:
        try:
            target["cumulative_delay_days"] = max(
                0, (date.fromisoformat(new_deadline) - date.fromisoformat(init_dl)).days
            )
        except ValueError:
            pass
    save_ledger(ledger)


def _already_recorded_postpone(history: list[dict[str, Any]], old_dl: str, new_dl: str) -> bool:
    return any(item.get("from") == old_dl and item.get("to") == new_dl for item in history)


# --- Pending offline sync queue ---

def load_pending_queue() -> list[dict[str, Any]]:
    ensure_dirs()
    data = _read_json(PENDING_QUEUE_PATH, [])
    return data if isinstance(data, list) else []


def enqueue_pending_tasks(tasks: list[dict[str, Any]], reason: str = "auth_expired") -> list[dict[str, Any]]:
    queue = load_pending_queue()
    now_iso = datetime.now().astimezone().isoformat(timespec="seconds")
    added: list[dict[str, Any]] = []
    for task in tasks:
        record = {
            "queue_id": uuid.uuid4().hex[:10],
            "queued_at": now_iso,
            "reason": reason,
            "status": "pending_sync",
            "task": task,
        }
        queue.append(record)
        added.append(record)
    _write_json(PENDING_QUEUE_PATH, queue)
    return added


def mark_queue_items_synced(queue_ids: set[str]) -> None:
    queue = load_pending_queue()
    now_iso = datetime.now().astimezone().isoformat(timespec="seconds")
    remaining = []
    for item in queue:
        if item.get("queue_id") in queue_ids:
            continue
        remaining.append(item)
    _write_json(PENDING_QUEUE_PATH, remaining)
