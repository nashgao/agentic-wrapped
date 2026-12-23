"""Kimi Code: the 2.x event log and the 1.x one. This reader has also been run on real sessions."""
import hashlib

from tests import ReaderCase, lines, ms, put

T = ms("2026-09-03 10:00:00")
WORK = "/work/app"


def session(home, name, records, agent="main", state=None):
    put(home, f".kimi-code/sessions/wd_app_1/session_{name}/agents/{agent}/wire.jsonl", lines(records))
    if state is not None:
        put(home, f".kimi-code/sessions/wd_app_1/session_{name}/state.json", state)


def turn(t, text, origin="user"):
    return {"type": "turn.prompt", "time": t, "input": [{"type": "text", "text": text}],
            "origin": {"kind": origin, **({"name": "subagent"} if origin == "system_trigger" else {})}}


def loop(t, event):
    return {"type": "context.append_loop_event", "time": t, "event": event}


class Kimi(ReaderCase):
    def test_typed_session_with_a_failed_tool_call_and_a_subagent(self):
        put(self.home, ".kimi-code/user-history/" + hashlib.md5(WORK.encode()).hexdigest() + ".jsonl",
            lines([{"content": "fix the login test"}, {"content": "/review now"}]))
        session(self.home, "aaaa", [
            {"type": "metadata", "protocol_version": "1.5", "created_at": T},
            turn(T + 1000, "fix the login test"),
            loop(T + 1100, {"type": "step.begin", "step": 1}),
            {"type": "llm.request", "time": T + 1100, "kind": "loop", "provider": "kimi", "model": "k3",
             "thinkingEffort": "high"},
            loop(T + 2000, {"type": "tool.call", "toolCallId": "c1", "name": "Bash", "args": {"command": "make test"}}),
            loop(T + 2500, {"type": "tool.result", "toolCallId": "c1",
                            "result": {"output": "2 failed", "isError": True, "durationMs": 480}}),
            loop(T + 2600, {"type": "tool.call", "toolCallId": "c2", "name": "Read", "args": {"path": "a.py"}}),
            loop(T + 2700, {"type": "tool.result", "toolCallId": "c2", "result": {"output": "ok", "durationMs": 9}}),
            loop(T + 3000, {"type": "step.end", "finishReason": "tool_use", "llmFirstTokenLatencyMs": 300,
                            "llmStreamDurationMs": 500,
                            "usage": {"inputOther": 100, "output": 20, "inputCacheRead": 900, "inputCacheCreation": 0}}),
            {"type": "usage.record", "time": T + 3000, "usageScope": "turn",
             "usage": {"inputOther": 100, "output": 20, "inputCacheRead": 900, "inputCacheCreation": 0}},
            {"type": "subagent.spawned", "time": T + 3100, "subagentId": "agent-0", "subagentName": "coder",
             "description": "write the fix", "parentAgentId": "main"},
            turn(T + 9000, "/review now"),
            {"type": "turn.cancel", "time": T + 9500},
        ], state={"title": "Login test", "cwd": WORK, "agents": {"main": {"type": "main"}}})
        session(self.home, "aaaa", [
            {"type": "metadata", "protocol_version": "1.5", "created_at": T + 3100},
            turn(T + 3200, "write the fix for the login test", origin="system_trigger"),
        ], agent="agent-0")
        session(self.home, "bbbb", [{"type": "metadata", "protocol_version": "1.5", "created_at": T}])  # never used

        db, printed = self.read("kimi")
        self.assertEqual(self.rows(db, "select id, parent_id, origin, title, agent, n_abort from session order by id"),
                         [("aaaa", None, "typed", "Login test", None, 1),
                          ("aaaa/agent-0", "aaaa", "subagent", "write the fix", "coder", 0)])
        self.assertEqual(self.rows(db, "select session_id, kind, text, ts from prompt order by ts"),
                         [("aaaa", "typed", "fix the login test", T + 1000),
                          ("aaaa/agent-0", "agent", "write the fix for the login test", T + 3200),
                          ("aaaa", "command", "/review now", T + 9000)])
        self.assertEqual(self.rows(db, "select tool, ok, arg, dur_ms, err from tool_call order by ts"),
                         [("Bash", 0, "make test", 480, "2 failed"), ("Read", 1, "a.py", 9, None)])
        # the usage record repeats the step's own numbers: counted once
        self.assertEqual(self.rows(db, "select model, provider, tok_in, tok_out, tok_cache_read, dur_ms, stop from response"),
                         [("k3", "kimi", 100, 20, 900, 800, "tool_use")])
        self.assertIn("never used 1", printed)

    def test_a_session_another_program_drove_is_not_typed(self):
        put(self.home, ".kimi-code/user-history/x.jsonl", lines([{"content": "something else"}]))
        session(self.home, "cccc", [
            {"type": "metadata", "protocol_version": "1.5", "created_at": T},
            {"type": "runtime.set_binding", "time": T, "runtimeId": "acp:session_1"},
            turn(T + 1000, "You are a reviewer. Review this diff."),
        ], state={"cwd": WORK})
        db, _ = self.read("kimi")
        self.assertEqual(self.rows(db, "select origin from session"), [("dispatched",)])
        self.assertEqual(self.rows(db, "select kind from prompt"), [("agent",)])

    def test_the_older_1x_log(self):
        folder = hashlib.md5(WORK.encode()).hexdigest()
        put(self.home, ".kimi/kimi.json", {"work_dirs": [{"path": WORK}]})
        put(self.home, f".kimi/user-history/{folder}.jsonl", lines([{"content": "rename foo"}]))
        put(self.home, f".kimi/sessions/{folder}/s1/wire.jsonl", lines([
            {"type": "metadata", "protocol_version": "1.8"},
            {"timestamp": T / 1000, "message": {"type": "TurnBegin", "payload": {"user_input": "rename foo"}}},
            {"timestamp": T / 1000 + 1, "message": {"type": "StepBegin", "payload": {"n": 1}}},
            {"timestamp": T / 1000 + 2, "message": {"type": "ToolCall", "payload": {
                "id": "t1", "function": {"name": "Shell", "arguments": "{\"comm"}}}},
            {"timestamp": T / 1000 + 2, "message": {"type": "ToolCallPart", "payload": {"arguments_part": "and\": \"ls\"}"}}},
            {"timestamp": T / 1000 + 3, "message": {"type": "ToolResult", "payload": {
                "tool_call_id": "t1", "return_value": {"is_error": False, "output": "a b"}}}},
            {"timestamp": T / 1000 + 4, "message": {"type": "StatusUpdate", "payload": {"token_usage": {
                "input_other": 50, "output": 7, "input_cache_read": 10, "input_cache_creation": 0}}}},
        ]))
        db, _ = self.read("kimi")
        self.assertEqual(self.rows(db, "select origin, dir, version from session"), [("typed", WORK, "1.8")])
        self.assertEqual(self.rows(db, "select kind, text, ts from prompt"), [("typed", "rename foo", T)])
        self.assertEqual(self.rows(db, "select tool, ok, arg, dur_ms from tool_call"), [("Shell", 1, "ls", 1000)])
        self.assertEqual(self.rows(db, "select tok_in, tok_out, tok_cache_read from response"), [(50, 7, 10)])

    def test_no_kimi_on_this_machine(self):
        put(self.home, "_out_marker", "")
        db, printed = self.read("kimi")
        self.assertIsNone(db)
        self.assertIn("Kimi Code: skipped", printed)
