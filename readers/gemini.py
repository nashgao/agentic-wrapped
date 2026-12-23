#!/usr/bin/env python3
"""Gemini CLI -> src_gemini.sqlite

    python3 -m readers.gemini        (from the folder that holds run.py)

Reads Gemini CLI's own folders and never writes to them:
  ~/.gemini, or $GEMINI_CLI_HOME/.gemini; and ~/.cache/.gemini, where the CLI keeps the same files when it
  runs under the macOS Seatbelt sandbox
    tmp/<project>/chats/session-<date>-<id8>.jsonl   one session as an append-only log, v0.39.0 and later
    tmp/<project>/chats/session-<date>-<id8>.json    one session as one JSON document, before that
    tmp/<project>/chats/<parent session id>/<id>.jsonl (or .json)   a subagent's session
    tmp/<project>/.project_root, projects.json       the folder behind <project>
    tmp/<project>/logs.json                          the lines typed into the terminal UI (their times only)
  <project> is a short name since v0.29.0 and the SHA-256 of the project's path before. The path is never
  guessed from the hash: it comes from .project_root, from projects.json, or from a path listed there whose
  hash is the folder's name.

Writes src_gemini.sqlite into the output folder (./out, or $WRAPPED_OUT) with the unified session / prompt /
tool_call / response tables that build.py merges. The file is recreated on every run.
With no session file on this machine the step is skipped: one line, no output file, exit status 0.

The log. A .jsonl file is read the way the CLI's own loader reads it (chatRecordingService.ts): a header
line, then message records of which the last one per id wins, `$set` (session fields; in some versions before
v0.64.0 also a full copy of the history), `$patch` (new content, removals, a new order) and `$rewindTo`. A
file that gives no header that way is read as one JSON document, as the loader does.
What the loader drops is still counted here. In current versions a rewind, an interrupted turn, a failed send
and every compression take messages back out of the conversation, but the prompt was typed, the reply's
tokens were spent and the tools ran. So every message id is written once, taken back or not. A compression or
a restored checkpoint also writes the turns it keeps a second time under new ids: those copies are left out.
They are recognised as user records that repeat the text of a prompt being removed and were written after
everything that is being removed, with no model reply among them.

Prompts. The CLI writes "user" records for much that nobody typed. A record is a prompt only if it has text and
no functionResponse part (a tool's result going back to the model). Its text is `displayContent` when the
record has one: what was submitted, before the CLI expanded @files or a custom command. It is 'injected' when
its content opens with a marker the CLI itself writes: <session_context> (the first record of a session in
current versions), <hook_context>, the editor context, a `!` shell command and its output, the loop warning, the
note on leaving plan mode, or is exactly "Please continue."; or holds <state_snapshot>, the summary a
compression leaves (counted as n_compact). Every prompt of a subagent's session is 'agent'. The rest are
'typed', or 'command' when they open with "/".

Typed or dispatched. A session file does not say whether a terminal UI or `gemini -p`, an editor or a script
drove it. Only the terminal UI writes logs.json, so a session is 'dispatched', and its prompts 'agent', when
that file has a line from before the session and one from after it and none from while it ran. Session ids
in logs.json are not used: after /clear the UI goes on logging under the old one. Anything less certain
stays 'typed'.

Times. Every record carries its own. A tool call is written twice, when the model asks for it and when it has
finished: ts is the first time and dur_ms the difference, which includes the wait for approval and, for calls
made together, the others in the batch. Where only the finished record exists, ts is its time and dur_ms is
empty. A tool call with no time takes the time of the reply that asked for it. Records without a readable
time are left out and counted.

Tokens. The CLI stores the API's counts: `input` includes `cached`, and `tool` (tokens of tool-use prompts)
is outside it, so tok_in = input - cached + tool. `thoughts` is outside `output`. A count the API did not
send is stored by the CLI as 0, not left empty.

Not recorded by Gemini CLI: its version, the provider, a stop reason, how long a reply took, cost, cache
writes. And by default it deletes sessions older than 30 days whenever it starts in a project, so a year is
rarely all there.

This reader was written from the CLI's source (main, December 2026, and tags back to v0.4.0). It has not
been run on real sessions.

Python 3.9+, standard library only.
"""
import bisect
import collections
import glob
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import common

