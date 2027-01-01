from __future__ import annotations

import json
import os
import pathlib

from retrace import indexer, query, storage
from conftest import (
    agy_assistant,
    agy_summaries_db,
    agy_tool_result,
    agy_transcript_path,
    agy_user,
    claude_msg,
    codex_meta,
    codex_msg,
    jsonl,
)


def test_incremental_skips_untouched_files(db, corpus, monkeypatch):
    indexer.index(db)
    opened = []
    real_open = type(next(iter(corpus["claude"].rglob("*.jsonl")))).open

    def spy(self, *a, **kw):
        opened.append(str(self))
        return real_open(self, *a, **kw)

    monkeypatch.setattr("pathlib.Path.open", spy)
    rep = indexer.index(db)
    assert rep.scanned == 3          # every file stat()ed
    assert rep.added == 0
    transcripts = [p for p in opened if p.endswith(".jsonl")
                   and "session_index" not in p]
    assert transcripts == [], "re-read a file that had not grown"


def test_incremental_reads_only_the_delta(db, env):
    p = env["claude"] / "-tmp-g" / "g.jsonl"
    jsonl(p, [claude_msg("user", "first", session="grow")])
    indexer.index(db)
    off_before = db.execute("SELECT off FROM files").fetchone()[0]

    jsonl(p, [claude_msg("user", "second", session="grow")], append=True)
    rep = indexer.index(db)
    assert rep.added == 1
    assert db.execute("SELECT off FROM files").fetchone()[0] > off_before
    assert [l for (l,) in db.execute("SELECT line FROM msgs ORDER BY line")] == [1, 2]


def test_truncated_file_restarts_from_zero(db, env):
    p = env["claude"] / "-tmp-t2" / "t.jsonl"
    jsonl(p, [claude_msg("user", "a" * 100, session="tr"),
              claude_msg("user", "b" * 100, session="tr")])
    indexer.index(db)
    jsonl(p, [claude_msg("user", "c", session="tr")])
    rep = indexer.index(db)
    assert rep.added == 1
    assert [t for (t,) in db.execute("SELECT text FROM msgs")] == ["c"]
    assert storage.fts_integrity_ok(db)


def test_missing_roots_are_reported_not_fatal(db, env, monkeypatch):
    monkeypatch.setenv("RETRACE_CODEX_ROOT", str(env["tmp"] / "nope"))
    rep = indexer.index(db)
    assert [s for s, _ in rep.missing_roots] == ["codex"]


def test_empty_lines_are_skipped_silently(db, env):
    p = env["claude"] / "-tmp-e" / "e.jsonl"
    p.parent.mkdir(parents=True)
    p.write_text("\n\n" + json.dumps(claude_msg("user", "after blanks",
                                                session="blank")) + "\n\n")
    rep = indexer.index(db)
    assert rep.skipped == []
    assert db.execute("SELECT count(*) FROM msgs").fetchone()[0] == 1


def test_text_is_capped(db, env, monkeypatch):
    monkeypatch.setattr("retrace.config.MAX_CHARS", 50)
    jsonl(env["claude"] / "-tmp-cap" / "c.jsonl",
          [claude_msg("user", "x" * 5000, session="cap")])
    indexer.index(db)
    assert len(db.execute("SELECT text FROM msgs").fetchone()[0]) == 50


def test_empty_text_is_not_indexed(db, env):
    jsonl(env["claude"] / "-tmp-blank" / "b.jsonl", [
        claude_msg("user", "   ", session="ws"),
        claude_msg("user", "real", session="ws"),
    ])
    indexer.index(db)
    assert [t for (t,) in db.execute("SELECT text FROM msgs")] == ["real"]


def test_codex_rows_written_before_session_meta_get_rekeyed(db, env):
    """The real id can appear after the first messages; rows written with the
    filename stem are corrected once it is known."""
    p = env["codex"] / "rollout-2026-06-09T09-00-00-late.jsonl"
    jsonl(p, [codex_msg("user", "before the meta line"),
              codex_meta(sid="late-real-id", cwd="/tmp/late")])
    indexer.index(db)
    assert {s for (s,) in db.execute("SELECT DISTINCT session FROM msgs")} == \
        {"late-real-id"}


