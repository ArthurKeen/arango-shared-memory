#!/usr/bin/env python3
"""Stop hook — mine the session transcript for capture-worthy memories.

Capture is the weakest link of the shared-memory loop: recall is automatic
(SessionStart digest) but saving still depends on someone remembering
/pattern-save. This hook closes half that gap: at session end it scans the
transcript for two cheap, high-signal moments and queues them as CANDIDATES —

  - resolved failures: a tool call (a Bash command, or an MCP tool such as
    execute-aql-query / pattern-search) that errored and a similar later call
    that succeeded (a gotcha was likely solved in between);
  - user corrections: user messages that read like a correction or redirection
    (candidate `feedback` memories — the guidance should outlive this session).

Candidates are NOT saved to shared memory (a dumb hook must not write junk into
a curated corpus). They are queued to .pattern-capture-queue/<session>.json;
the next session's digest surfaces the queue and /pattern-save reviews it with
actual judgment — save the real lessons, delete the noise.

Contract: never blocks, never prints, exits 0 on ANY failure (fail-open, like
every hook in this family). Idempotent per session: re-running overwrites this
session's queue file (and removes it if the session yields no candidates).

Triage sticks. The hook runs at every stop and re-reads the whole transcript, so
without a memory of what it already queued, deleting a reviewed queue file only
lasted until the next stop, which wrote the same candidates back. A per-session
ledger (`.seen-<session>`, a dotfile with no .json suffix so the digest does not
count it) records every candidate ever queued. One that was queued before and is
no longer in the queue file was triaged, and is not queued again.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time

# The sibling lives beside this file; add its directory for importers that load it by path.
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from hook_paths import ensure_private_dir  # noqa: E402

QUEUE_DIR = ".pattern-capture-queue"
MIN_TOOL_CALLS = 5      # skip trivial sessions
MAX_CANDIDATES = 8
SNIPPET = 280           # max chars of evidence kept per candidate

# Correction-ish openers / phrases in a real user message. Deliberately tight:
# false negatives are fine (humans still save via /pattern-save); false
# positives waste reviewer attention.
#: User-role text the HARNESS produced, which must never be mined as something the
#: user said. Claude Code delivers several kinds of machine-generated content in a
#: user-role message, and one of them is hook feedback -- including this project's own
#: Stop gate. Triage of an r2g queue on 2026-11-13 found the only `user-correction`
#: among 22 candidates was the apply gate's own block message, matched on "still
#: failing" from the text describing a failed pattern application. The miner mined its
#: own gate as a lesson from the user.
HARNESS_PREFIXES = (
    "<system-reminder", "<local-command", "<command-name", "[SYSTEM",
    "Stop hook feedback:",       # the case above
    "PreToolUse:", "PostToolUse:", "UserPromptSubmit:",  # the other hook channels
    "Caveat: The messages below",                        # resumed-session preamble
    "This session is being continued from",              # compaction preamble
)

#: Records whose promptSource says the harness generated them. Used ONLY to exclude:
#: an unrecognised or absent value must never cause a genuine correction to be dropped,
#: because the field is not guaranteed across Claude Code versions and a silent stop to
#: all correction capture would be worse than the false positive this guards.
GENERATED_PROMPT_SOURCES = ("system",)


def _is_harness_text(entry, text):
    """True when this user-role text came from the harness rather than the person.

    Two independent signals, both exclusionary. The prefix list is the baseline and
    works on any transcript version. promptSource/isMeta are structural and catch
    kinds the list does not name yet.
    """
    if not text or text.startswith(HARNESS_PREFIXES):
        return True
    if entry.get("isMeta"):
        return True
    return entry.get("promptSource") in GENERATED_PROMPT_SOURCES


CORRECTION_RE = re.compile(
    r"(?:^\s*no\b(?!\s+worries)|^\s*nope\b|^\s*wrong\b|\bthat'?s\s+(?:wrong|not\s+right|not\s+what)\b"
    r"|\byou\s+should\s+have\b|\bi\s+meant\b|\binstead\s+of\s+that\b|\bdon'?t\s+do\s+that\b"
    r"|\bstop\s+doing\b|\bthat\s+broke\b|\bstill\s+(?:broken|failing|wrong)\b"
    r"|\bvery\s+weak\b|\bnot\s+acceptable\b)",
    re.IGNORECASE)

#: HTTP statuses that say a call was refused or the server broke.
_STATUS = r"(?:401|403|500)"

#: Text that marks a tool result as a failure when the harness did not flag it
#: (a failing command piped into `tail` exits 0, and an MCP tool returns its error
#: as an ordinary result). Every alternative is the SHAPE of a diagnostic, never a
#: bare word or number, because most tool output is data and prose that only
#: mentions them. Before 2026-12-25 the pattern matched `401`, `403`, `500`,
#: `failed`, `error` and `Exception` anywhere. In one queue triaged that day, 3 of
#: 8 candidates were such hits (a row count with 403 among its digits, a document
#: key holding the time 174500, the phrase "non-error results" in a requirements
#: file). Across 60 local transcripts it called a fifth of the results the harness
#: had not flagged failures, on text such as an `applied_failed: 0` counter,
#: `0 failed`, a line number, or `except Exception` in source being read. A missed
#: failure costs one candidate. A false one costs the reviewer's attention at every
#: triage, so an alternative that cannot tell the two apart is left out.
ERROR_MARKER_RE = re.compile("|".join((
    r"Traceback \(most recent call last\)",
    r"command not found",
    r"No such file or directory",
    r"ERR \d{3,4}",                                    # ArangoDB: [HTTP 400][ERR 1501]
    r"\bfatal:",
    r"\"error\"\s*:\s*\"",                             # MCP error envelope
    r"✗",
    # error: as a diagnostic prefix. Not opening a string literal or filling a
    # format placeholder ("error: {err}"), which is source being read, and not a
    # Rust path (Error::Parse).
    r"(?<![\"'`])\berror:(?!:)(?!\s*\{[\w.!:]*\})",
    r"^\s*(?-i:Error|ERROR)\b(?!::)",                  # ERROR tests/x.py - ImportError
    r"\berror\s*\[[A-Z]\d+\]",                         # rustc: error[E0308]
    r"\berror [A-Z]{1,4}\d{3,}\b",                     # tsc, csc, msvc: error TS2304
    r"(?<![\d.])[1-9]\d* errors?\b",                   # pytest, ruff, mypy: 2 errors
    # FAILED in capitals is a test runner's verdict; in lower case it is a counter
    # name or prose unless a count of at least one comes before it.
    r"(?-i:\bFAILED\b)",
    r"(?<![\d.])[1-9]\d* failed\b",                    # pytest: 3 failed, 9 passed
    r"\.{3,}Failed\b",                                 # pre-commit: hook........Failed
    # A raised exception, not `except Exception:` in source.
    r"(?-i:(?<!except )(?<![\w.])[\w.]*(?:Exception|EXCEPTION):)",
    r"\bException in thread\b",
    # A status code only where something says it is one.
    r"\bHTTP(?:/\d(?:\.\d)?)?[ :]\s*" + _STATUS + r"\b",
    r"(?<!\()\bstatus(?:[ _-]?code)?[\"']?\s*[:=]?\s*[\"']?" + _STATUS + r"\b",
    r"\b(?:error[ _-]?)?code[\"']?\s*[:=]\s*[\"']?" + _STATUS + r"\b",
    _STATUS + r"\s+(?:Unauthorized|Forbidden|Internal Server Error|(?:Client|Server) Error)\b",
)), re.IGNORECASE | re.MULTILINE)


def _last_segment_head(command):
    """First token of the last pipeline/&&-segment — the program that actually ran.

    'cd ~/x && pytest -q' -> 'pytest'; 'a | b; c' -> 'c'. Good enough to say a
    later success is "the same kind of command" as an earlier failure.
    """
    segments = [s.strip() for s in re.split(r"&&|\|\||[;|]", command or "") if s.strip()]
    if not segments:
        return None
    head = segments[-1].split()
    return head[0] if head else None


def _text_of(content):
    """Flatten a tool_result / message content field to text (defensively)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n".join(parts)
    return ""


