#!/usr/bin/env python3
"""GitHub Copilot -> src_copilot.sqlite

    python3 -m readers.copilot        (from the folder that holds run.py)

Not yet run on a real session: the only real files it has met were VS Code chats nobody had typed into. The
formats below are taken from the tools' published types and source code, plus community notes where those
say nothing. Reads Copilot's two local forms and never writes to them.

Copilot CLI, ~/.copilot or $COPILOT_HOME (also what the Copilot desktop app and VS Code's agent host write)
    session-state/<id>/events.jsonl      one event per line: {id, parentId, timestamp, type, data, agentId?}
    session-state/<id>/events.<N>.jsonl  earlier parts of a rotated log; the copies that open the next file
                                         ("checkpoint": true) restore state and are not counted again
    session-state/<id>/workspace.yaml    name (the title), cwd, client_name, created_at
    session-state/<id>.jsonl             the flat layout of older builds, read when <id>/ has no log
  Not read: session-store.db (an index made from the logs), command-history-state (typed lines without
  times), history-session-state/ (logs from before 0.0.342, October 2025, format not published; counted).

VS Code chat and agent mode, in `Code`, `Code - Insiders` and `VSCodium` under ~/Library/Application Support,
$XDG_CONFIG_HOME or ~/.config, %APPDATA%, $VSCODE_APPDATA, or $VSCODE_PORTABLE/user-data
    User/workspaceStorage/<id>/chatSessions/<session>.jsonl   VS Code 1.109 on: a log of changes, replayed here
    User/workspaceStorage/<id>/chatSessions/<session>.json    before that: the session as one document
    User/globalStorage/emptyWindowChatSessions/               the same two, for windows with no folder open
    User/workspaceStorage/<id>/workspace.json                 the folder behind <id>
  The log is replayed to its final state, so a request the person removed afterwards is gone.

Writes src_copilot.sqlite into the output folder (./out, or $WRAPPED_OUT) with the unified session / prompt /
tool_call / response tables that build.py merges. The file is recreated on every run.
With no session that holds a prompt, a reply or a tool call the step is skipped: one line, no output file.

Counted once. A session is known by its id: the CLI's copy wins over a VS Code file of the same id, a
<session>.jsonl over its older <session>.json, the newest file over a copy left in another workspace folder.
VS Code stores only an index entry for a session that ran in its agent host, the log is the CLI's. An event
id already read in an earlier session (a fork starts with its parent's events) is not read again.

Typed or not, CLI. workspace.yaml names the client that created the session: none, `github/...` (the CLI,
the desktop app) and `vscode...` are a person's windows -> origin typed; any other name is a program driving
the runtime through the SDK -> dispatched, its prompts kind agent. A session.start that names a parent
session it was detached from -> subagent. A user.message is typed (command when it begins with "/") when
its `source` is empty or "user"; `agent-...`, agentAuthored and messages from another session are agent;
any other source, an autopilot continuation and a <system_notification> are injected.
Typed or not, VS Code. A request marked isSystemInitiated, or carrying a requestSource or a confirmation
(the answer to a button), is injected; one delegated from another session is agent; the rest are typed.

Sub-agents. The CLI writes a sub-agent's events into its parent's log, marked with `agentId` and
`parentToolCallId`. Each becomes a session `<id>/<the task tool call>` with origin subagent. VS Code keeps
only a sub-agent's tool calls, inside the request that started it; they stay with that session.

Replies and tokens, CLI. One row per model call: assistant.message events sharing an apiCallId are one. The
session.usage_record with that apiCallId gives its tokens, duration, provider and stop reason; a record no
message answers (a title, a compaction) is a row of its own. inputTokens there includes cached tokens and
outputTokens includes reasoning: both are taken apart. Logs without usage records carry outputTokens on
the message and per-model totals in session.shutdown, which add up across resumes: what a shutdown adds
since the one before goes on the last reply of that model before it (output less what the other replies
already hold), or on a row at the shutdown's own time when no reply names the model. A run that never
shut down has output tokens only.
Replies and tokens, VS Code. One row per request, at responseTimestamp (the request's time when absent, as
VS Code itself does). modelTotals, where written, are whole-request sums per model and are used alone;
otherwise output is completionTokens (the whole request) and input is promptTokens, which holds the last
model call only and does not separate cached tokens.

Tool calls. CLI: tool.execution_start joined to tool.execution_complete by toolCallId, lasting from one to
the other; a shell command the person ran with "!" (tool.user_requested) is a tool call too, not a prompt.
VS Code: the toolInvocationSerialized parts of a response. A call counts as failed when the tool says so,
when the shell command it ran exited non-zero (which the CLI itself records as a success), and in VS Code
when the person denied or skipped it. A session's `dir` is the last working directory its log names; each
prompt keeps the one it was typed in. A VS Code reply that was cancelled or failed has that as its `stop`.

Times. A VS Code request without a timestamp takes the session's creation time. A tool call without
startedAt takes the time its tool-call round began, else the time of the reply it belongs to. A CLI tool
call with no start event takes the time of the reply that asked for it. What cannot be dated is counted.

Not recorded: dollars (the CLI keeps billing multipliers and credits), a stop reason or provider in VS Code,
built-in CLI slash commands, VS Code's own version, the tokens of a request's separate model calls.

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
from urllib.parse import unquote, urlparse

import common

HARNESS = "copilot"
CLI = os.environ.get("COPILOT_HOME") or os.path.join(common.HOME, ".copilot")
APPS = ("Code", "Code - Insiders", "VSCodium")

TEXT_CAP = 20000
ARG_CAP = 300
ERR_CAP = 200

ARG_KEYS = ("command", "pattern", "query", "path", "file_path", "filePath", "url", "skill", "description", "prompt")
BIG = 1 << 53  # no count or time in these files comes near it; a larger number is damage
TOTALS = ("inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens", "reasoningTokens")
# events that become rows or counts; each is read once, wherever a copy of it turns up
COUNTED = frozenset((
    "user.message", "assistant.message", "tool.execution_start", "tool.user_requested", "tool.execution_complete",
    "session.usage_record", "session.shutdown", "session.compaction_complete", "abort", "subagent.started"))
# large events nothing is read from, recognised at the start of the line without parsing it
RE_SKIP = re.compile(rb'\{(?:"id":"[^"]*","parentId":(?:null|"[^"]*"),"timestamp":"[^"]*",)?"type":"(?:system\.message|'
                     rb'hook\.[a-z_]+|permission\.[a-zA-Z_]+|model\.[a-z_]+|assistant\.reasoning)"')
RE_ISO = re.compile(r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(?:\.(\d+))?(?:Z|([+-])(\d\d):?(\d\d))?$")
RE_PATCH = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", re.M)
RE_YAML = re.compile(r"^([A-Za-z_]+):[ \t]*(.*?)\s*$")
RE_EVENTS = re.compile(r"events(?:\.(\d+))?\.jsonl$")
# a response row: ts, dur_ms, model, provider, effort, in, out, reasoning, cache read, cache write, stop
TS, DUR, MODEL, PROVIDER, EFFORT, IN, OUT, REASON, READ, WRITE, STOP = range(11)

# ---------------------------------------------------------------- helpers


def clean(s):
    """Make a str safe for SQLite (lone surrogates from JSON escapes)."""
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return s.encode("utf-8", "replace").decode("utf-8")


def num(v):
    """A count or a time in ms as the files hold it -> int, None when there is no usable number."""
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and -BIG < v < BIG else None


def word(v):
    """An id or a name as the files hold it -> str, None when there is none."""
    return clean(v) if isinstance(v, str) and v else None


_DAYS = {}


def iso_ms(s):
    """'2026-03-05T10:00:00.123Z' -> unix ms. None when it is not such a time."""
    m = RE_ISO.match(s) if isinstance(s, str) else None
    if m is None:
        return None
    day = _DAYS.get(s[:10])
    if day is None:
        try:
            day = _DAYS[s[:10]] = calendar.timegm((int(m.group(1)), int(m.group(2)), int(m.group(3)), 0, 0, 0))
        except (ValueError, IndexError):
            return None
    t = (day + int(m.group(4)) * 3600 + int(m.group(5)) * 60 + int(m.group(6))) * 1000
    if m.group(7):
        t += int((m.group(7) + "00")[:3])
    if m.group(8):
        t -= (1 if m.group(8) == "+" else -1) * (int(m.group(9)) * 60 + int(m.group(10))) * 60000
    return t


def read_json(path):
    try:
        with open(path, "rb") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def read_yaml(path):
    """The flat `key: value` lines of a workspace.yaml. Nested and multi-line values are left out."""
    out = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = RE_YAML.match(line)
                if m is None:
                    continue
                v = m.group(2)
                if v[:1] == '"':
                    try:
                        v = json.loads(v)
                    except ValueError:
                        v = v.strip('"')
                elif v[:1] == "'":
                    v = v[1:-1].replace("''", "'")
                if isinstance(v, str) and v not in ("", "null", "~", "|", ">", "|-", ">-"):
                    out[m.group(1)] = v
    except OSError:
        pass
    return out


def uri_path(uri):
    """A file: URI as VS Code writes it -> the path. None for anything else (a remote folder, no folder)."""
    if not isinstance(uri, str) or not uri.startswith("file://"):
        return None
    path = unquote(urlparse(uri).path)
    return path[1:] if re.match(r"/[A-Za-z]:", path) else path or None


def tool_arg(a):
    """Main argument of a tool call: the command, the path, the query."""
    if isinstance(a, dict):
        for key in ARG_KEYS:
            v = a.get(key)
            if isinstance(v, str) and v:
                return clean(v[:ARG_CAP])
        if not isinstance(a.get("input"), str):
            return clean(json.dumps(a, ensure_ascii=False)[:ARG_CAP]) if a else None
        a = a["input"]
    if isinstance(a, str) and a:
        m = RE_PATCH.search(a)  # a patch names the file it changes
        return clean((m.group(1) if m else a)[:ARG_CAP])
    return None


def top(counter):
    """Most common key; ties broken by first insertion."""
    best = None
    for k, v in counter.items():
        if best is None or v > counter[best]:
            best = k
    return best


# ---------------------------------------------------------------- Copilot CLI: one event log

class Part:
    """What one agent did in a log: the main agent, or a sub-agent whose events are written inline."""
    __slots__ = ("t0", "t1", "prompts", "resps", "n_abort", "n_compact")

    def __init__(self):
        self.t0 = self.t1 = None
        self.prompts = []  # [ts, 'user' | 'agent' | 'injected', text, working directory at that time]
        self.resps = []    # response rows
        self.n_abort = self.n_compact = 0

    def seen(self, t):
        if self.t0 is None or t < self.t0:
            self.t0 = t
        if self.t1 is None or t > self.t1:
            self.t1 = t

    def merge(self, other):
        for t in (other.t0, other.t1):
            if t is not None:
                self.seen(t)
        self.prompts += other.prompts
        self.resps += other.resps
        self.n_abort += other.n_abort
        self.n_compact += other.n_compact


def prompt_kind(data, text, child):
    """Who wrote a user.message, from what the event records. 'user' is settled once the origin is known."""
    src = data.get("source")
    src = src if isinstance(src, str) else ""
    if src.startswith("agent-") or data.get("agentAuthored") is True:
        return "agent"
    if src not in ("", "user") or data.get("isAutopilotContinuation") is True:
        return "injected"
    if child:  # the task its parent agent wrote
        return "agent"
    s = text.strip()
    if s.startswith("<system_notification>") and s.endswith("</system_notification>"):
        return "injected"
    sent = data.get("transformedContent")
    if isinstance(sent, str) and "<cross_session_message>" in sent and "<cross_session_message>" not in text:
        return "agent"  # another Copilot session sent it
    return "user"


def usage_row(row, u):
    """Put a usage record on a response row. Its input counts cached tokens, its output counts reasoning."""
    tin, out, read, write, reason = (num(u.get(k)) for k in TOTALS)
    if tin is not None:
        row[IN] = max(0, tin - (read or 0) - (write or 0))
    if out is not None:
        row[OUT] = max(0, out - (reason or 0))
    row[REASON], row[READ], row[WRITE] = reason, read, write
    row[DUR] = num(u.get("duration"))
    p = u.get("provider")
    p = p.get("id") if isinstance(p, dict) else p
    for i, v in ((MODEL, u.get("model")), (PROVIDER, p), (EFFORT, u.get("reasoningEffort")), (STOP, u.get("finishReason"))):
        row[i] = word(v) or row[i]


class Log:
    """What the event log of one session says: session.start to the last line, rotated parts included."""

    def __init__(self):
        self.parts = {None: Part()}  # None: the main agent; else the sub-agent's id or the call that started it
        self.calls = {}     # tool call id -> [part key, ts, tool, arg, dur_ms, ok, err]
        self.asked = {}     # tool call id -> (name, arguments, ts, part key), as the model asked for it
        self.alias = {}     # sub-agent instance id -> the tool call that started it
        self.names = {}     # that tool call -> the sub-agent's name
        self.by_call = {}   # model call id -> its response row
        self.waiting = {}   # model call id -> (part key, ts, usage) of a usage record written before its reply
        self.cum = {}       # model -> the totals of the last session.shutdown
        self.leg = {}       # model -> [its last reply, output tokens on its replies] since the last shutdown
        self.recorded = False  # a usage record was written since the last shutdown
        self.bad = self.copies = self.undated = 0
        self.version = self.cwd = self.model = self.provider = self.effort = self.detached = None

    def part(self, key, t):
        p = self.parts.get(key)
        if p is None:
            p = self.parts[key] = Part()
        p.seen(t)
        return p

    def event(self, d, seen):
        typ = d.get("type")
        data = d.get("data") if isinstance(d.get("data"), dict) else {}
        counted = typ in COUNTED
        if d.get("checkpoint") is True:  # a copy that opens a rotated log: state only
            if counted:
                return
            t = None
        else:
            t = iso_ms(d.get("occurredAt")) or iso_ms(d.get("timestamp"))  # occurredAt: when a forwarded copy happened
            if t is None:
                self.undated += counted
                return
        if counted:
            eid = d.get("id")
            if isinstance(eid, str):
                eid = hash(eid)
                if eid in seen:
                    self.copies += 1
                    return
                seen.add(eid)
        key, tool = word(d.get("agentId")), word(data.get("parentToolCallId"))
        if tool is not None:
            if key is not None:
                self.alias[key] = tool
            key = tool
        elif key is not None:
            key = self.alias.get(key, key)
        if key is None and t is not None:
            self.parts[None].seen(t)

        if typ == "user.message":
            text = data.get("content") if isinstance(data.get("content"), str) else ""
            self.part(key, t).prompts.append([t, prompt_kind(data, text, key is not None), text, self.cwd])
        elif typ == "assistant.message":
            for req in data.get("toolRequests") if isinstance(data.get("toolRequests"), list) else ():
                if isinstance(req, dict) and isinstance(req.get("toolCallId"), str):
                    self.asked[req["toolCallId"]] = (req.get("name"), req.get("arguments"), t, key)
            api = word(data.get("apiCallId"))
            if api is not None and api in self.by_call:  # a further piece of the same model call
                return
            model = word(data.get("model")) or self.model
            row = [t, None, model, word(data.get("providerId")) or self.provider, self.effort,
                   None, num(data.get("outputTokens")), None, None, None, None]
            self.part(key, t).resps.append(row)
            leg = self.leg.setdefault(model, [None, 0])
            leg[0] = row
            leg[1] += row[OUT] or 0
            if api is not None:
                self.by_call[api] = row
                if api in self.waiting:
                    usage_row(row, self.waiting.pop(api)[2])
        elif typ in ("tool.execution_start", "tool.user_requested"):
            cid = data.get("toolCallId")
            name, args = word(data.get("toolName")) or word(data.get("name")), data.get("arguments")
            ask = self.asked.pop(cid, None) if isinstance(cid, str) else None
            if ask is not None:
                name, args = name or word(ask[0]), ask[1] if args is None else args
            self.part(key, t)
            self.calls.setdefault(cid if isinstance(cid, str) else len(self.calls),
                                  [key, t, name or "?", tool_arg(args), None, None, None])
        elif typ == "tool.execution_complete":
            cid = word(data.get("toolCallId"))
            c = self.calls.get(cid)
            if c is None:
                ask = self.asked.pop(cid, None)
                if ask is None:
                    return
                # no start event: dated by the reply that asked for it
                c = self.calls[cid] = [ask[3], ask[2], word(ask[0]) or "?", tool_arg(ask[1]), None, None, None]
            elif c[5] is None:
                c[4] = max(0, t - c[1])
                self.part(c[0], t)
            if c[5] is not None or not isinstance(data.get("success"), bool):
                return
            c[5] = int(data["success"])
            code = data.get("shellExecution")
            code = num(code.get("exitCode")) if isinstance(code, dict) else None
            if not c[5]:
                e, r = data.get("error"), data.get("result")
                msg = e.get("message") if isinstance(e, dict) else e
                if not (isinstance(msg, str) and msg):
                    msg = r.get("content") if isinstance(r, dict) else None
                c[6] = clean(msg[:ERR_CAP]) if isinstance(msg, str) and msg else None
            elif code:  # the shell tool reports success for a command that ran and failed
                c[5], c[6] = 0, "exit code %d" % code
        elif typ == "session.usage_record":
            u = data.get("usage")
            if not isinstance(u, dict):
                return
            self.recorded = True
            api = word(u.get("apiCallId"))
            row = self.by_call.get(api)
            if row is not None and row[STOP] is None and row[IN] is None:
                usage_row(row, u)
            elif api is not None and row is None and api not in self.waiting:
                self.waiting[api] = (key, t, u)
            else:
                self.alone(key, t, u)
        elif typ == "session.shutdown":
            self.shutdown(t, data.get("modelMetrics"))
        elif typ == "abort":
            self.part(key, t).n_abort += 1
        elif typ == "session.compaction_complete":
            if data.get("success") is not False:
                self.part(key, t).n_compact += 1
        elif typ == "subagent.started":
            cid = word(data.get("toolCallId"))
            if cid is not None:
                self.names[cid] = data.get("agentName")
                if word(d.get("agentId")):
                    self.alias[d["agentId"]] = cid
        elif typ in ("session.start", "session.resume", "session.context_changed"):
            ctx = data if typ == "session.context_changed" else data.get("context")
            if isinstance(ctx, dict):
                self.cwd = word(ctx.get("cwd")) or self.cwd
            if typ != "session.context_changed":
                self.model = word(data.get("selectedModel")) or self.model
                self.effort = word(data.get("reasoningEffort")) or self.effort
                self.provider = word(data.get("providerId")) or self.provider
            if typ == "session.start":
                self.version = word(data.get("copilotVersion")) or self.version
                self.detached = word(data.get("detachedFromSpawningParentSessionId")) or self.detached
        elif typ == "session.model_change":
            self.model = word(data.get("newModel")) or self.model
            self.effort, self.provider = word(data.get("reasoningEffort")), word(data.get("providerId"))

    def alone(self, key, t, u):
        """A usage record no reply answers: a model call of its own, at the record's time."""
        row = [t, None, None, None, None, None, None, None, None, None, None]
        usage_row(row, u)
        self.part(key, t).resps.append(row)

    def shutdown(self, t, metrics):
        """Per-model totals, kept by logs that have no usage records. They add up across resumes."""
        for model, m in metrics.items() if isinstance(metrics, dict) else ():
            u = m.get("usage") if isinstance(m, dict) else None
            if not isinstance(u, dict):
                continue
            cur = [num(u.get(k)) or 0 for k in TOTALS]
            prev = self.cum.get(model)
            self.cum[model] = cur
            if prev is not None and all(c >= p for c, p in zip(cur, prev)):
                cur = [c - p for c, p in zip(cur, prev)]
            if self.recorded or not any(cur):
                continue
            row, held = self.leg.get(model) or (None, 0)
            if row is None:  # no reply names this model: the totals stand at the shutdown's own time
                row = [t, None, model, None, None, None, None, None, None, None, None]
                self.parts[None].resps.append(row)
            else:
                held -= row[OUT] or 0
            tin, out, read, write, reason = cur
            row[IN], row[OUT] = max(0, tin - read - write), max(0, out - reason - held)
            row[REASON], row[READ], row[WRITE] = reason or None, read, write
        self.leg = {}
        self.recorded = False

    def close(self):
        """Settle what was left open, and gather each sub-agent's events under the tool call that started it."""
        for key, t, u in self.waiting.values():
            self.alone(key, t, u)
        for key in [k for k in self.parts if k in self.alias]:
            part = self.parts.pop(key)
            target = self.parts.get(self.alias[key])
            if target is None:
                self.parts[self.alias[key]] = part
            else:
                target.merge(part)
        tools = collections.defaultdict(list)
        for c in self.calls.values():
            tools[self.alias.get(c[0], c[0])].append(c[1:])
        return tools


