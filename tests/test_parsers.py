from __future__ import annotations

import json

import pytest

from retrace import parsers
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


def test_claude_string_content():
    got = parsers.parse_claude(claude_msg("user", "plain string"), "fb")
    assert got["role"] == "user" and got["text"] == "plain string"


def test_claude_block_list():
    got = parsers.parse_claude(claude_msg("assistant", [
        {"type": "thinking", "thinking": "hmm"},
        {"type": "text", "text": "answer"},
    ]), "fb")
    assert got["text"] == "hmm\nanswer"


def test_claude_sidechain_role_suffix():
    got = parsers.parse_claude(claude_msg("user", "sub work", isSidechain=True), "fb")
    assert got["role"] == "user/sub"


def test_claude_summary_line():
    got = parsers.parse_claude(
        {"type": "summary", "summary": "a recap", "leafUuid": "leaf-1"}, "fb")
    assert got["role"] == "summary" and got["text"] == "a recap"
    assert got["session"] == "fb" and got["key"] == "leaf-1"


def test_claude_entry_without_message_is_skipped():
    assert parsers.parse_claude({"type": "system", "content": "x"}, "fb") is None


def test_codex_response_item():
    got = parsers.parse_codex(codex_msg("assistant", "keyset cursor"), "fb")
    assert got["role"] == "assistant" and "keyset" in got["text"]


def test_codex_event_and_state_are_skipped():
    for kind in ("event_msg", "state"):
        assert parsers.parse_codex({"type": kind, "payload": {"x": 1}}, "fb") is None


def test_codex_meta_carries_cwd_and_id():
    got = parsers.parse_codex(codex_meta(sid="sid-1", cwd="/w"), "fb")
    assert got == {"role": "meta", "ts": "2026-06-02T09:00:00Z", "text": "",
                   "session": "sid-1", "cwd": "/w", "key": None}


def test_codex_function_call_needs_include_tools():
    obj = {"type": "response_item",
           "payload": {"type": "function_call", "name": "shell",
                       "arguments": {"cmd": "ls"}}}
    assert parsers.parse_codex(obj, "fb")["text"] == ""
    assert "[tool:shell]" in parsers.parse_codex(obj, "fb", True)["text"]


def test_harvest_depth_is_bounded():
    node = cur = {}
    for _ in range(40):
        cur["nested"] = {}
        cur = cur["nested"]
    cur["text"] = "too deep"
    out: list[str] = []
    parsers.harvest(node, out)
    assert out == []


def test_harvest_survives_hostile_shapes():
    for hostile in (
        {"type": {"type": "string"}},
        {"type": ["a"], "text": "kept"},
        {"content": [None, 3, "bare string", {"text": "kept too"}]},
        {"role": [1, 2], "message": {"content": {"text": "deep"}}},
    ):
        out: list[str] = []
        parsers.harvest(hostile, out)                 # must not raise
        assert all(isinstance(s, str) for s in out)


def test_prescan_reads_cwd_sid_and_name(env):
    p = (env["codex"] / "2026" / "06" / "03" /
         "rollout-2026-06-03T09-00-00-ffffffff-1111-2222-3333-444444444444.jsonl")
    jsonl(p, [codex_meta(sid="real-sid", cwd="/home/max/api"),
              {"type": "response_item",
               "payload": {"type": "message", "role": "user", "id": "call-999",
                           "sessionName": "renamed later",
                           "content": [{"type": "input_text", "text": "hi"}]}}])
    got = parsers.prescan("codex", p)
    assert got == {"project": "/home/max/api", "sid": "real-sid",
                   "cli_name": "renamed later"}


def test_prescan_falls_back_to_the_filename_uuid(env):
    uid = "abcdef01-2345-6789-abcd-ef0123456789"
    p = env["codex"] / f"rollout-2026-06-03T09-00-00-{uid}.jsonl"
    jsonl(p, [codex_msg("user", "no meta line here")])
    assert parsers.prescan("codex", p)["sid"] == uid


def test_prescan_ignores_a_tool_call_id(env):
    p = env["codex"] / "rollout-2026-06-03T09-00-00-nouuid.jsonl"
    jsonl(p, [{"type": "response_item", "payload": {"type": "function_call",
                                                    "id": "call_should_not_win"}}])
    assert parsers.prescan("codex", p)["sid"] is None


def test_prescan_on_a_missing_file_is_quiet(env):
    got = parsers.prescan("claude", env["claude"] / "-a-b" / "gone.jsonl")
    assert got == {"project": "/a/b", "sid": None, "cli_name": None}


def test_prescan_rejects_absurd_names(env):
    p = env["claude"] / "-tmp-n" / "n.jsonl"
    jsonl(p, [{"type": "user", "title": "x" * 500,
               "message": {"role": "user", "content": "hi"}}])
    assert parsers.prescan("claude", p)["cli_name"] is None


