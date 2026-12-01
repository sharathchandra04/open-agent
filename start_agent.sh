#!/usr/bin/env bash
# start_agent.sh — start the open-agent with Telegram prompts, forever.
#
# One command on WSL Ubuntu:
#   bash start_agent.sh               start detached (tmux session)
#   bash start_agent.sh --foreground  start in this terminal
#
# This script never asks for secrets. It reads .env in this folder.
# First time, create .env from the template and fill in your values:
#   cp .env.example .env
#   nano .env     # GROQ_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
#   bash start_agent.sh
# If anything is missing or still a placeholder, the script says
# exactly what to fix and exits — nothing starts half-configured.
#
# Then the Telegram bot polls forever: each message you send becomes
# one agent task in the agent's Python PTY terminal, and the reply
# comes back in the same chat. Crashes restart after 5s
# (run_forever.sh). Logs: logs/forever-YYYY-MM-DD.log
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

# --- read .env (never ask) ----------------------------------------------
get_env() { grep -E "^$1=." .env 2>/dev/null | tail -1 | cut -d= -f2-; }

have() {  # var — set in environment or .env, and not a template placeholder
  local v="${!1:-}"
  [ -z "$v" ] && v="$(get_env "$1")"
  case "$v" in ""|*xxxx*|your-*|*-here|987654321|123456789|123456) return 1 ;; *) return 0 ;; esac
}

show_format() {
  cat <<'EOF'
Expected .env format (template: .env.example — copy it and fill in):

  GROQ_API_KEY=your-groq-api-key-here      free key: console.groq.com -> API Keys
  TELEGRAM_BOT_TOKEN=your-telegram-bot-token-here  from @BotFather -> /newbot
  TELEGRAM_CHAT_ID=your-chat-id-here        from @userinfobot (your numeric id)

Optional lines: TELEGRAM_SECRET=<passphrase>  MODEL=<model override>
EOF
}

echo "== open-agent start (Telegram mode) =="

if [ ! -f ".env" ]; then
  echo "No .env found in $REPO_DIR."
  echo "Create it:  cp .env.example .env   then fill in your values."
  echo ""
  show_format
  exit 1
fi

missing=()
have GROQ_API_KEY || missing+=("GROQ_API_KEY")
have TELEGRAM_BOT_TOKEN || missing+=("TELEGRAM_BOT_TOKEN")
if ! have TELEGRAM_CHAT_ID && ! have TELEGRAM_USER_ID; then
  missing+=("TELEGRAM_CHAT_ID")
fi

if [ "${#missing[@]}" -gt 0 ]; then
  echo ".env is missing (or still has template placeholders for):"
  for m in "${missing[@]}"; do echo "  - $m"; done
  echo ""
  show_format
  echo ""
  echo "Fill those in .env and re-run:  bash start_agent.sh"
  exit 1
fi

chmod 600 .env
echo ".env complete (GROQ_API_KEY, TELEGRAM_BOT_TOKEN, chat allowlist)."
echo "Starting the agent..."
echo "Then open Telegram, find your bot, and send it a task —"
echo "for example:  Say hello with the hello tool."
echo ""

if [ "${1:-}" = "--foreground" ]; then
  exec bash run_forever.sh
else
  exec bash run_forever.sh --tmux
fi
