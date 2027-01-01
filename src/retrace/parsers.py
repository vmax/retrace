"""Tolerant transcript parsing.

Both Claude Code and Codex CLI document their transcript format as internal and
reshape it between releases. So nothing in this module asserts a layout: there
are no dataclasses, no TypedDicts and no strict deserialisation. Field
extraction looks for text-bearing *shapes*, every scalar bound for a DB column
goes through `as_text`, and an unrecognised shape yields no text rather than an
exception.

Observed in the wild, all of which used to crash a stricter parser:
``type`` as a dict (JSON Schema fragments nest it as an object, which is
unhashable and blows up set membership), ``role`` as a list, ``timestamp`` as a
dict.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from urllib.parse import unquote, urlparse

from .config import PRESCAN_BYTES

TEXT_KEYS = frozenset(
    {"text", "output_text", "input_text", "summary_text", "reasoning_text"}
)

TOOL_CALL_KEYS = frozenset(
    {"tool_use", "function_call", "custom_tool_call", "local_shell_call"}
)
TOOL_RESULT_KEYS = frozenset(
    {"tool_result", "function_call_output", "custom_tool_call_output"}
)

#: Keys `harvest` refuses to descend into.
#:
#: Tool declarations carry JSON Schema, which is where the dict-valued ``type``
#: comes from, and Codex writes its entire system prompt into ``instructions``
#: on every single session - indexing that would add hundreds of identical
#: copies of the same paragraph to the corpus.
SKIP_KEYS = frozenset(
    {
        "uuid", "parentUuid", "id", "call_id", "signature", "encrypted_content",
        "input_schema", "parameters", "properties", "tools", "instructions",
        "tool_choice", "schema", "$defs", "definitions",
    }
)

MAX_DEPTH = 12


def as_text(v, limit: int | None = 120) -> str | None:
    """Coerce anything a transcript can hold into a string (or None).

    Transcript fields are not type-stable across CLI versions; never let a dict
    or a list reach a TEXT column.
    """
    if v is None:
        return None
    if isinstance(v, str):
        return v[:limit] if limit else v
    if isinstance(v, (int, float, bool)):
        return str(v)
    try:
        s = json.dumps(v, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        s = str(v)
    return s[:limit] if limit else s


def _kind(node) -> str | None:
    """``node["type"]``, but only if it is a string.

    A JSON Schema fragment gives ``{"type": {"type": "string"}}``; a dict is
    unhashable, so a bare ``node.get("type") in SOME_SET`` raises TypeError.
    """
    t = node.get("type")
    return t if isinstance(t, str) else None


def harvest(node, out: list[str], include_tools: bool = False, depth: int = 0) -> None:
    """Append every text-bearing string reachable from ``node`` to ``out``."""
    if depth > MAX_DEPTH or node is None or isinstance(node, (str, int, float, bool)):
        return
    if isinstance(node, list):
        for v in node:
            harvest(v, out, include_tools, depth + 1)
        return
    if not isinstance(node, dict):
        return

    t = _kind(node)

    if t in TEXT_KEYS or t is None:
        if isinstance(node.get("text"), str):
            out.append(node["text"])
            return
    if t == "thinking" and isinstance(node.get("thinking"), str):
        out.append(node["thinking"])
        return
    if t in TOOL_CALL_KEYS:
        if include_tools:
            name = as_text(node.get("name") or node.get("tool_name") or "?")
            args = node.get("input", node.get("arguments", node.get("action", "")))
            if not isinstance(args, str):
                args = as_text(args, 4000) or ""
            out.append(f"[tool:{name}] {args[:4000]}")
        return
    if t in TOOL_RESULT_KEYS:
        if include_tools:
            body = node.get("content", node.get("output", ""))
            if not isinstance(body, str):
                body = as_text(body, 4000) or ""
            out.append(f"[result] {body[:4000]}")
        return

    for k, v in node.items():
        if k in SKIP_KEYS:
            continue
        harvest(v, out, include_tools, depth + 1)


def _entry(role, ts, text, session, cwd, key=None) -> dict:
    """A parsed line. Deliberately a plain dict: the shape of the input is not
    stable enough to justify a type, and callers only read these five fields."""
    return {
        "role": role or "?",
        "ts": ts,
        "text": text or "",
        "session": session,
        "cwd": cwd,
        "key": key,
    }


_SYSTEM_REMINDER_RE = re.compile(
    r"<system-reminder>.*?(?:</system-reminder>|\Z)", re.DOTALL
)
_EXCESS_BLANKS_RE = re.compile(r"\n{3,}")


def strip_system_reminders(text: str) -> str:
    """Remove Claude Code's injected ``<system-reminder>`` blocks.

    Claude Code injects these both alongside ``tool_result`` blocks (so when
    ``include_tools=False`` they otherwise survive as standalone user messages)
    and inside ordinary user turns. They are harness boilerplate, not user text.
    """
    if not text or "<system-reminder>" not in text:
        return text
    cleaned = _SYSTEM_REMINDER_RE.sub("", text)
    return _EXCESS_BLANKS_RE.sub("\n\n", cleaned).strip()


def parse_claude(obj: dict, fallback_session: str, include_tools: bool = False):
    kind = as_text(obj.get("type"), 40)
    sess = as_text(obj.get("sessionId"), 80) or fallback_session
    ts = as_text(obj.get("timestamp"), 40)
    cwd = as_text(obj.get("cwd"), 400)
    uid = as_text(obj.get("uuid"), 80)

    if kind == "summary":
        return _entry(
            "summary", ts, as_text(obj.get("summary"), None) or "", sess, cwd,
            uid or as_text(obj.get("leafUuid"), 80),
        )

    msg = obj.get("message")
    if not isinstance(msg, dict):
        return None
    role = as_text(msg.get("role"), 40) or kind or "?"
    if not include_tools and role.split("/", 1)[0] == "system":
        # Harness-injected system messages (SessionStart hooks, environment
        # dumps) are not conversation turns; excluded by default (rule 10).
        return None
    if obj.get("isSidechain"):
        role = f"{role}/sub"          # subagent turns are still user/assistant turns

    parts: list[str] = []
    content = msg.get("content")
    if isinstance(content, str):
        parts.append(content)
    else:
        harvest(content, parts, include_tools)

    text = "\n".join(parts)
    if not include_tools:
        text = strip_system_reminders(text)
    return _entry(role, ts, text, sess, cwd, uid)


#: Codex roles that carry harness/sandbox instructions or internal state rather
#: than conversation turns. Excluded by default (AGENTS.md rule 10).
_CODEX_NOISE_ROLES = frozenset({"developer", "system", "world_state", "compacted"})

#: Standalone boilerplate blocks Codex injects as ``role: "user"`` messages at
#: session start (never combined with real user prompts).
_CODEX_USER_BOILERPLATE = (
    "<environment_context>",
    "# AGENTS.md instructions for",
)


def parse_codex(obj: dict, fallback_session: str, include_tools: bool = False):
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
    # The kind marker lives at the top level in some versions and inside payload
    # in others; payload wins when both are present. Reading only one of the two
    # silently broke session-id extraction, which broke `codex resume`.
    ptype = as_text(payload.get("type"), 60)
    otype = as_text(obj.get("type"), 60)
    kinds = {k for k in (ptype, otype) if k}
    ts = as_text(obj.get("timestamp"), 40) or as_text(payload.get("timestamp"), 40)
    cwd = as_text(payload.get("cwd"), 400)

    if kinds & {"session_meta", "turn_context"}:
        # Metadata only: no searchable body, but it carries the cwd and the real
        # session id - the one `codex resume` accepts, which is not the filename
        # stem. Tool schemas hang off here too and are deliberately not walked.
        return _entry(
            "meta", ts, "", as_text(payload.get("id"), 80) or fallback_session, cwd
        )
    if kinds & {"event_msg", "state"}:
        return None

    role = as_text(payload.get("role"), 40) or ptype or otype or "?"
    if not include_tools and role.split("/", 1)[0] in _CODEX_NOISE_ROLES:
        return None
    uid = as_text(payload.get("id") or obj.get("id"), 80)

    parts: list[str] = []
    content = payload.get("content")
    if isinstance(content, str):
        parts.append(content)
    elif content is not None:
        harvest(content, parts, include_tools)
    else:
        harvest(payload, parts, include_tools)

    text = "\n".join(parts)
    if (
        not include_tools
        and role.split("/", 1)[0] == "user"
        and text.lstrip().startswith(_CODEX_USER_BOILERPLATE)
    ):
        return None

    return _entry(role, ts, text, fallback_session, cwd, uid)


_AGY_USER_REQ_RE = re.compile(
    r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL
)
_AGY_META_TAG_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE|MEMORY)>.*?"
    r"</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE|MEMORY)>",
    re.DOTALL,
)
_T3_WRAPPER_TAG_RE = re.compile(
    r"<(?:t3_code_instructions|runtime_info)>.*?"
    r"(?:</(?:t3_code_instructions|runtime_info)>|\Z)",
    re.DOTALL,
)
_T3_USER_REQ_RE = re.compile(
    r"<user_request>\s*(.*?)\s*</user_request>", re.DOTALL
)
_AGY_BOILERPLATE_TITLE_RE = re.compile(
    r"\bt3\s+code\s+interaction\s+mode\b", re.IGNORECASE
)


def _strip_t3_wrappers(text: str) -> str:
    """Remove T3 Code's ACP prompt wrappers around the user's message.

    T3 Code drives ``agy acp`` by wrapping prompts in
    ``<t3_code_instructions>``, ``<user_request>``, and ``<runtime_info>``
    inside Antigravity's ``<USER_REQUEST>``. Stripping them keeps ~3.5KB of
    repeated harness boilerplate out of FTS5 and lets the real prompt appear
    in titles and previews.
    """
    if not text or "<" not in text:
        return text
    had_t3 = "<t3_code_instructions>" in text or "<runtime_info>" in text
    cleaned = _T3_WRAPPER_TAG_RE.sub("", text).strip()
    if had_t3 and "<user_request>" in cleaned:
        reqs = [m.strip() for m in _T3_USER_REQ_RE.findall(cleaned) if m.strip()]
        if reqs:
            return "\n\n".join(reqs)
    m = _T3_USER_REQ_RE.fullmatch(cleaned)
    if m:
        return m.group(1).strip()
    return _EXCESS_BLANKS_RE.sub("\n\n", cleaned).strip()


def _unwrap_agy_user(text: str) -> str:
    """Extract the user's message from Antigravity's tagged prompt wrapper.

    Antigravity wraps user turns in ``<USER_REQUEST>...</USER_REQUEST>``
    followed by ``<ADDITIONAL_METADATA>`` (local time) and
    ``<USER_SETTINGS_CHANGE>``. Leaving the wrapper on both pollutes FTS5 with
    repeated boilerplate and makes ``query.clean_title`` reject every title as
    markup (it starts with ``<``).
    """
    if "<USER_REQUEST>" in text:
        raw_reqs = _AGY_USER_REQ_RE.findall(text)
        if raw_reqs:
            reqs = [
                cleaned
                for m in raw_reqs
                if (cleaned := _strip_t3_wrappers(m.strip()))
            ]
            return "\n\n".join(reqs)
    return _strip_t3_wrappers(_AGY_META_TAG_RE.sub("", text).strip())


def parse_agy(obj: dict, fallback_session: str, include_tools: bool = False):
    kind = as_text(obj.get("type"), 60)
    src = as_text(obj.get("source"), 60)
    ts = as_text(obj.get("created_at") or obj.get("timestamp"), 40)
    cwd = as_text(obj.get("cwd") or obj.get("workspace"), 400)
    sess = (
        as_text(
            obj.get("conversation_id")
            or obj.get("conversationId")
            or obj.get("sessionId"),
            80,
        )
        or fallback_session
    )
    step = obj.get("step_index")
    if isinstance(step, (int, str)) and not isinstance(step, bool) and str(step) != "":
        key = f"step:{step}"
    else:
        key = as_text(obj.get("response_id") or obj.get("id") or obj.get("uuid"), 80)

    if (
        kind == "USER_INPUT"
        or (kind is None and src and src.startswith("USER"))
        or (src == "USER_EXPLICIT" and kind != "SYSTEM_MESSAGE")
    ):
        parts: list[str] = []
        content = obj.get("content")
        if isinstance(content, str):
            unwrapped = _unwrap_agy_user(content)
            if unwrapped:
                parts.append(unwrapped)
        elif content is not None:
            harvest(content, parts, include_tools)
        return _entry("user", ts, "\n".join(parts), sess, cwd, key)

    if kind == "PLANNER_RESPONSE":
        parts = []
        thinking = obj.get("thinking")
        if isinstance(thinking, str) and thinking.strip():
            parts.append(thinking)
        content = obj.get("content")
        if isinstance(content, str):
            if content.strip():
                parts.append(content)
        elif content is not None:
            harvest(content, parts, include_tools)
        if include_tools:
            tool_calls = obj.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    name = as_text(tc.get("name") or tc.get("tool_name") or "?")
                    args = tc.get("args", tc.get("arguments", tc.get("input", "")))
                    if not isinstance(args, str):
                        args = as_text(args, 4000) or ""
                    parts.append(f"[tool:{name}] {args[:4000]}")
        return _entry("assistant", ts, "\n".join(parts), sess, cwd, key)

    # Tool outputs (GENERIC, etc.) and SYSTEM_MESSAGE carry command output and
    # file reads: excluded by default (AGENTS.md rule 10).
    if not include_tools:
        return None

    role = "system" if (kind == "SYSTEM_MESSAGE" or src == "SYSTEM") else "tool"
    content = obj.get("content")
    if isinstance(content, str):
        body = content
    elif content is not None:
        parts = []
        harvest(content, parts, include_tools)
        body = "\n".join(parts) if parts else (as_text(content, 4000) or "")
    else:
        body = ""
    if not body.strip():
        return None
    text = body[:4000] if role == "system" else f"[result] {body[:4000]}"
    return _entry(role, ts, text, sess, cwd, key)


PARSERS = {"claude": parse_claude, "codex": parse_codex, "agy": parse_agy}


# ------------------------------------------------------------------- prescans

# Claude Code has real session names (`claude -n`, /rename, ctrl-R in its own
# picker). We read one if the transcript carries it, and never write it.
#
# Two places it has been seen. Some versions may put it in a field; current ones
# record the slash command in the conversation itself, as a user entry whose text
# contains:
#
#     <command-name>/rename</command-name>
#     <command-message>rename</command-message>
#     <command-args>the-new-name</command-args>
#
# That entry can be anywhere in the file - a rename usually happens once the
# session has a subject, i.e. late - so it is picked up per line while indexing
# rather than by a bounded prescan of the head. Last one wins: renames append.
NAME_RE = re.compile(
    rb'"(?:sessionName|session_name|customName)"\s*:\s*"((?:[^"\\]|\\.)*)"'
)
RENAME_RE = re.compile(
    r"<command-name>\s*/rename\s*</command-name>\s*(?:\\n|\s)*"
    r"<command-message>\s*rename\s*</command-message>\s*(?:\\n|\s)*"
    r"<command-args>\s*(.*?)\s*</command-args>",
    re.DOTALL,
)


def codex_names(path: Path) -> dict[str, str]:
    """Codex's session name index, ``{session id: name}``.

    Codex renames are not in the transcript at all - they live in a sibling
    ``session_index.jsonl``. Absent file, unreadable file, or a line in a shape we
    do not recognise all mean "no names", never an error.
    """
    out: dict[str, str] = {}
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                sid = as_text(obj.get("id"), 80)
                name = as_text(obj.get("thread_name") or obj.get("name"), 200)
                if sid and name:
                    out[sid] = name          # later lines win
    except OSError:
        return out
    return out
CWD_RE = re.compile(rb'"cwd"\s*:\s*"((?:[^"\\]|\\.)*)"')
UUID_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)

def codex_sid(blob: bytes, stem: str) -> str | None:
    """The id `codex resume` accepts: ``payload.id`` of the ``session_meta``
    line, else a UUID in the filename.

    A bare regex for ``"id"`` would happily match the first tool call's id, so
    this actually parses the opening lines - there are only ever a handful before
    session_meta appears, and a failure to parse just falls through.
    """
    for raw in blob.split(b"\n", 40)[:40]:
        if b"session_meta" not in raw:
            continue
        try:
            obj = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
        sid = as_text(payload.get("id"), 80)
        if sid:
            return sid
    m = UUID_RE.search(stem)
    return m.group(1) if m else None


def codex_session_source(path: Path, max_line_bytes: int = PRESCAN_BYTES) -> dict:
    """Classify a Codex transcript from its ``session_meta`` header.

    Returns ``{"is_guardian": bool, "is_subagent": bool, "subagent_kind": str | None}``.
    Codex writes its internal safety-review sub-sessions (``guardian``) into
    the same ``~/.codex/sessions`` tree as real user sessions, tagged via
    ``source.subagent.other == "guardian"`` or ``thread_source == "guardian_review"``.
    Reads line-by-line up to ``max_line_bytes`` because ``session_meta`` embeds
    Codex's full ``instructions`` prompt (often 10–30KB on line 1).
    """
    out = {"is_guardian": False, "is_subagent": False, "subagent_kind": None}
    try:
        with path.open("rb") as f:
            lines = []
            for _ in range(10):
                raw = f.readline(max_line_bytes)
                if not raw:
                    break
                lines.append(raw)
    except OSError:
        return out
    for raw in lines:
        if b"session_meta" not in raw:
            continue
        try:
            obj = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
        tsrc = payload.get("thread_source")
        src = payload.get("source")
        if tsrc == "guardian_review":
            out["is_guardian"] = True
            out["is_subagent"] = True
            out["subagent_kind"] = "guardian"
            return out
        if isinstance(src, dict) and "subagent" in src:
            out["is_subagent"] = True
            sub = src.get("subagent")
            if isinstance(sub, str):
                out["subagent_kind"] = sub
                if sub == "guardian":
                    out["is_guardian"] = True
            elif isinstance(sub, dict):
                other = sub.get("other")
                if isinstance(other, str):
                    out["subagent_kind"] = other
                    if other == "guardian":
                        out["is_guardian"] = True
                elif "thread_spawn" in sub:
                    out["subagent_kind"] = "thread_spawn"
            return out
        if tsrc == "subagent":
            out["is_subagent"] = True
            out["subagent_kind"] = "subagent"
            return out
        return out
    return out


def _unjson(raw: bytes) -> str | None:
    try:
        v = json.loads(b'"' + raw + b'"')
    except ValueError:
        return None
    return v if isinstance(v, str) else None


def rename_from_text(text: str) -> str | None:
    """The name a ``/rename`` entry sets, if this is one.

    Requires the ``<command-message>rename</command-message>`` middle element, so
    a conversation that merely *quotes* the markup - which happens as soon as
    anyone works on tooling like this - is not mistaken for a rename.
    """
    if not text or "/rename" not in text:
        return None
    m = RENAME_RE.search(text)
    if not m:
        return None
    name = re.sub(r"\s+", " ", m.group(1)).strip()
    return name[:200] if name else None


def cwd_values(path: Path, nbytes: int | None = None) -> list[str]:
    """Every distinct ``cwd`` in a transcript, in the order it first appears."""
    try:
        with path.open("rb") as f:
            blob = f.read() if nbytes is None else f.read(nbytes)
    except OSError:
        return []
    out: list[str] = []
    for m in CWD_RE.finditer(blob):
        v = _unjson(m.group(1))
        if v and v not in out:
            out.append(v)
    return out


def origin_cwd(source: str, path: Path) -> str | None:
    """The directory a Claude Code session *started* in, or None.

    This is the one that matters for resuming, and it is not the same thing as
    the project label. A session can `cd` while it runs - each entry records the
    cwd at the time - but the transcript stays in the slugged directory of where
    it started. `claude --resume <id>` scopes its lookup to the slug of the
    current directory, so resuming from the last-seen cwd looks in a directory
    that does not contain the transcript and reports
    ``No conversation found with session ID``.

    Found by matching, not by un-slugging: the slug replaces every ``/`` with
    ``-`` and is therefore ambiguous for any directory whose name contains a
    hyphen. Matching a recorded cwd against the directory name has no such
    problem.
    """
    if source != "claude":
        return None
    want = path.parent.name
    for cwd in cwd_values(path):
        if cwd.replace("/", "-") == want:
            return cwd
    return None


def unslug(source: str, path: Path) -> str:
    """Reverse Claude Code's cwd slug. Lossy - a real ``cwd`` beats this.

    ``-home-max-fingular-infra`` reverses to ``/home/max/fingular/infra``, which
    is wrong whenever a directory name contains a hyphen.
    """
    if source != "claude":
        return ""
    d = path.parent.name
    return "/" + d.lstrip("-").replace("-", "/") if d.startswith("-") else d


def agy_sid(path: Path) -> str | None:
    """Conversation id from Antigravity's transcript path.

    Transcripts live at ``<root>/<id>/.system_generated/logs/transcript.jsonl``,
    so the filename stem is always ``transcript``, not the session id.
    """
    parts = path.parts
    if len(parts) >= 4 and parts[-2] == "logs" and parts[-3] == ".system_generated":
        return parts[-4]
    for part in reversed(parts[:-1]):
        m = UUID_RE.search(part)
        if m:
            return m.group(1)
    parent = path.parent.name
    return parent if parent and parent != "logs" else None


def _uri_to_path(uri) -> str | None:
    if not isinstance(uri, str) or not uri:
        return None
    if uri.startswith("file://"):
        parsed = urlparse(uri)
        return unquote(parsed.path) or None
    return uri


def _first_workspace(raw) -> str | None:
    if not raw:
        return None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            raw = json.loads(s)
        except ValueError:
            return _uri_to_path(s)
    if isinstance(raw, list):
        for item in raw:
            p = _uri_to_path(item)
            if p:
                return p
    elif isinstance(raw, str):
        return _uri_to_path(raw)
    return None


def agy_summaries(path: Path) -> dict[str, dict]:
    """Read Antigravity's ``conversation_summaries.db`` read-only.

    Returns ``{conversation_id: {"title": ..., "project": ..., "parent": ...}}``.
    Absent, unreadable, or reshaped databases return whatever could be read,
    never an exception.
    """
    out: dict[str, dict] = {}
    if not path.is_file():
        return out
    con = None
    try:
        con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        cols = {
            r[1] for r in con.execute("PRAGMA table_info(conversation_summaries)")
        }
        if "conversation_id" not in cols:
            return out
        want = ["conversation_id"] + [
            c
            for c in ("title", "workspace_uris", "parent_conversation_id")
            if c in cols
        ]
        for row in con.execute(
            f"SELECT {', '.join(want)} FROM conversation_summaries"
        ):
            rec = dict(zip(want, row))
            cid = as_text(rec.get("conversation_id"), 80)
            if not cid:
                continue
            title = as_text(rec.get("title"), 200)
            title = title.strip() or None if title else None
            if title and _AGY_BOILERPLATE_TITLE_RE.search(title):
                # Antigravity's auto-titler reads T3 Code's injected
                # `## T3 Code interaction mode:` preamble and labels every ACP
                # thread "Configure T3 Code interaction mode". Drop it so
                # retrace falls back to the user's real opening message.
                title = None
            project = _first_workspace(rec.get("workspace_uris"))
            parent = as_text(rec.get("parent_conversation_id"), 80)
            parent = parent.strip() or None if parent else None
            out[cid] = {"title": title, "project": project, "parent": parent}
    except (sqlite3.Error, OSError):
        return out
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
    return out


def agy_history_workspaces(path: Path) -> dict[str, str]:
    """Fallback workspace map from Antigravity's ``history.jsonl``."""
    out: dict[str, str] = {}
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                cid = as_text(
                    obj.get("conversationId") or obj.get("conversation_id"), 80
                )
                ws = as_text(obj.get("workspace"), 400)
                if cid and ws:
                    out[cid] = ws
    except OSError:
        return out
    return out


def prescan(source: str, path: Path, nbytes: int = PRESCAN_BYTES) -> dict:
    """One read-only pass over the head of a transcript for its metadata.

    Returns ``{"project", "sid", "cli_name"}``. Read-only and bounded: this is
    regex over the first few hundred KB, not a parse of the whole file.
    """
    try:
        with path.open("rb") as f:
            blob = f.read(nbytes)
    except OSError:
        blob = b""

    m = CWD_RE.search(blob)
    project = (_unjson(m.group(1)) if m else None) or unslug(source, path)

    if source == "codex":
        sid = codex_sid(blob, path.stem)
    elif source == "agy":
        sid = agy_sid(path)
    else:
        sid = None

    name = None
    for m in NAME_RE.finditer(blob):   # last match wins: renames append
        name = _unjson(m.group(1))
    if name is not None and (not name or len(name) >= 200):
        name = None

    return {"project": project, "sid": sid, "cli_name": name}
