"""Antigravity: the transcript log `agy` writes for each conversation, and the files around it.

The reader has been run on three real `agy` 1.5.25 conversations. It has never seen a desktop-app conversation, a
subagent, a fork or a canceled step: those samples follow the documentation, not a real file.
"""
import os
import sqlite3
import time

from tests import ReaderCase, lines, ms, put

CLI = ".gemini/antigravity-cli"
APP = ".gemini/antigravity"
T = ms("2026-09-03 10:00:00")
WORK = "/work/app"
MODEL = "gemini-4-hydrogen-high"


def utc(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t / 1000))


def local(t):
    """The same moment the way a tool result writes it, in the machine's own zone."""
    return time.strftime("%Y-%m-%dT%H:%M:%S+10:00", time.gmtime(t / 1000 + 36000))


# The transcript has no published schema. agy's changelog names the two logs and says which steps reach them
# (1.2.4, 1.5.22, 1.5.26): https://github.com/google-antigravity/antigravity-cli/blob/main/CHANGELOG.md
# The fields below are the ones in real brain/<id>/.system_generated/logs/transcript_full.jsonl files that
# agy 1.5.25 wrote. Every line has step_index, type, source, status, created_at.
def user(i, t, text, source="USER_EXPLICIT", status="DONE"):
    return {"step_index": i, "source": source, "type": "USER_INPUT", "status": status, "created_at": utc(t),
            "content": "<USER_REQUEST>\n%s\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: %s\n"
                       "</ADDITIONAL_METADATA>\n<USER_SETTINGS_CHANGE>\nThe user changed setting `agentMode` to "
                       "`auto`.\n</USER_SETTINGS_CHANGE>" % (text, local(t))}


def reply(i, t, calls=(), tokens=(100, 20, 900), status="DONE", **more):
    d = {"step_index": i, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": status, "created_at": utc(t),
         "model": MODEL, "input_tokens": tokens[0], "output_tokens": tokens[1], "cache_read_tokens": tokens[2]}
    if calls:
        d["tool_calls"] = [{"name": name, "args": args} for name, args in calls]
    return {**d, **more}


def result(i, t, body, status="DONE", took=0, **more):
    """A tool's result. The two header lines are whole seconds; a task still running has no second one."""
    head = "Created At: %s\n" % local(t)
    if took is not None:
        head += "Completed At: %s\n" % local(t + took)
    return {"step_index": i, "source": "MODEL", "type": "GENERIC", "status": status, "created_at": utc(t),
            "content": head + body, **more}


def log(home, cid, steps, folder=CLI, name="transcript_full.jsonl"):
    return put(home, f"{folder}/brain/{cid}/.system_generated/logs/{name}", lines(steps))


def database(home, path, script, *inserts):
    full = os.path.join(home, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    db = sqlite3.connect(full)
    db.executescript(script)
    for sql, args in inserts:
        db.execute(sql, args)
    db.commit()
    return db


# conversation_summaries.db as agy 1.5.30 creates it. Subagents and their parents are in agy's documentation:
# https://antigravity.google/docs/cli/conversations.md
SUMMARIES = """
CREATE TABLE `conversation_summaries` (`conversation_id` text,`title` text NOT NULL DEFAULT "",
  `preview` text NOT NULL DEFAULT "",`step_count` integer NOT NULL DEFAULT 0,`last_modified_time` datetime NOT NULL,
  `workspace_uris` text NOT NULL,`status` text NOT NULL DEFAULT "",`source` text NOT NULL DEFAULT "",
  `project_id` text NOT NULL DEFAULT "",`agent_name` text NOT NULL DEFAULT "",
  `parent_conversation_id` text NOT NULL DEFAULT "",`nesting_depth` integer NOT NULL DEFAULT 0,
  `battle_id` text NOT NULL DEFAULT "",`winning_conversation_id` text NOT NULL DEFAULT "",
  `not_fully_idle` numeric NOT NULL DEFAULT false,`killed` numeric NOT NULL DEFAULT false,
  `last_user_input_time` datetime NOT NULL,`last_user_input_step_index` integer NOT NULL DEFAULT -1,
  `app_data_dir` text NOT NULL DEFAULT "",`raw_summary` blob,`group_id` text NOT NULL DEFAULT "",
  PRIMARY KEY (`conversation_id`));
CREATE TABLE conversation_parents (conversation_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL) WITHOUT ROWID;
"""


def summary(cid, title="", work=WORK, agent="", parent=""):
    return ("INSERT INTO conversation_summaries(conversation_id, title, workspace_uris, agent_name, "
            "parent_conversation_id, nesting_depth, last_modified_time, last_user_input_time, app_data_dir) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (cid, title, '["file://%s"]' % work, agent, parent, 1 if parent else 0,
             "2026-09-03 10:00:00+00:00", "0001-01-01 00:00:00+00:00", "antigravity-cli"))