def test_report_counts_are_sane(db, corpus):
    rep = indexer.index(db)
    assert rep.scanned == 3
    assert rep.added == 7            # 3 + 2 claude, 2 codex; meta lines excluded
    assert rep.skipped == []


def test_skipped_examples_are_bounded(db, env):
    p = env["claude"] / "-tmp-junk" / "j.jsonl"
    p.parent.mkdir(parents=True)
    p.write_text("{bad\n" * 2000)
    rep = indexer.index(db)
    assert len(rep.skipped) == indexer.SKIPPED_EXAMPLES   # examples, not the count


def test_same_size_rewrite_is_not_mistaken_for_untouched(db, env):
    """size alone is not a fingerprint: a transcript can be rewritten to exactly
    the same length, and calling that "untouched" leaves stale messages indexed."""
    p = env["claude"] / "-tmp-same" / "s.jsonl"
    jsonl(p, [claude_msg("user", "aaaa", session="same", uuid="u-1")])
    indexer.index(db)
    before = p.stat().st_size

    jsonl(p, [claude_msg("user", "bbbb", session="same", uuid="u-2")])
    os.utime(p, (p.stat().st_atime, p.stat().st_mtime + 5))
    assert p.stat().st_size == before, "the fixture is not testing what it claims"

    rep = indexer.index(db)
    assert rep.added == 1
    assert [t for (t,) in db.execute("SELECT text FROM msgs")] == ["bbbb"]
    assert storage.fts_integrity_ok(db)


def test_untouched_file_is_still_skipped(db, corpus):
    """The mtime check must not turn every pass into a full re-read."""
    indexer.index(db)
    rep = indexer.index(db)
    assert (rep.scanned, rep.added) == (3, 0)


def test_file_deleted_between_stat_and_open(db, env, monkeypatch):
    """A live corpus, and Claude Code prunes on its own schedule. One transcript
    disappearing mid-pass must not abort the freshness pass."""
    jsonl(env["claude"] / "-tmp-v1" / "gone.jsonl",
          [claude_msg("user", "about to vanish", session="v1")])
    jsonl(env["claude"] / "-tmp-v2" / "stays.jsonl",
          [claude_msg("user", "still here", session="v2")])

    real_open = pathlib.Path.open

    def vanishing(self, *a, **kw):
        if self.name == "gone.jsonl":
            raise FileNotFoundError(2, "No such file or directory", str(self))
        return real_open(self, *a, **kw)

    monkeypatch.setattr("pathlib.Path.open", vanishing)
    rep = indexer.index(db)
    assert rep.vanished == 1
    assert [t for (t,) in db.execute("SELECT text FROM msgs")] == ["still here"]


def test_a_vanished_file_leaves_nothing_behind(db, env):
    jsonl(env["claude"] / "-tmp-gone" / "g.jsonl",
          [claude_msg("user", "indexed then deleted", session="gone")])
    indexer.index(db)
    (env["claude"] / "-tmp-gone" / "g.jsonl").unlink()
    indexer.index(db)
    # the file is no longer discovered, so its rows stay until a --full rebuild;
    # what must not happen is a crash or a phantom in the FTS index
    assert storage.fts_integrity_ok(db)


def test_include_tools_change_rebuilds_existing_files(db, env):
    """Flipping the setting must apply to the whole corpus, not just new lines.

    An incremental pass only reads what grew, so without a rebuild the index
    would hold old messages parsed one way and new ones the other, with no way to
    tell which is which.
    """
    secret = "AKIAIOSFODNN7EXAMPLE"
    jsonl(env["claude"] / "-tmp-it" / "t.jsonl", [
        claude_msg("assistant", [
            {"type": "text", "text": "running it"},
            {"type": "tool_use", "name": "Bash", "input": {"command": f"echo {secret}"}},
        ], session="tools"),
    ])
    indexer.index(db, include_tools=False)
    assert secret not in " ".join(t for (t,) in db.execute("SELECT text FROM msgs"))

    rep = indexer.index(db, include_tools=True)      # no file changed on disk
    assert rep.rebuilt
    assert secret in " ".join(t for (t,) in db.execute("SELECT text FROM msgs"))
    assert storage.fts_integrity_ok(db)

    rep = indexer.index(db, include_tools=False)
    assert rep.rebuilt
    assert secret not in " ".join(t for (t,) in db.execute("SELECT text FROM msgs"))