@pytest.mark.parametrize("v,expected_type", [
    ({"a": 1}, str), ([1], str), (1, str), (1.5, str), (True, str), (None, type(None)),
])
def test_as_text_types(v, expected_type):
    assert isinstance(parsers.as_text(v), expected_type)


def test_as_text_respects_the_limit():
    assert len(parsers.as_text("x" * 500, 10)) == 10
    assert len(parsers.as_text("x" * 500, None)) == 500


def test_as_text_on_unserialisable_objects():
    class Weird:
        def __repr__(self):
            return "<weird>"

    assert isinstance(parsers.as_text({"k": Weird()}), str)


# ------------------------------------------------------------------ antigravity

def test_agy_user_unwraps_tags():
    got = parsers.parse_agy(agy_user("fix the wal stamp", step=0), "cid-1")
    assert got["role"] == "user"
    assert got["text"] == "fix the wal stamp"
    assert got["key"] == "step:0"
    assert got["session"] == "cid-1"


def test_agy_user_plain_content_and_metadata_strip():
    got = parsers.parse_agy(
        agy_user("plain message\n<ADDITIONAL_METADATA>time</ADDITIONAL_METADATA>",
                 step=2, wrapped=False),
        "cid-1",
    )
    assert got["role"] == "user" and got["text"] == "plain message"


def test_agy_user_strips_t3_code_wrappers_and_unwraps_user_request():
    t3_body = (
        "<t3_code_instructions>\n## T3 Code interaction mode: Default\n"
        "Prefer making reasonable assumptions.\n</t3_code_instructions>\n\n"
        "<user_request>\nExplain the difference between Codex and Claude\n</user_request>"
        "<runtime_info>You are running in T3 Code through Antigravity.</runtime_info>"
    )
    got = parsers.parse_agy(agy_user(t3_body, step=0), "cid-t3")
    assert got["role"] == "user"
    assert got["text"] == "Explain the difference between Codex and Claude"
    assert "t3_code_instructions" not in got["text"]
    assert "runtime_info" not in got["text"]

    # Follow-up turn without instructions, only <user_request>
    got2 = parsers.parse_agy(agy_user("<user_request>\nfollow up\n</user_request>", step=2), "cid-t3")
    assert got2["text"] == "follow up"

    # Prose mentioning <user_request> in a normal session is preserved untouched
    prose = "Why did <user_request>foo</user_request> fail in XML?"
    got3 = parsers.parse_agy(agy_user(prose, step=3), "cid-plain")
    assert got3["text"] == prose

    # Wrapper-only turn yields empty text instead of leaking <USER_REQUEST>
    only_boiler = "<t3_code_instructions>rules</t3_code_instructions><runtime_info>info</runtime_info>"
    got4 = parsers.parse_agy(agy_user(only_boiler, step=4), "cid-t3")
    assert got4["text"] == ""


def test_agy_planner_response_text_thinking_and_tools():
    obj = agy_assistant(
        "final answer",
        step=1,
        thinking="step by step",
        tool_calls=[{"name": "run_command", "args": {"CommandLine": "echo SECRET"}}],
    )
    default = parsers.parse_agy(obj, "cid-1", include_tools=False)
    assert default["role"] == "assistant"
    assert default["text"] == "step by step\nfinal answer"
    assert "SECRET" not in default["text"]

    with_tools = parsers.parse_agy(obj, "cid-1", include_tools=True)
    assert "[tool:run_command]" in with_tools["text"]
    assert "SECRET" in with_tools["text"]


def test_agy_generic_and_system_require_include_tools():
    res = agy_tool_result("Command output: AKIASECRET", step=2)
    sys_msg = agy_tool_result("Task output: AKIASECRET", step=3,
                              kind="SYSTEM_MESSAGE", source="SYSTEM")
    assert parsers.parse_agy(res, "cid-1", include_tools=False) is None
    assert parsers.parse_agy(sys_msg, "cid-1", include_tools=False) is None

    got_res = parsers.parse_agy(res, "cid-1", include_tools=True)
    assert got_res["role"] == "tool" and got_res["text"].startswith("[result] ")
    assert "AKIASECRET" in got_res["text"]

    got_sys = parsers.parse_agy(sys_msg, "cid-1", include_tools=True)
    assert got_sys["role"] == "system" and "AKIASECRET" in got_sys["text"]


def test_agy_survives_hostile_shapes():
    for hostile in (
        {"type": {"nested": "dict"}, "source": ["list"], "step_index": True},
        {"type": "PLANNER_RESPONSE", "tool_calls": "not-a-list", "content": {"text": "ok"}},
        {"type": "USER_INPUT", "content": None, "created_at": {"ts": 1}},
    ):
        got = parsers.parse_agy(hostile, "cid-1", include_tools=True)
        assert got is None or isinstance(got["role"], str)


def test_agy_sid_from_transcript_path(env):
    cid = "baa9e59d-de1b-4158-94b0-b5da756e7608"
    p = agy_transcript_path(env["agy"], cid)
    assert parsers.agy_sid(p) == cid
    assert parsers.prescan("agy", p)["sid"] == cid


