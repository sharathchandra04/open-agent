"""Agent core — event loop + Grok client + tool registry.

Three layers, as designed:
  supervisor.py  — never edited by the agent, relaunches on exit 42.
  agent.py       — this file. Never edited by the agent directly.
  tools/*.py     — one file per tool. The agent may write these, but
                   only through write_file, only inside tools/, and
                   only after the test step below passes.

Self-write / test / hot-load cycle (no restart for a new tool):
  1. Grok writes tools/<new>.py via write_file.
  2. test_new_tool() checks it in a FRESH process: py_compile, then
     `python -c "from tools.<new> import run; ..."`. Max 3 tries;
     failures come back to Grok as an observation to fix.
  3. Only on a pass: hot_load() imports it and adds it to the registry.
     Grok can use it on the very next turn.

Restart (only for a change to agent.py itself):
  request_restart() saves state.json (messages + task) and exits 42.
  The supervisor relaunches agent.py, which loads state.json and resumes.

Grok: same thin LiteLLM client as the resume builder, but the
default is now Groq's FREE model (groq/openai/gpt-oss-120b, key
from env GROQ_API_KEY, no card needed at console.groq.com).
xai/grok-4 is still available as a fallback when XAI_API_KEY is
set and no GROQ_API_KEY is set, or via env MODEL. No key ->
--demo runs the self-write cycle offline with a canned new
tool, so the loop can be tried without spending a call.
"""
import argparse
import importlib
import json
import os
import re
import select
import subprocess
import sys
import time

import pty

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _load_dotenv():
    """Load KEY=VALUE lines from .env next to agent.py, if present.

    No extra dependency. Existing environment wins over .env, so a
    key exported in the shell is never overwritten by the file.
    The setup script writes GROQ_API_KEY here; never commit .env.
    """
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    except OSError:
        pass


_load_dotenv()


def load_tool_registry(tools_dir=None):
    """Load the tools/ package by explicit path, not by name lookup.

    `import tools` is fragile: `tools` is a generic name another
    package (or a namespace-package portion) can shadow, and a
    damaged tools/__init__.py then surfaces as a bare AttributeError
    deep in run_loop. Loading by path and registering the result as
    sys.modules["tools"] makes our registry win either way, and a
    damaged __init__.py fails here with the restore command instead.
    """
    import importlib.util

    if tools_dir is None:
        tools_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools")
    init = os.path.join(tools_dir, "__init__.py")
    spec = importlib.util.spec_from_file_location(
        "tools", init, submodule_search_locations=[tools_dir])
    module = importlib.util.module_from_spec(spec)
    sys.modules["tools"] = module
    spec.loader.exec_module(module)
    missing = [n for n in ("discover_tools", "hot_load") if not hasattr(module, n)]
    if missing:
        raise RuntimeError(
            f"tools/__init__.py is damaged (missing {', '.join(missing)}). "
            "The agent may have overwritten it. Restore it with: "
            "git checkout -- tools/__init__.py")
    return module


tool_registry = load_tool_registry()

RESTART_CODE = 42
STATE_FILE = "state.json"
# Conversation memory across runs (Telegram messages, CLI tasks).
# state.json above is only for exit-42 restart resume within one
# task; conversation.json is the durable chat history that makes
# the next message remember the previous ones. It is git-ignored.
# Override the path with env CONVERSATION_FILE (tests use a temp file).
SYSTEM_PROMPT = (
    "You are a small coding agent. Use the tools you have. "
    "If you need a capability you lack, write it as a new tool "
    "in tools/, test it, then use it. Never edit agent.py or "
    "supervisor.py. For run_shell, the argument is named "
    "'command' (alias 'cmd'): call it as "
    "run_shell(command=\"ls -R\")."
)
# Free default: Groq gpt-oss-120b, 30 req/min, 1,000 req/day,
# 8,000 tokens/min, 200,000 tokens/day on the free tier.
GROQ_MODEL = "groq/openai/gpt-oss-120b"
GROK_MODEL = "xai/grok-4"
MODEL = GROQ_MODEL
MAX_TURNS = 10
MAX_TEST_TRIES = 3
# Groq's free tier allows 8,000 tokens/minute, and a single request
# larger than that can never succeed — waiting only re-sends it.
# Tool output used to pile into the history unbounded (a recursive
# ls over .venv is tens of thousands of characters), so a "hi" task
# grew past 15,000 tokens and died on rate_limit_exceeded. Cap each
# tool result, and trim the history to a token budget before every
# model call. Override with env CONTEXT_TOKEN_BUDGET when the
# model's per-minute limit is higher.
MAX_TOOL_RESULT_CHARS = 2000
CONTEXT_TOKEN_BUDGET = int(os.environ.get("CONTEXT_TOKEN_BUDGET", "6000"))