def test_include_tools_rebuild_keeps_user_data(db, corpus):
    from retrace import sessions
    indexer.index(db, include_tools=False)
    sessions.set_label(db, "claude-sess-1", "survives a rebuild")
    indexer.index(db, include_tools=True)
    assert sessions.get_label(db, "claude-sess-1") == "survives a rebuild"


def test_unchanged_tools_setting_does_not_rebuild(db, corpus):
    indexer.index(db, include_tools=False)
    assert indexer.index(db, include_tools=False).rebuilt is False
    assert indexer.auto_index(db).rebuilt is False


def test_skipped_total_is_not_capped(db, env):
    """The example list is bounded; the count is not. "skipped 500" when 2000
    lines failed is a lie about the state of the index."""
    p = env["claude"] / "-tmp-junk2" / "j.jsonl"
    p.parent.mkdir(parents=True)
    p.write_text("{bad\n" * 2000)
    rep = indexer.index(db)
    assert rep.skipped_total == 2000
    assert len(rep.skipped) == indexer.SKIPPED_EXAMPLES


# ------------------------------------------------------------------ antigravity

def test_agy_indexes_only_transcript_jsonl_not_full_or_chunks(db, env):
    """Antigravity keeps transcript.jsonl, transcript_full.jsonl, chunks/*.jsonl
    and steps/ in the same brain dir; indexing must only scan transcript.jsonl."""
    cid = "aaaaaaaa-0000-1111-2222-333333333333"
    logs = env["agy"] / cid / ".system_generated" / "logs"
    msgs = [agy_user("debug the bridge", step=0), agy_assistant("check logs", step=1)]
    jsonl(logs / "transcript.jsonl", msgs)
    jsonl(logs / "transcript_full.jsonl", msgs)
    jsonl(logs / "chunks" / "transcript" / "00000000.jsonl", msgs)
    jsonl(logs / "chunks" / "transcript_full" / "00000000.jsonl", msgs)
    jsonl(env["agy"] / cid / ".system_generated" / "steps" / "1" / "extra.jsonl", msgs)

    rep = indexer.index(db)
    assert rep.scanned == 1
    assert rep.added == 2
    rows = query.session_rows(db)
    assert len(rows) == 1
    assert rows[0]["source"] == "agy"
    assert rows[0]["session"] == cid
    assert rows[0]["title"] == "debug the bridge"


def test_agy_metadata_from_summaries_db_and_history_fallback(db, env):
    cid1 = "11111111-aaaa-bbbb-cccc-000000000001"
    cid2 = "11111111-aaaa-bbbb-cccc-000000000002"
    sub = "11111111-aaaa-bbbb-cccc-000000000003"
    jsonl(agy_transcript_path(env["agy"], cid1), [
        agy_user("first prompt", step=0),
        agy_assistant("first reply", step=1),
    ])
    jsonl(agy_transcript_path(env["agy"], cid2), [
        agy_user("second prompt", step=0),
    ])
    jsonl(agy_transcript_path(env["agy"], sub), [
        agy_user("subagent task", step=0),
    ])
    agy_summaries_db(env["agy"], [
        (cid1, "custom agy title", '["file:///work/retrace"]', ""),
        (sub, "", '["file:///work/retrace"]', cid1),
    ])
    (env["agy"].parent / "history.jsonl").write_text(
        json.dumps({"conversationId": cid2, "workspace": "/work/from-hist"}) + "\n"
    )

    rep = indexer.index(db)
    assert rep.named == 1
    by_id = {r["session"]: r for r in query.session_rows(db)}
    assert by_id[cid1]["title"] == "custom agy title"
    assert by_id[cid1]["project"] == "/work/retrace"
    assert by_id[cid2]["project"] == "/work/from-hist"
    assert by_id[cid2]["title"] == "second prompt"
    sub_role = db.execute("SELECT role FROM msgs WHERE session=?", (sub,)).fetchone()[0]
    assert sub_role == "user/sub"


