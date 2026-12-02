"""Tests for the skeleton — no Grok key needed, no network.

Run:  python test_agent.py        (or: python -m pytest test_agent.py -v)
"""
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.chdir(HERE)

import agent  # noqa: E402
import tools as tool_registry  # noqa: E402


def test_discovery_finds_hello_and_write_file():
    reg = tool_registry.discover_tools()
    assert "hello" in reg and "write_file" in reg
    assert reg["hello"][1](name="Rumi") == "Hello, Rumi!"


def test_write_file_refuses_outside_tools():
    from tools.write_file import run
    assert "refused" in run("../agent.py", "x")
    assert "refused" in run("/tmp/evil.py", "x")


def test_self_write_cycle_writes_tests_and_hot_loads():
    code = ('TOOL = {"name": "mul_numbers", "description": "Multiply.",\n'
            ' "parameters": {"type": "object", "properties": {\n'
            ' "a": {"type": "number"}, "b": {"type": "number"}},\n'
            ' "required": ["a", "b"]}}\n\n\n'
            'def run(a, b):\n    return a * b\n')
    ok, msg = agent.self_write_cycle("mul_numbers", code)
    assert ok, msg
    reg = tool_registry.discover_tools()
    assert reg["mul_numbers"][1](a=6, b=7) == 42
    os.remove(os.path.join(HERE, "tools", "mul_numbers.py"))


def test_new_tool_rejects_broken_code():
    from tools.write_file import run as write_file
    write_file("broken_tool.py", "def run(:\n")
    ok, out = agent.test_new_tool("broken_tool")
    assert not ok and out
    os.remove(os.path.join(HERE, "tools", "broken_tool.py"))


def test_terminal_remembers_state():
    term = agent.Terminal()
    try:
        assert term.run("cd /tmp && pwd").strip().endswith("/tmp")
        assert term.run("pwd").strip().endswith("/tmp")  # cd persisted
        assert "hello-pty" in term.run("echo hello-pty")
    finally:
        term.close()


def test_run_shell_accepts_command_and_cmd():
    # Regression: live run 2026-11-21, prompts 2-5 failed with
    # "Terminal.run() got an unexpected keyword argument 'command'"
    # (model sent {"command": "ls -R"}) and then Groq rejected
    # {"cmd": "ls -R"} because the schema required 'command'.
    # Both names must now work, via the wrapper and via Terminal.run.
    term = agent.Terminal()
    try:
        assert "hello-cmd" in term.run(command="echo hello-cmd")
        assert "hello-cmd" in term.run(cmd="echo hello-cmd")
        assert "hello-cmd" in term.run("echo hello-cmd")
        fn = agent.make_run_shell(term)
        assert "hello-cmd" in fn(command="echo hello-cmd")
        assert "hello-cmd" in fn(cmd="echo hello-cmd")
        # The schema must list both names and require neither, so
        # Groq validates either argument name instead of 400ing.
        props = agent.RUN_SHELL_SCHEMA["parameters"]["properties"]
        assert "command" in props and "cmd" in props
        assert agent.RUN_SHELL_SCHEMA["parameters"]["required"] == []
    finally:
        term.close()


def test_model_tool_call_with_cmd_arg_runs_shell():
    # End-to-end version of the live failure: the model sends
    # run_shell with {"cmd": "ls -R"} (not "command"). run_loop
    # must run it, not raise TypeError, and finish with the answer.
    import types

    class _Fn:
        def __init__(self, name, arguments):
            self.name, self.arguments = name, arguments

    class _Call:
        def __init__(self, name, arguments):
            self.function = _Fn(name, arguments)
            self.id = "call-1"

    class _Msg:
        def __init__(self, content=None, tool_calls=None):
            self.content, self.tool_calls = content, tool_calls

    calls = {"n": 0}

    def fake_call(messages, registry):
        calls["n"] += 1
        if calls["n"] == 1:
            return _Msg(tool_calls=[_Call("run_shell", '{"cmd": "echo hello-cmd"}')])
        return _Msg(content="done")

    old_call = agent.call_model
    agent.call_model = fake_call
    try:
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = agent.run_loop("run a shell command")
        assert code == 0, buf.getvalue()
        assert "hello-cmd" in buf.getvalue(), buf.getvalue()
    finally:
        agent.call_model = old_call