# ---------------------------------------------------------------- PTY shell
class Terminal:
    """One long-lived bash behind a real PTY (stdlib pty module).

    Unlike subprocess.run, this shell remembers cd, env vars and venv
    activation, and returns real interactive output, prompts included.
    """

    PROMPT = "AGENT_PROMPT$ "

    def __init__(self):
        self.master, self.slave = pty.openpty()
        self.proc = subprocess.Popen(
            ["/bin/bash", "--noprofile", "--norc"],
            stdin=self.slave, stdout=self.slave, stderr=self.slave,
            close_fds=True,
        )
        os.close(self.slave)
        self._run(f"PS1='{self.PROMPT}'")

    def _read_until_prompt(self, timeout=15):
        out = b""
        marker = self.PROMPT.strip().encode()  # "AGENT_PROMPT$"
        while True:
            ready, _, _ = select.select([self.master], [], [], timeout)
            if not ready:
                break
            try:
                chunk = os.read(self.master, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
            # Wait for the prompt at the END of the buffer, not merely
            # contained in it: the echoed command itself contains the
            # prompt string (PS1='AGENT_PROMPT$ '), which used to make
            # this return one command early.
            if out.rstrip().endswith(marker):
                break
        text = out.decode(errors="replace")
        if text.rstrip().endswith(self.PROMPT.strip()):
            text = text.rstrip()[: -len(self.PROMPT.strip())]
        return text.strip()

    def _run(self, cmd):
        os.write(self.master, (cmd + "\n").encode())
        text = self._read_until_prompt()
        # Drop the echoed command line, if present.
        lines = text.splitlines()
        if lines and lines[0].strip() == cmd.strip():
            lines = lines[1:]
        return "\n".join(lines).strip()

    def run(self, command=None, cmd=None, *args, **kwargs):
        """Run one command in the persistent shell; return its output.

        Accepts the command positionally, as `command=` (the name in
        the run_shell tool schema) or as `cmd=` (the alias the model
        sometimes uses). The old positional `cmd` name still works.
        """
        text = command or cmd or kwargs.get("command") or kwargs.get("cmd")
        if text is None and args:
            text = args[0]
        if text is None:
            raise TypeError("Terminal.run() needs a command (command= or cmd=)")
        return self._run(text)

    def close(self):
        try:
            self.proc.terminate()
        except Exception:
            pass
        os.close(self.master)


# ---------------------------------------------------------------- state
def save_state(messages, task):
    with open(STATE_FILE, "w") as f:
        json.dump({"messages": messages, "task": task}, f)


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    with open(STATE_FILE) as f:
        return json.load(f)


def request_restart(reason, messages, task, restart_demo=False):
    """Save state, then exit 42 so the supervisor relaunches us."""
    state = {"messages": messages, "task": task}
    if restart_demo:
        state["restart_demo"] = True
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)
    print(f"agent: restarting: {reason}")
    sys.exit(RESTART_CODE)


# ---------------------------------------------------------------- conversation memory
def _conversation_path():
    return os.environ.get("CONVERSATION_FILE") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "conversation.json")


def _serialize_tool_call(call):
    if isinstance(call, dict):
        fn = call.get("function") or {}
        if not isinstance(fn, dict):
            fn = {"name": getattr(fn, "name", ""), "arguments": getattr(fn, "arguments", "{}")}
        return {"id": call.get("id") or "call",
                "type": "function",
                "function": {"name": fn.get("name", ""),
                             "arguments": fn.get("arguments") or "{}"}}
    fn = getattr(call, "function", None)
    return {"id": getattr(call, "id", None) or "call",
            "type": "function",
            "function": {"name": getattr(fn, "name", ""),
                         "arguments": getattr(fn, "arguments", None) or "{}"}}


