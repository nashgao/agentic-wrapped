"""Droid (Factory): the transcript and the settings file beside it. Not yet run on a real machine.

Factory publishes no file format, so the made-up sessions here follow:
  - four real transcripts and settings files of Droid 0.231 (`droid exec` runs) that the magpie reader keeps as
    test data: the shape of every line and of settings.json
    https://github.com/yetone/magpie/tree/main/internal/sessions/testdata/droid-skills/sessions/-w
  - Factory's TypeScript SDK 0.12.0, whose bundle holds the message, token-usage, tag and tool-input schemas
    https://registry.npmjs.org/@factory/droid-sdk/-/droid-sdk-0.12.0.tgz
  - Factory's Sessions API reference, for the fields of a message
    https://docs.factory.com/api-reference/sessions.md
  - community readers, for what the SDK does not say; each is linked next to the sample that follows it
"""
import time

from tests import ReaderCase, lines, ms, put

T = ms("2026-09-03 10:00:00")
WORK = "/work/app"
KEY = "-work-app"  # the working directory with every / turned into -
MAIN = "11111111-1111-4111-8111-111111111111"
CHILD = "22222222-2222-4222-8222-222222222222"
THIRD = "33333333-3333-4333-8333-333333333333"


def at(t):
    """Unix ms -> the RFC 3339 text Droid writes: 2026-09-03T10:00:01.000Z"""
    iso = "%04d-%02d-%02dT%02d:%02d:%02d" % time.gmtime(t // 1000)[:6]
    return "%s.%03dZ" % (iso, t % 1000)


def start(sid, **more):
    # the first line of every transcript; it has no time (magpie test data; field list in
    # https://github.com/rimio-ai/rimz/blob/main/docs/externals/agent-adapter/droid-reference.md "Session files")
    return {"type": "session_start", "id": sid, "title": "New Session", "owner": "someone", "version": 2,
            "cwd": WORK, "hostId": "host-1", "isSessionTitleManuallySet": False, **more}


def message(mid, t, role, content, parent=None, **inner):
    # {"type":"message","id","parentId","timestamp","message":{"role","content",...},"seq"} (magpie test data)
    record = {"type": "message", "id": mid, "timestamp": at(t), "message": {"role": role, "content": content, **inner}}
    if parent:
        record["parentId"] = parent
    return record


def user(mid, t, text, **inner):
    return message(mid, t, "user", [{"type": "text", "text": text}], interactionMode="auto", **inner)


def reminder(text):
    return "<system-reminder>\n%s\n</system-reminder>" % text


CONTEXT = [reminder("The tools listed below are available."), reminder("Available skills: none")]


def context(t):
    # what Droid writes for the model before the first prompt: id "context-<prompt id>", visibility llm_only,
    # one <system-reminder> text block per subject (magpie test data)
    return message("context-" + str(t), t, "user", [{"type": "text", "text": text} for text in CONTEXT],
                   visibility="llm_only")


def usage(i, o, cw, cr, think):
    # TokenUsageSchema in the SDK; the real settings files have exactly these keys
    return {"inputTokens": i, "outputTokens": o, "cacheCreationTokens": cw, "cacheReadTokens": cr,
            "thinkingTokens": think, "factoryCredits": 0}


def session(home, sid, records, settings=None, folder=KEY):
    stem = ".factory/sessions/" + (folder + "/" if folder else "") + sid
    put(home, stem + ".jsonl", lines(records))
    if settings is not None:
        put(home, stem + ".settings.json", settings)


class Droid(ReaderCase):
    def test_typed_session_with_a_failed_tool_call_tokens_and_a_subagent(self):
        session(self.home, MAIN, [
            start(MAIN, title="Login test"),
            context(T),
            # a prompt typed into the terminal UI carries userMessageSource (Sessions API reference; noted on real
            # files in https://github.com/marcusyoung/opencode-autolearn/pull/3)
            user("u1", T + 1000, "fix the login test", userMessageSource="cli_tui"),
            # tool inputs: ExecuteToolInputSchema, ReadToolInputSchema, TaskToolInputSchema in the SDK
            message("a1", T + 2000, "assistant", [
                {"type": "thinking", "signature": "", "signatureProvider": "anthropic", "durationMs": 1, "thinking": "…"},
                {"type": "tool_use", "id": "tool_1", "name": "Execute", "input": {"summary": "run", "command": "make test"}},
                {"type": "tool_use", "id": "tool_2", "name": "Read", "input": {"file_path": "/work/app/a.py"}},
                {"type": "tool_use", "id": "tool_3", "name": "Task", "input": {
                    "subagent_type": "worker", "description": "write the fix", "prompt": "Write the fix."}}],
                parent="u1", modelId="claude-opus-4-5", reasoningEffort="high", apiProvider="anthropic"),
            message("r1", T + 2480, "user", [
                {"type": "tool_result", "tool_use_id": "tool_1", "is_error": True, "content": "2 failed"},
                {"type": "tool_result", "tool_use_id": "tool_2", "is_error": False, "content": "def login(): ..."}]),
            message("r2", T + 9000, "user", [
                {"type": "tool_result", "tool_use_id": "tool_3", "is_error": False,
                 "content": [{"type": "text", "text": "done"}]}]),
            message("a2", T + 9500, "assistant", [{"type": "text", "text": "Fixed."}],
                    modelId="claude-opus-4-5", reasoningEffort="high", apiProvider="anthropic"),
            # how a turn ended; this line has no time (magpie test data; AgentTurnOutcomeSchema in the SDK)
            {"type": "agent_turn_outcome", "turnId": "u1", "reason": "completed", "resultKind": "text"},
            user("u2", T + 20000, "/review now", userMessageSource="cli_tui"),
            {"type": "agent_turn_outcome", "turnId": "u2", "reason": "cancelled", "resultKind": "null"},
            {"type": "todo_state", "id": "x", "todos": []},  # a line type this reader does not know
        ], settings={
            "assistantActiveTimeMs": 7000, "model": "claude-opus-4-5", "reasoningEffort": "high",
            "interactionMode": "auto", "autonomyLevel": "low", "autonomyMode": "auto-low",
            # the session's own calls: output 300 has the 120 thinking tokens in it
            "tokenUsage": usage(1000, 300, 50, 4000, 120),
            # the same with the subagent's 200 / 40 added: never read while tokenUsage is there
            "childInclusiveTokenUsageBySessionId": {CHILD: usage(200, 40, 0, 0, 0)},
            "inclusiveTokenUsage": usage(1200, 340, 50, 4000, 120),
            "providerLock": "anthropic", "providerLockTimestamp": at(T + 1000),
            "lastCallTokenUsage": {"inputTokens": 500, "outputTokens": 10, "cacheReadTokens": 0}})
        # a Task subagent is a session of its own; session_start names the session and the tool call that started it
        # (https://docs.factory.com/harness/hooks.md "Task subagents";
        #  https://github.com/entireio/cli/blob/main/cmd/entire/cli/agent/factoryaidroid/subagent_session.go),
        # and its settings carry the "subagent" tag (SESSION_TAG_SUBAGENT in the SDK)
        session(self.home, CHILD, [
            start(CHILD, title="worker: write the fix", callingSessionId=MAIN, callingToolUseId="tool_3"),
            user("c1", T + 3000, "Write the fix."),
            message("c2", T + 4000, "assistant", [{"type": "text", "text": "Written."}], modelId="claude-haiku-4-5"),
        ], settings={"model": "claude-haiku-4-5", "tokenUsage": usage(200, 40, 0, 0, 0),
                     "tags": [{"name": "subagent", "metadata": {"callingSessionId": MAIN, "callingToolUseId": "tool_3"}}]})

        db, printed = self.read("droid")
        self.assertEqual(
            self.rows(db, "select id, parent_id, root_id, origin, dir, title, agent, model, provider, effort, version, "
                          "t_start, t_end, n_user, n_assistant, n_tool, n_tool_err, n_abort from session order by id"),
            [(MAIN, None, MAIN, "typed", WORK, "Login test", None, "claude-opus-4-5", "anthropic", "high", "2",
              T, T + 20000, 2, 2, 3, 1, 1),
             (CHILD, MAIN, MAIN, "subagent", WORK, "worker: write the fix", "worker", "claude-haiku-4-5", None, None,
              "2", T + 3000, T + 4000, 1, 1, 0, 0, 0)])
        tok = "tok_in, tok_out, tok_reason, tok_cache_read, tok_cache_write, cost_usd"
        self.assertEqual(self.rows(db, "select %s from session order by id" % tok),
                         [(1000, 180, 120, 4000, 50, None), (200, 40, 0, 0, 0, None)])
        self.assertEqual(self.rows(db, "select session_id, kind, text, chars, ts, dir, src from prompt "
                                       "where kind != 'injected' order by ts"),
                         [(MAIN, "typed", "fix the login test", 18, T + 1000, WORK, "transcript"),
                          (CHILD, "agent", "Write the fix.", 14, T + 3000, WORK, "transcript"),
                          (MAIN, "command", "/review now", 11, T + 20000, WORK, "transcript")])
        self.assertEqual(self.rows(db, "select tool, ok, arg, dur_ms, err, ts from tool_call order by arg"),
                         [("Read", 1, "/work/app/a.py", 480, None, T + 2000),
                          ("Execute", 0, "make test", 480, "2 failed", T + 2000),
                          ("Task", 1, "worker: write the fix", 7000, None, T + 2000)])
        # the totals reach the cost step once: on the last reply of each session, nowhere else
        self.assertEqual(self.rows(db, "select session_id, ts, model, provider, effort, dur_ms, stop, %s from response "
                                       "order by ts" % tok),
                         [(MAIN, T + 2000, "claude-opus-4-5", "anthropic", "high", None, None) + (None,) * 6,
                          (CHILD, T + 4000, "claude-haiku-4-5", None, None, None, None, 200, 40, 0, 0, 0, None),
                          (MAIN, T + 9500, "claude-opus-4-5", "anthropic", "high", None, None, 1000, 180, 120, 4000, 50,
                           None)])
        self.assertEqual(self.rows(db, "select sum(tok_in), sum(tok_out) from response"), [(1200, 220)])
        self.assertIn("2 prompts typed", printed)
        self.assertNotIn("fix the login", printed)

    def test_a_droid_exec_run_and_an_sdk_prompt_are_not_typed(self):
        # droid exec: the prompt carries no userMessageSource and the settings carry the tag "exec"; the title is
        # the prompt (all four magpie files look like this)
        session(self.home, MAIN, [
            start(MAIN, title="You are a reviewer. Review this diff."),
            context(T),
            user("u1", T + 1, "You are a reviewer. Review this diff."),
            message("a1", T + 2000, "assistant", [{"type": "text", "text": "Looks fine."}], modelId="custom:mh",
                    reasoningEffort="high"),
            {"type": "agent_turn_outcome", "turnId": "u1", "reason": "completed", "resultKind": "text"},
        ], settings={"model": "custom:mh", "reasoningEffort": "high", "tags": [{"name": "exec"}],
                     "tokenUsage": usage(15435, 330, 0, 0, 301), "childInclusiveTokenUsageBySessionId": {},
                     "inclusiveTokenUsage": usage(15435, 330, 0, 0, 301), "providerLock": "anthropic"})
        # the SDK stamps its prompts userMessageSource "sdk" (addUserMessage in the SDK bundle)
        session(self.home, CHILD, [
            start(CHILD),
            user("s1", T + 5000, "Summarise the changelog.", userMessageSource="sdk"),
            message("s2", T + 6000, "assistant", [{"type": "text", "text": "Done."}]),
            # more thinking than output: the two cannot be nested, so both stay as written. Droid's chat-completions
            # route is said to store output without the reasoning
            # (https://github.com/entireio/cli/blob/main/cmd/entire/cli/agent/factoryaidroid/tokens.go)
        ], settings={"tokenUsage": usage(100, 10, 0, 0, 25)})
        db, _ = self.read("droid")
        self.assertEqual(self.rows(db, "select id, origin, model, provider, tok_in, tok_out, tok_reason from session "
                                       "order by id"),
                         [(MAIN, "dispatched", "custom:mh", "anthropic", 15435, 29, 301),
                          (CHILD, "dispatched", None, None, 100, 10, 25)])
        self.assertEqual(self.rows(db, "select kind, count(*) from prompt group by 1 order by 1"),
                         [("agent", 2), ("injected", 1)])
        # neither the reply nor the settings name a model: nothing says which one answered
        self.assertEqual(self.rows(db, "select model, tok_out from response where session_id=?", CHILD), [(None, 10)])

    def test_text_droid_put_in_is_not_a_prompt(self):
        session(self.home, MAIN, [
            start(MAIN),
            # a hook row and a notice: visibility user_only (rimz reference; the fixture in session-scanner-droid-
            # parser.test.ts under https://github.com/stablyai/orca/tree/main/src/main/ai-vault/scanners/droid)
            message("hook-1", T, "user", [], visibility="user_only", hookEventName="SessionStart"),
            message("notice-1", T + 100, "user", [{"type": "text", "text": "No active subscription found."}],
                    visibility="user_only", systemNotice=True),
            context(T + 200),
            # hidden blocks beside what was typed are cut out, as Droid's own view does (HIDDEN_USER_TEXT_TAGS and
            # visibleMessageContent in the SDK bundle)
            user("u1", T + 1000, "rename foo to bar\n" + reminder("Today is Thursday.")),
            message("a1", T + 2000, "assistant", [
                {"type": "tool_use", "id": "tool_1", "name": "Grep", "input": {"pattern": "foo", "path": "src"}}]),
            # text beside a tool result is the harness speaking
            message("r1", T + 2100, "user", [
                {"type": "tool_result", "tool_use_id": "tool_1", "content": "src/a.py:1:foo"},
                {"type": "text", "text": reminder("Todo list is empty.")}]),
            # a user message that is nothing but a reminder, with no visibility marker
            user("u2", T + 3000, reminder("The user opened b.py.")),
            # a rename notice (sessionRename in the message schema)
            message("n2", T + 4000, "user", [{"type": "text", "text": "Session renamed"}], visibility="user_only",
                    sessionRename={"title": "Rename"}),
            # a row of the transcript view under the assistant's role is not a reply
            # (https://github.com/junhoyeo/tokscale/blob/main/crates/tokscale-core/src/sessions/droid.rs, repl_tool_call)
            message("repl-tool-call:abc", T + 5000, "assistant", "ran 3 tools", visibility="user_only"),
            # a compaction (rimz reference: compaction_state has id, timestamp, summaryText, summaryTokens, removedCount)
            {"type": "compaction_state", "id": "k1", "timestamp": at(T + 6000), "summaryText": "…", "summaryTokens": 9,
             "removedCount": 4},
        ], settings={"model": "gpt-5.5", "tokenUsage": usage(0, 0, 0, 0, 0)})
        db, _ = self.read("droid")
        self.assertEqual(self.rows(db, "select kind, text, ts from prompt where kind != 'injected'"),
                         [("typed", "rename foo to bar", T + 1000)])
        self.assertEqual(self.rows(db, "select ts, text from prompt where kind = 'injected' order by ts"),
                         [(T + 100, "No active subscription found."), (T + 200, "\n".join(CONTEXT)),
                          (T + 2100, reminder("Todo list is empty.")), (T + 3000, reminder("The user opened b.py.")),
                          (T + 4000, "Session renamed")])
        # an older result has no is_error: it worked
        self.assertEqual(self.rows(db, "select tool, ok, arg, dur_ms from tool_call"), [("Grep", 1, "foo", 100)])
        # totals of all zeros are a placeholder, not a count
        self.assertEqual(self.rows(db, "select origin, n_user, n_assistant, n_compact, t_end, model, tok_in, tok_out "
                                       "from session"), [("typed", 1, 1, 1, T + 6000, "gpt-5.5", None, None)])
        self.assertEqual(self.rows(db, "select model, tok_in from response"), [("gpt-5.5", None)])

    def test_the_flat_layout_a_release_string_for_version_and_another_home(self):
        # older releases kept sessions/<id>.jsonl with no project folder
        # (https://github.com/Javis603/token-monitor/blob/main/docs/providers/droid.md and the magpie reader), and
        # some readers saw a release string in `version`
        # (https://github.com/microsoft/TokenEconomizer/blob/main/tokeneconomizer/trace/droid.py, droid_version);
        # content can be plain text (interfaces in
        # https://github.com/RunMaestro/Maestro/blob/main/src/main/storage/factory-droid-session-storage.ts)
        other = self.home + "-elsewhere"
        session(other, MAIN, [
            {"type": "session_start", "id": MAIN, "title": "Old one", "owner": "someone", "version": "0.171.0",
             "lastCwd": WORK},
            {"type": "message", "id": "u1", "timestamp": "2026-09-03T12:00:01+02:00",
             "message": {"role": "user", "content": "what does this repo do"}},
            {"type": "message", "id": "a1", "message": {"role": "assistant", "content": "It counts things."}},
        ], settings={"model": "claude-sonnet-4-5", "tokenUsage": {"inputTokens": 10, "outputTokens": 5,
                                                                  "cacheCreationTokens": 0, "cacheReadTokens": 90}},
            folder=None)
        # FACTORY_HOME_OVERRIDE stands in for the home folder: Droid adds .factory to it (droidStore in the SDK's
        # node.js; https://seanthegeek.net/doubleagent/research/factory-droid.html)
        db, printed = self.read("droid", env={"FACTORY_HOME_OVERRIDE": other})
        self.assertEqual(self.rows(db, "select id, origin, dir, title, version, model, t_start, t_end, tok_in, tok_out, "
                                       "tok_reason, tok_cache_read from session"),
                         [(MAIN, "typed", WORK, "Old one", "0.171.0", "claude-sonnet-4-5", T + 1000, T + 1000, 10, 5,
                           None, 90)])
        self.assertEqual(self.rows(db, "select kind, text, ts from prompt"),
                         [("typed", "what does this repo do", T + 1000)])
        # the reply has no time of its own: it takes the time of the line before it, which it cannot precede
        self.assertEqual(self.rows(db, "select ts, model, tok_in from response"), [(T + 1000, "claude-sonnet-4-5", 10)])
        self.assertNotIn("left out", printed)

    def test_a_session_kept_twice_and_a_fork_are_counted_once(self):
        whole = [
            start(MAIN, title="Whole"),
            user("u1", T + 1000, "add a changelog", userMessageSource="desktop"),
            message("a1", T + 2000, "assistant", [{"type": "text", "text": "Added."}], modelId="gpt-5.5"),
            user("u2", T + 3000, "now tag it", userMessageSource="desktop"),
            message("a2", T + 4000, "assistant", [{"type": "text", "text": "Tagged."}], modelId="gpt-5.5"),
        ]
        # "A session stored twice now appears in session lists from its readable copy"
        # (https://docs.factory.com/changelog/release-notes.md, CLI v1.0.0): here the flat copy stops short
        session(self.home, MAIN, whole, settings={"model": "gpt-5.5", "tokenUsage": usage(700, 60, 0, 0, 0)})
        put(self.home, f".factory/sessions/{MAIN}.jsonl", lines(whole[:3]) + '{"type":"message","id":"u2","timest')
        # a fork starts with a copy of its parent's messages; `parent` names the session it was copied from and
        # forkedAtMessageId the last copied message, and its own totals start at none
        # (https://github.com/yetone/magpie/blob/main/internal/sessions/droid.go;
        #  https://github.com/xingkaixin/codesesh/pull/789 "Forked sessions copy earlier messages verbatim")
        session(self.home, CHILD, [start(CHILD, title="Whole (fork)", parent=MAIN, forkedAtMessageId="a1")]
                + whole[1:3]
                + [user("f1", T + 60000, "try another wording", userMessageSource="desktop"),
                   message("f2", T + 61000, "assistant", [{"type": "text", "text": "Reworded."}], modelId="gpt-5.5")],
                settings={"model": "gpt-5.5", "tokenUsage": usage(300, 20, 0, 0, 0)})
        # `parent` is older than forkedAtMessageId (rimz reference: 0.218.2 has the first, 0.239.1 adds the second);
        # without it, the messages the parent's transcript also holds are the copy
        session(self.home, THIRD, [start(THIRD, parent=MAIN)] + whole[1:]
                + [user("g1", T + 90000, "and a third way", userMessageSource="desktop")])
        db, printed = self.read("droid")
        self.assertEqual(self.rows(db, "select id, parent_id, root_id, origin, n_user, n_assistant, t_start, tok_in, "
                                       "src_file like ? from session order by id", f"%/sessions/{KEY}/%.jsonl"),
                         [(MAIN, None, MAIN, "typed", 2, 2, T + 1000, 700, 1),
                          (CHILD, None, CHILD, "typed", 1, 1, T + 60000, 300, 1),
                          (THIRD, None, THIRD, "typed", 1, 0, T + 90000, None, 1)])
        self.assertEqual(self.rows(db, "select session_id, text from prompt order by ts"),
                         [(MAIN, "add a changelog"), (MAIN, "now tag it"), (CHILD, "try another wording"),
                          (THIRD, "and a third way")])
        self.assertEqual(self.rows(db, "select count(*), sum(tok_in) from response"), [(3, 1000)])
        self.assertIn("second copies of a session 1", printed)
        self.assertIn("messages a fork copied from its parent 6", printed)
        self.assertIn("unparseable lines 1", printed)

    def test_damaged_files_are_left_out_and_counted(self):
        session(self.home, MAIN, [
            start(MAIN),
            user("u1", T + 1000, "hello", userMessageSource="cli_tui"),
            message("a1", T + 2000, "assistant", [{"type": "text", "text": "Hi."}], modelId="gpt-5.5"),
            {"type": "message", "id": "a2", "timestamp": at(T + 3000), "message": "not an object"},
            ["not", "a", "record"],
        ], settings="{\"model\": \"gpt-5.5\", \"tokenUsa")  # cut off while Droid was rewriting it
        put(self.home, f".factory/sessions/{KEY}/garbage.jsonl", b"\x00\xff\xfe not json\n{{{\n")
        put(self.home, f".factory/sessions/{KEY}/{CHILD}.jsonl", lines([start(CHILD), context(T)]))  # never used
        put(self.home, f".factory/sessions/{KEY}/a-folder.jsonl/inside.txt", "a folder where a transcript should be")
        put(self.home, f".factory/sessions/{KEY}/undated.jsonl", lines([
            start("undated"), {"type": "message", "id": "u1", "message": {"role": "user", "content": "when was this"}}]))
        db, printed = self.read("droid")
        self.assertEqual(self.rows(db, "select id, n_user, n_assistant, model, tok_in, t_end from session"),
                         [(MAIN, 1, 1, "gpt-5.5", None, T + 3000)])
        self.assertEqual(self.rows(db, "select count(*) from prompt"), [(1,)])
        for said in ("sessions opened and never used 1", "unparseable lines 3", "transcripts without a dated line 2",
                     "messages with no time and none before them 1", "transcripts that failed to read 1 (",
                     "settings files that failed to read 1"):
            self.assertIn(said, printed)

    def test_no_droid_on_this_machine(self):
        put(self.home, ".factory/settings.json", {"model": "claude-opus-4-5"})  # installed, never run
        db, printed = self.read("droid")
        self.assertIsNone(db)
        self.assertIn("Droid: skipped", printed)
