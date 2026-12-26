"""Environment-derived configuration.

Every value is read through a function rather than bound at import time.
Caching the database path in a module global makes the whole tree untestable
without reimporting it, and lets a child process inherit a stale index location.
So nothing here caches.
"""

from __future__ import annotations

import os
from pathlib import Path

ENV_PREFIX = "RETRACE_"

#: per-message cap on indexed text; keeps the db lean and snippets sane
MAX_CHARS = 24_000

#: how much of a transcript the prescans read looking for cwd / id / name
PRESCAN_BYTES = 400_000

DEFAULT_SUMMARY_PROMPT = (
    "Below is a transcript of a past coding session. Summarise what was actually "
    "discussed and decided: the problem, the approach taken, the key decisions and "
    "why, what was changed, and anything left unresolved. Be concrete and concise. "
    "Do not offer to help further."
)

#: supported CLI sources, in display order
SOURCES = ("claude", "codex", "agy")

DEFAULT_RESUME = {
    "claude": "claude --resume {id}",
    "codex": "codex resume {id}",
    "agy": "agy --resume {id}",
}

# All three use documented non-interactive modes and read the transcript on
# stdin, so nothing depends on the directory the session was started in - unlike
# --resume, whose session lookup is scoped to the original project directory.
#
#   --no-session-persistence / --ephemeral : summarising must not create new
#       sessions, or retrace would index its own summaries on the next pass.
#       (Antigravity's `agy -p` has no ephemeral flag yet; --mode plan keeps it
#       read-only and --disable-slash-commands keeps transcript lines literal.)
#   --skip-git-repo-check : without it `codex exec` refuses to run outside a
#       trusted directory.
#   -s read-only : summarising must never touch the filesystem.
DEFAULT_SUMMARIZE = {
    "claude": "claude -p --no-session-persistence {prompt}",
    "codex": "codex exec --ephemeral --skip-git-repo-check -s read-only {prompt}",
    "agy": "agy -p --mode plan --disable-slash-commands {prompt}",
}


def env(name: str, default: str | None = None) -> str | None:
    """Read ``RETRACE_<name>``."""
    return os.environ.get(ENV_PREFIX + name, default)


def flag(name: str) -> bool:
    v = env(name)
    return bool(v) and v not in ("0", "", "false", "no")


def _int(name: str, default: int, minimum: int = 1) -> int:
    """A positive int, or the default.

    Nonsense in the environment must not become an exception three layers down:
    ``RETRACE_SUMMARY_TIMEOUT=-1`` would reach ``subprocess.run(timeout=-1)``, and
    ``RETRACE_SUMMARY_MAX=0`` would clamp a transcript to nothing.
    """
    try:
        value = int(env(name) or default)
    except ValueError:
        return default
    return value if value >= minimum else default


def db_path() -> Path:
    return Path(env("DB") or Path.home() / ".cache" / "retrace" / "index.db")


def _t3_agy_roots() -> list[Path]:
    """Antigravity ACP brains managed by T3 Code.

    T3 Code runs ``agy acp`` with an isolated ``--gemini-dir`` under
    ``~/.t3/userdata/providers/antigravity/<hash>/antigravity-acp/brain``
    rather than ``~/.gemini/antigravity-cli/brain``. Only existing directories
    are returned so users without T3 Code never see bogus missing-root warnings.
    """
    base = Path.home() / ".t3" / "userdata" / "providers" / "antigravity"
    if not base.is_dir():
        return []
    return sorted(p for p in base.glob("*/antigravity-acp/brain") if p.is_dir())


def agy_roots() -> list[Path]:
    """All Antigravity transcript roots, in a stable order.

    ``RETRACE_AGY_ROOT`` accepts a single path or an ``os.pathsep``-separated
    list and replaces default discovery completely (keeping tests and custom
    setups isolated from ``~/.t3``).
    """
    override = env("AGY_ROOT")
    if override:
        parts = [Path(p) for p in override.split(os.pathsep) if p]
        if parts:
            return parts
    primary = Path.home() / ".gemini" / "antigravity-cli" / "brain"
    extra = _t3_agy_roots()
    out: list[Path] = []
    if primary.is_dir() or not extra:
        out.append(primary)
    for p in extra:
        if p not in out:
            out.append(p)
    return out