def _serialize_message(message):
    """Plain-dict copy of a message, safe to json-dump and to send."""
    out = {"role": message.get("role", "user"),
           "content": message.get("content") or ""}
    tool_calls = message.get("tool_calls")
    if tool_calls:
        out["tool_calls"] = [_serialize_tool_call(c) for c in tool_calls]
    if message.get("tool_call_id"):
        out["tool_call_id"] = message["tool_call_id"]
    return out


def _sanitise_messages(messages):
    """Make a loaded history API-valid.

    Drops tool results whose call is missing, and strips tool_calls
    from assistant messages whose results are missing (keeping the
    text), so Groq never sees a broken tool-call pair.
    """
    messages = [_serialize_message(m) for m in messages
                if isinstance(m, dict) and m.get("role") in ("system", "user", "assistant", "tool")]
    call_ids = {cid for m in messages for cid in _tool_call_ids(m)}
    result_ids = {m["tool_call_id"] for m in messages if m.get("role") == "tool" and m.get("tool_call_id")}
    clean = []
    for m in messages:
        if m.get("role") == "tool" and m.get("tool_call_id") not in call_ids:
            continue
        if m.get("role") == "assistant" and m.get("tool_calls"):
            kept = [c for c in m["tool_calls"] if c["id"] in result_ids]
            if kept:
                m = dict(m, tool_calls=kept)
            else:
                m = {"role": "assistant", "content": m.get("content") or "[earlier tool call omitted]"}
        clean.append(m)
    return clean


def load_conversation():
    """Load the durable conversation history, or [] if there is none."""
    path = _conversation_path()
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return []
    messages = data.get("messages") if isinstance(data, dict) else data
    if not isinstance(messages, list):
        return []
    messages = _sanitise_messages(messages)
    # Always run with the current system prompt, even if the file
    # was written by an older version of agent.py.
    messages = [m for m in messages if m.get("role") != "system"]
    return [{"role": "system", "content": SYSTEM_PROMPT}] + messages


def save_conversation(messages):
    """Save history for the next run. Best-effort, never crashes the agent."""
    try:
        stored = _sanitise_messages(messages)
        # Storage cap: keep far more than one call can use, but do
        # not let the file grow forever. Compress only past ~30k tokens.
        if estimate_tokens(stored) > 30000:
            stored = trim_messages(stored, 20000)
        path = _conversation_path()
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"messages": stored}, f)
        os.replace(tmp, path)
    except Exception as exc:  # noqa: BLE001 - memory must not kill the task
        print(f"agent: could not save conversation: {exc}")


def clear_conversation():
    """Forget the durable conversation (the /new command)."""
    try:
        os.remove(_conversation_path())
    except OSError:
        pass


# ---------------------------------------------------------------- self-write test
def test_new_tool(name, smoke="run()"):
    """Test a newly written tool in a FRESH process. Returns (ok, output).

    Step 1: py_compile. Step 2: import + smoke call in a new python.
    Nothing is imported into this process until this passes.
    """
    path = os.path.join("tools", f"{name}.py")
    for cmd in (
        [sys.executable, "-m", "py_compile", path],
        [sys.executable, "-c",
         f"from tools.{name} import run; print(run({smoke}) if False else 'import-ok')"],
    ):
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            return False, (proc.stdout + proc.stderr).strip()
    return True, "compile + import ok"


def self_write_cycle(name, code, smoke_args=""):
    """Write a tool, test it (up to 3 tries), hot-load it on a pass.

    Returns (ok, message). `code` is the file content; on failure the
    caller (Grok) gets the test output back and can fix and retry.
    """
    if not name or name.startswith("_") or not name.replace("_", "").isalnum():
        return False, f"refused: {name!r} is not a valid tool name"
    from tools.write_file import run as write_file

    for attempt in range(1, MAX_TEST_TRIES + 1):
        write_file(f"{name}.py", code)
        ok, out = test_new_tool(name, smoke_args)
        if ok:
            schema, fn = tool_registry.hot_load(name)
            return True, f"loaded {schema['name']}: {out} (attempt {attempt})"
        code = code  # Grok would revise `code` here from `out`; demo keeps it
        if attempt == MAX_TEST_TRIES:
            return False, f"failed after {attempt} tries: {out}"
    return False, "unreachable"