# conversations/<id>.db as agy 1.5.30 has it: seven tables, of which the reader touches these two (the columns of
# `steps` it never reads are left out here).
# Its blobs are protobuf with no published schema. The field numbers are the ones in the struct tags of the agy
# binary (input_tokens 2, output_tokens 3, cache_read_tokens 5, thinking_output_tokens 9,
# response_output_tokens 10); a community reader documents the same record:
# https://github.com/kenn-io/agentsview/blob/main/internal/parser/antigravity.go
CONVERSATION = """
CREATE TABLE `steps` (`idx` integer,`step_type` integer NOT NULL DEFAULT 0,`status` integer NOT NULL DEFAULT 0,
  `step_payload` blob,`step_format` integer NOT NULL DEFAULT 0,PRIMARY KEY (`idx`));
CREATE TABLE `gen_metadata` (`idx` integer,`data` blob,`size` integer NOT NULL DEFAULT 0,PRIMARY KEY (`idx`));
"""


def pb(*pairs):
    """A protobuf message: an int is written as a varint field, bytes as a length-delimited one."""
    def varint(n):
        out = bytearray()
        while n > 0x7F:
            out.append(n & 0x7F | 0x80)
            n >>= 7
        return bytes(out + bytes([n]))
    return b"".join(varint(field << 3) + varint(v) if isinstance(v, int)
                    else varint(field << 3 | 2) + varint(len(v)) + v for field, v in pairs)


def usage(i, t_in, t_out, cache, think):
    """One model call: the request first, then the call's metadata (field 1) holding its usage (field 4)."""
    counts = pb((1, 1525), (2, t_in), (3, t_out), (5, cache), (6, 24), (9, think), (10, t_out - think))
    return ("INSERT INTO gen_metadata(idx, data) VALUES(?,?)",
            (i, pb((3, b"the request, some kilobytes of it"), (1, pb((3, 1525), (4, counts), (9, b"id"))))))


# history.jsonl, measured on agy 1.5.25; the `historySize` setting trims it:
# https://antigravity.google/docs/settings.md
def typed(t, text, cid=None, work=WORK):
    d = {"display": text, "timestamp": t, "workspace": work}
    if cid:
        d["conversationId"] = cid
    if text.startswith("/"):
        d["type"] = "slash_command"
    return d


