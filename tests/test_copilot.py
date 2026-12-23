"""GitHub Copilot: the CLI's event log and VS Code's chat sessions. Not yet run on real sessions: every sample
here is made up from the published types and source named beside it."""
import json
import os
import time

from tests import ReaderCase, ms, put

T = ms("2026-09-03 10:00:00")
WORK = "/work/app"
CODE = "Library/Application Support/Code/User"


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t // 1000)) + ".%03dZ" % (t % 1000)


def events(tag, *records):
    """Event log text. A record is (ms, type, data) or (ms, type, data, more envelope keys).
    Envelope {id, parentId, timestamp, type, data, agentId?, occurredAt?, checkpoint?}, one compact JSON per line:
    https://github.com/github/copilot-sdk/blob/main/nodejs/src/generated/session-events.ts (SessionEventMetadata)
    https://github.com/github/copilot-sdk/blob/main/docs/features/streaming-events.md#event-envelope"""
    out, prev = [], None
    for n, (t, typ, data, *more) in enumerate(records):
        e = {"id": "%s-%03d" % (tag, n), "parentId": prev, "timestamp": iso(t), "type": typ, "data": data}
        e.update(more[0] if more else {})
        prev = e["id"]
        out.append(json.dumps(e, separators=(",", ":")) + "\n")
    return "".join(out)


def start(t, sid, cwd=WORK, **more):
    # StartData and WorkingDirectoryContext, session-events.ts
    return (t, "session.start", {"sessionId": sid, "version": 1, "producer": "copilot-agent", "copilotVersion": "1.0.105",
                                 "startTime": iso(t), "selectedModel": "gpt-5", "reasoningEffort": "medium",
                                 "context": {"cwd": cwd, "gitRoot": cwd, "branch": "main"}, **more})


def said(t, text, **more):
    # UserMessageData, session-events.ts
    return (t, "user.message", {"content": text, "transformedContent": "<current_datetime>x</current_datetime>\n" + text,
                                "messageId": "m%d" % t, "agentMode": "interactive", **more})


def reply(t, call, tokens=None, model="gpt-5", asks=(), **envelope):
    # AssistantMessageData and its toolRequests, session-events.ts
    data = {"messageId": "a%d" % t, "content": "", "model": model, "providerId": "copilot", "apiCallId": call,
            "toolRequests": [{"toolCallId": c, "name": n, "arguments": a, "type": "function"} for c, n, a in asks]}
    if tokens is not None:
        data["outputTokens"] = tokens
    return (t, "assistant.message", data, envelope)


def cli(home, sid, text, yaml=None, name="events.jsonl"):
    # ~/.copilot/session-state/<id>/events.jsonl with workspace.yaml beside it:
    # https://github.com/github/copilot-sdk/blob/main/docs/features/session-persistence.md#what-gets-persisted
    put(home, f".copilot/session-state/{sid}/{name}", text)
    if yaml is not None:
        # keys as listed in https://github.com/seanthegeek/doubleagent/blob/main/research/copilot-cli.md#workspaceyaml
        put(home, f".copilot/session-state/{sid}/workspace.yaml",
            "".join("%s: %s\n" % kv for kv in {"id": sid, "cwd": WORK, **yaml}.items()))


def request(t, text, **more):
    # ISerializableChatRequestData:
    # https://github.com/microsoft/vscode/blob/main/src/vs/workbench/contrib/chat/common/model/chatModel.ts
    return {"requestId": "request_%d" % t, "timestamp": t,
            "message": {"text": text, "parts": [{"text": text, "kind": "text"}]},
            "variableData": {"variables": []}, "agent": {"id": "github.copilot.editsAgent"}, "modelId": "copilot/gpt-4.1",
            "response": [{"value": "Done.", "supportThemeIcons": False}], "responseId": "response_%d" % t,
            "responseTimestamp": t + 500, "result": {"timings": {"firstProgress": 300, "totalElapsed": 4000}, "metadata": {}},
            "modelState": {"value": 1, "completedAt": t + 4500}, **more}