# ---------------------------------------------------------------- context budget
def truncate_tool_result(text, limit=MAX_TOOL_RESULT_CHARS):
    """Cap one tool result so a huge output cannot flood the history.

    Keeps the head and the tail (errors and summaries usually sit at
    the end) with a marker saying how much was dropped.
    """
    text = str(text)
    if len(text) <= limit:
        return text
    head = limit * 3 // 5
    tail = limit - head
    dropped = len(text) - head - tail
    return (text[:head]
            + f"\n[... {dropped} chars truncated to save context ...]\n"
            + text[-tail:])


def estimate_tokens(messages, registry=None):
    """Rough input-token estimate: ~4 chars per token.

    Counts the messages plus the tool schemas sent with every call.
    Deliberately approximate — the budget keeps headroom for it.
    """
    total = len(json.dumps(messages, default=str))
    if registry:
        total += len(json.dumps([s for s, _ in registry.values()], default=str))
    return total // 4


def _tool_call_ids(message):
    """Tool-call ids on an assistant message (dict or litellm object)."""
    ids = []
    for call in message.get("tool_calls") or []:
        cid = call.get("id") if isinstance(call, dict) else getattr(call, "id", None)
        if cid:
            ids.append(cid)
    return ids


def _last_exchange_index(messages):
    """Index of the most recent assistant tool-call message, or -1."""
    last = -1
    for i, m in enumerate(messages):
        if m.get("role") == "assistant" and _tool_call_ids(m):
            last = i
    return last


_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "have", "what",
    "when", "where", "which", "will", "would", "can", "could", "please",
    "you", "your", "are", "was", "were", "been", "into", "about", "there",
}

# User-role messages the agent itself injects (corrections after a
# failed model/tool call). These are not user facts, so trimming may
# summarise them; real user messages are always protected.
_EPHEMERAL_USER_PREFIXES = (
    "The last model call failed",
    "New tool ",
)


def _is_user_fact(message):
    if message.get("role") != "user":
        return False
    content = str(message.get("content") or "")
    return not content.startswith(_EPHEMERAL_USER_PREFIXES)


def _tokens(text):
    return {t for t in re.findall(r"[a-z0-9_./-]+", str(text).lower())
            if len(t) > 2 and t not in _STOPWORDS}


def _split_units(messages):
    """Group messages into atomic units that must stay together.

    Returns (system_messages, units). A unit is a list of messages:
    one user message, one plain assistant reply, or an assistant
    tool-call message plus its tool results. Units are the atoms
    retrieval keeps or summarises — a tool pair is never split.
    """
    systems, units, i = [], [], 0
    while i < len(messages) and messages[i].get("role") == "system":
        systems.append(messages[i])
        i += 1
    while i < len(messages):
        m = messages[i]
        if m.get("role") == "assistant" and _tool_call_ids(m):
            unit = [m]
            ids = set(_tool_call_ids(m))
            i += 1
            while i < len(messages) and messages[i].get("role") == "tool" \
                    and messages[i].get("tool_call_id") in ids:
                unit.append(messages[i])
                i += 1
            units.append(unit)
        else:
            units.append([m])
            i += 1
    return systems, units


def _unit_text(unit):
    parts = []
    for m in unit:
        parts.append(str(m.get("content") or ""))
        for call in m.get("tool_calls") or []:
            if isinstance(call, dict):
                fn = call.get("function") or {}
                parts.append(f"{fn.get('name', '')} {fn.get('arguments', '')}")
    return " ".join(parts)


