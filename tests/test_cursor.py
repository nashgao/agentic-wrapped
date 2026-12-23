"""Cursor (Grok Build): the editor's state.vscdb, the command-line agent's chat stores, the transcript files and
the new store's session folders.

Cursor is closed source, so every sample here follows somebody's description of a real install, named in a
comment beside it. The reader has not been run on real sessions: a passing test says it agrees with those
descriptions, not that they are right.

  doubleagent    https://github.com/seanthegeek/doubleagent/blob/main/research/cursor.md
  cursaves       https://github.com/Callum-Ward/cursaves/blob/main/docs/how-cursor-stores-chats.md
  specstory      https://github.com/specstoryai/getspecstory/blob/dev/specstory-cli/pkg/providers/cursoride/
                 (CURSORIDE-FORMAT.md, types.go, database.go)
  codeburn       https://github.com/getagentseal/codeburn/blob/main/docs/providers/cursor.md and, under src/providers/,
                 cursor.ts, cursor-agent.ts, agent-host-session.ts
  harnessnotes   https://harnessnotes.com/session-transcripts/format?harness=cursor-agent
  orca 59225     https://github.com/stablyai/orca/issues/59225
"""
import hashlib
import json
import os
import sqlite3
import time

from tests import ReaderCase, lines, ms, put

T = ms("2026-10-01 10:00:00")
WORK = "/work/app"
APP = "Library/Application Support/Cursor"
CHAT = "11111111-1111-4111-8111-111111111111"
TAG = "Thursday, Oct 1, 2026, 6:00 AM (UTC-4)"  # T, as a prompt's <timestamp> tag says it


def iso(t):
    """Unix ms -> the ISO 8601 form a bubble's createdAt has."""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t // 1000)) + ".%03dZ" % (t % 1000)


def kv(home, base, rows, items=(), heads=None, name="User/globalStorage/state.vscdb"):
    """A state.vscdb: the two key-value tables, values JSON text in a BLOB column
    (https://github.com/Callum-Ward/cursaves/blob/main/docs/how-cursor-stores-chats.md, "SQLite Details") and, when
    rows for it are given, the composerHeaders table
    (https://github.com/seanthegeek/doubleagent/blob/main/research/cursor.md, "Record schema")."""
    path = os.path.join(home, base, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB);"
                     "CREATE TABLE cursorDiskKV (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB);")
    text = lambda v: v if isinstance(v, (str, bytes)) else json.dumps(v)
    db.executemany("INSERT INTO cursorDiskKV VALUES(?,?)", [(k, text(v)) for k, v in rows])
    db.executemany("INSERT INTO ItemTable VALUES(?,?)", [(k, text(v)) for k, v in items])
    if heads is not None:
        db.execute("CREATE TABLE composerHeaders (composerId TEXT PRIMARY KEY, workspaceId TEXT, createdAt INTEGER, "
                   "lastUpdatedAt INTEGER, isArchived INTEGER, isSubagent INTEGER, recency INTEGER, "
                   "checkpointAt INTEGER, subagentTypeName TEXT, value TEXT)")
        db.executemany("INSERT INTO composerHeaders (composerId, workspaceId, isSubagent, subagentTypeName, value) "
                       "VALUES(?,?,?,?,?)", [(c, w, s, n, json.dumps(v)) for c, w, s, n, v in heads])
    db.commit()
    db.close()
    return path


def composer(cid, heads=(), **more):
    """composerData:<id> (https://github.com/seanthegeek/doubleagent/blob/main/research/cursor.md, "composerData")."""
    return ("composerData:" + cid, {
        "_v": 18, "composerId": cid, "status": "completed", "createdAt": T - 60000, "lastUpdatedAt": T + 300000,
        "conversationMap": {}, "usageData": {}, "fullConversationHeadersOnly": list(heads), **more})


def bubble(cid, bid, **value):
    zero = {"inputTokens": 0, "outputTokens": 0}  # what every bubble has for tokens (codeburn, "Quirks")
    return ("bubbleId:%s:%s" % (cid, bid), {"bubbleId": bid, "tokenCount": zero, **value})


def typed(cid, bid, t, text, model="grok-4.6", **more):
    """A user bubble a person submitted: it has modelInfo and agentMode (doubleagent, "User bubbles")."""
    return bubble(cid, bid, type=1, text=text, richText="{}", createdAt=iso(t), requestId="rq-" + bid,
                  modelInfo={"modelName": model}, agentMode=1, unifiedMode=2, **more)


def vint(n):
    out = bytearray()
    while True:
        out.append(n & 0x7F | (0x80 if n > 0x7F else 0))
        n >>= 7
        if not n:
            return bytes(out)


def pb(*fields):
    """(field number, value) pairs -> a protocol buffer message: an int is a varint, the rest length-delimited."""
    out = b""
    for number, v in fields:
        if isinstance(v, int):
            out += vint(number << 3) + vint(v)
        else:
            v = v.encode() if isinstance(v, str) else v
            out += vint(number << 3 | 2) + vint(len(v)) + v
    return out


class Store:
    """A chat's store.db: tables blobs(id, data) and meta(key, value), the one meta row hex-encoded JSON, a blob's
    id the sha256 of its bytes (https://harnessnotes.com/session-transcripts/format?harness=cursor-agent, "Files"
    and "meta / '0'"; https://github.com/seanthegeek/doubleagent/blob/main/research/cursor.md, "CLI chat store")."""

    def __init__(self):
        self.blobs = {}

    def add(self, data):
        """-> the 32-byte hash other blobs name this one by."""
        data = json.dumps(data).encode() if isinstance(data, dict) else data
        self.blobs[hashlib.sha256(data).hexdigest()] = data
        return hashlib.sha256(data).digest()

    def write(self, home, folder, root=None, **meta):
        path = os.path.join(home, folder, "store.db")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if root is not None:
            meta["latestRootBlobId"] = root.hex()
        meta = {"agentId": os.path.basename(folder), "name": "New Agent", "mode": "default", **meta}
        db = sqlite3.connect(path)
        db.executescript("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB);"
                         "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT); PRAGMA user_version=1;")
        db.executemany("INSERT INTO blobs VALUES(?,?)", list(self.blobs.items()))
        db.execute("INSERT INTO meta VALUES('0', ?)", (json.dumps(meta).encode().hex(),))
        db.commit()
        db.close()
        return path


