#!/bin/bash
# Install or upgrade Claude Monitor.
#
#   ./install.sh                   asks for every setting
#   ./install.sh pc-2 "PC 2"       sets the ID and display name
#
# Do not write your bot token in this file. To reuse a bot without typing it, put a
# private file named defaults.env next to this script (git ignores it):
#
#   CLAUDE_MONITOR_TELEGRAM_TOKEN=your bot token
#   CLAUDE_MONITOR_TELEGRAM_CHAT_ID=your chat ID
set -e
cd "$(dirname "$0")"
options=()
if [ -n "$1" ]; then options+=(--id "$1"); fi
if [ -n "$2" ]; then options+=(--name "$2"); fi
exec ./claude-monitor install "${options[@]}" "${@:3}"
