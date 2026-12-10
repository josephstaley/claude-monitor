#!/usr/bin/python3
"""Build the release archive in dist/.

  ./build.py             archive without any bot: each user enters their own
  ./build.py --with-bot  archive whose default bot and chat are this computer's. PRIVATE: anyone
                         who has this archive can read the bot token and control the bot.
"""
import hashlib
import io
import re
import sys
import tarfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FILES = {"claude-monitor": 0o755, "cli.py": 0o644, "monitor.py": 0o644, "bell.wav": 0o644, "README.md": 0o644}
KEYS = ("CLAUDE_MONITOR_TELEGRAM_TOKEN", "CLAUDE_MONITOR_TELEGRAM_CHAT_ID")

with_bot = "--with-bot" in sys.argv[1:]
version = re.search(r'^VERSION = "(.+)"', (ROOT / "monitor.py").read_text(), re.M).group(1)
name = f"claude-monitor-{version}" + ("-PRIVATE" if with_bot else "")
contents = {f: ((ROOT / f).read_bytes(), mode) for f, mode in FILES.items()}

if with_bot:
    config = (Path.home() / ".claude" / "monitor" / "config.env").read_text().splitlines()
    lines = [line for line in config if line.split("=", 1)[0] in KEYS]
    if len(lines) != len(KEYS):
        sys.exit("This computer has no bot token and chat ID to bundle.")
    contents["defaults.env"] = ("\n".join(lines).encode() + b"\n", 0o600)
    if (ROOT / "install.sh").exists():
        contents["install.sh"] = ((ROOT / "install.sh").read_bytes(), 0o700)
else:
    for f, (data, _) in contents.items():
        if re.search(rb"\d{8,}:[A-Za-z0-9_-]{30,}", data):
            sys.exit(f"{f} contains a bot token; not building a public archive.")

(ROOT / "dist").mkdir(exist_ok=True)
archive = ROOT / "dist" / f"{name}.tar.gz"
archive.unlink(missing_ok=True)
archive.touch(mode=0o600 if with_bot else 0o644)
with tarfile.open(archive, "w:gz") as tar:
    for f, (data, mode) in contents.items():
        info = tarfile.TarInfo(f"{name}/{f}")
        info.size, info.mode, info.mtime = len(data), mode, int(time.time())
        tar.addfile(info, io.BytesIO(data))
print(f"{archive}\nsha256 {hashlib.sha256(archive.read_bytes()).hexdigest()}")
