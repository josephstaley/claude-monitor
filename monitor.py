#!/usr/bin/python3
"""Claude Monitor engine: run by Claude Code hooks, and as a background service (--serve)."""
import json
import os
import re
import sys
import html
import time
import uuid
import fcntl
import shutil
import signal
import socket
import hashlib
import logging
import zipfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import subprocess
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSION = "1.0.1"

BASE = Path.home() / ".claude"
LOG_DIR = BASE / "monitor"
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = LOG_DIR / "monitor.log"
try:
    if LOG_FILE.stat().st_size > 2_000_000:
        LOG_FILE.replace(LOG_DIR / "monitor.log.1")
except OSError:
    pass
logging.basicConfig(
    filename=LOG_FILE,
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)

APP_NAME = "Claude Code Monitor"
CONFIG_FILE = LOG_DIR / "config.env"
RINGER_PID_FILE = LOG_DIR / "ringer.pid"
RINGER_LOCK_FILE = LOG_DIR / "ringer.lock"
SENT_FILES = LOG_DIR / "sent_files.json"
SOCKET_FILE = LOG_DIR / "service.sock"
PAUSED_FILE = LOG_DIR / "paused"  # exists while the service is deliberately stopped
TELEGRAM_MAX_UPLOAD = 50 * 1024 * 1024  # Bot API limit for sendDocument


def load_config() -> None:
    """Read CLAUDE_MONITOR_* settings from config.env; values there override the environment.

    Read on every run, so edits take effect immediately without logging out.
    """
    try:
        lines = CONFIG_FILE.read_text().splitlines()
    except FileNotFoundError:
        return
    except Exception:
        logging.exception("Could not read %s", CONFIG_FILE)
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if key.startswith("CLAUDE_MONITOR_"):
            os.environ[key] = value.strip("\"'")


load_config()

# Alert kinds:
#   done      - a turn delivered a new zip file
#   attention - Claude is blocked or failed (approval, a question for you, errors)
#   turn      - an ordinary turn finished
#   info      - idle reminders, a background agent finished
#   session   - a session started or ended
# With CLAUDE_MONITOR_ALERTS=final (the default) only "done" and "attention" alert.
ALWAYS_ALERT = {"done", "attention"}
ATTENTION_NOTIFICATIONS = {
    "permission_prompt", "elicitation_dialog", "elicitation_url_dialog", "agent_needs_input",
    "quota_auto_resume_stale", "quota_auto_resume_disabled", "auth_storage_failure",
}

# These events ring once. Every other alert rings repeatedly until acknowledged.
ONE_SHOT_EVENTS = {"SessionStart", "SessionEnd"}

# Signals other processes send to a running ringer, and how the stop is reported.
STOP_REASONS = {
    signal.SIGTERM: "stopped on the computer",
    signal.SIGUSR1: "you sent a new prompt in Claude",
    signal.SIGUSR2: "replaced by a newer alert",
}
STOP_EMOJI = {
    "seen on Telegram": "✅",
    "clicked or dismissed on the desktop": "🖱",
    "you sent a new prompt in Claude": "⌨️",
    "replaced by a newer alert": "🔁",
    "stopped on the computer": "🛑",
}

NOTIFICATION_KINDS = {
    "permission_prompt": ("🔐", "Claude needs your approval"),
    "idle_prompt": ("⏳", "Claude is waiting for your input"),
    "elicitation_dialog": ("❓", "Claude needs information"),
    "elicitation_url_dialog": ("🔗", "Claude needs you to open a link"),
    "agent_needs_input": ("🙋", "Background agent needs your input"),
    "agent_completed": ("🤖", "Background agent completed"),
    "quota_auto_resume_stale": ("⚠️", "Claude usage limit needs attention"),
    "quota_auto_resume_disabled": ("⚠️", "Claude could not resume automatically"),
    "auth_storage_failure": ("🔑", "Claude authentication issue"),
}
SESSION_SOURCES = {
    "startup": "🆕 New session",
    "resume": "🔄 Resumed session",
    "clear": "🧹 Fresh start after /clear",
    "compact": "🗜 Continued after compaction",
}
END_REASONS = {
    "clear": "🧹 Cleared with /clear",
    "logout": "🚪 Logged out",
    "prompt_input_exit": "👋 You exited Claude",
    "other": "⏹ Session closed",
}
FILE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
ZIP_PATH_RE = re.compile(r"[^\s`'\"<>()\[\]{}|*,;]+\.zip(?![\w/])", re.IGNORECASE)
SHA256_RE = re.compile(r"\b[0-9a-fA-F]{64}\b")