def wrapped(text, tag=None):
    """A typed prompt as it is sent to the model: a <timestamp> tag and the <user_query> wrapper (doubleagent,
    "Agent transcript JSONL"; the tag's form also in PROMPT_TIMESTAMP of
    https://github.com/getagentseal/codeburn/blob/main/src/providers/cursor-agent.ts)."""
    return ("<timestamp>%s</timestamp>\n" % tag if tag else "") + "<user_query>%s</user_query>" % text


def said(text, request=None, tag=None):
    """The JSON message of a prompt in a chat store (harnessnotes, "prompt message JSON / role=user")."""
    options = {"providerOptions": {"cursor": {"requestId": request}}} if request else {}
    return {"role": "user", "content": [{"type": "text", "text": wrapped(text, tag)}], **options}


def answer(*parts):
    """The JSON message of a reply (harnessnotes, "prompt message JSON / role=assistant"); a str is a text part."""
    return {"role": "assistant", "id": "1",
            "content": [{"type": "text", "text": p} if isinstance(p, str) else p for p in parts]}


def chat_folder(chat=CHAT, cwd=WORK):
    return ".cursor/chats/%s/%s" % (hashlib.md5(cwd.encode()).hexdigest(), chat)


def small_chat(home, chat, t, text, history=None, folder=None, **meta):
    """A chat with one prompt and one reply and no protocol buffer times."""
    folder = folder or chat_folder(chat)
    st = Store()
    root = st.add(pb((1, st.add({"role": "system", "content": "You are a coding agent."})),
                     (1, st.add(said(text))), (1, st.add(answer("Done."))), (26, t)))
    st.write(home, folder, root, createdAt=t, **meta)
    put(home, folder + "/meta.json", {"schemaVersion": 1, "createdAtMs": t, "updatedAtMs": t + 1000,
                                      "hasConversation": True, "cwd": WORK})
    if history:
        put(home, folder + "/prompt_history.json", history)


def line(role, *parts):
    """A transcript line (doubleagent, "Agent transcript JSONL"; harnessnotes, "jsonl / role=user")."""
    return {"role": role, "message": {"content": [{"type": "text", "text": p} if isinstance(p, str) else p
                                                   for p in parts]}}


def use(name, **args):
    return {"type": "tool_use", "name": name, "input": args}


def transcript(sid, parent=None, root=".cursor"):
    where = "%s/subagents/%s.jsonl" % (parent, sid) if parent else "%s/%s.jsonl" % (sid, sid)
    return "%s/projects/work-app/agent-transcripts/%s" % (root, where)


def files(home):
    """Every file in Cursor's folders, with its size."""
    return sorted((os.path.join(d, f), os.path.getsize(os.path.join(d, f))) for top in (APP, ".cursor", ".grok")
                  for d, _, fs in os.walk(os.path.join(home, top)) for f in fs)