def scan_events(paths, seen):
    log = Log()
    for path in paths:
        with open(path, "rb") as fh:
            for raw in fh:
                if RE_SKIP.search(raw):
                    continue
                try:
                    d = json.loads(raw)
                except ValueError:
                    log.bad += bool(raw.strip())
                    continue
                if isinstance(d, dict):
                    log.event(d, seen)
                else:
                    log.bad += 1
    return log


# ---------------------------------------------------------------- VS Code: one chat session

def _at(cur, key):
    """The index JavaScript would use for `cur[key]`."""
    if isinstance(cur, list):
        if isinstance(key, bool) or not isinstance(key, (int, str)) or int(key) < 0:
            raise IndexError(key)
        return int(key)
    if isinstance(cur, dict):
        return key if isinstance(key, str) else str(key)
    raise TypeError("no such path")


def _walk(state, path):
    for key in path:
        state = state[_at(state, key)]
    return state


def _set(state, path, value):
    """objectMutationLog.ts `_applySet`. An empty path changes nothing; a deleted property is set to nothing."""
    if not path:
        return
    cur = _walk(state, path[:-1])
    key = _at(cur, path[-1])
    if isinstance(cur, list) and key >= len(cur):
        cur.extend([None] * (key + 1 - len(cur)))
    cur[key] = value


