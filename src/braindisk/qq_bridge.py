"""Bidirectional QQ bridge between LuckyLilliaBot (OneBot 11) and BrainDisk + Antigravity."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import websockets

from .config import (
    AUTH_META_PATH,
    DAILY_DIR,
    INBOX_DIR,
    INCUBATOR_DIR,
    QR_IMAGE_PATH,
    ROUTINES_DIR,
    SNAPSHOT_PATH,
    STATE_DIR,
    ensure_dirs,
    get_todo_app_name,
    resolve_default_config_path,
)
from .ledger import enqueue_pending_tasks, load_pending_queue, mark_queue_items_synced
from .report import build_daily_digest
from .web_todo_client import AuthExpiredError, login_qr_headless, pull_snapshot, push_tasks_headless

SHANGHAI_TZ = timezone(timedelta(hours=8))
DEFAULT_BRIDGE_CONFIG_PATH = resolve_default_config_path()
PENDING_DRAFT_PATH = STATE_DIR / "pending_draft.json"
TRIAGE_REQUEST_PATH = STATE_DIR / "qq_triage_request.json"

CONFIRM_WORDS = {"确认", "确定", "好", "好的", "可以", "写吧", "ok", "okay", "yes", "y", "去人"}
CANCEL_WORDS = {"取消", "算了", "放弃", "不要了", "cancel"}


def load_bridge_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or DEFAULT_BRIDGE_CONFIG_PATH
    if not path.exists():
        raise FileNotFoundError(f"Bridge config not found: {path}")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def save_bridge_config(cfg: dict[str, Any], config_path: Path | None = None) -> None:
    path = config_path or DEFAULT_BRIDGE_CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class OneBotClient:
    """Lightweight OneBot 11 HTTP client bound strictly to local loopback."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.base_url = str(cfg.get("onebot_http_url") or "http://127.0.0.1:3000").rstrip("/")
        self.token = str(cfg.get("onebot_token") or "")
        self.delay_min = float(cfg.get("reply_delay_min_sec", 1.2))
        self.delay_max = float(cfg.get("reply_delay_max_sec", 2.4))
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _post(self, action: str, payload: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(
            f"{self.base_url}/{action.lstrip('/')}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with self._opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    def get_login_info(self) -> dict[str, Any] | None:
        try:
            res = self._post("get_login_info", {}, timeout=4.0)
            if res.get("status") == "ok" or res.get("retcode") == 0:
                return res.get("data") or {}
        except Exception:
            return None
        return None

    def _sleep_human(self, apply_delay: bool) -> None:
        if apply_delay and self.delay_max > 0:
            time.sleep(random.uniform(self.delay_min, max(self.delay_min, self.delay_max)))

    def send_private_text(self, user_id: str | int, text: str, apply_delay: bool = True) -> dict[str, Any]:
        self._sleep_human(apply_delay)
        return self._post(
            "send_private_msg",
            {
                "user_id": int(user_id),
                "message": [{"type": "text", "data": {"text": text}}],
            },
        )

    def send_private_image(
        self,
        user_id: str | int,
        image_path: Path,
        caption: str | None = None,
        apply_delay: bool = True,
    ) -> dict[str, Any]:
        self._sleep_human(apply_delay)
        b64 = base64.b64encode(image_path.read_bytes()).decode("ascii")
        segments: list[dict[str, Any]] = []
        if caption:
            segments.append({"type": "text", "data": {"text": caption + "\n"}})
        segments.append({"type": "image", "data": {"file": f"base64://{b64}"}})
        return self._post("send_private_msg", {"user_id": int(user_id), "message": segments}, timeout=20.0)


def check_qq_bridge_status(config_path: Path | None = None) -> dict[str, Any]:
    cfg = load_bridge_config(config_path)
    client = OneBotClient(cfg)
    info = client.get_login_info()
    return {
        "config_path": str(config_path or DEFAULT_BRIDGE_CONFIG_PATH),
        "expected_bot_qq": cfg.get("bot_qq"),
        "allowed_user_qqs": cfg.get("allowed_user_qqs", []),
        "pairing_code_active": bool(cfg.get("pairing_code")),
        "onebot_http_url": cfg.get("onebot_http_url"),
        "onebot_ws_url": cfg.get("onebot_ws_url"),
        "llbot_online": info is not None,
        "logged_in_account": info,
    }


def push_daily_report_to_qq(target_date: str | None = None, config_path: Path | None = None) -> dict[str, Any]:
    """Push today's archived daily report (and QR image if auth expired) to bound QQ user(s)."""
    try:
        cfg = load_bridge_config(config_path)
    except FileNotFoundError as exc:
        return {"ok": False, "skipped": "no_bridge_config", "message": str(exc)}

    targets = [str(u).strip() for u in cfg.get("allowed_user_qqs", []) if str(u).strip()]
    if not targets:
        return {"ok": False, "skipped": "no_bound_user_qq", "message": "尚未绑定主 QQ 号，跳过 QQ 推送。"}

    client = OneBotClient(cfg)
    if client.get_login_info() is None:
        return {"ok": False, "skipped": "llbot_offline", "message": "LLBot OneBot 接口未在线，日报已仅保存在本地。"}

    date_str = target_date or datetime.now(SHANGHAI_TZ).date().isoformat()
    report_file = DAILY_DIR / f"{date_str}.md"
    if not report_file.exists():
        return {"ok": False, "skipped": "report_not_found", "path": str(report_file)}

    raw_md = report_file.read_text(encoding="utf-8")
    clean_text = _strip_frontmatter_for_qq(raw_md)

    auth_expired = False
    if AUTH_META_PATH.exists():
        try:
            auth_expired = not bool(json.loads(AUTH_META_PATH.read_text(encoding="utf-8")).get("authenticated", True))
        except Exception:
            auth_expired = False

    app_name = get_todo_app_name(cfg)
    sent_to: list[str] = []
    for uid in targets:
        client.send_private_text(uid, clean_text, apply_delay=True)
        if auth_expired and QR_IMAGE_PATH.exists():
            client.send_private_image(
                uid,
                QR_IMAGE_PATH,
                caption=f"「{app_name}」登录态已过期，可在 QQ 回复 /login 获取实时续登二维码。",
                apply_delay=True,
            )
        sent_to.append(uid)

    return {"ok": True, "date": date_str, "sent_to": sent_to}


def _strip_frontmatter_for_qq(md_text: str) -> str:
    txt = re.sub(r"\A---\r?\n.*?\r?\n---\r?\n+", "", md_text, flags=re.DOTALL).strip()
    # Clean light markdown markers so it reads naturally inside a QQ chat bubble
    txt = re.sub(r"^#{1,3}\s+", "【", txt, flags=re.MULTILINE)
    txt = re.sub(r"^【(.+)$", r"【\1】", txt, flags=re.MULTILINE)
    txt = txt.replace("**", "")
    return txt


# --- Continuous Resident Daemon (`braindisk qq-daemon`) ---

def _load_pending_draft() -> dict[str, Any] | None:
    if not PENDING_DRAFT_PATH.exists():
        return None
    try:
        data = json.loads(PENDING_DRAFT_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("status") == "awaiting_confirm":
            return data
    except Exception:
        return None
    return None


def _save_pending_draft(data: dict[str, Any]) -> None:
    ensure_dirs()
    PENDING_DRAFT_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _append_raw_inbox_log(raw_text: str, tag: str = "QQ随手记") -> Path:
    ensure_dirs()
    now = datetime.now(SHANGHAI_TZ)
    day_str = now.date().isoformat()
    inbox_file = INBOX_DIR / f"{day_str}.md"
    ts_hm = now.strftime("%H:%M:%S")
    if not inbox_file.exists():
        header = f"---\ndate: {day_str}\nsource: qq-bridge\n---\n\n# {day_str} 想法收集与排期记录\n\n"
        inbox_file.write_text(header, encoding="utf-8")
    with inbox_file.open("a", encoding="utf-8") as f:
        f.write(f"## [{ts_hm}] {tag}\n{raw_text.strip()}\n\n")
    return inbox_file


def _extract_event_text(event: dict[str, Any]) -> str:
    msg = event.get("message")
    if isinstance(msg, list):
        parts: list[str] = []
        for seg in msg:
            if not isinstance(seg, dict):
                continue
            stype = seg.get("type")
            sdata = seg.get("data") or {}
            if stype == "text":
                parts.append(str(sdata.get("text") or ""))
        return "".join(parts).strip()
    if isinstance(msg, str) and msg.strip():
        # Strip raw CQ tags if string mode is used
        return re.sub(r"\[CQ:[^\]]+\]", "", msg).strip()
    raw = str(event.get("raw_message") or "")
    return re.sub(r"\[CQ:[^\]]+\]", "", raw).strip()


def _build_agentapi_new_conversation_cmd(model_name: str, title: str, prompt: str) -> list[str]:
    """Build argv for `agentapi new-conversation` safely across Windows Sidecars and CLI wrappers.

    Why this matters on Windows:
    1. SidecarManager sets `ANTIGRAVITY_AGENTAPI_EXE` to `.../language_server.exe` (which requires
       `"agentapi"` as argv[1]), not `agentapi.bat`.
    2. Invoking `agentapi.bat` via `cmd.exe` truncates `%*` at literal newlines (`\\n`), so we resolve
       the underlying `language_server.exe` directly whenever possible (or collapse newlines for `.bat`).
    """
    default_agentapi = (
        Path.home()
        / ".gemini"
        / "antigravity"
        / "bin"
        / ("agentapi.bat" if os.name == "nt" else "agentapi")
    )
    raw_exe = (os.environ.get("ANTIGRAVITY_AGENTAPI_EXE") or str(default_agentapi)).strip()
    exe_path = Path(raw_exe)
    lower_name = exe_path.name.lower()

    if lower_name.startswith("language_server"):
        return [raw_exe, "agentapi", "new-conversation", f"--model={model_name}", f"--title={title}", "--", prompt]

    if lower_name.endswith((".bat", ".cmd")) and exe_path.exists():
        try:
            bat_text = exe_path.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r'"([^"]+?\.exe)"\s+agentapi\b', bat_text, flags=re.IGNORECASE)
            if m and Path(m.group(1)).exists():
                return [
                    m.group(1),
                    "agentapi",
                    "new-conversation",
                    f"--model={model_name}",
                    f"--title={title}",
                    "--",
                    prompt,
                ]
        except Exception:
            pass
        single_line_prompt = " ".join(line.strip() for line in prompt.splitlines() if line.strip())
        return [raw_exe, "new-conversation", f"--model={model_name}", f"--title={title}", "--", single_line_prompt]

    return [raw_exe, "new-conversation", f"--model={model_name}", f"--title={title}", "--", prompt]


class QQBridgeDaemon:
    """Resident OneBot 11 WebSocket listener with 45s debounce & 2-stage confirmation loop."""

    def __init__(self, config_path: Path | None = None) -> None:
        self.config_path = config_path or DEFAULT_BRIDGE_CONFIG_PATH
        self.cfg = load_bridge_config(self.config_path)
        self.client = OneBotClient(self.cfg)
        self.buffers: dict[str, list[str]] = {}
        self.timers: dict[str, asyncio.Task[None]] = {}
        self.busy_lock = asyncio.Lock()

    def reload_config(self) -> None:
        self.cfg = load_bridge_config(self.config_path)
        self.client = OneBotClient(self.cfg)

    def _log(self, msg: str) -> None:
        ts = datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
        print(f"[{ts}] [qq-bridge] {msg}", flush=True)

    async def run_forever(self) -> None:
        ensure_dirs()
        backoff = 2.0
        while True:
            self.reload_config()
            ws_url = str(self.cfg.get("onebot_ws_url") or "ws://127.0.0.1:3001")
            token = str(self.cfg.get("onebot_token") or "")
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            try:
                self._log(f"Connecting to LLBot OneBot WebSocket at {ws_url} ...")
                async with websockets.connect(
                    ws_url,
                    additional_headers=headers,
                    ping_interval=25,
                    ping_timeout=20,
                ) as ws:
                    self._log("Connected to LLBot OneBot 11 WebSocket.")
                    backoff = 2.0
                    async for raw_frame in ws:
                        try:
                            event = json.loads(raw_frame)
                        except Exception:
                            continue
                        await self._handle_event(event)
            except Exception as exc:
                self._log(f"WebSocket disconnected ({exc}); retrying in {backoff:.0f}s ...")
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 1.5)

    async def _handle_event(self, event: dict[str, Any]) -> None:
        if event.get("post_type") != "message" or event.get("message_type") != "private":
            return

        user_id = str(event.get("user_id") or "").strip()
        self_id = str(event.get("self_id") or "").strip()
        if not user_id or user_id == self_id:
            return

        text = _extract_event_text(event)
        if not text:
            return

        allowed = {str(u).strip() for u in self.cfg.get("allowed_user_qqs", []) if str(u).strip()}

        # Handle one-time pairing code binding for unverified sender
        if user_id not in allowed:
            pair_code = str(self.cfg.get("pairing_code") or "").strip()
            if pair_code and text.lower().startswith("/bind "):
                submitted = text[6:].strip()
                if submitted.upper() == pair_code.upper():
                    allowed.add(user_id)
                    self.cfg["allowed_user_qqs"] = sorted(allowed)
                    self.cfg["pairing_code"] = ""
                    save_bridge_config(self.cfg, self.config_path)
                    self._log(f"Bound owner QQ {user_id} via one-time pairing code.")
                    app_name = get_todo_app_name(self.cfg)
                    await asyncio.to_thread(
                        self.client.send_private_text,
                        user_id,
                        f"已绑定主号 QQ（{user_id}），一次性口令已销毁。\n\n"
                        "日常直接把想做的事发给我就行（连发多条会在 45 秒后自动合并整理成预览草稿；末尾加 /now 可立刻整理）。\n"
                        f"常用口令：确认 ｜ 取消 ｜ /report（查今日进度）｜ /login（扫码续登{app_name}）｜ /help",
                    )
            return

        self._log(f"Received from owner {user_id}: {text[:80]}")
        norm_cmd = text.strip().lower()
        app_name = get_todo_app_name(self.cfg)

        if norm_cmd in ("/help", "帮助"):
            await asyncio.to_thread(
                self.client.send_private_text,
                user_id,
                "BrainDisk 随手记指令：\n"
                "1. 直接发想法：连发消息 45 秒无新输入自动合并出预览（加 /now 立即处理）\n"
                f"2. 确认 / ok / 写吧：将当前预览草稿写入「{app_name}」\n"
                "3. 直接发修改意见：在有预览草稿时回复怎么改（8 秒合并重出预览）\n"
                "4. 取消：丢弃当前待确认草稿\n"
                "5. /report 或 日报：查看今日实时完成与排期概况\n"
                f"6. /login 或 续登：获取「{app_name}」二维码图片远程扫码续登",
            )
            return

        if norm_cmd in ("/status", "状态"):
            draft = _load_pending_draft()
            q_cnt = len([x for x in load_pending_queue() if x.get("status") == "pending_sync"])
            msg = (
                f"当前状态：\n"
                f"- 待确认草稿：{'有（' + str(len(draft.get('tasks', []))) + ' 条任务待确认）' if draft else '无'}\n"
                f"- 离线待补写队列：{q_cnt} 条"
            )
            await asyncio.to_thread(self.client.send_private_text, user_id, msg)
            return

        if norm_cmd in ("/report", "日报"):
            asyncio.create_task(self._run_quick_report(user_id))
            return

        if norm_cmd in ("/login", "续登"):
            asyncio.create_task(self._run_remote_relogin(user_id))
            return

        draft = _load_pending_draft()
        if draft and norm_cmd in CANCEL_WORDS:
            draft["status"] = "cancelled"
            _save_pending_draft(draft)
            await asyncio.to_thread(
                self.client.send_private_text,
                user_id,
                "已取消这轮待写入草稿（原始想法记录仍保留在本地 inbox 日志里）。",
            )
            return

        if draft and norm_cmd in CONFIRM_WORDS:
            asyncio.create_task(self._commit_confirmed_draft(user_id, draft))
            return

        # Otherwise buffer message (45s for new thoughts, 8s for draft revision, 0s if `/now` present)
        immediate = False
        clean_piece = text
        if clean_piece.endswith("/now") or clean_piece == "/now":
            immediate = True
            clean_piece = clean_piece[: -len("/now")].strip()

        if clean_piece:
            self.buffers.setdefault(user_id, []).append(clean_piece)

        if user_id in self.timers:
            self.timers[user_id].cancel()

        wait_sec = (
            0.2
            if immediate
            else (
                float(self.cfg.get("revision_debounce_seconds", 8))
                if draft
                else float(self.cfg.get("debounce_seconds", 45))
            )
        )
        self.timers[user_id] = asyncio.create_task(self._debounce_fire(user_id, wait_sec))

    async def _debounce_fire(self, user_id: str, wait_sec: float) -> None:
        try:
            await asyncio.sleep(wait_sec)
        except asyncio.CancelledError:
            return

        pieces = self.buffers.pop(user_id, [])
        self.timers.pop(user_id, None)
        merged = "\n".join(pieces).strip()
        if not merged:
            return

        async with self.busy_lock:
            draft = _load_pending_draft()
            mode = "revise" if draft else "new"
            _append_raw_inbox_log(merged, tag="QQ修改意见" if mode == "revise" else "QQ随手记")
            await self._invoke_agent_triage(user_id, merged, mode=mode, existing_draft=draft)

    async def _invoke_agent_triage(
        self,
        user_id: str,
        user_text: str,
        mode: str,
        existing_draft: dict[str, Any] | None,
    ) -> None:
        req_id = f"qq_{datetime.now(SHANGHAI_TZ).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        today_str = datetime.now(SHANGHAI_TZ).date().isoformat()

        req_payload = {
            "request_id": req_id,
            "created_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
            "today": today_str,
            "mode": mode,
            "user_qq": user_id,
            "user_text": user_text,
            "existing_draft": existing_draft,
        }
        TRIAGE_REQUEST_PATH.write_text(json.dumps(req_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        self.reload_config()
        model_name = str(self.cfg.get("agent_model") or "pro")
        title = f"QQ想法整理 {datetime.now(SHANGHAI_TZ).strftime('%m-%d %H:%M')}"

        routine_file = ROUTINES_DIR / "idea_triage.md"
        style_name = str(self.cfg.get("style_skill_name") or "my-style").strip()
        style_skill = (
            Path.home()
            / ".gemini"
            / "config"
            / "plugins"
            / style_name
            / "skills"
            / style_name
            / "SKILL.md"
        )
        extra_refs: list[str] = []
        if routine_file.exists():
            extra_refs.append(f"分流规范 {routine_file}")
        if style_skill.exists():
            extra_refs.append(f"个人文风技能 (/{style_name}) {style_skill}")
        refs_clause = ("、" + "、".join(extra_refs)) if extra_refs else ""
        slash_prefix = f"/{style_name} " if style_skill.exists() else ""

        app_name = get_todo_app_name(self.cfg)
        prompt = (
            f"{slash_prefix}请处理来自 QQ 的想法整理请求（request_id: {req_id}，当前日期: {today_str}）：\n"
            f"1) 读取请求文件 {TRIAGE_REQUEST_PATH}{refs_clause} 以及当前计划快照 {SNAPSHOT_PATH}。\n"
            f"2) 按两段式预览规范与本人真实平实语感（清爽标题 + 2~3 条可打勾子计划 + 备注，归入 工作/个人成长/人际关系/其他 四分类，跨天任务给足宽裕截止日期，零 AI 黑话、零破折号舞台腔），"
            f"将预览结果写入 {PENDING_DRAFT_PATH}（UTF-8 JSON），严格包含以下字段：\n"
            f'   - "request_id": "{req_id}"\n'
            f'   - "status": "awaiting_confirm"\n'
            f'   - "preview_message": 发回给用户 QQ 过目的完整纯文本预览（结尾提醒回复“确认”即可写入，或直接回复修改意见）\n'
            f'   - "tasks": 待写入「{app_name}」的数组，每项含 title, location ("quadrant" 或 "inbox"), quadrant ("重要且紧急"/"重要不紧急"/"紧急不重要"/"不重要不紧急"), category ("工作"/"个人成长"/"人际关系"/"其他"), start_date ("YYYY-MM-DD" 或 null), end_date ("YYYY-MM-DD" 或 null), subtasks (字符串数组), note (字符串)\n'
            f'   - "incubator_notes": 仅需在本地 incubator/ 建档的长期孵化项数组（每项含 filename 与 content，没有则传 []）。\n'
            f"注意：本阶段严禁直接调用 braindisk push 写入网页，只写好 pending_draft.json 即可结束。"
        )

        cmd_argv = _build_agentapi_new_conversation_cmd(model_name, title, prompt)
        self._log(f"Spawning Antigravity triage conversation for {req_id} (mode={mode}) ...")
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                cmd_argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=25,
            )
            if proc.returncode != 0:
                self._log(f"agentapi error (rc={proc.returncode}): {proc.stderr or proc.stdout}")
                await asyncio.to_thread(
                    self.client.send_private_text,
                    user_id,
                    "想法已先存进本地 inbox 日志，但唤醒 Antigravity 整理预览失败（请确认桌面 Antigravity 处于打开状态）。",
                )
                return
        except Exception as exc:
            self._log(f"Failed invoking agentapi: {exc}")
            await asyncio.to_thread(
                self.client.send_private_text,
                user_id,
                f"想法已先落盘保存，但调用本地 agentapi 异常：{exc}",
            )
            return

        # Poll pending_draft.json for matching request_id
        deadline = time.time() + 180.0
        while time.time() < deadline:
            await asyncio.sleep(1.2)
            draft = _load_pending_draft()
            if draft and draft.get("request_id") == req_id:
                preview_txt = str(draft.get("preview_message") or "").strip()
                if preview_txt:
                    await asyncio.to_thread(self.client.send_private_text, user_id, preview_txt)
                    self._log(f"Sent preview for {req_id} to QQ {user_id}.")
                    return

        await asyncio.to_thread(
            self.client.send_private_text,
            user_id,
            "想法已落盘，后台整理预览耗时超过 3 分钟，稍后可在 Antigravity 会话列表查看或发 /status 检查草稿。",
        )

    async def _commit_confirmed_draft(self, user_id: str, draft: dict[str, Any]) -> None:
        async with self.busy_lock:
            app_name = get_todo_app_name(self.cfg)
            tasks: list[dict[str, Any]] = draft.get("tasks") or []
            inc_notes: list[dict[str, Any]] = draft.get("incubator_notes") or []

            # Save any local incubator notes first
            saved_inc: list[str] = []
            for note in inc_notes:
                fname = Path(str(note.get("filename") or "idea.md")).name
                if not fname.endswith(".md"):
                    fname += ".md"
                target = INCUBATOR_DIR / fname
                target.write_text(str(note.get("content") or "").strip() + "\n", encoding="utf-8")
                saved_inc.append(fname)

            if not tasks:
                draft["status"] = "completed"
                _save_pending_draft(draft)
                await asyncio.to_thread(
                    self.client.send_private_text,
                    user_id,
                    f"已归档至本地孵化区：{', '.join(saved_inc) if saved_inc else f'无须写入{app_name}的条目'}。",
                )
                return

            try:
                written = await asyncio.to_thread(push_tasks_headless, tasks)
                draft["status"] = "completed"
                _save_pending_draft(draft)
                lines = [f"已写入「{app_name}」共 {len(written)} 条："]
                for w in written:
                    loc = "收集箱" if w.get("location") == "inbox" else f"{w.get('quadrant')}（截止 {w.get('end_date')}）"
                    lines.append(f"- {w.get('title')} [{w.get('category')}｜{loc}]")
                if saved_inc:
                    lines.append(f"同步归档本地孵化项：{', '.join(saved_inc)}")
                await asyncio.to_thread(self.client.send_private_text, user_id, "\n".join(lines))
            except AuthExpiredError:
                queued = enqueue_pending_tasks(tasks, reason="auth_expired_from_qq")
                draft["status"] = "queued_offline"
                _save_pending_draft(draft)
                await asyncio.to_thread(
                    self.client.send_private_text,
                    user_id,
                    f"检测到「{app_name}」登录态已过期，你刚确认的 {len(queued)} 条任务已安全存入本地待同步队列，正在为你截取续登二维码...",
                )
                await self._run_remote_relogin(user_id)

    async def _run_remote_relogin(self, user_id: str) -> None:
        app_name = get_todo_app_name(self.cfg)
        # 1. Export fresh QR screenshot quickly
        qr_res = await asyncio.to_thread(login_qr_headless, 0, True)
        if qr_res.get("authenticated"):
            await self._flush_offline_queue_and_notify(user_id, prefix=f"当前「{app_name}」已处于登录状态。")
            return

        if QR_IMAGE_PATH.exists():
            await asyncio.to_thread(
                self.client.send_private_image,
                user_id,
                QR_IMAGE_PATH,
                caption=f"请打开手机「{app_name}」App（我的 -> 多设备登录 -> 扫一扫）在 2 分钟内扫码续登，扫完会自动补写排队任务：",
            )

        # 2. Wait up to 120s for scan completion
        wait_res = await asyncio.to_thread(login_qr_headless, 120, False)
        if wait_res.get("authenticated"):
            await self._flush_offline_queue_and_notify(user_id, prefix="扫码续登成功！")
        else:
            await asyncio.to_thread(
                self.client.send_private_text,
                user_id,
                "二维码等待超时未检测到登录；有空时再回一句 /login 即可重新获取新二维码。",
            )

    async def _flush_offline_queue_and_notify(self, user_id: str, prefix: str = "") -> None:
        app_name = get_todo_app_name(self.cfg)
        pending = [item for item in load_pending_queue() if item.get("status") == "pending_sync"]
        if not pending:
            await asyncio.to_thread(self.client.send_private_text, user_id, f"{prefix}当前没有待补写的离线任务。")
            return
        tasks = [item["task"] for item in pending]
        written = await asyncio.to_thread(push_tasks_headless, tasks)
        mark_queue_items_synced({item["queue_id"] for item in pending})
        await asyncio.to_thread(
            self.client.send_private_text,
            user_id,
            f"{prefix}已自动将离线队列里的 {len(written)} 条计划全部补写进「{app_name}」。",
        )

    async def _run_quick_report(self, user_id: str) -> None:
        app_name = get_todo_app_name(self.cfg)
        try:
            snap = await asyncio.to_thread(pull_snapshot, None, False)
        except AuthExpiredError:
            await asyncio.to_thread(
                self.client.send_private_text,
                user_id,
                f"「{app_name}」登录已过期，回复 /login 可获取续登二维码。",
            )
            return

        digest = build_daily_digest(snap, postponed=[])
        c = digest["counts"]
        lines = [
            f"【{digest['date']} 实时进度】",
            f"今日已完成：{c['completed_today']} 项｜子计划推进：{c['open_tasks_with_done_subtasks']} 项",
            f"当前排期在推：{c['active_in_window']} 项｜收集箱：{c['inbox_open_total']} 项",
        ]
        for item in digest["active_in_window"][:8]:
            sub = f" ({item['subtask_progress']})" if item.get("subtask_progress") else ""
            lines.append(f"- [{item['quadrant']}] {item['title']}{sub}")
        await asyncio.to_thread(self.client.send_private_text, user_id, "\n".join(lines))


def run_qq_daemon_blocking(config_path: Path | None = None) -> int:
    daemon = QQBridgeDaemon(config_path=config_path)
    try:
        asyncio.run(daemon.run_forever())
    except KeyboardInterrupt:
        return 0
    return 0
