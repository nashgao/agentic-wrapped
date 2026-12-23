#!/usr/bin/env python3
"""Droid -> src_droid.sqlite

    python3 -m readers.droid        (from the folder that holds run.py)

Reads what Factory's Droid leaves under ~/.factory, or under $FACTORY_HOME_OVERRIDE/.factory (the variable Droid
itself reads in place of the home folder), and never writes there. The CLI and the desktop app run the same
program and share the folder:
  sessions/<project key>/<session id>.jsonl           one transcript per session; the key is the working
                                                      directory with every / turned into -
  sessions/<project key>/<session id>.settings.json   the session's model, tags and running token totals
  sessions/<session id>.jsonl, .settings.json         the same pair, flat, as older releases stored it
A session found in two files (flat and in a project folder, or a whole copy beside one that was cut off) is read
from the copy with more messages.

Writes src_droid.sqlite into the output folder (./out, or $WRAPPED_OUT) with the unified session / prompt /
tool_call / response tables that build.py merges. The file is recreated on every run.
With no transcript on this machine the step is skipped: one line, no output file, exit status 0.

Factory publishes no file format. What follows comes from the schemas in Factory's own TypeScript SDK (0.12.0)
and Sessions API reference, from four transcripts of Droid 0.231 that another reader publishes as test data, and
from community readers written against Droid 0.171 to 1.x. tests/test_droid.py has the links.

A transcript is JSON lines:
  session_start        the first line: id, title, cwd, version (a format number, 2 in the files seen; a release
                       string in some readers' notes: kept as text either way). callingSessionId and
                       callingToolUseId are set on a session that a Task call, a mission or a workstream started.
                       parent and forkedAtMessageId are set on a fork: the session it was copied from and the
                       last message of the copy. The line has no time.
  message              id, timestamp (RFC 3339) and the message: role, content (text, or blocks: text, thinking,
                       tool_use, tool_result, image, document), and, when Droid set them, visibility, modelId,
                       reasoningEffort, apiProvider, userMessageSource, systemNotice and the hook fields
  compaction_state     a compaction; counted
  agent_turn_outcome   how a turn ended; reason "cancelled" is counted as an abort. The line has no time.
Other line types and unknown keys are passed over.

What counts as a prompt. A message with role "user" is a prompt unless Droid marks it otherwise:
  - it carries a tool_result block: that is a tool's answer, and any text beside it is 'injected'
  - visibility "llm_only" (context Droid wrote for the model; its id starts with "context-") or "user_only"
    (hook rows, notices, rename notices), systemNotice, sessionRename, a hook row, an AskUser answer or receipt
    (by id), the output of a ! shell command ({"type":"bash_result", ...}): 'injected', or left out when empty
  - the blocks Droid hides from its own transcript view (<system-reminder>, <system-notification>, the
    delegation and chat-thread tags) are cut out of the text; a message with nothing left is 'injected'
Who wrote a prompt is read from userMessageSource when the message has one: the terminal UI, the desktop, web
and phone apps and the chat integrations are a person ('typed', or 'command' when the text starts with /);
droid exec, the Agent Client Protocol, the SDK, the API and automations are a program ('agent'), and so are
messages marked literalText or carrying a sender. An unmarked prompt follows its session: 'agent' in a subagent's
session and in one the settings tag "exec" (droid exec writes that tag, and does not mark its prompts),
'typed' otherwise.

Origin. 'subagent' when session_start has callingSessionId, or the settings carry the "subagent" tag (the tag's
own callingSessionId, else `parent`, is then the link); 'typed' when any prompt came from a person's surface;
'dispatched' with the "exec" tag or a prompt from a program; 'unknown' with no prompt; else 'typed'. A fork is
its own top-level session: the messages up to forkedAtMessageId are the parent's and are read there, not here.
Where a fork names its parent and that message is not in it, the messages whose ids the parent's transcript
also holds are the copied ones.

Tokens exist only as running totals for the whole session, in settings.json. `tokenUsage` holds the session's
own calls and `inclusiveTokenUsage` the same with its subagents added, so only `tokenUsage` is read (the
inclusive figure is the fallback when it is missing and no child is listed). inputTokens excludes cached input.
outputTokens includes thinkingTokens, so tok_out = outputTokens - thinkingTokens and tok_reason =
thinkingTokens; where thinkingTokens is the larger the two cannot be nested and both are kept as written. The
totals go on the session row and on the session's last reply row, every other reply has no tokens. Totals of
all zeros are what Droid writes before it has counted a call: stored as unknown. Totals marked tokenCountsScope
"byok_only" cover only the calls made with the organisation's own provider keys: stored as written, and the
sessions are counted in the closing lines.

The working directory is session_start's cwd (lastCwd where an older file has no cwd), never the folder name.
A reply's model is its own modelId, else the model in settings.json, which is whatever was selected last. A
subagent's `agent` is the subagent_type of the Task call that callingToolUseId names in its parent.

What Droid does not record: tokens, a stop reason or a duration per reply; a duration per tool call (the gap
from the call's message to its result's message is used); a cost in money (factoryCredits is Factory's own
unit and is not read); when a session was opened (the first dated line stands for it). A message without a
time of its own takes the time of the line before it, which it cannot precede; with none before it, it is left
out and counted. A session without one dated line is left out.

This reader has not been run on a real machine's sessions: the one it was written on has none. The only real
files it has read are the four published Droid 0.231 transcripts named above.

Python 3.9+, standard library only.
"""
import calendar
import collections
import glob
import json
import os
import re
import sys
import time