def _push(state, path, values, start):
    """objectMutationLog.ts `_applyPush`: cut the array back to `start` when given, then append."""
    cur = _walk(state, path[:-1])
    key = _at(cur, path[-1])
    arr = (cur[key] if key < len(cur) else None) if isinstance(cur, list) else cur.get(key)
    arr = arr if isinstance(arr, list) else []
    if start is not None:
        del arr[start:]
        arr.extend([None] * (start - len(arr)))
    if values:
        arr.extend(values)
    _set(state, path, arr)


def replay(fh):
    """A chat session's change log -> (the session, whether a line could not be applied).
    Entries as VS Code replays them: kind 0 the whole session, 1 set, 2 push, 3 delete. VS Code gives up on the
    whole file at a damaged line; here what was replayed before it is kept, since those requests were made."""
    state = None
    for raw in fh:
        if not raw.strip():
            continue
        try:
            e = json.loads(raw)
            kind = e["kind"]
            if kind == 0:
                state = e["v"]
            elif state is None:
                raise ValueError("no initial entry")
            elif kind == 1:
                _set(state, e["k"], e.get("v"))
            elif kind == 2:
                _push(state, e["k"], e.get("v"), e.get("i"))
            elif kind == 3:
                _set(state, e["k"], None)
            else:
                raise ValueError("unknown entry kind")
        except (ValueError, LookupError, TypeError):
            if state is None:
                raise
            return state, True
    if state is None:
        raise ValueError("empty log")
    return state, False