def _clean(text, limit=SNIPPET):
    return re.sub(r"\s+", " ", text or "").strip()[:limit]


def _event_identity(name, command):
    """A stable key + human label for a tool call, or (None, None) to skip.

    Bash is keyed by the program that actually ran; MCP tools (hyphenated names
    like execute-aql-query, pattern-search) by their tool name. Edit/Write/Read
    and other benign-churn tools are skipped — a fail→success there rarely means
    a gotcha was solved, and false positives waste reviewer attention.
    """
    if name == "Bash":
        return _last_segment_head(command), _clean(command, 160)
    if name and "-" in name:   # MCP tool
        return name, name
    return None, None


def mine(transcript_path):
    """Return (candidates, tool_call_count) mined from a Claude Code JSONL transcript."""
    candidates, tool_calls = _mine_all(transcript_path)
    return candidates[:MAX_CANDIDATES], tool_calls


def _mine_all(transcript_path):
    """Every candidate in the transcript, uncapped, so triaged ones can be dropped
    before the cap rather than crowding out the ones nobody has seen."""
    tool_use = {}          # id -> {"name","command"}
    tool_events = []       # ordered: {"key","label","ok"} across Bash + MCP tools
    corrections = []

    with open(transcript_path, encoding="utf-8") as fh:
        for line in fh:
            try:
                entry = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            msg = entry.get("message") or {}
            content = msg.get("content")
            etype = entry.get("type")

            if etype == "assistant" and isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        tool_use[block.get("id")] = {
                            "name": block.get("name"),
                            "command": (block.get("input") or {}).get("command", "")}

            elif etype == "user":
                if isinstance(content, list):
                    plain = []
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") == "tool_result":
                            tu = tool_use.get(block.get("tool_use_id"))
                            if not tu:
                                continue
                            key, label = _event_identity(tu.get("name"), tu.get("command"))
                            if not key:
                                continue
                            out = _text_of(block.get("content"))
                            failed = bool(block.get("is_error")) or bool(
                                ERROR_MARKER_RE.search(out[:2000]))
                            tool_events.append({"key": key, "label": label, "ok": not failed})
                        elif block.get("type") == "text":
                            plain.append(block.get("text") or "")
                    text = "\n".join(plain)
                elif isinstance(content, str):
                    text = content
                else:
                    text = ""
                # skip harness/meta pseudo-messages; keep genuine typed input
                if not _is_harness_text(entry, text):
                    if CORRECTION_RE.search(text[:400]):
                        corrections.append(_clean(text))

    # resolved failures: a tool (by key) failed, then the same key later succeeded
    candidates, seen = [], set()
    for i, ev in enumerate(tool_events):
        if ev["ok"] or not ev["key"] or ev["key"] in seen:
            continue
        for later in tool_events[i + 1:]:
            if later["key"] == ev["key"] and later["ok"]:
                seen.add(ev["key"])
                candidates.append({
                    "kind": "resolved-failure",
                    "summary": f"'{ev['key']}' failed and later succeeded — "
                               "a gotcha was likely solved in between",
                    "evidence": {"failed": ev["label"], "succeeded": later["label"]}})
                break

    for c in corrections[:4]:
        candidates.append({"kind": "user-correction",
                           "summary": "user correction/redirection — candidate feedback memory",
                           "evidence": {"message": c}})

    return candidates, len(tool_events)