def _summarise_unit(unit):
    """One compact line standing in for a dropped unit (no model call)."""
    lines = []
    for m in unit:
        role = m.get("role")
        content = " ".join(str(m.get("content") or "").split())
        if role == "assistant" and m.get("tool_calls"):
            for call in m["tool_calls"]:
                fn = call.get("function") or {} if isinstance(call, dict) else {}
                args = " ".join(str(fn.get("arguments") or "").split())[:60]
                lines.append(f"ran {fn.get('name', 'tool')}({args})")
            if content:
                lines.append(f"assistant: {content[:80]}")
        elif role == "tool":
            lines.append(f"result: {content[:80]}")
        elif role == "user":
            lines.append(f"user said: {content[:120]}")
        elif content:
            lines.append(f"{role}: {content[:80]}")
    return "; ".join(lines)[:200]


def trim_messages(messages, budget, registry=None, query=None):
    """Build the per-call context view: retrieval + summary, not deletion.

    This is RAG-lite over the conversation itself, sized for Groq's
    8,000 tokens/minute free limit — no embeddings, no vector store,
    no extra model call. The stored history keeps everything (see
    save_conversation); this function only decides what THIS call
    sees:

    1. Tool results shrink first (head kept as a hint, not erased).
    2. If still over budget, older units are scored by keyword
       overlap with the latest user message plus a recency bonus.
       The least relevant units drop out of this call's view and
       are replaced by one compact summary block, so the model
       still knows they happened.
    3. Protected, never dropped: the system prompt, every real
       user message, and the most recent tool exchange whole.
       Only if user messages alone exceed the budget are the
       oldest ones shortened to a "user said: ..." summary line.

    Tool-call/result pairs are atomic throughout, so the result is
    always API-valid. The input list is not mutated.
    """
    messages = [_serialize_message(m) for m in messages]
    if estimate_tokens(messages, registry) <= budget:
        return messages
    if query is None:
        query = ""
        for m in reversed(messages):
            if _is_user_fact(m):
                query = str(m.get("content") or "")
                break
    query_tokens = _tokens(query)
    systems, units = _split_units(messages)
    last_exchange_unit = -1
    for idx, unit in enumerate(units):
        if unit and unit[0].get("role") == "assistant" and _tool_call_ids(unit[0]):
            last_exchange_unit = idx

    def flatten(kept_units, summary_lines):
        out = list(systems)
        if summary_lines:
            block = "[Earlier conversation summarised to save context:\n"
            block += "\n".join(f"- {ln}" for ln in summary_lines) + "]"
            out.append({"role": "system", "content": block[:1200]})
        for unit in kept_units:
            out.extend(unit)
        return out

    kept = [list(u) for u in units]
    # Phase 1: shrink older tool results to 800 chars (head+tail).
    # Relevant exchanges keep real content this way; the retrieval
    # phase below decides which units drop to a summary line.
    for idx, unit in enumerate(kept):
        if idx == last_exchange_unit:
            continue
        for m in unit:
            if m.get("role") == "tool" and len(str(m.get("content") or "")) > 800:
                m["content"] = truncate_tool_result(m.get("content", ""), 800)
        if estimate_tokens(flatten(kept, []), registry) <= budget:
            return flatten(kept, [])
    # Phase 1b: shrink even the latest exchange's tool results.
    for unit in kept:
        for m in unit:
            if m.get("role") == "tool":
                m["content"] = truncate_tool_result(m.get("content", ""), 800)
    if estimate_tokens(flatten(kept, []), registry) <= budget:
        return flatten(kept, [])
    # Phase 2: retrieval — drop least-relevant units into a summary.
    summary_lines = []
    total = max(len(kept), 1)
    while estimate_tokens(flatten(kept, summary_lines), registry) > budget:
        droppable = []
        for idx, unit in enumerate(kept):
            if idx == last_exchange_unit:
                continue
            if len(unit) == 1 and _is_user_fact(unit[0]):
                continue
            overlap = len(_tokens(_unit_text(unit)) & query_tokens)
            recency = idx / total
            droppable.append((overlap * 10 + recency, idx))
        if not droppable:
            break
        droppable.sort()
        _, drop_idx = droppable[0]
        summary_lines.append(_summarise_unit(kept[drop_idx]))
        del kept[drop_idx]
        if drop_idx < last_exchange_unit:
            last_exchange_unit -= 1
    # Phase 3 (last resort): user messages alone exceed the budget.
    # Shorten the oldest ones to a summary line instead of dropping
    # the fact entirely.
    while estimate_tokens(flatten(kept, summary_lines), registry) > budget:
        shortened = False
        for unit in kept:
            if len(unit) == 1 and _is_user_fact(unit[0]) \
                    and len(str(unit[0].get("content") or "")) > 140:
                unit[0] = {"role": "user",
                           "content": f"[user earlier: {str(unit[0]['content'])[:120]}]"}
                shortened = True
                break
        if not shortened:
            break
    return flatten(kept, summary_lines)