HARNESS = "gemini"
HOME = os.environ.get("GEMINI_CLI_HOME") or common.HOME
ROOTS = (os.path.join(HOME, ".gemini"), os.path.join(HOME, ".cache", ".gemini"))

TEXT_CAP = 20000
ARG_CAP = 300
ERR_CAP = 200

# Text the CLI writes into "user" records itself. Each is a literal in its source (packages/core/src/...).
CONTEXT_OPEN = ("<session_context>", "<hook_context>")  # utils/sessionUtils.ts, isIgnoredUserContent
SNAPSHOT = "<state_snapshot>"                           # context/chatCompressionService.ts
TOOL_OPEN = (
    "Here is the user's editor context as a JSON object. This is for your information only.",  # core/client.ts
    "Here is a summary of changes in the user's editor context, in JSON format. This is for your information only.",
    "I ran the following shell command:",   # packages/cli/src/ui/hooks/useExecutionLifecycle.ts
    "System: Potential loop detected.",     # core/client.ts, _recoverFromLoop
    "User has manually exited Plan Mode.",  # utils/approvalModeUtils.ts
)
TOOL_EXACT = ("Please continue.",)          # core/client.ts and core/geminiChat.ts

FINISHED = {"success": 1, "error": 0, "cancelled": 0}  # scheduler/types.ts; any other status has not finished
ARG_KEYS = ("command", "file_path", "absolute_path", "path", "dir_path", "directory", "pattern", "query", "url",
            "prompt", "objective", "name", "title", "reason")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
MS = timedelta(milliseconds=1)

# ---------------------------------------------------------------- helpers


def clean(s):
    """Make a str safe for SQLite (lone surrogates from JSON escapes)."""
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return s.encode("utf-8", "replace").decode("utf-8")


def read_json(path):
    try:
        with open(path, "rb") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def when(s):
    """'2026-03-05T10:00:00.000Z', as the CLI writes every time -> unix ms. None when it is not one."""
    if not isinstance(s, str) or not s:
        return None
    try:
        d = datetime.fromisoformat(s[:-1] + "+00:00" if s[-1] in "Zz" else s)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return (d - EPOCH) // MS


def parts(v):
    """A content value is a str, one part, or a list of them."""
    if isinstance(v, list):
        return v
    return [] if v is None else [v]


def text_of(v):
    """Text parts joined as they were split; thoughts left out."""
    out = []
    for p in parts(v):
        if isinstance(p, str):
            out.append(p)
        elif isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought"):
            out.append(p["text"])
    return "".join(out)


def prompt_of(rec):
    """-> (the text as submitted, the text sent to the model) for a user record that is a prompt, else None."""
    if rec.get("type") != "user":
        return None
    content = rec.get("content")
    if any(isinstance(p, dict) and "functionResponse" in p for p in parts(content)):
        return None  # a tool's result
    sent = text_of(content)
    shown = text_of(rec.get("displayContent")) or sent
    return (shown, sent) if shown.strip() else None


def from_tool(sent):
    """True when the CLI wrote this text itself."""
    s = sent.lstrip()
    return s.startswith(CONTEXT_OPEN) or s.startswith(TOOL_OPEN) or s.rstrip() in TOOL_EXACT or SNAPSHOT in s


def is_message(rec):
    return isinstance(rec, dict) and isinstance(rec.get("id"), str) and "$patch" not in rec


def number(d, key):
    v = d.get(key)
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 1 << 53 else None