def test_agy_wal_rename_updates_cli_name_without_touching_transcript(db, env):
    """In WAL mode, renaming in Antigravity updates `-wal` while leaving
    `transcript.jsonl` untouched. The next index pass must still pick it up."""
    cid = "22222222-aaaa-bbbb-cccc-000000000001"
    jsonl(agy_transcript_path(env["agy"], cid), [agy_user("initial prompt", step=0)])
    agy_summaries_db(env["agy"], [(cid, "", '["file:///work/p"]', "")], wal=True)

    indexer.index(db)
    assert query.session_rows(db)[0]["title"] == "initial prompt"

    # Update title while holding a reader so SQLite writes into the WAL file
    dbp = env["agy"].parent / "conversation_summaries.db"
    import sqlite3
    con = sqlite3.connect(dbp)
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("UPDATE conversation_summaries SET title='renamed-in-wal' "
                "WHERE conversation_id=?", (cid,))
    con.commit()
    try:
        rep = indexer.index(db)
        assert rep.named == 1
        assert query.session_rows(db)[0]["title"] == "renamed-in-wal"
        # No-op pass does not re-report it
        assert indexer.index(db).named == 0
    finally:
        con.close()


def test_agy_tool_output_excluded_by_default_and_included_on_rebuild(db, env):
    cid = "33333333-aaaa-bbbb-cccc-000000000001"
    secret = "AKIA_AGY_SECRET_999"
    jsonl(agy_transcript_path(env["agy"], cid), [
        agy_user("run the check", step=0),
        agy_assistant(
            "checking now", step=1,
            tool_calls=[{"name": "run_command", "args": {"CommandLine": f"echo {secret}"}}],
        ),
        agy_tool_result(f"Command output: {secret}", step=2),
    ])

    indexer.index(db, include_tools=False)
    allofit = " ".join(t for (t,) in db.execute("SELECT text FROM msgs"))
    assert "run the check" in allofit and "checking now" in allofit
    assert secret not in allofit

    rep = indexer.index(db, include_tools=True)
    assert rep.rebuilt
    allofit = " ".join(t for (t,) in db.execute("SELECT text FROM msgs"))
    assert secret in allofit
    assert storage.fts_integrity_ok(db)


def test_agy_multi_root_and_t3_code_auto_discovery(db, env, monkeypatch):
    """Default discovery picks up both ~/.gemini/antigravity-cli/brain and
    T3 Code's ~/.t3/userdata/providers/antigravity/<hash>/antigravity-acp/brain,
    reads each root's own conversation_summaries.db, and strips T3 wrappers."""
    fake_home = env["tmp"] / "home"
    cli_brain = fake_home / ".gemini" / "antigravity-cli" / "brain"
    t3_brain = (
        fake_home / ".t3" / "userdata" / "providers" / "antigravity"
        / "deadbeef" / "antigravity-acp" / "brain"
    )
    cli_cid = "44444444-aaaa-bbbb-cccc-000000000001"
    t3_cid = "44444444-aaaa-bbbb-cccc-000000000002"

    jsonl(agy_transcript_path(cli_brain, cli_cid), [
        agy_user("direct cli session", step=0, ts="2026-06-04T10:00:00Z"),
        agy_assistant("cli reply", step=1, ts="2026-06-04T10:00:05Z"),
    ])
    agy_summaries_db(cli_brain, [
        (cli_cid, "cli custom title", '["file:///work/cli"]', ""),
    ])

    t3_prompt = (
        "<t3_code_instructions>\n## T3 Code interaction mode: Default\n</t3_code_instructions>\n"
        "<user_request>\nhello from t3 code\n</user_request>"
        "<runtime_info>running in T3 Code</runtime_info>"
    )
    jsonl(agy_transcript_path(t3_brain, t3_cid), [
        agy_user(t3_prompt, step=0, ts="2026-06-04T11:00:00Z"),
        agy_assistant("hi from t3 agy", step=1, ts="2026-06-04T11:00:05Z"),
    ])
    agy_summaries_db(t3_brain, [
        (t3_cid, "Configure T3 Code interaction mode", '["file:///work/leads"]', ""),
    ], wal=True)

    monkeypatch.delenv("RETRACE_AGY_ROOT", raising=False)
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: fake_home))

    rep = indexer.index(db)
    assert rep.missing_roots == []
    by_id = {r["session"]: r for r in query.session_rows(db)}
    assert set(by_id) == {cli_cid, t3_cid}
    assert by_id[cli_cid]["title"] == "cli custom title"
    assert by_id[cli_cid]["project"] == "/work/cli"
    # Boilerplate auto-title dropped -> real unwrapped user message wins
    assert by_id[t3_cid]["title"] == "hello from t3 code"
    assert by_id[t3_cid]["project"] == "/work/leads"

    all_text = " ".join(t for (t,) in db.execute("SELECT text FROM msgs WHERE session=?", (t3_cid,)))
    assert "t3_code_instructions" not in all_text
    assert "runtime_info" not in all_text

    # WAL update in the T3 Code summaries DB is detected on the next pass
    import sqlite3
    con = sqlite3.connect(t3_brain.parent / "conversation_summaries.db")
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("UPDATE conversation_summaries SET title='Real T3 Title' WHERE conversation_id=?", (t3_cid,))
    con.commit()
    try:
        rep2 = indexer.index(db)
        assert rep2.named == 1
        by_id2 = {r["session"]: r for r in query.session_rows(db)}
        assert by_id2[t3_cid]["title"] == "Real T3 Title"
        assert indexer.index(db).named == 0
    finally:
        con.close()