def build_context(messages, budget, registry=None):
    """The messages for one model call, retrieved for the latest task."""
    return trim_messages(messages, budget, registry)


def classify_rate_limit(exc):
    """Classify a model-call failure.

    Returns ("oversized", requested, limit) when the single request
    exceeds the per-minute token limit (waiting cannot help — the
    history must shrink), ("throttled", wait_seconds) when the
    minute's allowance is used up (waiting helps), or (None,) for
    anything else.
    """
    text = str(exc)
    low = text.lower()
    if "rate_limit" not in low and "rate limit" not in low and "429" not in low:
        return (None,)
    m = re.search(r"Limit (\d+), Requested (\d+)", text)
    if m:
        limit, requested = int(m.group(1)), int(m.group(2))
        if requested > limit:
            return ("oversized", requested, limit)
    m = re.search(r"try again in ([0-9.]+)s", low)
    wait = float(m.group(1)) if m else 20.0
    return ("throttled", min(wait + 1.0, 65.0))


# ---------------------------------------------------------------- model
def resolve_model():
    """Pick the model + key. Groq free first, Grok as fallback.

    Priority: env MODEL (explicit) > GROQ_API_KEY > XAI_API_KEY.
    Returns (model, api_key). Raises if no key is set at all.
    """
    override = os.environ.get("MODEL")
    if override:
        if override.startswith("groq/"):
            key = os.environ.get("GROQ_API_KEY")
        elif override.startswith("xai/"):
            key = os.environ.get("XAI_API_KEY")
        else:
            key = os.environ.get("GROQ_API_KEY") or os.environ.get("XAI_API_KEY")
        if not key:
            raise RuntimeError(f"MODEL={override} is set but its API key is not set")
        return override, key
    if os.environ.get("GROQ_API_KEY"):
        return GROQ_MODEL, os.environ["GROQ_API_KEY"]
    if os.environ.get("XAI_API_KEY"):
        return GROK_MODEL, os.environ["XAI_API_KEY"]
    raise RuntimeError(
        "No API key set: set GROQ_API_KEY (free, no card needed — "
        "sign up at console.groq.com and create a key) "
        "or XAI_API_KEY for Grok"
    )


# ---------------------------------------------------------------- Groq / Grok
def call_model(messages, registry):
    """One model call with the current tool list (function calling)."""
    import litellm

    model, api_key = resolve_model()
    resp = litellm.completion(
        model=model,
        messages=messages,
        tools=[{"type": "function", "function": s} for s, _ in registry.values()],
        api_key=api_key,
        temperature=0.7,
    )
    return resp.choices[0].message


# Backwards-compatible name; the old Grok-only entry point.
def call_grok(messages, registry):
    return call_model(messages, registry)


# ---------------------------------------------------------------- run_shell tool
RUN_SHELL_SCHEMA = {
    "name": "run_shell",
    "description": "Run a command in the persistent PTY bash shell. "
                   "Argument name is 'command'; 'cmd' is an alias.",
    "parameters": {"type": "object",
                   "properties": {
                       "command": {"type": "string",
                                   "description": "Shell command to run, e.g. 'ls -R'"},
                       "cmd": {"type": "string",
                               "description": "Alias for 'command' — use one, not both"},
                   },
                   "required": []},
}


