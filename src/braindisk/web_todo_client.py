"""Headless & persistent-profile Playwright adapter for Vue 3 / Pinia + Element-Plus web todo apps.

All target hostnames and route fragments are loaded dynamically from `config.json` (or environment
variables) rather than hardcoded in source. Reads in-memory state from the user's authenticated
Pinia store (`$pinia._s.get('todo')`) and performs mutations via standard UI interactions.
"""

from __future__ import annotations

import contextlib
import json
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterator
from urllib.parse import urlparse

from playwright.sync_api import BrowserContext, Page, Response, sync_playwright

from .config import (
    AUTH_META_PATH,
    PROFILE_DIR,
    QR_IMAGE_PATH,
    QUADRANT_ALIASES,
    RAW_CAPTURE_PATH,
    SNAPSHOT_PATH,
    ensure_dirs,
    find_browser_executable,
    get_todo_endpoints,
)
from .ledger import record_explicit_postpone, sync_tasks_into_ledger

SHANGHAI_TZ = timezone(timedelta(hours=8))

# Quadrant panel level mapping:
# 1 = 紧急不重要 (左上), 2 = 重要且紧急 (右上), 3 = 不重要不紧急 (左下), 4 = 重要不紧急 (右下)
LEVEL_TO_QUADRANT: dict[int, str] = {
    1: "紧急不重要",
    2: "重要且紧急",
    3: "不重要不紧急",
    4: "重要不紧急",
}


class AuthExpiredError(RuntimeError):
    """Raised when the persistent browser profile is not logged in or token expired."""


