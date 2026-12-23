"""Cline (both layouts), Roo Code and the old Kilo Code extension. Nobody has run this reader on real sessions:
every sample below is built from the tools' source code and fixtures, named beside it."""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time

from tests import ROOT, ReaderCase, lines, ms, put

T = ms("2026-09-03 10:00:00")
OLD = ms("2025-10-01 09:00:00")  # before Roo 3.29.5 and Kilo 4.119.0 changed what tokensIn counts
WORK = "/work/app"
SID = "1788429600000_abcde"
MAC = "Library/Application Support/Code/User/globalStorage/"
LINUX = ".config/Code/User/globalStorage/"
# https://github.com/cline/cline/blob/main/apps/vscode/src/sdk/legacy-task-handling.ts (LEGACY_RESUME_MODEL_WARNING)
RESUMED = ("Warning: this is a legacy conversation, which means tool names may have changed. "
           "Please use the most up-to-date tools you are aware of.")


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t // 1000)) + ".%03dZ" % (t % 1000)


def typed(text, mode="act"):
    # https://github.com/cline/cline/blob/main/sdk/packages/shared/src/prompt/format.ts (formatUserInputBlock)
    return '<user_input mode="%s">%s</user_input>' % (mode, text)


def user(text, **more):
    return {"id": "msg_u", "role": "user", "content": [{"type": "text", "text": text}], **more}


def result(call, content, is_error):
    return {"id": "msg_r", "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": call, "content": content, "is_error": is_error}]}


def reply(t, content, metrics=None, model="claude-sonnet-4-6", provider="anthropic"):
    m = {"id": "msg_a", "role": "assistant", "ts": t, "content": content,
         "modelInfo": {"id": model, "provider": provider, "family": "claude-sonnet-4"}}
    if metrics:
        m["metrics"] = dict(zip(("inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens", "cost"), metrics))
    return m


def say(text):
    return [{"type": "text", "text": text}]


def use(call, name, args):
    return [{"type": "tool_use", "id": call, "name": name, "input": args}]


def session(home, sid, messages, manifest=None, name=None, base=".cline/data", **top):
    """sessions/<id>/: the manifest and a messages file.
    https://github.com/cline/cline/blob/main/sdk/packages/core/src/session/models/session-manifest.ts
    https://github.com/cline/cline/blob/main/sdk/packages/core/docs/messages-contract-v1.md
    https://github.com/cline/cline/blob/main/sdk/packages/core/fixtures/messages/success.messages.json
    https://github.com/cline/cline/blob/main/sdk/packages/core/src/services/session-data.ts (the `origin` object)"""
    if manifest is not None:
        put(home, f"{base}/sessions/{sid}/{sid}.json", {
            "version": 1, "session_id": sid, "source": "cli", "pid": 4242, "started_at": iso(T),
            "status": "completed", "interactive": True, "provider": "anthropic", "model": "claude-sonnet-4-6",
            "cwd": WORK, "workspace_root": WORK, "enable_tools": True, "enable_spawn": True, "enable_teams": False,
            "messages_path": f"/home/sessions/{sid}/{sid}.messages.json", **manifest})
    put(home, f"{base}/sessions/{sid}/{name or sid}.messages.json", {
        "version": 1, "updated_at": iso(T), "agent": "lead", "sessionId": sid,
        "origin": {"source": "cli", "mode": "user", "sessionId": sid}, "messages": messages, **top})


def hook(t, sid, name, **payload):
    # https://github.com/cline/cline/blob/main/sdk/packages/core/src/hooks/hook-file-hooks.ts (createHookAuditHooks)
    return {"ts": iso(t), "clineVersion": "3.0.77", "timestamp": iso(t), "taskId": "conv_1",
            "sessionContext": {"rootSessionId": sid}, "workspaceRoots": [WORK], "userId": "someone",
            "agent_id": "agent_1", "parent_agent_id": None, "hookName": name, **payload}


def ui(t, kind, text=None, ask=False, **more):
    """One record of ui_messages.json.
    https://github.com/cline/cline/blob/v3.89.2/apps/vscode/src/shared/ExtensionMessage.ts (ClineMessage)
    https://github.com/RooCodeInc/Roo-Code/blob/main/packages/types/src/message.ts (clineMessageSchema)"""
    r = {"ts": t, "type": "ask" if ask else "say", "ask" if ask else "say": kind, **more}
    if text is not None:
        r["text"] = text if isinstance(text, str) else json.dumps(text)
    return r