def name(v):
    """A str the file gives for an id, a model or a tool, safe for SQLite. None when it gives none."""
    return clean(v) if isinstance(v, str) and v else None


def usage(t):
    """-> (in, out, reasoning, cache read), None where the record has no number."""
    if not isinstance(t, dict):
        return (None,) * 4
    inp, cached, tool = number(t, "input"), number(t, "cached"), number(t, "tool")
    tok_in = None if inp is None else max(0, inp - (cached or 0)) + (tool or 0)
    return tok_in, number(t, "output"), number(t, "thoughts"), cached


def tool_arg(a):
    """Main argument of a tool call: the command, the path, the query."""
    if not isinstance(a, dict) or not a:
        return None
    qs = a.get("questions")
    if isinstance(qs, list) and qs and isinstance(qs[0], dict):
        return str(qs[0].get("question") or "")[:ARG_CAP]
    for key in ARG_KEYS:
        v = a.get(key)
        if isinstance(v, str) and v:
            return v[:ARG_CAP]
    return json.dumps(a, ensure_ascii=False)[:ARG_CAP]


def failure(call):
    """What a failed tool call said: the error in its functionResponse, or what the UI showed."""
    for p in parts(call.get("result")):
        fr = p.get("functionResponse") if isinstance(p, dict) else None
        r = fr.get("response") if isinstance(fr, dict) else None
        if isinstance(r, dict) and isinstance(r.get("error"), str) and r["error"]:
            return r["error"]
    shown = call.get("resultDisplay")
    return shown if isinstance(shown, str) and shown else None


def top(counter):
    """Most common key; ties broken by first insertion."""
    best = None
    for k, v in counter.items():
        if best is None or v > counter[best]:
            best = k
    return best


# ---------------------------------------------------------------- one session file