class Editor(ReaderCase):
    def test_a_conversation_with_a_tool_call_that_worked_two_that_did_not_and_an_injected_prompt(self):
        # The 3.24/3.25 layout: the header list inline, one row per bubble, an assistant turn split into
        # <uuid>/s:<n> rows for text and reasoning and <uuid>/t:call-..<LF>fc_.. rows for tool calls (doubleagent,
        # "Record schema", "User bubbles", "Assistant sub-bubbles", "Tool bubbles", "Fixtures").
        tool = lambda n: "a1/t:call-t%d-%d\nfc_t%d_%d" % (n, n, n, n)
        order = ["u1", "a1/s:0", tool(1), "a1/s:2", tool(2), "i1", tool(3), "a1/s:10", "u2", tool(4)]

        def command(n, t, line, result, former="completed", **additional):
            data = {"name": "run_terminal_command_v2", "params": json.dumps({"command": line}), "rawArgs": "",
                    "result": result, "tool": 15, "status": former, "toolCallId": "tc%d" % n,
                    "additionalData": additional}
            return bubble("c1", tool(n), type=2, capabilityType=15, createdAt=iso(t), toolFormerData=data)

        failed = command(2, T + 3900, "make test", json.dumps({"output": "2 failed"}),
                         status="error", startedAtMs=T + 4000)
        failed[1]["completedAtMs"] = T + 4480
        kv(self.home, APP, [
            composer("c1", [{"bubbleId": b, "type": 1 if b[0] in "ui" else 2} for b in order], name="Add subtract",
                     modelConfig={"modelName": "grok-4.7", "maxMode": False, "selectedModels": [{
                         "modelId": "grok-4.7", "parameters": [{"id": "effort", "value": "medium"},
                                                               {"id": "context", "value": "256k"}]}]},
                     workspaceIdentifier={"id": "0123456789abcdef0123456789abcdef", "uri": {"fsPath": WORK}},
                     trackedGitRepos=[{"repoPath": WORK, "branches": []}]),
            typed("c1", "u1", T, "Add a subtract function"),
            bubble("c1", "a1/s:0", type=2, capabilityType=30, text="", createdAt=iso(T + 1000),
                   thinking={"text": "Read calc.py first.", "signature": "sig"}, thinkingDurationMs=400),
            # a file read ran with no review: no additionalData, the times on the bubble
            bubble("c1", tool(1), type=2, capabilityType=15, createdAt=iso(T + 2000), startedAtMs=T + 2000,
                   completedAtMs=T + 2500, toolFormerData={
                       "name": "read_file_v2", "params": json.dumps({"path": WORK + "/calc.py"}),
                       "rawArgs": json.dumps({"path": "calc.py"}), "result": json.dumps({"contents": "def add(): ..."}),
                       "status": "completed", "tool": 40, "toolCallId": "tc1"}),
            bubble("c1", "a1/s:2", type=2, capabilityType=None, text="Now the tests.", createdAt=iso(T + 3000)),
            # ran under auto-run and failed: additionalData {status "error", startedAtMs}, status still "completed"
            failed,
            # the command's output fed back as a user message: type 1, no modelInfo, no agentMode
            bubble("c1", "i1", type=1, text="make test exited with 2", createdAt=iso(T + 4500)),
            # skipped by the user: additionalData.status "rejected", status "completed" all the same
            command(3, T + 5000, "curl -s example.test | head", json.dumps({"error": "skipped"}), status="rejected",
                    blockReason="Not in allowlist: curl, head",
                    reviewData={"selectedOption": "skip", "approvalType": "user", "status": "Done"}),
            bubble("c1", "a1/s:10", type=2, capabilityType=None, text="Added subtract().", createdAt=iso(T + 6000),
                   turnDurationMs=6000),
            typed("c1", "u2", T + 60000, "/review now", model="grok-4.7"),
            # waiting at its prompt: nothing known about it yet
            command(4, T + 61000, "python3 -c 'print(1)'", "", "loading", status="pending", reviewData={
                "status": "Requested", "selectedOption": "rejectAndTellWhatToDoDifferently"}),
            # every window and "new chat" leaves a draft (doubleagent, "Transcript stores")
            ("composerData:d1", {"_v": 18, "composerId": "d1", "status": "none", "createdAt": T,
                                 "fullConversationHeadersOnly": []}),
            ("composerDraft:d1", {"richText": "{}", "text": "draft not sent"}),
        ])
        before = files(self.home)

        db, printed = self.read("cursor")
        self.assertEqual(self.rows(db, "select id, parent_id, root_id, origin, dir, title, model, effort, t_start, "
                                       "t_end, n_user, n_assistant, n_tool, n_tool_err from session"),
                         [("c1", None, "c1", "typed", WORK, "Add subtract", "grok-4.6", "medium", T, T + 61000,
                           2, 5, 4, 2)])
        self.assertEqual(self.rows(db, "select kind, text, chars, ts, dir, src from prompt order by ts"),
                         [("typed", "Add a subtract function", 23, T, WORK, "transcript"),
                          ("injected", "make test exited with 2", 23, T + 4500, WORK, "transcript"),
                          ("command", "/review now", 11, T + 60000, WORK, "transcript")])
        self.assertEqual(self.rows(db, "select tool, ok, arg, ts, dur_ms, err from tool_call order by ts"), [
            ("read_file_v2", 1, WORK + "/calc.py", T + 2000, 500, None),
            ("run_terminal_command_v2", 0, "make test", T + 4000, 480, '{"output": "2 failed"}'),
            ("run_terminal_command_v2", 0, "curl -s example.test | head", T + 5000, None, '{"error": "skipped"}'),
            ("run_terminal_command_v2", None, "python3 -c 'print(1)'", T + 61000, None, None)])
        # A reply runs from its first text or reasoning through its tool calls; one that is only a tool call starts
        # with it. Its model is the one the prompt before it was sent to.
        self.assertEqual(self.rows(db, "select ts, model, provider, dur_ms, stop from response order by ts"),
                         [(T + 1000, "grok-4.6", None, None, None), (T + 3000, "grok-4.6", None, None, None),
                          (T + 5000, "grok-4.6", None, None, None), (T + 6000, "grok-4.6", None, None, None),
                          (T + 61000, "grok-4.7", None, None, None)])
        # tokenCount is {0, 0} and usageData {}: unknown, not zero
        self.assertEqual(self.rows(db, "select distinct tok_in, tok_out, tok_reason, tok_cache_read, tok_cache_write, "
                                       "cost_usd from response"), [(None,) * 6])
        self.assertEqual(self.rows(db, "select tok_in, tok_out, cost_usd from session"), [(None, None, None)])
        self.assertIn("never used 1", printed)
        self.assertNotIn("subtract", printed)
        self.assertEqual(files(self.home), before)  # no file made beside the database, and it is unchanged

    def test_header_pages_older_bubbles_and_the_places_a_folder_comes_from(self):
        # Linux, and the 3.26.13 layout: fullConversationHeadersOnly [] and the list in composerConvHeaders pages
        # (doubleagent, "composerConvHeaders and the header list"; specstory's database.go dates it 3.27.14).
        # Only the header entries carry a time here, as in doubleagent's fixture for "c2".
        head = lambda b, typ, t: {"bubbleId": b, "type": typ, "createdAt": iso(t), "grouping": {"isRenderable": True}}
        base = ".config/Cursor"
        kv(self.home, base, [
            composer("c2", workspaceIdentifier={"id": "ws1"}),
            ("composerConvHeaders:c2:000000", [head("u3", 1, T), head("a3/s:0", 2, T + 2000)]),
            ("composerConvHeaders:c2:000001", [head("a3/s:1", 2, T + 4000)]),
            bubble("c2", "u3", type=1, text="What does the README say?", modelInfo={"modelName": "default"}, agentMode=1),
            bubble("c2", "a3/s:0", type=2, capabilityType=30, text="", thinking={"text": "Look."}),
            bubble("c2", "a3/s:1", type=2, text="It describes calc.py."),
            # A conversation Cursor 2.x wrote (February 2026, _v 13): plain bubble ids and a header list without times
            # (cursaves, "Conversation Data Structure"), the time and the model on the assistant bubble (TimingInfo
            # and ModelInfo in
            # https://github.com/specstoryai/getspecstory/blob/dev/specstory-cli/pkg/providers/cursoride/types.go)
            # and none on the user bubble ("User bubbles (type=1) carry no modelInfo",
            # https://github.com/getagentseal/codeburn/blob/main/src/providers/cursor.ts).
            composer("c3", [{"bubbleId": "b1", "type": 1}, {"bubbleId": "b2", "type": 2, "serverBubbleId": "x"}],
                     _v=13, name="Old one", createdAt=T - 9000000),
            bubble("c3", "b1", type=1, text="rename foo", richText="{}"),
            bubble("c3", "b2", type=2, text="Renamed.", modelInfo={"modelName": "composer-1"}, timingInfo={
                "clientStartTime": T + 7000.5, "clientRpcSendTime": T + 7001.0, "clientEndTime": T + 9000.25}),
            composer("c4"), typed("c4", "u", T + 10000, "four"),
            composer("c5"), typed("c5", "u", T + 20000, "five"),
            composer("c6", trackedGitRepos=[{"repoPath": "/work/repo", "branches": []}]),
            typed("c6", "u", T + 30000, "six"),
        ], items=[
            # Cursor 3.0 on: one list for every folder (cursaves, "Cursor 3.0 Migration")
            ("composer.composerHeaders", {"allComposers": [{"composerId": "c5", "name": "five", "workspaceIdentifier": {
                "id": "x", "uri": {"fsPath": "/work/five", "scheme": "file", "external": "file:///work/five"}}}]}),
        ], heads=[("c4", "ws1", 0, None, {"type": "head", "composerId": "c4"})])
        # cursaves, "Workspace Identification": {"folder": "file:///..."}; a folder on another machine is no local path
        storage = base + "/User/workspaceStorage/"
        put(self.home, storage + "ws1/workspace.json", {"folder": "file:///work/my%20app"})
        put(self.home, storage + "ws2/workspace.json", {"folder": "file:///work/old"})
        put(self.home, storage + "ws3/workspace.json", {"folder": "vscode-remote://ssh-remote%2Bhost/srv/x"})
        # Cursor 2.x: each folder's own database lists its conversations (cursaves, "Workspace DB")
        kv(self.home, base, [], name="User/workspaceStorage/ws2/state.vscdb", items=[("composer.composerData", {
            "allComposers": [{"composerId": "c3", "name": "Old one", "createdAt": T - 9000000, "unifiedMode": "agent"}],
            "selectedComposerIds": ["c3"]})])

        db, printed = self.read("cursor")
        self.assertEqual(self.rows(db, "select id, dir, model from session order by id"),
                         [("c2", "/work/my app", "default"), ("c3", "/work/old", "composer-1"),
                          ("c4", "/work/my app", "grok-4.6"), ("c5", "/work/five", "grok-4.6"),
                          ("c6", "/work/repo", "grok-4.6")])
        self.assertEqual(self.rows(db, "select session_id, kind, text, ts from prompt where session_id < 'c4' order by 1"),
                         [("c2", "typed", "What does the README say?", T),
                          # no time of its own: the reply's. No submission marks anywhere in the conversation: typed.
                          ("c3", "typed", "rename foo", T + 7000)])
        self.assertEqual(self.rows(db, "select session_id, ts, model from response order by 1"),
                         [("c2", T + 2000, "default"), ("c3", T + 7000, "composer-1")])
        self.assertIn("times: 1 records", printed)

    def test_subagent_conversations_are_linked_to_the_one_that_started_them(self):
        call = "call-9-0\nfc_9_0"
        kv(self.home, APP, [
            # the parent lists them (a key doubleagent saw in "composerData"; it saw no values)
            composer("p1", subagentComposerIds=["s1"]), typed("p1", "up", T, "look into auth"),
            bubble("p1", "a/t:" + call, type=2, capabilityType=15, createdAt=iso(T + 1000), toolFormerData={
                "name": "task_v2", "params": json.dumps({"subagent_type": "explore", "description": "auth flow"}),
                "status": "completed", "toolCallId": call}),
            composer("s1", subagentComposerIds=["s2"]), typed("s1", "u", T + 2000, "Explore the authentication flow"),
            composer("s2"), typed("s2", "u", T + 3000, "List the token files"),
            # "task-" and the id of the tool call that started it (cursaves, "Subagent conversations"; codeburn's
            # cursor.ts, parseComposerIdFromKey: the id keeps the tool call id's line feed)
            composer("task-" + call), typed("task-" + call, "u", T + 4000, "Map the login code"),
            # subagentInfo.parentRequestId: the request that started it (codeburn's cursor.ts, COMPOSER_META_QUERY)
            composer("s3", subagentInfo={"parentRequestId": "rq-up"}), typed("s3", "u", T + 5000, "Check the tests"),
            composer("s4"), typed("s4", "u", T + 6000, "Summarise"),
        ], heads=[("s4", "empty-window", 1, "explore", {"type": "head", "composerId": "s4"})])
        db, printed = self.read("cursor")
        self.assertEqual(self.rows(db, "select id, parent_id, root_id, origin, agent from session order by t_start"),
                         [("p1", None, "p1", "typed", None), ("s1", "p1", "p1", "subagent", None),
                          ("s2", "s1", "p1", "subagent", None), ("task-" + call, "p1", "p1", "subagent", None),
                          ("s3", "p1", "p1", "subagent", None), ("s4", None, "s4", "subagent", "explore")])
        self.assertEqual(self.rows(db, "select kind, count(*) from prompt group by 1"), [("agent", 5), ("typed", 1)])
        self.assertEqual(self.rows(db, "select tool, arg from tool_call"), [("task_v2", "explore: auth flow")])
        self.assertIn("1 prompts typed", printed)

    def test_what_cannot_be_read_is_left_out_and_counted(self):
        kv(self.home, APP, [
            composer("ok"), typed("ok", "u", T, "one"),
            ("bubbleId:ok:broken", '{"type": 2, "text": "cut o'),
            bubble("ok", "odd", type=7, text="?"),
            # a token count that is not zero stays unread: nothing says what it counts
            bubble("ok", "a", type=2, text="Done.", createdAt=iso(T + 1000),
                   tokenCount={"inputTokens": 1200, "outputTokens": 30}),
            # before bubble rows the messages sat inside composerData (specstory's CURSORIDE-FORMAT.md, 3.4;
            # cursaves, "How to identify the storage format"), with no documented time on them
            ("composerData:old", {"_v": 1, "composerId": "old", "createdAt": T,
                                  "conversation": [{"type": 1, "text": "hello"}]}),
            ("composerData:bad", '{"composerId": "bad", '),
            composer("new", _v=19), typed("new", "u", T + 5000, "two"),
            # no time on the bubble, in the header list or on the conversation: nothing to date it by
            ("composerData:when", {"_v": 18, "composerId": "when",
                                   "fullConversationHeadersOnly": [{"bubbleId": "u", "type": 1}]}),
            bubble("when", "u", type=1, text="three", modelInfo={"modelName": "default"}, agentMode=1),
        ])
        db, printed = self.read("cursor")
        self.assertEqual(self.rows(db, "select id from session order by id"), [("new",), ("ok",)])
        self.assertEqual(self.rows(db, "select tok_in, tok_out from response"), [(None, None)])
        for said_so in ("kept inside their composerData row 1", "unparseable rows and lines 1",
                        "bubbles of an unknown type 1", "sessions with no recorded time 1",
                        "failed to read (JSONDecodeError) 1", "newer than _v 18, read as that one 1",
                        "bubbles with a token count, not read 1"):
            self.assertIn(said_so, printed)

    def test_the_database_while_the_app_has_it_open(self):
        path = kv(self.home, APP, [composer("c1")])
        app = sqlite3.connect(path)  # the running app keeps its newest rows in the write-ahead log
        try:
            app.execute("PRAGMA journal_mode=WAL")
            app.execute("PRAGMA wal_autocheckpoint=0")
            key, value = typed("c1", "u", T, "still here")
            app.execute("INSERT INTO cursorDiskKV VALUES(?,?)", (key, json.dumps(value)))
            app.commit()
            db, _ = self.read("cursor")
            self.assertEqual(self.rows(db, "select text from prompt"), [("still here",)])
            self.assertEqual(app.execute("select count(*) from cursorDiskKV").fetchone(), (2,))
        finally:
            app.close()


