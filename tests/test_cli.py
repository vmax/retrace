from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from retrace import cli, sessions

SRC = str(Path(__file__).resolve().parents[1] / "src")


def run_cli(args, env=None):
    """Run the CLI in a fresh interpreter, so import cost is measurable."""
    e = {**os.environ, "PYTHONPATH": SRC, **(env or {})}
    return subprocess.run([sys.executable, "-m", "retrace.cli", *args],
                          capture_output=True, text=True, env=e)


# ------------------------------------------------------- the lazy-import contract

def test_cli_half_does_not_import_textual():
    """Importing Textual costs 300-500ms; `retrace s foo` may not pay it."""
    code = (
        "import sys;"
        "from retrace import cli, query, indexer, prune, sessions, actions, storage, render;"
        "print([m for m in sys.modules if m.split('.')[0] in "
        "('textual','rich','markdown_it','pygments')])"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         env={**os.environ, "PYTHONPATH": SRC})
    assert out.stdout.strip() == "[]", out.stdout


def test_search_stays_fast(indexed, env):
    """Guard on wall-clock for the whole command, cold interpreter included."""
    import time
    t0 = time.perf_counter()
    out = run_cli(["s", "ipsec"], env={"RETRACE_DB": str(env["db"])})
    elapsed = time.perf_counter() - t0
    assert out.returncode == 0, out.stderr
    assert "ipsec" in out.stdout
    assert elapsed < 0.6, f"{elapsed*1000:.0f}ms - something heavy got imported"


def test_textual_is_pinned_exactly():
    text = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    assert 'dependencies = ["textual==' in text, \
        "Textual must be pinned exactly: suspend()/restore has regressed across " \
        "minor releases and that wedges the terminal"


# ------------------------------------------------------------------- subcommands

def test_bare_invocation_is_the_browser(monkeypatch):
    called = []
    monkeypatch.setattr(cli, "cmd_browse", lambda args: called.append(args.query))
    cli.main([])
    assert called == [""]


def test_unknown_flag_is_an_argparse_error():
    out = run_cli(["--nope"])
    assert out.returncode == 2


def test_version():
    out = run_cli(["--version"])
    assert out.returncode == 0 and out.stdout.startswith("retrace ")


def test_index_reports_counts(env, capsys):
    from conftest import claude_msg, jsonl
    jsonl(env["claude"] / "-a" / "a.jsonl", [claude_msg("user", "hello", session="cli")])
    cli.main(["index"])
    out = capsys.readouterr().out
    assert "scanned 1 transcripts, +1 messages, 1 indexed" in out


def test_index_verbose_lists_skips(env, capsys, monkeypatch):
    monkeypatch.setenv("RETRACE_VERBOSE", "1")
    p = env["claude"] / "-a" / "a.jsonl"
    p.parent.mkdir(parents=True)
    p.write_text("{bad json\n")
    cli.main(["index"])
    err = capsys.readouterr().err
    assert "skipped 1 unparseable entries" in err and "invalid JSON" in err


def test_search_sessions_mode(indexed, capsys):
    cli.main(["search", "c", "--sessions"])
    out = capsys.readouterr().out
    assert "hits" in out and "sessions," in out


def test_search_bad_query_exits_1(indexed, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["s", 'NEAR("unclosed'])
    assert e.value.code == 1
    assert "bad FTS query" in capsys.readouterr().err


def test_sessions_and_projects(indexed, capsys):
    cli.main(["sessions"])
    out = capsys.readouterr().out
    assert "mikrotik" in out and "codex-real-id" in out
    cli.main(["projects"])
    out = capsys.readouterr().out
    assert "/home/max/projects/api" in out and "1 sessions" in out


def test_sessions_empty_index_exits(env, capsys):
    with pytest.raises(SystemExit):
        cli.main(["sessions"])
    assert "run: retrace index" in capsys.readouterr().err


def test_show_writes_to_stdout_when_not_a_tty(indexed, capsys):
    cli.main(["show", "codex-real-id"])
    out = capsys.readouterr().out
    assert "keyset cursor" in out