class Replay:
    """A session log applied record by record, as createJsonlRecordAccumulator in chatRecordingService.ts does.
    `live` is the conversation the CLI would load. `msgs` is every message the file ever held."""

    def __init__(self):
        self.meta = {}
        self.msgs = {}     # message id -> its last record
        self.live = {}     # ids in the conversation, in the loader's order
        self.order = []    # ids in the order they were first written
        self.seq = {}      # id -> its place in `order`
        self.asked = {}    # (message id, tool call id) -> (timestamp, status) when the call was first written
        self.copies = set()
        self.bad = self.rewinds = 0

    def feed(self, rec):
        if not isinstance(rec, dict):
            return
        if isinstance(rec.get("$rewindTo"), str):
            self.rewind(rec["$rewindTo"])
        elif isinstance(rec.get("$patch"), (dict, list)):
            if isinstance(rec["$patch"], dict):
                self.patch(rec["$patch"])
        elif is_message(rec):
            self.put(rec)
        elif isinstance(rec.get("$set"), (dict, list)):
            if isinstance(rec["$set"], dict):
                self.set(rec["$set"])
        elif isinstance(rec.get("sessionId"), str) and isinstance(rec.get("projectHash"), str):
            self.header(rec)

    def header(self, rec):
        self.meta.update((k, v) for k, v in rec.items() if k != "messages")
        for m in rec.get("messages") if isinstance(rec.get("messages"), list) else ():
            if is_message(m):
                self.put(m)

    def put(self, rec):
        mid = rec["id"]
        if mid not in self.seq:
            self.seq[mid] = len(self.order)
            self.order.append(mid)
        self.msgs[mid] = rec
        self.live[mid] = None  # a known id keeps its place, a new or returning one goes last
        calls = rec.get("toolCalls")
        for k, c in enumerate(calls if isinstance(calls, list) else ()):
            if isinstance(c, dict):
                self.asked.setdefault((mid, c["id"] if isinstance(c.get("id"), str) else k),
                                      (c.get("timestamp"), c.get("status")))

    def set(self, s):
        if isinstance(s.get("messages"), list):  # a full copy of the history replaces it
            before, self.live = self.live, {}
            for m in s["messages"]:
                if is_message(m):
                    self.put(m)
            self.rewritten([i for i in before if i not in self.live])
        self.meta.update((k, v) for k, v in s.items() if k != "messages")

    def rewind(self, mid):
        """That message and everything after it leave the conversation; an unknown id empties it."""
        self.rewinds += 1
        if mid not in self.live:
            self.live.clear()
            return
        ids = list(self.live)
        for i in ids[ids.index(mid):]:
            del self.live[i]

    def patch(self, p):
        if isinstance(p.get("id"), str):
            self.patch_one(p)
        for u in p.get("updates") if isinstance(p.get("updates"), list) else ():
            if isinstance(u, dict) and isinstance(u.get("id"), str):
                self.patch_one(u)
        if isinstance(p.get("removeIds"), list):
            gone = [i for i in p["removeIds"] if isinstance(i, str) and i in self.live]
            for i in gone:
                self.live.pop(i, None)
            self.rewritten(gone)
        if isinstance(p.get("orderIds"), list):
            last = dict.fromkeys(i for i in p["orderIds"] if isinstance(i, str) and i in self.live)
            self.live = {**{i: None for i in self.live if i not in last}, **last}

    def patch_one(self, u):
        if u["id"] not in self.live:
            return
        rec = self.msgs[u["id"]]
        if "content" in u:
            rec["content"] = u["content"]
        calls = rec.get("toolCalls")
        if isinstance(u.get("toolCalls"), list) and rec.get("type") == "gemini" and isinstance(calls, list):
            by_id = {c["id"]: c for c in reversed(calls) if isinstance(c, dict) and isinstance(c.get("id"), str)}
            for t in u["toolCalls"]:
                if isinstance(t, dict) and "result" in t and isinstance(t.get("id"), str) and t["id"] in by_id:
                    by_id[t["id"]]["result"] = t["result"]

    def rewritten(self, gone):
        """Messages were taken out of the history other than by a rewind. If records written after all of them
        hold no model reply, the CLI was rewriting the history (a compression, a restored checkpoint): a
        prompt among those records that repeats a removed one is the CLI's copy of it, not a new prompt."""
        texts = collections.Counter()
        newest = -1
        for i in gone:
            newest = max(newest, self.seq[i])
            p = prompt_of(self.msgs[i])
            if p:
                texts[p[0]] += 1
        if not texts:
            return
        found = []
        for k in range(newest + 1, len(self.order)):
            i = self.order[k]
            rec = self.msgs[i]
            if rec.get("model") or rec.get("tokens"):
                return
            p = prompt_of(rec) if i in self.live else None
            if p and texts[p[0]] > 0:
                texts[p[0]] -= 1
                found.append(i)
        self.copies.update(found)


def load(path):
    """-> Replay of one session file. Raises when the CLI could not load the file either."""
    r = Replay()
    with open(path, "rb") as fh:
        for raw in fh:
            if not raw.strip():
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                r.bad += 1
                continue
            r.feed(rec)
    if r.meta.get("sessionId") and r.meta.get("projectHash"):
        return r
    with open(path, "rb") as fh:  # not a log: one JSON document, the format before v0.39.0
        doc = json.load(fh)
    if not isinstance(doc, dict) or "sessionId" not in doc:
        raise ValueError("no session in this file")
    r = Replay()
    r.meta.update((k, v) for k, v in doc.items() if k != "messages")
    for m in doc.get("messages") if isinstance(doc.get("messages"), list) else ():
        if is_message(m):
            r.put(m)
    return r