import common

HARNESS = "droid"
FACTORY = os.path.join(os.path.expanduser(os.environ.get("FACTORY_HOME_OVERRIDE") or common.HOME), ".factory")
SESSIONS = os.path.join(FACTORY, "sessions")

TEXT_CAP = 20000
ARG_CAP = 300
ERR_CAP = 200
TITLE_CAP = 300  # droid exec and Task use the whole prompt as the title

# userMessageSource: the surface a user message was sent from
PEOPLE = frozenset(("cli_tui", "desktop", "web", "ios", "slack", "jira", "linear", "microsoft-teams", "google-chat",
                    "imessage"))
PROGRAMS = frozenset(("cli_exec", "cli_acp", "sessions_api", "api", "sdk", "automation", "readiness-remediation",
                      "readiness-evaluation", "wiki-generation", "wiki-ci-setup"))
# blocks of a user message that Droid's own transcript view leaves out
HIDDEN = tuple(("<%s>" % tag, "</%s>" % tag) for tag in (
    "system-reminder", "system-notification", "remote-delegation-instructions", "user-delegation-instructions",
    "slack-thread", "slack-image-manifest", "teams-conversation"))
NOT_TYPED_IDS = ("context-", "ask-user-answer:", "ask-user-receipt:")
BASH_RESULT = '{"type":"bash_result",'
PENDING = "__TOOL_RESULT_PENDING__"  # stands in for a result that has not arrived
USAGE = ("inputTokens", "outputTokens", "thinkingTokens", "cacheReadTokens", "cacheCreationTokens")
ARG_KEYS = ("command", "file_path", "pattern", "query", "url", "skill", "directory_path", "path", "folder", "title",
            "description", "prompt")
RE_TIME = re.compile(r"(\d{4})-(\d\d)-(\d\d)[Tt ](\d\d):(\d\d):(\d\d)(?:\.(\d+))?(?:([Zz])|([+-])(\d\d):?(\d\d))$")

# ---------------------------------------------------------------- helpers


def clean(s):
    """Make a str safe for SQLite (lone surrogates from JSON escapes)."""
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return s.encode("utf-8", "replace").decode("utf-8")


def when(v):
    """A line's time in unix ms: RFC 3339 with its zone, as Droid writes it, or a unix number. Else None."""
    if isinstance(v, str):
        m = RE_TIME.match(v.strip())
        if m is None:
            return None
        y, mo, d, h, mi, s, frac, _, sign, zh, zm = m.groups()
        try:
            t = calendar.timegm((int(y), int(mo), int(d), int(h), int(mi), int(s))) * 1000
        except (ValueError, OverflowError):
            return None
        if sign:
            t -= (1 if sign == "+" else -1) * (int(zh) * 60 + int(zm)) * 60000
        return t + int((frac or "0")[:3].ljust(3, "0"))
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if 1e11 <= v < 1e14:
            return int(v)
        if 1e9 <= v < 1e11:
            return int(v * 1000)
    return None


def blocks(content):
    """A message's content as blocks: plain text becomes one text block."""
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    if isinstance(content, str) and content:
        return [{"type": "text", "text": content}]
    return []


