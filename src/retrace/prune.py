"""Identify and prune junk sessions from the index (and optionally from disk).

Every deletion goes through ``sessions.delete_session`` (which uses
``storage.delete_messages``), so the FTS5 external-content index stays
consistent and index-only prunes remain reversible via ``retrace restore``.
"""

from __future__ import annotations

import datetime as _dt
import re
import sqlite3
from pathlib import Path

from . import parsers, query, sessions

DEFAULT_REASONS = ("empty", "no-reply", "aborted", "trivial")
ALL_REASONS = ("empty", "no-reply", "aborted", "trivial", "subagent")

_NON_PROMPT_USER_RE = re.compile(
    r"^(?:\[Request interrupted by user|\[Image: source:|"
    r"<bash-input>|<bash-stdout>|<bash-stderr>)"
)

_ABORT_MARKER_RE = re.compile(
    r"\[Request interrupted by user|<turn_aborted>"
)

_ERROR_ONLY_RE = re.compile(
    r"(?:hit your .*(?:spend|usage|rate) limit|"
    r"API Error:\s*\d{3}|"
    r"Invalid API key|"
    r"Not logged in|"
    r"Please run /login)",
    re.IGNORECASE,
)

# Standalone greetings, typos, or smoke tests (matched against the whole
# normalised user prompt, so real requests that merely start with "Привет!"
# are never matched).
_TRIVIAL_PROMPT_RE = re.compile(
    r"^(?:"
    r"[.?!,/~-]+|"
    r"hi|hello|hey|yo|sup|ping|pong|test|testing|ok|okay|th|thx|thanks|"
    r"привет|ку|тест|ок|окей|"
    r"login|usage|status|help|exit|quit|clear|"
    r"cd\s+\.\.|!ls|ok\s+it'?s\s+alright|"
    r"reply\s+with\s+(?:just\s+)?(?:the\s+word\s+)?\w+|"
    r"what\s+is\s+\d+\s*[+*x/-]\s*\d+(?:\?.*)?|"
    r"use\s+`?t3_feedback`?\s+only\s+when.*"
    r")$",
    re.IGNORECASE | re.DOTALL,
)


def _is_real_user(role: str | None, text: str | None) -> bool:
    if not role or "user" not in role:
        return False
    if query.is_wrapper_message(role, text):
        return False
    cleaned = query.strip_injected_tags(text).strip()
    if not cleaned:
        return False
    if query.is_known_bootstrap_preamble(cleaned):
        return False
    if _NON_PROMPT_USER_RE.match(cleaned):
        return False
    return True


def _is_real_assistant(role: str | None, text: str | None) -> bool:
    if not role or "assistant" not in role:
        return False
    if query.is_wrapper_message(role, text):
        return False
    cleaned = query.strip_injected_tags(text).strip()
    if not cleaned or cleaned == "No response requested.":
        return False
    return True


def _parse_iso_day(ts: str | None) -> _dt.date | None:
    if not ts or len(ts) < 10:
        return None
    try:
        return _dt.date.fromisoformat(ts[:10])
    except ValueError:
        return None


def _is_guardian_verdict(text: str) -> bool:
    t = text.strip()
    return t.startswith('{"outcome":"allow"') or t.startswith('{"risk_level":')


def _is_trivial_prompt(text: str) -> bool:
    norm = re.sub(r"\s+", " ", text).strip().rstrip("!?.,")
    if not norm:
        return True
    return bool(_TRIVIAL_PROMPT_RE.fullmatch(norm))