def test_name_set_print_clear(indexed, capsys):
    cli.main(["name", "claude-sess-1", "ipsec", "debugging"])
    assert "-> ipsec debugging" in capsys.readouterr().out
    cli.main(["name", "claude-sess-1"])
    assert capsys.readouterr().out.strip() == "ipsec debugging"
    cli.main(["name", "claude-sess-1", "--clear"])
    assert "cleared label" in capsys.readouterr().out
    cli.main(["name", "claude-sess-1"])
    assert capsys.readouterr().out.strip() == "(no label)"


def test_rm_index_only_then_restore(indexed, capsys):
    path = sessions.session_paths(indexed, "claude-sess-1")[0]
    cli.main(["rm", "claude-sess-1", "--index-only", "-y"])
    assert "transcript left on disk" in capsys.readouterr().out
    assert os.path.exists(path)

    cli.main(["excluded"])
    assert path in capsys.readouterr().out

    cli.main(["restore", "claude-sess-1"])
    assert "re-indexed" in capsys.readouterr().out
    db = __import__("retrace.storage", fromlist=["x"]).connect()
    assert db.execute("SELECT count(*) FROM msgs WHERE session='claude-sess-1'"
                      ).fetchone()[0] == 3


def test_restore_nothing_matching(indexed, capsys):
    with pytest.raises(SystemExit):
        cli.main(["restore", "whatever"])
    assert "nothing excluded matches" in capsys.readouterr().err


def test_excluded_when_empty(indexed, capsys):
    cli.main(["excluded"])
    assert capsys.readouterr().out.strip() == "nothing excluded"


def test_summarize_label(indexed, stubs, capsys):
    stubs.install("claude", "sys.stdout.write('A summary of the ipsec work.')")
    cli.main(["sum", "claude-sess-1", "--label"])
    assert "A summary of the ipsec work." in capsys.readouterr().out
    assert sessions.get_label(indexed, "claude-sess-1") == "A summary of the ipsec work."


def test_summarize_failure_exits_1(indexed, stubs, capsys, monkeypatch):
    monkeypatch.setenv("RETRACE_CLAUDE_SUMMARIZE", "no-such-cli {prompt}")
    with pytest.raises(SystemExit) as e:
        cli.main(["sum", "claude-sess-1"])
    assert e.value.code == 1
    assert "not on PATH" in capsys.readouterr().err


def test_stats(indexed, capsys):
    cli.main(["stats"])
    out = capsys.readouterr().out
    assert "claude" in out and "codex" in out and "labels:" in out


def test_no_index_flag_skips_the_freshness_pass(indexed, env, capsys):
    from conftest import claude_msg, jsonl
    jsonl(env["claude"] / "-new" / "n.jsonl",
          [claude_msg("user", "brand new session", session="fresh")])
    cli.main(["s", "brand", "--no-index"])
    assert "0 hits" in capsys.readouterr().out
    cli.main(["s", "brand"])
    assert "brand new session" in capsys.readouterr().out


def test_retrace_no_auto_env(indexed, env, monkeypatch, capsys):
    from conftest import claude_msg, jsonl
    monkeypatch.setenv("RETRACE_NO_AUTO", "1")
    jsonl(env["claude"] / "-new2" / "n.jsonl",
          [claude_msg("user", "also new", session="fresh2")])
    cli.main(["s", "also"])
    assert "0 hits" in capsys.readouterr().out


def test_broken_pipe_is_not_an_error(indexed, env):
    out = subprocess.run(
        f"{sys.executable} -m retrace.cli sessions -n 0 | head -1",
        shell=True, capture_output=True, text=True,
        env={**os.environ, "PYTHONPATH": SRC, "RETRACE_DB": str(env["db"])})
    assert out.returncode == 0, out.stderr
    assert "Traceback" not in out.stderr


def test_browse_refuses_an_empty_index(env, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["browse"])
    assert e.value.code == 1
    assert "index is empty" in capsys.readouterr().err