def roots() -> list[tuple[str, Path]]:
    """``[(source, root)]`` in a stable order."""
    out: list[tuple[str, Path]] = [
        ("claude", Path(env("CLAUDE_ROOT") or Path.home() / ".claude" / "projects")),
        ("codex", Path(env("CODEX_ROOT") or Path.home() / ".codex" / "sessions")),
    ]
    for r in agy_roots():
        out.append(("agy", r))
    return out


def codex_index_path() -> Path:
    """Codex's own name index: ``{"id", "thread_name", "updated_at"}`` per line.

    Sits beside the sessions directory rather than inside it, which is why it is
    derived from the root instead of discovered by the transcript walk.
    """
    override = env("CODEX_INDEX")
    if override:
        return Path(override)
    return dict(roots())["codex"].parent / "session_index.jsonl"


def agy_summaries_path(root: Path | None = None) -> Path:
    """Antigravity's summary database: titles, workspace URIs, parent ids.

    Sits beside the ``brain`` directory rather than inside it, like Codex's
    ``session_index.jsonl``.
    """
    if root is None:
        override = env("AGY_SUMMARIES")
        if override:
            return Path(override)
        return agy_roots()[0].parent / "conversation_summaries.db"
    return root.parent / "conversation_summaries.db"


def agy_history_path(root: Path | None = None) -> Path:
    """Antigravity's prompt history: fallback source of conversation workspaces."""
    if root is None:
        override = env("AGY_HISTORY")
        if override:
            return Path(override)
        return agy_roots()[0].parent / "history.jsonl"
    return root.parent / "history.jsonl"


def agy_meta_sources(
    agy_brain_roots: list[Path] | None = None,
) -> list[tuple[Path, Path]]:
    """``[(summaries_db, history_jsonl)]`` for every Antigravity root.

    ``RETRACE_AGY_SUMMARIES`` / ``RETRACE_AGY_HISTORY`` override the primary
    (first) root; additional roots (such as T3 Code's ``antigravity-acp``
    providers) read the sibling files beside their own ``brain`` directory.
    """
    brain_roots = agy_roots() if agy_brain_roots is None else list(agy_brain_roots)
    if not brain_roots:
        return []
    out: list[tuple[Path, Path]] = []
    seen: set[tuple[Path, Path]] = set()
    sum_override = env("AGY_SUMMARIES")
    hist_override = env("AGY_HISTORY")
    for i, root in enumerate(brain_roots):
        sdb = (
            Path(sum_override)
            if i == 0 and sum_override
            else root.parent / "conversation_summaries.db"
        )
        hist = (
            Path(hist_override)
            if i == 0 and hist_override
            else root.parent / "history.jsonl"
        )
        pair = (sdb, hist)
        if pair not in seen:
            seen.add(pair)
            out.append(pair)
    return out


def no_auto_index() -> bool:
    return flag("NO_AUTO")


def verbose() -> bool:
    return flag("VERBOSE")


def resume_template(source: str) -> str | None:
    tpl = env(f"{source.upper()}_RESUME")
    return tpl or DEFAULT_RESUME.get(source)


def summarize_template(source: str) -> str | None:
    tpl = env(f"{source.upper()}_SUMMARIZE")
    return tpl or DEFAULT_SUMMARIZE.get(source)


def summary_prompt() -> str:
    return env("SUMMARY_PROMPT") or DEFAULT_SUMMARY_PROMPT


def summary_max() -> int:
    return _int("SUMMARY_MAX", 400_000)


def summary_timeout() -> int:
    return _int("SUMMARY_TIMEOUT", 600)


def summary_cwd() -> str | None:
    return env("SUMMARY_CWD") or None


def pager_spec() -> str:
    return env("PAGER") or os.environ.get("PAGER") or "less"