def text_of(bl):
    return "\n".join(b["text"] for b in bl if b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"])


def shown(text):
    """A user message as Droid shows it: without the blocks wrapped in its hidden tags."""
    for start, end in HIDDEN:
        if start not in text:
            continue
        out, cursor = [], 0
        while True:
            a = text.find(start, cursor)
            b = text.find(end, a + len(start)) if a >= 0 else -1
            if b < 0:
                break
            out.append(text[cursor:text.rfind(start, cursor, b)])
            cursor = b + len(end)
        out.append(text[cursor:])
        text = "".join(out)
    return text.strip()


def field(rec, msg, key):
    """A marker of a message: Droid writes them inside `message`; the line itself is looked at as well."""
    v = msg.get(key)
    return rec.get(key) if v is None else v


def tool_arg(a):
    """Main argument of a tool call: the command, the path, the query."""
    if not isinstance(a, dict):
        return a[:ARG_CAP] if isinstance(a, str) and a else None
    if isinstance(a.get("subagent_type"), str):  # Task
        return ("%s: %s" % (a["subagent_type"], a.get("description") or ""))[:ARG_CAP]
    if isinstance(a.get("patterns"), list):  # Glob
        return " ".join(p for p in a["patterns"] if isinstance(p, str))[:ARG_CAP] or None
    for key in ARG_KEYS:
        v = a.get(key)
        if isinstance(v, str) and v:
            return v[:ARG_CAP]
    return json.dumps(a, ensure_ascii=False)[:ARG_CAP] if a else None


def top(counter):
    """Most common key; ties broken by first insertion."""
    best = None
    for k, v in counter.items():
        if best is None or v > counter[best]:
            best = k
    return best


def read_settings(path):
    """The settings file beside a transcript. -> (dict, False when it is there and cannot be read)"""
    try:
        with open(path[:-len(".jsonl")] + ".settings.json", "rb") as fh:
            d = json.load(fh)
    except FileNotFoundError:
        return {}, True
    except (OSError, ValueError, RecursionError):
        return {}, False
    return (d, True) if isinstance(d, dict) else ({}, False)


def tokens(st):
    """-> (in, out, reasoning, cache read, cache write) of the session's own calls, None where there is no number."""
    u = st.get("tokenUsage")
    if not isinstance(u, dict):
        # with no child session listed, the figure that adds the children in is the session's own
        u = None if st.get("childInclusiveTokenUsageBySessionId") else st.get("inclusiveTokenUsage")
        if not isinstance(u, dict):
            return (None,) * 5
    n = [u.get(k) for k in USAGE]
    n = [int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None for v in n]
    if not any(n):
        return (None,) * 5
    if n[1] is not None and n[2] is not None and n[2] <= n[1]:
        n[1] -= n[2]
    return tuple(n)


# ---------------------------------------------------------------- one transcript

class Log:
    """What one transcript says, before it is known which copy of the session is kept."""

    def __init__(self, path):
        self.path = path
        self.sid = self.cwd = self.title = self.version = None
        self.calling = self.calling_tool = self.fork_of = self.fork_at = None
        self.started = self.cut = False
        self.bad = self.undated = self.inherited = 0
        self.forget()

    def forget(self):
        self.t0 = self.t1 = None
        self.n_msg = self.n_abort = self.n_compact = 0
        self.prompts = []  # [ts, 'person' | 'program' | 'injected' | None, text, chars]
        self.calls = {}    # tool_use id -> [ts, tool, arg, dur_ms, ok, err]
        self.resps = []    # [ts, model, provider, effort]
        self.tasks = {}    # tool_use id of a Task call -> the subagent it asked for

    def seen(self, t):
        if self.t0 is None or t < self.t0:
            self.t0 = t
        if self.t1 is None or t > self.t1:
            self.t1 = t

    def used(self):
        return bool(self.resps or self.calls or any(p[1] != "injected" for p in self.prompts))


def head(log, d):
    """The session_start line. A later one (a rename rewrites the title) only renames."""
    title = d.get("title") or d.get("sessionTitle")
    if isinstance(title, str) and title:
        log.title = title
    if log.started:
        return
    log.started = True
    for name, key in (("sid", "id"), ("cwd", "cwd"), ("calling", "callingSessionId"),
                      ("calling_tool", "callingToolUseId"), ("fork_of", "parent"), ("fork_at", "forkedAtMessageId")):
        v = d.get(key)
        if isinstance(v, str) and v:
            setattr(log, name, v)
    if log.cwd is None and isinstance(d.get("lastCwd"), str) and d["lastCwd"]:
        log.cwd = d["lastCwd"]
    v = d.get("version")
    if isinstance(v, (int, str)) and not isinstance(v, bool) and v != "":
        log.version = str(v)


def reply(log, t, mid, msg, again):
    """An assistant message: one model reply, and the tool calls it made."""
    if msg.get("visibility") == "user_only":  # a row of the transcript view, not something the model said
        return
    for i, b in enumerate(blocks(msg.get("content"))):
        if b.get("type") != "tool_use":
            continue
        key = b.get("id")
        if not isinstance(key, str) or not key:
            if again:
                continue
            key = (mid, i, len(log.calls))
        if key in log.calls:
            continue
        name = b.get("name") if isinstance(b.get("name"), str) and b.get("name") else "?"
        arg = tool_arg(b.get("input"))
        log.calls[key] = [t, name, clean(arg) if arg else None, None, None, None]
        if isinstance(b.get("input"), dict) and isinstance(b["input"].get("subagent_type"), str):
            log.tasks[key] = b["input"]["subagent_type"]
    if again:
        return
    model, provider, effort = msg.get("modelId"), msg.get("apiProvider"), msg.get("reasoningEffort")
    log.resps.append([t, model if isinstance(model, str) and model else None,
                      provider if isinstance(provider, str) and provider else None,
                      effort if isinstance(effort, str) and effort else None])


def said(log, t, d, mid, msg, again):
    """A message that is not the model's: tool results, a prompt, or text Droid put in."""
    bl = blocks(msg.get("content"))
    answered = False
    for b in bl:
        if b.get("type") != "tool_result":
            continue
        answered = True
        key = b.get("tool_use_id")
        if not isinstance(key, str):
            key = b.get("toolUseId")
        c = log.calls.get(key) if isinstance(key, str) else None
        if c is None or c[4] is not None or b.get("content") == PENDING:
            continue
        c[3] = max(0, t - c[0])
        c[4] = 0 if b.get("is_error") else 1
        if not c[4]:
            c[5] = clean(text_of(blocks(b.get("content")))[:ERR_CAP]) or None
    if again or msg.get("role") != "user":
        return
    text = text_of(bl)
    if not text.strip():
        return
    who, typed = "injected", ""
    if not (answered or msg.get("visibility") in ("llm_only", "user_only") or field(d, msg, "systemNotice") is True
            or field(d, msg, "sessionRename") is not None or field(d, msg, "hookEventName")
            or (isinstance(mid, str) and mid.startswith(NOT_TYPED_IDS))
            or (text.startswith(BASH_RESULT) and text.endswith("}"))):
        typed = shown(text)
    if typed:
        text = typed
        source = field(d, msg, "userMessageSource")
        source = source if isinstance(source, str) else None
        if source in PROGRAMS or field(d, msg, "literalText") is True or isinstance(field(d, msg, "sender"), dict):
            who = "program"
        else:
            who = "person" if source in PEOPLE else None
    log.prompts.append([t, who, clean(text[:TEXT_CAP]), len(text)])


def message_ids(path):
    """The id of every message in a transcript."""
    ids = set()
    with open(path, "rb") as fh:
        for raw in fh:
            if b'"message"' not in raw:
                continue
            try:
                d = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            if isinstance(d, dict) and d.get("type") == "message" and isinstance(d.get("id"), str):
                ids.add(d["id"])
    return ids


def scan(path, theirs=frozenset()):
    """One transcript: a session_start line, then one JSON object per line with `type`.
    `theirs`: message ids of the session this one was forked from; those messages are left to it."""
    log = Log(path)
    ids = set()
    with open(path, "rb") as fh:
        for raw in fh:
            if not raw.strip():
                continue
            try:
                d = json.loads(raw)
            except (ValueError, RecursionError):
                log.bad += 1
                continue
            if not isinstance(d, dict):
                log.bad += 1
                continue
            typ = d.get("type")
            if typ == "session_start":
                head(log, d)
                continue
            t = when(d.get("timestamp"))
            mid = d.get("id") if isinstance(d.get("id"), str) and d.get("id") else None
            if typ == "message" and mid in theirs:
                log.inherited += 1
                continue
            if t is not None:
                log.seen(t)
            if typ == "message":
                msg = d.get("message")
                if not isinstance(msg, dict):
                    continue
                if t is None:
                    t = log.t1  # the line before it: this one cannot be earlier
                    if t is None:
                        log.undated += 1
                        continue
                again = mid in ids  # Droid reads a message id once, the first time
                if mid is not None and not again:
                    ids.add(mid)
                    log.n_msg += 1
                if msg.get("role") == "assistant":
                    reply(log, t, mid, msg, again)
                else:
                    said(log, t, d, mid, msg, again)
                if mid is not None and mid == log.fork_at and not log.cut:
                    log.cut = True  # everything so far was copied from the session this one forked
                    log.inherited = log.n_msg
                    log.forget()
            elif typ == "compaction_state":
                log.n_compact += 1
            elif typ == "agent_turn_outcome":
                if d.get("reason") == "cancelled":
                    log.n_abort += 1
    return log


# ---------------------------------------------------------------- rows

def rows_of(log, st, sid, parent, root, tags, agent):
    """-> (session row, prompt rows, tool_call rows, response rows)"""
    marks = set(p[1] for p in log.prompts)
    if parent or "subagent" in tags:
        origin = "subagent"
    elif "person" in marks:
        origin = "typed"
    elif "exec" in tags or "program" in marks:
        origin = "dispatched"
    else:
        origin = "typed" if None in marks else "unknown"
    by_program = origin in ("subagent", "dispatched") or "exec" in tags
    prompts, n_user = [], 0
    for ts, who, text, chars in log.prompts:
        if who == "injected":
            kind = "injected"
        elif who == "program" or (who is None and by_program):
            kind = "agent"
        else:
            kind = "command" if text.lstrip().startswith("/") else "typed"
        n_user += kind != "injected"
        prompts.append((HARNESS, sid, ts, log.cwd, kind, text, chars, "transcript"))

    calls, n_err = [], 0
    for ts, tool, arg, dur, ok, err in log.calls.values():
        n_err += ok == 0
        calls.append((HARNESS, sid, ts, dur, clean(tool), ok, arg, err))

    say = lambda key: st.get(key) if isinstance(st.get(key), str) and st.get(key) else None
    tok = tokens(st)
    models, providers, efforts = collections.Counter(), collections.Counter(), collections.Counter()
    resps = []
    for n, (ts, model, provider, effort) in enumerate(log.resps):
        model, provider, effort = model or say("model"), provider or say("providerLock"), effort or say("reasoningEffort")
        for counter, v in ((models, model), (providers, provider), (efforts, effort)):
            if v:
                counter[v] += 1
        last = tok if n == len(log.resps) - 1 else (None,) * 5  # the session's totals, on its last reply only
        resps.append((HARNESS, sid, ts, None, model, provider, effort, last[0], last[1], last[2], last[3], last[4],
                      None, None))
    try:
        size = os.path.getsize(log.path)
    except OSError:
        size = None
    session = (
        HARNESS, sid, parent, root, origin, log.cwd, clean(log.title[:TITLE_CAP]) if log.title else None, agent,
        top(models) or say("model"), top(providers) or say("providerLock"), top(efforts) or say("reasoningEffort"),
        None, log.version, log.t0, log.t1, n_user, len(resps), len(calls), n_err,
        tok[0], tok[1], tok[2], tok[3], tok[4], None, log.n_compact, log.n_abort, size, log.path,
    )
    return session, prompts, calls, resps


def main():
    t_run = time.time()
    paths = sorted(glob.glob(os.path.join(glob.escape(SESSIONS), "*.jsonl"))
                   + glob.glob(os.path.join(glob.escape(SESSIONS), "*", "*.jsonl")))
    if not paths:
        common.skipped(HARNESS, "no session transcripts in %s" % SESSIONS)

    errors = collections.Counter()
    bad = empty = unused = repeated = undated = n_inherited = 0
    kept = {}  # session id -> (how complete this copy is, Log)
    for path in paths:
        try:
            log = scan(path)
        except Exception as e:  # count and leave out the file rather than abort the whole run
            errors[type(e).__name__] += 1
            continue
        bad += log.bad
        undated += log.undated
        if log.t0 is None and not log.inherited:
            empty += 1
            continue
        if not log.used():  # a fork nobody wrote into is one of these
            unused += 1
            n_inherited += log.inherited
            continue
        sid = log.sid or os.path.basename(path)[:-len(".jsonl")]
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        # of two copies of a session keep the fuller one; of two alike, the one in a project folder
        rank = (log.n_msg, log.t1, size, os.path.dirname(path) != SESSIONS)
        if sid in kept:
            repeated += 1
            if rank <= kept[sid][0]:
                continue
        kept[sid] = (rank, log)

    for sid, (rank, log) in list(kept.items()):
        origin = kept.get(log.fork_of)
        if origin is None or log.cut or log.fork_of == sid:
            continue
        try:  # a fork that does not say where its copy ends: what its parent also holds is the copy
            log = scan(log.path, message_ids(origin[1].path))
        except Exception as e:
            errors[type(e).__name__] += 1
            continue
        if not log.inherited:
            continue
        if log.used():
            kept[sid] = (rank, log)
        else:
            del kept[sid]
            unused += 1
            n_inherited += log.inherited

    session, prompt, tool, resp = [], [], [], []
    settings, links = {}, {}
    n_settings = n_bad_settings = n_own_keys = 0
    for sid, (_, log) in kept.items():
        st, readable = read_settings(log.path)
        n_settings += bool(st)
        n_bad_settings += not readable
        tags = {}
        for tag in st.get("tags") if isinstance(st.get("tags"), list) else ():
            if isinstance(tag, dict) and isinstance(tag.get("name"), str):
                tags[tag["name"]] = tag.get("metadata") if isinstance(tag.get("metadata"), dict) else {}
        parent = log.calling
        if not parent and "subagent" in tags:
            parent = tags["subagent"].get("callingSessionId") or log.fork_of
        parent = parent if isinstance(parent, str) and parent and parent != sid else None
        if parent:
            links[sid] = parent
        usage = st.get("tokenUsage")
        n_own_keys += isinstance(usage, dict) and usage.get("tokenCountsScope") == "byok_only"
        n_inherited += log.inherited
        settings[sid] = (st, tags, parent)
    for sid, (_, log) in kept.items():
        st, tags, parent = settings[sid]
        root, chain = sid, {sid}
        while links.get(root) and links[root] not in chain:  # the highest known ancestor, even when its file is gone
            root = links[root]
            chain.add(root)
        task = log.calling_tool or (tags["subagent"].get("callingToolUseId") if "subagent" in tags else None)
        agent = kept[parent][1].tasks.get(task) if parent in kept and isinstance(task, str) else None
        s, p, c, r = rows_of(log, st, sid, parent, root, tags, agent)
        session.append(s)
        prompt.extend(p)
        tool.extend(c)
        resp.extend(r)

    db = common.fresh(HARNESS)
    db.executemany("INSERT INTO session VALUES(%s)" % ",".join("?" * 29), session)
    db.executemany("INSERT INTO prompt VALUES(?,?,?,?,?,?,?,?)", prompt)
    db.executemany("INSERT INTO tool_call VALUES(?,?,?,?,?,?,?,?)", tool)
    db.executemany("INSERT INTO response VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", resp)
    db.commit()

    one = lambda sql, *a: db.execute(sql, a).fetchone()[0]
    print("droid: %d transcripts, %d with settings beside them, in %.1fs" % (len(paths), n_settings, time.time() - t_run))
    print("  " + "  ".join("%s %d" % (tbl, one("SELECT count(*) FROM %s" % tbl))
                           for tbl in ("session", "prompt", "tool_call", "response")))
    origins = dict(db.execute("SELECT origin, count(*) FROM session WHERE t_start>=? AND t_start<? GROUP BY 1",
                              (common.Y0, common.Y1)))
    print("  in %d: %d sessions started (%s), %d prompts typed, %d sessions with token totals" % (
        common.YEAR, sum(origins.values()),
        ", ".join("%s %d" % (o, origins[o]) for o in ("typed", "dispatched", "subagent", "unknown") if o in origins),
        one("SELECT count(*) FROM prompt WHERE kind IN ('typed','command') AND ts>=? AND ts<?", common.Y0, common.Y1),
        one("SELECT count(*) FROM session WHERE tok_in IS NOT NULL AND t_start>=? AND t_start<?", common.Y0, common.Y1)))
    if n_own_keys:
        print("  token totals that count only calls made with your own provider keys: %d sessions" % n_own_keys)
    if bad or empty or unused or repeated or undated or errors or n_bad_settings or n_inherited:
        print("  left out: sessions opened and never used %d, unparseable lines %d, transcripts without a dated line %d, "
              "messages with no time and none before them %d, second copies of a session %d, messages a fork copied "
              "from its parent %d, transcripts that failed to read %d%s; settings files that failed to read %d" % (
                  unused, bad, empty, undated, repeated, n_inherited, sum(errors.values()),
                  " (%s)" % ", ".join("%s %d" % kv for kv in sorted(errors.items())) if errors else "", n_bad_settings))
    db.close()
    print("  wrote %s" % os.path.join(common.OUT, "src_%s.sqlite" % HARNESS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