def read_chat(path):
    with open(path, "rb") as fh:
        data, cut = replay(fh) if path.endswith(".jsonl") else (json.load(fh), False)
    if not isinstance(data, dict) or not isinstance(data.get("requests"), list):
        raise ValueError("not a chat session")
    return data, cut


def chat_tool(p, rounds, t_reply):
    """A toolInvocationSerialized response part -> [ts, tool, arg, dur_ms, ok, err]; ts None: cannot be dated."""
    cid = p.get("toolCallId")
    spec = p.get("toolSpecificData") if isinstance(p.get("toolSpecificData"), dict) else {}
    ran = spec.get("terminalCommandState") if isinstance(spec.get("terminalCommandState"), dict) else {}
    t_round, asked = rounds.get(cid) or (None, None)
    t0, t1 = num(p.get("startedAt")), num(p.get("completedAt"))
    dur = max(0, t1 - t0) if t0 and t1 else num(ran.get("duration"))
    arg = None
    if spec.get("kind") == "terminal":
        line = spec.get("commandLine")
        arg = tool_arg(line.get("original") if isinstance(line, dict) else spec.get("command"))
    elif spec.get("kind") == "input":
        arg = tool_arg(spec.get("rawInput"))
    elif spec.get("kind") == "subagent":
        arg = tool_arg(spec.get("description") or spec.get("agentName"))
    if arg is None and isinstance(asked, str):
        try:
            arg = tool_arg(json.loads(asked))
        except ValueError:
            arg = tool_arg(asked)
    conf, err = p.get("isConfirmed"), None  # a boolean before VS Code 1.104, then {type: 0 denied .. 5 skipped}
    conf = conf.get("type") if isinstance(conf, dict) else conf
    code = num(ran.get("exitCode"))
    details = p.get("resultDetails")
    if conf is False or (num(conf) in (0, 5)):
        ok, err = 0, "skipped" if conf == 5 else "denied"
    elif p.get("resultError"):
        ok, err = 0, clean(p["resultError"][:ERR_CAP]) if isinstance(p["resultError"], str) else None
    elif isinstance(details, dict) and details.get("isError") is True:
        ok = 0
    elif code:
        ok, err = 0, "exit code %d" % code
    else:
        ok = None if p.get("isComplete") is False else 1
    return [t0 or num(ran.get("timestamp")) or t_round or t_reply, word(p.get("toolId")) or "?", arg, dur, ok, err]


