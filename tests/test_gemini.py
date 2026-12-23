"""Gemini CLI: the session log (v0.39.0 and later) and the single JSON document before it.

The samples follow the CLI's source, google-gemini/gemini-cli, as it stood on main in December 2026:
  record shapes     https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/services/chatRecordingTypes.ts
  writer and loader https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/services/chatRecordingService.ts
  folders           https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/config/storage.ts
The reader has not been run on real sessions.
"""
import hashlib
import json
import time

from tests import ReaderCase, lines, ms, put

T = ms("2026-09-03 10:00:00")
WORK = "/work/app"
HASH = hashlib.sha256(WORK.encode()).hexdigest()  # projectHash: utils/paths.ts, getProjectHash
SID = "11111111-aaaa-4bbb-8ccc-000000000001"
MODEL = "gemini-2.5-pro"
TASK = "Your task is to do a deep investigation of the codebase: find the login tests"
# utils/environmentContext.ts: the first turn of every chat, written to the log as a "user" record
CONTEXT = "<session_context>\nThis is the Gemini CLI. We are setting up the context for our chat.\n</session_context>"


def iso(t):
    """unix ms -> the form of Date.toISOString(), which the CLI uses for every time it writes."""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t // 1000)) + ".%03dZ" % (t % 1000)


def header(sid, t, **more):
    """First line of a log (chatRecordingService.ts, doInitialize)."""
    return {"sessionId": sid, "projectHash": HASH, "startTime": iso(t), "lastUpdated": iso(t), **more}


def user(mid, t, text, shown=None):
    rec = {"id": mid, "timestamp": iso(t), "type": "user", "content": [{"text": text}]}
    if shown is not None:
        rec["displayContent"] = [{"text": shown}]
    return rec


def gemini(mid, t, text="", tokens=None, calls=None, model=MODEL):
    """A model reply as recordMessage / recordToolCalls write it."""
    rec = {"id": mid, "timestamp": iso(t), "type": "gemini", "content": text, "thoughts": [], "tokens": tokens,
           "model": model}
    if calls is not None:
        rec["toolCalls"] = calls
    return rec


def tokens(inp, out, cached=0, thoughts=0, tool=0):
    """TokensSummary: input is promptTokenCount, which includes the cached tokens."""
    return {"input": inp, "output": out, "cached": cached, "thoughts": thoughts, "tool": tool,
            "total": inp + out + thoughts + tool}


def call(cid, t, name, args, status="scheduled", **more):
    """ToolCallRecord. Written as 'scheduled' with the reply, and again when it has finished."""
    return {"id": cid, "name": name, "args": args, "status": status, "timestamp": iso(t), **more}


def answer(cid, name, response):
    return {"functionResponse": {"id": cid, "name": name, "response": response}}


def touched(t):
    return {"$set": {"lastUpdated": iso(t)}}


def chat(home, name, records, project="app", root=".gemini"):
    """Write one session file. A list of records becomes a log; str and bytes go in as they are."""
    return put(home, f"{root}/tmp/{project}/chats/{name}", lines(records) if isinstance(records, list) else records)


