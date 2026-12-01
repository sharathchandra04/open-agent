#!/usr/bin/env bash
# start_agent.sh — start the open-agent with Telegram prompts, forever.
#
# One command on WSL Ubuntu:
#   bash start_agent.sh               start detached (tmux session)
#   bash start_agent.sh --foreground  start in this terminal
#
# First run: asks once for anything missing in .env — your free Groq
# key, the Telegram bot token (from @BotFather), and your Telegram
# chat id (from @userinfobot) — and saves them to .env (git-ignored,
# chmod 600). Later runs skip straight to starting.
#
# Then it hands over to run_forever.sh: the Telegram bot polls forever,
# each message you send becomes one agent task running in the agent's
# Python PTY terminal, and the reply comes back in the same chat.
# If the bot crashes it restarts itself after 5s. Logs go to
# logs/forever-YYYY-MM-DD.log.
#
# Watch:  tmux attach -t open-agent
# Stop:   tmux kill-session -t open-agent
#
# WSL note: Windows sleep pauses WSL and the agent. Keep the laptop
# plugged in and set "Make my device sleep after" to Never while
# plugged in. "Turn my screen off after" can stay at 30 minutes —
# screen-off is harmless.
set -uo pipefail

# --- find the repo ----------------------------------------------------
if [ -f "./agent.py" ] && [ -f "./supervisor.py" ]; then
  REPO_DIR="$(pwd)"
elif [ -d "$HOME/open-agent" ]; then
  REPO_DIR="$HOME/open-agent"
else
  echo "open-agent repo not found. Run setup_open_agent.sh first."
  exit 1
fi
cd "$REPO_DIR"

if [ ! -x ".venv/bin/python" ]; then
  echo "Virtual environment missing — running setup_open_agent.sh first..."
  bash setup_open_agent.sh || exit 1
fi

# --- .env completion ----------------------------------------------------
touch .env
chmod 600 .env

get_env() { grep -E "^$1=." .env 2>/dev/null | tail -1 | cut -d= -f2-; }

set_env() {  # key value — replace any existing line, then append
  grep -v "^$1=" .env > .env.tmp || true
  mv .env.tmp .env
  printf '%s=%s\n' "$1" "$2" >> .env
  chmod 600 .env
}

ask_secret() {  # VAR "prompt" "help line"...
  local var="$1" prompt="$2"
  shift 2
  if [ -n "${!var:-}" ]; then set_env "$var" "${!var}"; return; fi
  if [ -n "$(get_env "$var")" ]; then return; fi
  echo ""
  local line
  for line in "$@"; do echo "$line"; done
  printf '%s: ' "$prompt"
  local value=""
  read -r -s value || true
  echo ""
  if [ -z "$value" ]; then
    echo "$var is required — re-run this script when you have it."
    exit 1
  fi
  set_env "$var" "$value"
  echo "Saved $var to .env."
}

ask_plain() {  # VAR "prompt" "help line"...
  local var="$1" prompt="$2"
  shift 2
  if [ -n "${!var:-}" ]; then set_env "$var" "${!var}"; return; fi
  if [ -n "$(get_env "$var")" ]; then return; fi
  echo ""
  local line
  for line in "$@"; do echo "$line"; done
  printf '%s: ' "$prompt"
  local value=""
  read -r value || true
  if [ -z "$value" ]; then
    echo "$var is required — re-run this script when you have it."
    exit 1
  fi
  set_env "$var" "$value"
  echo "Saved $var to .env."
}

echo "== open-agent start (Telegram mode) =="

ask_secret GROQ_API_KEY "GROQ_API_KEY (hidden input)" \
  "Free Groq key (no card needed): https://console.groq.com -> API Keys -> Create API Key"

ask_secret TELEGRAM_BOT_TOKEN "TELEGRAM_BOT_TOKEN (hidden input)" \
  "Telegram bot token: in Telegram, talk to @BotFather -> /newbot -> copy the token it gives you."

ask_plain TELEGRAM_CHAT_ID "TELEGRAM_CHAT_ID" \
  "Your Telegram chat id: message @userinfobot on Telegram and it replies with your id."

echo ""
echo "Settings complete. Starting the agent..."
echo "Then open Telegram, find your bot, and send it a task —"
echo "for example:  Say hello with the hello tool."
echo ""

if [ "${1:-}" = "--foreground" ]; then
  exec bash run_forever.sh
else
  exec bash run_forever.sh --tmux
fi
