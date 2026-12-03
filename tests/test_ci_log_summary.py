import json
from pathlib import Path
import subprocess
import sys

import pytest

from tests.ci.summarize_live_failure import summarize


ROOT = Path(__file__).resolve().parents[1]


def test_cli_only_emits_counts_for_sensitive_log_content(tmp_path):
    log = tmp_path / "gateway.log"
    log.write_text("ERROR secret=synthetic-credential\nWARNING private message body\n")
    result = subprocess.run(
        [sys.executable, str(ROOT / "tests/ci/summarize_live_failure.py"), "gateway", str(log)],
        capture_output=True, text=True, check=True,
    )
    assert json.loads(result.stdout) == {
        "gateway": {"present": True, "line_count": 2, "error_lines": 1, "warning_lines": 1},
    }
    assert result.stderr == ""


def test_missing_log_still_produces_a_summary(tmp_path):
    assert summarize(tmp_path / "missing.log") == {
        "present": False, "line_count": 0, "error_lines": 0, "warning_lines": 0,
    }


@pytest.mark.parametrize("name", ["a2a", "channels", "voice", "external-events"])
def test_live_workflows_do_not_publish_raw_logs(name):
    workflow = (ROOT / ".github/workflows" / f"live-{name}.yml").read_text()
    assert "summarize_live_failure.py" in workflow
    assert "actions/upload-artifact" not in workflow
    for line in workflow.splitlines():
        if "cat " in line or "tail " in line:
            assert not any(value in line for value in ("$GATEWAY_LOG", "$DRIVER_LOG", "$DRIVER_STATE", "/logs/", "/mock.log"))


def _state_db(path, rows):
    import sqlite3

    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, "
                       "content TEXT, tool_calls TEXT)")
    connection.executemany("INSERT INTO messages(session_id, role, content, tool_calls) VALUES (?, ?, ?, ?)", rows)
    connection.commit()
    connection.close()


def _call(name, **arguments):
    return {"id": "c", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def test_post_call_summary_reports_only_tool_names_and_redacted_sms_text(tmp_path):
    db = tmp_path / "state.db"
    sms = _call("inkbox_send_sms", to="+15551112222", text="airplane telescope kangaroo, call +1 (555) 333-4444")
    _state_db(db, [
        ("s1", "user", "Text me later, my secret plan", None),
        ("s1", "assistant", None, json.dumps([_call("inkbox_send_sms", to="+15550000000", text="unrelated body")])),
        ("s1", "user", "The call ended.\nSMS post-call tool contract:\nCall transcript: private words", None),
        ("s1", "assistant", "thinking", json.dumps([_call("tool_search", query="sms"), sms])),
        ("s1", "tool", "{\"ok\": true, \"id\": \"abcdefghijklmnopqrstuvwxyz123456\"}", None),
        ("s1", "user", "[hosted_post_call_sms_correction]\nretry", None),
        ("s1", "assistant", None, json.dumps([_call("inkbox_send_sms", text="token sk-live-abc123 here")])),
    ])
    result = subprocess.run(
        [sys.executable, str(ROOT / "tests/ci/summarize_live_failure.py"), "post-call", str(db)],
        capture_output=True, text=True, check=True,
    )
    summary = json.loads(result.stdout)["post-call"]
    assert summary == {"present": True, "turns": [
        {"kind": "post_call", "tools": ["tool_search", "inkbox_send_sms"],
         "sms_text": ["airplane telescope kangaroo, call [phone]"]},
        {"kind": "correction", "tools": ["inkbox_send_sms"], "sms_text": ["[secret] here"]},
    ]}
    for private in ("secret plan", "unrelated body", "private words", "5551112222", "abcdefghijklmnop"):
        assert private not in result.stdout


def test_post_call_summary_without_a_store(tmp_path):
    from tests.ci.summarize_live_failure import post_call_turns

    assert post_call_turns(tmp_path / "missing.db") == {"present": False, "turns": []}