class Stopped(BaseException):
    """Raised inside the ringer when another process tells it to stop."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def bell_interval() -> float:
    raw = os.getenv("CLAUDE_MONITOR_BELL_INTERVAL", "2")
    try:
        value = float(raw)
    except ValueError:
        logging.warning("Invalid CLAUDE_MONITOR_BELL_INTERVAL %r; using 2", raw)
        value = 2.0
    return max(value, 0.5)


def alert_mode() -> str:
    mode = os.getenv("CLAUDE_MONITOR_ALERTS", "final").strip().lower()
    return mode if mode in ("final", "all") else "final"


# ---------------------------------------------------------------- text helpers

def esc(text) -> str:
    return html.escape(str(text), quote=False)


def clip(text, limit: int) -> str:
    text = re.sub(r"\n{3,}", "\n\n", str(text).strip())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def one_line(text) -> str:
    return " ".join(str(text).split())


def quote(text, limit: int, expandable: bool = False) -> str:
    tag = "blockquote expandable" if expandable else "blockquote"
    return f"<{tag}>{esc(clip(text, limit))}</blockquote>"


def short_path(path: str) -> str:
    home = str(Path.home())
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


def fmt_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def fmt_size(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def html_to_plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


# ---------------------------------------------------------------- transcript

@dataclass
class Turn:
    """What happened in the session's latest turn, read from Claude's transcript."""
    title: str = ""
    prompt: str = ""
    reply: str = ""
    started: datetime | None = None
    tools: Counter = field(default_factory=Counter)
    files: list[str] = field(default_factory=list)
    branch: str = ""


def read_transcript(path: str | None, max_bytes: int = 4_000_000) -> list[dict]:
    if not path:
        return []
    try:
        with open(path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - max_bytes))
            chunk = fh.read()
    except OSError:
        return []
    lines = chunk.split(b"\n")
    if size > max_bytes:
        lines = lines[1:]  # the first line is probably cut in half
    records = []
    for line in lines:
        if line.strip():
            try:
                records.append(json.loads(line))
            except ValueError:
                pass
    return records


def content_blocks(record: dict) -> list[dict]:
    content = (record.get("message") or {}).get("content")
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def is_typed_prompt(record: dict) -> bool:
    if record.get("type") != "user" or record.get("isSidechain") or record.get("isMeta"):
        return False
    content = (record.get("message") or {}).get("content")
    if isinstance(content, str):
        return bool(content.strip())
    kinds = {b.get("type") for b in content_blocks(record)}
    return "text" in kinds and "tool_result" not in kinds


def parse_time(stamp) -> datetime | None:
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None


def summarize_turn(records: list[dict]) -> Turn:
    turn = Turn()
    start = None
    for i in range(len(records) - 1, -1, -1):
        record = records[i]
        kind = record.get("type")
        if kind == "ai-title" and not turn.title:
            turn.title = record.get("aiTitle") or ""
        elif kind == "last-prompt" and not turn.prompt:
            turn.prompt = record.get("lastPrompt") or ""
        elif kind == "assistant" and not turn.reply and not record.get("isSidechain"):
            texts = [b.get("text", "") for b in content_blocks(record) if b.get("type") == "text"]
            turn.reply = "\n".join(texts).strip()
        elif start is None and is_typed_prompt(record):
            start = i
        if not turn.branch and record.get("gitBranch") not in (None, "", "HEAD"):
            turn.branch = record["gitBranch"]
        if start is not None and turn.title and turn.prompt and turn.reply and turn.branch:
            break
    if start is None:
        return turn
    turn.started = parse_time(records[start].get("timestamp"))
    if not turn.prompt:
        texts = [b.get("text", "") for b in content_blocks(records[start]) if b.get("type") == "text"]
        turn.prompt = texts[-1] if texts else str(records[start]["message"].get("content", ""))
    seen = set()
    for record in records[start + 1:]:
        if record.get("type") != "assistant" or record.get("isSidechain"):
            continue
        for block in content_blocks(record):
            if block.get("type") != "tool_use" or block.get("id") in seen:
                continue
            seen.add(block.get("id"))
            name = block.get("name") or "?"
            turn.tools[name] += 1
            tool_input = block.get("input") or {}
            path = tool_input.get("file_path") or tool_input.get("notebook_path")
            if name in FILE_TOOLS and path and path not in turn.files:
                turn.files.append(path)
    return turn


def tools_summary(tools: Counter) -> str:
    total = sum(tools.values())
    top = ", ".join(f"{name} ×{count}" for name, count in tools.most_common(4))
    more = ", …" if len(tools) > 4 else ""
    return f"{total} tool call{'s' if total != 1 else ''} ({top}{more})"


def files_summary(files: list[str]) -> str:
    names = ", ".join(Path(f).name for f in files[:5])
    return names + (f" +{len(files) - 5} more" if len(files) > 5 else "")


# ---------------------------------------------------------------- delivered zip files

@dataclass
class Deliverable:
    path: Path
    size: int
    sha256: str
    entries: int
    top_folder: str | None  # set when every entry sits under one folder
    top_level: int
    intact: bool
    hash_reported: bool | None  # True: matches Claude's reply, False: differs, None: not reported


def load_sent() -> dict:
    try:
        return json.loads(SENT_FILES.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def remember_sent(deliverables: list[Deliverable]) -> None:
    sent = load_sent()
    for d in deliverables:
        sent[d.sha256] = {"path": str(d.path), "at": datetime.now().isoformat(timespec="seconds")}
    SENT_FILES.write_text(json.dumps(dict(list(sent.items())[-200:]), indent=1))


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def inspect_zip(path: Path, reported_hashes: set[str]) -> Deliverable | None:
    try:
        sha = file_sha256(path)
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            intact = zf.testzip() is None
    except Exception:
        logging.exception("Could not inspect %s", path)
        return None
    tops = {name.split("/", 1)[0] for name in names}
    one_folder = len(tops) == 1 and all("/" in name for name in names)
    return Deliverable(
        path=path,
        size=path.stat().st_size,
        sha256=sha,
        entries=sum(1 for name in names if not name.endswith("/")),
        top_folder=next(iter(tops)) if one_folder else None,
        top_level=len(tops),
        intact=intact,
        hash_reported=(sha in reported_hashes) if reported_hashes else None,
    )


def find_deliverables(reply: str, cwd: str, turn_started: datetime | None) -> list[Deliverable]:
    """New zip files Claude's reply points to: built during this turn, or with the sha256 it reported."""
    reported = {h.lower() for h in SHA256_RE.findall(reply)}
    sent = load_sent()
    found: list[Deliverable] = []
    for token in ZIP_PATH_RE.findall(reply):
        path = Path(token).expanduser()
        if not path.is_absolute():
            path = Path(cwd or ".") / path
        try:
            path = path.resolve()
            if not path.is_file() or not zipfile.is_zipfile(path) or any(d.path == path for d in found):
                continue
            modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        except OSError:
            continue
        deliverable = inspect_zip(path, reported)
        if deliverable is None or deliverable.sha256 in sent or any(d.sha256 == deliverable.sha256 for d in found):
            continue
        built_this_turn = turn_started is None or modified >= turn_started - timedelta(minutes=1)
        if built_this_turn or deliverable.hash_reported:
            found.append(deliverable)
    return found[:3]


