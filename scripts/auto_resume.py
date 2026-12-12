#!/usr/bin/env python3
"""
auto_resume.py — 跨平台（macOS / Windows）CLI Agent 额度耗尽自动续跑工具。

默认策略：默认关闭（enabled=False），仅在用户通过 `--on` 开启全局开关或单次传入 `--enable` 时才激活。
兼容 Antigravity 与 Codex（以及 Claude Code / 任意命令行任务）。
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

RATE_LIMIT_RE = re.compile(
    r"usage limit|rate limit|quota|too many requests|\b429\b|"
    r"credits? (?:exhausted|remaining)|out of credits|hit your limit",
    re.IGNORECASE,
)

ISO_TIME_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\b")
UNIX_TS_RE = re.compile(r"(?:resets?_at|resetAt)[\"':=\s]+(\d{10,13})\b", re.IGNORECASE)
RELATIVE_RE = re.compile(
    r"(?:try again in|resets? in|wait)\s+(?:(\d+)\s*h(?:ours?)?)?\s*(?:(\d+)\s*m(?:in(?:utes?)?)?)?\s*(?:(\d+)\s*s(?:ec(?:onds?)?)?)?",
    re.IGNORECASE,
)
CLOCK_TIME_RE = re.compile(r"(?:resets?|available)\s+(?:at\s+)?(\d{1,2}):(\d{2})(?:\s*(am|pm))?", re.IGNORECASE)

POLL_INTERVAL_SECONDS = 10
MAX_AUTO_RESUME_CHAIN = 5
DEFAULT_STATE_DIR = Path.home() / ".auto-resume-states"


def config_path(state_dir: Path) -> Path:
    return state_dir / "config.json"


def is_globally_enabled(state_dir: Path) -> bool:
    cfg = config_path(state_dir)
    if not cfg.exists():
        return False
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
        return bool(data.get("enabled", False))
    except Exception:
        return False


def set_globally_enabled(state_dir: Path, enabled: bool) -> None:
    cfg = config_path(state_dir)
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        json.dumps({"enabled": enabled, "updated_at": time.time()}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


@dataclass
class ResumeState:
    session_name: str
    command: str
    resume_command: str
    status: str  # running | waiting_reset | completed | failed | cancelled
    chain: int = 0
    max_chain: int = MAX_AUTO_RESUME_CHAIN
    stalled_since: Optional[float] = None
    resets_at: Optional[float] = None
    last_error: Optional[str] = None
    updated_at: float = 0.0

    def save(self, path: Path) -> None:
        self.updated_at = time.time()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "ResumeState":
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(**data)


def parse_reset_timestamp(text: str, now: Optional[float] = None, default_wait_seconds: int = 5 * 3600) -> tuple[float, str]:
    now = now if now is not None else time.time()

    m = UNIX_TS_RE.search(text)
    if m:
        raw = int(m.group(1))
        ts = raw / 1000.0 if raw > 10_000_000_000 else float(raw)
        if ts > now:
            return ts, "解析到 resets_at 时间戳"

    m = ISO_TIME_RE.search(text)
    if m:
        iso_str = m.group(1).replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(iso_str)
            ts = dt.timestamp()
            if ts > now:
                return ts, "解析到 ISO 重置时间"
        except ValueError:
            pass

    m = RELATIVE_RE.search(text)
    if m and any(m.groups()):
        hours = int(m.group(1) or 0)
        mins = int(m.group(2) or 0)
        secs = int(m.group(3) or 0)
        delta = hours * 3600 + mins * 60 + secs
        if delta > 0:
            return now + delta, f"解析到相对等待时长 ({hours}h {mins}m {secs}s)"

    m = CLOCK_TIME_RE.search(text)
    if m:
        hour = int(m.group(1))
        minute = int(m.group(2))
        ampm = (m.group(3) or "").lower()
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            dt_now = datetime.fromtimestamp(now)
            target = dt_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target.timestamp() <= now:
                target += timedelta(days=1)
            return target.timestamp(), f"解析到时刻 ({target.strftime('%Y-%m-%d %H:%M')})"

    return now + default_wait_seconds + 15, f"未匹配到明确时间，按默认 {default_wait_seconds // 3600}h 窗口兜底"


def format_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def format_duration(seconds: float) -> str:
    secs = max(0, int(seconds))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m:02d}m {s:02d}s"
    if m > 0:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def notify_user(title: str, message: str) -> None:
    if sys.platform == "darwin":
        safe_t = title.replace('"', '\\"')
        safe_m = message.replace('"', '\\"')
        try:
            subprocess.run(
                ["osascript", "-e", f'display notification "{safe_m}" with title "{safe_t}"'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
        except Exception:
            pass
    elif sys.platform == "win32":
        safe_t = title.replace("'", "''")
        safe_m = message.replace("'", "''")
        ps_cmd = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$n = New-Object System.Windows.Forms.NotifyIcon; "
            "$n.Icon = [System.Drawing.SystemIcons]::Information; "
            "$n.Visible = $true; "
            f"$n.ShowBalloonTip(5000, '{safe_t}', '{safe_m}', [System.Windows.Forms.ToolTipIcon]::Info); "
            "Start-Sleep -Milliseconds 300; $n.Dispose()"
        )
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        except Exception:
            pass


def ask_user_continue(session_name: str, resets_at: float, timeout_sec: int = 20) -> bool:
    if sys.platform == "darwin":
        msg = (
            f"任务 [{session_name}] 触发了额度限制。\\n"
            f"预计重置时间：{format_ts(resets_at)}\\n\\n"
            f"是否在到期后自动继续？（{timeout_sec}秒未操作将默认自动继续）"
        )
        script = (
            f'display dialog "{msg}" with title "Auto-Resume 自动续跑已就绪" '
            f'buttons {{"取消自动继续", "到期自动继续"}} default button "到期自动继续" '
            f"giving up after {timeout_sec}"
        )
        try:
            res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=timeout_sec + 5)
            if res.returncode == 0 and "取消自动继续" in res.stdout:
                return False
        except Exception:
            pass
        return True

    if sys.platform == "win32":
        msg = (
            f"任务 [{session_name}] 触发了额度限制。`n"
            f"预计重置时间：{format_ts(resets_at)}`n`n"
            f"是否在到期后自动继续？（选“否”将取消，{timeout_sec}秒未操作默认自动继续）"
        ).replace("'", "''")
        ps_cmd = (
            "$ws = New-Object -ComObject WScript.Shell; "
            f"$r = $ws.Popup('{msg}', {timeout_sec}, 'Auto-Resume 自动续跑已就绪', 4 + 32); "
            "Write-Output $r"
        )
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec + 5,
            )
            if res.returncode == 0 and res.stdout.strip() == "7":
                return False
        except Exception:
            pass
        return True

    return True


def run_once(cmd: str) -> tuple[int, str]:
    proc = subprocess.Popen(
        cmd,
        shell=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    lines: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        lines.append(line)
    rc = proc.wait()
    return rc, "".join(lines)


def wait_until_reset(state: ResumeState, state_file: Path, poll_interval: int = POLL_INTERVAL_SECONDS) -> bool:
    assert state.resets_at is not None
    while True:
        if state_file.exists():
            latest = ResumeState.load(state_file)
            if latest.status == "cancelled":
                print("\n[auto-resume] 检测到外部取消标记，停止等待。")
                return False

        now = time.time()
        remaining = state.resets_at - now
        if remaining <= 0:
            print(f"\n[auto-resume] 已到达重置时间 ({format_ts(state.resets_at)})，准备校验并续跑...")
            notify_user("Auto-Resume 到点续跑", f"任务 [{state.session_name}] 额度已重置，正在自动继续。")
            return True

        sys.stdout.write(
            f"\r[auto-resume] 自动续跑已开启 | 目标: {format_ts(state.resets_at)} | 剩余: {format_duration(remaining)}   "
        )
        sys.stdout.flush()
        time.sleep(min(poll_interval, max(1.0, remaining)))


def supervisor_loop(
    state: ResumeState,
    state_file: Path,
    default_wait_seconds: int,
    poll_interval: int,
    ask_confirm: bool = False,
) -> int:
    cancelled = False

    def handle_sigint(_sig: int, _frame: object) -> None:
        nonlocal cancelled
        cancelled = True
        state.status = "cancelled"
        state.save(state_file)
        print("\n[auto-resume] 收到中断信号，已保存取消状态并退出。")
        sys.exit(130)

    signal.signal(signal.SIGINT, handle_sigint)

    while not cancelled:
        if state.status == "waiting_reset" and state.resets_at is not None:
            if not wait_until_reset(state, state_file, poll_interval=poll_interval):
                return 1
            if state.chain >= state.max_chain:
                state.status = "failed"
                state.save(state_file)
                print(f"[auto-resume] 已达到最大连续自动续跑次数 ({state.max_chain})，停止自动恢复。")
                return 1
            cmd_to_run = state.resume_command or state.command
        else:
            cmd_to_run = state.command if state.chain == 0 else (state.resume_command or state.command)

        state.status = "running"
        state.save(state_file)
        print(f"\n[auto-resume] 第 {state.chain + 1} 次执行: {cmd_to_run}")

        rc, output = run_once(cmd_to_run)

        if rc == 0:
            state.status = "completed"
            state.last_error = None
            state.save(state_file)
            notify_user("Auto-Resume 任务完成", f"任务 [{state.session_name}] 已执行完成。")
            print(f"\n[auto-resume] 任务执行完成 (exit=0)。状态文件: {state_file}")
            return 0

        if RATE_LIMIT_RE.search(output):
            state.chain += 1
            now = time.time()
            resets_at, reason = parse_reset_timestamp(output, now=now, default_wait_seconds=default_wait_seconds)
            state.status = "waiting_reset"
            state.stalled_since = now
            state.resets_at = resets_at
            state.last_error = output.strip().splitlines()[-1] if output.strip() else "Usage limit reached"
            state.save(state_file)

            print(f"\n[auto-resume] 捕获到额度/限流中断 ({reason})，将于 {format_ts(resets_at)} 自动续跑。")
            notify_user("Auto-Resume 等待重置", f"[{state.session_name}] 已开启自动续跑，将于 {format_ts(resets_at)} 继续。")

            if ask_confirm and not ask_user_continue(state.session_name, resets_at):
                state.status = "cancelled"
                state.save(state_file)
                print("[auto-resume] 你在确认框中选择了取消自动继续。")
                return rc

            if state.chain >= state.max_chain:
                state.status = "failed"
                state.save(state_file)
                print(f"[auto-resume] 已达到最大连续自动续跑次数 ({state.max_chain})，停止。")
                return rc
            continue

        state.status = "failed"
        state.last_error = f"非限流错误退出 (exit={rc})"
        state.save(state_file)
        print(f"\n[auto-resume] 检测到非限流错误 (exit={rc})，不触发自动续跑。")
        return rc

    return 1


def list_states(state_dir: Path) -> list[ResumeState]:
    if not state_dir.exists():
        return []
    items: list[ResumeState] = []
    for p in sorted(state_dir.glob("*.json")):
        if p.name == "config.json":
            continue
        try:
            items.append(ResumeState.load(p))
        except Exception:
            continue
    return items


def print_status(state_dir: Path) -> int:
    enabled = is_globally_enabled(state_dir)
    print(f"全局自动续跑开关: {'已开启' if enabled else '已关闭（默认）'}")
    print(f"状态目录: {state_dir}")
    items = list_states(state_dir)
    if not items:
        print("当前没有任何任务记录。")
        return 0
    now = time.time()
    for st in items:
        extra = ""
        if st.status == "waiting_reset" and st.resets_at:
            rem = st.resets_at - now
            extra = f" | 目标: {format_ts(st.resets_at)} | 剩余: {format_duration(rem)}"
        print(f"- [{st.session_name}] 状态: {st.status} | 续跑次数: {st.chain}/{st.max_chain}{extra}")
    return 0


def serve_ui(state_dir: Path, port: int = 18920, open_browser: bool = True) -> int:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8", errors="ignore")
            params = urllib.parse.parse_qs(body)
            action = (params.get("action") or [""])[0]
            name = (params.get("name") or [""])[0]

            if action == "global_on":
                set_globally_enabled(state_dir, True)
            elif action == "global_off":
                set_globally_enabled(state_dir, False)
            elif name:
                sf = state_dir / f"{name}.json"
                if sf.exists():
                    st = ResumeState.load(sf)
                    if action == "cancel":
                        st.status = "cancelled"
                        st.save(sf)
                    elif action == "resume" and st.resets_at is not None:
                        st.status = "waiting_reset"
                        st.save(sf)
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()

        def do_GET(self) -> None:
            enabled = is_globally_enabled(state_dir)
            global_card = (
                f'<div class="card">'
                f'<div><b>全局自动续跑开关</b>：{"🟢 已开启" if enabled else "⚪ 已关闭（默认）"}</div>'
                f'<form method="post" style="margin-top:8px">'
                f'<input type="hidden" name="action" value="{"global_off" if enabled else "global_on"}">'
                f'<button type="submit">{"关闭全局开关" if enabled else "开启全局开关"}</button>'
                f'</form></div>'
            )

            items = list_states(state_dir)
            now = time.time()
            cards = []
            for st in items:
                badge = {
                    "waiting_reset": "⏰ 等待重置中（自动续跑已开启）",
                    "running": "⚡ 正在运行",
                    "completed": "✅ 已完成",
                    "cancelled": "⏸ 已取消自动续跑",
                    "failed": "❌ 已停止",
                }.get(st.status, st.status)

                countdown = ""
                if st.status == "waiting_reset" and st.resets_at:
                    countdown = f"<div>重置时间：{format_ts(st.resets_at)}（剩余 <b>{format_duration(st.resets_at - now)}</b>）</div>"

                btn = ""
                if st.status == "waiting_reset":
                    btn = (
                        f'<form method="post" style="margin-top:8px">'
                        f'<input type="hidden" name="name" value="{html.escape(st.session_name)}">'
                        f'<input type="hidden" name="action" value="cancel">'
                        f'<button type="submit">取消到期自动继续</button></form>'
                    )
                elif st.status == "cancelled" and st.resets_at:
                    btn = (
                        f'<form method="post" style="margin-top:8px">'
                        f'<input type="hidden" name="name" value="{html.escape(st.session_name)}">'
                        f'<input type="hidden" name="action" value="resume">'
                        f'<button type="submit">恢复到期自动继续</button></form>'
                    )

                cards.append(
                    f'<div class="card">'
                    f'<div><b>{html.escape(st.session_name)}</b> · {badge}</div>'
                    f'{countdown}'
                    f'<div class="meta">连续续跑：{st.chain}/{st.max_chain}</div>'
                    f'{btn}</div>'
                )

            body_html = "".join(cards) if cards else '<p class="meta">暂无运行或等待中的任务。</p>'
            page = (
                "<!doctype html><html><head><meta charset='utf-8'>"
                "<meta http-equiv='refresh' content='5'>"
                "<title>Auto-Resume 时钟状态面板</title>"
                "<style>body{font-family:-apple-system,Segoe UI,sans-serif;max-width:680px;margin:32px auto;padding:0 16px;background:#111;color:#eee}"
                ".card{background:#1c1c1e;border:1px solid #333;border-radius:10px;padding:14px 16px;margin:12px 0}"
                ".meta{color:#999;font-size:13px;margin-top:6px}"
                "button{background:#2c2c2e;color:#fff;border:1px solid #555;border-radius:6px;padding:6px 12px;cursor:pointer}</style>"
                "</head><body><h2>⏰ Auto-Resume 状态面板（每 5 秒自动刷新）</h2>"
                f"{global_card}{body_html}</body></html>"
            ).encode("utf-8")

            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"[auto-resume] 可视化时钟面板已启动: {url} (Ctrl+C 退出)")
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[auto-resume] 面板已关闭。")
    return 0


def run_demo(state_dir: Path) -> int:
    marker = state_dir / ".demo_step"
    if marker.exists():
        marker.unlink()

    os.environ["AUTO_RESUME_DEMO_MARKER"] = str(marker)
    demo_script = (
        f'"{sys.executable}" -c '
        '"import os, pathlib, sys; '
        "p = pathlib.Path(os.environ['AUTO_RESUME_DEMO_MARKER']); "
        "p.parent.mkdir(parents=True, exist_ok=True); "
        'step = int(p.read_text()) if p.exists() else 0; '
        'p.write_text(str(step + 1)); '
        'print(\'正在处理第 1 批任务...\') if step == 0 else print(\'续跑成功：已完成剩余任务！\'); '
        'sys.exit((print(\'Error: 429 usage limit reached, try again in 6s\'), 1)[1] if step == 0 else 0)"'
    )
    state_file = state_dir / "demo.json"
    state = ResumeState(
        session_name="demo",
        command=demo_script,
        resume_command=demo_script,
        status="running",
        max_chain=5,
    )
    return supervisor_loop(state, state_file, default_wait_seconds=10, poll_interval=1)


def main() -> int:
    parser = argparse.ArgumentParser(description="跨平台 CLI Agent 额度耗尽自动等待并续跑工具（默认关闭，按需开启）")
    parser.add_argument("--name", default="default", help="会话名称，用于区分持久化状态文件")
    parser.add_argument("--cmd", help="首次执行的命令")
    parser.add_argument("--resume-cmd", help="重置后自动续跑的命令（默认与 --cmd 相同）")
    parser.add_argument("--default-wait-hours", type=int, default=5, help="未带明确重置时间时的默认等待小时数（默认 5）")
    parser.add_argument("--max-chain", type=int, default=MAX_AUTO_RESUME_CHAIN, help="最大连续自动续跑次数（默认 5）")
    parser.add_argument("--poll-seconds", type=int, default=POLL_INTERVAL_SECONDS, help="轮询间隔秒数（默认 10）")
    parser.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR), help="状态文件目录")
    parser.add_argument("--on", action="store_true", help="开启全局自动续跑开关")
    parser.add_argument("--off", action="store_true", help="关闭全局自动续跑开关（默认）")
    parser.add_argument("--enable", action="store_true", help="仅本次运行临时开启自动续跑")
    parser.add_argument("--ask-confirm", action="store_true", help="触发限流时弹出系统确认框（20秒无操作默认自动继续）")
    parser.add_argument("--status", action="store_true", help="查看开关与所有任务状态")
    parser.add_argument("--ui", action="store_true", help="启动本地可视化时钟状态面板")
    parser.add_argument("--recover", action="store_true", help="从已有状态文件恢复等待或续跑")
    parser.add_argument("--cancel", action="store_true", help="取消指定 --name 的等待任务")
    parser.add_argument("--demo", action="store_true", help="运行 6 秒快速演示模式")

    args = parser.parse_args()
    state_dir = Path(args.state_dir)
    state_file = state_dir / f"{args.name}.json"

    if args.on:
        set_globally_enabled(state_dir, True)
        print("[auto-resume] 已开启全局自动续跑开关。")
        if not args.cmd and not args.recover:
            return 0

    if args.off:
        set_globally_enabled(state_dir, False)
        print("[auto-resume] 已关闭全局自动续跑开关（恢复默认关闭）。")
        return 0

    if args.status:
        return print_status(state_dir)

    if args.ui:
        return serve_ui(state_dir)

    if args.demo:
        return run_demo(state_dir)

    if args.cancel:
        if not state_file.exists():
            print(f"未找到状态文件: {state_file}")
            return 1
        st = ResumeState.load(state_file)
        st.status = "cancelled"
        st.save(state_file)
        print(f"已取消任务 {args.name} 的自动续跑。")
        return 0

    active = args.enable or is_globally_enabled(state_dir)
    if not active:
        print("[auto-resume] 当前为默认关闭状态，未启用自动续跑。")
        print("如需本次开启，请加上 --enable；如需长期开启，请先运行 --on。")
        return 2

    if args.recover:
        if not state_file.exists():
            print(f"未找到可恢复的状态文件: {state_file}")
            return 1
        st = ResumeState.load(state_file)
        return supervisor_loop(st, state_file, args.default_wait_hours * 3600, args.poll_seconds, ask_confirm=args.ask_confirm)

    if not args.cmd:
        parser.error("请提供 --cmd，或使用 --on / --off / --status / --ui / --recover / --cancel / --demo")

    st = ResumeState(
        session_name=args.name,
        command=args.cmd,
        resume_command=args.resume_cmd or args.cmd,
        status="running",
        max_chain=args.max_chain,
    )
    return supervisor_loop(st, state_file, args.default_wait_hours * 3600, args.poll_seconds, ask_confirm=args.ask_confirm)


if __name__ == "__main__":
    raise SystemExit(main())