def test_agy_summaries_and_history_readers(env):
    cid = "11111111-2222-3333-4444-555555555555"
    dbp = agy_summaries_db(env["agy"], [
        (cid, "my agy task", '["file:///Users/me/my%20repo"]', ""),
        ("sub-1", "", '["file:///Users/me/sub"]', cid),
        ("t3-1", "Configure T3 Code interaction mode", '["file:///Users/me/leads"]', ""),
    ])
    got = parsers.agy_summaries(dbp)
    assert got[cid] == {"title": "my agy task", "project": "/Users/me/my repo", "parent": None}
    assert got["sub-1"] == {"title": None, "project": "/Users/me/sub", "parent": cid}
    assert got["t3-1"] == {"title": None, "project": "/Users/me/leads", "parent": None}

    hist = env["agy"].parent / "history.jsonl"
    hist.write_text(
        "not json\n"
        + json.dumps({"conversationId": "h-1", "workspace": "/work/from-history"}) + "\n"
    )
    assert parsers.agy_history_workspaces(hist) == {"h-1": "/work/from-history"}
    assert parsers.agy_summaries(env["tmp"] / "missing.db") == {}


def test_claude_strips_system_reminders_by_default():
    standalone = claude_msg("user", [
        {"type": "tool_result", "content": "secret output"},
        {"type": "text", "text": "<system-reminder>\nboilerplate\n</system-reminder>"},
    ])
    assert parsers.parse_claude(standalone, "fb", include_tools=False)["text"] == ""
    assert "<system-reminder>" in parsers.parse_claude(standalone, "fb", include_tools=True)["text"]

    mixed = claude_msg("user", [
        {"type": "text", "text": "<system-reminder>hidden</system-reminder>"},
        {"type": "text", "text": "actual user prompt"},
        {"type": "text", "text": "<system-reminder>more noise</system-reminder>"},
    ])
    assert parsers.parse_claude(mixed, "fb", include_tools=False)["text"] == "actual user prompt"


def test_claude_system_role_excluded_by_default():
    sys_msg = claude_msg("system", "SessionStart:startup hook success")
    assert parsers.parse_claude(sys_msg, "fb", include_tools=False) is None
    got = parsers.parse_claude(sys_msg, "fb", include_tools=True)
    assert got is not None and got["role"] == "system"


def test_codex_developer_and_boilerplate_excluded_by_default():
    for role in ("developer", "system", "world_state", "compacted"):
        msg = codex_msg(role, "harness instructions")
        assert parsers.parse_codex(msg, "fb", include_tools=False) is None
        assert parsers.parse_codex(msg, "fb", include_tools=True)["role"] == role

    env_ctx = codex_msg("user", "<environment_context>\n<cwd>/w</cwd>\n</environment_context>")
    agents_md = codex_msg("user", "# AGENTS.md instructions for /w\n\n<INSTRUCTIONS>rules</INSTRUCTIONS>")
    assert parsers.parse_codex(env_ctx, "fb", include_tools=False) is None
    assert parsers.parse_codex(agents_md, "fb", include_tools=False) is None
    assert parsers.parse_codex(env_ctx, "fb", include_tools=True) is not None
    assert parsers.parse_codex(agents_md, "fb", include_tools=True) is not None


def test_codex_session_source_classifies_guardian_and_subagents(env):
    p_guard1 = env["codex"] / "g1.jsonl"
    jsonl(p_guard1, [{
        "type": "session_meta",
        "payload": {
            "id": "g1",
            "source": {"subagent": {"other": "guardian"}},
            "thread_source": "subagent",
            # Real Codex session_meta embeds a >10KB instructions prompt on line 1.
            "base_instructions": {"text": "x" * 20_000},
        },
    }])
    assert parsers.codex_session_source(p_guard1) == {
        "is_guardian": True, "is_subagent": True, "subagent_kind": "guardian"
    }

    p_guard2 = env["codex"] / "g2.jsonl"
    jsonl(p_guard2, [{
        "type": "session_meta",
        "payload": {"id": "g2", "source": {"subagent": {"other": "guardian"}},
                    "thread_source": "guardian_review"},
    }])
    assert parsers.codex_session_source(p_guard2)["is_guardian"] is True

    p_spawn = env["codex"] / "sp.jsonl"
    jsonl(p_spawn, [{
        "type": "session_meta",
        "payload": {"id": "sp", "source": {"subagent": {"thread_spawn": {"depth": 1}}},
                    "thread_source": "subagent"},
    }])
    assert parsers.codex_session_source(p_spawn) == {
        "is_guardian": False, "is_subagent": True, "subagent_kind": "thread_spawn"
    }

    p_cli = env["codex"] / "cli.jsonl"
    jsonl(p_cli, [codex_meta(sid="normal")])
    assert parsers.codex_session_source(p_cli) == {
        "is_guardian": False, "is_subagent": False, "subagent_kind": None
    }

    assert parsers.codex_session_source(env["codex"] / "missing.jsonl")["is_guardian"] is False