def deliverable_lines(d: Deliverable) -> list[str]:
    facts = [f"📏 {fmt_size(d.size)}", f"🗂 {d.entries} files"]
    facts.append(f"📂 all under {esc(d.top_folder)}/" if d.top_folder else f"📂 {d.top_level} top-level entries")
    check = {True: " ✅ matches Claude's report", False: " ⚠️ differs from Claude's report", None: ""}[d.hash_reported]
    lines = [
        "",
        f"📦 <b>{esc(d.path.name)}</b>",
        f"📄 <code>{esc(short_path(str(d.path)))}</code>",
        " · ".join(facts),
        f"🔐 sha256 <code>{d.sha256}</code>{check}",
        "🧪 Zip integrity check passed" if d.intact else "⚠️ Zip integrity check FAILED",
    ]
    if telegram_configured():
        lines.append("📎 Attached below ⬇️" if d.size <= TELEGRAM_MAX_UPLOAD
                     else "⚠️ Too big to attach (Telegram bots can send up to 50 MB)")
    return lines


# ---------------------------------------------------------------- alert text

@dataclass
class Alert:
    kind: str          # see ALWAYS_ALERT
    title: str         # with emoji, used for the desktop
    desktop_body: str  # plain text
    telegram: str      # Telegram HTML
    files: list[Deliverable] = field(default_factory=list)


def tool_input_lines(tool_input: dict) -> tuple[list[str], str]:
    """Telegram lines describing what a tool wants to do, plus a one-line summary."""
    lines, summary = [], ""
    command = tool_input.get("command")
    if command:
        command = clip(command, 600)
        lines.append(f"<pre>{esc(command)}</pre>" if "\n" in command else f"▶️ <code>{esc(command)}</code>")
        summary = one_line(command)
    if tool_input.get("description"):
        lines.append(f"💡 {esc(clip(tool_input['description'], 200))}")
    path = tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path")
    if path:
        lines.append(f"📄 <code>{esc(short_path(str(path)))}</code>")
        summary = summary or short_path(str(path))
    if tool_input.get("url"):
        lines.append(f"🔗 {esc(clip(tool_input['url'], 300))}")
        summary = summary or str(tool_input["url"])
    for key in ("query", "pattern", "prompt"):
        if tool_input.get(key) and not command:
            lines.append(f"🔎 {esc(clip(one_line(tool_input[key]), 200))}")
            summary = summary or one_line(tool_input[key])
    if not lines and tool_input:
        lines.append(f"<code>{esc(clip(json.dumps(tool_input, ensure_ascii=False), 400))}</code>")
    return lines, summary


def sender_line() -> list[str]:
    """Which person or machine this alert is from, so several can share one bot."""
    name = os.getenv("CLAUDE_MONITOR_DISPLAY_NAME", "").strip()
    ident = os.getenv("CLAUDE_MONITOR_ID", "").strip()
    parts = ([f"<b>{esc(name)}</b>"] if name else []) + ([f"<code>{esc(ident)}</code>"] if ident else [])
    return ["👤 " + " · ".join(parts)] if parts else []