def test_model_call_failure_does_not_crash():
    # Regression: a BadRequestError from call_model used to crash
    # the agent with a traceback; the supervisor then retried the
    # same failing run twice. Now run_loop retries with a correction
    # and gives up cleanly (exit 1, no traceback) after 3 failures.
    import types

    def failing_call(messages, registry):
        raise RuntimeError("400 Bad Request: tool call validation failed")

    real_terminal = agent.Terminal

    def fake_terminal(*args, **kwargs):
        return real_terminal()

    old_call, old_terminal = agent.call_model, agent.Terminal
    agent.call_model, agent.Terminal = failing_call, fake_terminal
    try:
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = agent.run_loop("say hello")
        assert code == 1, buf.getvalue()
        assert "Traceback" not in buf.getvalue()
        assert "giving up after 3 failed model calls" in buf.getvalue()
    finally:
        agent.call_model, agent.Terminal = old_call, old_terminal


def test_restart_saves_and_resumes_state():
    agent.save_state([{"role": "user", "content": "t"}], "demo task")
    state = agent.load_state()
    assert state["task"] == "demo task"
    os.remove(agent.STATE_FILE)


def test_supervisor_relaunches_on_42_then_stops():
    with tempfile.TemporaryDirectory() as tmp:
        fake = os.path.join(tmp, "agent.py")
        with open(fake, "w") as f:
            f.write("import os, sys\n"
                    "n = int(open('count.txt').read()) if os.path.exists('count.txt') else 0\n"
                    "open('count.txt', 'w').write(str(n + 1))\n"
                    "sys.exit(42 if n == 0 else 0)\n")
        sup = os.path.join(tmp, "supervisor.py")
        with open(sup, "w") as f:
            f.write(open(os.path.join(HERE, "supervisor.py")).read())
        proc = subprocess.run([sys.executable, "supervisor.py"],
                              cwd=tmp, capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert open(os.path.join(tmp, "count.txt")).read() == "2"


def test_model_selection_prefers_groq_free():
    old = {k: os.environ.get(k) for k in ("MODEL", "GROQ_API_KEY", "XAI_API_KEY")}
    try:
        os.environ.pop("MODEL", None)
        os.environ["GROQ_API_KEY"] = "test-groq"
        os.environ["XAI_API_KEY"] = "test-xai"
        model, key = agent.resolve_model()
        assert model == "groq/openai/gpt-oss-120b" and key == "test-groq"
        os.environ.pop("GROQ_API_KEY", None)
        model, key = agent.resolve_model()
        assert model == "xai/grok-4" and key == "test-xai"
        os.environ.pop("XAI_API_KEY", None)
        try:
            agent.resolve_model()
            raise AssertionError("expected RuntimeError with no key")
        except RuntimeError as exc:
            assert "GROQ_API_KEY" in str(exc)
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_tool_result_truncation():
    assert agent.truncate_tool_result("short") == "short"
    big = "a" * 5000 + "TAIL"
    out = agent.truncate_tool_result(big)
    assert len(out) <= agent.MAX_TOOL_RESULT_CHARS + 60, len(out)
    assert "chars truncated" in out and out.endswith("TAIL")


def _exchange(cid, result):
    return [{"role": "assistant", "content": "",
             "tool_calls": [{"id": cid, "type": "function",
                             "function": {"name": "run_shell",
                                          "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": cid, "content": result}]


def test_trim_messages_keeps_pairs_and_budget():
    msgs = [{"role": "system", "content": "sys"},
            {"role": "user", "content": "the task"}]
    msgs += _exchange("c1", "x" * 20000)
    msgs += _exchange("c2", "y" * 20000)
    msgs += _exchange("c3", "small result")
    assert agent.estimate_tokens(msgs) > 6000
    trimmed = agent.trim_messages(msgs, 6000)
    assert agent.estimate_tokens(trimmed) <= 6000
    assert trimmed[0]["content"] == "sys"
    assert any(m.get("content") == "the task" for m in trimmed)
    # API validity: every tool call has its result and vice versa.
    call_ids = {cid for m in trimmed for cid in agent._tool_call_ids(m)}
    result_ids = {m["tool_call_id"] for m in trimmed if m.get("role") == "tool"}
    assert call_ids == result_ids, (call_ids, result_ids)
    # The most recent exchange survives whole.
    assert any(m.get("content") == "small result" for m in trimmed)


def test_rate_limit_classification():
    oversized = RuntimeError(
        'RateLimitError: GroqException - {"error":{"message":"Request too '
        'large for model `openai/gpt-oss-120b` in organization `org_x` '
        'service tier `on_demand` on tokens per minute (TPM): Limit 8000, '
        'Requested 15766, please reduce your message size and try again.",'
        '"type":"tokens","code":"rate_limit_exceeded"}}')
    assert agent.classify_rate_limit(oversized) == ("oversized", 15766, 8000)
    throttled = RuntimeError("429 rate_limit_exceeded: try again in 7.5s")
    kind = agent.classify_rate_limit(throttled)
    assert kind[0] == "throttled" and 7.5 <= kind[1] <= 65, kind
    other = RuntimeError("400 Bad Request: tool call validation failed")
    assert agent.classify_rate_limit(other) == (None,)


def test_oversized_request_trims_and_retries():
    # Regression: a request larger than Groq's 8,000 tokens/minute
    # free-tier limit used to fail 3 times (each retry re-sent the
    # whole history plus a correction, making it bigger) and give
    # up. Now the agent trims the history and retries, adding
    # nothing, and the task completes.
    import io
    import types
    from contextlib import redirect_stdout

    calls = {"n": 0}

    def flaky_call(messages, registry):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError(
                'RateLimitError: GroqException - {"error":{"message":'
                '"Request too large for model `openai/gpt-oss-120b` on '
                'tokens per minute (TPM): Limit 8000, Requested 15766",'
                '"code":"rate_limit_exceeded"}}')
        return types.SimpleNamespace(content="done", tool_calls=None)

    old_call, old_sleep = agent.call_model, agent.time.sleep
    agent.call_model = flaky_call
    agent.time.sleep = lambda s: None
    try:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = agent.run_loop("say hello")
        assert code == 0, buf.getvalue()
        assert "trimming history" in buf.getvalue(), buf.getvalue()
        assert "done" in buf.getvalue()
    finally:
        agent.call_model, agent.time.sleep = old_call, old_sleep


def test_conversation_persists_across_runs():
    # Regression (2026-12-02): each Telegram message ran a fresh
    # agent with no history, so the agent could not remember
    # anything given previously. Now run_loop loads conversation.json,
    # appends the new task, and saves the history back.
    import io
    import types
    from contextlib import redirect_stdout

    seen_messages = []

    def fake_call(messages, registry):
        seen_messages.append([dict(m) for m in messages])
        return types.SimpleNamespace(content="noted", tool_calls=None)

    with tempfile.TemporaryDirectory() as tmp:
        conv = os.path.join(tmp, "conversation.json")
        old_env = os.environ.get("CONVERSATION_FILE")
        os.environ["CONVERSATION_FILE"] = conv
        old_call = agent.call_model
        agent.call_model = fake_call
        try:
            with redirect_stdout(io.StringIO()):
                assert agent.run_loop("Remember: my project is animation-auto") == 0
                assert agent.run_loop("What is my project?") == 0
            second_call_text = json.dumps(seen_messages[1])
            assert "animation-auto" in second_call_text, second_call_text
            assert "noted" in second_call_text  # first assistant reply kept
            # --new forgets everything.
            with redirect_stdout(io.StringIO()):
                assert agent.run_loop("fresh start", new=True) == 0
            third_call_text = json.dumps(seen_messages[2])
            assert "animation-auto" not in third_call_text, third_call_text
        finally:
            agent.call_model = old_call
            if old_env is None:
                os.environ.pop("CONVERSATION_FILE", None)
            else:
                os.environ["CONVERSATION_FILE"] = old_env


def test_trim_protects_user_facts_and_summarises():
    msgs = [{"role": "system", "content": "sys"},
            {"role": "user", "content": "Remember: my project folder is ~/animation-auto"}]
    for i in range(1, 25):
        msgs += _exchange(f"c{i}", "y" * 2000)
    msgs.append({"role": "user", "content": "What is my project folder?"})
    trimmed = agent.trim_messages(msgs, 1500)
    text = json.dumps(trimmed)
    assert "animation-auto" in text, text[:500]
    assert "Earlier conversation summarised" in text
    call_ids = {cid for m in trimmed for cid in agent._tool_call_ids(m)}
    result_ids = {m["tool_call_id"] for m in trimmed if m.get("role") == "tool"}
    assert call_ids == result_ids
    # Non-destructive: the stored history is untouched by trimming.
    assert len(msgs[3]["content"]) == 2000


def test_retrieval_keeps_relevant_exchange():
    msgs = [{"role": "system", "content": "sys"},
            {"role": "user", "content": "help me"}]
    msgs += _exchange("c-cook", "cooking pasta recipe tomato basil " * 40)
    msgs += _exchange("c-anim", "animation-auto rig mesh skeleton bones " * 40)
    for i in range(3, 15):
        msgs += _exchange(f"c{i}", "unrelated filler output " * 80)
    msgs.append({"role": "user", "content": "Back to animation-auto rig mesh, what did we find?"})
    trimmed = agent.trim_messages(msgs, 1200)
    tool_texts = [str(m.get("content") or "") for m in trimmed
                  if m.get("role") == "tool"]
    # The relevant exchange survives with real tool content; the
    # cooking exchange drops out of the tool messages (it may be
    # mentioned in the one-line summary, which is fine).
    assert any("animation-auto" in t and len(t) > 100 for t in tool_texts), tool_texts
    assert not any("cooking pasta" in t for t in tool_texts), tool_texts


def test_write_file_refuses_registry_files():
    # Regression: tools/__init__.py is the registry (discover_tools /
    # hot_load). The agent overwriting it bricked the laptop agent
    # with "module 'tools' has no attribute 'discover_tools'".
    from tools.write_file import run
    assert "refused" in run("__init__.py", "x")
    assert "refused" in run("_private.py", "x")
    assert "refused" in run("notes.txt", "x")
    ok, msg = agent.self_write_cycle("__init__", "x")
    assert not ok and "refused" in msg


def test_registry_loader_ignores_shadowed_tools():
    # A foreign `tools` module already in sys.modules (or shadowing
    # on sys.path) must not break the registry: the loader loads
    # tools/__init__.py by explicit path and registers it.
    import types as _types
    fake = _types.ModuleType("tools")
    sys.modules["tools"] = fake
    try:
        reg = agent.load_tool_registry()
        assert hasattr(reg, "discover_tools")
        assert "hello" in reg.discover_tools()
    finally:
        agent.load_tool_registry()  # re-register the real package


def test_registry_loader_clear_error_on_damaged_init():
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, "__init__.py"), "w") as f:
            f.write("")  # damaged: no discover_tools
        try:
            agent.load_tool_registry(tmp)
            raise AssertionError("expected RuntimeError for damaged __init__")
        except RuntimeError as exc:
            assert "git checkout -- tools/__init__.py" in str(exc), exc
    agent.load_tool_registry()  # restore the real registry


def test_demo_runs_offline():
    proc = subprocess.run([sys.executable, "agent.py", "--demo"],
                          cwd=HERE, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "add_numbers(2, 3) = 5" in proc.stdout


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {t.__name__}: {exc}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    raise SystemExit(1 if failed else 0)
