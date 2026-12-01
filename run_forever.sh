#!/usr/bin/env bash
# run_forever.sh — keep the open-agent running forever on WSL Ubuntu.
#
# Two modes, picked automatically:
#
#   1. Telegram mode — if TELEGRAM_BOT_TOKEN is set (in .env or the
#      environment), the Telegram bot runs forever. Message the bot from
#      your phone; each message becomes one agent task, replies come
#      back in the same chat. Needs TELEGRAM_CHAT_ID too (see below).
#
#   2. Prompts-watcher mode — otherwise this script watches prompts.txt
#      forever. Add a line any time (one prompt per line); it runs once,
#      in order, then the script waits for the next new line. Finished
#      prompts are remembered in .prompts_done (by line hash), so a
#      prompt never runs twice. The same exact line twice also runs
#      once — tweak the wording to run it again. To retry a failed
#      prompt, delete its hash line from .prompts_done (failures are
#      logged in runs/<date-time>/summary.txt).
#
# Either mode restarts itself after a crash (5s pause) and logs to
# logs/forever-YYYY-MM-DD.log. Ctrl+C stops it cleanly.
#
# Run it:
#   bash run_forever.sh            foreground (Ctrl+C stops)
#   bash run_forever.sh --tmux     detached tmux session "open-agent"
#     attach:  tmux attach -t open-agent
#     detach:  Ctrl+B then D
#     stop:    tmux kill-session -t open-agent
#
# Telegram setup (one time):
#   1. In Telegram, talk to @BotFather -> /newbot -> copy the token.
#   2. Get your chat id from @userinfobot.
#   3. Add both to .env in this folder:
#        TELEGRAM_BOT_TOKEN=123456:ABC...
#        TELEGRAM_CHAT_ID=123456789
#      (.env is git-ignored; the token never goes to GitHub.)
#
# WSL note: WSL stops when Windows sleeps, and so does the agent. Keep
# the laptop plugged in and set sleep to "Never" while plugged in
# (Windows Settings -> System -> Power), or run in a Windows terminal:
#   powercfg /change standby-timeout-ac 0
set -uo pipefail

STOP=0
trap 'STOP=1' INT TERM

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

PY=".venv/bin/python"
if [ ! -x "$PY" ]; then
  echo ".venv not found in $REPO_DIR — run setup_open_agent.sh first."
  exit 1
fi

# --- tmux relaunch ------------------------------------------------------
if [ "${1:-}" = "--tmux" ]; then
  if [ -n "${TMUX:-}" ]; then
    echo "Already inside tmux — running in the foreground."
  elif command -v tmux >/dev/null 2>&1; then
    SCRIPT="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
    if tmux has-session -t open-agent 2>/dev/null; then
      echo "tmux session 'open-agent' is already running."
      echo "Attach:  tmux attach -t open-agent"
      exit 0
    fi
    tmux new-session -d -s open-agent "bash '$SCRIPT'"
    echo "Agent started in tmux session 'open-agent' (repo: $REPO_DIR)."
    echo "Attach:  tmux attach -t open-agent    (detach: Ctrl+B then D)"
    echo "Stop:    tmux kill-session -t open-agent"
    echo "Logs:    $REPO_DIR/logs/forever-$(date +%F).log"
    exit 0
  else
    echo "tmux not installed (sudo apt install -y tmux) — running in the foreground."
  fi
fi

# --- environment --------------------------------------------------------
# telegram_bot.py reads its settings from the environment, so load .env.
if [ -f ".env" ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

mkdir -p logs
LOG="logs/forever-$(date +%F).log"
log() { echo "[$(date '+%F %T')] $*" | tee -a "$LOG"; }

nap() {  # sleep that still honours Ctrl+C promptly
  sleep "$1" & wait $! 2>/dev/null || true
}

# --- mode 1: Telegram bot ------------------------------------------------
if [ -n "${TELEGRAM_BOT_TOKEN:-}" ]; then
  if [ -z "${TELEGRAM_CHAT_ID:-}" ] && [ -z "${TELEGRAM_USER_ID:-}" ]; then
    echo "TELEGRAM_BOT_TOKEN is set but TELEGRAM_CHAT_ID is not."
    echo "Get your chat id from @userinfobot on Telegram, then add to .env:"
    echo "  TELEGRAM_CHAT_ID=your-chat-id"
    exit 1
  fi
  log "Mode: Telegram bot (message your bot to give the agent tasks)."
  [ "${DRY_RUN:-0}" = "1" ] && { log "DRY_RUN: would start telegram_bot.py now."; exit 0; }
  while [ "$STOP" -eq 0 ]; do
    log "Starting telegram_bot.py ..."
    "$PY" telegram_bot.py >>"$LOG" 2>&1
    code=$?
    [ "$STOP" -eq 1 ] && break
    log "Bot exited (code $code). Restarting in 5s ..."
    nap 5
  done
  log "Stopped."
  exit 0
fi

# --- mode 2: prompts watcher ----------------------------------------------
PROMPTS="prompts.txt"
DONE=".prompts_done"
PENDING=".pending_prompts.txt"
POLL="${POLL_SECONDS:-30}"

if [ ! -f "$PROMPTS" ]; then
  cat > "$PROMPTS" <<'EOF'
# One prompt per line. Lines starting with # and blank lines are skipped.
# Add a line any time — run_forever.sh picks it up and runs it once.
Say hello with the hello tool.
EOF
fi
touch "$DONE"

hash_line() { printf '%s' "$1" | md5sum | cut -d' ' -f1; }

log "Mode: prompts watcher (checking $PROMPTS every ${POLL}s)."
log "Add a line to $PROMPTS any time; it runs once, in order."
while [ "$STOP" -eq 0 ]; do
  pending=()
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line#"${line%%[![:space:]]*}"}"   # trim leading space
    line="${line%"${line##*[![:space:]]}"}"   # trim trailing space
    [ -z "$line" ] && continue
    case "$line" in \#*) continue ;; esac
    if ! grep -qx "$(hash_line "$line")" "$DONE"; then
      pending+=("$line")
    fi
  done < "$PROMPTS"

  if [ "${#pending[@]}" -gt 0 ]; then
    log "${#pending[@]} new prompt(s) found:"
    for p in "${pending[@]}"; do log "  - $p"; done
    if [ "${DRY_RUN:-0}" = "1" ]; then
      log "DRY_RUN: would run them now via run_prompts.py."
      exit 0
    fi
    printf '%s\n' "${pending[@]}" > "$PENDING"
    "$PY" run_prompts.py "$PENDING" >>"$LOG" 2>&1
    code=$?
    for p in "${pending[@]}"; do hash_line "$p" >> "$DONE"; done
    rm -f "$PENDING"
    if [ "$code" -eq 0 ]; then
      log "Batch done. Per-prompt logs: runs/<date-time>/ (summary.txt)."
    else
      log "Batch finished with failures (code $code) — see runs/<date-time>/summary.txt."
      log "To retry a prompt: delete its hash from $DONE, or re-add it with tweaked wording."
    fi
  elif [ "${DRY_RUN:-0}" = "1" ]; then
    log "DRY_RUN: no new prompts."
    exit 0
  fi

  [ "$STOP" -eq 1 ] && break
  nap "$POLL"
done
log "Stopped."