def scan_chat(data):
    """-> (prompts, tool calls, response rows, agents, n_abort, records without a time, first and last time)"""
    created = num(data.get("creationDate")) or None
    prompts, tools, resps, agents = [], [], [], collections.Counter()
    n_abort = undated = 0
    times = [created] if created else []
    for r in data["requests"]:
        if not isinstance(r, dict):
            continue
        t = num(r.get("timestamp")) or created
        msg = r.get("message")
        text = msg.get("text") if isinstance(msg, dict) else msg
        text = text if isinstance(text, str) else ""
        origin = r.get("origin")
        if r.get("isSystemInitiated") or r.get("requestSource") or r.get("confirmation"):
            kind = "injected"
        elif isinstance(origin, dict) and origin.get("kind") == "delegation":
            kind = "agent"
        else:
            kind = "user"
        if t is None:
            undated += 1
        else:
            prompts.append([t, kind, text, None])
        result = r.get("result") if isinstance(r.get("result"), dict) else {}
        meta = result.get("metadata") if isinstance(result.get("metadata"), dict) else {}
        parts = r.get("response")
        if parts is None and not result and "responseErrorDetails" not in r:
            continue  # never answered
        t_reply = num(r.get("responseTimestamp")) or t
        rounds = {}  # tool call id -> (when its round began, its arguments as the model wrote them)
        for rnd in meta.get("toolCallRounds") if isinstance(meta.get("toolCallRounds"), list) else ():
            for call in rnd.get("toolCalls") if isinstance(rnd, dict) and isinstance(rnd.get("toolCalls"), list) else ():
                if isinstance(call, dict) and isinstance(call.get("id"), str):
                    rounds[call["id"]] = (num(rnd.get("timestamp")) or None, call.get("arguments"))
        for p in parts if isinstance(parts, list) else ():
            if isinstance(p, dict) and p.get("kind") == "toolInvocationSerialized":
                call = chat_tool(p, rounds, t_reply)
                if call[0] is None:
                    undated += 1
                else:
                    tools.append(call)
        if t_reply is None:
            undated += 1
            continue
        state = r.get("modelState") if isinstance(r.get("modelState"), dict) else {}
        stop = "cancelled" if state.get("value") == 2 or r.get("isCanceled") is True else \
            "failed" if state.get("value") == 3 else None
        n_abort += stop == "cancelled"
        timings = result.get("timings") if isinstance(result.get("timings"), dict) else {}
        dur = num(r.get("elapsedMs"))
        totals = r.get("modelTotals") if isinstance(r.get("modelTotals"), list) else ()
        totals = [m for m in totals if isinstance(m, dict)]
        tin = out = read = None
        if totals:  # whole-request sums per model; never added to the per-call fields below
            tin = out = read = 0
            for m in totals:
                i, c = num(m.get("inputTokens")) or 0, num(m.get("cachedTokens")) or 0
                tin += i - c if i >= c else i
                read += c
                out += num(m.get("outputTokens")) or 0
        else:
            out = num(r.get("completionTokens"))
            out = num(meta.get("outputTokens")) if out is None else out
            tin = num(r.get("promptTokens"))
            tin = num(meta.get("promptTokens")) if tin is None else tin
        model = word(meta.get("resolvedModel")) or (word(totals[0].get("model")) if len(totals) == 1 else None)
        resps.append([t_reply, num(timings.get("totalElapsed")) if dur is None else dur, model or word(r.get("modelId")),
                      None, None, tin, out, None, read, None, stop])
        agent = r.get("agent")
        if isinstance(agent, dict) and word(agent.get("id")):
            agents[agent["id"]] += 1
        times.append(num(state.get("completedAt")) or t_reply)
    times += [x[0] for x in prompts] + [x[0] for x in tools] + [r[TS] for r in resps]
    return prompts, tools, resps, agents, n_abort, undated, (min(times), max(times)) if times else None