class ApiCapture:
    """Monitors API responses to detect auth failures and completion of initial data load."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.by_path: dict[str, list[dict[str, Any]]] = {}
        self.auth_failed: bool = False
        self.auth_fail_message: str | None = None

    def attach(self, page: Page) -> None:
        page.on("response", self._on_response)

    def _on_response(self, response: Response) -> None:
        url = response.url
        if not url.startswith(self.base_url) or "/api/" not in url:
            return
        parsed_path = urlparse(url).path
        try:
            payload = response.json()
        except Exception:
            return

        code = payload.get("code") if isinstance(payload, dict) else None
        msg = str(payload.get("message") or payload.get("msg") or "") if isinstance(payload, dict) else ""
        if code in (401, 403, 1001, 1002, 4001, -401) or any(
            kw in msg for kw in ("未登录", "重新登录", "登录失效", "token", "Token", "授权")
        ):
            self.auth_failed = True
            self.auth_fail_message = f"code={code} msg={msg}"

        self.by_path.setdefault(parsed_path, []).append(
            {
                "url": url,
                "status": response.status,
                "code": code,
                "message": msg,
                "captured_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
            }
        )

    def has_path(self, path: str) -> bool:
        return bool(self.by_path.get(path))


@contextlib.contextmanager
def open_persistent_page(headless: bool = True) -> Iterator[tuple[BrowserContext, Page]]:
    """Open local Chrome/Edge with persistent profile under .auth/browser_profile."""
    ensure_dirs()
    exe_path = find_browser_executable()
    with sync_playwright() as p:
        launch_kwargs: dict[str, Any] = {
            "user_data_dir": str(PROFILE_DIR),
            "headless": headless,
            "viewport": {"width": 1440, "height": 900},
            "locale": "zh-CN",
            "timezone_id": "Asia/Shanghai",
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
            ],
        }
        if exe_path:
            launch_kwargs["executable_path"] = exe_path

        context = p.chromium.launch_persistent_context(**launch_kwargs)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            yield context, page
        finally:
            context.close()


def _write_auth_meta(authenticated: bool, reason: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    ensure_dirs()
    payload: dict[str, Any] = {
        "authenticated": authenticated,
        "reason": reason,
        "checked_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
    }
    if extra:
        payload.update(extra)
    AUTH_META_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def _is_on_login(page: Page) -> bool:
    return "/login" in page.url


def _ensure_agreement_checked(page: Page) -> None:
    """Check the user agreement checkbox (.el-checkbox__inner) without clicking the policy hyperlink."""
    try:
        box_label = page.locator("label.el-checkbox").first
        if box_label.count() > 0 and "is-checked" not in (box_label.get_attribute("class") or ""):
            inner = box_label.locator(".el-checkbox__inner").first
            if inner.count() > 0 and inner.is_visible(timeout=1500):
                inner.click(timeout=1500)
    except Exception:
        pass


def _switch_to_qr_tab(page: Page) -> None:
    """Ensure user agreement is checked and QR code (.qrCode img) is visible."""
    _ensure_agreement_checked(page)
    page.wait_for_timeout(250)
    try:
        qr_img = page.locator(".qrCode img").first
        if qr_img.count() > 0 and qr_img.is_visible(timeout=1000):
            return
        qr_btn = page.locator(".other-btns > div").filter(has_text="APP扫码").first
        if qr_btn.count() > 0 and qr_btn.is_visible(timeout=1500):
            qr_btn.click(timeout=1500)
            page.wait_for_timeout(1000)
    except Exception:
        pass


def _wait_for_home_store_ready(
    page: Page,
    capture: ApiCapture,
    endpoints: dict[str, str],
    timeout_sec: float = 14.0,
) -> None:
    """Wait until home Pinia `todo` store finishes initial fetch, or raise AuthExpiredError."""
    idx_path = endpoints["api_index_path"]
    undated_path = endpoints["api_undated_path"]
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if _is_on_login(page) or capture.auth_failed:
            _write_auth_meta(False, capture.auth_fail_message or "redirected_to_login")
            raise AuthExpiredError("Login session expired. Run `braindisk auth login` or `braindisk auth qr`.")

        if capture.has_path(idx_path) and capture.has_path(undated_path):
            ready = page.evaluate(
                """() => {
                    const pinia = document.querySelector('#app')?.__vue_app__?.config?.globalProperties?.$pinia;
                    const todo = pinia?._s?.get('todo');
                    const user = pinia?._s?.get('user');
                    return Boolean(todo && !todo.loading && user && user.token);
                }"""
            )
            if ready:
                page.wait_for_timeout(500)
                _write_auth_meta(True, "ok")
                return
        page.wait_for_timeout(300)

    if _is_on_login(page) or capture.auth_failed:
        _write_auth_meta(False, capture.auth_fail_message or "redirected_to_login")
        raise AuthExpiredError("Login session expired. Run `braindisk auth login` or `braindisk auth qr`.")


def check_auth_status() -> dict[str, Any]:
    """Fast headless check whether the persistent profile has an active login session."""
    ep = get_todo_endpoints()
    with open_persistent_page(headless=True) as (_, page):
        capture = ApiCapture(ep["base_url"])
        capture.attach(page)
        page.goto(ep["home_url"], wait_until="domcontentloaded", timeout=20000)
        try:
            _wait_for_home_store_ready(page, capture, ep, timeout_sec=10.0)
            return _write_auth_meta(True, "ok", {"url": page.url})
        except AuthExpiredError:
            return _write_auth_meta(
                False,
                capture.auth_fail_message or "redirected_to_login",
                {"url": page.url},
            )


def login_interactive(timeout_sec: int = 180) -> dict[str, Any]:
    """Open a visible desktop Chrome window for QR scan or SMS login, then persist session."""
    ep = get_todo_endpoints()
    idx_path = ep["api_index_path"]
    with open_persistent_page(headless=False) as (_, page):
        capture = ApiCapture(ep["base_url"])
        capture.attach(page)
        page.goto(ep["home_url"], wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(1500)

        if not _is_on_login(page) and capture.has_path(idx_path) and not capture.auth_failed:
            return _write_auth_meta(True, "already_logged_in", {"mode": "interactive"})

        _switch_to_qr_tab(page)
        page.wait_for_timeout(800)
        try:
            loc = page.locator(".login-left").first
            if loc.count() > 0 and loc.is_visible(timeout=1000):
                loc.screenshot(path=str(QR_IMAGE_PATH))
        except Exception:
            pass
        print(f"Waiting for login in Chrome window (QR also saved to {QR_IMAGE_PATH})...", file=sys.stderr, flush=True)

        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            if not _is_on_login(page) and capture.has_path(idx_path) and not capture.auth_failed:
                page.wait_for_timeout(1500)
                return _write_auth_meta(True, "interactive_login_success", {"mode": "interactive"})
            page.wait_for_timeout(500)

        return _write_auth_meta(False, "interactive_login_timeout", {"mode": "interactive"})


def login_qr_headless(wait_sec: int = 120, qr_only: bool = False) -> dict[str, Any]:
    """Export login QR code screenshot headlessly (ideal for QQ bot / remote scan) and optionally wait."""
    ep = get_todo_endpoints()
    idx_path = ep["api_index_path"]
    with open_persistent_page(headless=True) as (_, page):
        capture = ApiCapture(ep["base_url"])
        capture.attach(page)
        page.goto(ep["home_url"], wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(1500)

        if not _is_on_login(page) and capture.has_path(idx_path) and not capture.auth_failed:
            return _write_auth_meta(True, "already_logged_in", {"mode": "qr_headless"})

        if not _is_on_login(page):
            page.goto(ep["login_url"], wait_until="domcontentloaded", timeout=20000)
            page.wait_for_timeout(1200)

        _switch_to_qr_tab(page)
        page.wait_for_timeout(1000)

        QR_IMAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
        captured_element = False
        for selector in (".login-left", ".qrCode img", "canvas", ".login-box"):
            try:
                loc = page.locator(selector).first
                if loc.count() > 0 and loc.is_visible(timeout=1000):
                    box = loc.bounding_box()
                    if box and box["width"] >= 100 and box["height"] >= 100:
                        pad = 32
                        clip = {
                            "x": max(0, box["x"] - pad),
                            "y": max(0, box["y"] - pad),
                            "width": min(1440 - max(0, box["x"] - pad), box["width"] + pad * 2),
                            "height": min(900 - max(0, box["y"] - pad), box["height"] + pad * 2),
                        }
                        page.screenshot(path=str(QR_IMAGE_PATH), clip=clip)
                        captured_element = True
                        break
            except Exception:
                continue

        if not captured_element:
            page.screenshot(path=str(QR_IMAGE_PATH), full_page=False)

        print(f"QR_READY: {QR_IMAGE_PATH}", file=sys.stderr, flush=True)

        if qr_only or wait_sec <= 0:
            return _write_auth_meta(False, "qr_exported_waiting_scan", {"qr_path": str(QR_IMAGE_PATH)})

        deadline = time.time() + wait_sec
        while time.time() < deadline:
            if not _is_on_login(page) and capture.has_path(idx_path) and not capture.auth_failed:
                page.wait_for_timeout(1500)
                return _write_auth_meta(True, "qr_headless_login_success", {"qr_path": str(QR_IMAGE_PATH)})
            page.wait_for_timeout(600)

        return _write_auth_meta(False, "qr_scan_timeout", {"qr_path": str(QR_IMAGE_PATH)})


def pull_snapshot(target_date: str | None = None, dump_raw: bool = False) -> dict[str, Any]:
    """Headlessly load home Pinia store and focus overview into a normalized snapshot."""
    ep = get_todo_endpoints()
    date_str = target_date or datetime.now(SHANGHAI_TZ).date().isoformat()

    with open_persistent_page(headless=True) as (_, page):
        capture = ApiCapture(ep["base_url"])
        capture.attach(page)
        page.goto(ep["home_url"], wait_until="domcontentloaded", timeout=25000)
        _wait_for_home_store_ready(page, capture, ep, timeout_sec=15.0)

        # Switch Pinia store's currentDate to target_date so `quadrantsData` accurately expands recurring tasks
        raw_store = page.evaluate(
            """async (isoDate) => {
                const pinia = document.querySelector('#app').__vue_app__.config.globalProperties.$pinia;
                const todo = pinia._s.get('todo');
                const targetDt = new Date(isoDate + 'T00:00:00+08:00');
                if (typeof todo.DateChange === 'function') {
                    await todo.DateChange(targetDt);
                }
                return JSON.parse(JSON.stringify({
                    cateList: todo.cateList || [],
                    todoList: todo.todoList || [],
                    undatedList: todo.undatedList || [],
                    repeatList: todo.repeatList || [],
                    quadrantsData: todo.quadrantsData || {}
                }));
            }""",
            date_str,
        )

        # Also read focus timer overview
        focus_summary = {"today_sessions": 0, "today_minutes": 0, "total_sessions": 0, "total_minutes": 0}
        try:
            page.goto(ep["focus_url"], wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(1800)
            focus_text = page.evaluate("() => document.querySelector('#app')?.innerText || ''")
            focus_summary = _parse_focus_text(focus_text)
        except Exception:
            pass

    if dump_raw:
        RAW_CAPTURE_PATH.write_text(
            json.dumps({"store": raw_store, "focus": focus_summary}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    snapshot = _normalize_pinia_store(raw_store, focus_summary, date_str)
    all_tasks = snapshot["dated_tasks"] + snapshot["inbox_tasks"]
    ledger = sync_tasks_into_ledger([t for t in all_tasks if not t.get("is_recurring")], today_str=date_str)

    tasks_map = ledger.get("tasks", {})
    for item in all_tasks:
        if item.get("is_recurring"):
            continue
        tid = str(item.get("id") or "")
        ledger_entry = tasks_map.get(tid) or tasks_map.get(f"seed:{item.get('title', '')}")
        if ledger_entry:
            item["initial_deadline"] = ledger_entry.get("initial_deadline")
            item["postpone_count"] = ledger_entry.get("postpone_count", 0)
            item["cumulative_delay_days"] = ledger_entry.get("cumulative_delay_days", 0)

    SNAPSHOT_PATH.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return snapshot


def _ts_to_shanghai_date(val: Any) -> str | None:
    """Convert backend Unix timestamp to Asia/Shanghai YYYY-MM-DD.

    Note: Target backend stores timestamps parsed from UTC ISO strings without 'Z'
    in a UTC+8 environment (shifted by -28800s). Adding 28800s restores exact local date/time.
    """
    if not val:
        return None
    try:
        ts = float(val)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    if ts > 1e11:
        ts /= 1000.0
    return datetime.fromtimestamp(ts + 28800, tz=SHANGHAI_TZ).date().isoformat()


def _parse_focus_text(text: str) -> dict[str, int]:
    def _grab(pattern: str) -> int:
        m = re.search(pattern, text)
        return int(m.group(1)) if m else 0

    return {
        "today_sessions": _grab(r"今日专注次数\s*(\d+)\s*次"),
        "today_minutes": _grab(r"今日专注时长\s*(\d+)\s*min"),
        "total_sessions": _grab(r"总专注次数\s*(\d+)\s*次"),
        "total_minutes": _grab(r"总专注时长\s*(\d+)\s*min"),
    }


def _normalize_pinia_store(raw_store: dict[str, Any], focus: dict[str, Any], target_date: str) -> dict[str, Any]:
    cate_map: dict[str, str] = {"": "无分类", "all": "全部"}
    categories: list[dict[str, Any]] = []
    for c in raw_store.get("cateList", []):
        cuuid = str(c.get("uuid") or "")
        ctitle = str(c.get("title") or "").strip()
        cid = int(c.get("id") or 0)
        if cuuid and ctitle:
            cate_map[cuuid] = ctitle
        if cid > 0:
            categories.append({"id": cid, "uuid": cuuid, "name": ctitle})

    level_map = dict(LEVEL_TO_QUADRANT)
    quads_raw = raw_store.get("quadrantsData") or {}
    for q in quads_raw.values():
        if isinstance(q, dict) and q.get("level") and q.get("title"):
            level_map[int(q["level"])] = str(q["title"]).strip()

    dated_tasks: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for item in raw_store.get("todoList", []):
        if item.get("ppid"):
            continue
        norm = _normalize_pinia_task(item, "quadrant", cate_map, level_map)
        dedup_k = norm["id"] or f"{norm['title']}::{norm['start_date']}"
        if dedup_k in seen_keys:
            continue
        seen_keys.add(dedup_k)
        dated_tasks.append(norm)

    # Include recurring habit instances active on target_date from quadrantsData[1..4].list
    for q in quads_raw.values():
        if not isinstance(q, dict):
            continue
        for q_item in q.get("list") or []:
            if int(q_item.get("type") or 0) == 2:
                rec_norm = _normalize_pinia_task(q_item, "quadrant", cate_map, level_map, is_recurring=True)
                if not rec_norm["start_date"]:
                    rec_norm["start_date"] = target_date
                    rec_norm["end_date"] = target_date
                rec_k = f"{rec_norm['title']}::{rec_norm['start_date']}"
                if rec_k in seen_keys or (rec_norm["id"] and rec_norm["id"] in seen_keys):
                    continue
                seen_keys.add(rec_k)
                dated_tasks.append(rec_norm)

    inbox_tasks: list[dict[str, Any]] = []
    for item in raw_store.get("undatedList", []):
        if item.get("ppid"):
            continue
        inbox_tasks.append(_normalize_pinia_task(item, "inbox", cate_map, level_map))

    return {
        "target_date": target_date,
        "pulled_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        "categories": categories,
        "dated_tasks": dated_tasks,
        "inbox_tasks": inbox_tasks,
        "focus": focus,
    }


def _normalize_pinia_task(
    raw: dict[str, Any],
    location: str,
    cate_map: dict[str, str],
    level_map: dict[int, str],
    is_recurring: bool = False,
) -> dict[str, Any]:
    uuid_val = str(raw.get("uuid") or raw.get("rid") or "")
    title = str(raw.get("title") or "").strip()
    note = str(raw.get("content") or "").strip()
    level = int(raw.get("level") or 3)
    quadrant = level_map.get(level, "不重要不紧急")

    cate_uuid = str(raw.get("cate_uuid") or "")
    category = cate_map.get(cate_uuid, "无分类")

    start_date = _ts_to_shanghai_date(raw.get("todo_date") or raw.get("start_time"))
    delay_days = int(raw.get("delay") or 0)
    end_date: str | None = None
    if start_date:
        end_date = (date.fromisoformat(start_date) + timedelta(days=max(0, delay_days))).isoformat()

    completed = int(raw.get("status") or 0) == 1
    completed_date = _ts_to_shanghai_date(raw.get("finish_time"))
    updated_date = _ts_to_shanghai_date(raw.get("update_time"))

    subtasks: list[dict[str, Any]] = []
    for child in sorted(raw.get("child_list") or [], key=lambda x: int(x.get("sort") or 0)):
        c_done = int(child.get("status") or 0) == 1
        subtasks.append(
            {
                "id": str(child.get("uuid") or ""),
                "title": str(child.get("title") or "").strip(),
                "completed": c_done,
                "completed_date": _ts_to_shanghai_date(child.get("finish_time")),
                "updated_date": _ts_to_shanghai_date(child.get("update_time")),
            }
        )

    return {
        "id": uuid_val,
        "title": title,
        "location": location,
        "is_recurring": is_recurring or int(raw.get("type") or 1) == 2,
        "quadrant": quadrant,
        "level": level,
        "category": category,
        "category_uuid": cate_uuid or None,
        "start_date": start_date,
        "end_date": end_date,
        "delay_days": delay_days,
        "completed": completed,
        "completed_date": completed_date,
        "updated_date": updated_date,
        "subtasks": subtasks,
        "note": note,
    }


# --- UI Mutation Flows (Push & Auto-Postpone) ---

def push_tasks_headless(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Create confirmed tasks in the configured web todo app via persistent headless Chrome."""
    ep = get_todo_endpoints()
    results: list[dict[str, Any]] = []
    with open_persistent_page(headless=True) as (_, page):
        capture = ApiCapture(ep["base_url"])
        capture.attach(page)
        page.goto(ep["home_url"], wait_until="domcontentloaded", timeout=25000)
        _wait_for_home_store_ready(page, capture, ep, timeout_sec=15.0)

        for spec in tasks:
            res = _apply_single_task_ui(page, spec)
            results.append(res)

    # Refresh snapshot & ledger immediately so new tasks get bound to their server UUIDs
    pull_snapshot(dump_raw=False)
    return results