class Session:
    """What one session file gives, before it is known whether another file holds the same session."""

    def __init__(self, path, r, nested):
        meta = r.meta
        sub = meta.get("subagentMetadata") if isinstance(meta.get("subagentMetadata"), dict) else {}
        self.path = path
        self.id = name(meta.get("sessionId"))
        self.subagent = nested is not None or meta.get("kind") == "subagent"
        self.parent = name(sub.get("parentSessionId")) or name(nested)
        self.agent = name(sub.get("agentName"))
        self.title = name(meta.get("summary"))
        self.hash = meta.get("projectHash") if isinstance(meta.get("projectHash"), str) else None
        self.t0 = self.t1 = None
        self.prompts = []  # (ts, True when the CLI wrote it, text, length)
        self.calls = []    # (ts, dur_ms, tool, ok, arg, err)
        self.resps = []    # (ts, model, in, out, reasoning, cache read)
        self.n_compact = self.copies = self.undated = self.own = 0
        self.records = len(r.msgs)
        self.taken_back = len(r.msgs) - len(r.live)
        self.bad, self.rewinds = r.bad, r.rewinds
        for t in (when(meta.get("startTime")), when(meta.get("lastUpdated"))):
            if t is not None:
                self.seen(t)
        seen_calls = set()
        for mid, rec in r.msgs.items():
            t = when(rec.get("timestamp"))
            if t is not None:
                self.seen(t)
            p = prompt_of(rec)
            if p and mid in r.copies:
                self.copies += 1
            elif p and t is None:
                self.undated += 1
            elif p:
                mine = from_tool(p[1] or p[0])
                self.n_compact += SNAPSHOT in p[1]
                self.prompts.append((t, mine, clean(p[0][:TEXT_CAP]), len(p[0])))
            if rec.get("type") != "gemini":
                continue
            if not (rec.get("model") or rec.get("tokens")):
                self.own += 1  # a placeholder or a re-recorded turn: the CLI wrote it, no model did
            elif t is None:
                self.undated += 1
            else:
                self.resps.append((t, name(rec.get("model"))) + usage(rec.get("tokens")))
            calls = rec.get("toolCalls")
            for k, c in enumerate(calls if isinstance(calls, list) else ()):
                if not isinstance(c, dict):
                    continue
                cid = c["id"] if isinstance(c.get("id"), str) else k
                if isinstance(cid, str):  # a call id is written under one reply only; keep it so
                    if cid in seen_calls:
                        continue
                    seen_calls.add(cid)
                first, status0 = r.asked.get((mid, cid), (None, None))
                status = c.get("status") if isinstance(c.get("status"), str) else None
                began, ended = when(first), when(c.get("timestamp"))
                ts = began if began is not None else ended if ended is not None else t
                if ts is None:
                    self.undated += 1
                    continue
                self.seen(ts)
                dur = None
                waited = isinstance(status0, str) and status0 not in FINISHED
                if waited and status in FINISHED and began is not None and ended is not None:
                    self.seen(ended)
                    dur = max(0, ended - began)
                ok = FINISHED.get(status)
                arg = tool_arg(c.get("args"))
                err = failure(c) if ok == 0 else None
                self.calls.append((ts, dur, name(c.get("name")) or "?", ok,
                                   clean(arg) if arg else None, clean(err[:ERR_CAP]) if err else None))

    def seen(self, t):
        if self.t0 is None or t < self.t0:
            self.t0 = t
        if self.t1 is None or t > self.t1:
            self.t1 = t

    def used(self):
        return bool(self.resps or self.calls or any(not mine for _, mine, _, _ in self.prompts))

    def rank(self):
        """Of two files with the same session, the CLI lists the one updated last; then the fuller, then the log."""
        return (self.t1, self.records, self.path.endswith(".jsonl"))


# ---------------------------------------------------------------- the folders around it