# ---------------------------------------------------------------- rows

class Rows:
    def __init__(self):
        self.session, self.prompt, self.tool, self.resp = [], [], [], []
        self.ids = set()
        self.seen = set()  # hashed ids of the CLI events read so far
        self.errors = collections.Counter()
        self.bad = self.copies = self.undated = self.unused = self.repeated = self.cut = 0

    def read(self, scan, *args):
        """-> what `scan` returns, or None for a file that cannot be read: counted, and left out."""
        try:
            return scan(*args)
        except Exception as e:  # count and leave out the file rather than abort the whole run
            self.errors[type(e).__name__] += 1
            return None

    def add(self, sid, parent, root, origin, cwd, title, agent, version, effort, t0, t1,
            prompts, tools, resps, n_compact, n_abort, size, path):
        self.ids.add(sid)
        n_user = 0
        for ts, kind, text, where in prompts:
            if kind == "user":  # in a session a program drove, whatever is marked as the user came from it
                kind = "agent" if origin != "typed" else "command" if text.lstrip().startswith("/") else "typed"
            n_user += kind != "injected"
            self.prompt.append((HARNESS, sid, ts, where or cwd, kind, clean(text[:TEXT_CAP]), len(text), "transcript"))
        n_err = 0
        for ts, tool, arg, dur, ok, err in tools:
            n_err += ok == 0
            self.tool.append((HARNESS, sid, ts, dur, tool, ok, arg, err))
        models, providers, efforts = collections.Counter(), collections.Counter(), collections.Counter()
        tok = [None] * 5
        for r in resps:
            for k in range(5):
                if r[IN + k] is not None:
                    tok[k] = (tok[k] or 0) + r[IN + k]
            for counter, v in ((models, r[MODEL]), (providers, r[PROVIDER]), (efforts, r[EFFORT])):
                if v:
                    counter[v] += 1
            self.resp.append((HARNESS, sid, r[TS], r[DUR], r[MODEL], r[PROVIDER], r[EFFORT],
                              r[IN], r[OUT], r[REASON], r[READ], r[WRITE], None, r[STOP]))
        self.session.append([
            HARNESS, sid, parent, root, origin, cwd, word(title), word(agent), top(models), top(providers),
            top(efforts) or effort, None, version, t0, t1, n_user, len(resps), len(tools), n_err,
            tok[0], tok[1], tok[2], tok[3], tok[4], None, n_compact, n_abort, size, clean(path),
        ])