def _set_inbox_panel_open(page: Page, want_open: bool) -> None:
    """Deterministically open (`want_open=True`) or close (`want_open=False`) the Inbox view."""
    is_open = bool(
        page.evaluate(
            """() => {
                const todo = document.querySelector('#app')?.__vue_app__?.config?.globalProperties?.$pinia?._s?.get('todo');
                if (todo && typeof todo.showUndated === 'boolean') return todo.showUndated;
                const box = document.querySelector('.classify-box');
                return Boolean(box && box.classList.contains('checked'));
            }"""
        )
    )
    if is_open != want_open:
        box = page.locator(".classify-box").first
        if box.count() > 0 and box.is_visible(timeout=2000):
            box.click(timeout=2000)
            page.wait_for_timeout(600)
        else:
            page.evaluate(
                """(flag) => {
                    const todo = document.querySelector('#app')?.__vue_app__?.config?.globalProperties?.$pinia?._s?.get('todo');
                    if (todo) todo.showUndated = flag;
                }""",
                want_open,
            )
            page.wait_for_timeout(400)


def _apply_single_task_ui(page: Page, spec: dict[str, Any]) -> dict[str, Any]:
    title = str(spec["title"]).strip()
    location = spec.get("location", "inbox")
    quadrant = QUADRANT_ALIASES.get(str(spec.get("quadrant", "重要不紧急")), "重要不紧急")
    category = str(spec.get("category") or "").strip()
    today_dt = datetime.now(SHANGHAI_TZ).date()
    start_dt = date.fromisoformat(spec["start_date"]) if spec.get("start_date") else today_dt
    end_dt = date.fromisoformat(spec["end_date"]) if spec.get("end_date") else (start_dt if location == "quadrant" else None)
    subtasks: list[str] = [str(s).strip() for s in spec.get("subtasks", []) if str(s).strip()]
    note = str(spec.get("note") or "").strip()

    # 1. Switch to quadrant view so the top quick-add input is visible
    _set_inbox_panel_open(page, False)
    quick_input = page.locator("input[placeholder*='添加计划']").first
    quick_input.click(timeout=5000)
    quick_input.fill(title)
    quick_input.press("Enter")
    page.wait_for_timeout(1000)

    # 2. Deterministically open Inbox view and click the newly created task
    _set_inbox_panel_open(page, True)
    page.get_by_text(title, exact=True).first.click(timeout=4000)
    page.wait_for_timeout(700)

    # 3. Set category (.modify .priority -> 计划分类)
    if category and category != "无分类":
        try:
            cat_row = page.locator(".modify .priority").filter(has_text="计划分类").first
            cat_row.locator(".right").first.click(timeout=2000)
            page.wait_for_timeout(400)
            page.locator(".el-dropdown-menu:visible .el-dropdown-menu__item, .el-popper:visible li").filter(
                has_text=re.compile(rf"^\s*{re.escape(category)}\s*$")
            ).first.click(timeout=2000)
            page.wait_for_timeout(500)
        except Exception:
            pass

    # 4. Set quadrant (.modify .priority -> 重要优先级)
    try:
        prio_row = page.locator(".modify .priority").filter(has_text="重要优先级").first
        prio_row.locator(".right").first.click(timeout=2000)
        page.wait_for_timeout(400)
        page.locator(".el-dropdown-menu:visible .el-dropdown-menu__item, .el-popper:visible li").filter(
            has_text=re.compile(rf"^\s*{re.escape(quadrant)}\s*$")
        ).first.click(timeout=2000)
        page.wait_for_timeout(500)
    except Exception:
        pass

    # 5. Add subtasks (.child-list .add)
    for sub in subtasks:
        try:
            page.locator(".child-list .add").first.click(timeout=2000)
            page.wait_for_timeout(300)
            focused = page.locator("input:focus, textarea:focus").first
            focused.fill(sub)
            focused.press("Enter")
            page.wait_for_timeout(500)
        except Exception:
            pass

    # 6. Fill note (textarea[placeholder*='书写内容'])
    if note:
        try:
            note_box = page.locator("textarea[placeholder*='书写内容']").first
            note_box.click(timeout=2000)
            note_box.fill(note)
            note_box.evaluate("el => el.blur()")
            page.wait_for_timeout(500)
        except Exception:
            pass

    # 7. Assign date & custom deadline if location == "quadrant"
    if location == "quadrant":
        try:
            page.locator(".modify .time-lists > div").filter(has_text="今天").first.click(timeout=2000)
            page.wait_for_timeout(500)
        except Exception:
            pass
        if end_dt and (end_dt != today_dt or start_dt != today_dt):
            _set_detail_custom_range(page, start_dt, end_dt)

    # 8. Click detail panel bottom `.save-btn` to persist all edits to server & Pinia store
    page.locator(".bottom .save-btn").first.click(timeout=3000)
    page.wait_for_timeout(900)

    _set_inbox_panel_open(page, False)
    return {
        "title": title,
        "location": location,
        "quadrant": quadrant,
        "category": category or "无分类",
        "start_date": start_dt.isoformat() if location == "quadrant" else None,
        "end_date": end_dt.isoformat() if (location == "quadrant" and end_dt) else None,
        "status": "written",
    }


