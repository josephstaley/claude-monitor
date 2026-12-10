"""claude-monitor command line: install, configure and control the monitor."""
import argparse
import getpass
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import monitor

HOME = Path.home()
SOURCE_DIR = Path(__file__).resolve().parent
APP_DIR = HOME / ".local" / "share" / "claude-monitor"
COMMAND = HOME / ".local" / "bin" / "claude-monitor"
UNIT_NAME = "claude-monitor.service"
UNIT_FILE = HOME / ".config" / "systemd" / "user" / UNIT_NAME
SETTINGS = HOME / ".claude" / "settings.json"
LEGACY_SCRIPT = HOME / ".claude" / "claude_monitor.py"  # where versions before 1.0 lived
PROGRAM_FILES = ("claude-monitor", "cli.py", "monitor.py", "bell.wav", "README.md")
DEFAULTS_FILE = SOURCE_DIR / "defaults.env"  # only in archives built with --with-bot

HOOK_COMMAND = '/usr/bin/python3 "$HOME/.local/share/claude-monitor/monitor.py"'
HOOK_EVENTS = {"SessionStart": None, "SessionEnd": None, "PermissionRequest": "", "Notification": "",
               "Stop": None, "StopFailure": None, "UserPromptSubmit": None}

# setting name -> (key in config.env, description)
SETTINGS_KEYS = {
    "id": ("CLAUDE_MONITOR_ID", "ID"),
    "display-name": ("CLAUDE_MONITOR_DISPLAY_NAME", "Display name"),
    "bot-token": ("CLAUDE_MONITOR_TELEGRAM_TOKEN", "Telegram bot token"),
    "chat-id": ("CLAUDE_MONITOR_TELEGRAM_CHAT_ID", "Telegram chat ID"),
    "alerts": ("CLAUDE_MONITOR_ALERTS", "Alerts (final or all)"),
    "bell-interval": ("CLAUDE_MONITOR_BELL_INTERVAL", "Seconds between bells"),
}
MAIN_SETTINGS = ("id", "display-name", "bot-token", "chat-id")


class Problem(Exception):
    """An error to show to the user without a traceback."""


# ---------------------------------------------------------------- config

def read_env(path: Path) -> dict[str, str]:
    values = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip("\"'")
    return values


def read_config(path: Path = monitor.CONFIG_FILE) -> dict[str, str]:
    env = read_env(path)
    return {name: env[key] for name, (key, _) in SETTINGS_KEYS.items() if env.get(key)}


def write_private(path: Path, text: str) -> None:
    """Replace a file in one step, so a crash can never leave half of it. Readable only by you."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def write_config(config: dict[str, str]) -> None:
    lines = ["# Claude Monitor settings. Change them with: claude-monitor config set NAME VALUE"]
    lines += [f"{SETTINGS_KEYS[name][0]}={config[name]}" for name in SETTINGS_KEYS if config.get(name)]
    write_private(monitor.CONFIG_FILE, "\n".join(lines) + "\n")


def check_value(name: str, value: str) -> str:
    value = value.strip()
    if "\n" in value or "\r" in value:
        raise Problem(f"{name} must be a single line.")
    rules = {
        "id": (r"[A-Za-z0-9._-]{1,64}", "letters, numbers, dots, dashes and underscores (up to 64)"),
        "display-name": (r".{1,64}", "1 to 64 characters"),
        "bot-token": (r"\d+:[A-Za-z0-9_-]{30,}", "a token from BotFather, like 123456:ABC-DEF..."),
        "chat-id": (r"-?\d+", "a number, like 123456789"),
        "alerts": (r"final|all", "final or all"),
        "bell-interval": (r"\d+(\.\d+)?", "a number of seconds"),
    }
    pattern, hint = rules[name]
    if not re.fullmatch(pattern, value):
        raise Problem(f"Invalid {name}: expected {hint}.")
    return value


def shown(name: str, value: str) -> str:
    return f"{value.split(':')[0]}:…{value[-4:]}" if name == "bot-token" and value else value


def default_config() -> dict[str, str]:
    """This computer's current settings, then any bot bundled with the archive, then basic defaults."""
    user = getpass.getuser()
    ident = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{user}-{socket.gethostname()}")[:64]
    config = {"id": ident, "display-name": user, "alerts": "final", "bell-interval": "2"}
    config.update({k: v for k, v in read_config(DEFAULTS_FILE).items() if k in ("bot-token", "chat-id")})
    config.update(read_config())
    return config


