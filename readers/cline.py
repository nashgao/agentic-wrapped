#!/usr/bin/env python3
"""Cline, Roo Code and the old Kilo Code extension -> src_cline.sqlite

    python3 -m readers.cline        (from the folder that holds run.py)

Three tools that share one older file layout; Cline has since moved to a second one. A row's `harness` is
'cline', 'roo' or 'kilo' after the tool that wrote it. Nothing is ever written to their folders.

Current layout: Cline CLI 3.x, the newer bundle of the VS Code extension 4.x, the desktop app.
  ~/.cline/data, or $CLINE_DATA_DIR, or $CLINE_DIR/data
    sessions/<id>/<id>.json                 manifest: who started it, working directory, model, start and end
    sessions/<id>/<id>.messages.json        the conversation: text, tool_use and tool_result blocks, tokens per reply
    sessions/<id>/<agent>.messages.json     a child agent's conversation (<agent>__<task>.messages.json in a team)
    db/sessions.db                          only ever read, for when a child agent started and ended
    logs/hooks.jsonl                        exact times of prompts and tool calls, where Cline wrote it
  $CLINE_SESSION_DATA_DIR, $CLINE_DB_DATA_DIR and $CLINE_HOOKS_LOG_PATH move the three pieces, as they do in Cline.

Older layout: Cline up to 3.89 and the older bundle of 4.x, Roo Code (all versions, ended at 3.54), and the Kilo
Code extension from before it was rebuilt on opencode.
  <editor>/User/globalStorage/<extension>/tasks/<task id>/ui_messages.json      one record per event, each with `ts`
  <editor> is any folder under ~/Library/Application Support or ~/.config (Code, Code - Insiders, VSCodium, Cursor,
  Windsurf, ...) and the editors' remote servers (~/.vscode-server/data and the like). <extension> is
  saoudrizwan.claude-dev (Cline), rooveterinaryinc.roo-cline and its nightly (Roo Code), kilocode.kilo-code (Kilo).
  Also ~/.cline/data/tasks (Cline outside an editor), ~/.vscode-mock/global-storage/tasks (Roo's CLI), and
  ~/.kilocode/globalStorage/tasks with "kilo code.kilo-code"/tasks beside it (Kilo's old JetBrains plugin).
  Beside it: Cline's state/taskHistory.json and task_metadata.json, Roo's history_item.json and tasks/_index.json
  (working directory, parent task, mode), and api_conversation_history.json, read for the model and working
  directory that Roo and Kilo print into each request's <environment_details> block.

Writes src_cline.sqlite into the output folder (./out, or $WRAPPED_OUT) with the unified session / prompt /
tool_call / response tables that build.py merges. The file is recreated on every run.
With none of these folders holding a session the step is skipped: one line, no output file, exit status 0.

Times. The older layout dates every record. In the current one a reply carries `ts` and a prompt often does not.
A prompt takes, in this order: the time of its prompt_submit line in hooks.jsonl; its own `ts`; otherwise a bound,
which is the session's started_at for the first prompt and the following reply's time for a later one (the
session's ended_at if no reply followed). A recorded time later than the following reply gives way to that reply's.
A tool call takes its line in hooks.jsonl, else the time of the reply that made it. Durations come from
hooks.jsonl only. What still has no time is left out and counted.

Typed or not. Current layout: a session whose manifest says interactive false, or that an automation started, is
'dispatched' and its prompts are kind 'agent' (a one-shot `cline "..."` run is recorded the same way whoever ran
it). A child agent's file is a 'subagent' session. Text Cline put into the conversation itself (compaction
summaries, hook context, reminders, resume notices) is 'injected'; the <user_input> wrapper is taken off what was
typed, and a <user_command slash="x"> envelope becomes '/x'. Older layout: the task text and `user_feedback`
records are what a person typed; a Roo subtask (parentTaskId) is a 'subagent' session whose task text is 'agent'.

Tokens. tok_in is input without cached tokens. Current Cline counts cached tokens inside inputTokens, so they are
taken off. Older Cline already left them out. Roo counted them in from 3.29.5 (released 2025-11-01) and Kilo from
4.119.0 (2025-11-12); before that only for OpenAI-style requests. Their files name no version, so a request is
converted by its date.

Counted once. A Cline task resumed in the current layout is in both: the new copy starts with the old conversation,
its totals folded into one reply, and then a fixed notice. Everything up to that notice is dropped and what follows
is added to the task read from the older layout. Sessions Cline imported from another tool are left to that tool's
reader. Kilo's current extension and plugin import old tasks (Kilo's own, and Roo's) into kilo.db; the import
only reads the task folders and leaves them where they are. The files win: they hold the tokens, cost and model
of every request, where the imported copy holds zeros and the model "legacy". So old tasks are always read here,
and migrated() names the ids their imported copies carry, for the Kilo reader to leave out. A task carried on in
the new Kilo after the import has its later turns only in kilo.db: those are left out with the rest of that copy.

Not recorded: reasoning tokens and stop reasons anywhere; how long a reply took; in the older layout whether a tool
call worked or how long it ran, and for Roo and Kilo the provider and the version.

This reader has not been run on real sessions: it follows the tools' source code and their fixtures.

Python 3.9+, standard library only.
"""
import bisect
import collections
import glob
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone

import common


def env_path(name, default):
    return (os.environ.get(name) or "").strip() or default


CLINE = env_path("CLINE_DIR", os.path.join(common.HOME, ".cline"))
DATA = env_path("CLINE_DATA_DIR", os.path.join(CLINE, "data"))
SESSIONS = env_path("CLINE_SESSION_DATA_DIR", os.path.join(DATA, "sessions"))
INDEX = os.path.join(env_path("CLINE_DB_DATA_DIR", os.path.join(DATA, "db")), "sessions.db")
HOOKS = env_path("CLINE_HOOKS_LOG_PATH", os.path.join(DATA, "logs", "hooks.jsonl"))

EXTENSIONS = {"saoudrizwan.claude-dev": "cline", "rooveterinaryinc.roo-cline": "roo",
              "rooveterinaryinc.roo-code-nightly": "roo", "rooveterinaryinc.roo-code": "roo",
              "roovscode.roo-cline": "roo", "kilocode.kilo-code": "kilo"}
# From here on tokensIn includes cached tokens: the release that carried the change, in unix ms (UTC).
CACHE_IN_INPUT = {"roo": 1762025919000, "kilo": 1762972238000}

TEXT_CAP = 20000
ARG_CAP = 300
ERR_CAP = 200
TITLE_CAP = 120

ARG_KEYS = ("command", "commands", "regex", "query", "queries", "pattern", "url", "requests", "path", "file_path",
            "files", "paths", "batchFiles", "skill", "question", "task", "content", "mode")
SYNTHETIC = ("auto_compaction", "compaction_budget_emergency", "completion_reminder", "loop_detection_notice",
             "manual_compaction", "mistake_stop_notice", "recovery_notice", "compaction", "compaction_summary")
HIDDEN_ROLES = ("system", "status", "error")
RESUMED = ("Warning: this is a legacy conversation, which means tool names may have changed. "
           "Please use the most up-to-date tools you are aware of.")
ACT_APPROVED = "The user approved switching to act mode. Continue with the approved plan now."
TEAM_PREFIX = "spawn a team of agents for the following task:"
TOOL_RECORDS = ("tool", "command", "use_mcp_server", "browser_action_launch", "browser_action")
USAGE_RECORDS = ("deleted_api_reqs", "subagent_usage")  # Cline's totals for requests it no longer lists one by one
RE_SLASH = re.compile(r'\bslash="([^"]+)"')
RE_COMMAND = re.compile(r"/[A-Za-z][\w.:-]*(\s|$)")
RE_MODEL = re.compile(r"<model>([^<\n]{1,200})</model>")
RE_CWD = re.compile(r"# Current (?:Workspace|Working) Directory \(([^)\n]+)\) Files")

# ---------------------------------------------------------------- helpers


def clean(s):
    """Make a str safe for SQLite (lone surrogates from JSON escapes)."""
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return s.encode("utf-8", "replace").decode("utf-8")


def text_or_none(v):
    return clean(v) if isinstance(v, str) and v else None


