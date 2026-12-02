"""Report log availability and counts without rendering log contents.

`post-call` reads the agent's session store and reports, for each post-call turn, only the tool
names it called and the redacted `text` of each SMS it sent.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sqlite3

POST_CALL_MARKERS = ("SMS post-call tool contract:", "[hosted_post_call_sms_correction]",
                     "The realtime voice call ended.")
_REDACTIONS = (
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[email]"),
    (re.compile(r"\+?\d[\d\s().-]{6,}\d"), "[phone]"),
    (re.compile(r"\b(?:sk|pk|rk|ak|key|tok|token|secret|bearer)[\w-]*[-_:= ]+\S+", re.IGNORECASE), "[secret]"),
    (re.compile(r"\b[A-Za-z0-9_-]{24,}\b"), "[token]"),
)
SMS_TEXT_LIMIT = 200


def summarize(path: Path) -> dict[str, bool | int]:
    try:
        text = path.read_text(errors="replace")
    except OSError:
        text = ""
    lines = text.splitlines()
    return {
        "present": bool(text),
        "line_count": len(lines),
        "error_lines": sum("error" in line.casefold() for line in lines),
        "warning_lines": sum("warning" in line.casefold() for line in lines),
    }


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text[:SMS_TEXT_LIMIT]


def _calls(raw: str | None) -> list[tuple[str, dict]]:
    try:
        calls = json.loads(raw or "[]")
    except ValueError:
        return []
    out = []
    for call in calls if isinstance(calls, list) else []:
        function = (call or {}).get("function") or {}
        name = function.get("name") if isinstance(function.get("name"), str) else "?"
        try:
            arguments = json.loads(function.get("arguments") or "{}")
        except (TypeError, ValueError):
            arguments = {}
        out.append((name, arguments if isinstance(arguments, dict) else {}))
    return out


def post_call_turns(path: Path) -> dict[str, object]:
    """Tool names and redacted SMS bodies for each post-call turn; never other content."""
    if not path.is_file():
        return {"present": False, "turns": []}
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT session_id, role, content, tool_calls FROM messages ORDER BY session_id, id").fetchall()
    except sqlite3.Error:
        return {"present": True, "turns": []}
    finally:
        connection.close()
    turns, current, session = [], None, None
    for session_id, role, content, tool_calls in rows:
        if session_id != session or role == "user":
            current, session = None, session_id
        if role == "user":
            text = content or ""
            if any(marker in text for marker in POST_CALL_MARKERS):
                kind = "correction" if "[hosted_post_call_sms_correction]" in text else "post_call"
                current = {"kind": kind, "tools": [], "sms_text": []}
                turns.append(current)
        elif role == "assistant" and current is not None:
            for name, arguments in _calls(tool_calls):
                current["tools"].append(name)
                if name == "inkbox_send_sms" and isinstance(arguments.get("text"), str):
                    current["sms_text"].append(redact(arguments["text"]))
    return {"present": True, "turns": turns}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=("gateway", "hermes", "driver", "mock", "post-call"))
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    result = post_call_turns(args.path) if args.kind == "post-call" else summarize(args.path)
    print(json.dumps({args.kind: result}))