def fingerprint(candidate):
    """A stable identity for a candidate across re-runs over the same transcript."""
    blob = json.dumps(candidate, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def triaged(queue_file, ledger_file):
    """Fingerprints queued in an earlier run that are no longer in the queue file.

    The documented triage is deleting the file (or removing entries from it), so
    anything the ledger remembers queuing that the file no longer holds was
    reviewed. A queue file that exists but cannot be read keeps everything pending
    rather than guessing.
    """
    seen = set(_read_json(ledger_file, {}).get("queued", []))
    if not os.path.exists(queue_file):
        return seen
    queued = _read_json(queue_file, None)
    if not isinstance(queued, dict):
        return set()
    still = {fingerprint(c) for c in queued.get("candidates", []) if isinstance(c, dict)}
    return seen - still


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:  # noqa: BLE001
        return 0
    transcript = payload.get("transcript_path") or ""
    if not transcript or not os.path.isfile(transcript):
        return 0
    session = payload.get("session_id") or os.path.splitext(os.path.basename(transcript))[0]
    session = re.sub(r"[^A-Za-z0-9_-]", "-", str(session))[:80]
    queue_file = os.path.join(QUEUE_DIR, f"{session}.json")
    ledger_file = os.path.join(QUEUE_DIR, f".seen-{session}")

    candidates, tool_calls = _mine_all(transcript)
    done = triaged(queue_file, ledger_file)
    candidates = [c for c in candidates if fingerprint(c) not in done][:MAX_CANDIDATES]

    if not candidates or tool_calls < MIN_TOOL_CALLS:
        # idempotency: a re-run that finds nothing clears this session's stale file
        try:
            os.remove(queue_file)
        except OSError:
            pass
        return 0

    ensure_private_dir(QUEUE_DIR)
    with open(queue_file, "w", encoding="utf-8") as fh:
        json.dump({"session_id": session,
                   "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                   "note": "Candidate memories mined from the session transcript. "
                           "Review with /pattern-save: save the real lessons "
                           "(pattern/feedback), then delete this file.",
                   "candidates": candidates}, fh, indent=2)
    queued = set(_read_json(ledger_file, {}).get("queued", []))
    queued.update(fingerprint(c) for c in candidates)
    with open(ledger_file, "w", encoding="utf-8") as fh:
        json.dump({"session_id": session, "queued": sorted(queued)}, fh)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001 — fail open: never block or break a stop
        raise SystemExit(0)
