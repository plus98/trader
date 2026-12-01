"""Claude backends: subscription CLI (faked), metering/budget, batching, journal migration."""
import json
import os
import sqlite3
import stat
import sys

import pytest

from tradebot.journal import Journal
from tradebot.llm import ClaudeCLIBackend, LLMError, MeteredLLM, parse_signals

FAKE_CLI = r'''#!{py}
import json, os, sys
args = sys.argv[1:]
prompt = sys.stdin.read()
open(os.environ["FAKE_LOG"], "w").write(json.dumps({{"args": args, "env": sorted(os.environ), "cwd": os.getcwd(), "prompt": prompt}}))
mode = os.environ.get("FAKE_MODE", "ok")
if mode == "crash":
    sys.stderr.write("boom"); sys.exit(2)
if mode == "limit":
    print(json.dumps({{"type": "result", "subtype": "success", "is_error": True, "result": "usage limit reached"}})); sys.exit(1)
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False,
                  "structured_output": {{"decision": "approve", "confidence": 0.8}},
                  "usage": {{"input_tokens": 3, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 0, "output_tokens": 50}},
                  "total_cost_usd": 0.01}}))
'''


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    path = tmp_path / "claude"
    path.write_text(FAKE_CLI.format(py=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "log.json"
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setenv("WALLEX_API_KEY", "secret-wallex")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-pass")
    return path, log


def test_cli_backend_is_sandboxed_and_parses(fake_cli, tmp_path):
    path, log = fake_cli
    b = ClaudeCLIBackend("claude-opus-5-5", "medium", str(path), tmp_path / "sandbox", 30)
    out = b.json_call("SYS", "USER PROMPT", {"type": "object"})
    assert out == {"decision": "approve", "confidence": 0.8}
    seen = json.loads(log.read_text())
    assert "WALLEX_API_KEY" not in seen["env"] and "ANTHROPIC_API_KEY" not in seen["env"]
    a = seen["args"]
    assert a[a.index("--tools") + 1] == "" and "--strict-mcp-config" in a and "-p" in a
    assert a[a.index("--model") + 1] == "claude-opus-5-5" and a[a.index("--system-prompt") + 1] == "SYS"
    assert seen["prompt"] == "USER PROMPT" and seen["cwd"].endswith("sandbox")
    assert b.last_usage["input_tokens"] == 1003 and b.last_usage["output_tokens"] == 50


@pytest.mark.parametrize("mode,msg", [("crash", "exit 2"), ("limit", "usage limit")])
def test_cli_backend_errors(fake_cli, tmp_path, monkeypatch, mode, msg):
    path, _ = fake_cli
    monkeypatch.setenv("FAKE_MODE", mode)
    b = ClaudeCLIBackend(cli_path=str(path), sandbox=tmp_path / "sb", timeout=30)
    with pytest.raises(LLMError, match=msg):
        b.json_call("s", "u", {"type": "object"})


def test_metering_logs_and_reserves_budget_for_reviews(fake_cli, tmp_path):
    path, _ = fake_cli
    j = Journal(tmp_path / "j.db")
    llm = MeteredLLM(ClaudeCLIBackend(cli_path=str(path), sandbox=tmp_path / "sb", timeout=30), j, 5)
    for _ in range(4):
        llm.json_call("s", "u", {"type": "object"}, purpose="signals")
    with pytest.raises(LLMError, match="budget"):           # non-review work stops at 80%
        llm.json_call("s", "u", {"type": "object"}, purpose="signals")
    llm.json_call("s", "u", {"type": "object"}, purpose="review")   # reviews still allowed
    with pytest.raises(LLMError, match="budget"):
        llm.json_call("s", "u", {"type": "object"}, purpose="review")
    rows = j.rows("SELECT purpose, ok, input_tokens FROM llm_calls")
    assert len(rows) == 5 and all(r["ok"] for r in rows) and rows[0]["input_tokens"] == 1003


def test_batch_parsing_uses_one_call_per_15_posts():
    from conftest import FakeLLM
    llm = FakeLLM()
    out = parse_signals(llm, [("@c", f"post {i}") for i in range(20)])
    assert len(out) == 20 and len(llm.calls) == 2 and all(o["is_signal"] for o in out)


def test_journal_migrates_old_schema(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE channel_signals (id INTEGER PRIMARY KEY, ts INTEGER, source TEXT, channel TEXT,"
                " message_id TEXT, raw_text TEXT, is_signal INTEGER, UNIQUE(source, channel, message_id))")
    con.commit()
    con.close()
    j = Journal(db)
    cols = {r["name"] for r in j.rows("PRAGMA table_info(channel_signals)")}
    assert "parsed" in cols