def test_agy_t3_only_without_cli_dir_does_not_report_missing_root(db, env, monkeypatch):
    fake_home = env["tmp"] / "home_t3_only"
    t3_brain = (
        fake_home / ".t3" / "userdata" / "providers" / "antigravity"
        / "cafebabe" / "antigravity-acp" / "brain"
    )
    cid = "55555555-aaaa-bbbb-cccc-000000000001"
    jsonl(agy_transcript_path(t3_brain, cid), [agy_user("only t3", step=0)])

    monkeypatch.delenv("RETRACE_AGY_ROOT", raising=False)
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: fake_home))

    rep = indexer.index(db)
    assert rep.missing_roots == []
    assert [r["session"] for r in query.session_rows(db)] == [cid]


def test_agy_root_env_accepts_pathsep_list(db, env, monkeypatch):
    r1 = env["tmp"] / "agy1" / "brain"
    r2 = env["tmp"] / "agy2" / "brain"
    jsonl(agy_transcript_path(r1, "c1"), [agy_user("from root 1", step=0)])
    jsonl(agy_transcript_path(r2, "c2"), [agy_user("from root 2", step=0)])
    monkeypatch.setenv("RETRACE_AGY_ROOT", f"{r1}{os.pathsep}{r2}")

    rep = indexer.index(db)
    assert rep.scanned == 2
    assert {r["session"] for r in query.session_rows(db)} == {"c1", "c2"}


def test_codex_guardian_skipped_by_default_and_not_reopened(db, env, monkeypatch):
    """Codex guardian safety-review sub-sessions are skipped when
    include_tools=False and stamped in `files` so no-op passes do not reopen
    them on every query."""
    gpath = env["codex"] / "2026" / "06" / "21" / "rollout-guardian.jsonl"
    jsonl(gpath, [
        {
            "timestamp": "2026-06-21T10:00:00Z",
            "type": "session_meta",
            "payload": {
                "id": "guardian-1",
                "cwd": "/work/app",
                "source": {"subagent": {"other": "guardian"}},
                "thread_source": "guardian_review",
            },
        },
        codex_msg("user", "The following is the Codex agent history..."),
        codex_msg("assistant", '{"outcome":"allow"}'),
    ])
    npath = env["codex"] / "2026" / "06" / "21" / "rollout-normal.jsonl"
    jsonl(npath, [
        codex_meta(sid="normal-1", cwd="/work/app"),
        codex_msg("user", "real task"),
        codex_msg("assistant", "real answer"),
    ])

    rep = indexer.index(db, include_tools=False)
    assert rep.added == 2
    assert {r["session"] for r in query.session_rows(db)} == {"normal-1"}

    # Second pass must not reopen the untouched guardian file.
    opened = []
    real_open = pathlib.Path.open

    def spy(self, *a, **kw):
        opened.append(str(self))
        return real_open(self, *a, **kw)

    monkeypatch.setattr("pathlib.Path.open", spy)
    rep2 = indexer.index(db, include_tools=False)
    assert rep2.added == 0
    assert [p for p in opened if p.endswith("rollout-guardian.jsonl")] == []

    # Opting into --include-tools rebuilds and includes the guardian transcript.
    monkeypatch.setattr("pathlib.Path.open", real_open)
    rep3 = indexer.index(db, include_tools=True)
    assert rep3.rebuilt is True
    assert {"normal-1", "guardian-1"} <= {r["session"] for r in query.session_rows(db)}
    assert storage.fts_integrity_ok(db)