class CommandLine(ReaderCase):
    def chat(self):
        """One chat as cursor-agent 2026.10 keeps it: the JSON messages sent to the model, and protocol buffer
        records of the turns. Field numbers (agent.v1.*, read out of the build) from
        https://harnessnotes.com/session-transcripts/format?harness=cursor-agent; the same numbers are read from the
        app's own store by https://github.com/getagentseal/codeburn/blob/main/src/providers/agent-host-session.ts."""
        st = Store()
        call = lambda cid, name, **args: {"type": "tool-call", "toolCallId": cid, "toolName": name, "args": args}

        def result(cid, name, text, **high):  # harnessnotes, "prompt message JSON / role=tool"
            part = {"type": "tool-result", "toolCallId": cid, "toolName": name, "result": text,
                    "experimental_content": [{"type": "text", "text": text}]}
            return {"role": "tool", "id": cid, "content": [part],
                    "providerOptions": {"cursor": {"highLevelToolCallResult": high}}}

        reasoning = {"type": "reasoning", "text": "Read it first.", "signature": "sig",
                     "providerOptions": {"cursor": {"modelName": "grok-4.7"}}}
        ids = [st.add(m) for m in (
            {"role": "system", "content": "You are a coding agent."},
            {"role": "user", "content": "<user_info>OS: test</user_info>",
             "providerOptions": {"cursor": {"requestContextCompleteness": {"env": True}}}},
            said("fix the login test", "rq1", TAG),
            answer(reasoning, "Reading.", call("tool_1", "Read", path="a.py"),
                   call("tool_2", "Shell", command="make test", description="Run the tests")),
            result("tool_1", "Read", "1|x = 1", output={"success": {"path": "a.py", "totalLines": 1}}, isError=False),
            # skipped at the permission prompt: output.rejected and isError true (doubleagent, "CLI chat store")
            result("tool_2", "Shell", "Rejected by user", isError=True, output={
                "rejected": {"command": "make test", "reason": "", "workingDirectory": WORK}, "isBackground": False}),
            said("run it anyway", "rq2", "Thursday, Oct 1, 2026, 6:01 AM (UTC-4)"),
            answer(call("tool_3", "Shell", command="make test")),
            result("tool_3", "Shell", "ok", isError=False, output={"success": {
                "command": "make test", "stdout": "ok", "executionTime": 1, "localExecutionTimeMs": 1200}}),
            said("Background task finished: make test", "rq3"),
            answer("All green."),
        )]
        # agent.v1.UserMessage: 1 text, 2 message id, 4 mode, 5 is_simulated_msg, 25 started_at_ms, 26 completed_at_ms
        user = lambda text, t, *more: st.add(pb((1, text), (2, "m-" + text[:3]), (4, 1), *more, (25, t), (26, t + 9000)))
        # agent.v1.ConversationStep: 1 assistant_message {1 text, 2 started, 3 completed}, or 2 tool_call
        # {<kind> {1 args, 2 result}, 57 tool_call_id, 59 started_at_ms, 60 completed_at_ms}
        read = pb((8, pb((1, pb((1, "a.py"))), (2, pb((1, pb((1, "a.py"))))))),
                  (57, "tool_1"), (59, T + 7000), (60, T + 7300))
        shell = pb((1, pb((1, pb((1, "make test"))), (2, pb((4, b""))))), (57, "tool_2"), (59, T + 8000))
        steps = [st.add(pb((1, pb((1, "Reading."), (2, T + 6000), (3, T + 6500))))),
                 st.add(pb((2, read))), st.add(pb((2, shell)))]
        # agent.v1.ConversationTurnStructure: 1 agent_conversation_turn {1 user_message, 2 steps, 3 request_id}
        turn = lambda who, request, *done: st.add(pb((1, pb((1, who), *[(2, s) for s in done], (3, request)))))
        turns = [turn(user("fix the login test", T + 5000), "rq1", *steps),
                 turn(user("run it anyway", T + 65000), "rq2"),
                 turn(user("Background task finished: make test", T + 80000, (5, 1)), "rq3")]
        return st, ids, turns

    def test_a_chat_store_with_its_tool_calls_its_subagents_and_a_superseded_root(self):
        st, ids, turns = self.chat()
        # an older root, never deleted: walking every blob would count its messages twice (harnessnotes, "Parsing pitfalls")
        st.add(pb(*[(1, i) for i in ids[:4]], (8, turns[0]), (26, T)))
        # Subagents kept inside the chat: root field 31 a map of id -> blob, 16 a map of id -> the record itself.
        # agent.v1.SubagentPersistedState: 1 conversation state, 2 created at, 5 model (harnessnotes)
        inner = lambda text: pb((1, pb((1, st.add(said(text))), (1, st.add(answer("Found them."))))),
                                (2, T + 10000), (5, "grok-4.7-mini"))
        helper = "33333333-3333-4333-8333-333333333333"
        root = st.add(pb(*[(1, i) for i in ids], *[(8, t) for t in turns], (10, 1), (26, T), (27, "UTC"),
                         (31, pb((1, helper), (2, st.add(inner("List the tests"))))),
                         (16, pb((1, "helper-2"), (2, inner("List the docs"))))))
        path = st.write(self.home, chat_folder(), root, name="Fix login", createdAt=T, lastUsedModel="grok-4.7")
        # doubleagent, "CLI session and trust files"; harnessnotes, "meta.json" and "prompt_history.json"
        put(self.home, chat_folder() + "/meta.json", {"schemaVersion": 1, "createdAtMs": T, "updatedAtMs": T + 90000,
                                                      "hasConversation": True, "title": "Fix login", "cwd": WORK})
        put(self.home, chat_folder() + "/prompt_history.json", ["run it anyway", "fix the login test"])
        # a subagent with a store of its own: meta.subagentInfo (harnessnotes, "meta / '0'")
        sub = "22222222-2222-4222-8222-222222222222"
        small_chat(self.home, sub, T + 9000, "Explore the auth flow", subagentInfo={
            "parentAgentId": CHAT, "rootParentAgentId": CHAT, "toolCallId": "tool_9", "typeName": "explore"})
        # a start that sent nothing leaves its meta.json alone (doubleagent, "CLI session and trust files")
        put(self.home, chat_folder("66666666-6666-4666-8666-666666666666") + "/meta.json",
            {"schemaVersion": 1, "createdAtMs": T, "updatedAtMs": T, "cwd": WORK, "hasConversation": False})
        # the copy of the chat the agent writes per project: the store already gave it
        put(self.home, transcript(CHAT), lines([
            line("user", wrapped("fix the login test", TAG)), line("assistant", "Reading."),
            {"type": "turn_ended", "status": "success"}]))

        db, printed = self.read("cursor")
        size, sub_path = os.path.getsize(path), path.replace(CHAT, sub)
        self.assertEqual(self.rows(db, "select id, parent_id, root_id, origin, dir, title, agent, model, t_start, t_end, "
                                       "n_user, n_assistant, n_tool, n_tool_err, bytes, src_file from session "
                                       "order by t_start, id"), [
            (CHAT, None, CHAT, "typed", WORK, "Fix login", None, "grok-4.7", T + 5000, T + 90000, 2, 3, 3, 1, size, path),
            (sub, CHAT, CHAT, "subagent", WORK, None, "explore", None, T + 9000, T + 10000, 1, 1, 0, 0,
             os.path.getsize(sub_path), sub_path),
            # kept inside the chat's store: the file's size is counted once, on the chat
            (CHAT + "/helper-2", CHAT, CHAT, "subagent", WORK, None, None, "grok-4.7-mini", T + 10000, T + 10000,
             1, 1, 0, 0, None, path),
            (helper, CHAT, CHAT, "subagent", WORK, None, None, "grok-4.7-mini", T + 10000, T + 10000,
             1, 1, 0, 0, None, path)])
        self.assertEqual(self.rows(db, "select kind, text, ts from prompt where session_id = ? order by ts", CHAT),
                         [("typed", "fix the login test", T + 5000),      # UserMessage.25, not the tag's 10:00
                          ("typed", "run it anyway", T + 65000),
                          ("injected", "Background task finished: make test", T + 80000)])  # UserMessage.5
        self.assertEqual(self.rows(db, "select session_id, kind, text, ts from prompt where session_id <> ? "
                                       "order by ts, session_id", CHAT),
                         [(sub, "agent", "Explore the auth flow", T + 9000),   # no time: its session's start
                          (CHAT + "/helper-2", "agent", "List the docs", T + 10000),
                          (helper, "agent", "List the tests", T + 10000)])
        self.assertEqual(self.rows(db, "select tool, ok, arg, ts, dur_ms, err from tool_call order by ts"),
                         [("Read", 1, "a.py", T + 7000, 300, None),
                          ("Shell", 0, "make test", T + 8000, None, "Rejected by user"),
                          # no step names it: dated by the prompt before it, lasting what its result says
                          ("Shell", 1, "make test", T + 65000, 1200, None)])
        # a reply has no time: it starts where the record before it ends
        self.assertEqual(self.rows(db, "select ts, model, tok_in, tok_out from response where session_id = ? "
                                       "order by ts", CHAT),
                         [(T + 5000, "grok-4.7", None, None), (T + 65000, None, None, None), (T + 80000, None, None, None)])
        self.assertIn("never used 1", printed)
        self.assertIn("transcript copies of sessions already read 1", printed)
        self.assertIn("times: 10 records", printed)

    def test_tag_times_a_compaction_a_missing_root_pointer_and_who_started_a_chat(self):
        # no turn records: the <timestamp> tag dates a prompt to the minute, in the zone it names
        st = Store()
        old = [st.add(said("first thing", tag="Wednesday, Sep 30, 2026, 11:30 PM (UTC+5:30)")), st.add(answer("Did it."))]
        summary = st.add({"role": "user", "content": [{"type": "text", "text": wrapped("Summary of earlier work")}],
                          "providerOptions": {"cursor": {"isSummary": True}}})
        # agent.v1.ConversationSummaryArchive: 1 the messages a compaction replaced, 4 the summary (harnessnotes)
        archive = st.add(pb(*[(1, i) for i in old], (2, "Summary of earlier work"), (3, 4), (4, summary)))
        root = st.add(pb((1, summary), (1, st.add(said("second thing", tag="Thursday, Oct 1, 2026, 12:05 AM (UTC)"))),
                         (13, archive), (26, T)))
        early = "44444444-4444-4444-8444-444444444444"
        st.write(self.home, chat_folder(early), root, createdAt=T - 86400000)
        # the day before the first chat with an input history: nothing says who started it. No cwd in its meta.json
        # either, as older builds wrote it: the folder's name is the md5 of a working directory another chat names.
        put(self.home, chat_folder(early) + "/meta.json",
            {"schemaVersion": 1, "createdAtMs": T - 86400000, "hasConversation": True})

        small_chat(self.home, CHAT, T, "typed in the terminal", history=["typed in the terminal"])
        # after it, and with no input history of its own: a -p run. Its meta row has no root pointer either
        # (harnessnotes, the 2026.12.02 supplement), so the newest blob with the shape of a root is the root.
        late = "55555555-5555-4555-8555-555555555555"
        small_chat(self.home, late, T + 200000, "You are a reviewer. Review this diff.")
        db = sqlite3.connect(os.path.join(self.home, chat_folder(late), "store.db"))
        db.execute("UPDATE meta SET value = ?", (json.dumps({"agentId": late, "createdAt": T + 200000}).encode().hex(),))
        db.commit()
        db.close()
        # a chat another program drove: acp-sessions/<id>/ (harnessnotes, "Files"), its meta.json without times
        acp = "77777777-7777-4777-8777-777777777777"
        small_chat(self.home, acp, T + 300000, "Refactor the parser.", folder=".cursor/acp-sessions/" + acp)
        put(self.home, ".cursor/acp-sessions/%s/meta.json" % acp, {"schemaVersion": 1, "cwd": WORK, "title": "Parser"})

        db, printed = self.read("cursor")
        day_before = ms("2026-09-30 18:00:00")
        self.assertEqual(self.rows(db, "select id, origin, dir, n_compact, t_start from session order by t_start"),
                         [(early, "unknown", WORK, 1, day_before), (CHAT, "typed", WORK, 0, T),
                          (late, "dispatched", WORK, 0, T + 200000), (acp, "dispatched", WORK, 0, T + 300000)])
        self.assertEqual(self.rows(db, "select session_id, kind, text, ts from prompt order by ts"),
                         [(early, "typed", "first thing", day_before),
                          (early, "typed", "second thing", ms("2026-10-01 00:05:00")),
                          (CHAT, "typed", "typed in the terminal", T),
                          (late, "agent", "You are a reviewer. Review this diff.", T + 200000),
                          (acp, "agent", "Refactor the parser.", T + 300000)])