class Folder:
    """One tmp/<project> folder: the project's path, and when lines were typed into the terminal UI there."""

    def __init__(self, path, known):
        self.path = path
        self.known = known
        self.dir = known.get(os.path.basename(path))
        self.times = None

    def where(self, project_hash):
        return self.dir or self.known.get(project_hash)

    def nothing_typed(self, t0, t1):
        """True when logs.json has lines from before t0 and from after t1 and none in between."""
        if self.times is None:
            log = read_json(os.path.join(self.path, "logs.json"))
            stamps = (when(e.get("timestamp")) for e in (log if isinstance(log, list) else ())
                      if isinstance(e, dict) and e.get("type") == "user")
            self.times = sorted(t for t in stamps if t is not None)
        i = bisect.bisect_left(self.times, t0)
        return 0 < i == bisect.bisect_right(self.times, t1) < len(self.times)


def project_paths(root):
    """-> {folder name under tmp: the project's path}, from the .project_root markers and projects.json."""
    paths = {}
    registry = read_json(os.path.join(root, "projects.json"))
    registry = registry.get("projects") if isinstance(registry, dict) else None
    for path, name in registry.items() if isinstance(registry, dict) else ():
        if isinstance(name, str) and path:
            paths[name] = path
    for marker in glob.glob(os.path.join(glob.escape(root), "tmp", "*", ".project_root")):
        try:
            with open(marker, encoding="utf-8", errors="replace") as fh:
                path = fh.read(8192).strip()
        except OSError:
            continue
        if path:
            paths[os.path.basename(os.path.dirname(marker))] = path
    for path in list(paths.values()):  # the folder a project had before v0.29.0 is named by this hash
        paths.setdefault(hashlib.sha256(path.encode("utf-8", "surrogatepass")).hexdigest(), path)
    return paths


def session_files(root):
    """-> [(path, folder of the project, id of the parent session for a nested file)]"""
    chats = os.path.join(glob.escape(root), "tmp", "*", "chats")
    found = []
    for pattern in ("session-*.jsonl", "session-*.json"):
        for path in glob.glob(os.path.join(chats, pattern)):
            found.append((path, os.path.dirname(os.path.dirname(path)), None))
    for pattern in ("*.jsonl", "*.json"):
        for path in glob.glob(os.path.join(chats, "*", pattern)):
            parent = os.path.dirname(path)
            found.append((path, os.path.dirname(os.path.dirname(parent)), os.path.basename(parent)))
    return sorted(found)