def ask(name: str, current: str) -> str:
    label = SETTINGS_KEYS[name][1]
    hint = f" [{shown(name, current)}]" if current else ""
    while True:
        answer = input(f"  {label}{hint}: ").strip() or current
        try:
            return check_value(name, answer)
        except Problem as problem:
            print(f"    {problem}")


def check_telegram(config: dict[str, str]) -> None:
    """Make sure the bot token and chat work, and say exactly where alerts will go."""
    os.environ["CLAUDE_MONITOR_TELEGRAM_TOKEN"] = config["bot-token"]
    me = monitor.tg_call("getMe")
    if me.get("error_code") == 0:
        print("! Could not reach Telegram to check the bot. Run `claude-monitor test` when you are online.")
        return
    if not me.get("ok"):
        raise Problem("Telegram rejected the bot token. Copy it again from BotFather.")
    bot = me["result"]["username"]
    chat = monitor.tg_call("getChat", chat_id=config["chat-id"])
    if not chat.get("ok"):
        raise Problem(f"@{bot} cannot write to chat {config['chat-id']}. "
                      f"Open @{bot} in Telegram, press Start, then try again.")
    info = chat["result"]
    who = info.get("title") or " ".join(filter(None, (info.get("first_name"), info.get("last_name"))))
    print(f"✓ Alerts go to {who or 'chat'} ({config['chat-id']}) through @{bot}")
    print("  They include your prompts, Claude's replies, commands awaiting approval and finished zip files.")


# ---------------------------------------------------------------- Claude Code hooks

def load_settings() -> dict:
    if not SETTINGS.exists():
        return {}
    try:
        settings = json.loads(SETTINGS.read_text() or "{}")
    except ValueError as exc:
        raise Problem(f"{SETTINGS} is not valid JSON ({exc}). Fix it first; nothing was changed.")
    if not isinstance(settings, dict) or not isinstance(settings.get("hooks", {}), dict):
        raise Problem(f"{SETTINGS} has an unexpected structure; nothing was changed.")
    return settings


def is_our_hook(hook: dict) -> bool:
    command = str(hook.get("command", ""))
    return "/.claude/claude_monitor.py" in command or "/claude-monitor/monitor.py" in command


def without_our_hooks(settings: dict) -> dict:
    settings = json.loads(json.dumps(settings))
    hooks = settings.get("hooks", {})
    for event in list(hooks):
        groups = []
        for group in hooks[event]:
            kept = [h for h in group.get("hooks", []) if not is_our_hook(h)]
            if kept or not group.get("hooks"):
                groups.append({**group, "hooks": kept} if "hooks" in group else group)
        if groups:
            hooks[event] = groups
        else:
            del hooks[event]
    if not hooks:
        settings.pop("hooks", None)
    return settings


def with_our_hooks(settings: dict) -> dict:
    settings = without_our_hooks(settings)
    hooks = settings.setdefault("hooks", {})
    for event, matcher in HOOK_EVENTS.items():
        group = {} if matcher is None else {"matcher": matcher}
        hooks.setdefault(event, []).append({**group, "hooks": [{"type": "command", "command": HOOK_COMMAND}]})
    return settings