# ------------------------------------------------- filters on single-session cmds

def test_rm_honours_source(indexed, capsys):
    """--source is accepted, so it has to mean something: this must delete the
    newest *codex* session, not the newest session of either kind."""
    from retrace import sessions as S
    claude_path = S.session_paths(indexed, "claude-sess-1")[0]
    codex_path = S.session_paths(indexed, "codex-real-id")[0]
    assert S.resolve_session(indexed, "1")[0]["session"] == "codex-real-id"

    cli.main(["rm", "1", "--source", "claude", "-y"])
    assert not os.path.exists(claude_path)
    assert os.path.exists(codex_path)


def test_rm_honours_project(indexed):
    from retrace import sessions as S
    target = S.session_paths(indexed, "claude-sess-2")[0]
    cli.main(["rm", "claude-sess", "--project", "gw", "-y"])
    assert not os.path.exists(target)
    assert os.path.exists(S.session_paths(indexed, "claude-sess-1")[0])


def test_show_honours_source(indexed, capsys):
    cli.main(["show", "1", "--source", "claude"])
    assert "mikrotik" in capsys.readouterr().out


def test_name_honours_source(indexed):
    # label words first: argparse before 3.12 cannot resume a trailing nargs="*"
    # positional after an option, so `name 1 --source claude some words` is a
    # usage error there and works on 3.12+. Documented in the README.
    cli.main(["name", "1", "labelled the claude one", "--source", "claude"])
    assert sessions.get_label(indexed, "claude-sess-1") == "labelled the claude one"
    assert sessions.get_label(indexed, "codex-real-id") is None


def test_a_filter_that_excludes_everything_says_so(indexed, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["show", "codex-real-id", "--source", "claude"])
    assert e.value.code == 1
    err = capsys.readouterr().err
    assert "--source claude" in err


def test_index_reports_the_real_skipped_total(env, capsys, monkeypatch):
    monkeypatch.setenv("RETRACE_VERBOSE", "1")
    p = env["claude"] / "-a" / "a.jsonl"
    p.parent.mkdir(parents=True)
    p.write_text("{bad\n" * 700)
    cli.main(["index"])
    err = capsys.readouterr().err
    assert "skipped 700 unparseable entries" in err
    assert "200 more, not kept as examples" in err


def test_index_announces_a_tools_rebuild(env, capsys):
    from conftest import claude_msg, jsonl
    jsonl(env["claude"] / "-a" / "a.jsonl", [claude_msg("user", "hi", session="t")])
    cli.main(["index"])
    capsys.readouterr()
    cli.main(["index", "--include-tools"])
    assert "index was rebuilt" in capsys.readouterr().err


def test_search_finds_a_session_by_name(indexed, capsys):
    """A name is not message text, so FTS5 cannot match it."""
    sessions.set_label(indexed, "codex-real-id", "pagination-rework")
    cli.main(["s", "pagination-rework"])
    out = capsys.readouterr().out
    assert "1 session(s) named like that" in out
    assert "pagination-rework" in out
    assert "0 hits" in out


def test_named_sessions_are_shown_alongside_text_hits(indexed, capsys):
    """The failure this replaces: quoting a session's name anywhere gives the text
    search hits, and a name-only fallback then stays quiet about the session that
    is actually called that."""
    sessions.set_label(indexed, "codex-real-id", "conntrack")
    cli.main(["s", "conntrack"])
    out = capsys.readouterr().out
    assert "1 session(s) named like that" in out          # the session
    assert "haproxy.cfg" in out or "conntrack" in out     # and the messages
    assert "1 hits" in out


def test_search_matching_nothing_at_all_says_so(indexed, capsys):
    cli.main(["s", "zzzznotanywhere"])
    assert "nothing matched" in capsys.readouterr().err


def test_search_sessions_mode_includes_named_sessions(indexed, capsys):
    sessions.set_label(indexed, "codex-real-id", "unique-session-label")
    cli.main(["s", "unique-session-label", "--sessions"])
    out = capsys.readouterr().out
    assert "1 session(s) named like that" in out
    assert "unique-session-label" in out