class Transcripts(ReaderCase):
    def test_the_new_store_a_deleted_chat_and_every_copy_kept_once(self):
        t = ms("2026-12-03 14:15:00")
        # An editor conversation, the copy of it the agent writes per project (doubleagent, "Agent transcript JSONL"),
        # and the same conversation carried into the new store under its old id (codeburn, "Copied chats").
        kv(self.home, APP, [composer("c1", workspaceIdentifier={"id": "w", "uri": {"fsPath": WORK}}),
                            typed("c1", "u", T, "one")])
        copy = lines([line("user", wrapped("one", TAG)), {"type": "turn_ended", "status": "success"}])
        put(self.home, transcript("c1"), copy)
        put(self.home, transcript("s9", parent="c1"), copy)
        # The new store, as a user listed it from 2,040 real sessions: the folders, the keys of meta.json, and a
        # transcript of "the same shape" as the older ones (https://github.com/stablyai/orca/issues/59225).
        host = ".grok/agent-host-daemon"
        for sid in ("c1", "h1", "h2", "h3"):
            put(self.home, "%s/sessions/%s/meta.json" % (host, sid), {
                "schemaVersion": 1, "sessionId": sid, "origin": "host-native", "createdAtMs": t - 30000,
                "updatedAtMs": t + 600000, "isArchived": False, "latestRootBlobIdHex": "ab" * 32, "title": "Tests",
                "workspacePaths": [WORK]})
            put(self.home, "%s/sessions/%s/session.sqlite" % (host, sid), b"not opened by this reader")
        put(self.home, transcript("c1", root=host), copy)
        put(self.home, transcript("h1", root=host), lines([
            line("user", wrapped("run the tests", "Thursday, Dec 3, 2026, 9:15 AM (UTC-5)")),
            line("assistant", "Running it.", use("Shell", command="make test", description="Run the tests"),
                 use("CallDynamicTool", namespace="calendar", toolName="list_events", arguments={"query": "today"})),
            line("assistant", "Green."), {"type": "turn_ended", "status": "success"},
            # a turn the agent put in as a user message has no <user_query> wrapper
            line("user", "<system_notification>task done</system_notification>"),
            line("user", wrapped("again")), {"type": "turn_ended", "status": "aborted"}]))
        # a helper chat: who started it is in data.sqlite beside sessions/ (hostParent in
        # https://github.com/getagentseal/codeburn/blob/main/src/providers/agent-host-session.ts)
        put(self.home, transcript("h2", root=host), lines([line("user", wrapped("Explore the auth flow"))]))
        kv(self.home, host, [], name="data.sqlite", items=[
            ("agentHostDaemon:execConfig:h2", {"parent": {"parentSessionId": "h1", "parentToolCallId": "tool_1"}})])
        # A chat deleted from the editor: its transcript stays (doubleagent, "What survives a delete"), the folder is in
        # .workspace-trusted, and a subagent's transcript sits under subagents/ (harnessnotes, "Files").
        put(self.home, ".cursor/projects/work-app/.workspace-trusted",
            {"trustedAt": "2026-10-01T10:00:00.000Z", "workspacePath": WORK})
        put(self.home, transcript("gone"), lines([
            line("user", wrapped("deleted question", TAG)), line("assistant", "Answer kept only here."),
            {"type": "turn_ended", "status": "success"}]) + '{"role": "user", "mess')
        put(self.home, transcript("helper-1", parent="gone"), lines([
            line("user", wrapped("Find the config")), line("assistant", use("Glob", glob_pattern="*.toml"))]))
        # a chat whose store cannot be read falls back to its transcript
        broken = "88888888-8888-4888-8888-888888888888"
        put(self.home, chat_folder(broken) + "/store.db", b"this is not a database, it only has the name of one")
        put(self.home, chat_folder(broken) + "/meta.json", {
            "schemaVersion": 1, "createdAtMs": T + 50000, "cwd": WORK, "hasConversation": True, "title": "Broken"})
        put(self.home, transcript(broken), lines([line("user", wrapped("still readable"))]))
        put(self.home, ".cursor/projects/work-app/agent-transcripts/older.txt", "user:\nhello\n\nA:\nhi\n")
        before = files(self.home)

        db, printed = self.read("cursor")
        self.assertEqual(self.rows(db, "select id, parent_id, root_id, origin, dir, title, t_start, t_end, n_user, "
                                       "n_assistant, n_tool, n_abort from session order by t_start, id"),
                         [("c1", None, "c1", "typed", WORK, None, T, T, 1, 0, 0, 0),
                          ("gone", None, "gone", "unknown", WORK, None, T, T, 1, 1, 0, 0),
                          ("gone/helper-1", "gone", "gone", "subagent", WORK, None, T, T, 1, 1, 1, 0),
                          (broken, None, broken, "unknown", WORK, "Broken", T + 50000, T + 50000, 1, 0, 0, 0),
                          ("h2", "h1", "h1", "subagent", WORK, "Tests", t - 30000, t + 600000, 1, 0, 0, 0),
                          ("h1", None, "h1", "typed", WORK, "Tests", t, t + 600000, 2, 2, 2, 1)])
        self.assertEqual(self.rows(db, "select session_id, kind, text, ts from prompt order by ts, session_id, rowid"),
                         [("c1", "typed", "one", T), ("gone", "typed", "deleted question", T),
                          ("gone/helper-1", "agent", "Find the config", T),     # no tag: not before its parent began
                          (broken, "typed", "still readable", T + 50000),       # no tag: the chat's start in meta.json
                          ("h2", "agent", "Explore the auth flow", t - 30000),  # no tag: the session's start
                          ("h1", "typed", "run the tests", t),                  # the tag, to the minute
                          ("h1", "injected", "<system_notification>task done</system_notification>", t),
                          ("h1", "typed", "again", t)])
        # a transcript has no tool result, and no time on a reply or a tool call: they take the prompt's
        self.assertEqual(self.rows(db, "select session_id, tool, ok, arg, ts, dur_ms from tool_call "
                                       "order by session_id, rowid"),
                         [("gone/helper-1", "Glob", None, "*.toml", T, None), ("h1", "Shell", None, "make test", t, None),
                          ("h1", "list_events", None, "today", t, None)])
        self.assertEqual(self.rows(db, "select session_id, ts, model from response order by session_id, rowid"),
                         [("gone", T, None), ("gone/helper-1", T, None), ("h1", t, None), ("h1", t, None)])
        for said_so in ("read from: editor 1, transcripts 5; transcript copies of sessions already read 3",
                        "sessions of the new store without a transcript 1", "unparseable rows and lines 1",
                        "plain-text transcripts of older builds 1", "failed to read (DatabaseError) 1"):
            self.assertIn(said_so, printed)
        self.assertEqual(files(self.home), before)

    def test_a_damaged_editor_database_does_not_stop_the_rest(self):
        put(self.home, APP + "/User/globalStorage/state.vscdb", b"SQLite format 3\x00" + b"\xff" * 4096)
        small_chat(self.home, CHAT, T, "hello", history=["hello"])
        db, printed = self.read("cursor")
        self.assertEqual(self.rows(db, "select id, origin from session"), [(CHAT, "typed")])
        self.assertIn("failed to read (DatabaseError) 1", printed)

    def test_nothing_readable_writes_no_file(self):
        put(self.home, APP + "/User/globalStorage/state.vscdb", b"SQLite format 3\x00" + b"\xff" * 4096)
        db, printed = self.read("cursor")
        self.assertIsNone(db)
        self.assertIn("Cursor: skipped, no session could be read", printed)
        self.assertIn("DatabaseError", printed)

    def test_no_cursor_on_this_machine(self):
        put(self.home, ".cursor/hooks.json", {"version": 1, "hooks": {}})  # settings alone are not a session
        put(self.home, ".cursor/plugins/local/x/plugin.json", {})
        put(self.home, ".grok/hooks/a.json", {})
        db, printed = self.read("cursor")
        self.assertIsNone(db)
        self.assertIn("Cursor: skipped", printed)