def describe(event: dict) -> Alert | None:
    name = event.get("hook_event_name", "Unknown")
    cwd = event.get("cwd") or ""
    project = Path(cwd).name if cwd else "Unknown project"
    session = str(event.get("session_id") or "unknown")
    turn = summarize_turn(read_transcript(event.get("transcript_path")))
    if isinstance(event.get("last_assistant_message"), str) and event["last_assistant_message"].strip():
        turn.reply = event["last_assistant_message"].strip()
    you_asked = ["", "📝 <b>You asked:</b>", quote(one_line(turn.prompt), 300)] if turn.prompt else []
    body: list[str] = []
    desktop = ""
    files: list[Deliverable] = []

    if name == "SessionStart":
        kind, emoji, title = "session", "🟢", "Claude session started"
        source = event.get("source", "")
        body.append(SESSION_SOURCES.get(source, f"▶️ {esc(source or 'Started')}"))
        model = event.get("model")
        if isinstance(model, dict):
            model = model.get("display_name") or model.get("id")
        if model:
            body.append(f"🧠 Model: {esc(model)}")
        desktop = html_to_plain(body[0])
    elif name == "SessionEnd":
        kind, emoji, title = "session", "🔴", "Claude session ended"
        reason = event.get("reason", "")
        body.append(END_REASONS.get(reason, f"⏹ {esc(reason or 'Session ended')}"))
        desktop = html_to_plain(body[0])
    elif name == "PermissionRequest":
        kind, emoji, title = "attention", "🔐", "Claude needs your approval"
        tool = event.get("tool_name") or "Unknown tool"
        tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
        lines, summary = tool_input_lines(tool_input)
        body += [f"🛠 Tool: <b>{esc(tool)}</b>", *lines]
        if turn.reply:
            body += ["", "💭 <b>Claude was saying:</b>", quote(turn.reply, 400)]
        desktop = f"🛠 {tool}: {summary}" if summary else f"🛠 {tool}"
    elif name == "Notification":
        notification = event.get("notification_type", "")
        kind = "attention" if notification in ATTENTION_NOTIFICATIONS else "info"
        emoji, title = NOTIFICATION_KINDS.get(notification, ("🔔", "Claude notification"))
        message = str(event.get("message") or "").strip()
        if message and message != title:
            body.append(f"💬 {esc(clip(message, 500))}")
        if notification in ("idle_prompt", "elicitation_dialog") and turn.reply:
            body += ["", "🗨 <b>Claude's last message:</b>", quote(turn.reply, 700, expandable=True)]
        desktop = message or one_line(turn.reply)
    elif name == "Stop":
        files = find_deliverables(turn.reply, cwd, turn.started)
        if files:
            kind, emoji, title = "done", "🎉", "Task complete – file ready"
        else:
            kind, emoji, title = "turn", "✅", "Claude finished this turn"
        stats = []
        if turn.started:
            stats.append(f"⏱ Took {fmt_duration((datetime.now(timezone.utc) - turn.started).total_seconds())}")
        if turn.tools:
            stats.append(f"🛠 {esc(tools_summary(turn.tools))}")
        body += [" · ".join(stats)] if stats else []
        if turn.files:
            body.append(f"✏️ Changed: {esc(files_summary(turn.files))}")
        for deliverable in files:
            body += deliverable_lines(deliverable)
        body += you_asked
        if turn.reply:
            body += ["💬 <b>Claude replied:</b>", quote(turn.reply, 900, expandable=True)]
        if files:
            desktop = " | ".join(f"📦 {d.path.name} · {fmt_size(d.size)} · {d.entries} files" for d in files)
        else:
            desktop = one_line(turn.reply)
    elif name == "StopFailure":
        kind, emoji, title = "attention", "❌", "Claude task failed"
        error = event.get("error") or event.get("error_message") or "Claude reported a turn failure."
        if isinstance(error, dict):
            error = error.get("message") or json.dumps(error)
        body.append(f"⚠️ <b>Error:</b> {esc(clip(error, 600))}")
        body += you_asked
        desktop = one_line(error)
    else:
        logging.info("Unmapped event %s", name)
        return None

    location = f"📁 <b>{esc(project)}</b>"
    if cwd:
        location += f" · <code>{esc(short_path(cwd))}</code>"
    if turn.branch:
        location += f" · 🌿 {esc(turn.branch)}"
    lines = [f"{emoji} <b>{esc(title)}</b>", *sender_line(), location]
    if turn.title:
        lines.append(f"📌 {esc(clip(turn.title, 120))}")
    lines += body
    footer = [f"🕒 {datetime.now():%H:%M:%S}", f"🧵 {esc(session[:8])}"]
    if event.get("permission_mode"):
        footer.append(f"🛡 {esc(event['permission_mode'])} mode")
    lines += ["", " · ".join(footer)]
    telegram = re.sub(r"\n{3,}", "\n\n", "\n".join(lines))

    desktop_body = f"📁 {project}" + (f"\n{clip(desktop, 200)}" if desktop else "")
    return Alert(kind, f"{emoji} {title}", desktop_body, telegram, files)


