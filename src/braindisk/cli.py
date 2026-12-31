"""Command-line entrypoint for BrainDisk (`braindisk ...`)."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

from .config import DAILY_DIR, QR_IMAGE_PATH, ensure_dirs
from .ledger import enqueue_pending_tasks, load_pending_queue, mark_queue_items_synced
from .qq_bridge import (
    DEFAULT_BRIDGE_CONFIG_PATH,
    OneBotClient,
    check_qq_bridge_status,
    load_bridge_config,
    push_daily_report_to_qq,
    run_qq_daemon_blocking,
)
from .report import build_daily_digest, render_fallback_markdown_report
from .web_todo_client import (
    AuthExpiredError,
    check_auth_status,
    login_interactive,
    login_qr_headless,
    postpone_overdue_tasks,
    pull_snapshot,
    push_tasks_headless,
)


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def cmd_auth(args: argparse.Namespace) -> int:
    sub = args.auth_cmd
    if sub == "status":
        res = check_auth_status()
        _print_json(res)
        return 0 if res.get("authenticated") else 2
    if sub == "login":
        res = login_interactive(timeout_sec=args.timeout)
        _print_json(res)
        return 0 if res.get("authenticated") else 1
    if sub == "qr":
        res = login_qr_headless(wait_sec=args.wait_seconds, qr_only=args.qr_only)
        _print_json(res)
        return 0 if (res.get("authenticated") or args.qr_only) else 1
    return 1


def cmd_pull(args: argparse.Namespace) -> int:
    try:
        snap = pull_snapshot(target_date=args.date, dump_raw=args.dump_raw)
    except AuthExpiredError as exc:
        _print_json({"ok": False, "error": "AUTH_EXPIRED", "message": str(exc)})
        return 2
    _print_json(snap)
    return 0


def cmd_push(args: argparse.Namespace) -> int:
    spec_path = Path(args.spec_file).resolve()
    payload = json.loads(spec_path.read_text(encoding="utf-8"))
    tasks: list[dict[str, Any]] = payload["tasks"] if isinstance(payload, dict) and "tasks" in payload else payload
    try:
        written = push_tasks_headless(tasks)
        _print_json({"ok": True, "written": written})
        return 0
    except AuthExpiredError as exc:
        queued = enqueue_pending_tasks(tasks, reason="auth_expired")
        _print_json(
            {
                "ok": False,
                "error": "AUTH_EXPIRED",
                "queued_locally": len(queued),
                "message": f"{exc} Tasks safely saved to state/pending_queue.json.",
            }
        )
        return 2


def cmd_flush(_: argparse.Namespace) -> int:
    pending = [item for item in load_pending_queue() if item.get("status") == "pending_sync"]
    if not pending:
        _print_json({"ok": True, "flushed": 0, "message": "No pending tasks in queue."})
        return 0
    tasks = [item["task"] for item in pending]
    try:
        written = push_tasks_headless(tasks)
    except AuthExpiredError as exc:
        _print_json({"ok": False, "error": "AUTH_EXPIRED", "still_pending": len(pending), "message": str(exc)})
        return 2
    mark_queue_items_synced({item["queue_id"] for item in pending})
    _print_json({"ok": True, "flushed": len(written), "written": written})
    return 0


def cmd_postpone(args: argparse.Namespace) -> int:
    target_date = args.date or date.today().isoformat()
    try:
        snap = pull_snapshot(target_date=target_date, dump_raw=False)
        res = postpone_overdue_tasks(
            snap,
            reference_date=target_date,
            extend_days=args.extend_days,
            include_due_today=args.include_due_today,
            dry_run=args.dry_run,
        )
        _print_json({"ok": True, "date": target_date, "postponed": res})
        return 0
    except AuthExpiredError as exc:
        _print_json({"ok": False, "error": "AUTH_EXPIRED", "message": str(exc)})
        return 2


def cmd_daily_check(args: argparse.Namespace) -> int:
    ensure_dirs()
    target_date = args.date or date.today().isoformat()
    try:
        snap = pull_snapshot(target_date=target_date, dump_raw=args.dump_raw)
        postponed = postpone_overdue_tasks(
            snap,
            reference_date=target_date,
            extend_days=args.extend_days,
            include_due_today=not args.past_only,
            dry_run=args.no_postpone,
        )
        if postponed and not args.no_postpone:
            snap = pull_snapshot(target_date=target_date, dump_raw=False)
    except AuthExpiredError as exc:
        # Export a fresh QR code image non-blocking so nightly notifications can forward it immediately
        qr_info = login_qr_headless(wait_sec=0, qr_only=True)
        _print_json(
            {
                "ok": False,
                "error": "AUTH_EXPIRED",
                "date": target_date,
                "message": str(exc),
                "qr_path": qr_info.get("qr_path", str(QR_IMAGE_PATH)),
                "pending_offline_queue": len(load_pending_queue()),
            }
        )
        return 2

    digest = build_daily_digest(snap, postponed=postponed)
    if args.write_report:
        report_path = DAILY_DIR / f"{target_date}.md"
        report_path.write_text(render_fallback_markdown_report(digest), encoding="utf-8")
        digest["report_written"] = True

    _print_json({"ok": True, "digest": digest})
    return 0


def cmd_qq_status(args: argparse.Namespace) -> int:
    res = check_qq_bridge_status(Path(args.config))
    _print_json(res)
    return 0 if res.get("llbot_online") else 1


def cmd_qq_send(args: argparse.Namespace) -> int:
    cfg = load_bridge_config(Path(args.config))
    targets = [args.to] if args.to else [str(u) for u in cfg.get("allowed_user_qqs", [])]
    if not targets:
        _print_json({"ok": False, "error": "NO_TARGET_QQ", "message": "No bound allowed_user_qqs and --to not set."})
        return 1
    client = OneBotClient(cfg)
    sent = []
    for uid in targets:
        if args.image:
            client.send_private_image(uid, Path(args.image), caption=args.text)
        else:
            client.send_private_text(uid, args.text)
        sent.append(uid)
    _print_json({"ok": True, "sent_to": sent})
    return 0


def cmd_qq_push_daily(args: argparse.Namespace) -> int:
    res = push_daily_report_to_qq(target_date=args.date, config_path=Path(args.config))
    _print_json(res)
    return 0


def cmd_qq_daemon(args: argparse.Namespace) -> int:
    return run_qq_daemon_blocking(config_path=Path(args.config))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="braindisk", description="BrainDisk local idea triage & headless web todo sync CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_auth = sub.add_parser("auth", help="Manage persistent browser login session for configured web todo app")
    auth_sub = p_auth.add_subparsers(dest="auth_cmd", required=True)
    auth_sub.add_parser("status", help="Headlessly check whether persistent login session is valid")

    p_login = auth_sub.add_parser("login", help="Open local Chrome window for QR scan or SMS login")
    p_login.add_argument("--timeout", type=int, default=180, help="Seconds to wait for login completion")

    p_qr = auth_sub.add_parser("qr", help="Headlessly export login QR code PNG and wait for scan")
    p_qr.add_argument("--wait-seconds", type=int, default=120, help="Seconds to wait for scan")
    p_qr.add_argument("--qr-only", action="store_true", help="Only export QR PNG and exit immediately")
    p_auth.set_defaults(func=cmd_auth)

    p_pull = sub.add_parser("pull", help="Headlessly pull dated tasks, inbox, categories, and focus stats")
    p_pull.add_argument("--date", help="Target date YYYY-MM-DD (defaults to today)")
    p_pull.add_argument("--dump-raw", action="store_true", help="Save raw API JSON to state/raw_latest.json")
    p_pull.set_defaults(func=cmd_pull)

    p_push = sub.add_parser("push", help="Write confirmed tasks JSON (queues locally if auth expired)")
    p_push.add_argument("spec_file", help="Path to JSON file containing list of task specs")
    p_push.set_defaults(func=cmd_push)

    p_flush = sub.add_parser("flush", help="Flush queued offline tasks after re-login")
    p_flush.set_defaults(func=cmd_flush)

    p_post = sub.add_parser("postpone-overdue", help="Auto-extend expired unfinished tasks")
    p_post.add_argument("--date", help="Reference date YYYY-MM-DD (defaults to today)")
    p_post.add_argument("--extend-days", type=int, default=1, help="Days to extend expired tasks forward (default: 1)")
    p_post.add_argument("--include-due-today", action="store_true", help="Also roll tasks expiring today (for 22:00 nightly wrap-up)")
    p_post.add_argument("--dry-run", action="store_true", help="Preview overdue tasks without modifying web")
    p_post.set_defaults(func=cmd_postpone)

    p_daily = sub.add_parser("daily-check", help="Run nightly 22:00 checkup, overdue postpone, and digest output")
    p_daily.add_argument("--date", help="Target date YYYY-MM-DD (defaults to today)")
    p_daily.add_argument("--extend-days", type=int, default=1, help="Days to extend tasks due <= today (default: 1)")
    p_daily.add_argument("--past-only", action="store_true", help="Only postpone tasks with end_date < today (exclude due today)")
    p_daily.add_argument("--no-postpone", action="store_true", help="Do not modify overdue tasks (dry-run)")
    p_daily.add_argument("--dump-raw", action="store_true", help="Save raw store JSON to state/raw_latest.json")
    p_daily.add_argument("--write-report", action="store_true", help="Also write deterministic Markdown report")
    p_daily.set_defaults(func=cmd_daily_check)

    p_qq_status = sub.add_parser("qq-status", help="Check LLBot OneBot 11 connectivity and bound QQ owner")
    p_qq_status.add_argument("--config", default=str(DEFAULT_BRIDGE_CONFIG_PATH), help="Path to bridge config.json")
    p_qq_status.set_defaults(func=cmd_qq_status)

    p_qq_send = sub.add_parser("qq-send", help="Send a private message (and optional image) to bound owner QQ")
    p_qq_send.add_argument("text", help="Text message content")
    p_qq_send.add_argument("--image", help="Optional path to local image file")
    p_qq_send.add_argument("--to", help="Override target QQ user_id (defaults to allowed_user_qqs)")
    p_qq_send.add_argument("--config", default=str(DEFAULT_BRIDGE_CONFIG_PATH), help="Path to bridge config.json")
    p_qq_send.set_defaults(func=cmd_qq_send)

    p_qq_daily = sub.add_parser("qq-push-daily", help="Push today's archived Markdown daily report to bound owner QQ")
    p_qq_daily.add_argument("--date", help="Target date YYYY-MM-DD (defaults to today)")
    p_qq_daily.add_argument("--config", default=str(DEFAULT_BRIDGE_CONFIG_PATH), help="Path to bridge config.json")
    p_qq_daily.set_defaults(func=cmd_qq_push_daily)

    p_qq_daemon = sub.add_parser("qq-daemon", help="Run continuous QQ OneBot 11 bridge daemon")
    p_qq_daemon.add_argument("--config", default=str(DEFAULT_BRIDGE_CONFIG_PATH), help="Path to bridge config.json")
    p_qq_daemon.set_defaults(func=cmd_qq_daemon)

    return parser


def main() -> int:
    _configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