def _set_detail_custom_range(page: Page, start_dt: date, end_dt: date) -> bool:
    """In an open detail drawer, open `.end-time .right`, pick [start_dt, end_dt] in range picker, set `无操作`, and click `保存`."""
    try:
        end_row = page.locator(".modify .end-time").filter(has_text="完成期限").first
        end_row.locator(".right").first.click(timeout=2500)
        page.wait_for_timeout(450)

        popover = page.locator(".info-end-config:visible").last
        popover.locator(".timeover > div").filter(has_text="无操作").first.click(timeout=1500)
        page.wait_for_timeout(200)

        popover.locator(".view-custom").first.click(timeout=2000)
        page.wait_for_timeout(450)

        _click_date_in_range_picker(page, start_dt)
        page.wait_for_timeout(250)
        _click_date_in_range_picker(page, end_dt)
        page.wait_for_timeout(400)

        popover.locator(".btns .save").first.click(timeout=2000, force=True)
        page.wait_for_timeout(700)
        return True
    except Exception:
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        return False


def _parse_panel_ym(header_text: str) -> tuple[int, int] | None:
    m = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月", header_text)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def _click_date_in_range_picker(page: Page, target: date) -> None:
    """Navigate Element-Plus single-visible-month `.is-left` range picker to `target` and click day."""
    picker = page.locator(".el-date-range-picker:visible").last
    target_ym = (target.year, target.month)

    for _ in range(36):
        left_panel = picker.locator(".el-date-range-picker__content.is-left")
        left_ym = _parse_panel_ym(left_panel.locator(".el-date-range-picker__header").inner_text())
        if not left_ym:
            break
        if left_ym == target_ym:
            _click_day_in_panel(left_panel, target.day)
            return
        if target_ym < left_ym:
            picker.locator("button.arrow-left").first.click(timeout=1500)
        else:
            picker.locator("button.arrow-right").first.click(timeout=1500)
        page.wait_for_timeout(180)