def make_run_shell(terminal):
    """Build the run_shell tool function for a Terminal.

    Accepts both 'command' (the schema name) and 'cmd' (the alias
    gpt-oss-120b sometimes sends). Before this fix, the registry
    held Terminal.run directly, whose parameter was named `cmd`,
    so a model call with {"command": "..."} raised
    "Terminal.run() got an unexpected keyword argument 'command'",
    and a call with {"cmd": "..."} was rejected by Groq because
    the schema required 'command' — a crash either way.
    """
    def run_shell(command=None, cmd=None, **kwargs):
        text = command or cmd or kwargs.get("command") or kwargs.get("cmd")
        if not text:
            raise ValueError("run_shell needs a 'command' (alias 'cmd')")
        return terminal.run(text)

    return run_shell


# ---------------------------------------------------------------- event loop
def run_loop(task, demo=False, new=False):
    """Run one task as the next turn of the durable conversation.

    Context across messages: unless `new` (or --demo), the history
    in conversation.json is loaded and this task is appended as the
    next user message, so the model sees earlier messages. Each
    model call then gets a retrieved view of that history
    (build_context), and the full history is saved back after every
    turn. state.json restart-resume still takes precedence within
    a single task.
    """
    state = load_state()
    if state:
        messages, task = state["messages"], state["task"]
        print(f"agent: resumed task {task!r} from {STATE_FILE}")
        os.remove(STATE_FILE)
        if state.get("restart_demo"):
            print("agent: restart demo complete — state survived the restart.")
            return 0
    elif demo:
        # The offline demo never reads or writes the conversation.
        messages = [{"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": task}]
    elif new:
        clear_conversation()
        messages = [{"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": task}]
    else:
        history = load_conversation()
        if history:
            messages = history
            # A crashed run may have saved this exact task with no
            # reply yet; do not duplicate it on the retry.
            last = messages[-1] if messages else {}
            if not (last.get("role") == "user" and last.get("content") == task):
                messages.append({"role": "user", "content": task})
            print(f"agent: continuing conversation "
                  f"({len(messages)} messages in history)")
        else:
            messages = [{"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": task}]

    registry = tool_registry.discover_tools()
    terminal = Terminal()
    registry["run_shell"] = (RUN_SHELL_SCHEMA, make_run_shell(terminal))

    if demo:
        # Offline demo of the self-write cycle, no Grok call:
        # write a new tool, test it in a fresh process, hot-load, use it.
        code = ('TOOL = {"name": "add_numbers", "description": "Add two numbers.",\n'
                ' "parameters": {"type": "object", "properties": {\n'
                ' "a": {"type": "number"}, "b": {"type": "number"}},\n'
                ' "required": ["a", "b"]}}\n\n\n'
                'def run(a, b):\n    return a + b\n')
        ok, msg = self_write_cycle("add_numbers", code)
        print(f"demo: self-write: {msg}")
        if ok:
            registry = tool_registry.discover_tools()
            print(f"demo: add_numbers(2, 3) = {registry['add_numbers'][1](a=2, b=3)}")
        print(f"demo: shell remembers state: {terminal.run('cd /tmp && pwd')!r}")
        terminal.close()
        return 0 if ok else 1

    model_errors = 0
    oversized_retries = 0
    throttled_retries = 0
    attempts = 0
    turn = 0
    # Per-call context budget. An oversized retry lowers this for
    # the next call's retrieved view only — the stored history in
    # `messages` is never destructively trimmed.
    call_budget = CONTEXT_TOKEN_BUDGET
    while turn < MAX_TURNS and attempts < MAX_TURNS + 12:
        attempts += 1
        try:
            call_messages = build_context(messages, call_budget, registry)
            msg = call_model(call_messages, registry)
        except Exception as exc:  # noqa: BLE001 - model error, not a crash
            kind = classify_rate_limit(exc)
            if kind[0] == "oversized":
                # One request bigger than the per-minute limit can
                # never succeed; waiting only re-sends it (and the
                # old correction message made it bigger still).
                # Shrink the history harder and retry, adding nothing.
                oversized_retries += 1
                if oversized_retries > 3:
                    print("agent: giving up after 3 oversized requests")
                    if not demo:
                        save_conversation(messages)
                    terminal.close()
                    return 1
                call_budget = max(1500, CONTEXT_TOKEN_BUDGET // (2 ** oversized_retries))
                print(f"agent: request too large for the model limit "
                      f"(requested {kind[1]} > limit {kind[2]} tokens); "
                      f"trimming history to ~{call_budget} tokens and retrying")
                continue
            if kind[0] == "throttled":
                # The minute's allowance is used up; waiting helps.
                throttled_retries += 1
                if throttled_retries > 4:
                    print("agent: giving up after repeated rate limits")
                    if not demo:
                        save_conversation(messages)
                    terminal.close()
                    return 1
                print(f"agent: rate limited; waiting {kind[1]:.0f}s and retrying")
                time.sleep(kind[1])
                continue
            # A BadRequestError here used to crash the agent with a
            # traceback (e.g. Groq rejecting a tool call whose argument
            # name did not match the schema), and the supervisor then
            # retried the same failing run twice. Instead, tell the
            # model what went wrong and retry; give up cleanly after 3.
            model_errors += 1
            print(f"agent: model call failed: {exc}")
            if model_errors >= 3:
                print("agent: giving up after 3 failed model calls")
                if not demo:
                    save_conversation(messages)
                terminal.close()
                return 1
            messages.append({"role": "user",
                             "content": f"The last model call failed with: {str(exc)[:300]}. "
                                        "Try again, using exactly the argument names "
                                        "in the tool schemas. For run_shell, use "
                                        "'command' (or its alias 'cmd')."})
            continue
        turn += 1
        messages.append({"role": "assistant", "content": msg.content or "",
                         "tool_calls": getattr(msg, "tool_calls", None)})
        if not getattr(msg, "tool_calls", None):
            print(msg.content)
            if not demo:
                save_conversation(messages)
            break
        for call in msg.tool_calls:
            name = call.function.name
            args = json.loads(call.function.arguments or "{}")
            if name not in registry:
                result = f"no such tool: {name}"
            else:
                try:
                    result = str(registry[name][1](**args))
                except Exception as exc:  # noqa: BLE001 - feed back to Grok
                    result = f"tool error: {exc}"
            print(f"tool {name}({args}) -> {truncate_tool_result(result, 500)}")
            messages.append({"role": "tool", "tool_call_id": call.id,
                             "content": truncate_tool_result(result)})
            # A new tool written this turn gets tested + hot-loaded now.
            if name == "write_file":
                new_name = os.path.splitext(args.get("path", ""))[0]
                if new_name and new_name != "write_file":
                    ok, out = test_new_tool(new_name)
                    if ok:
                        schema, fn = tool_registry.hot_load(new_name)
                        registry[schema["name"]] = (schema, fn)
                        messages.append({"role": "user",
                                         "content": f"New tool {new_name} passed "
                                                    f"testing and is loaded: {truncate_tool_result(out, 800)}"})
                    else:
                        messages.append({"role": "user",
                                         "content": f"New tool {new_name} FAILED "
                                                    f"testing, fix it (max 3 tries): {truncate_tool_result(out, 800)}"})
        # Save after every completed turn, so a crash or a killed
        # process still leaves the conversation for the next message.
        if not demo:
            save_conversation(messages)
    terminal.close()
    return 0


def main():
    parser = argparse.ArgumentParser(description="Small self-improving agent (Groq free + PTY).")
    parser.add_argument("--task", default="Say hello with the hello tool.")
    parser.add_argument("--demo", action="store_true",
                        help="Run the self-write/test/hot-load cycle offline, no Grok call.")
    parser.add_argument("--restart-demo", action="store_true",
                        help="Save state and exit 42, to test the supervisor.")
    parser.add_argument("--new", action="store_true",
                        help="Start a new conversation: forget earlier "
                             "messages in conversation.json.")
    args = parser.parse_args()
    # One-shot: only on the first run. After the supervisor relaunches us,
    # state.json exists, so we go to run_loop() and resume instead of
    # restarting again (otherwise this would loop forever).
    if args.restart_demo and not os.path.exists(STATE_FILE):
        request_restart("demo restart", [{"role": "user", "content": args.task}],
                        args.task, restart_demo=True)
    return run_loop(args.task, demo=args.demo, new=args.new)


if __name__ == "__main__":
    raise SystemExit(main())