def tool(call, tool_id, **more):
    # IChatToolInvocationSerialized:
    # https://github.com/microsoft/vscode/blob/main/src/vs/workbench/contrib/chat/common/chatService/chatService.ts
    return {"kind": "toolInvocationSerialized", "toolCallId": call, "toolId": tool_id, "invocationMessage": "Working",
            "pastTenseMessage": "Worked", "isComplete": True, "isConfirmed": {"type": 1}, "source": {"type": "internal"},
            "presentation": None, "originMessage": None, **more}


def chat(sid, requests, **more):
    # ISerializableChatData3, chatModel.ts
    return {"version": 3, "sessionId": sid, "creationDate": T - 1000, "initialLocation": "panel", "responderUsername":
            "GitHub Copilot", "requests": requests, "hasPendingEdits": False, "pendingRequests": [], **more}


def oplog(*entries):
    return "".join(json.dumps(e, separators=(",", ":")) + "\n" for e in entries)


class CopilotCli(ReaderCase):
    def test_a_typed_session_with_usage_records(self):
        # session.usage_record is not in the published types. It is described, with the same fields as the
        # published AssistantUsageData, in
        # https://github.com/specstoryai/getspecstory/blob/dev/specstory-cli/pkg/providers/copilotcli/COPILOTCLI-FORMAT.md
        usage = {"model": "gpt-5", "inputTokens": 1000, "outputTokens": 60, "reasoningTokens": 20, "cacheReadTokens": 900,
                 "cacheWriteTokens": 50, "duration": 800, "finishReason": "tool_calls", "reasoningEffort": "high",
                 "provider": {"id": "copilot", "kind": "copilot", "label": "GitHub Copilot"}, "apiCallId": "resp_1",
                 "accounting": {"sequence": 1, "sourceSessionId": "s1", "usageId": "resp_1"}}
        cli(self.home, "s1", events(
            "s1", start(T, "s1"),
            (T + 100, "system.message", {"content": "You are Copilot.", "role": "system"}),
            said(T + 1000, "fix the login test"),
            (T + 1100, "assistant.turn_start", {"turnId": "0"}),
            (T + 1900, "session.usage_record", {"usage": usage}),
            reply(T + 2000, "resp_1", 60, asks=[("call_1", "bash", {"command": "npm test", "description": "Run tests"}),
                                                ("call_2", "view", {"path": WORK + "/a.js"})]),
            reply(T + 2001, "resp_1", 60),  # a second piece of the same model call (chunkIndex): not a second reply
            # ToolExecutionStartData / ToolExecutionCompleteData, session-events.ts
            (T + 2100, "tool.execution_start", {"toolCallId": "call_1", "toolName": "bash",
                                                "arguments": {"command": "npm test", "description": "Run tests"}}),
            (T + 2600, "tool.execution_complete", {"toolCallId": "call_1", "success": False,
                                                   "shellExecution": {"exitCode": 1},
                                                   "error": {"message": "Command exited with code 1", "code": "failure"}}),
            (T + 2700, "tool.execution_start", {"toolCallId": "call_2", "toolName": "view",
                                                "arguments": {"path": WORK + "/a.js"}}),
            (T + 2710, "tool.execution_complete", {"toolCallId": "call_2", "success": True, "result": {"content": "ok"}}),
            (T + 2800, "tool.execution_start", {"toolCallId": "call_3", "toolName": "bash",
                                                "arguments": {"command": "false"}}),
            (T + 2900, "tool.execution_complete", {"toolCallId": "call_3", "success": True, "shellExecution": {"exitCode": 2},
                                                   "result": {"content": "<exited with exit code 2>"}}),
            said(T + 9000, "/review now", source="user"),
            (T + 9500, "abort", {"reason": "user_initiated"}),
            # ShutdownData: the totals repeat what the usage records hold and must not be added to them
            (T + 9900, "session.shutdown", {"shutdownType": "routine", "sessionStartTime": T, "totalApiDurationMs": 800,
                                            "codeChanges": {"linesAdded": 0, "linesRemoved": 0, "filesModified": []},
                                            "modelMetrics": {"gpt-5": {"requests": {"count": 1}, "usage": {
                                                "inputTokens": 1000, "outputTokens": 60, "cacheReadTokens": 900,
                                                "cacheWriteTokens": 50, "reasoningTokens": 20}}}}),
        ), yaml={"client_name": "github/cli", "name": '"Login test"', "created_at": iso(T)})
        cli(self.home, "s2", events("s2", start(T, "s2")), yaml={})  # opened and closed again

        db, printed = self.read("copilot")
        self.assertEqual(self.rows(db, "select * from session"), [(
            "copilot", "s1", None, "s1", "typed", WORK, "Login test", None, "gpt-5", "copilot", "high", None, "1.0.105",
            T, T + 9900, 2, 1, 3, 2, 50, 40, 20, 900, 50, None, 0, 1,
            os.path.getsize(os.path.join(self.home, ".copilot/session-state/s1/events.jsonl")),
            os.path.join(self.home, ".copilot/session-state/s1/events.jsonl"))])
        self.assertEqual(self.rows(db, "select session_id, ts, dir, kind, text, chars, src from prompt order by ts"),
                         [("s1", T + 1000, WORK, "typed", "fix the login test", 18, "transcript"),
                          ("s1", T + 9000, WORK, "command", "/review now", 11, "transcript")])
        self.assertEqual(self.rows(db, "select ts, tool, ok, arg, dur_ms, err from tool_call order by ts"),
                         [(T + 2100, "bash", 0, "npm test", 500, "Command exited with code 1"),
                          (T + 2700, "view", 1, WORK + "/a.js", 10, None),
                          (T + 2800, "bash", 0, "false", 100, "exit code 2")])
        # inputTokens counts the cached tokens and outputTokens the reasoning: both are taken out
        self.assertEqual(self.rows(db, "select * from response"),
                         [("copilot", "s1", T + 2000, 800, "gpt-5", "copilot", "high", 50, 40, 20, 900, 50, None,
                           "tool_calls")])
        self.assertIn("never used 1", printed)

    def test_a_sub_agent_and_text_that_only_looks_typed(self):
        task = {"description": "read the docs", "prompt": "Read the docs and report.", "agent_type": "explore"}
        cli(self.home, "s1", events(
            "s1", start(T, "s1"),
            said(T + 1000, "research the api"),
            reply(T + 2000, "a1", asks=[("call_t", "task", task)]),
            (T + 2100, "tool.execution_start", {"toolCallId": "call_t", "toolName": "task", "arguments": task}),
            # A sub-agent's events carry the envelope's agentId; some also name the call that started it, as
            # parentToolCallId or in subagent.started (SubagentStartedData). All of them are one child session.
            said(T + 2300, "Read the docs and report.", source="agent-ag-1")[:3] + ({"agentId": "ag-1"},),
            (T + 2400, "subagent.started", {"toolCallId": "call_t", "agentName": "explore", "agentDisplayName": "Explore",
                                            "agentDescription": "Reads code"}, {"agentId": "ag-1"}),
            reply(T + 3000, "a2", 5, agentId="ag-1", asks=[("call_v", "view", {"path": "docs.md"})]),
            (T + 3100, "tool.execution_start", {"toolCallId": "call_v", "toolName": "view", "arguments": {"path": "docs.md"},
                                                "parentToolCallId": "call_t"}),
            (T + 3200, "tool.execution_complete", {"toolCallId": "call_v", "success": True}, {"agentId": "ag-1"}),
            (T + 3300, "subagent.completed", {"toolCallId": "call_t", "agentName": "explore", "agentDisplayName": "Explore"}),
            (T + 3400, "tool.execution_complete", {"toolCallId": "call_t", "success": True}),
            said(T + 4000, "<skill>Use the pdf tools.</skill>", source="skill-pdf"),
            said(T + 5000, "Continue working on the task.", isAutopilotContinuation=True),
            said(T + 6000, "<system_notification>\nAgent explore finished\n</system_notification>"),
            (T + 7000, "user.message", {"content": "ship it", "transformedContent":
                                        "<cross_session_message>\nfrom_session_id: s9\nship it\n</cross_session_message>"}),
        ), yaml={"client_name": "github/cli"})

        db, _ = self.read("copilot")
        self.assertEqual(self.rows(db, "select id, parent_id, root_id, origin, agent, n_user, n_tool, n_assistant, "
                                       "t_start, t_end from session order by id"),
                         [("s1", None, "s1", "typed", None, 2, 1, 1, T, T + 7000),
                          ("s1/call_t", "s1", "s1", "subagent", "explore", 1, 1, 1, T + 2300, T + 3200)])
        self.assertEqual(self.rows(db, "select session_id, kind, ts from prompt order by ts"),
                         [("s1", "typed", T + 1000), ("s1/call_t", "agent", T + 2300), ("s1", "injected", T + 4000),
                          ("s1", "injected", T + 5000), ("s1", "injected", T + 6000), ("s1", "agent", T + 7000)])
        self.assertEqual(self.rows(db, "select session_id, tool, arg, dur_ms from tool_call order by ts"),
                         [("s1", "task", "read the docs", 1300), ("s1/call_t", "view", "docs.md", 100)])
        self.assertEqual(self.rows(db, "select session_id, tok_in, tok_out from response order by ts"),
                         [("s1", None, None), ("s1/call_t", None, 5)])

    def test_a_program_drove_it_or_an_agent_left_it_behind(self):
        # clientName: "Name of the client that created the session (for example `github/cli`)",
        # https://github.com/github/copilot-sdk/blob/main/nodejs/src/types.ts
        cli(self.home, "bot", events("bot", start(T, "bot"), said(T + 1000, "You are a reviewer. Review this diff.")),
            yaml={"client_name": "review-service"})
        cli(self.home, "app", events("app", start(T, "app"), said(T + 1000, "tidy the readme")),
            yaml={"client_name": "vscode-agent-host"})
        # StartData.detachedFromSpawningParentSessionId
        cli(self.home, "rem", events("rem", start(T + 5000, "rem", detachedFromSpawningParentSessionId="app"),
                                     said(T + 6000, "Summarise what was learned.")), yaml={"client_name": "github/cli"})
        db, _ = self.read("copilot")
        self.assertEqual(self.rows(db, "select s.id, s.parent_id, s.root_id, s.origin, p.kind from session s "
                                       "join prompt p on p.session_id = s.id order by s.id"),
                         [("app", None, "app", "typed", "typed"), ("bot", None, "bot", "dispatched", "agent"),
                          ("rem", "app", "app", "subagent", "agent")])

    def test_an_older_flat_log_keeps_totals_at_shutdown(self):
        # Before usage records a log held outputTokens per message and per-model totals in session.shutdown
        # (ShutdownModelMetricUsage, session-events.ts), which add up across resumes. The flat file layout is
        # named in https://github.com/Entelligence-AI/agentplay/blob/main/python/src/agentplay/_core/ingestion/
        # coding_agent/_sources/local/parsers/copilot.py
        def shutdown(t, **models):
            keys = ("inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens")
            return (t, "session.shutdown", {"shutdownType": "routine", "sessionStartTime": T, "totalApiDurationMs": 1,
                                            "codeChanges": {}, "modelMetrics": {
                                                m.replace("_", "-"): {"requests": {"count": 1}, "usage": dict(zip(keys, u))}
                                                for m, u in models.items()}})
        put(self.home, ".copilot/session-state/old.jsonl", events(
            "old", start(T, "old"),
            said(T + 1000, "rename foo"),
            reply(T + 2000, "x1", 30, model="m-1"),
            reply(T + 3000, "x2", 10, model="m-1"),
            shutdown(T + 4000, m_1=(1000, 50, 600, 100), m_2=(200, 20, 0, 0)),
            # ResumeData.context: "Updated working directory and git context at resume time"
            (T + 60000, "session.resume", {"resumeTime": iso(T + 60000), "eventCount": 5, "context": {"cwd": "/work/other"}}),
            said(T + 61000, "and bar"),
            reply(T + 62000, "x3", 5, model="m-1"),
            shutdown(T + 63000, m_1=(1500, 55, 900, 100), m_2=(200, 20, 0, 0)),
        ))
        db, _ = self.read("copilot")
        # the first shutdown's m-1 totals go on its last reply (output less the 30 already held), m-2 has no reply
        # and stands at the shutdown; the second shutdown adds only what came after the first
        self.assertEqual(self.rows(db, "select ts, model, tok_in, tok_out, tok_cache_read, tok_cache_write from response "
                                       "order by ts"),
                         [(T + 2000, "m-1", None, 30, None, None), (T + 3000, "m-1", 300, 20, 600, 100),
                          (T + 4000, "m-2", 200, 20, 0, 0), (T + 62000, "m-1", 200, 5, 300, 0)])
        self.assertEqual(self.rows(db, "select dir, origin, tok_in, tok_out, tok_cache_read, tok_cache_write, n_assistant "
                                       "from session"),
                         [("/work/other", "typed", 700, 75, 900, 100, 4)])
        self.assertEqual(self.rows(db, "select dir from prompt order by ts"), [(WORK,), ("/work/other",)])

    def test_a_rotated_log_is_read_once(self):
        # "Linked event journals": events.N.jsonl archives, and a head that opens with session.journal_link and
        # `checkpoint: true` copies. "History reads exclude `checkpoint: true` prefixes."
        # https://github.com/github/copilot-sdk/blob/main/docs/features/session-persistence.md#linked-event-journals
        link = (T + 5000, "session.journal_link", {"previousFile": "events.1.jsonl", "sessionId": "rot", "version": 1})
        copies = [start(T, "rot", cwd="/work/z") + ({"checkpoint": True},), said(T + 1000, "first") + ({"checkpoint": True},)]
        cli(self.home, "rot", name="events.1.jsonl", text=events(
            "rot", start(T, "rot", cwd="/work/z"), said(T + 1000, "first"), reply(T + 2000, "r1", 7)))
        cli(self.home, "rot", events("rot-head", link, *copies, said(T + 6000, "second")), yaml={})
        cli(self.home, "cut", events("cut", link, *copies, said(T + 6000, "third")), yaml={})  # its archive was deleted
        db, _ = self.read("copilot")
        self.assertEqual(self.rows(db, "select session_id, text, dir from prompt order by session_id, ts"),
                         [("cut", "third", "/work/z"), ("rot", "first", "/work/z"), ("rot", "second", "/work/z")])
        self.assertEqual(self.rows(db, "select id, n_assistant, version, t_start from session order by id"),
                         [("cut", 0, "1.0.105", T + 5000), ("rot", 1, "1.0.105", T)])

    def test_copies_are_counted_once(self):
        first = [start(T, "one"), said(T + 1000, "first question"), reply(T + 2000, "c1", 3)]
        cli(self.home, "one", events("one", *first), yaml={"created_at": iso(T)})
        put(self.home, ".copilot/session-state/one.jsonl", events("flat", *first))  # the same session in the older layout
        # a fork starts with its parent's events, under their ids
        cli(self.home, "a-fork", events("one", *first, said(T + 9000, "second question")), yaml={"created_at": iso(T + 8000)})
        # a chat session VS Code also wrote under the id of a CLI session: the CLI's log is the one kept
        put(self.home, CODE + "/workspaceStorage/w1/chatSessions/one.jsonl",
            oplog({"kind": 0, "v": chat("one", [request(T + 1000, "first question")])}))
        db, printed = self.read("copilot")
        self.assertEqual(self.rows(db, "select session_id, text from prompt order by ts"),
                         [("one", "first question"), ("a-fork", "second question")])
        self.assertEqual(self.rows(db, "select session_id from response"), [("one",)])
        self.assertIn("copies of a session already read 2", printed)
        self.assertIn("events already read in another log 2", printed)

    def test_damaged_files_are_left_out_and_counted(self):
        good = events("d1", start(T, "d1"), said(T + 1000, "still here"))
        cli(self.home, "d1", good + "{not json\n" + good.splitlines()[1][:40])  # a bad line, and a last line cut short
        os.makedirs(os.path.join(self.home, ".copilot/session-state/d2/events.jsonl"))
        put(self.home, CODE + "/workspaceStorage/w1/chatSessions/c1.jsonl", "not a log\n")
        put(self.home, CODE + "/workspaceStorage/w1/chatSessions/c2.json", [1, 2, 3])
        put(self.home, CODE + "/workspaceStorage/w1/chatSessions/c3.jsonl",
            oplog({"kind": 0, "v": chat("c3", [request(T + 1000, "kept")])},
                  {"kind": 2, "k": ["requests"], "v": [request(T + 2000, "kept too")]}) + '{"kind":2,"k":["reque\n'
            + oplog({"kind": 2, "k": ["requests"], "v": [request(T + 3000, "after the damage")]}))
        db, printed = self.read("copilot")
        self.assertEqual(self.rows(db, "select session_id, text from prompt order by ts, session_id"),
                         [("c3", "kept"), ("d1", "still here"), ("c3", "kept too")])
        self.assertIn("unparseable lines 2", printed)
        self.assertIn("chat logs cut short at a damaged line 1", printed)
        self.assertIn("files that failed to read (IsADirectoryError, JSONDecodeError, ValueError) 3", printed)

    def test_no_copilot_on_this_machine(self):
        put(self.home, "_out_marker", "")
        db, printed = self.read("copilot")
        self.assertIsNone(db)
        self.assertIn("Copilot: skipped, no session logs", printed)

    def test_nothing_but_unused_and_unread_sessions(self):
        put(self.home, ".copilot/history-session-state/session_1.json", {})  # before 0.0.342: format not published
        put(self.home, CODE + "/globalStorage/emptyWindowChatSessions/e1.jsonl", oplog({"kind": 0, "v": chat("e1", [])}))
        db, printed = self.read("copilot", env={"COPILOT_HOME": os.path.join(self.home, ".copilot")})
        self.assertIsNone(db)
        self.assertIn("Copilot: skipped, 0 CLI session logs and 1 VS Code chat files hold no prompt", printed)
        self.assertIn("1 logs from before CLI 0.0.342", printed)


