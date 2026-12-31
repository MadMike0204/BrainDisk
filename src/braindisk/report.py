"""Nightly digest computation & Markdown daily report archiving."""

from __future__ import annotations

from datetime import date
from typing import Any

from .config import DAILY_DIR, ensure_dirs
from .ledger import load_pending_queue


def build_daily_digest(
    snapshot: dict[str, Any],
    postponed: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Summarize what happened on `target_date` from a normalized snapshot."""
    target_str = snapshot["target_date"]
    target_dt = date.fromisoformat(target_str)

    completed_today: list[dict[str, Any]] = []
    subtasks_checked_on_open_tasks: list[dict[str, Any]] = []
    active_today: list[dict[str, Any]] = []
    created_today: list[dict[str, Any]] = []
    chronic_delay_alerts: list[dict[str, Any]] = []

    for task in snapshot.get("dated_tasks", []):
        start_s = task.get("start_date")
        end_s = task.get("end_date") or start_s
        comp = bool(task.get("completed"))
        comp_date = task.get("completed_date")
        created_date = task.get("created_date")

        in_window = False
        if start_s and end_s:
            try:
                in_window = date.fromisoformat(start_s) <= target_dt <= date.fromisoformat(end_s)
            except ValueError:
                in_window = start_s == target_str

        if created_date == target_str:
            created_today.append(_compact_task(task))

        if comp and (comp_date == target_str or (comp_date is None and in_window)):
            completed_today.append(_compact_task(task))
            continue

        if not comp and in_window:
            active_today.append(_compact_task(task))
            # Check if any subtasks were completed on an otherwise still-open multi-day task
            done_subs = [s["title"] for s in task.get("subtasks", []) if s.get("completed")]
            done_today_subs = [
                s["title"]
                for s in task.get("subtasks", [])
                if s.get("completed") and (s.get("completed_date") in (None, target_str))
            ]
            if done_subs:
                subtasks_checked_on_open_tasks.append(
                    {
                        "title": task["title"],
                        "quadrant": task["quadrant"],
                        "category": task["category"],
                        "done_subtasks": done_subs,
                        "done_today_subtasks": done_today_subs,
                        "total_subtasks": len(task.get("subtasks", [])),
                    }
                )

            p_count = int(task.get("postpone_count", 0))
            delay_days = int(task.get("cumulative_delay_days", 0))
            if p_count >= 2 or delay_days >= 5:
                chronic_delay_alerts.append(
                    {
                        "title": task["title"],
                        "initial_deadline": task.get("initial_deadline"),
                        "current_deadline": task.get("end_date"),
                        "postpone_count": p_count,
                        "cumulative_delay_days": delay_days,
                    }
                )

    for inbox_task in snapshot.get("inbox_tasks", []):
        if inbox_task.get("created_date") == target_str:
            created_today.append(_compact_task(inbox_task))
        if inbox_task.get("completed") and inbox_task.get("completed_date") == target_str:
            completed_today.append(_compact_task(inbox_task))

    open_inbox = [_compact_task(t) for t in snapshot.get("inbox_tasks", []) if not t.get("completed")]
    pending_sync = load_pending_queue()

    return {
        "date": target_str,
        "generated_at": snapshot.get("pulled_at"),
        "counts": {
            "completed_today": len(completed_today),
            "open_tasks_with_done_subtasks": len(subtasks_checked_on_open_tasks),
            "active_in_window": len(active_today),
            "created_today": len(created_today),
            "auto_postponed_tonight": len(postponed or []),
            "chronic_delay_alerts": len(chronic_delay_alerts),
            "inbox_open_total": len(open_inbox),
            "pending_offline_queue": len(pending_sync),
        },
        "completed_today": completed_today,
        "subtasks_progress_today": subtasks_checked_on_open_tasks,
        "active_in_window": active_today,
        "created_today": created_today,
        "auto_postponed_tonight": postponed or [],
        "chronic_delay_alerts": chronic_delay_alerts,
        "inbox_open": open_inbox,
        "focus": snapshot.get("focus", {}),
        "daily_report_path": str(DAILY_DIR / f"{target_str}.md"),
    }


def _compact_task(t: dict[str, Any]) -> dict[str, Any]:
    subs = t.get("subtasks", [])
    done_cnt = sum(1 for s in subs if s.get("completed"))
    return {
        "id": t.get("id"),
        "title": t.get("title"),
        "location": t.get("location"),
        "quadrant": t.get("quadrant"),
        "category": t.get("category"),
        "start_date": t.get("start_date"),
        "end_date": t.get("end_date"),
        "initial_deadline": t.get("initial_deadline"),
        "postpone_count": t.get("postpone_count", 0),
        "cumulative_delay_days": t.get("cumulative_delay_days", 0),
        "completed": t.get("completed"),
        "subtask_progress": f"{done_cnt}/{len(subs)}" if subs else None,
        "subtasks": subs,
        "note": t.get("note") or None,
    }


def render_fallback_markdown_report(digest: dict[str, Any]) -> str:
    """Deterministic clean Markdown report template (zero AI jargon) used by `--write-report`."""
    ensure_dirs()
    d = digest["date"]
    c = digest["counts"]
    lines: list[str] = [
        "---",
        f"date: {d}",
        f"completed_count: {c['completed_today']}",
        f"active_count: {c['active_in_window']}",
        f"inbox_count: {c['inbox_open_total']}",
        f"postponed_count: {c['auto_postponed_tonight']}",
        "---",
        "",
        f"# {d} 计划执行与归档日报",
        "",
        f"> 今日勾完 {c['completed_today']} 项，推进跨天子计划 {c['open_tasks_with_done_subtasks']} 项；当前排期内还有 {c['active_in_window']} 项在推，收集箱存量 {c['inbox_open_total']} 项。",
        "",
        "## 1. 今日完成与子计划推进",
    ]

    if not digest["completed_today"] and not digest["subtasks_progress_today"]:
        lines.append("- 今天没有勾选完结的整项任务或子计划。")
    else:
        for item in digest["completed_today"]:
            lines.append(f"- [x] **{item['title']}**（{item['quadrant']}｜{item['category']}）")
        for sub_p in digest["subtasks_progress_today"]:
            done_names = "、".join(sub_p["done_subtasks"])
            lines.append(
                f"- [-] **{sub_p['title']}**（跨天进行中，已勾 {len(sub_p['done_subtasks'])}/{sub_p['total_subtasks']}：{done_names}）"
            )

    lines.extend(["", "## 2. 当前排期内在推事项"])
    if not digest["active_in_window"]:
        lines.append("- 当前日期窗口内没有未完成的排期事项。")
    else:
        for item in digest["active_in_window"]:
            span = f"{item['start_date']} ~ {item['end_date']}" if item["start_date"] != item["end_date"] else item["start_date"]
            sub_tag = f"，子计划 {item['subtask_progress']}" if item["subtask_progress"] else ""
            delay_tag = (
                f"，较最初截止日 {item['initial_deadline']} 已顺延 {item['cumulative_delay_days']} 天"
                if item.get("cumulative_delay_days", 0) > 0
                else ""
            )
            lines.append(f"- [ ] **{item['title']}**（{item['quadrant']}｜{item['category']}｜{span}{sub_tag}{delay_tag}）")

    if digest["auto_postponed_tonight"] or digest["chronic_delay_alerts"]:
        lines.extend(["", "## 3. 逾期顺延与卡点提醒"])
        for p in digest["auto_postponed_tonight"]:
            lines.append(f"- 自动顺延：**{p['title']}**（原截止 `{p['old_deadline']}` -> 顺延至 `{p['new_deadline']}`）")
        for alert in digest["chronic_delay_alerts"]:
            lines.append(
                f"- 连续拖延留意：**{alert['title']}** 最初定在 `{alert['initial_deadline']}`，目前已累计顺延 {alert['postpone_count']} 次（共 {alert['cumulative_delay_days']} 天），看要不要拆小一点或退回收集箱。"
            )

    lines.extend(["", "## 4. 今日新增与收集箱概况"])
    if digest["created_today"]:
        for cr in digest["created_today"]:
            loc = "收集箱" if cr["location"] == "inbox" else f"{cr['quadrant']}（截止 {cr['end_date']}）"
            lines.append(f"- 今日新入库：**{cr['title']}** -> {loc}")
    else:
        lines.append("- 今日无新增入库计划。")
    lines.append(f"- 收集箱当前待排期共 **{c['inbox_open_total']}** 条。")

    return "\n".join(lines) + "\n"