# ---------------------------------------------------------------- bell

def find_bell() -> Path | None:
    for candidate in (LOG_DIR / "bell.wav", Path(__file__).resolve().parent / "bell.wav"):
        if candidate.exists():
            return candidate
    return None


bell_unavailable = False


def play_bell() -> None:
    global bell_unavailable
    if bell_unavailable:  # already logged; do not repeat it at every ring
        return
    try:
        sound_file = find_bell()
        if sound_file:
            for player in ("pw-play", "paplay", "aplay"):
                if shutil.which(player):
                    cmd = [player, "-q", str(sound_file)] if player == "aplay" else [player, str(sound_file)]
                    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return
            logging.warning("No audio player found (pw-play, paplay, aplay)")
        if shutil.which("canberra-gtk-play"):
            subprocess.Popen(["canberra-gtk-play", "--id=bell"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            bell_unavailable = True
            logging.warning("No way to play the bell on this computer; bell skipped")
    except Exception:
        logging.exception("Bell sound failed")


# ---------------------------------------------------------------- desktop

def desktop_notify(title: str, message: str, urgency: str = "normal") -> None:
    """Fire-and-forget notification (no way to tell when it is clicked)."""
    if not shutil.which("notify-send"):
        logging.warning("notify-send not found; install libnotify-bin")
        return
    try:
        subprocess.run(
            ["notify-send", "--app-name", APP_NAME, "--icon", "dialog-information",
             "--urgency", urgency, title, esc(message[:250])],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=5,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        logging.error("notify-send failed: %s", exc.stderr.decode(errors="replace").strip())
    except Exception:
        logging.exception("Desktop notification failed")


NOTIFY_BUS = "org.freedesktop.Notifications"
NOTIFY_PATH = "/org/freedesktop/Notifications"


class DesktopAck:
    """A notification that stays on screen; clicking or dismissing it acknowledges the alert.

    Talks to GNOME over D-Bus directly: GNOME only reports clicks to the connection that
    created the notification, and notify-send on this system cannot wait for clicks.
    """

    def __init__(self, title: str, message: str):
        self.acked = threading.Event()
        self.notif_id: int | None = None
        self.closing = False
        try:
            import gi
            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, GLib
        except (ImportError, ValueError):
            logging.warning("python3-gi not available; the desktop notification cannot stop the bell")
            desktop_notify(title, message, urgency="critical")
            return
        self.Gio, self.GLib = Gio, GLib
        try:
            self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            for name in ("ActionInvoked", "NotificationClosed"):
                self.bus.signal_subscribe(NOTIFY_BUS, NOTIFY_BUS, name, NOTIFY_PATH, None,
                                          Gio.DBusSignalFlags.NONE, self._on_signal)
            reply = self.bus.call_sync(
                NOTIFY_BUS, NOTIFY_PATH, NOTIFY_BUS, "Notify",
                GLib.Variant("(susssasa{sv}i)", (
                    APP_NAME, 0, "dialog-information", title, GLib.markup_escape_text(message[:250]),
                    ["default", "Stop bell", "stop", "Stop bell"],
                    {"urgency": GLib.Variant("y", 2)},  # critical: stays until you act on it
                    0,
                )),
                GLib.VariantType("(u)"), Gio.DBusCallFlags.NONE, 5000, None,
            )
            self.notif_id = reply.unpack()[0]
        except Exception:
            logging.exception("Desktop notification failed")
            return
        self.loop = GLib.MainLoop()
        threading.Thread(target=self.loop.run, daemon=True).start()

    def _on_signal(self, _conn, _sender, _path, _iface, signal_name, params) -> None:
        args = params.unpack()
        if args[0] != self.notif_id or self.closing:
            return
        logging.info("Desktop notification signal: %s %s", signal_name, args[1:])
        # NotificationClosed reason 2 = dismissed by the user (1 = expired, 3 = closed by us).
        if signal_name == "ActionInvoked" or (signal_name == "NotificationClosed" and args[1] == 2):
            self.acked.set()

    def close(self) -> None:
        self.closing = True
        if self.notif_id is None:
            return
        try:
            self.bus.call_sync(NOTIFY_BUS, NOTIFY_PATH, NOTIFY_BUS, "CloseNotification",
                               self.GLib.Variant("(u)", (self.notif_id,)), None,
                               self.Gio.DBusCallFlags.NONE, 3000, None)
        except Exception:
            logging.exception("Could not close desktop notification")
        self.loop.quit()


# ---------------------------------------------------------------- telegram

def telegram_configured() -> bool:
    return bool(os.getenv("CLAUDE_MONITOR_TELEGRAM_TOKEN") and os.getenv("CLAUDE_MONITOR_TELEGRAM_CHAT_ID"))


def tg_request(method: str, data: bytes, headers: dict | None = None, http_timeout: float = 10,
               quiet: tuple[str, ...] = ()) -> dict:
    """POST to a Telegram Bot API method. Always returns a dict with "ok"; error_code 0 = network trouble.

    Errors whose description contains one of `quiet` are expected and not logged.
    """
    url = f"https://api.telegram.org/bot{os.getenv('CLAUDE_MONITOR_TELEGRAM_TOKEN')}/{method}"
    try:
        req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST")
        with urllib.request.urlopen(req, timeout=http_timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            body = json.load(exc)
        except Exception:
            body = {}
        body = {"ok": False, "error_code": exc.code, "description": "", **body}
        if not any(q in body["description"] for q in quiet):
            logging.error("Telegram %s returned HTTP %s: %s", method, exc.code, body["description"])
        return body
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        logging.warning("Telegram %s: network error: %s", method, getattr(exc, "reason", exc))
    except Exception:
        logging.exception("Telegram %s failed", method)
    return {"ok": False, "error_code": 0, "description": "network error"}


def tg_call(method: str, http_timeout: float = 10, quiet: tuple[str, ...] = (), **params) -> dict:
    data = urllib.parse.urlencode(
        {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in params.items()}
    ).encode()
    return tg_request(method, data, http_timeout=http_timeout, quiet=quiet)


def with_retries(send, attempts: int = 5) -> dict:
    """Repeat a Telegram call after network trouble, rate limits or server errors."""
    for attempt in range(attempts):
        body = send()
        code = body.get("error_code", 0)
        if body.get("ok") or (code not in (0, 429) and code < 500) or attempt == attempts - 1:
            return body
        time.sleep((body.get("parameters") or {}).get("retry_after", 2 * 2 ** attempt))


def tg_text(method: str, text: str, **params) -> dict:
    """sendMessage / editMessageText with HTML formatting, falling back to plain text if it is rejected."""
    body = with_retries(lambda: tg_call(method, text=text[:4096], parse_mode="HTML", **params))
    if "can't parse entities" in body.get("description", ""):
        logging.warning("Retrying Telegram %s as plain text", method)
        body = with_retries(lambda: tg_call(method, text=html_to_plain(text)[:4096], **params))
    return body


def send_telegram(text: str, reply_markup: dict | None = None) -> int | None:
    """Send an HTML message; returns its message_id when sent."""
    if not telegram_configured():
        logging.warning("Telegram not configured; skipped")
        return None
    params = {"chat_id": os.getenv("CLAUDE_MONITOR_TELEGRAM_CHAT_ID"), "disable_web_page_preview": "true"}
    if reply_markup:
        params["reply_markup"] = reply_markup
    body = tg_text("sendMessage", text, **params)
    return body["result"]["message_id"] if body.get("ok") else None


def send_telegram_file(d: Deliverable, reply_to: int | None) -> bool:
    """Upload a zip as a document, as a reply to the alert message."""
    boundary = uuid.uuid4().hex
    fields = {
        "chat_id": os.getenv("CLAUDE_MONITOR_TELEGRAM_CHAT_ID"),
        "caption": "\n".join([f"📦 {esc(d.path.name)} · {fmt_size(d.size)}", *sender_line(),
                              f"🔐 <code>{d.sha256}</code>"]),
        "parse_mode": "HTML",
    }
    if reply_to:
        fields["reply_parameters"] = json.dumps({"message_id": reply_to, "allow_sending_without_reply": True})
    filename = d.path.name.replace('"', "_").replace("\r", "").replace("\n", "")
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
             for k, v in fields.items()]
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{filename}"\r\n'
                 f'Content-Type: application/zip\r\n\r\n'.encode())
    try:
        data = b"".join(parts) + d.path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    except OSError:
        logging.exception("Could not read %s", d.path)
        return False
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    ok = bool(with_retries(lambda: tg_request("sendDocument", data, headers, http_timeout=600)).get("ok"))
    logging.info("Telegram upload of %s (%s): %s", d.path.name, fmt_size(d.size), "sent" if ok else "FAILED")
    return ok


class TelegramAck(threading.Thread):
    """Sends the alert (and any zip files) with a Seen button, then watches for that button.

    Several machines can share one bot, but Telegram hands each button tap to only one of
    them. So each alert's button carries its own code, and a machine that receives another
    machine's tap removes that button. The owner regularly re-applies its own button:
    Telegram answers "not modified" while it is still there, and accepts the change once
    another machine has removed it, which means it was tapped.
    """

    POLL_SECONDS = 2
    BUTTON_CHECK_SECONDS = 10

    def __init__(self, alert: Alert):
        super().__init__(daemon=True)
        self.alert = alert
        self.chat_id = os.getenv("CLAUDE_MONITOR_TELEGRAM_CHAT_ID")
        self.code = f"seen:{uuid.uuid4().hex[:16]}"
        self.keyboard = {"inline_keyboard": [[{"text": "✅ Seen – stop bell", "callback_data": self.code}]]}
        self.acked = threading.Event()
        self.delivered = threading.Event()  # message and files are sent, or finally failed
        self.finished = threading.Event()   # the bell stopped: no need to watch any more
        self.message_id: int | None = None

    def run(self) -> None:
        try:
            self._deliver()
        except Exception:
            logging.exception("Telegram delivery failed")
        finally:
            self.delivered.set()
        try:
            if self.message_id:
                self._watch()
        except Exception:
            logging.exception("Telegram watcher failed")

    def _deliver(self) -> None:
        self.message_id = send_telegram(self.alert.telegram, self.keyboard)
        for d in self.alert.files:
            if d.size > TELEGRAM_MAX_UPLOAD:
                remember_sent([d])
            elif send_telegram_file(d, self.message_id):
                remember_sent([d])
            else:
                send_telegram(f"⚠️ Couldn't attach <b>{esc(d.path.name)}</b>. "
                              f"It's at <code>{esc(short_path(str(d.path)))}</code>")

    def _watch(self) -> None:
        offset = None
        next_button_check = time.monotonic() + self.BUTTON_CHECK_SECONDS
        while not self.acked.is_set() and not self.finished.wait(self.POLL_SECONDS):
            params = {"timeout": 0, "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                params["offset"] = offset
            # "Conflict" = another machine is asking at the same moment; just try again.
            body = tg_call("getUpdates", quiet=("Conflict",), **params)
            for update in body.get("result") or []:
                offset = update["update_id"] + 1
                self._handle(update)
            if offset is not None and body.get("result"):
                # Confirm what we handled, so no machine sees it twice.
                tg_call("getUpdates", quiet=("Conflict",), offset=offset, timeout=0, limit=1)
            if not self.acked.is_set() and time.monotonic() >= next_button_check:
                wait = self._check_button()
                next_button_check = time.monotonic() + max(wait, self.BUTTON_CHECK_SECONDS)

    def _handle(self, update: dict) -> None:
        query = update.get("callback_query")
        if query:
            tg_call("answerCallbackQuery", quiet=("query is too old",), callback_query_id=query["id"],
                    text="🔕 Bell stopped")
            if query.get("data") == self.code:
                self.acked.set()
            elif query.get("message"):
                self._remove_button(query["message"])
            return
        # Replying to an alert works like its Seen button.
        replied_to = (update.get("message") or {}).get("reply_to_message")
        if replied_to:
            same_chat = str(replied_to.get("chat", {}).get("id")) == self.chat_id
            if same_chat and replied_to.get("message_id") == self.message_id:
                self.acked.set()
            elif replied_to.get("reply_markup"):
                self._remove_button(replied_to)

    @staticmethod
    def _remove_button(message: dict) -> None:
        tg_call("editMessageReplyMarkup", quiet=("not modified", "not found", "can't be edited"),
                chat_id=message["chat"]["id"], message_id=message["message_id"],
                reply_markup={"inline_keyboard": []})

    def _check_button(self) -> float:
        """Detect a tap handled by another machine. Returns seconds Telegram asks us to wait."""
        body = tg_call("editMessageReplyMarkup", quiet=("not modified", "Too Many Requests"),
                       chat_id=self.chat_id, message_id=self.message_id, reply_markup=self.keyboard)
        if body.get("ok"):
            self.acked.set()
        return (body.get("parameters") or {}).get("retry_after", 0)


# ---------------------------------------------------------------- ringer

@contextmanager
def ringer_lock():
    with open(RINGER_LOCK_FILE, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def running_ringer_pid() -> int | None:
    try:
        pid = int(RINGER_PID_FILE.read_text().strip())
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except (FileNotFoundError, ValueError, ProcessLookupError):
        return None
    # Guard against a recycled PID belonging to some other program.
    if len(cmdline) > 2 and cmdline[2] == b"--deliver" and cmdline[1].endswith(Path(__file__).name.encode()):
        return pid
    return None


def stop_ringer(sig: int) -> bool:
    pid = running_ringer_pid()
    if pid is None:
        return False
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        return False
    return True


def wait_for_ack(acks: list[tuple[str, threading.Event]], interval: float) -> str:
    next_ring = time.monotonic()
    while True:
        for reason, acked in acks:
            if acked.is_set():
                return reason
        now = time.monotonic()
        if now >= next_ring:
            play_bell()
            next_ring = now + interval
        time.sleep(0.1)


def ring_until_acknowledged(alert: Alert) -> None:
    def on_signal(signum, _frame):
        raise Stopped(STOP_REASONS.get(signum, "stopped"))

    for sig in STOP_REASONS:
        signal.signal(sig, on_signal)

    started = time.monotonic()
    desktop = None
    telegram = None
    reason = "unknown"
    try:
        with ringer_lock():
            stop_ringer(signal.SIGUSR2)
            RINGER_PID_FILE.write_text(str(os.getpid()))
        interval = bell_interval()
        acks = []
        if telegram_configured():
            telegram = TelegramAck(alert)
            telegram.start()
            acks.append(("seen on Telegram", telegram.acked))
        else:
            logging.warning("Telegram not configured; skipped")
        desktop = DesktopAck(alert.title, alert.desktop_body)
        acks.append(("clicked or dismissed on the desktop", desktop.acked))
        logging.info("Bell ringing every %ss until acknowledged", interval)
        reason = wait_for_ack(acks, interval)
    except Stopped as stop:
        reason = stop.reason
    except Exception:
        reason = "error"
        logging.exception("Ringer failed")
    finally:
        for sig in STOP_REASONS:
            signal.signal(sig, signal.SIG_IGN)
        rang = fmt_duration(time.monotonic() - started)
        logging.info("Bell stopped after %s: %s", rang, reason)
        with ringer_lock():
            if RINGER_PID_FILE.exists() and RINGER_PID_FILE.read_text().strip() == str(os.getpid()):
                RINGER_PID_FILE.unlink()
        if desktop:
            desktop.close()
        if telegram:
            # The bell is silent now, but the message and zip may still be on their way.
            telegram.finished.set()
            telegram.delivered.wait()
            if telegram.message_id:
                # Appends why the bell stopped and removes the Seen button.
                note = f"{STOP_EMOJI.get(reason, '🔕')} <b>Bell stopped:</b> {esc(reason)} · rang {rang}"
                tg_text("editMessageText", f"{alert.telegram}\n\n{note}",
                        chat_id=telegram.chat_id, message_id=telegram.message_id)


# ---------------------------------------------------------------- events

def deliver(event: dict) -> None:
    alert = describe(event)
    if alert is None:
        return
    if alert.kind not in ALWAYS_ALERT and alert_mode() == "final":
        logging.info("Skipped (alerts=final, %s): %s", alert.kind, alert.title)
        return
    logging.info("%s | %s", alert.title, alert.desktop_body.replace("\n", " | "))
    if alert.files and not telegram_configured():
        remember_sent(alert.files)  # otherwise remembered once each file is uploaded
    if event.get("hook_event_name") in ONE_SHOT_EVENTS:
        play_bell()
        desktop_notify(alert.title, alert.desktop_body)
        send_telegram(alert.telegram)
    else:
        ring_until_acknowledged(alert)


def start_worker(event: dict) -> subprocess.Popen:
    """Deliver in a detached process, so network delays and the ringing loop never hold up Claude."""
    worker = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--deliver"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        start_new_session=True,
    )
    with worker.stdin as pipe:
        pipe.write(json.dumps(event).encode())
    return worker


def send_to_service(event: dict) -> bool:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(str(SOCKET_FILE))
            client.sendall(json.dumps(event).encode())
            client.shutdown(socket.SHUT_WR)
            return client.recv(2) == b"ok"
    except OSError:
        return False


def serve() -> None:
    """Background service: receives hook events and starts a worker for each."""
    def on_stop(_signum, _frame):
        raise Stopped("service stopped")

    signal.signal(signal.SIGTERM, on_stop)
    signal.signal(signal.SIGINT, on_stop)
    workers: list[subprocess.Popen] = []
    SOCKET_FILE.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        try:
            os.umask(0o077)  # only this user may send events
            server.bind(str(SOCKET_FILE))
            server.listen(16)
            PAUSED_FILE.unlink(missing_ok=True)
            logging.info("Service started (version %s)", VERSION)
            while True:
                client, _ = server.accept()
                try:
                    with client:
                        client.settimeout(2)
                        event = json.loads(b"".join(iter(lambda: client.recv(65536), b"")))
                        client.sendall(b"ok")
                    workers = [w for w in workers if w.poll() is None]
                    workers.append(start_worker(event))
                except Exception:
                    logging.exception("Service could not handle an event")
        except Stopped:
            # Logging out of a server also ends the service. Alerts are only off when
            # `claude-monitor service stop` created PAUSED_FILE; otherwise hooks deliver them.
            logging.info("Service stopped")
        finally:
            SOCKET_FILE.unlink(missing_ok=True)


def main() -> None:
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "--stop":
        print("Bell stopped." if stop_ringer(signal.SIGTERM) else "No bell is ringing.")
        return
    if command == "--serve":
        serve()
        return

    raw = sys.stdin.read()
    try:
        event = json.loads(raw or "{}")
    except json.JSONDecodeError:
        logging.error("Invalid hook JSON: %r", raw[:500])
        return

    if command == "--deliver":
        try:
            deliver(event)
        except Exception:
            logging.exception("Delivery worker failed")
        return

    # Sending a prompt means you are back at Claude: silence the bell right away.
    if event.get("hook_event_name") == "UserPromptSubmit":
        stop_ringer(signal.SIGUSR1)
        return
    if send_to_service(event):
        return
    if PAUSED_FILE.exists():
        logging.info("Skipped (service stopped): %s", event.get("hook_event_name"))
        return
    # No service installed, or it crashed: deliver without it.
    try:
        start_worker(event)
    except Exception:
        logging.exception("Could not start notification worker")


if __name__ == "__main__":
    main()