def test_cli_agy_source_filter_and_summarize(indexed, env, stubs, capsys):
    from conftest import agy_assistant, agy_summaries_db, agy_transcript_path, agy_user, jsonl

    cid = "55555555-1111-2222-3333-444444444444"
    jsonl(agy_transcript_path(env["agy"], cid), [
        agy_user("antigravity unique needle", step=0),
        agy_assistant("antigravity reply", step=1),
    ])
    agy_summaries_db(env["agy"], [(cid, "agy-session", '["file:///work/agy"]', "")])

    cli.main(["sessions", "--source", "agy"])
    out = capsys.readouterr().out
    assert "agy-session" in out and "codex-real-id" not in out

    cli.main(["s", "needle", "--source", "agy"])
    assert "antigravity unique needle" in capsys.readouterr().out

    stubs.install("agy", "sys.stdout.write('summarised by agy')")
    cli.main(["sum", cid, "--with", "agy"])
    assert "summarised by agy" in capsys.readouterr().out


def test_prune_categories_dry_run_index_only_purge_and_filters(db, env, capsys):
    from retrace import indexer, storage
    from conftest import (
        agy_assistant,
        agy_summaries_db,
        agy_transcript_path,
        claude_msg,
        codex_meta,
        codex_msg,
        jsonl,
    )

    cdir = env["claude"] / "-work-app"
    # 1. Empty wrapper-only session
    jsonl(cdir / "empty.jsonl", [
        claude_msg("user", "<local-command-caveat>local</local-command-caveat>",
                   session="s-empty", ts="2026-05-01T10:00:00Z", cwd="/work/app"),
        claude_msg("user", "<command-name>/recap</command-name>",
                   session="s-empty", ts="2026-05-01T10:00:01Z", cwd="/work/app"),
    ])
    # 2. First prompt, no assistant reply
    jsonl(cdir / "noreply.jsonl", [
        claude_msg("user", "fix the deploy",
                   session="s-noreply", ts="2026-05-02T10:00:00Z", cwd="/work/app"),
    ])
    # 3. Aborted on first turn
    jsonl(cdir / "aborted.jsonl", [
        claude_msg("user", "rewrite the module",
                   session="s-aborted", ts="2026-05-03T10:00:00Z", cwd="/work/app"),
        claude_msg("assistant", "Checking the files...",
                   session="s-aborted", ts="2026-05-03T10:00:02Z", cwd="/work/app"),
        claude_msg("user", "[Request interrupted by user]",
                   session="s-aborted", ts="2026-05-03T10:00:03Z", cwd="/work/app"),
    ])
    # 4. Trivial ping
    jsonl(cdir / "trivial.jsonl", [
        claude_msg("user", "hi",
                   session="s-trivial", ts="2026-05-04T10:00:00Z", cwd="/work/app"),
        claude_msg("assistant", "Hi! What would you like to work on?",
                   session="s-trivial", ts="2026-05-04T10:00:01Z", cwd="/work/app"),
    ])
    # 5. Skill slash command with real assistant work -> MUST NOT be pruned!
    jsonl(cdir / "skill.jsonl", [
        claude_msg("user", "<command-name>/support</command-name>",
                   session="s-skill", ts="2026-05-05T10:00:00Z", cwd="/work/app"),
        claude_msg("assistant", "Investigated the ticket and fixed the root cause in billing.",
                   session="s-skill", ts="2026-05-05T10:00:10Z", cwd="/work/app"),
    ])
    # 6. Normal real session -> MUST NOT be pruned!
    jsonl(cdir / "real.jsonl", [
        claude_msg("user", "debug haproxy 502 errors",
                   session="s-real", ts="2026-05-06T10:00:00Z", cwd="/work/app"),
        claude_msg("assistant", "Let's inspect the backend health checks and timeouts in haproxy.cfg.",
                   session="s-real", ts="2026-05-06T10:00:10Z", cwd="/work/app"),
    ])
    # 7. Labelled empty session -> protected by default unless --include-labelled
    jsonl(cdir / "labelled.jsonl", [
        claude_msg("user", "kept prompt",
                   session="s-labelled", ts="2026-05-07T10:00:00Z", cwd="/work/app"),
    ])
    # 8. Codex thread_spawn subagent
    jsonl(env["codex"] / "2026" / "05" / "08" / "rollout-sub.jsonl", [
        {
            "timestamp": "2026-05-08T10:00:00Z",
            "type": "session_meta",
            "payload": {
                "id": "codex-sub-1",
                "cwd": "/work/other",
                "source": {"subagent": {"thread_spawn": {"depth": 1}}},
                "thread_source": "subagent",
            },
        },
        codex_msg("user", "audit subdir"),
        codex_msg("assistant", "audit complete with detailed findings " * 20),
    ])
    # 9. AGY subagent-only session
    agy_sub = "99999999-aaaa-bbbb-cccc-000000000001"
    jsonl(agy_transcript_path(env["agy"], agy_sub), [
        agy_assistant("subagent audit output", step=0, ts="2026-05-09T10:00:00Z"),
    ])
    agy_summaries_db(env["agy"], [(agy_sub, "", '["file:///work/app"]', "parent-1")])
    # 10. Recurring micro-utility session (matched via --match + --max-user-turns)
    jsonl(cdir / "util.jsonl", [
        claude_msg("user", "show today",
                   session="s-util", ts="2026-05-10T10:00:00Z", cwd="/work/app"),
        claude_msg("assistant", "Here are your tasks for today:\n" + ("- task\n" * 40),
                   session="s-util", ts="2026-05-10T10:00:05Z", cwd="/work/app"),
    ])

    indexer.index(db)
    sessions.set_label(db, "s-labelled", "do not touch")

    # Dry run with default categories (empty, no-reply, aborted, trivial)
    cli.main(["prune", "--dry-run"])
    out = capsys.readouterr().out
    for sid in ("s-empty", "s-noreply", "s-aborted", "s-trivial"):
        assert sid in out
    for keep in ("s-skill", "s-real", "s-labelled", "codex-sub-1", agy_sub[:12], "s-util"):
        assert keep not in out
    # Dry run modified nothing
    assert db.execute("SELECT count(DISTINCT session) FROM msgs").fetchone()[0] == 10

    # Source filter is honoured (Rule 8)
    cli.main(["prune", "--all", "--source", "codex", "--dry-run"])
    out = capsys.readouterr().out
    assert "codex-sub-1" in out and "s-empty" not in out

    # Custom regex + max-user-turns
    cli.main(["prune", "--match", "^show today$", "--max-user-turns", "1", "-y"])
    out = capsys.readouterr().out
    assert "pruned 1 session(s)" in out
    assert db.execute("SELECT count(*) FROM msgs WHERE session='s-util'").fetchone()[0] == 0
    assert (cdir / "util.jsonl").exists()  # index-only by default!

    # Prune --all (index-only + vacuum) drops the 4 core junk + 2 subagents
    cli.main(["prune", "--all", "-y", "--vacuum"])
    out = capsys.readouterr().out
    assert "pruned 6 session(s)" in out
    remaining = {r[0] for r in db.execute("SELECT DISTINCT session FROM msgs")}
    assert remaining == {"s-skill", "s-real", "s-labelled"}

    # Restore brings an index-only pruned session back
    cli.main(["restore", "s-noreply"])
    assert db.execute("SELECT count(*) FROM msgs WHERE session='s-noreply'").fetchone()[0] == 1

    # --purge actually deletes the transcript from disk
    cli.main(["prune", "--no-reply", "--purge", "-y"])
    assert not (cdir / "noreply.jsonl").exists()

    # --include-labelled allows pruning a labelled session
    cli.main(["prune", "--no-reply", "--include-labelled", "--dry-run"])
    assert "s-labelled" in capsys.readouterr().out

    assert storage.fts_integrity_ok(db)