def num(v):
    """A JSON number as an int SQLite can hold, else None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or abs(v) > 2 ** 62:
        return None
    return int(v)


def real(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or abs(v) > 1e300:
        return None
    return float(v)


def iso_ms(s):
    """'2026-04-22T17:42:10.123Z' -> unix ms. A time without a zone is read as UTC, which is what Cline writes."""
    if not isinstance(s, str) or not s:
        return None
    try:
        d = datetime.fromisoformat(s[:-1] + "+00:00" if s[-1] in "zZ" else s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return int(d.timestamp() * 1000)
    except (ValueError, OverflowError, OSError):
        return None


def when(v):
    return iso_ms(v) if isinstance(v, str) else num(v)


def load(path):
    """The JSON in a file. Cline rewrites its files in place, so a file caught half-written is read once more."""
    for attempt in (0, 1):
        try:
            with open(path, "rb") as fh:
                return json.load(fh)
        except ValueError:
            if attempt:
                raise
            time.sleep(0.05)


def load_dict(path):
    try:
        d = load(path)
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def listing(path):
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []


def first_line(s):
    s = s.strip().split("\n", 1)[0].strip() if isinstance(s, str) else ""
    return clean(s[:TITLE_CAP]) or None


def first_text(v):
    """A tool argument that may be a string, a list, or a list of {path} / {command, args} / {url} objects."""
    if isinstance(v, list) and v:
        v = v[0]
    if isinstance(v, dict):
        for key in ("command", "path", "url", "query"):
            if isinstance(v.get(key), str) and v[key]:
                args = v.get("args") if key == "command" and isinstance(v.get("args"), list) else ()
                return " ".join([v[key]] + [a for a in args if isinstance(a, str)])
        return ""
    return v if isinstance(v, str) else ""


def tool_arg(a):
    """Main argument of a tool call: the command, the query, the path."""
    if not isinstance(a, dict):
        return clean(a[:ARG_CAP]) if isinstance(a, str) and a else None
    for key in ARG_KEYS:
        v = first_text(a.get(key))
        if v:
            return clean(v[:ARG_CAP])
    return clean(json.dumps(a, ensure_ascii=False)[:ARG_CAP]) if a else None


def element(text, tag, last=False):
    """The first <tag ...>inner</tag> in text -> (attributes, inner, start, end), or None. Plain finds, no regex."""
    a = text.find("<" + tag)
    b = text.find(">", a) if a >= 0 else -1
    if b < 0:
        return None
    close = "</%s>" % tag
    c = text.rfind(close) if last else text.find(close, b)
    if c < b:
        return None
    return text[a + len(tag) + 1:b], text[b + 1:c], a, c + len(close)


def typed_text(raw):
    """What a person typed, out of what Cline stored. -> (text, it came in Cline's own wrapper, it is a slash command)

    Cline stores a prompt as <user_input mode="act">text</user_input>, with a <mode_notice> it wrote in front and
    attachments behind, and a slash command as <user_command slash="name">the command's own text</user_command>.
    """
    text = raw
    for _ in range(4):
        notice = element(text, "mode_notice")
        if notice is None:
            break
        text = text[:notice[2]] + text[notice[3]:]
    outer = element(text, "user_input", last=True)
    if outer is not None:
        text = outer[1]
    command = element(text, "user_command")
    name = RE_SLASH.search(command[0]) if command is not None else None
    if name is None:
        return text.strip(), outer is not None, False
    rest = (text[:command[2]] + " " + text[command[3]:]).strip()
    if name.group(1).lower() == "team":  # here the envelope holds the task itself, behind a fixed sentence
        body = command[1].strip()
        body = body[len(TEAM_PREFIX):].strip() if body.lower().startswith(TEAM_PREFIX) else body
        rest = (body + " " + rest).strip()
    return ("/%s %s" % (name.group(1), rest)).strip(), True, True


def blocks_text(blocks, sep=""):
    if isinstance(blocks, str):
        return blocks
    if isinstance(blocks, list):
        return sep.join(b["text"] for b in blocks
                        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))
    return ""


def top(counter):
    """Most common key; ties broken by first insertion."""
    best = None
    for k, v in counter.items():
        if best is None or v > counter[best]:
            best = k
    return best


class Sess:
    """One session on its way to the tables."""

    def __init__(self, harness, sid, path):
        self.harness, self.id, self.path = harness, clean(sid), clean(path)
        self.parent, self.root, self.origin = None, self.id, "typed"
        self.resumed = False  # it carries on a task from the older layout
        self.dir = self.title = self.agent = self.model = self.provider = self.profile = self.version = None
        self.t0 = self.t1 = None
        self.prompts = []  # [ts, kind, text]
        self.calls = []    # [ts, dur_ms, tool, ok, arg, err]
        self.resps = []    # [ts, model, provider, in, out, cache read, cache write, cost, stop, it is one reply]
        self.n_abort = self.n_compact = 0

    def seen(self, t):
        if t is None:
            return
        if self.t0 is None or t < self.t0:
            self.t0 = t
        if self.t1 is None or t > self.t1:
            self.t1 = t


# ---------------------------------------------------------------- the older layout: tasks/<id>/ui_messages.json

def environment(tdir):
    """What the <environment_details> blocks in the API history say. -> ([(time or None, model id)], directory)"""
    try:
        with open(os.path.join(tdir, "api_conversation_history.json"), "rb") as fh:
            raw = fh.read()
        if b"<environment_details>" not in raw:
            return [], None
        history = json.loads(raw)
    except (OSError, ValueError):
        return [], None
    models, cwd = [], None
    for m in history if isinstance(history, list) else ():
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        content = m.get("content")
        for part in [content] if isinstance(content, str) else content if isinstance(content, list) else ():
            text = part if isinstance(part, str) else part.get("text") if isinstance(part, dict) else None
            at = text.find("<environment_details>") if isinstance(text, str) else -1
            if at < 0:
                continue
            model = RE_MODEL.search(text, at)
            if model:
                models.append((num(m.get("ts")), clean(model.group(1).strip())))
            if cwd is None:
                found = RE_CWD.search(text, at)
                if found and not found.group(1).startswith("Primary: "):
                    cwd = clean(found.group(1))
    return models, cwd


def model_finder(models):
    """-> a function from a request's time to the model its environment block named."""
    dated = sorted(m for m in models if m[0] is not None)
    if dated:  # a request is logged just before the user turn that carries its environment block
        times = [m[0] for m in dated]
        return lambda t: dated[min(bisect.bisect_left(times, t), len(dated) - 1)][1]
    names = set(m[1] for m in models)
    only = names.pop() if len(names) == 1 else None
    return lambda t: only


def input_tokens(harness, t, info):
    """tokensIn without cached tokens, by the rule in the module docstring."""
    tin = num(info.get("tokensIn"))
    cached = (num(info.get("cacheWrites")) or 0) + (num(info.get("cacheReads")) or 0)
    cut = CACHE_IN_INPUT.get(harness)
    if tin is None or cut is None or not cached or tin < cached:
        return tin
    return tin - cached if t >= cut or info.get("apiProtocol") == "openai" else tin


def read_task(harness, tdir, sid, item, stats):
    """One task folder -> Sess. `item` is its entry in the tool's task list, {} when it has none."""
    path = os.path.join(tdir, "ui_messages.json")
    records = load(path)
    if not isinstance(records, list):
        raise TypeError("ui_messages.json is not a list")
    s = Sess(harness, sid, path)
    fork = harness != "cline"
    usage, version = [], None
    if fork:
        saved = load_dict(os.path.join(tdir, "history_item.json"))
        item = saved if saved.get("id") == sid else item
        s.parent = text_or_none(item.get("parentTaskId"))
        s.root = text_or_none(item.get("rootTaskId")) or s.parent or sid
        s.origin = "subagent" if s.parent else "typed"
        s.dir, s.agent, s.profile = (text_or_none(item.get(k)) for k in ("workspace", "mode", "apiConfigName"))
        models, cwd = environment(tdir)
        model_at = model_finder(models)
        s.dir = s.dir or cwd
    else:
        meta = load_dict(os.path.join(tdir, "task_metadata.json"))
        for u in meta.get("model_usage") if isinstance(meta.get("model_usage"), list) else ():
            if isinstance(u, dict) and num(u.get("ts")) is not None and isinstance(u.get("model_id"), str):
                usage.append((num(u["ts"]), clean(u["model_id"]), text_or_none(u.get("model_provider_id"))))
        usage.sort(key=lambda u: u[0])
        for e in meta.get("environment_history") if isinstance(meta.get("environment_history"), list) else ():
            if isinstance(e, dict) and isinstance(e.get("cline_version"), str):
                version = e["cline_version"]
        s.version = text_or_none(version)
        s.dir = text_or_none(item.get("cwdOnTaskInitialization")) or environment(tdir)[1]
        s.model = text_or_none(item.get("modelId"))
    s.title = first_line(item.get("task"))
    times = [u[0] for u in usage]

    for i, r in enumerate(records):
        t = num(r.get("ts")) if isinstance(r, dict) else None
        if t is None:
            stats["records without a time"] += 1
            continue
        s.seen(t)
        say, ask, text = r.get("say"), r.get("ask"), r.get("text")
        text = text if isinstance(text, str) else ""
        if say == "task" or (say == "text" and i == 0):  # Cline names the task text "task", Roo and Kilo "text"
            if text.strip():
                s.prompts.append([t, "agent" if s.parent else "user", text])
        elif say == "user_feedback":
            if text.strip():
                s.prompts.append([t, "user", text])
        elif say == "api_req_started" or say in USAGE_RECORDS:
            try:
                info = json.loads(text)
            except ValueError:
                info = None
            if not isinstance(info, dict):
                info = {}
            stop = info.get("cancelReason") if isinstance(info.get("cancelReason"), str) else None
            if not (stop or any(num(info.get(k)) is not None for k in ("tokensIn", "tokensOut", "cost"))):
                stats["requests that never got an answer"] += say == "api_req_started"
                continue
            if fork:
                model, provider = model_at(t), None
            else:
                mi = r.get("modelInfo") if isinstance(r.get("modelInfo"), dict) else {}
                at = bisect.bisect_right(times, t) - 1
                known = usage[at] if at >= 0 else (None, None, None)
                model = text_or_none(mi.get("modelId")) or known[1]
                provider = text_or_none(mi.get("providerId")) or (known[2] if model == known[1] else None)
            reply = say == "api_req_started"
            s.resps.append([t, model if reply else None, provider if reply else None, input_tokens(harness, t, info),
                            num(info.get("tokensOut")), num(info.get("cacheReads")), num(info.get("cacheWrites")),
                            real(info.get("cost")), text_or_none(stop) if reply else say, reply])
            s.n_abort += stop == "user_cancelled"
        elif say == "condense_context":  # Roo and Kilo: a summary replaced part of the conversation, at a price
            cc = r.get("contextCondense")
            if isinstance(cc, dict) and not r.get("partial"):
                s.n_compact += 1
                if real(cc.get("cost")):
                    s.resps.append([t, None, None, None, None, None, None, real(cc["cost"]), say, False])
        elif (ask in TOOL_RECORDS or say in TOOL_RECORDS) and not r.get("partial"):
            kind = ask if ask in TOOL_RECORDS else say
            tool, arg = kind, text.strip()[:ARG_CAP] or None
            if kind in ("tool", "use_mcp_server", "browser_action"):
                try:
                    a = json.loads(text)
                except ValueError:
                    a = None
                if isinstance(a, dict):
                    if kind == "use_mcp_server":
                        arg = "/".join(x for x in (a.get("serverName"), a.get("toolName") or a.get("uri"))
                                       if isinstance(x, str) and x)[:ARG_CAP] or None
                    elif kind == "browser_action":
                        arg = a.get("action") if isinstance(a.get("action"), str) else None
                    else:
                        if isinstance(a.get("tool"), str) and a["tool"]:
                            tool = a["tool"]
                        arg = tool_arg({k: v for k, v in a.items() if k != "tool"})
                        s.n_compact += tool == "summarizeTask"
            s.calls.append([t, None, clean(tool), None, clean(arg) if arg else None, None])
    return s


def editor_storage():
    """Every <editor>/User/globalStorage/<extension> on this machine. -> [(harness, folder)]"""
    bases = [os.path.join(common.HOME, "Library", "Application Support"),
             os.environ.get("XDG_CONFIG_HOME") or os.path.join(common.HOME, ".config"), os.environ.get("APPDATA")]
    patterns = [os.path.join(glob.escape(b), "*", "User", "globalStorage") for b in bases if b]
    patterns.append(os.path.join(glob.escape(common.HOME), ".*-server*", "data", "User", "globalStorage"))
    found = []
    for pattern in patterns:
        for ext in EXTENSIONS:
            found += [(EXTENSIONS[ext], p) for p in sorted(glob.glob(os.path.join(pattern, ext)))]
    return found


def task_folders():
    """Every task of the older layout on this machine. -> [(harness, storage folder, task id)]"""
    roots = [("cline", DATA)] + editor_storage()
    roots.append(("roo", os.path.join(common.HOME, ".vscode-mock", "global-storage")))
    plugin = os.path.join(common.HOME, ".kilocode", "globalStorage")
    roots += [("kilo", plugin), ("kilo", os.path.join(plugin, "kilo code.kilo-code"))]
    return [(harness, root, name) for harness, root in roots for name in listing(os.path.join(root, "tasks"))
            if os.path.isfile(os.path.join(root, "tasks", name, "ui_messages.json"))]


def task_list(harness, root):
    """The tool's own list of tasks in this folder, by id: where each ran, its title, its parent."""
    if harness == "cline":
        try:
            items = load(os.path.join(root, "state", "taskHistory.json"))
        except (OSError, ValueError):
            items = None
    else:
        items = load_dict(os.path.join(root, "tasks", "_index.json")).get("entries")
    return {i["id"]: i for i in items if isinstance(i, dict) and isinstance(i.get("id"), str)} \
        if isinstance(items, list) else {}


def migrated():
    """The session ids Kilo's import gives the Kilo and Roo tasks that this reader writes from their files.

    For the Kilo reader, which leaves those sessions out of what it reads from kilo.db. The import names a session
    "ses_migrated_" + the first 26 hex digits of sha1(key): the task id for Kilo's own tasks, "roo:" + the task
    id for Roo's. Task folders are listed and the start of each ui_messages.json is looked at, nothing is parsed:
    a task without that file, or whose file cannot be opened or does not start a JSON list, is not written by this
    reader and is not named here, so its imported copy stays. Never raises.
    """
    ids = set()
    try:
        for harness, root, name in task_folders():
            if harness == "cline":
                continue
            try:
                with open(os.path.join(root, "tasks", name, "ui_messages.json"), "rb") as fh:
                    head = fh.read(64)
            except OSError:
                continue
            if head.lstrip(b"\xef\xbb\xbf \t\r\n")[:1] == b"[":
                key = name if harness == "kilo" else "roo:" + name
                ids.add("ses_migrated_" + hashlib.sha1(key.encode("utf-8", "surrogatepass")).hexdigest()[:26])
    except Exception:  # an odd folder name or a storage error: name fewer sessions rather than stop the Kilo reader
        pass
    return ids


# ---------------------------------------------------------------- the current layout: sessions/<id>/

def read_hooks(stats):
    """hooks.jsonl -> ({(root session, agent, md5 of the prompt): its times in order}, {(root session, call id):
    [time, duration]}). Cline appends one line per prompt and per tool call unless its host brings its own hooks."""
    prompts, tools = collections.defaultdict(collections.deque), {}
    try:
        fh = open(HOOKS, "rb")
    except OSError:
        return prompts, tools
    with fh:
        for raw in iter(lambda: safe_line(fh, stats), b""):
            if b'"prompt_submit"' not in raw and b'"tool_call"' not in raw and b'"tool_result"' not in raw:
                continue
            try:
                d = json.loads(raw)
                if not isinstance(d, dict):
                    continue
                hook, t = d.get("hookName"), iso_ms(d.get("ts"))
                ctx = d.get("sessionContext")
                root = (ctx.get("rootSessionId") if isinstance(ctx, dict) else None) or d.get("taskId")
                if not isinstance(root, str):
                    continue
                if hook == "prompt_submit" and t is not None:
                    text = d["userPromptSubmit"]["prompt"]
                    agent = d.get("agent_id") if d.get("parent_agent_id") else None
                    prompts[(root, agent, hashlib.md5(text.encode("utf-8", "replace")).digest())].append(t)
                elif hook == "tool_call":
                    tools.setdefault((root, d["tool_call"]["id"]), [None, None])[0] = t
                elif hook == "tool_result":
                    rec = d["tool_result"]
                    call = tools.setdefault((root, rec["id"]), [when(rec.get("startedAt")), None])
                    call[1] = num(rec.get("durationMs"))
            except (ValueError, KeyError, TypeError, AttributeError):
                stats["hooks.jsonl lines that cannot be read"] += 1
    return prompts, tools


def safe_line(fh, stats):
    try:
        return fh.readline()
    except OSError:
        stats["hooks.jsonl stopped being readable part way"] += 1
        return b""


def read_index(stats):
    """sessions.db -> {child session id: (started, ended)}. The files hold everything else it has."""
    if not os.path.isfile(INDEX):
        return {}
    try:
        db = common.readonly(INDEX)
        try:
            return {r[0]: (iso_ms(r[1]), iso_ms(r[2])) for r in db.execute(
                "SELECT session_id, started_at, ended_at FROM sessions"
                " WHERE is_subagent OR parent_session_id IS NOT NULL")}
        finally:
            db.close()
    except sqlite3.Error as e:
        stats["sessions.db could not be read (%s)" % type(e).__name__] += 1
        return {}


def sdk_prompt(m, person):
    """A user message that is not a tool result -> (kind, text), or None when it holds no text."""
    meta = m.get("metadata") if isinstance(m.get("metadata"), dict) else {}
    text, wrapped, command = typed_text(blocks_text(m.get("content"), "\n"))
    if not text:
        return None
    if (meta.get("kind") in SYNTHETIC or meta.get("displayRole") in HIDDEN_ROLES or text.startswith("[TASK RESUMPTION]")
            or text == ACT_APPROVED or RESUMED in text or (meta.get("userRunSpan") == 0 and not wrapped)):
        return "injected", text
    return ("user" if person else "agent"), text


def read_messages(s, doc, start, end, hooks, agent, person, stats):
    """Fill a Sess from a messages file. `start` and `end` are the session's own times, where they are known."""
    prompts_at, tools_at = hooks
    msgs = [m for m in (doc.get("messages") if isinstance(doc.get("messages"), list) else ()) if isinstance(m, dict)]
    first = 0
    for i, m in enumerate(msgs):  # a task resumed from the older layout: its old conversation ends at this notice
        if m.get("role") == "user" and RESUMED in blocks_text(m.get("content")):
            first = i + 1
    stats["messages copied from an older task"] += first
    s.resumed = first > 0
    results = {}
    for m in msgs[first:]:
        for b in m.get("content") if m.get("role") == "user" and isinstance(m.get("content"), list) else ():
            if isinstance(b, dict) and b.get("type") == "tool_result":
                results[b.get("tool_use_id")] = b
    waiting = []  # prompts still without a time: [text, kind, logged or own time]
    opened = s.resumed  # nothing has been said yet, so the next prompt is the one the session started with

    def settle(bound, reply=True):
        for text, kind, t in waiting:
            t = bound if t is None or (reply and t > bound) else t
            if t is None:
                stats["prompts without a time"] += 1
                continue
            s.seen(t)
            s.prompts.append([t, kind, text])
        del waiting[:]

    for m in msgs[first:]:
        meta = m.get("metadata") if isinstance(m.get("metadata"), dict) else {}
        if meta.get("displayOnly") is True:
            continue
        t, content = num(m.get("ts")), m.get("content")
        if m.get("role") == "user":
            if any(isinstance(b, dict) and b.get("type") == "tool_result"
                   for b in (content if isinstance(content, list) else ())):
                continue
            found = sdk_prompt(m, person)
            if found is None:
                continue
            if meta.get("kind") in ("compaction", "compaction_summary"):
                s.n_compact += 1
            digest = hashlib.md5(blocks_text(content).encode("utf-8", "replace")).digest()
            logged = prompts_at.get((s.root, agent, digest))
            at = logged.popleft() if logged else None
            waiting.append([found[1], found[0], at if at is not None else t if t is not None or opened else start])
            opened = True
        elif m.get("role") == "assistant":
            opened = True
            if t is None:
                stats["replies without a time"] += 1
                continue
            settle(t)
            s.seen(t)
            mi = m.get("modelInfo") if isinstance(m.get("modelInfo"), dict) else {}
            u = m.get("metrics") if isinstance(m.get("metrics"), dict) else {}
            tin, cr, cw = num(u.get("inputTokens")), num(u.get("cacheReadTokens")), num(u.get("cacheWriteTokens"))
            if tin is not None and tin >= (cr or 0) + (cw or 0):  # inputTokens is the whole prompt, cached part too
                tin -= (cr or 0) + (cw or 0)
            s.resps.append([t, text_or_none(mi.get("id")), text_or_none(mi.get("provider")), tin,
                            num(u.get("outputTokens")), cr, cw, real(u.get("cost")), None, True])
            for b in content if isinstance(content, list) else ():
                if not isinstance(b, dict) or b.get("type") != "tool_use":
                    continue
                logged = tools_at.get((s.root, b.get("id"))) if isinstance(b.get("id"), str) else None
                at, dur = logged if logged else (None, None)
                res = results.get(b.get("id"))
                ok = None if res is None or not isinstance(res.get("is_error"), bool) else 0 if res["is_error"] else 1
                err = None
                if ok == 0:
                    out = res.get("content")
                    err = clean((blocks_text(out) if isinstance(out, (str, list)) else json.dumps(out))[:ERR_CAP])
                s.seen(at)
                s.calls.append([at if at is not None else t, dur, text_or_none(b.get("name")) or "?", ok,
                                tool_arg(b.get("input")), err])
    settle(end, reply=False)


def read_session(sdir, hooks, index, stats):
    """One session folder -> [Sess]: the lead conversation and one per child agent's file."""
    sid = os.path.basename(sdir)
    names = [n for n in listing(sdir) if n.endswith(".messages.json")]
    lead = sid + ".messages.json"
    manifest = load_dict(os.path.join(sdir, sid + ".json"))
    meta = manifest.get("metadata") if isinstance(manifest.get("metadata"), dict) else {}
    out = []
    names = ([lead] if lead in names else []) + [n for n in names if n != lead]
    for name in names:
        path = os.path.join(sdir, name)
        try:
            doc = load(path)
            if not isinstance(doc, dict):
                raise TypeError("messages file is not an object")
            origin = doc.get("origin") if isinstance(doc.get("origin"), dict) else {}
            history = meta.get("sessionHistoryOrigin") if isinstance(meta.get("sessionHistoryOrigin"), dict) else {}
            if "import" in (origin.get("mode"), history.get("mode")):  # another tool's session, copied into Cline
                stats["sessions imported from another tool"] += name == names[0]
                continue
            child = name != lead or doc.get("agent") in ("subagent", "teammate")
            stem = name[:-len(".messages.json")]
            own = sid if name == lead else text_or_none(doc.get("sessionId")) or "%s__%s" % (sid, stem)
            s = Sess("cline", own, path)
            s.root = sid
            s.dir = text_or_none(manifest.get("cwd")) or text_or_none(manifest.get("workspace_root"))
            s.model, s.provider = text_or_none(manifest.get("model")), text_or_none(manifest.get("provider"))
            s.version = text_or_none(origin.get("version")) or text_or_none(history.get("version"))
            if child:
                s.origin = "subagent"
                s.parent = (text_or_none(origin.get("parentThreadId")) or sid) if name != lead else None
                s.agent = text_or_none(origin.get("subagent")) or stem.split("__")[0]
                start, end = index.get(s.id, (None, None))
            else:
                automated = "automation" in (origin.get("mode"), history.get("mode")) or origin.get("trigger") \
                    or history.get("trigger")
                s.origin = "subagent" if manifest.get("source") == "subagent" else \
                    "dispatched" if manifest.get("interactive") is False or automated else "typed"
                s.title = first_line(meta.get("title"))
                start, end = iso_ms(manifest.get("started_at")), iso_ms(manifest.get("ended_at"))
            read_messages(s, doc, start, end, hooks, s.agent if name != lead else None, s.origin == "typed", stats)
            if name == lead and not (s.prompts or s.resumed) and start is not None \
                    and isinstance(manifest.get("prompt"), str):
                text = typed_text(manifest["prompt"])[0]  # the run ended before the conversation was saved
                if text:
                    s.prompts.append([start, "user" if s.origin == "typed" else "agent", text])
            if s.prompts or s.resps or s.calls:  # the session's own start and end count once something happened
                s.seen(start)
                s.seen(end)
            if child and s.prompts:
                s.title = first_line(s.prompts[0][2])
            out.append(s)
        except Exception as e:  # count and leave out the file rather than abort the whole run
            stats["files that failed to read (%s)" % type(e).__name__] += 1
    return out


# ---------------------------------------------------------------- rows

def rows(s):
    """-> (session row, prompt rows, tool rows, response rows)"""
    prompts, n_user = [], 0
    for ts, kind, text in s.prompts:
        if kind == "user":
            kind = "command" if RE_COMMAND.match(text.lstrip()) else "typed"
        n_user += kind != "injected"
        prompts.append((s.harness, s.id, ts, s.dir, kind, clean(text[:TEXT_CAP]), len(text), "transcript"))
    tools = [(s.harness, s.id, ts, dur, tool, ok, arg, err) for ts, dur, tool, ok, arg, err in s.calls]
    models, providers = collections.Counter(), collections.Counter()
    tok, cost, replies, resps = [None] * 4, None, 0, []
    for ts, model, provider, tin, tout, cr, cw, usd, stop, reply in s.resps:
        for k, v in enumerate((tin, tout, cr, cw)):
            if v is not None:
                tok[k] = (tok[k] or 0) + v
        if usd is not None:
            cost = (cost or 0.0) + usd
        replies += reply
        if model:
            models[model] += 1
        if provider:
            providers[provider] += 1
        resps.append((s.harness, s.id, ts, None, model, provider, None, tin, tout, None, cr, cw, usd, stop))
    try:
        size = os.path.getsize(s.path)
    except OSError:
        size = None
    tok = [v if v is None or abs(v) < 2 ** 62 else None for v in tok]
    session = (s.harness, s.id, s.parent, s.root, s.origin, s.dir, s.title, s.agent, top(models) or s.model,
               top(providers) or s.provider, None, s.profile, s.version, s.t0, s.t1,
               n_user, replies, len(tools), sum(1 for c in s.calls if c[3] == 0), tok[0], tok[1], None, tok[2], tok[3],
               cost, s.n_compact, s.n_abort, size, s.path)
    return session, prompts, tools, resps


def main():
    t_run = time.time()
    stats = collections.Counter()
    tasks = task_folders()
    folders = [f for f in (os.path.join(SESSIONS, n) for n in listing(SESSIONS))
               if any(n.endswith(".messages.json") for n in listing(f))]
    if not tasks and not folders:
        common.skipped("cline", "no sessions in %s and no Cline, Roo Code or Kilo Code tasks in the editors' "
                                "extension storage" % SESSIONS)

    done = collections.OrderedDict()  # (harness, id) -> Sess
    lists = {}
    for harness, root, name in tasks:
        if (harness, name) in done:
            stats["tasks kept in two folders, read once"] += 1
            continue
        if (harness, root) not in lists:
            lists[(harness, root)] = task_list(harness, root)
        item = lists[(harness, root)].get(name) or {}
        try:
            s = read_task(harness, os.path.join(root, "tasks", name), name, item, stats)
        except Exception as e:  # count and leave out the file rather than abort the whole run
            stats["files that failed to read (%s)" % type(e).__name__] += 1
            continue
        if s.t0 is None:
            stats["tasks without a dated record"] += 1
            continue
        done[(harness, name)] = s

    hooks = read_hooks(stats) if folders else ({}, {})
    index = read_index(stats) if folders else {}
    for folder in folders:
        for s in read_session(folder, hooks, index, stats):
            old = done.get(("cline", s.id))
            if s.t0 is None:
                stats["sessions without a dated record"] += old is None
            elif old is None:
                done[("cline", s.id)] = s
            elif s.resumed and old.path.endswith("ui_messages.json"):
                stats["tasks carried on in the current layout, joined to the older copy"] += 1
                old.prompts += s.prompts
                old.calls += s.calls
                old.resps += s.resps
                old.n_compact += s.n_compact
                old.seen(s.t0)
                old.seen(s.t1)
                old.version = s.version or old.version
            else:
                stats["sessions repeating an id"] += 1

    db = common.fresh("cline")
    for s in done.values():
        session, prompts, tools, resps = rows(s)
        db.execute("INSERT INTO session VALUES(%s)" % ",".join("?" * 29), session)
        db.executemany("INSERT INTO prompt VALUES(?,?,?,?,?,?,?,?)", prompts)
        db.executemany("INSERT INTO tool_call VALUES(?,?,?,?,?,?,?,?)", tools)
        db.executemany("INSERT INTO response VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", resps)
    db.commit()

    one = lambda sql, *a: db.execute(sql, a).fetchone()[0]
    by = dict(db.execute("SELECT harness, count(*) FROM session GROUP BY 1"))
    print("cline: %d session folders in %s, %d task folders in the older layout, in %.1fs" % (
        len(folders), SESSIONS, len(tasks), time.time() - t_run))
    print("  " + "  ".join("%s %d" % (tbl, one("SELECT count(*) FROM %s" % tbl))
                           for tbl in ("session", "prompt", "tool_call", "response"))
          + "  (%s)" % ", ".join("%s %d" % (h, by[h]) for h in ("cline", "roo", "kilo") if h in by))
    origins = dict(db.execute("SELECT origin, count(*) FROM session WHERE t_start>=? AND t_start<? GROUP BY 1",
                              (common.Y0, common.Y1)))
    print("  in %d: %d sessions started (%s), %d prompts typed" % (
        common.YEAR, sum(origins.values()),
        ", ".join("%s %d" % (o, origins[o]) for o in ("typed", "dispatched", "subagent") if o in origins),
        one("SELECT count(*) FROM prompt WHERE kind IN ('typed','command') AND ts>=? AND ts<?", common.Y0, common.Y1)))
    notes = ["%s %d" % (k, v) for k, v in sorted(stats.items()) if v]
    if notes:
        print("  left out or joined: " + ", ".join(notes))
    db.close()
    print("  wrote %s" % os.path.join(common.OUT, "src_cline.sqlite"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