def save_settings(old: dict, new: dict) -> None:
    if new == old:
        return
    target = SETTINGS.resolve()  # keep it a link if it is one
    if target.exists():
        backup = SETTINGS.with_name(f"settings.json.backup-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(target, backup)
        print(f"  (previous settings saved as {monitor.short_path(str(backup))})")
    write_private(target, json.dumps(new, indent=2, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- service

def systemctl(*args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    runtime_dir = f"/run/user/{os.getuid()}"
    if not env.get("XDG_RUNTIME_DIR") and os.path.isdir(runtime_dir):
        env["XDG_RUNTIME_DIR"] = runtime_dir  # missing in shells opened with su or sudo
    command = ["systemctl", "--user", *args]
    try:
        return subprocess.run(command, capture_output=True, text=True, env=env)
    except FileNotFoundError:
        return subprocess.CompletedProcess(command, 127, "", "systemd is not installed")


def service_problem() -> str:
    """Why a background service cannot run here, or an empty string if it can."""
    result = systemctl("show-environment")
    return "" if result.returncode == 0 else (result.stderr.strip() or "no systemd user session")


def service_action(*args: str) -> None:
    if not UNIT_FILE.exists():
        raise Problem("The service is not installed. Run: claude-monitor service install")
    result = systemctl(*args)
    if result.returncode:
        raise Problem(f"systemctl {' '.join(args)} failed: {result.stderr.strip()}")


def wait_for_service() -> None:
    for _ in range(50):
        if monitor.SOCKET_FILE.exists() and systemctl("is-active", UNIT_NAME).stdout.strip() == "active":
            return
        time.sleep(0.1)
    raise Problem("The service did not start. See: claude-monitor service logs")


def install_service() -> None:
    if not (APP_DIR / "monitor.py").exists():
        raise Problem("Run `claude-monitor install` first.")
    problem = service_problem()
    if problem:
        raise Problem(f"This login has no systemd user session ({problem}).\n"
                      f"  Try: loginctl enable-linger {getpass.getuser()}\n"
                      "  Then: claude-monitor service install")
    UNIT_FILE.parent.mkdir(parents=True, exist_ok=True)
    UNIT_FILE.write_text(
        "[Unit]\n"
        "Description=Claude Monitor (bell, desktop and Telegram alerts for Claude Code)\n\n"
        "[Service]\n"
        "ExecStart=/usr/bin/python3 -B %h/.local/share/claude-monitor/monitor.py --serve\n"
        "Restart=on-failure\n"
        "RestartSec=3\n"
        "TimeoutStopSec=30\n\n"
        "[Install]\n"
        "WantedBy=default.target\n")
    service_action("daemon-reload")
    service_action("enable", UNIT_NAME)
    service_action("restart", UNIT_NAME)
    wait_for_service()


def remove_service() -> None:
    if UNIT_FILE.exists():
        systemctl("disable", "--now", UNIT_NAME)
        UNIT_FILE.unlink()
        systemctl("daemon-reload")
    monitor.PAUSED_FILE.unlink(missing_ok=True)  # without a service, hooks deliver alerts themselves


def cmd_service(args) -> None:
    if args.action == "install":
        install_service()
        print("✓ Service installed and running. It starts by itself when you log in.")
    elif args.action == "uninstall":
        remove_service()
        print("✓ Service removed. Alerts still work; Claude Code's hooks now send them directly.")
    elif args.action in ("start", "restart"):
        service_action(args.action, UNIT_NAME)
        wait_for_service()
        print("✓ Service running. Alerts are on.")
    elif args.action == "stop":
        monitor.PAUSED_FILE.touch()  # tells the hooks that alerts are off on purpose
        try:
            service_action("stop", UNIT_NAME)
        except Problem:
            monitor.PAUSED_FILE.unlink(missing_ok=True)
            raise
        print("✓ Service stopped. Alerts are off until you start it or log in again.")
    elif args.action == "status":
        state = systemctl("is-active", UNIT_NAME).stdout.strip() or "unavailable" if UNIT_FILE.exists() else "not installed"
        login = systemctl("is-enabled", UNIT_NAME).stdout.strip() if UNIT_FILE.exists() else "-"
        hooks = load_settings().get("hooks", {})
        ours = sum(any(is_our_hook(h) for g in hooks.get(e, []) for h in g.get("hooks", [])) for e in HOOK_EVENTS)
        print(f"Service:        {state}")
        print(f"Start at login: {login}")
        print(f"Claude hooks:   {ours} of {len(HOOK_EVENTS)}")
        print(f"Bell ringing:   {'yes' if monitor.running_ringer_pid() else 'no'}")
        print(f"Version:        {monitor.VERSION}")
        if state != "active" and ours and not monitor.PAUSED_FILE.exists():
            print("Alerts are on: without the service, the Claude hooks send them directly.")
        if state != "active":
            raise SystemExit(3)
    elif args.action == "logs":
        if not monitor.LOG_FILE.exists():
            raise Problem("There is no log yet.")
        subprocess.run(["tail", "-n", "40", *(["-f"] if args.follow else []), str(monitor.LOG_FILE)])


# ---------------------------------------------------------------- install / uninstall

def copy_program() -> None:
    if SOURCE_DIR == APP_DIR:
        return
    APP_DIR.mkdir(parents=True, exist_ok=True)
    for name in PROGRAM_FILES:
        temp = APP_DIR / f".{name}.new"
        shutil.copyfile(SOURCE_DIR / name, temp)
        temp.chmod(0o755 if name == "claude-monitor" else 0o644)
        temp.replace(APP_DIR / name)


def link_command() -> None:
    target = APP_DIR / "claude-monitor"
    COMMAND.parent.mkdir(parents=True, exist_ok=True)
    if COMMAND.is_symlink():
        COMMAND.unlink()
    elif COMMAND.exists():
        raise Problem(f"{COMMAND} already exists and is not part of Claude Monitor.")
    COMMAND.symlink_to(target)


def cmd_install(args) -> None:
    if COMMAND.exists() and not COMMAND.is_symlink():
        raise Problem(f"{COMMAND} already exists and is not part of Claude Monitor.")
    settings = load_settings()  # fails early, before anything is changed
    config = default_config()
    given = {"id": args.id, "display-name": args.name, "bot-token": args.bot_token, "chat-id": args.chat_id}
    config.update({k: check_value(k, v) for k, v in given.items() if v is not None})
    if not args.yes and sys.stdin.isatty() and any(given[name] is None for name in MAIN_SETTINGS):
        print("Claude Monitor setup. Press Enter to keep the value in [brackets].")
        for name in MAIN_SETTINGS:
            if given[name] is None:
                config[name] = ask(name, config.get(name, ""))
    missing = [name for name in ("bot-token", "chat-id") if not config.get(name)]
    if missing:
        raise Problem(f"Missing: {', '.join('--' + m for m in missing)}")
    check_telegram(config)

    copy_program()
    link_command()
    print(f"✓ Program installed in {monitor.short_path(str(APP_DIR))}")
    write_config(config)
    print(f"✓ Settings saved in {monitor.short_path(str(monitor.CONFIG_FILE))}")
    save_settings(settings, with_our_hooks(settings))
    if LEGACY_SCRIPT.exists():
        # Claude sessions that are already open may still call the old script.
        LEGACY_SCRIPT.write_text("# Forwards to Claude Monitor, for sessions opened before it was upgraded.\n"
                                 "import os, sys\n"
                                 f"app = {str(APP_DIR / 'monitor.py')!r}\n"
                                 "if os.path.exists(app):\n"
                                 "    os.execv('/usr/bin/python3', ['/usr/bin/python3', app, *sys.argv[1:]])\n")
    print("✓ Claude Code hooks added")
    if args.no_service or service_problem():
        remove_service()
        why = "" if args.no_service else " (this login has no systemd user session)"
        print(f"- No background service{why}. Alerts still work: the Claude Code hooks send them directly")
    else:
        install_service()
        print("✓ Service running, and starts by itself when you log in")
    if str(COMMAND.parent) not in os.environ.get("PATH", "").split(":"):
        if os.getuid() == 0:  # root's login files do not add ~/.local/bin
            print("! To use the short command claude-monitor, run this once and open a new terminal:\n"
                  "  echo 'export PATH=\"$HOME/.local/bin:$PATH\"' >> ~/.bashrc")
        else:
            print("! Log out and back in once so your terminal finds the claude-monitor command.")
    if os.getuid() == 0:
        print("! Installed for root: only Claude Code sessions run by root send alerts.\n"
              "  If you run Claude Code as another user, log in as that user and install again without sudo.")
    command = "claude-monitor" if shutil.which("claude-monitor") else monitor.short_path(str(COMMAND))
    print(f"\nDone. Send a test alert with: {command} test")


def cmd_uninstall(args) -> None:
    settings = load_settings()
    save_settings(settings, without_our_hooks(settings))
    remove_service()
    monitor.stop_ringer(monitor.signal.SIGTERM)
    if COMMAND.is_symlink():
        COMMAND.unlink()
    LEGACY_SCRIPT.unlink(missing_ok=True)
    for name in PROGRAM_FILES:
        (APP_DIR / name).unlink(missing_ok=True)
    if APP_DIR.exists() and not any(APP_DIR.iterdir()):
        APP_DIR.rmdir()
    print("✓ Claude Monitor removed.")
    if args.purge:
        monitor.CONFIG_FILE.unlink(missing_ok=True)
        print("✓ Settings and bot token deleted.")
    else:
        print(f"  Settings and log kept in {monitor.short_path(str(monitor.LOG_DIR))} "
              "(--purge also deletes the settings and bot token).")


# ---------------------------------------------------------------- other commands

def cmd_config(args) -> None:
    config = {**default_config()}
    if args.action == "set":
        if args.name is None or args.value is None:
            raise Problem(f"Usage: claude-monitor config set NAME VALUE   (names: {', '.join(SETTINGS_KEYS)})")
        config[args.name] = check_value(args.name, args.value)
        if args.name in ("bot-token", "chat-id") and config.get("bot-token") and config.get("chat-id"):
            check_telegram(config)
        write_config(config)
        print(f"✓ {args.name} = {shown(args.name, config[args.name])}   (active from the next alert)")
    elif args.action == "edit":
        print("Press Enter to keep the value in [brackets].")
        for name in SETTINGS_KEYS:
            config[name] = ask(name, config.get(name, ""))
        check_telegram(config)
        write_config(config)
        print("✓ Saved. Active from the next alert.")
    else:
        for name in SETTINGS_KEYS:
            print(f"{name + ':':15} {shown(name, config.get(name, '')) or '(not set)'}")


def cmd_test(_args) -> None:
    if not read_config().get("bot-token"):
        raise Problem("Not set up yet. Run: claude-monitor install")
    if monitor.PAUSED_FILE.exists():
        raise Problem("The service is stopped, so alerts are off. Run: claude-monitor service start")
    event = {"hook_event_name": "Notification", "notification_type": "agent_needs_input", "cwd": os.getcwd(),
             "session_id": "test", "message": "Test alert from claude-monitor. Tap Seen to stop the bell."}
    if not monitor.send_to_service(event):
        monitor.start_worker(event)
    print("✓ Test alert sent. Stop the bell with the Seen button in Telegram, the desktop notification,\n"
          "  or: claude-monitor stop-bell")


def cmd_stop_bell(_args) -> None:
    print("✓ Bell stopped." if monitor.stop_ringer(monitor.signal.SIGTERM) else "No bell is ringing.")


def main() -> int:
    parser = argparse.ArgumentParser(prog="claude-monitor",
                                     description="Bell, desktop and Telegram alerts for Claude Code.")
    parser.add_argument("--version", action="version", version=f"claude-monitor {monitor.VERSION}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p = commands.add_parser("install", help="install or upgrade, and set up the service")
    p.add_argument("--id", help="short ID for this person or computer")
    p.add_argument("--name", help="display name shown in alerts")
    p.add_argument("--bot-token", help="Telegram bot token")
    p.add_argument("--chat-id", help="Telegram chat ID")
    p.add_argument("-y", "--yes", action="store_true", help="do not ask; use the options given and the defaults")
    p.add_argument("--no-service", action="store_true", help="do not install the background service")
    p.set_defaults(run=cmd_install)

    p = commands.add_parser("service", help="control the background service")
    p.add_argument("action", nargs="?", default="status",
                   choices=["status", "start", "stop", "restart", "logs", "install", "uninstall"])
    p.add_argument("-f", "--follow", action="store_true", help="with logs: keep showing new lines")
    p.set_defaults(run=cmd_service)

    p = commands.add_parser("config", help="show or change settings")
    p.add_argument("action", nargs="?", default="show", choices=["show", "set", "edit"])
    p.add_argument("name", nargs="?", choices=list(SETTINGS_KEYS), metavar="NAME", help=", ".join(SETTINGS_KEYS))
    p.add_argument("value", nargs="?", metavar="VALUE")
    p.set_defaults(run=cmd_config)

    p = commands.add_parser("test", help="send a test alert")
    p.set_defaults(run=cmd_test)
    p = commands.add_parser("stop-bell", help="silence the bell that is ringing now")
    p.set_defaults(run=cmd_stop_bell)
    p = commands.add_parser("uninstall", help="remove the program, hooks and service")
    p.add_argument("--purge", action="store_true", help="also delete the settings and bot token")
    p.set_defaults(run=cmd_uninstall)

    args = parser.parse_args()
    try:
        args.run(args)
    except Problem as problem:
        print(f"✗ {problem}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled.", file=sys.stderr)
        return 130
    return 0