def environment(t, model, cwd=WORK):
    # https://github.com/RooCodeInc/Roo-Code/blob/main/src/core/environment/getEnvironmentDetails.ts
    return {"role": "user", "ts": t, "content": [{"type": "text", "text": "<task>\nsomething\n</task>"}, {
        "type": "text", "text": "<environment_details>\n# VSCode Visible Files\n\n\n# Current Mode\n<slug>code</slug>\n"
                                "<name>Code</name>\n<model>%s</model>\n\n\n# Current Workspace Directory (%s) Files\n"
                                "README.md\n</environment_details>" % (model, cwd)}]}


class Cline(ReaderCase):
    def test_a_typed_session_in_the_current_layout_with_a_child_agent(self):
        first = typed("Inspect the README and summarize it.")
        session(self.home, SID, [
            user(first),
            reply(T + 3000, [{"type": "thinking", "thinking": "Read it first."}]
                  + use("tool-call-1", "read_files", {"path": "/tmp/project/README.md"})),
            result("tool-call-1", "# Project\n\nA small test fixture.", False),
            reply(T + 5000, use("tool-call-2", "run_commands", {"commands": ["make test"]})),
            result("tool-call-2", "2 failed", True),
            # context a hook returned: user role, kept out of what Cline shows as the user's
            # https://github.com/cline/cline/blob/main/sdk/packages/agents/src/agent-runtime.ts (flushPendingHookContexts)
            user("lint hook: 2 warnings", metadata={"userRunSpan": 0, "displayRole": "system"}),
            reply(T + 9000, say("The README describes a small test fixture project."), (21, 8, 3, 1, 0.13)),
            # https://github.com/cline/cline/blob/main/apps/cli/src/tui/commands/slash-command-registry.ts
            user(typed('<user_command slash="review">Review the diff carefully.</user_command> only the tests')),
            reply(T + 60000, say("Looks fine."), (100, 10, 0, 0, 0.01)),
            user(typed("thanks, stop here"), ts=T + 70000),
        ], manifest={"ended_at": iso(T + 300000), "prompt": "Inspect the README and summarize it.",
                     "metadata": {"title": "Inspect the README and summarize it.",
                                  "sessionHistoryOrigin": {"mode": "user", "version": "3.0.77"},
                                  "totalCost": 0.14, "usage": {"inputTokens": 121, "outputTokens": 18}}})
        # https://github.com/cline/cline/blob/main/sdk/packages/core/src/services/session-artifacts.ts (child file name)
        child = SID + "__sub1"
        session(self.home, SID, [user("List the TODO comments."), reply(T + 4000, say("Three."), (50, 5, 40, 0, 0.002))],
                name="sub1", agent="subagent", sessionId=child, taskType="subagent_task",
                origin={"source": "cli", "mode": "subagent", "sessionId": child, "parentThreadId": SID, "subagent": "sub1"})
        put(self.home, ".cline/data/logs/hooks.jsonl", lines([
            hook(T + 500, SID, "prompt_submit", userPromptSubmit={"prompt": first, "attachments": []}),
            hook(T + 2500, SID, "tool_call", iteration=1,
                 tool_call={"id": "tool-call-1", "name": "read_files", "input": {"path": "/tmp/project/README.md"}}),
            hook(T + 2542, SID, "tool_result", iteration=1, tool_result={
                "id": "tool-call-1", "name": "read_files", "input": {}, "output": "# Project", "durationMs": 42,
                "startedAt": iso(T + 2500), "endedAt": iso(T + 2542)}),
        ]))
        # https://github.com/cline/cline/blob/main/sdk/packages/shared/src/db/sqlite-db.ts (the sessions table)
        os.makedirs(os.path.join(self.home, ".cline/data/db"))
        index = sqlite3.connect(os.path.join(self.home, ".cline/data/db/sessions.db"))
        index.execute("""CREATE TABLE sessions (session_id TEXT PRIMARY KEY, source TEXT NOT NULL, pid INTEGER NOT NULL,
            started_at TEXT NOT NULL, ended_at TEXT, exit_code INTEGER, status TEXT NOT NULL,
            status_lock INTEGER NOT NULL DEFAULT 0, interactive INTEGER NOT NULL, provider TEXT NOT NULL,
            model TEXT NOT NULL, cwd TEXT NOT NULL, workspace_root TEXT NOT NULL, team_name TEXT,
            enable_tools INTEGER NOT NULL, enable_spawn INTEGER NOT NULL, enable_teams INTEGER NOT NULL,
            parent_session_id TEXT, parent_agent_id TEXT, agent_id TEXT, conversation_id TEXT,
            is_subagent INTEGER NOT NULL DEFAULT 0, prompt TEXT, metadata_json TEXT,
            transcript_path TEXT NOT NULL DEFAULT '', hook_path TEXT NOT NULL, messages_path TEXT,
            updated_at TEXT NOT NULL)""")
        index.execute("INSERT INTO sessions (session_id, source, pid, started_at, status, interactive, provider, model,"
                      " cwd, workspace_root, enable_tools, enable_spawn, enable_teams, parent_session_id, agent_id,"
                      " is_subagent, hook_path, updated_at) VALUES (?, 'cli', 4242, ?, 'completed', 0, 'anthropic',"
                      " 'claude-sonnet-4-6', ?, ?, 1, 1, 0, ?, 'sub1', 1, '', ?)",
                      (child, iso(T + 3500), WORK, WORK, SID, iso(T + 4000)))
        index.commit()
        index.close()

        db, printed = self.read("cline")
        self.assertEqual(
            self.rows(db, "select harness, id, parent_id, root_id, origin, dir, title, agent, model, provider, version,"
                          " t_start, t_end, n_user, n_assistant, n_tool, n_tool_err from session order by id"),
            [("cline", SID, None, SID, "typed", WORK, "Inspect the README and summarize it.", None,
              "claude-sonnet-4-6", "anthropic", "3.0.77", T, T + 300000, 3, 4, 2, 1),
             ("cline", child, SID, SID, "subagent", WORK, "List the TODO comments.", "sub1",
              "claude-sonnet-4-6", "anthropic", "3.0.77", T + 3500, T + 4000, 1, 1, 0, 0)])
        self.assertEqual(self.rows(db, "select session_id, kind, text, ts, src from prompt order by ts"), [
            (SID, "typed", "Inspect the README and summarize it.", T + 500, "transcript"),   # its line in hooks.jsonl
            (child, "agent", "List the TODO comments.", T + 3500, "transcript"),             # the child's started_at
            (SID, "injected", "lint hook: 2 warnings", T + 9000, "transcript"),              # the following reply
            (SID, "command", "/review only the tests", T + 60000, "transcript"),             # the following reply
            (SID, "typed", "thanks, stop here", T + 70000, "transcript")])                   # its own ts
        self.assertEqual(self.rows(db, "select tool, ok, arg, dur_ms, err, ts from tool_call order by ts"),
                         [("read_files", 1, "/tmp/project/README.md", 42, None, T + 2500),
                          ("run_commands", 0, "make test", None, "2 failed", T + 5000)])
        # inputTokens holds the cached tokens too: 21 - 3 - 1, and 50 - 40 for the child
        self.assertEqual(
            self.rows(db, "select session_id, ts, model, tok_in, tok_out, tok_cache_read, tok_cache_write, cost_usd,"
                          " tok_reason, stop, dur_ms from response where tok_in is not null order by ts"),
            [(child, T + 4000, "claude-sonnet-4-6", 10, 5, 40, 0, 0.002, None, None, None),
             (SID, T + 9000, "claude-sonnet-4-6", 17, 8, 3, 1, 0.13, None, None, None),
             (SID, T + 60000, "claude-sonnet-4-6", 100, 10, 0, 0, 0.01, None, None, None)])
        self.assertEqual(self.rows(db, "select tok_in, tok_out, tok_cache_read, tok_cache_write, round(cost_usd, 4)"
                                       " from session where id=?", SID), [(117, 18, 3, 1, 0.14)])
        self.assertIn("in 2026: 2 sessions started (typed 1, subagent 1), 3 prompts typed", printed)
        self.assertNotIn("Inspect", printed)

    def test_a_one_shot_run_is_dispatched_and_an_imported_session_is_left_out(self):
        # https://github.com/cline/cline/blob/main/apps/cli/src/runtime/run-agent.ts (interactive: false)
        session(self.home, "1788429600001_fghij", [
            user("Fix the failing test"),
            reply(T + 2000, say("Done.")),
            # https://github.com/cline/cline/blob/main/sdk/packages/agents/src/agent-runtime.ts (addUserReminderMessage)
            user("You have not called the completion tool yet.", metadata={"userRunSpan": 0}),
            user("[TASK RESUMPTION] This task was interrupted 5 minutes ago."),
            reply(T + 3000, say("Completed.")),
        ], manifest={"interactive": False})
        # https://github.com/cline/cline/blob/main/sdk/packages/core/src/services/session-import/service.ts
        session(self.home, "1788429600002_klmno", [user("hello"), reply(T, say("hi"))],
                manifest={"source": "desktop", "metadata": {"sessionHistoryOrigin": {"mode": "import", "trigger": "codex"}}},
                origin={"source": "desktop", "mode": "import", "sessionId": "1788429600002_klmno", "trigger": "codex"})
        db, printed = self.read("cline")
        self.assertEqual(self.rows(db, "select id, origin, n_user from session"), [("1788429600001_fghij", "dispatched", 1)])
        self.assertEqual(self.rows(db, "select kind, text, ts from prompt order by rowid"), [
            ("agent", "Fix the failing test", T),  # the session's started_at
            ("injected", "You have not called the completion tool yet.", T + 3000),
            ("injected", "[TASK RESUMPTION] This task was interrupted 5 minutes ago.", T + 3000)])
        self.assertIn("sessions imported from another tool 1", printed)

    def test_a_task_resumed_in_the_current_layout_is_one_session(self):
        tid, later = "1788429600000", T + 86400000
        # https://github.com/cline/cline/blob/main/apps/vscode/src/sdk/legacy-state-reader.ts (tasks/<id>/ui_messages.json)
        put(self.home, MAC + f"saoudrizwan.claude-dev/tasks/{tid}/ui_messages.json", [
            ui(T, "task", "add a changelog"),
            ui(T + 1000, "api_req_started", {"request": "add a changelog", "tokensIn": 200, "tokensOut": 30,
                                               "cacheWrites": 0, "cacheReads": 1000, "cost": 0.02},
               modelInfo={"modelId": "claude-sonnet-4-5", "providerId": "anthropic", "mode": "act"}),
            ui(T + 2000, "tool", {"tool": "newFileCreated", "path": "CHANGELOG.md", "content": "# Changes"}),
        ])
        # https://github.com/cline/cline/blob/main/apps/vscode/src/sdk/legacy-task-handling.ts
        # (legacyApiHistoryToSdkMessages: the old turns, the old totals on the last reply, then the notice)
        session(self.home, tid, [
            {"role": "user", "content": "add a changelog", "ts": later},
            reply(later, say("Created CHANGELOG.md."), (1200, 30, 1000, 0, 0.02), "claude-sonnet-4-5", "unknown"),
            {"role": "user", "content": RESUMED, "ts": later},
            user(typed("now add a release date")),
            reply(later + 5000, say("Added."), (300, 20, 200, 0, 0.01)),
        ], manifest={"source": "vscode", "started_at": iso(later), "prompt": "add a changelog",
                     "metadata": {"title": "add a changelog", "legacyTask": True}})
        db, printed = self.read("cline")
        self.assertEqual(self.rows(db, "select id, n_user, n_assistant, n_tool, tok_in, tok_cache_read, t_start, t_end,"
                                       " substr(src_file, -16) from session"),
                         [(tid, 2, 2, 1, 300, 1200, T, later + 5000, "ui_messages.json")])
        self.assertEqual(self.rows(db, "select text, ts from prompt order by ts"),
                         [("add a changelog", T), ("now add a release date", later + 5000)])
        self.assertEqual(self.rows(db, "select ts, model, tok_in, tok_cache_read from response order by ts"),
                         [(T + 1000, "claude-sonnet-4-5", 200, 1000), (later + 5000, "claude-sonnet-4-6", 100, 200)])
        self.assertIn("joined to the older copy 1", printed)
        self.assertIn("messages copied from an older task 3", printed)

    def test_the_older_layout_of_cline(self):
        tid = "1788429600000"
        records = [
            ui(T, "task", "make the tests pass"),
            ui(T + 1000, "api_req_started", {"request": "...", "tokensIn": 50, "tokensOut": 7, "cacheWrites": 20,
                                               "cacheReads": 900, "cost": 0.004}),
            # https://github.com/cline/cline/blob/v3.89.2/apps/vscode/src/shared/ExtensionMessage.ts (ClineSayTool)
            ui(T + 2000, "tool", {"tool": "searchFiles", "path": "src", "regex": "TODO", "filePattern": "*.py"}),
            ui(T + 3000, "command", "npm test", ask=True),
            ui(T + 4000, "use_mcp_server", {"serverName": "docs", "type": "use_mcp_tool", "toolName": "lookup",
                                              "arguments": "{}"}, ask=True),
            ui(T + 5000, "user_feedback", "/smol"),
            ui(T + 6000, "api_req_started", {"request": "...", "tokensIn": 10, "tokensOut": 1, "cacheWrites": 0,
                                               "cacheReads": 0, "cost": 0.001, "cancelReason": "user_cancelled"},
               modelInfo={"modelId": "gpt-5", "providerId": "openai-native", "mode": "act"}),
            # https://github.com/cline/cline/blob/main/apps/vscode/src/shared/getApiMetrics.ts (counted in the totals)
            ui(T + 7000, "subagent_usage", {"source": "subagents", "tokensIn": 500, "tokensOut": 50, "cacheWrites": 0,
                                              "cacheReads": 0, "cost": 0.05}),
            ui(T + 8000, "api_req_started", {"request": "... Loading..."}),  # never answered
        ]
        put(self.home, f".cline/data/tasks/{tid}/ui_messages.json", records)
        put(self.home, MAC + f"saoudrizwan.claude-dev/tasks/{tid}/ui_messages.json", records)  # the same task again
        # https://github.com/cline/cline/blob/v3.89.2/apps/vscode/src/shared/HistoryItem.ts
        put(self.home, ".cline/data/state/taskHistory.json", [
            {"id": tid, "ulid": "01K", "ts": T + 8000, "task": "make the tests pass", "tokensIn": 60, "tokensOut": 8,
             "totalCost": 0.005, "cwdOnTaskInitialization": WORK, "modelId": "claude-sonnet-4-5"}])
        # https://github.com/cline/cline/blob/v3.89.2/apps/vscode/src/core/context/context-tracking/ContextTrackerTypes.ts
        put(self.home, f".cline/data/tasks/{tid}/task_metadata.json", {
            "files_in_context": [],
            "model_usage": [{"ts": T + 900, "model_id": "claude-sonnet-4-5", "model_provider_id": "anthropic", "mode": "act"}],
            "environment_history": [{"ts": T, "os_name": "linux", "host_name": "vscode", "cline_version": "3.20.0"}]})

        db, printed = self.read("cline")
        self.assertEqual(self.rows(db, "select harness, id, origin, dir, title, model, version, t_start, t_end, n_user,"
                                       " n_assistant, n_tool, n_tool_err, n_abort, tok_in, tok_out, tok_cache_read,"
                                       " round(cost_usd, 3) from session"),
                         [("cline", tid, "typed", WORK, "make the tests pass", "claude-sonnet-4-5", "3.20.0", T, T + 8000,
                           2, 2, 3, 0, 1, 560, 58, 900, 0.055)])
        self.assertEqual(self.rows(db, "select kind, text, ts from prompt order by ts"),
                         [("typed", "make the tests pass", T), ("command", "/smol", T + 5000)])
        # nothing in these files says whether a call worked or how long it ran
        self.assertEqual(self.rows(db, "select tool, arg, ok, dur_ms, ts from tool_call order by ts"),
                         [("searchFiles", "TODO", None, None, T + 2000), ("command", "npm test", None, None, T + 3000),
                          ("use_mcp_server", "docs/lookup", None, None, T + 4000)])
        # tokensIn already leaves the cached tokens out here
        self.assertEqual(self.rows(db, "select ts, model, provider, tok_in, tok_cache_read, tok_cache_write, stop"
                                       " from response order by ts"),
                         [(T + 1000, "claude-sonnet-4-5", "anthropic", 50, 900, 20, None),
                          (T + 6000, "gpt-5", "openai-native", 10, 0, 0, "user_cancelled"),
                          (T + 7000, None, None, 500, 0, 0, "subagent_usage")])
        self.assertIn("tasks kept in two folders, read once 1", printed)
        self.assertIn("requests that never got an answer 1", printed)

    def test_roo_code_subtasks_models_and_cached_tokens(self):
        parent, child = "0199a1b2-0000-7000-8000-000000000001", "0199a1b2-0000-7000-8000-000000000002"
        base = LINUX + "rooveterinaryinc.roo-cline/tasks/"
        # https://github.com/RooCodeInc/Roo-Code/blob/main/src/core/task/Task.ts (say "text" for the task, the
        # api_req_started text) and https://github.com/RooCodeInc/Roo-Code/commit/416fa5727 (tokensIn, from 3.29.5)
        put(self.home, base + parent + "/ui_messages.json", [
            ui(OLD, "text", "plan the release"),
            ui(OLD + 100, "api_req_started", {"apiProtocol": "anthropic", "tokensIn": 1000, "tokensOut": 20,
                                                "cacheWrites": 10, "cacheReads": 500, "cost": 0.01}),
            ui(OLD + 200, "tool", {"tool": "newTask", "mode": "code", "content": "write the notes"}, ask=True,
               isAnswered=True),
            ui(OLD + 300, "api_req_started", {"apiProtocol": "openai", "tokensIn": 700, "tokensOut": 5,
                                                "cacheWrites": 0, "cacheReads": 600, "cost": 0.02}),
            ui(T, "api_req_started", {"apiProtocol": "anthropic", "tokensIn": 900, "tokensOut": 9,
                                        "cacheWrites": 100, "cacheReads": 700, "cost": 0.03}),
            ui(T + 100, "condense_context", contextCondense={"cost": 0.002, "prevContextTokens": 9000,
                                                               "newContextTokens": 900, "summary": "so far"}),
            ui(T + 200, "user_feedback", "ship it"),
            ui(T + 300, "api_req_started", {"apiProtocol": "anthropic"}),  # never answered
        ])
        # https://github.com/RooCodeInc/Roo-Code/blob/main/src/core/task-persistence/apiMessages.ts
        put(self.home, base + parent + "/api_conversation_history.json", [
            environment(OLD + 150, "claude-sonnet-4-5"), {"role": "assistant", "content": "ok", "ts": OLD + 160},
            environment(OLD + 350, "gpt-5"), environment(T + 50, "claude-opus-4-5")])
        # https://github.com/RooCodeInc/Roo-Code/blob/main/packages/types/src/history.ts
        put(self.home, base + parent + "/history_item.json", {
            "id": parent, "number": 1, "ts": T + 300, "task": "plan the release", "tokensIn": 1700, "tokensOut": 34,
            "totalCost": 0.062, "workspace": WORK, "mode": "architect", "apiConfigName": "default",
            "status": "delegated", "childIds": [child]})
        put(self.home, base + child + "/ui_messages.json", [
            ui(OLD + 250, "text", "write the notes"), ui(OLD + 260, "user_feedback", "shorter please")])
        put(self.home, base + child + "/history_item.json", {
            "id": child, "rootTaskId": parent, "parentTaskId": parent, "number": 2, "ts": OLD + 260,
            "task": "write the notes", "tokensIn": 0, "tokensOut": 0, "totalCost": 0, "mode": "code"})
        put(self.home, base + child + "/api_conversation_history.json", [environment(OLD + 255, "claude-sonnet-4-5", "/work/other")])
        # https://github.com/RooCodeInc/Roo-Code/blob/main/packages/vscode-shim/src/context/ExtensionContext.ts
        put(self.home, ".vscode-mock/global-storage/tasks/cli-task/ui_messages.json", [ui(T, "text", "from the terminal")])

        db, printed = self.read("cline")
        self.assertEqual(self.rows(db, "select harness, id, parent_id, root_id, origin, dir, agent, profile, model,"
                                       " provider, n_user, n_assistant, n_compact from session order by t_start, id"),
                         [("roo", parent, None, parent, "typed", WORK, "architect", "default", "claude-sonnet-4-5",
                           None, 2, 3, 1),
                          ("roo", child, parent, parent, "subagent", "/work/other", "code", None, None, None, 2, 0, 0),
                          ("roo", "cli-task", None, "cli-task", "typed", None, None, None, None, None, 1, 0, 0)])
        self.assertEqual(self.rows(db, "select session_id, kind, text from prompt where session_id=? order by ts", child),
                         [(child, "agent", "write the notes"), (child, "typed", "shorter please")])
        # 1000: an Anthropic-style request before 3.29.5, cached tokens not yet inside tokensIn
        # 700 - 600: an OpenAI-style one, where they always were; 900 - 100 - 700: any request after 3.29.5
        self.assertEqual(self.rows(db, "select ts, model, tok_in, tok_cache_read, tok_cache_write, cost_usd, stop"
                                       " from response order by ts"),
                         [(OLD + 100, "claude-sonnet-4-5", 1000, 500, 10, 0.01, None),
                          (OLD + 300, "gpt-5", 100, 600, 0, 0.02, None),
                          (T, "claude-opus-4-5", 100, 700, 100, 0.03, None),
                          (T + 100, None, None, None, None, 0.002, "condense_context")])
        self.assertEqual(self.rows(db, "select tool, arg, ok from tool_call"), [("newTask", "write the notes", None)])

    def migrated(self):
        """What `from readers.cline import migrated` gives another reader, on the made-up home."""
        run = subprocess.run(
            [sys.executable, "-c", "from readers.cline import migrated; print(sorted(migrated()))"], cwd=ROOT,
            capture_output=True, text=True,
            env={"PATH": os.environ.get("PATH", ""), "HOME": self.home, "WRAPPED_OUT": self.out, "TZ": "UTC"})
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stderr, "")
        self.assertEqual(os.listdir(self.out) if os.path.isdir(self.out) else [], [])  # importing wrote no output
        return run.stdout

    def test_an_old_kilo_task_is_read_from_its_files_although_kilo_imported_it(self):
        # https://github.com/Kilo-Org/kilocode/blob/main/packages/kilo-vscode/src/legacy-migration/sessions/migrate.ts
        # (the import reads tasks/<id>/ and deletes nothing) and .../sessions/lib/messages.ts (its copy has
        # tokens 0, cost 0 and the model "legacy")
        put(self.home, MAC + "kilocode.kilo-code/tasks/k1/ui_messages.json", [
            ui(T, "text", "tidy up"),
            ui(T + 100, "api_req_started", {"apiProtocol": "anthropic", "tokensIn": 900, "tokensOut": 9,
                                              "cacheWrites": 100, "cacheReads": 700, "cost": 0.03})])
        # https://github.com/Kilo-Org/kilocode/blob/main/packages/kilo-jetbrains/backend/src/main/kotlin/ai/kilocode/
        # backend/migration/LegacyV5Sources.kt (where the old JetBrains plugin kept the same files)
        put(self.home, ".kilocode/globalStorage/kilo code.kilo-code/tasks/jb1/ui_messages.json",
            [ui(T, "text", "from the other editor")])
        os.makedirs(os.path.join(self.home, ".local/share/kilo"))
        kilo = sqlite3.connect(os.path.join(self.home, ".local/share/kilo/kilo.db"))
        kilo.execute("CREATE TABLE session (id TEXT PRIMARY KEY, slug TEXT, title TEXT, time_created INTEGER)")
        kilo.execute("INSERT INTO session VALUES ('ses_migrated_a2ab1959c1c3bfa295b0fc9019', 'k1', 'tidy up', 0)")
        kilo.commit()
        kilo.close()
        db, printed = self.read("cline")
        self.assertEqual(self.rows(db, "select harness, id, n_user, tok_in, tok_cache_read, cost_usd from session"
                                       " order by id"),
                         [("kilo", "jb1", 1, None, None, None), ("kilo", "k1", 1, 100, 700, 0.03)])
        self.assertNotIn("left out", printed)

    def test_migrated_names_the_ids_kilo_gives_the_tasks_read_from_files(self):
        roo = "0199a1b2-0000-7000-8000-000000000001"
        kilo, other = MAC + "kilocode.kilo-code/tasks/", LINUX + "rooveterinaryinc.roo-cline/tasks/"
        self.assertEqual(self.migrated(), "[]\n")  # nothing on this machine: an empty set, and no other output
        put(self.home, kilo + "k1/ui_messages.json", [ui(T, "text", "tidy up")])
        put(self.home, other + roo + "/ui_messages.json", [ui(T, "text", "plan the release")])
        # Cline's own tasks are never imported by Kilo
        put(self.home, MAC + "saoudrizwan.claude-dev/tasks/1788429600000/ui_messages.json", [ui(T, "task", "hello")])
        # not written by the reader, so their imported copies must stay: no ui_messages.json, an empty one,
        # one that is not a list, and one that is a folder
        put(self.home, kilo + "k2/api_conversation_history.json", [{"role": "user", "content": "only this"}])
        put(self.home, kilo + "k3/ui_messages.json", "")
        put(self.home, kilo + "k4/ui_messages.json", '{"ts": 1}')
        os.makedirs(os.path.join(self.home, kilo + "k5/ui_messages.json"))
        # https://github.com/Kilo-Org/kilocode/blob/main/packages/kilo-vscode/src/legacy-migration/sessions/lib/ids.ts
        # createSessionID(key) = "ses_migrated_" + sha1(key) cut to 26 hex digits; migrate.ts: key is the task id,
        # and https://github.com/Kilo-Org/kilocode/blob/main/packages/kilo-vscode/src/roo-import/service.ts
        # scans Roo's folders with namespace "roo", which makes the key "roo:<task id>"
        expected = ["ses_migrated_a2ab1959c1c3bfa295b0fc9019",   # sha1("k1") = a2ab1959c1c3bfa295b0fc9019...
                    "ses_migrated_b5562a0cbd6785b08fc8aeb2ce"]   # sha1("roo:0199a1b2-...-000000000001")
        self.assertEqual(expected, ["ses_migrated_" + hashlib.sha1(key.encode()).hexdigest()[:26]
                                    for key in ("k1", "roo:" + roo)])
        self.assertEqual(self.migrated(), "%r\n" % expected)
        db, _ = self.read("cline")  # and those two are the Kilo and Roo tasks the reader writes
        self.assertEqual(self.rows(db, "select harness, id from session order by harness"),
                         [("cline", "1788429600000"), ("kilo", "k1"), ("roo", roo)])

    def test_damaged_files_are_counted_and_left_out(self):
        session(self.home, SID, [user(typed("hello")), reply(T + 1000, say("hi"))], manifest={})
        put(self.home, ".cline/data/sessions/broken/broken.messages.json", '{"version": 1, "messages": [')
        put(self.home, ".cline/data/sessions/1788429600009_zzzzz/1788429600009_zzzzz.messages.json", "[1, 2]")
        put(self.home, MAC + "saoudrizwan.claude-dev/tasks/1788429600005/ui_messages.json", b"\x80\x81\x82\x83")
        put(self.home, MAC + "saoudrizwan.claude-dev/tasks/1788429600006/ui_messages.json",
            [None, 7, {"type": "say", "say": "task", "text": "no time on this one"}, {"ts": "soon"}])
        put(self.home, ".cline/data/db/sessions.db", "not a database")
        put(self.home, ".cline/data/logs/hooks.jsonl", '{"hookName":"prompt_submit","ts":5}\n[1]\n{"hookName":"tool_call"\n')
        db, printed = self.read("cline")
        self.assertEqual(self.rows(db, "select id, n_user, n_assistant from session"), [(SID, 1, 1)])
        self.assertEqual(self.rows(db, "select kind, text, ts from prompt"), [("typed", "hello", T)])
        self.assertIn("files that failed to read (JSONDecodeError) 1", printed)
        self.assertIn("files that failed to read (TypeError) 1", printed)
        self.assertIn("files that failed to read (UnicodeDecodeError) 1", printed)
        self.assertIn("tasks without a dated record 1", printed)
        self.assertIn("sessions.db could not be read (DatabaseError) 1", printed)

    def test_the_folder_overrides_cline_honours(self):
        # https://github.com/cline/cline/blob/main/sdk/packages/shared/src/storage/paths.ts
        session(self.home, SID, [user(typed("hello")), reply(T + 1000, say("hi"))], manifest={}, base="elsewhere/data")
        db, _ = self.read("cline", env={"CLINE_DIR": os.path.join(self.home, "elsewhere")})
        self.assertEqual(self.rows(db, "select id from session"), [(SID,)])
        db.close()
        db, _ = self.read("cline", env={"CLINE_SESSION_DATA_DIR": os.path.join(self.home, "elsewhere/data/sessions")})
        self.assertEqual(self.rows(db, "select id from session"), [(SID,)])

    def test_none_of_the_three_on_this_machine(self):
        put(self.home, ".cline/data/settings/providers.json", {})
        db, printed = self.read("cline")
        self.assertIsNone(db)
        self.assertIn("Cline: skipped", printed)