def main():
    t_run = time.time()
    files = [(root, f) for root in ROOTS for f in session_files(root)]
    if not files:
        common.skipped(HARNESS, "no session files in %s" % os.path.join(ROOTS[0], "tmp"))

    errors = collections.Counter()
    kept = {}     # session id -> (Session, Folder)
    folders = {}
    known = {}
    n_bad = n_empty = n_unused = n_repeat = 0
    for root, (path, folder, nested) in files:
        try:
            s = Session(path, load(path), nested)
        except Exception as e:  # count and leave out the file rather than abort the whole run
            errors[type(e).__name__] += 1
            continue
        n_bad += s.bad
        if s.id is None or s.t0 is None:
            n_empty += 1
            continue
        if not s.used():  # opened and closed again without a word
            n_unused += 1
            continue
        if root not in known:
            known[root] = project_paths(root)
        if folder not in folders:
            folders[folder] = Folder(folder, known[root])
        if s.id in kept:
            n_repeat += 1
            if s.rank() <= kept[s.id][0].rank():
                continue
        kept[s.id] = (s, folders[folder])

    parents = {sid: s.parent for sid, (s, _) in kept.items() if s.subagent and s.parent and s.parent != sid}
    sessions, prompts, tools, resps = [], [], [], []
    n_taken = n_copies = n_undated = n_own = n_rewinds = 0
    for sid, (s, folder) in kept.items():
        n_taken += s.taken_back
        n_copies += s.copies
        n_undated += s.undated
        n_own += s.own
        n_rewinds += s.rewinds
        cwd = name(folder.where(s.hash))
        root_id, walked = sid, set()
        while root_id in parents and root_id not in walked:
            walked.add(root_id)
            root_id = parents[root_id]
        if s.subagent:
            origin = "subagent"
        elif any(not mine for _, mine, _, _ in s.prompts) and folder.nothing_typed(s.t0, s.t1):
            origin = "dispatched"
        else:
            origin = "typed"
        n_user = 0
        for ts, mine, text, chars in s.prompts:
            if mine:
                kind = "injected"
            elif origin != "typed":
                kind = "agent"
            else:
                kind = "command" if text.lstrip().startswith("/") else "typed"
            n_user += kind != "injected"
            prompts.append((HARNESS, sid, ts, cwd, kind, text, chars, "transcript"))
        for ts, dur, tool, ok, arg, err in s.calls:
            tools.append((HARNESS, sid, ts, dur, tool, ok, arg, err))
        models = collections.Counter()
        tok = [None] * 4
        for ts, model, *counts in s.resps:
            for k in range(4):
                if counts[k] is not None:
                    tok[k] = (tok[k] or 0) + counts[k]
            if model:
                models[model] += 1
            resps.append((HARNESS, sid, ts, None, model, None, None, counts[0], counts[1], counts[2], counts[3],
                          None, None, None))
        try:
            size = os.path.getsize(s.path)
        except OSError:
            size = None
        sessions.append((
            HARNESS, sid, parents.get(sid), root_id, origin, cwd, s.title, s.agent,
            top(models), None, None, None, None, s.t0, s.t1,
            n_user, len(s.resps), len(s.calls), sum(1 for c in s.calls if c[3] == 0), tok[0], tok[1], tok[2], tok[3],
            None, None, s.n_compact, 0, size, s.path,
        ))

    db = common.fresh(HARNESS)
    db.executemany("INSERT INTO session VALUES(%s)" % ",".join("?" * 29), sessions)
    db.executemany("INSERT INTO prompt VALUES(?,?,?,?,?,?,?,?)", prompts)
    db.executemany("INSERT INTO tool_call VALUES(?,?,?,?,?,?,?,?)", tools)
    db.executemany("INSERT INTO response VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", resps)
    db.commit()

    one = lambda sql, *a: db.execute(sql, a).fetchone()[0]
    n_old = sum(1 for _, f in files if f[0].endswith(".json"))
    print("gemini: %d session files%s in %.1fs" % (
        len(files), ", %d of them from before v0.39.0" % n_old if n_old else "", time.time() - t_run))
    print("  " + "  ".join("%s %d" % (tbl, one("SELECT count(*) FROM %s" % tbl))
                           for tbl in ("session", "prompt", "tool_call", "response")))
    origins = dict(db.execute("SELECT origin, count(*) FROM session WHERE t_start>=? AND t_start<? GROUP BY 1",
                              (common.Y0, common.Y1)))
    print("  in %d: %d sessions started (%s), %d prompts typed" % (
        common.YEAR, sum(origins.values()),
        ", ".join("%s %d" % (o, origins[o]) for o in ("typed", "dispatched", "subagent") if o in origins),
        one("SELECT count(*) FROM prompt WHERE kind IN ('typed','command') AND ts>=? AND ts<?", common.Y0, common.Y1)))
    if n_taken or n_rewinds:
        print("  counted although taken back later (rewind, interrupted turn, compression): messages %d, in %d rewinds"
              % (n_taken, n_rewinds))
    if n_unused or n_bad or n_empty or n_repeat or errors or n_copies or n_own or n_undated:
        print("  left out: sessions opened and never used %d, unparseable lines %d, files without a session id or a "
              "dated record %d, files repeating a session id %d, files that failed to read %d%s, prompts the CLI "
              "re-recorded %d, model turns the CLI wrote itself %d, records without a time %d" % (
                  n_unused, n_bad, n_empty, n_repeat, sum(errors.values()),
                  " (%s)" % ", ".join(sorted(errors)) if errors else "", n_copies, n_own, n_undated))
    db.close()
    print("  wrote %s" % os.path.join(common.OUT, "src_%s.sqlite" % HARNESS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