class Antigravity(ReaderCase):
    def test_typed_session_with_tools_tokens_and_what_was_injected(self):
        steps = [
            user(0, T, "fix the login test"),
            reply(1, T + 1000, thinking="look at the test first", calls=[
                ("run_command", {"CommandLine": "make test", "WaitMsBeforeAsync": 500, "toolSummary": "Run tests"}),
                ("read_file", {"Path": "/work/app/a.py", "StartLine": 1, "EndLine": 9}),
                ("read_file", {"Path": "/work/app/b.py", "StartLine": 90, "EndLine": 99}),
                ("run_command", {"CommandLine": "npm run dev", "WaitMsBeforeAsync": 500})]),
            result(2, T + 1000, "Command exited with code 2.\n\n2 failed", took=3000),
            result(3, T + 1000, "Showing lines 1-9 of 9\nimport os", took=1000),
            result(4, T + 2000, "Encountered error in step execution: invalid line range", status="ERROR",
                   error="invalid line range: StartLine 90 is past the end"),
            result(5, T + 2000, "Tool is running as a background task with task id: t-5\n", status="RUNNING",
                   took=None),
            reply(6, T + 8000, tokens=(50, 7, 1000), content="Two tests fail."),
            {"step_index": 7, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
             "created_at": utc(T + 20000), "content": "The following is a <SYSTEM_MESSAGE>: task t-5 finished."},
            user(8, T + 90000, "thanks"),
            user(9, T + 95000, "continue with the plan", source="USER_IMPLICIT"),
        ]
        log(self.home, "c1", steps)
        # the condensed log and the shards repeat the full one: neither may be read
        log(self.home, "c1", [dict(s, truncated_fields=["content"]) for s in steps], name="transcript.jsonl")
        log(self.home, "c1", steps, name="chunks/transcript_full/0.jsonl")
        put(self.home, f"{CLI}/history.jsonl", lines([
            typed(T + 400, "fix the login test"),          # typed before the conversation had an id
            typed(T + 60000, "/model", "c1"),              # a slash command never reaches the transcript
            typed(T + 90700, "thanks", "c1"),
        ]))
        database(self.home, f"{CLI}/conversation_summaries.db", SUMMARIES, summary("c1", "Login test")).close()
        database(self.home, f"{CLI}/conversations/c1.db", CONVERSATION, usage(0, 100, 20, 900, 12)).close()

        db, printed = self.read("antigravity")
        self.assertEqual(self.rows(db, "select id, parent_id, root_id, origin, dir, title, model, t_start, t_end, "
                                       "n_user, n_assistant, n_tool, n_tool_err, n_abort from session"),
                         [("c1", None, "c1", "typed", WORK, "Login test", MODEL, T, T + 95000, 3, 2, 4, 2, 0)])
        self.assertEqual(self.rows(db, "select kind, text, chars, ts, dir, src from prompt order by ts"), [
            ("typed", "fix the login test", 18, T, WORK, "transcript"),
            ("injected", "The following is a <SYSTEM_MESSAGE>: task t-5 finished.", 55, T + 20000, WORK, "transcript"),
            ("command", "/model", 6, T + 60000, WORK, "transcript"),
            ("typed", "thanks", 6, T + 90000, WORK, "transcript"),
            ("injected", "continue with the plan", 22, T + 95000, WORK, "transcript")])
        self.assertEqual(self.rows(db, "select tool, ok, arg, ts, dur_ms, err from tool_call order by rowid"), [
            ("run_command", 0, "make test", T + 1000, 3000, "exit 2"),
            ("read_file", 1, "/work/app/a.py", T + 1000, 1000, None),
            ("read_file", 0, "/work/app/b.py", T + 2000, 0, "invalid line range: StartLine 90 is past the end"),
            ("run_command", None, "npm run dev", T + 2000, None, None)])
        # output_tokens includes thinking; only the first reply has a database record that says how much
        self.assertEqual(self.rows(db, "select ts, model, provider, tok_in, tok_out, tok_reason, tok_cache_read, "
                                       "tok_cache_write, stop from response order by ts"),
                         [(T + 1000, MODEL, None, 100, 8, 12, 900, None, None),
                          (T + 8000, MODEL, None, 50, 7, None, 1000, None, None)])
        self.assertEqual(self.rows(db, "select tok_in, tok_out, tok_reason, tok_cache_read from session"),
                         [(150, 15, 12, 1900)])
        self.assertIn("1 prompts taken from history.jsonl, 2 of its lines already in a log", printed)
        self.assertNotIn("fix the login", printed)

    def test_a_subagent_and_who_started_a_conversation(self):
        for cid in ("main", "sub", "subsub", "client", "script"):
            log(self.home, cid, [user(0, T, "do the thing in " + cid), reply(1, T + 1000)])
        put(self.home, f"{CLI}/history.jsonl", lines([
            typed(T - 5000, "/login"), typed(T, "do the thing in main", "main"), typed(T + 50000, "/usage", "main")]))
        log(self.home, "later", [user(0, T + 80000, "do the thing later")])
        # agy holds its summaries database open and unflushed while it runs
        live = database(self.home, f"{CLI}/conversation_summaries.db",
                        "PRAGMA journal_mode=wal; PRAGMA wal_autocheckpoint=0;" + SUMMARIES, summary("main", "Main"),
                        summary("sub", agent="researcher", parent="main"), summary("subsub"),
                        ("INSERT INTO conversation_parents VALUES(?,?)", ("subsub", "sub")))
        # written when an Agent Client Protocol client opens a session (measured on agy 1.5.25); the server is
        # documented at https://antigravity.google/docs/cli/reference.md
        put(self.home, f"{CLI}/log/acp-front-20260903_100000-411.log",
            "I0903 10:00:00.639045      11 router.go:947] front: session client served by worker 1\n")
        db, _ = self.read("antigravity")
        live.close()
        self.assertEqual(self.rows(db, "select id, parent_id, root_id, origin, agent, n_user from session "
                                       "order by id"), [
            ("client", None, "client", "dispatched", None, 1),   # named in the client log
            ("later", None, "later", "unknown", None, 1),        # after the last line of history: cannot be told
            ("main", None, "main", "typed", None, 2),            # has lines in history
            ("script", None, "script", "dispatched", None, 1),   # history spans it and has nothing of it
            ("sub", "main", "main", "subagent", "researcher", 1),
            ("subsub", "sub", "main", "subagent", None, 1)])
        self.assertEqual(self.rows(db, "select session_id, kind, text from prompt order by session_id, ts"), [
            (None, "command", "/login"), ("client", "agent", "do the thing in client"),
            ("later", "typed", "do the thing later"), ("main", "typed", "do the thing in main"),
            ("main", "command", "/usage"), ("script", "agent", "do the thing in script"),
            ("sub", "agent", "do the thing in sub"), ("subsub", "agent", "do the thing in subsub")])

    def test_both_app_folders_and_what_cannot_be_read(self):
        # the desktop app's folder: no summaries database, no input history
        log(self.home, "a1", [user(0, T, "hello"), reply(1, T + 1000)], folder=APP)
        # cache/conversation_metadata.json, measured on agy 1.5.25
        put(self.home, f"{APP}/cache/conversation_metadata.json", {"conversations": {"a1": {"summary": {
            "ID": "a1", "Title": "Greeting", "NumSteps": 2, "WorkspaceURIs": ["file:///work/my%20app"],
            "AppDataDir": "antigravity"}, "is_internal": False}}})
        # before 2.0 the app kept conversations as encrypted protobuf, which nothing here can read:
        # https://github.com/tony/agentgrep/blob/master/docs/backends/antigravity-ide.md
        put(self.home, f"{APP}/conversations/old.pb", os.urandom(64))
        # one conversation in both folders (the CLI imports the app's): the longer log is the one kept
        log(self.home, "both", [user(0, T, "one")], folder=APP)
        log(self.home, "both", [user(0, T, "one"), reply(1, T + 1000), user(2, T + 9000, "two")])
        # history is all that says where this one ran, and all that is left of another
        log(self.home, "c2", [user(0, T + 5000, "/review now")])
        put(self.home, f"{CLI}/history.jsonl", lines([
            typed(T - 9000, "an older prompt", "gone"), typed(T + 300, "one"),
            typed(T + 5000, "/review now", "c2", work="/work/lib")]))
        put(self.home, f"{CLI}/conversation_summaries.db", b"not a database, 32 bytes of nothing.")
        database(self.home, f"{CLI}/conversations/nolog.db", CONVERSATION,
                 ("INSERT INTO steps(idx, step_type, status) VALUES(?,?,?)", (0, 14, 3))).close()
        database(self.home, f"{CLI}/conversations/unused.db", CONVERSATION).close()

        db, printed = self.read("antigravity")
        self.assertEqual(self.rows(db, "select id, origin, dir, title, n_user, src_file like ? from session "
                                       "order by id", "%/antigravity-cli/%"),
                         [("a1", "unknown", "/work/my app", "Greeting", 1, 0), ("both", "typed", None, None, 2, 1),
                          ("c2", "typed", "/work/lib", None, 1, 1)])
        self.assertEqual(self.rows(db, "select session_id, kind, text from prompt order by session_id, ts"), [
            ("a1", "typed", "hello"), ("both", "typed", "one"), ("both", "typed", "two"),
            ("c2", "command", "/review now"), ("gone", "typed", "an older prompt")])
        self.assertIn("logs repeating a conversation 1,", printed)
        self.assertIn("summary databases that failed to read 1,", printed)
        self.assertIn("not read: 1 encrypted .pb conversations, 2 conversations with a database but no transcript "
                      "log (1 of them without a step)", printed)
        self.assertEqual(sorted(os.listdir(os.path.join(self.home, CLI, "conversations"))), ["nolog.db", "unused.db"])

    def test_a_fork_is_not_counted_twice(self):
        # /fork "copies the conversation history" into a new conversation:
        # https://antigravity.google/docs/cli/conversations.md
        shared = [user(0, T, "plan the change"), reply(1, T + 1000), user(2, T + 5000, "go on"), reply(3, T + 6000)]
        log(self.home, "first", shared + [user(4, T + 20000, "back in the original")])
        log(self.home, "fork", shared + [user(4, T + 30000, "try it the other way"), reply(5, T + 31000)])
        db, printed = self.read("antigravity")
        self.assertEqual(self.rows(db, "select id, t_start, n_user, n_assistant, tok_in from session order by id"),
                         [("first", T, 3, 2, 200), ("fork", T + 30000, 1, 1, 100)])
        self.assertEqual(self.rows(db, "select count(*), sum(tok_out) from response"), [(3, 60)])
        self.assertIn("steps a fork copied 4,", printed)

    def test_only_the_condensed_log_and_a_canceled_turn(self):
        # canceled and interrupted steps are logged since agy 1.5.22 (changelog, as above)
        log(self.home, "c3", name="transcript.jsonl", steps=[
            dict(user(0, T, "x" * 40), truncated_fields=["content"]),
            reply(1, T + 1000, calls=[("search_web", {"query": "sqlite wal", "domain": "sqlite.org"})]),
            result(2, T + 2000, "", status="CANCELED", took=None),
            reply(3, T + 3000, status="INTERRUPTED", tokens=(10, None, None)),
            user(4, T + 9000, "again"),
            reply(5, T + 9000, calls=[("ask_question", {"questions": [{"question": "Which one?", "options": []}]}),
                                      ("mcp_tool", {"ServerName": "db"})]),
        ])
        db, printed = self.read("antigravity")
        self.assertEqual(self.rows(db, "select n_user, n_assistant, n_tool, n_tool_err, n_abort, tok_out from session"),
                         [(2, 3, 3, 0, 1, 40)])
        self.assertEqual(self.rows(db, "select tool, ok, arg, ts, dur_ms from tool_call order by rowid"),
                         [("search_web", None, "sqlite wal", T + 2000, None),
                          ("ask_question", None, "Which one?", T + 9000, None),     # no result: the reply's time
                          ("mcp_tool", None, '{"ServerName": "db"}', T + 9000, None)])
        self.assertEqual(self.rows(db, "select tok_in, tok_out, tok_cache_read from response where ts=?", T + 3000),
                         [(10, None, None)])
        self.assertIn("tool calls without a result (ok unknown): 2", printed)

    def test_damaged_files(self):
        good = [user(0, T, "hi"), reply(1, T + 1000, calls=[("run_command", {"CommandLine": "sleep 9"})]),
                result(2, T + 1000, "Tool is running", status="RUNNING", took=None)]
        put(self.home, f"{CLI}/brain/d1/.system_generated/logs/transcript_full.jsonl",
            lines(good) + '{"step_index": 3, "type": "PLANNER_RESP\n[1, 2]\n\xff\xfe\n'
            + lines([result(2, T + 1000, "Command exited with code 0.", took=4000),   # the same step, finished
                     dict(user(4, T, "no time"), created_at="yesterday"),
                     result(5, T + 5000, "OK"),                                          # no call left to answer
                     {"step_index": 6, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE",
                      "created_at": utc(T + 6000)}]))
        put(self.home, f"{CLI}/conversations/d1.db", b"SQLite format 3\x00" + b"\x07" * 200)
        os.makedirs(os.path.join(self.home, CLI, "brain/d2/.system_generated/logs/transcript_full.jsonl"))
        put(self.home, f"{CLI}/brain/d3/.system_generated/logs/transcript_full.jsonl", "")
        put(self.home, f"{CLI}/history.jsonl", "{broken\n")
        db, printed = self.read("antigravity")
        self.assertEqual(self.rows(db, "select id, n_user, n_assistant, n_tool, tok_out, tok_reason from session"),
                         [("d1", 1, 1, 1, 20, None)])
        self.assertEqual(self.rows(db, "select tool, ok, dur_ms from tool_call"), [("run_command", 1, 4000)])
        self.assertIn("left out: unparseable lines 3, logs without a dated step 1, logs without a prompt, reply or "
                      "tool call 0, logs that failed to read 1 (IsADirectoryError), steps without a time 1, tool "
                      "results without a call 1, steps of another kind 1, steps a fork copied 0, logs repeating a "
                      "conversation 0, unparseable history lines 1, summary databases that failed to read 0, "
                      "conversation databases that failed to read 1", printed)

    def test_no_antigravity_on_this_machine(self):
        db, printed = self.read("antigravity")
        self.assertIsNone(db)
        self.assertIn("Antigravity: skipped, no transcript logs in", printed)

    def test_only_encrypted_conversations(self):
        put(self.home, f"{APP}/conversations/old.pb", os.urandom(64))
        put(self.home, f"{APP}/brain/old/task.md", "# Task")
        db, printed = self.read("antigravity")
        self.assertIsNone(db)
        self.assertIn("Antigravity: skipped, no transcript logs in", printed)
        self.assertIn("1 encrypted .pb conversations cannot be read", printed)
