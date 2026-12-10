# Claude Monitor

Get told when Claude Code finishes a long task or needs you. Claude Monitor rings a bell, shows a desktop notification and sends a Telegram message. The bell repeats until you acknowledge it. When Claude delivers a zip file, the file is sent to Telegram too.

Needs Ubuntu 22.04 or newer (desktop), Claude Code, and a Telegram bot.

## Install

1. In Telegram, open **@BotFather**, send `/newbot` and copy the bot token. Skip this if you were given a bot to use.
2. Open your bot, press **Start** and send it a message.
3. Get your chat ID: open `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and look for `"chat":{"id":...}`.
4. Download and install:

```bash
git clone https://github.com/josephstaley/claude-monitor.git
cd claude-monitor
./install.sh
```

The installer asks for four settings. Press Enter to keep the value shown in brackets.

| Setting | Meaning | Default |
| --- | --- | --- |
| ID | Short ID for this person or computer, shown in every alert | user name and computer name |
| Display name | Name shown in every alert | user name |
| Telegram bot token | The bot that sends the alerts | the current bot, if one is set up or included |
| Telegram chat ID | The chat that receives the alerts | the current chat, if one is set up or included |

Then send yourself a test alert:

```bash
claude-monitor test
```

To install without questions:

```bash
./claude-monitor install --yes --id pc-1 --name "Office PC" --bot-token TOKEN --chat-id CHAT_ID
```

If a package is missing: `sudo apt install python3 python3-gi libnotify-bin pipewire-bin`.

Install as the user who runs Claude Code, without `sudo`. Each user's alerts are set up separately.

### On a server

Without a desktop or speakers, you get the Telegram alerts only. If your login has no systemd user session (common in a `root` shell), the installer skips the background service and Claude Code's hooks send the alerts directly. Nothing else changes.

To upgrade, run `git pull` and then `./install.sh` again. Your settings are kept.

To set up several computers with the same bot, put the token and chat ID in a private `defaults.env` file next to `install.sh` (the script explains the format), then run `./install.sh pc-2 "PC 2"` on each one with its own ID and name. Never write the token into `install.sh` or commit it.

## Commands

| Command | What it does |
| --- | --- |
| `claude-monitor service status` | Show whether the service and the Claude Code hooks are active |
| `claude-monitor service stop` / `start` / `restart` | Turn alerts off / on / restart |
| `claude-monitor service logs -f` | Follow the log |
| `claude-monitor service install` / `uninstall` | Add or remove only the background service |
| `claude-monitor config` | Show the settings (the token is partly hidden) |
| `claude-monitor config set NAME VALUE` | Change one setting |
| `claude-monitor config edit` | Go through all settings |
| `claude-monitor test` | Send a test alert |
| `claude-monitor stop-bell` | Silence the bell |
| `claude-monitor uninstall` | Remove the program, hooks and service. Add `--purge` to delete the settings and token too |

Setting names: `id`, `display-name`, `bot-token`, `chat-id`, `alerts`, `bell-interval`. Changes apply from the next alert.

## Which alerts you get

| `alerts` | You are alerted about |
| --- | --- |
| `final` (default) | 🎉 a finished task (a zip was delivered), and anything that needs you: approvals, questions, failures, usage-limit and login problems |
| `all` | The above, plus every finished turn, idle reminders, background agents finishing, and sessions starting and ending |

A task counts as finished when Claude's last reply names a `.zip` file that exists and that was either changed during that turn or whose sha256 is in the reply. Each file is sent once, even if it is mentioned again or has a copy under another name. Telegram bots can send files up to 50 MB; for a bigger file the alert shows where it is.

## Stopping the bell

- **Telegram:** tap **✅ Seen – stop bell**, or reply to the alert
- **Desktop:** click or dismiss the notification
- **Claude Code:** send your next prompt
- **Terminal:** `claude-monitor stop-bell`

Stopping the bell never cancels the Telegram message or the file. On one computer, a newer alert replaces the one that is ringing.

## Several people or computers, one bot

Give each one its own ID and display name. Every alert shows who it is from, and each **Seen** button stops only its own bell. This can take up to about 20 seconds when several bells ring at once.

All of them must run version 1.0.0 or newer. Older versions, or another program reading the same bot's messages, can swallow button taps.

## Privacy

Alerts contain your prompts, Claude's replies, commands waiting for approval and finished zip files. They go through Telegram to the chat you set, and everyone in that chat can see them. Before installing, the installer shows which bot and chat will be used.

Anyone who has the bot token can control the bot. Keep it out of public repositories and public downloads. If it leaks, send `/revoke` to @BotFather and run `claude-monitor config set bot-token NEW_TOKEN`.

## Files

| Path | Contents |
| --- | --- |
| `~/.claude/monitor/config.env` | Settings, readable only by you |
| `~/.claude/monitor/monitor.log` | Log |
| `~/.local/share/claude-monitor/` | Program |
| `~/.config/systemd/user/claude-monitor.service` | Service |
| `~/.claude/settings.json` | Claude Code settings; the installer adds its hooks and saves a backup first |

## Building a release

`./build.py` creates `dist/claude-monitor-VERSION.tar.gz` without any bot token. This is the one to publish.

`./build.py --with-bot` creates a `-PRIVATE` archive that uses this computer's bot and chat as the defaults. Share it only with people you trust with the bot.