def find_candidates(
    db: sqlite3.Connection,
    *,
    reasons: tuple[str, ...] | list[str] | set[str] | None = None,
    source: str | None = None,
    project: str | None = None,
    max_msgs: int | None = None,
    max_chars: int | None = None,
    max_user_turns: int | None = None,
    match_patterns: list[str] | tuple[str, ...] | None = None,
    older_than_days: int | None = None,
    include_labelled: bool = False,
    today: _dt.date | None = None,
) -> list[dict]:
    """Return sessions matching the requested junk criteria.

    Each returned item is a plain dict:
    ``{"row": session_row, "reasons": list[str], "real_user": int,
       "real_asst": int, "real_chars": int, "first_user": str}``.
    """
    compiled = [re.compile(p, re.IGNORECASE) for p in (match_patterns or ())]
    has_explicit_extra = (
        max_msgs is not None
        or max_chars is not None
        or bool(compiled)
        or (max_user_turns is not None and not reasons)
    )
    active_reasons = (
        set(reasons)
        if reasons is not None
        else (set() if has_explicit_extra else set(DEFAULT_REASONS))
    )

    cutoff: _dt.date | None = None
    if older_than_days is not None:
        ref_day = today or _dt.date.today()
        cutoff = ref_day - _dt.timedelta(days=older_than_days)

    rows = query.session_rows(db, limit=None, source=source, project=project)
    if not rows:
        return []

    by_id: dict[str, dict] = {}
    for r in rows:
        if not include_labelled and r.get("label"):
            continue
        if cutoff is not None:
            day = _parse_iso_day(r.get("last") or r.get("first"))
            if day is None or day > cutoff:
                continue
        by_id[r["session"]] = r
    if not by_id:
        return []

    # Single streaming scan over msgs for the candidate set avoids N+1 queries.
    stats: dict[str, dict] = {
        sid: {
            "ru": 0,
            "ra": 0,
            "ru_chars": 0,
            "ra_chars": 0,
            "first_ru": "",
            "last_ru": "",
            "has_abort": False,
            "all_asst_errors": True,
            "all_asst_guardian": True,
            "all_sub": True,
            "paths": set(),
            "seen": 0,
        }
        for sid in by_id
    }

    sql = "SELECT session, role, text, path FROM msgs"
    params: list = []
    if source:
        sql += " WHERE source=?"
        params.append(source)
    sql += " ORDER BY session, path, line"

    for sess, role, text, path in db.execute(sql, params):
        st = stats.get(sess)
        if st is None:
            continue
        st["seen"] += 1
        st["paths"].add(path)
        if not (role and str(role).endswith("/sub")):
            st["all_sub"] = False
        if text and _ABORT_MARKER_RE.search(text):
            st["has_abort"] = True
        if _is_real_user(role, text):
            cleaned = query.strip_injected_tags(text).strip()
            # Newer Claude Code sometimes logs the same user turn twice with
            # distinct uuids; do not double-count verbatim consecutive repeats.
            if cleaned != st["last_ru"]:
                st["ru"] += 1
                st["ru_chars"] += len(cleaned)
                st["last_ru"] = cleaned
            if not st["first_ru"]:
                st["first_ru"] = cleaned
        elif _is_real_assistant(role, text):
            cleaned = query.strip_injected_tags(text).strip()
            st["ra"] += 1
            st["ra_chars"] += len(cleaned)
            st["last_ru"] = ""
            if not _ERROR_ONLY_RE.search(cleaned):
                st["all_asst_errors"] = False
            if not _is_guardian_verdict(cleaned):
                st["all_asst_guardian"] = False

    check_subagent = "subagent" in active_reasons
    codex_sub_cache: dict[str, bool] = {}

    def _is_codex_subagent(paths: set[str]) -> bool:
        for p in paths:
            cached = codex_sub_cache.get(p)
            if cached is None:
                cached = parsers.codex_session_source(Path(p))["is_subagent"]
                codex_sub_cache[p] = cached
            if cached:
                return True
        return False

    out: list[dict] = []
    for r in rows:
        sid = r["session"]
        if sid not in by_id:
            continue
        st = stats[sid]
        if not st["seen"]:
            continue
        ru, ra = st["ru"], st["ra"]
        ru_chars, ra_chars = st["ru_chars"], st["ra_chars"]
        real_msgs = ru + ra
        real_chars = ru_chars + ra_chars

        # When combined with other criteria, --max-user-turns acts as an upper
        # guard so multi-turn conversations that started with a short prompt
        # (like "show today") are not pruned.
        if max_user_turns is not None and ru > max_user_turns:
            continue

        hit: list[str] = []

        if "empty" in active_reasons and ru == 0 and ra == 0:
            hit.append("empty")

        if "no-reply" in active_reasons and ru >= 1 and ra == 0:
            hit.append("no-reply")

        if "aborted" in active_reasons and ru <= 1 and ra >= 1:
            if (st["has_abort"] and ra_chars < 500) or st["all_asst_errors"]:
                hit.append("aborted")

        if "trivial" in active_reasons and 1 <= ru <= 2 and ra == 1:
            if (
                (_is_trivial_prompt(st["first_ru"]) and ra_chars < 350)
                or (ru_chars <= 6 and ra_chars < 250)
            ):
                hit.append("trivial")

        if check_subagent:
            if st["all_sub"]:
                hit.append("subagent")
            elif r["source"] == "codex" and (
                (ra > 0 and st["all_asst_guardian"]) or _is_codex_subagent(st["paths"])
            ):
                hit.append("subagent")

        if max_msgs is not None and real_msgs <= max_msgs:
            hit.append(f"<= {max_msgs} msgs")

        if max_chars is not None and real_chars <= max_chars:
            hit.append(f"<= {max_chars} chars")

        if compiled and st["first_ru"] and any(rx.search(st["first_ru"]) for rx in compiled):
            hit.append("match")

        if (
            max_user_turns is not None
            and not active_reasons
            and max_msgs is None
            and max_chars is None
            and not compiled
            and ru <= max_user_turns
        ):
            hit.append(f"<= {max_user_turns} user turns")

        if hit:
            out.append({
                "row": r,
                "reasons": hit,
                "real_user": ru,
                "real_asst": ra,
                "real_chars": real_chars,
                "first_user": st["first_ru"],
            })
    return out


def prune_sessions(
    db: sqlite3.Connection,
    candidates: list[dict],
    *,
    purge: bool = False,
) -> dict:
    """Drop every candidate via ``sessions.delete_session`` and report totals."""
    dropped_msgs = 0
    removed_files = 0
    errors: list[str] = []
    for item in candidates:
        n, gone, errs = sessions.delete_session(db, item["row"], purge=purge)
        dropped_msgs += n
        removed_files += gone
        errors.extend(errs)
    return {
        "sessions": len(candidates),
        "messages": dropped_msgs,
        "files": removed_files,
        "errors": errors,
    }