def add_cli(rows, sid, paths, meta):
    """One CLI session: its log files oldest first, and what its workspace.yaml says."""
    log = rows.read(scan_events, paths, rows.seen)
    if log is None:
        return
    rows.bad += log.bad
    rows.copies += log.copies
    rows.undated += log.undated
    tools = log.close()
    used = [k for k, p in log.parts.items() if p.prompts or p.resps or tools.get(k)]
    if not used:  # opened and closed again without a word, or nothing but copies
        rows.unused += 1
        return
    client, parent = meta.get("client_name"), log.detached
    if parent is not None:
        origin = "subagent"
    else:
        origin = "typed" if client is None or client.startswith(("github/", "vscode")) else "dispatched"
    cwd = log.cwd or meta.get("cwd")
    size = 0
    for p in paths:
        try:
            size += os.path.getsize(p)
        except OSError:
            pass
    main = log.parts[None]
    for key in used:  # the session lasts as long as its sub-agents do
        main.seen(log.parts[key].t0)
        main.seen(log.parts[key].t1)
    rows.add(sid, parent, parent or sid, origin, cwd, meta.get("name"), None, log.version, log.effort,
             main.t0, main.t1, main.prompts, tools.get(None) or (), main.resps,
             main.n_compact, main.n_abort, size, paths[-1])
    for key in used:
        if key is None:
            continue
        part = log.parts[key]
        owner = log.calls.get(key)  # a sub-agent started by a sub-agent hangs under that one
        owner = log.alias.get(owner[0], owner[0]) if owner else None
        up = "%s/%s" % (sid, owner) if owner is not None and owner != key and owner in used else sid
        rows.add("%s/%s" % (sid, key), up, sid, "subagent", cwd, None, log.names.get(key), log.version, log.effort,
                 part.t0, part.t1, part.prompts, tools.get(key) or (), part.resps, part.n_compact, part.n_abort,
                 None, paths[-1])


def add_chat(rows, path, folders):
    """One VS Code chat session file."""
    got = rows.read(read_chat, path)
    if got is None:
        return
    data, cut = got
    rows.cut += cut
    sid = word(data.get("sessionId")) or clean(os.path.basename(path).rsplit(".", 1)[0])
    if sid in rows.ids:
        rows.repeated += 1
        return
    got = rows.read(scan_chat, data)
    if got is None:
        return
    prompts, tools, resps, agents, n_abort, undated, span = got
    rows.undated += undated
    if not (prompts or tools or resps):
        rows.unused += 1
        return
    workspace = os.path.dirname(os.path.dirname(path))
    if workspace not in folders:
        folders[workspace] = uri_path(read_json(os.path.join(workspace, "workspace.json")).get("folder"))
    try:
        size = os.path.getsize(path)
    except OSError:
        size = None
    title = data.get("customTitle") or data.get("computedTitle")
    rows.add(sid, None, sid, "typed", uri_path(data.get("workingDirectory")) or folders[workspace], title,
             top(agents), None, None, span[0], span[1], prompts, tools, resps, 0, n_abort, size, path)


def cli_sessions():
    """-> {session id: its log files, oldest first}; a session folder wins over a flat file of the same id."""
    root = os.path.join(glob.escape(CLI), "session-state")
    found = collections.defaultdict(list)
    for path in glob.glob(os.path.join(root, "*", "events*.jsonl")):
        m = RE_EVENTS.match(os.path.basename(path))
        if m:
            found[os.path.basename(os.path.dirname(path))].append((int(m.group(1)) if m.group(1) else float("inf"), path))
    sessions = {sid: [p for _, p in sorted(files)] for sid, files in found.items()}
    doubled = 0
    for path in glob.glob(os.path.join(root, "*.jsonl")):
        sid = os.path.basename(path)[:-len(".jsonl")]
        if sid in sessions:
            doubled += 1
        else:
            sessions[sid] = [path]
    return sessions, doubled