class Gemini(ReaderCase):
    def test_a_typed_session_with_tool_calls_tokens_and_a_subagent(self):
        agent = "22222222-aaaa-4bbb-8ccc-000000000002"
        put(self.home, ".gemini/tmp/app/.project_root", WORK)  # config/projectRegistry.ts
        asked = [call("c1", T + 2000, "run_shell_command", {"command": "make test"}),
                 call("c2", T + 2000, "read_file", {"file_path": "a.py"}),
                 call("c3", T + 2000, "codebase_investigator", {"objective": "find the login tests"})]
        done = [call("c1", T + 2600, "run_shell_command", {"command": "make test"}, "error", resultDisplay="2 failed",
                     result=[answer("c1", "run_shell_command", {"error": "2 failed"})]),
                call("c2", T + 2600, "read_file", {"file_path": "a.py"}, "success",
                     result=[answer("c2", "read_file", {"output": "def test_login(): ..."})]),
                call("c3", T + 2600, "codebase_investigator", {"objective": "find the login tests"}, "success",
                     agentId=agent, result=[answer("c3", "codebase_investigator", {"output": "tests/test_login.py"})])]
        chat(self.home, "session-2026-09-03T10-00-11111111.jsonl", [
            header(SID, T, kind="main"),
            user("env", T + 10, CONTEXT),
            touched(T + 10),
            # what was sent to the model, and in displayContent what was submitted (core/geminiChat.ts)
            user("p1", T + 1000, "fix the login test @a.py\n--- Content from referenced files ---\ndef test_login(): ...",
                 shown="fix the login test @a.py"),
            touched(T + 1000),
            gemini("g1", T + 2000, "", tokens(1000, 20, cached=900, thoughts=5), asked),
            gemini("g1", T + 2000, "", tokens(1000, 20, cached=900, thoughts=5), done),  # the last record per id wins
            # the tools' results go back to the model as a "user" record: not a prompt
            {"id": "r1", "timestamp": iso(T + 2700), "type": "user",
             "content": [c["result"][0] for c in done] + [{"text": "a hint typed while the tools ran"}]},
            touched(T + 2700),
            gemini("g2", T + 4000, "The test passes now.", tokens(300, 10, tool=7)),
            touched(T + 4000),
            {"id": "i1", "timestamp": iso(T + 5000), "type": "info", "content": "Model switched."},
            user("p2", T + 9000, "/review now"),
            {"$set": {"summary": "Login test"}},
            touched(T + 9000),
        ])
        # a subagent's log sits in a folder named after the session that started it
        chat(self.home, f"{SID}/{agent}.jsonl", [
            header(agent, T + 2100, kind="subagent", directories=[WORK]),
            {"$set": {"subagentMetadata": {"agentName": "codebase_investigator", "parentSessionId": SID,
                                           "parentCallId": "c3", "model": MODEL, "objective": "find the login tests"}}},
            user("s1", T + 2200, TASK),
            gemini("s2", T + 2400, "tests/test_login.py", tokens(50, 5)),
            {"$set": {"subagentMetadata": {"agentName": "codebase_investigator", "parentSessionId": SID,
                                           "terminateReason": "GOAL", "turnCount": 1, "durationMs": 300}}},
        ])
        # started and closed again: only the context the CLI writes itself
        chat(self.home, "session-2026-09-03T11-00-33333333.jsonl", [
            header("33333333-aaaa-4bbb-8ccc-000000000003", T + 3600000, kind="main"),
            user("env", T + 3600010, CONTEXT),
        ])

        db, printed = self.read("gemini")
        self.assertEqual(
            self.rows(db, "select id, parent_id, root_id, origin, dir, title, agent, model, provider, version, "
                          "t_start, t_end from session order by t_start"),
            [(SID, None, SID, "typed", WORK, "Login test", None, MODEL, None, None, T, T + 9000),
             (agent, SID, SID, "subagent", WORK, None, "codebase_investigator", MODEL, None, None, T + 2100, T + 2400)])
        self.assertEqual(self.rows(db, "select session_id, kind, text, chars, ts, dir, src from prompt order by ts"), [
            (SID, "injected", CONTEXT, len(CONTEXT), T + 10, WORK, "transcript"),
            (SID, "typed", "fix the login test @a.py", 24, T + 1000, WORK, "transcript"),
            (agent, "agent", TASK, len(TASK), T + 2200, WORK, "transcript"),
            (SID, "command", "/review now", 11, T + 9000, WORK, "transcript")])
        # asked for at T+2000, finished at T+2600
        self.assertEqual(self.rows(db, "select tool, ok, arg, dur_ms, err, ts from tool_call order by rowid"), [
            ("run_shell_command", 0, "make test", 600, "2 failed", T + 2000),
            ("read_file", 1, "a.py", 600, None, T + 2000),
            ("codebase_investigator", 1, "find the login tests", 600, None, T + 2000)])
        # input 1000 with 900 of it cached; 7 tokens of tool-use prompt are input the API counts apart
        self.assertEqual(
            self.rows(db, "select session_id, ts, model, provider, tok_in, tok_out, tok_reason, tok_cache_read, "
                          "tok_cache_write, dur_ms, stop from response order by ts"),
            [(SID, T + 2000, MODEL, None, 100, 20, 5, 900, None, None, None),
             (agent, T + 2400, MODEL, None, 50, 5, 0, 0, None, None, None),
             (SID, T + 4000, MODEL, None, 307, 10, 0, 0, None, None, None)])
        self.assertEqual(
            self.rows(db, "select n_user, n_assistant, n_tool, n_tool_err, tok_in, tok_out, tok_reason, tok_cache_read, "
                          "tok_cache_write, cost_usd from session where id=?", SID),
            [(2, 2, 3, 1, 407, 30, 5, 900, None, None)])
        self.assertIn("never used 1", printed)
        self.assertNotIn("login", printed)

    def test_what_was_taken_back_still_counts(self):
        # chatRecordingService.ts, rewindTo and updateMessagesFromHistory: a rewind, an interrupted turn and a
        # failed send all append {"$rewindTo": <id>}; the loader then drops that message and all after it
        chat(self.home, "session-2026-09-03T10-00-11111111.jsonl", [
            header(SID, T),
            user("p1", T + 1000, "try a regex"),
            gemini("g1", T + 2000, "Done.", tokens(200, 40, cached=50), [
                call("c1", T + 2500, "replace", {"file_path": "parse.py"}, "success")]),
            {"$rewindTo": "p1"},
            user("p2", T + 5000, "try a regex"),  # typed again: a second prompt, not a copy
            gemini("g2", T + 6000, "Done again.", tokens(100, 10)),
        ])
        db, printed = self.read("gemini")
        self.assertEqual(self.rows(db, "select kind, text, ts from prompt order by ts"),
                         [("typed", "try a regex", T + 1000), ("typed", "try a regex", T + 5000)])
        self.assertEqual(self.rows(db, "select tok_in, tok_out, tok_cache_read from response order by ts"),
                         [(150, 40, 50), (100, 10, 0)])
        # written once, already finished: its own time, and no duration
        self.assertEqual(self.rows(db, "select tool, ok, arg, dur_ms, ts from tool_call"),
                         [("replace", 1, "parse.py", None, T + 2500)])
        self.assertEqual(self.rows(db, "select origin, dir, n_user, n_assistant, n_tool, tok_in from session"),
                         [("typed", None, 2, 2, 1, 250)])
        self.assertIn("messages 2, in 1 rewinds", printed)

    def test_a_compression_rewrites_the_history_and_nothing_is_counted_twice(self):
        # core/client.ts tryCompressChat -> startChat(newHistory, resumedData): the recorder is initialised again
        # ({"$set": {"sessionId"}}), the summary and the turns that were kept are appended under new ids, and
        # one $patch removes every older message (chatRecordingService.ts, updateMessagesFromHistory)
        chat(self.home, "session-2026-09-03T10-00-11111111.jsonl", [
            header(SID, T),
            user("env", T + 10, CONTEXT),
            user("p1", T + 1000, "add a cache"),
            gemini("g1", T + 2000, "Added.", tokens(500, 50)),
            user("p2", T + 3000, "now test it"),
            gemini("g2", T + 4000, "Tested.", tokens(700, 30)),
            {"$set": {"sessionId": SID}},
            user("n1", T + 60000, "<state_snapshot><overall_goal>a cache</overall_goal></state_snapshot>"),
            {"id": "n2", "timestamp": iso(T + 60000), "type": "gemini",
             "content": [{"text": "Got it. Thanks for the additional context!"}]},
            user("n3", T + 60001, "now test it"),
            {"id": "n4", "timestamp": iso(T + 60001), "type": "gemini", "content": [{"text": "Tested."}]},
            {"$patch": {"removeIds": ["p1", "g1", "p2", "g2"]}},
            touched(T + 60002),
            user("p3", T + 70000, "ship it"),
            gemini("g3", T + 71000, "Shipped.", tokens(90, 9)),
        ])
        db, printed = self.read("gemini")
        self.assertEqual(self.rows(db, "select kind, substr(text, 1, 16), ts from prompt order by ts"), [
            ("injected", "<session_context", T + 10),
            ("typed", "add a cache", T + 1000),
            ("typed", "now test it", T + 3000),  # when it was typed, not when the CLI wrote it again
            ("injected", "<state_snapshot>", T + 60000),
            ("typed", "ship it", T + 70000)])
        self.assertEqual(self.rows(db, "select tok_in, tok_out from response order by ts"), [(500, 50), (700, 30), (90, 9)])
        self.assertEqual(self.rows(db, "select n_user, n_assistant, n_compact, tok_in from session"), [(3, 3, 1, 1290)])
        self.assertIn("prompts the CLI re-recorded 1, model turns the CLI wrote itself 2", printed)
        self.assertIn("messages 4, in 0 rewinds", printed)

    def test_set_patch_and_rewind_together(self):
        # the sample in chatRecordingService.test.ts, "should support legacy $set: { messages } checkpoints
        # alongside new $patch and $rewindTo records in loadConversationRecord", with its header's hash changed
        # https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/services/chatRecordingService.test.ts
        chat(self.home, "session-2026-01-01T00-00-mixedses.jsonl", [
            {"sessionId": "mixed-session", "projectHash": HASH, "startTime": "2026-01-01T00:00:00.000Z",
             "lastUpdated": "2026-01-01T00:00:00.000Z"},
            {"$set": {"messages": [
                {"id": "m1", "type": "user", "timestamp": "2026-01-01T00:01:00.000Z", "content": "First user prompt"},
                {"id": "m2", "type": "gemini", "timestamp": "2026-01-01T00:02:00.000Z",
                 "content": "Initial model response", "toolCalls": [
                     {"id": "tc-1", "name": "read_file", "args": {}, "result": "raw-output", "status": "success",
                      "timestamp": "2026-01-01T00:02:00.000Z"}]}]}},
            {"id": "m3", "type": "user", "timestamp": "2026-01-01T00:03:00.000Z", "content": "Second user prompt"},
            {"$patch": {"updates": [{"id": "m2", "content": [{"text": "Updated model response"}],
                                     "toolCalls": [{"id": "tc-1", "result": [{"text": "masked-output"}]}]}]}},
            # added to the sample: an empty turn the CLI fills in (core/geminiChat.ts, replaceEmptyTrailingUserTurn),
            # a second full copy of the history that leaves the last two prompts out, and a rewind to an id
            # that is no longer there, which empties the conversation
            {"id": "m4", "type": "user", "timestamp": "2026-01-01T00:04:00.000Z", "content": [{"text": ""}]},
            {"$patch": {"id": "m4", "content": [{"text": "Please continue."}]}},
            {"$set": {"lastUpdated": "2026-01-01T00:05:00.000Z", "messages": [
                {"id": "m1", "type": "user", "timestamp": "2026-01-01T00:01:00.000Z", "content": "First user prompt"},
                {"id": "m2", "type": "gemini", "timestamp": "2026-01-01T00:02:00.000Z", "model": MODEL,
                 "tokens": tokens(10, 2), "content": [{"text": "Updated model response"}], "toolCalls": [
                     {"id": "tc-1", "name": "read_file", "args": {}, "result": [{"text": "masked-output"}],
                      "status": "success", "timestamp": "2026-01-01T00:02:00.000Z"}]}]}},
            {"$rewindTo": "m3"},
        ])
        db, printed = self.read("gemini")
        t = ms("2026-01-01 00:00:00")
        self.assertEqual(self.rows(db, "select kind, text, ts from prompt order by ts"), [
            ("typed", "First user prompt", t + 60000),
            ("typed", "Second user prompt", t + 180000),
            ("injected", "Please continue.", t + 240000)])
        self.assertEqual(self.rows(db, "select tool, ok, arg, dur_ms, err, ts from tool_call"),
                         [("read_file", 1, None, None, None, t + 120000)])
        self.assertEqual(self.rows(db, "select model, tok_in, tok_out, ts from response"), [(MODEL, 10, 2, t + 120000)])
        self.assertEqual(self.rows(db, "select id, t_start, t_end, n_user from session"),
                         [("mixed-session", t, t + 300000, 2)])
        self.assertIn("messages 4, in 1 rewinds", printed)

    def test_the_older_single_document_and_its_copies(self):
        # Before v0.39.0 a session was one JSON document, written with JSON.stringify(conversation, null, 2):
        # https://github.com/google-gemini/gemini-cli/blob/v0.28.0/packages/core/src/services/chatRecordingService.ts
        # Before v0.29.0 its folder was the SHA-256 of the project's path. v0.29.0 copies that folder to a short
        # name and leaves the old one (config/storageMigration.ts); projects.json maps the path to the name.
        old = {"sessionId": SID, "projectHash": HASH, "startTime": iso(T), "lastUpdated": iso(T + 4000), "messages": [
            user("p1", T + 1000, "rename foo"),
            gemini("g1", T + 2000, "Renamed.", tokens(80, 8, cached=30, thoughts=2), [
                call("c1", T + 3000, "read_file", {"absolute_path": "/work/app/foo.py"}, "cancelled")]),
            user("p2", T + 3500, "Please continue."),  # what the CLI sends when the model stops early (core/client.ts)
        ]}
        only = {"sessionId": "44444444-aaaa-4bbb-8ccc-000000000004", "projectHash": HASH, "startTime": iso(T - 9000),
                "lastUpdated": iso(T - 8000), "messages": [user("p1", T - 9000, "what does foo do")]}
        put(self.home, ".gemini/projects.json", {"projects": {WORK: "app"}})
        put(self.home, f".gemini/tmp/{HASH}/chats/session-2026-09-03T10-00-11111111.json", json.dumps(old, indent=2))
        put(self.home, f".gemini/tmp/{HASH}/chats/session-2026-09-03T09-59-44444444.json", json.dumps(only, indent=2))
        put(self.home, ".gemini/tmp/app/chats/session-2026-09-03T10-00-11111111.json", json.dumps(old, indent=2))
        # resumed by v0.39.0 or later: the document is written out again as a log next to it, and goes on there
        log = chat(self.home, "session-2026-09-03T10-00-11111111.jsonl", [
            {k: v for k, v in old.items() if k != "messages"}, *old["messages"],
            {"$set": {"sessionId": SID}},
            user("p3", T + 90000, "and bar too"),
            touched(T + 90000),
        ])
        db, printed = self.read("gemini")
        self.assertEqual(self.rows(db, "select id, origin, dir, t_start, t_end, n_user, n_tool, n_tool_err "
                                       "from session order by t_start"),
                         [("44444444-aaaa-4bbb-8ccc-000000000004", "typed", WORK, T - 9000, T - 8000, 1, 0, 0),
                          (SID, "typed", WORK, T, T + 90000, 2, 1, 1)])
        self.assertEqual(self.rows(db, "select src_file from session where id=?", SID), [(log,)])  # the fuller one
        self.assertEqual(self.rows(db, "select kind, text, ts from prompt order by ts"), [
            ("typed", "what does foo do", T - 9000),
            ("typed", "rename foo", T + 1000),
            ("injected", "Please continue.", T + 3500),
            ("typed", "and bar too", T + 90000)])
        self.assertEqual(self.rows(db, "select tool, ok, arg, dur_ms, err from tool_call"),
                         [("read_file", 0, "/work/app/foo.py", None, None)])
        self.assertEqual(self.rows(db, "select tok_in, tok_out, tok_reason, tok_cache_read from response"), [(50, 8, 2, 30)])
        self.assertIn("4 session files, 3 of them from before v0.39.0", printed)
        self.assertIn("repeating a session id 2", printed)

    def test_a_run_nobody_typed_into_the_terminal_for(self):
        # core/logger.ts: the terminal UI appends every submitted line to logs.json, under the id the process
        # started with (ui/hooks/useLogger.ts). `gemini -p` and other clients do not write it.
        put(self.home, ".gemini/tmp/app/.project_root", WORK + "\n")
        put(self.home, ".gemini/tmp/app/logs.json", json.dumps([
            {"sessionId": "another", "messageId": 0, "type": "user", "message": "hello", "timestamp": iso(T + 1000)},
            {"sessionId": "another", "messageId": 1, "type": "user", "message": "bye", "timestamp": iso(T + 500000)},
        ], indent=2))
        ids = ["%d0000000-aaaa-4bbb-8ccc-00000000000%d" % (n, n) for n in (5, 6, 7)]
        for sid, t in zip(ids, (T, T + 100000, T + 900000)):
            chat(self.home, "session-2026-09-03T10-00-%s.jsonl" % sid[:8], [
                header(sid, t), user("p1", t + 2000, "Review this diff."), gemini("g1", t + 3000, "Fine.", tokens(9, 1))])
        db, _ = self.read("gemini")
        self.assertEqual(self.rows(db, "select s.id, s.origin, p.kind from session s join prompt p on p.session_id=s.id "
                                       "order by s.t_start"),
                         [(ids[0], "typed", "typed"),        # a line was typed while it ran, whatever id it is under
                          (ids[1], "dispatched", "agent"),   # lines before and after it, none during
                          (ids[2], "typed", "typed")])       # after the last line: nothing to tell by

    def test_a_damaged_file_is_left_out(self):
        chat(self.home, "session-2026-09-03T10-00-11111111.jsonl", lines([
            header(SID, T), user("p1", T + 1000, "still here"),
            {"id": "p2", "type": "user", "content": "no time on this one"},
        ]) + '{"id": "g1", "type": "gemini", "timest\n')  # the CLI was killed while writing its last line
        chat(self.home, "session-2026-09-03T10-01-aaaaaaaa.jsonl", "{not json at all")
        chat(self.home, "session-2026-09-03T10-02-bbbbbbbb.json", "[1, 2, 3]")
        chat(self.home, "session-2026-09-03T10-03-cccccccc.jsonl", b'{"sessionId": "x", "projectHash": \xff\xfe\n')
        db, printed = self.read("gemini")
        self.assertEqual(self.rows(db, "select id, n_user from session"), [(SID, 1)])
        self.assertEqual(self.rows(db, "select text from prompt"), [("still here",)])
        self.assertIn("unparseable lines 1,", printed)
        self.assertIn("files that failed to read 3 (JSONDecodeError, UnicodeDecodeError, ValueError)", printed)
        self.assertIn("records without a time 1", printed)

    def test_the_sandbox_folder_and_another_home(self):
        # config/storage.ts, getGlobalRuntimeDir: under SANDBOX=sandbox-exec the same files go to ~/.cache/.gemini;
        # utils/paths.ts, homedir: GEMINI_CLI_HOME stands in for the home folder
        records = [header(SID, T), user("p1", T + 1000, "hello"), gemini("g1", T + 2000, "Hi.", tokens(5, 1))]
        chat(self.home, "session-2026-09-03T10-00-11111111.jsonl", records, root=".cache/.gemini")
        put(self.home, ".cache/.gemini/projects.json", {"projects": {WORK: "app"}})
        chat(self.home, "session-2026-09-03T10-00-11111111.jsonl", [
            header("88888888-aaaa-4bbb-8ccc-000000000008", T), *records[1:]], root="elsewhere/.gemini")
        db, _ = self.read("gemini")
        self.assertEqual(self.rows(db, "select id, dir from session"), [(SID, WORK)])
        db, _ = self.read("gemini", env={"GEMINI_CLI_HOME": f"{self.home}/elsewhere"})
        self.assertEqual(self.rows(db, "select id, dir from session"), [("88888888-aaaa-4bbb-8ccc-000000000008", None)])

    def test_no_gemini_cli_on_this_machine(self):
        put(self.home, ".gemini/antigravity-cli/history.jsonl", "")  # another tool shares the folder
        put(self.home, ".gemini/tmp/app/logs.json", "[]")
        db, printed = self.read("gemini")
        self.assertIsNone(db)
        self.assertIn("Gemini CLI: skipped", printed)