class CopilotVsCode(ReaderCase):
    def test_a_change_log_is_replayed(self):
        # Entries {kind: 0 initial | 1 set | 2 push, cut back to `i` first | 3 delete, k: path, v}:
        # https://github.com/microsoft/vscode/blob/main/src/vs/workbench/contrib/chat/common/model/objectMutationLog.ts
        ran = tool("tc1", "run_in_terminal", isConfirmed={"type": 4}, startedAt=T + 1600, completedAt=T + 2100,
                   toolSpecificData={"kind": "terminal", "commandLine": {"original": "npm test"}, "language": "sh",
                                     "terminalCommandState": {"exitCode": 1, "timestamp": T + 1700, "duration": 400}})
        first = request(T + 1000, "fix the login test", response=[], result=None, modelState={"value": 0})
        # result.metadata of the Copilot extension (IResultMetadata, IToolCallRound):
        # https://github.com/microsoft/vscode/blob/main/extensions/copilot/src/extension/prompt/common/conversation.ts
        asked = {"id": "tc2", "name": "read_file", "arguments": json.dumps({"filePath": WORK + "/a.js", "startLine": 1})}
        result = {"timings": {"totalElapsed": 9000}, "metadata": {
            "resolvedModel": "gpt-4.1", "promptTokens": 800, "outputTokens": 40, "toolCallRounds": [
                {"id": "r1", "response": "", "toolInputRetry": 0, "timestamp": T + 2500, "toolCalls": [asked]}]}}
        put(self.home, CODE + "/workspaceStorage/w1/workspace.json", {"folder": "file:///work/my%20app"})
        path = put(self.home, CODE + "/workspaceStorage/w1/chatSessions/v1.jsonl", oplog(
            {"kind": 0, "v": chat("v1", [])},
            {"kind": 2, "k": ["requests"], "v": [first]},
            {"kind": 2, "k": ["requests", 0, "response"], "v": [{"value": "Running the tests.", "supportThemeIcons": False},
                                                               dict(ran, isComplete=False, completedAt=None)]},
            {"kind": 1, "k": ["requests", 0, "response", 1], "v": ran},
            # without startedAt: dated by its tool-call round; denied: {type: 0}
            {"kind": 2, "k": ["requests", 0, "response"], "v": [tool("tc2", "copilot_readFile"),
                                                               tool("tc3", "copilot_createFile", isConfirmed={"type": 0})]},
            {"kind": 1, "k": ["requests", 0, "result"], "v": result},
            {"kind": 1, "k": ["requests", 0, "modelState"], "v": {"value": 1, "completedAt": T + 10500}},
            # completionTokens is the whole request, promptTokens and lastCallCompletionTokens the last call (chatModel.ts)
            {"kind": 1, "k": ["requests", 0, "completionTokens"], "v": 120},
            {"kind": 1, "k": ["requests", 0, "lastCallCompletionTokens"], "v": 40},
            {"kind": 1, "k": ["requests", 0, "promptTokens"], "v": 900},
            {"kind": 1, "k": ["requests", 0, "elapsedMs"], "v": 8000},
            {"kind": 1, "k": ["customTitle"], "v": "Login test"},
            {"kind": 1, "k": [], "v": {"requests": []}},  # an empty path changes nothing
            {"kind": 2, "k": ["requests"], "v": [request(T + 20000, "a prompt the person took back"),
                                                 request(T + 21000, "x")]},
            {"kind": 2, "k": ["requests"], "i": 1, "v": [
                request(T + 30000, "/tests add one", modelState={"value": 2, "completedAt": T + 31000}, followups=[{"x": 1}]),
                # IChatUsageModelTotal: "sums across every model call the response made"; not added to completionTokens
                request(T + 40000, "Merge the agent's branch.", isSystemInitiated=True, completionTokens=300,
                        promptTokens=2000, modelTotals=[{"model": "claude-sonnet-4.5", "inputTokens": 5000,
                                                         "cachedTokens": 4000, "outputTokens": 300}]),
                request(T + 50000, "Continue", confirmation="Continue to iterate?", response=None, result=None)]},
            {"kind": 3, "k": ["requests", 1, "followups"]},
        ))
        db, _ = self.read("copilot")
        self.assertEqual(self.rows(db, "select * from session"), [(
            "copilot", "v1", None, "v1", "typed", "/work/my app", "Login test", "github.copilot.editsAgent", "gpt-4.1", None,
            None, None, None, T - 1000, T + 50000, 2, 3, 3, 2, 1900, 420, None, 4000, None, None, 0, 1,
            os.path.getsize(path), path)])
        self.assertEqual(self.rows(db, "select ts, kind, text, dir from prompt order by ts"),
                         [(T + 1000, "typed", "fix the login test", "/work/my app"),
                          (T + 30000, "command", "/tests add one", "/work/my app"),
                          (T + 40000, "injected", "Merge the agent's branch.", "/work/my app"),
                          (T + 50000, "injected", "Continue", "/work/my app")])
        self.assertEqual(self.rows(db, "select ts, tool, ok, arg, dur_ms, err from tool_call order by ts, tool"),
                         [(T + 1500, "copilot_createFile", 0, None, None, "denied"),
                          (T + 1600, "run_in_terminal", 0, "npm test", 500, "exit code 1"),
                          (T + 2500, "copilot_readFile", 1, WORK + "/a.js", None, None)])
        self.assertEqual(self.rows(db, "select ts, dur_ms, model, provider, tok_in, tok_out, tok_cache_read, stop "
                                       "from response order by ts"),
                         [(T + 1500, 8000, "gpt-4.1", None, 900, 120, None, None),
                          (T + 30500, 4000, "copilot/gpt-4.1", None, None, None, None, "cancelled"),
                          (T + 40500, 4000, "claude-sonnet-4.5", None, 1000, 300, 4000, None)])

    def test_the_older_single_document_and_its_copies(self):
        # Before VS Code 1.109 a session was one <id>.json; "boolean used by pre-1.104 versions" for isConfirmed
        # (chatService.ts). A request without a timestamp falls back to the session's creation (chatModel.ts).
        old = {"version": 2, "sessionId": "v2", "creationDate": T, "computedTitle": "Old chat",
               "requesterUsername": "someone", "responderUsername": "GitHub Copilot", "initialLocation": "panel", "requests": [
                   {"requestId": "r1", "message": {"text": "explain this file", "parts": []}, "variableData": {},
                    "response": [{"value": "It parses dates."}, tool("t1", "copilot_readFile", isConfirmed=True, source=None),
                                 tool("t2", "run_in_terminal", isConfirmed=False, source=None)],
                    "result": {"metadata": {}}, "isCanceled": False},
                   {"requestId": "r2", "timestamp": T + 5000, "message": "an even older plain string", "variableData": {}}]}
        put(self.home, CODE + "/workspaceStorage/w2/chatSessions/v2.json", old)
        # the same session after VS Code moved it to a change log, and a stale copy left in another workspace folder:
        # https://github.com/microsoft/vscode/blob/main/src/vs/workbench/contrib/chat/common/model/chatSessionStore.ts
        moved = dict(old, version=3, customTitle="Renamed")
        put(self.home, CODE + "/workspaceStorage/w2/chatSessions/v2.jsonl", oplog({"kind": 0, "v": moved}))
        stale = put(self.home, CODE + "/workspaceStorage/w3/chatSessions/v2.jsonl",
                    oplog({"kind": 0, "v": dict(moved, requests=[])}))
        os.utime(stale, (T / 1000 - 9999, T / 1000 - 9999))
        put(self.home, ".config/Code - Insiders/User/globalStorage/emptyWindowChatSessions/v3.json",
            dict(old, sessionId="v3", requests=old["requests"][1:]))
        db, printed = self.read("copilot")
        self.assertEqual(self.rows(db, "select id, title, dir, n_user, n_assistant, n_tool, n_tool_err, tok_in, t_start, "
                                       "t_end from session order by id"),
                         [("v2", "Renamed", None, 2, 1, 2, 1, None, T, T + 5000),
                          ("v3", "Old chat", None, 1, 0, 0, 0, None, T, T + 5000)])
        self.assertEqual(self.rows(db, "select session_id, ts, kind, text from prompt order by session_id, ts"),
                         [("v2", T, "typed", "explain this file"), ("v2", T + 5000, "typed", "an even older plain string"),
                          ("v3", T + 5000, "typed", "an even older plain string")])
        # no time of their own: the reply's, which is the request's, which is the session's creation
        self.assertEqual(self.rows(db, "select ts, tool, ok, err from tool_call order by tool"),
                         [(T, "copilot_readFile", 1, None), (T, "run_in_terminal", 0, "denied")])
        self.assertEqual(self.rows(db, "select ts, tok_in, tok_out, stop from response"), [(T, None, None, None)])
        self.assertIn("copies of a session already read 2", printed)