def _click_day_in_panel(panel: Any, day: int) -> None:
    day_s = str(day)
    tds = panel.locator("td:not(.prev-month):not(.next-month)")
    for i in range(tds.count()):
        td = tds.nth(i)
        if td.inner_text().strip().splitlines()[0].strip() == day_s:
            td.click(timeout=1500)
            return


def postpone_overdue_tasks(
    snapshot: dict[str, Any],
    reference_date: str,
    extend_days: int = 1,
    include_due_today: bool = False,
    max_lookback_days: int = 3,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Extend unfinished non-recurring dated tasks expiring tonight (or within `max_lookback_days`).

    `max_lookback_days` prevents resurrecting old historical unfinished tasks from weeks/months ago.
    """
    ref_dt = date.fromisoformat(reference_date)
    earliest_dt = ref_dt - timedelta(days=max(0, max_lookback_days))
    new_end_dt = ref_dt + timedelta(days=max(1, extend_days))
    new_end_str = new_end_dt.isoformat()

    candidates: list[dict[str, Any]] = []
    for task in snapshot.get("dated_tasks", []):
        if task.get("completed") or task.get("is_recurring"):
            continue
        end_str = task.get("end_date")
        start_str = task.get("start_date")
        if not end_str or not start_str:
            continue
        try:
            end_dt = date.fromisoformat(end_str)
        except ValueError:
            continue
        if end_dt < earliest_dt:
            continue
        if (include_due_today and end_dt <= ref_dt) or (not include_due_today and end_dt < ref_dt):
            candidates.append(task)

    if not candidates:
        return []

    if dry_run:
        return [
            {
                "id": t.get("id"),
                "title": t.get("title"),
                "start_date": t.get("start_date"),
                "old_deadline": t.get("end_date"),
                "new_deadline": new_end_str,
                "dry_run": True,
            }
            for t in candidates
        ]

    ep = get_todo_endpoints()
    postponed: list[dict[str, Any]] = []
    with open_persistent_page(headless=True) as (_, page):
        capture = ApiCapture(ep["base_url"])
        capture.attach(page)
        page.goto(ep["home_url"], wait_until="domcontentloaded", timeout=25000)
        _wait_for_home_store_ready(page, capture, ep, timeout_sec=15.0)
        _set_inbox_panel_open(page, False)

        for t in candidates:
            title = t.get("title", "")
            start_dt = date.fromisoformat(t["start_date"])
            old_dl = t["end_date"]
            ok = False
            try:
                # Switch Pinia currentDate to old_dl so the task is guaranteed visible in the 4 quadrants
                page.evaluate(
                    """async (isoDate) => {
                        const todo = document.querySelector('#app').__vue_app__.config.globalProperties.$pinia._s.get('todo');
                        await todo.DateChange(new Date(isoDate + 'T00:00:00+08:00'));
                    }""",
                    old_dl,
                )
                page.wait_for_timeout(500)
                loc = page.get_by_text(title, exact=True).first
                if loc.count() > 0 and loc.is_visible(timeout=2000):
                    loc.click(timeout=2500)
                    page.wait_for_timeout(600)
                    if _set_detail_custom_range(page, start_dt, new_end_dt):
                        page.locator(".bottom .save-btn").first.click(timeout=3000)
                        page.wait_for_timeout(900)
                        ok = True
            except Exception:
                ok = False

            if ok:
                record_explicit_postpone(str(t.get("id") or title), old_dl, new_end_str, reason="nightly-auto-postpone")
            postponed.append(
                {
                    "id": t.get("id"),
                    "title": title,
                    "old_deadline": old_dl,
                    "new_deadline": new_end_str,
                    "updated_in_web": ok,
                }
            )

    return postponed