def chat_files():
    """Every VS Code chat session file, the copy to prefer first: a change log before a document, then newest."""
    home = common.HOME
    bases = [os.environ.get("VSCODE_APPDATA"), os.path.join(home, "Library", "Application Support"),
             os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"), os.environ.get("APPDATA")]
    users = [os.path.join(b, app, "User") for b in bases if b for app in APPS]
    if os.environ.get("VSCODE_PORTABLE"):
        users.append(os.path.join(os.environ["VSCODE_PORTABLE"], "user-data", "User"))
    files = {}
    for user in users:
        user = glob.escape(user)
        for pattern in (os.path.join(user, "globalStorage", "emptyWindowChatSessions", "*.json*"),
                        os.path.join(user, "workspaceStorage", "*", "chatSessions", "*.json*")):
            for path in glob.glob(pattern):
                if path.endswith((".json", ".jsonl")):
                    try:
                        files[os.path.realpath(path)] = (path.endswith(".json"), -os.path.getmtime(path), path)
                    except OSError:
                        pass
    return [path for _, _, path in sorted(files.values())]


def main():
    t_run = time.time()
    sessions, doubled = cli_sessions()
    chats = chat_files()
    old = len(glob.glob(os.path.join(glob.escape(CLI), "history-session-state", "*")))
    old_note = ", %d logs from before CLI 0.0.342 in history-session-state are not read" % old if old else ""
    if not sessions and not chats:
        common.skipped(HARNESS, "no session logs in %s and no VS Code chat sessions%s" % (CLI, old_note))

    rows = Rows()
    rows.repeated = doubled
    metas = {sid: read_yaml(os.path.join(CLI, "session-state", sid, "workspace.yaml")) for sid in sessions}
    # oldest first, so that an event copied into a later session (a fork) stays with the one that wrote it
    for sid in sorted(sessions, key=lambda s: (iso_ms(metas[s].get("created_at")) or float("inf"), s)):
        add_cli(rows, clean(sid), sessions[sid], metas[sid])
    folders = {}
    for path in chats:
        if clean(os.path.basename(path).rsplit(".", 1)[0]) in rows.ids:
            rows.repeated += 1
        else:
            add_chat(rows, path, folders)
    left = ", ".join("%s %d" % (what, n) for what, n in (
        ("sessions opened and never used", rows.unused), ("copies of a session already read", rows.repeated),
        ("events already read in another log", rows.copies), ("unparseable lines", rows.bad),
        ("records without a time", rows.undated), ("chat logs cut short at a damaged line", rows.cut),
        ("files that failed to read (%s)" % ", ".join(sorted(rows.errors)), sum(rows.errors.values()))) if n) + old_note
    if not rows.session:
        common.skipped(HARNESS, "%d CLI session logs and %d VS Code chat files hold no prompt, reply or tool call%s" % (
            len(sessions), len(chats), ": " + left.lstrip(", ") if left else ""))

    parent = {s[1]: s[2] for s in rows.session}
    for s in rows.session:  # a detached session belongs to the tree of the session it came from
        top_id, hops = s[1], 0
        while parent.get(top_id) and hops < 50:
            top_id, hops = parent[top_id], hops + 1
        if s[2]:
            s[3] = top_id
    db = common.fresh(HARNESS)
    db.executemany("INSERT INTO session VALUES(%s)" % ",".join("?" * 29), rows.session)
    db.executemany("INSERT INTO prompt VALUES(?,?,?,?,?,?,?,?)", rows.prompt)
    db.executemany("INSERT INTO tool_call VALUES(?,?,?,?,?,?,?,?)", rows.tool)
    db.executemany("INSERT INTO response VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows.resp)
    db.commit()

    one = lambda sql, *a: db.execute(sql, a).fetchone()[0]
    print("copilot: %d CLI session logs, %d VS Code chat files in %.1fs" % (len(sessions), len(chats), time.time() - t_run))
    print("  " + "  ".join("%s %d" % (tbl, one("SELECT count(*) FROM %s" % tbl))
                           for tbl in ("session", "prompt", "tool_call", "response")))
    origins = dict(db.execute("SELECT origin, count(*) FROM session WHERE t_start>=? AND t_start<? GROUP BY 1",
                              (common.Y0, common.Y1)))
    print("  in %d: %d sessions started (%s), %d prompts typed, %d replies without input tokens" % (
        common.YEAR, sum(origins.values()),
        ", ".join("%s %d" % (o, origins[o]) for o in ("typed", "dispatched", "subagent") if o in origins),
        one("SELECT count(*) FROM prompt WHERE kind IN ('typed','command') AND ts>=? AND ts<?", common.Y0, common.Y1),
        one("SELECT count(*) FROM response WHERE tok_in IS NULL AND ts>=? AND ts<?", common.Y0, common.Y1)))
    if left:
        print("  left out: " + left.lstrip(", "))
    db.close()
    print("  wrote %s" % os.path.join(common.OUT, "src_%s.sqlite" % HARNESS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
