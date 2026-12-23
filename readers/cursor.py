#!/usr/bin/env python3
"""Cursor -> src_cursor.sqlite        (the app was renamed Grok Build on 2026-11-30; its folders kept the Cursor names)

    python3 -m readers.cursor        (from the folder that holds run.py)

Cursor is closed source and publishes no storage format. Everything below comes from write-ups other people made
from their own installs and from tools that read these files; the test names each one beside the sample it
supports. This reader has not been run on real sessions: no Cursor data was on the machine it was written on.

Reads three stores and never writes to them: every database is opened through common.readonly.

  1. The editor, Cursor 3.x up to 3.33 (December 2026), the store most people have.
     ~/Library/Application Support/Cursor, ~/.config/Cursor or $XDG_CONFIG_HOME/Cursor, %APPDATA%\\Cursor
       User/globalStorage/state.vscdb, table cursorDiskKV, read by key range, one conversation at a time:
         composerData:<id>                  a conversation ("composer"): title, model, folder, subagents
         bubbleId:<id>:<bubble>             one message, reasoning block or tool call with its result
         composerConvHeaders:<id>:<NNNNNN>  the ordered list of its bubbles (3.26/3.27 on); before that the
                                            list is inline in composerData.fullConversationHeadersOnly
       table composerHeaders (3.12/3.24 on) and ItemTable 'composer.composerHeaders' (3.0 on): the folder of
         a conversation that does not name one itself, and which conversations are subagents
       User/workspaceStorage/<id>/workspace.json, and that folder's state.vscdb with the per-folder list of
         conversations that Cursor 2.x kept
     composerData._v 13 to 18 were seen in 2026 and are all read the same way: one row per bubble, the tool call
     on the bubble. A higher _v is read that way too and counted in the closing lines. A conversation kept inside
     its composerData row (the layout before bubble rows, no documented times) is left out and counted.
  2. The command-line agent (cursor-agent / agent), builds 2026.10 to 2026.12.
     ~/.cursor, $CURSOR_CONFIG_DIR, $CURSOR_DATA_DIR or $XDG_CONFIG_HOME/cursor
       chats/<md5 of working directory>/<chat>/store.db   table meta: one row of hex-encoded JSON that names the
                                                          root blob; table blobs: the conversation, by hash
       chats/.../<chat>/meta.json, prompt_history.json    start, last change, folder, title; the lines typed
       acp-sessions/<id>/store.db, meta.json              chats another program drove through `agent acp`
     From the root blob: the JSON messages sent to the model (prompts, replies, tool calls, tool results), the
     messages a compaction archived, and the subagents kept inside the chat. The times are in protocol buffer
     records with no published schema: a prompt's start (UserMessage field 25), whether the app wrote it
     (field 5) and a tool call's start and end (ToolCall fields 59, 60) are read by field number, as two tools
     that read these stores do. A wrong number yields no time, not a wrong one: a value outside 2000-2100 is
     dropped, and the record falls back to the rules under "Times".
  3. The transcript files and the store of the app's new Agents Window (December 2026).
     ~/.cursor/projects/<folder>/agent-transcripts/<id>/<id>.jsonl (also <id>.jsonl, <id>/subagents/<sub>.jsonl)
     ~/.grok/agent-host-daemon or $MOLTEN_GLASS_DAEMON_DIR, ~/.grok/agent-host, ~/.cursor-agents, ~/.molten-glass
       (and a backends/* or hosts/* folder inside one), each with projects/<folder>/agent-transcripts/ as
       above, sessions/<id>/meta.json and data.sqlite
     A transcript is a copy of a conversation the editor or the command-line agent also keeps: it is read only
     for a session no other store gave, which is every session of the new store (whose session.sqlite is not
     read), a chat deleted from the editor, and a chat whose store.db cannot be read. It holds prompts, replies
     and tool calls: no tool result (ok is NULL), no model, and no time but a minute-precise tag on a prompt.
     A session of the new store that has no transcript is left out and counted.

Writes src_cursor.sqlite into the output folder (./out, or $WRAPPED_OUT) with the unified session / prompt /
tool_call / response tables that build.py merges. The file is recreated on every run.
With none of these stores on this machine the step is skipped: one line, no output file, exit status 0.

A session is written once. Its id is the composer id, the chat id or the session id, which the stores share: an
editor conversation wins over a chat store, and both win over a transcript or a new-store session of the same id
(the app copied older chats into the new store under their old ids; turns added there afterwards are not read).

Typed or not, from what each store records:
  editor       a user bubble with modelInfo or agentMode was submitted by a person. One without both, after the
               first that has them, was put in by the agent (a command's output fed back) -> 'injected'. In a
               conversation whose user bubbles never carry those fields (older builds) every one counts as typed.
  command line a user message wrapped in <user_query> is a prompt; other user messages are context and are not
               written. A prompt whose UserMessage record is marked simulated -> 'injected'. A chat with a
               prompt_history.json was typed into; one without, started after this machine's first chat that has
               one, was not (a -p run from a script) -> 'dispatched'; before that -> 'unknown', counted as typed.
  transcript   a user line with <user_query> is a prompt, one without is 'injected'. A transcript whose chat no
               other file describes says nothing about who started it -> 'unknown', counted as typed.
  subagents    editor: listed in the parent's subagentComposerIds, or id "task-<tool call id>" matched to the
               parent's tool call, or subagentInfo.parentRequestId matched to the parent's prompt, or flagged in
               composerHeaders. Command line: meta.subagentInfo, or kept inside the parent's root blob. New store:
               data.sqlite 'agentHostDaemon:execConfig:<id>'. Transcripts: the subagents/ folder.
               Their prompts are 'agent', as are those of a dispatched session.

Times. A record uses its own time: a bubble's createdAt, startedAtMs or timingInfo, else its entry in the header
list; a command-line prompt's protocol buffer time, else the <timestamp> tag in its text (to the minute). A
record with no time takes a bound, and the closing lines say how many did: a prompt the time of the next dated
record (the reply to it), anything else the end of the dated record before it, and failing both the session's
recorded start (for a subagent's transcript, its parent's first record). Command-line replies always take that
bound. A record with no bound either is left out and counted.

What Cursor does not record here: tokens and cost (tokenCount is zero and usageData empty in every store, so
all token columns are NULL), the provider, a stop reason, the app's version. A reply's model is the bubble's
own modelInfo, else that of the prompt it answers (editor), or the model a reasoning block names (command line).
A reply is a run of assistant bubbles up to and including its tool calls (editor), or one assistant message.

Python 3.9+, standard library only.
"""
import calendar
import collections
import glob
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse

import common

HARNESS = "cursor"
HOME = common.HOME
ENV = os.environ.get

TEXT_CAP = 20000
ARG_CAP = 300
ERR_CAP = 200
BLOB_CAP = 8 << 20          # a larger blob of a chat store is a file snapshot or a whole-file edit: passed over
KNOWN_V = 18                # the highest composerData._v the sources describe
T_MIN, T_MAX = 946684800000, 4102444800000   # 2000 and 2100, in unix ms: anything else is not a time

ARG_KEYS = ("command", "pattern", "glob_pattern", "globPattern", "query", "search_term", "path", "file_path",
            "target_file", "targetFile", "relativeWorkspacePath", "relative_workspace_path", "url", "toolName",
            "description", "prompt")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
RE_ISO = re.compile(r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(?:[.,](\d{1,9}))?\s*(Z|[+-]\d\d:?\d\d)?$")
RE_TAG = re.compile(r"<timestamp>[A-Za-z]+, ([A-Za-z]{3}) (\d{1,2}), (\d{4}), (\d{1,2}):(\d{2}) (AM|PM) "
                    r"\(UTC(?:([+-])(\d{1,2})(?::(\d{2}))?)?\)</timestamp>\s*")
RE_SLASH = re.compile(r"/[A-Za-z][\w:.-]*(\s|$)")
RE_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
RE_HEX64 = re.compile(r"[0-9a-f]{64}$")
RE_NAME = re.compile(r"[\w.-]+$")


def existing(*paths):
    """Those of the folders that exist, each once."""
    seen, out = set(), []
    for p in paths:
        if p and os.path.isdir(p) and os.path.realpath(p) not in seen:
            seen.add(os.path.realpath(p))
            out.append(p)
    return out


APP = os.path.join(HOME, "Library", "Application Support", "Cursor")
DOT = os.path.join(HOME, ".cursor")
DAEMON = os.path.join(HOME, ".grok", "agent-host-daemon")
XDG = ENV("XDG_CONFIG_HOME")
EDITOR = existing(APP, XDG and os.path.join(XDG, "Cursor"), os.path.join(HOME, ".config", "Cursor"),
                  ENV("APPDATA") and os.path.join(ENV("APPDATA"), "Cursor"))
CLI = existing(ENV("CURSOR_CONFIG_DIR"), ENV("CURSOR_DATA_DIR"), XDG and os.path.join(XDG, "cursor"), DOT)
HOST = existing(*[inner for base in (ENV("MOLTEN_GLASS_DAEMON_DIR"), DAEMON, os.path.join(HOME, ".grok", "agent-host"),
                                     os.path.join(HOME, ".cursor-agents"), os.path.join(HOME, ".molten-glass")) if base
                  for inner in [base] + sorted(glob.glob(os.path.join(glob.escape(base), "backends", "*")))
                  + sorted(glob.glob(os.path.join(glob.escape(base), "hosts", "*")))])

# ---------------------------------------------------------------- helpers


def clean(s):
    """Make a str safe for SQLite (lone surrogates from JSON escapes)."""
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return s.encode("utf-8", "replace").decode("utf-8")


def loads(v):
    """JSON text -> its value. None when it is not JSON."""
    try:
        return json.loads(v)
    except (ValueError, TypeError, RecursionError):
        return None


def read_json(path):
    try:
        with open(path, "rb") as fh:
            d = loads(fh.read())
    except OSError:
        return {}
    return d if isinstance(d, dict) else {}


def seq(v):
    return v if isinstance(v, list) else ()


def sub(d, *keys):
    """d[k1][k2]... -> a dict, an empty one when the path is not there."""
    for k in keys:
        d = d.get(k) if isinstance(d, dict) else None
    return d if isinstance(d, dict) else {}


def stamp(v, loose=False):
    """A number of unix milliseconds -> int, None when it is not a time. loose: seconds, micro- and nanoseconds too."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v < 1e19:
        return None
    if loose:
        v = v / 1e6 if v > 1e17 else v / 1e3 if v > 1e14 else v * 1000 if v < 1e11 else v
    return int(v) if T_MIN <= v < T_MAX else None


def when(v):
    """Unix milliseconds or an ISO 8601 string (read as UTC when it names no zone) -> unix ms, None when neither."""
    if not isinstance(v, str):
        return stamp(v)
    m = RE_ISO.match(v.strip())
    if not m:
        return None
    try:
        t = calendar.timegm(tuple(int(x) for x in m.groups()[:6])) * 1000 + int((m.group(7) or "0").ljust(3, "0")[:3])
    except (ValueError, OverflowError):
        return None
    zone = m.group(8)
    if zone and zone != "Z":
        t -= (1 if zone[0] == "+" else -1) * (int(zone[1:3]) * 60 + int(zone[-2:])) * 60000
    return stamp(t)


def tag_ms(text):
    """<timestamp>Thursday, Oct 1, 2026, 6:00 AM (UTC-4)</timestamp> heading a prompt -> unix ms, to the minute."""
    m = RE_TAG.search(text)
    if not m or m.group(1) not in MONTHS:
        return None
    hour = int(m.group(4)) % 12 + (12 if m.group(6) == "PM" else 0)
    try:
        t = calendar.timegm((int(m.group(3)), MONTHS.index(m.group(1)) + 1, int(m.group(2)), hour, int(m.group(5)), 0))
    except (ValueError, OverflowError):
        return None
    off = (int(m.group(8) or 0) * 60 + int(m.group(9) or 0)) * (-1 if m.group(7) == "-" else 1)
    return stamp((t - off * 60) * 1000)


def user_query(text):
    """What the person typed, out of the <user_query> wrapper Cursor sends it to the model in. None: no wrapper."""
    parts, at = [], 0
    while True:
        a = text.find("<user_query>", at)
        if a < 0:
            break
        b = text.find("</user_query>", a)
        parts.append(text[a + 12:b if b >= 0 else len(text)].strip())
        if b < 0:
            break
        at = b + 13
    return "\n".join(parts) if parts else None


def parts_text(v):
    """Text of a message: a str, or a list of parts whose text parts are joined."""
    if isinstance(v, str):
        return v
    return "".join(p["text"] for p in seq(v) if isinstance(p, dict) and p.get("type") == "text"
                   and isinstance(p.get("text"), str))


def tool_arg(a):
    """Main argument of a tool call: the command, the query, the path. Takes the arguments or their JSON text."""
    if isinstance(a, str):
        parsed = loads(a)
        if not isinstance(parsed, dict):
            return clean(a[:ARG_CAP]) or None
        a = parsed
    if not isinstance(a, dict) or not a:
        return None
    kind = a.get("subagent_type")
    if isinstance(kind, str) and kind:
        return clean(("%s: %s" % (kind, a.get("description") or ""))[:ARG_CAP])
    for key in ARG_KEYS:
        v = a.get(key)
        if isinstance(v, str) and v:
            return clean(v[:ARG_CAP])
    return clean(json.dumps(a, ensure_ascii=False)[:ARG_CAP])


def named_tool(name, args):
    """A call through CallDynamicTool / CallMcpTool carries the real tool's name and arguments inside."""
    if name in ("CallDynamicTool", "CallMcpTool") and isinstance(args, dict) and isinstance(args.get("toolName"), str):
        return args["toolName"] or name, args.get("arguments") if isinstance(args.get("arguments"), dict) else args
    return name if isinstance(name, str) and name else "?", args


def top(counter):
    """Most common key; ties broken by first insertion."""
    best = None
    for k, v in counter.items():
        if best is None or v > counter[best]:
            best = k
    return best


def uri_path(uri):
    """file:///work/app -> /work/app. An address on another machine (ssh, container, WSL) -> None."""
    if not isinstance(uri, str) or not uri.startswith("file://"):
        return None
    try:
        u = urllib.parse.urlsplit(uri)
    except ValueError:
        return None
    if u.netloc not in ("", "localhost"):
        return None
    p = urllib.parse.unquote(u.path)
    return (p[1:] if re.match(r"/[A-Za-z]:", p) else p) or None


def slug(path):
    """The name Cursor gives a working directory under projects/: every run of other characters becomes '-'."""
    return re.sub(r"[^A-Za-z0-9]+", "-", path).strip("-")


def sub_id(name, parent):
    return name if RE_UUID.match(name) else "%s/%s" % (parent, name)


def open_ro(path):
    """A read-only connection that returns text as bytes, so one badly encoded row cannot stop a scan.
    Raises sqlite3.Error here, not at the first query, for a file that is locked or is not a database."""
    db = common.readonly(path)
    db.text_factory = bytes
    try:
        db.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.Error:
        db.close()
        raise
    return db


def varint(buf, i):
    v = shift = 0
    while True:
        if i >= len(buf) or shift > 63:
            raise ValueError("not a varint")
        b = buf[i]
        i += 1
        v |= (b & 0x7F) << shift
        if b < 0x80:
            return v, i
        shift += 7


def pb(buf):
    """Protocol buffer wire format -> [(field number, wire type, value)]: an int for a varint, bytes otherwise."""
    out, i, n = [], 0, len(buf)
    while i < n:
        key, i = varint(buf, i)
        wire = key & 7
        if wire == 0:
            v, i = varint(buf, i)
        elif wire in (1, 2, 5):
            size = 8 if wire == 1 else 4
            if wire == 2:
                size, i = varint(buf, i)
            if i + size > n:
                raise ValueError("cut short")
            v = bytes(buf[i:i + size])
            i += size
        else:
            raise ValueError("wire type %d" % wire)
        if key < 8:
            raise ValueError("field 0")
        out.append((key >> 3, wire, v))
    return out


def first(fields, number, wire=2):
    for f, w, v in fields:
        if f == number and w == wire:
            return v
    return None


def hashes(fields, number):
    """Every 32-byte value of this field, as the hex id of the blob it names."""
    return [v.hex() for f, w, v in fields if f == number and w == 2 and len(v) == 32]


def text_of(v):
    return v.decode("utf-8", "replace") if isinstance(v, bytes) and v else None


def name_of(v):
    """An id out of JSON, usable as a dictionary key."""
    return v if isinstance(v, str) and v else None


# ---------------------------------------------------------------- what is known about the sessions

class Notes:
    """What one store says about a session another store holds, and the counts for the closing lines."""

    def __init__(self):
        self.parent, self.agent, self.root = {}, {}, {}   # subagent session -> parent (None: not known), type, root
        self.requests = {}      # request id of an editor prompt -> its conversation
        self.spawned = {}       # subagent conversation -> the request id that started it
        self.known = {}         # session id -> {dir, title, start, end, origin}, from a chat's or a session's meta.json
        self.dirs = {}          # working directories seen, by md5 and by projects/ name
        self.host, self.pending, self.txt = [], set(), set()
        self.files = collections.Counter()
        self.unused = self.legacy = self.bad = self.other = self.newer = self.tokens = self.mirrors = 0

    def child(self, sid, parent=None, agent=None, root=None):
        if self.parent.get(sid) is None:
            self.parent[sid] = parent
        if agent and sid not in self.agent:
            self.agent[sid] = agent
        if root:
            self.root[sid] = root

    def seen_dir(self, path):
        if isinstance(path, str) and path:
            self.dirs.setdefault(hashlib.md5(path.encode("utf-8", "replace")).hexdigest(), path)
            name = slug(path)
            self.dirs[name] = path if self.dirs.get(name, path) == path else ""  # two folders, one name: not known
        return path if isinstance(path, str) and path else None


class Sess:
    """One session being put together. Records, in the order the store keeps them:
    ["p", ts, kind, text]  ["t", ts, dur_ms, tool, ok, arg, err]  ["r", ts, dur_ms, model]      ts None: no time"""

    def __init__(self, sid, src, store, origin="typed"):
        self.id, self.src, self.store, self.origin = sid, src, store, origin
        self.dir = self.title = self.agent = self.model = self.effort = self.parent = None
        self.start = self.end = self.bytes = None  # start: the bound for a record with no time; end: last change
        self.n_abort = self.n_compact = 0
        self.recs = []


def dated(recs, start):
    """Give each record without a time its bound. -> (records that have a time now, bounds used, records left out)"""
    after, t = [None] * len(recs), None
    for i in range(len(recs) - 1, -1, -1):
        after[i] = t
        if recs[i][1] is not None:
            t = recs[i][1]
    kept, before, bound, lost = [], None, 0, 0
    for r, nxt in zip(recs, after):
        if r[1] is None:
            a, b = (nxt, before) if r[0] == "p" else (before, nxt)
            r[1] = a if a is not None else b if b is not None else start
            if r[1] is None:
                lost += 1
                continue
            bound += 1
        end = r[1] if r[0] == "p" else r[1] + (r[2] or 0)
        before = end if before is None else max(before, end)
        kept.append(r)
    return kept, bound, lost


class Out:
    """The output file, written one session at a time."""

    def __init__(self):
        self.db = None
        self.ids = {}       # session id -> the store it was read from
        self.errors = collections.Counter()
        self.by = collections.Counter()
        self.bound = self.undated = self.undated_recs = self.repeated = 0

    def failed(self, e):
        self.errors[type(e).__name__] += 1

    def add(self, s, notes):
        """Write one session. -> the time of its first record, None when it was not written."""
        if not s.recs:
            notes.unused += 1
            return None
        if s.id in self.ids:
            self.repeated += 1
            return None
        recs, bound, lost = dated(s.recs, s.start)
        self.undated_recs += lost
        if not recs:
            self.undated += 1
            return None
        self.bound += bound
        self.ids[s.id] = s.store
        self.by[s.store] += 1
        if self.db is None:
            self.db = common.fresh(HARNESS)
        safe = lambda rows: [tuple(clean(v) if isinstance(v, str) else v for v in row) for row in rows]
        person = s.origin in ("typed", "unknown")
        prompts, tools, resps, models = [], [], [], collections.Counter()
        n_user = n_err = 0
        t0 = t1 = recs[0][1]
        for r in recs:
            t0, t1 = min(t0, r[1]), max(t1, r[1] if r[0] == "p" else r[1] + (r[2] or 0))
            if r[0] == "p":
                kind, text = r[2], r[3]
                if kind == "typed":
                    kind = "agent" if not person else "command" if RE_SLASH.match(text.lstrip()) else "typed"
                n_user += kind != "injected"
                prompts.append((HARNESS, s.id, r[1], s.dir, kind, text[:TEXT_CAP], len(text), "transcript"))
            elif r[0] == "t":
                n_err += r[4] == 0
                tools.append((HARNESS, s.id, r[1], r[2], r[3], r[4], r[5], r[6]))
            else:
                if r[3]:
                    models[r[3]] += 1
                resps.append((HARNESS, s.id, r[1], r[2], r[3]) + (None,) * 9)
        if s.end is not None and s.end > t1:
            t1 = s.end
        self.db.executemany("INSERT INTO session VALUES(%s)" % ",".join("?" * 29), safe([(
            HARNESS, s.id, None, s.id, s.origin, s.dir, s.title if isinstance(s.title, str) and s.title else None,
            s.agent, top(models) or s.model, None, s.effort, None, None, t0, t1, n_user, len(resps), len(tools), n_err,
            None, None, None, None, None, None, s.n_compact, s.n_abort, s.bytes, s.src)]))
        self.db.executemany("INSERT INTO prompt VALUES(?,?,?,?,?,?,?,?)", safe(prompts))
        self.db.executemany("INSERT INTO tool_call VALUES(?,?,?,?,?,?,?,?)", safe(tools))
        self.db.executemany("INSERT INTO response VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", safe(resps))
        return t0


# ---------------------------------------------------------------- 1. the editor

class Workspaces:
    """User/workspaceStorage: the folder behind a workspace id, and the conversations Cursor 2.x listed per folder."""

    def __init__(self, root):
        self.root, self.folders, self.lists = root, {}, None

    def folder(self, wid):
        if not isinstance(wid, str) or not RE_NAME.match(wid):
            return None
        if wid not in self.folders:
            self.folders[wid] = uri_path(read_json(os.path.join(self.root, wid, "workspace.json")).get("folder"))
        return self.folders[wid]

    def of(self, cid):
        if self.lists is None:
            self.lists = {}
            for path in sorted(glob.glob(os.path.join(glob.escape(self.root), "*", "state.vscdb"))):
                wid = os.path.basename(os.path.dirname(path))
                if not self.folder(wid):
                    continue
                try:
                    db = open_ro(path)
                    try:
                        row = db.execute("SELECT value FROM ItemTable WHERE key = 'composer.composerData'").fetchone()
                    finally:
                        db.close()
                except sqlite3.Error:
                    continue
                d = sub(loads(row[0]) if row else None)
                ids = [c.get("composerId") for c in seq(d.get("allComposers")) if isinstance(c, dict)]
                for one in ids + list(seq(d.get("selectedComposerIds"))) + list(seq(d.get("lastFocusedComposerIds"))):
                    if isinstance(one, str):
                        self.lists.setdefault(one, wid)
        return self.folder(self.lists.get(cid))


def bubble_time(b):
    return (when(b.get("createdAt")) or stamp(b.get("startedAtMs"))
            or next((t for t in (stamp(sub(b, "timingInfo").get(k)) for k in (
                "clientStartTime", "clientRpcSendTime", "clientSettleTime", "clientEndTime")) if t), None))


def tool_bubble(b, tfd, t):
    """A tool bubble holds the call and its result. Whether it worked is additionalData.status: toolFormerData.status
    says 'completed' for a call the user refused too, so it only counts where the other is absent."""
    more = sub(tfd, "additionalData")
    start = stamp(b.get("startedAtMs")) or stamp(more.get("startedAtMs"))
    done = stamp(b.get("completedAtMs"))
    status = more.get("status")
    if status not in ("success", "error", "rejected", "pending"):
        status = tfd.get("status")
    ok = 1 if status in ("success", "completed") else 0 if status in ("error", "rejected", "cancelled") else None
    err = None
    if ok == 0:
        err = tfd.get("error") if isinstance(tfd.get("error"), str) else None
        shown = sub(loads(err)).get("clientVisibleErrorMessage")
        err = (shown if isinstance(shown, str) else None) or err
        err = err or (tfd.get("result") if isinstance(tfd.get("result"), str) else None) or status
        err = clean(err[:ERR_CAP]) if isinstance(err, str) else status
    name = tfd.get("name") if isinstance(tfd.get("name"), str) and tfd.get("name") else "?"
    return ["t", start or t, done - start if start and done and done >= start else None, name, ok,
            tool_arg(tfd.get("params")) or tool_arg(tfd.get("rawArgs")), err]


class Editor:
    def __init__(self, out, notes, base, path):
        self.out, self.notes, self.path = out, notes, path
        self.db = open_ro(path)
        self.spaces = Workspaces(os.path.join(base, "User", "workspaceStorage"))
        self.heads, self.index = {}, {}

    def read(self):
        db, notes = self.db, self.notes
        ids = [k.decode("utf-8", "replace")[13:] for (k,) in db.execute(
            "SELECT key FROM cursorDiskKV WHERE key >= 'composerData:' AND key < 'composerData;'")]
        try:  # 3.12/3.24 on: one row per conversation
            cur = db.execute("SELECT * FROM composerHeaders")
            col = {d[0]: i for i, d in enumerate(cur.description)}
            for row in cur:
                get = lambda name: row[col[name]] if name in col else None
                self.heads[text_of(get("composerId"))] = (text_of(get("workspaceId")), get("isSubagent"),
                                                          text_of(get("subagentTypeName")), get("value"))
        except sqlite3.Error:
            pass
        try:  # 3.0 on: the same list as one JSON value
            row = db.execute("SELECT value FROM ItemTable WHERE key = 'composer.composerHeaders'").fetchone()
            for c in seq(sub(loads(row[0]) if row else None).get("allComposers")):
                if isinstance(c, dict) and isinstance(c.get("composerId"), str):
                    self.index[c["composerId"]] = c.get("workspaceIdentifier")
        except sqlite3.Error:
            pass
        self.awaited = set(i[5:] for i in ids if i.startswith("task-"))
        for cid in ids:
            try:
                self.composer(cid)
            except Exception as e:  # one conversation that cannot be read does not stop the rest
                self.out.failed(e)

    def folder(self, cid, data):
        def named(w):
            uri = sub(w, "uri")
            if isinstance(uri.get("fsPath"), str) and uri["fsPath"] and uri.get("scheme", "file") == "file":
                return uri["fsPath"]
            return self.spaces.folder(sub(w).get("id"))
        head = self.heads.get(cid)
        found = named(data.get("workspaceIdentifier")) or named(self.index.get(cid))
        if not found and head:
            found = named(sub(loads(head[3]), "workspaceIdentifier")) or self.spaces.folder(head[0])
        found = found or self.spaces.of(cid)
        if not found:
            repo = next((r.get("repoPath") for r in seq(data.get("trackedGitRepos")) if isinstance(r, dict)), None)
            found = repo if isinstance(repo, str) and repo else None
        return self.notes.seen_dir(found)

    def composer(self, cid):
        db, notes = self.db, self.notes
        row = db.execute("SELECT value FROM cursorDiskKV WHERE key = ?", ("composerData:" + cid,)).fetchone()
        if not row or row[0] is None:
            return
        data = json.loads(row[0])
        if not isinstance(data, dict):
            raise ValueError("composerData is not an object")
        size = len(row[0])
        for child in seq(data.get("subagentComposerIds")):
            child = child.get("composerId") if isinstance(child, dict) else child
            if isinstance(child, str) and child != cid:
                notes.child(child, cid)
        head = self.heads.get(cid)
        if cid.startswith("task-") or isinstance(data.get("subagentInfo"), dict) or (head and head[1]):
            notes.child(cid, agent=head[2] if head else None)
            if isinstance(sub(data, "subagentInfo").get("parentRequestId"), str):
                notes.spawned[cid] = data["subagentInfo"]["parentRequestId"]

        heads = data.get("fullConversationHeadersOnly")
        if not (isinstance(heads, list) and heads):  # 3.26/3.27 on: the list is in rows of its own, in pages
            heads, lo = [], "composerConvHeaders:%s:" % cid
            for _, v in db.execute("SELECT key, value FROM cursorDiskKV WHERE key >= ? AND key < ? ORDER BY key",
                                   (lo, lo[:-1] + ";")):
                page = loads(v)
                heads += seq(page)
                notes.bad += not isinstance(page, list)
        order, listed = {}, {}
        for h in heads:
            if isinstance(h, dict) and isinstance(h.get("bubbleId"), str):
                order.setdefault(h["bubbleId"], len(order))
                listed[h["bubbleId"]] = when(h.get("createdAt")) or stamp(h.get("startedAtMs"))

        found, lo = [], "bubbleId:%s:" % cid
        for k, v in db.execute("SELECT key, value FROM cursorDiskKV WHERE key >= ? AND key < ?", (lo, lo[:-1] + ";")):
            b = loads(v)
            if not isinstance(b, dict):
                notes.bad += v is not None
                continue
            size += len(v)
            bid = k.decode("utf-8", "replace")[len(lo):]
            t = bubble_time(b) or listed.get(bid)
            tfd = b.get("toolFormerData")
            model = sub(b, "modelInfo").get("modelName")
            model = model if isinstance(model, str) and model else None
            if sub(b, "tokenCount").get("inputTokens") or sub(b, "tokenCount").get("outputTokens"):
                notes.tokens += 1
            if isinstance(tfd, dict) and (tfd.get("name") or tfd.get("toolCallId")):
                if isinstance(tfd.get("toolCallId"), str) and tfd["toolCallId"] in self.awaited:
                    notes.child("task-" + tfd["toolCallId"], cid)
                rec = ("t", tool_bubble(b, tfd, t))
            elif b.get("type") == 1:
                if isinstance(b.get("requestId"), str) and b["requestId"]:
                    notes.requests[b["requestId"]] = cid
                marked = isinstance(b.get("modelInfo"), dict) or b.get("agentMode") is not None
                rec = ("u", t, b.get("text") if isinstance(b.get("text"), str) else "", marked, model)
            elif b.get("type") == 2:
                if not (b.get("text") or isinstance(b.get("thinking"), dict)):
                    continue  # a placeholder with nothing in it
                rec = ("a", t, model)
            else:
                notes.other += 1
                continue
            found.append(((order.get(bid, len(order)), t is None, t or 0, bid), rec))
        if not found:
            if seq(data.get("conversation")) or sub(data, "conversationMap"):
                notes.legacy += 1  # messages inside the composerData row: the layout before bubble rows
            else:
                notes.unused += 1  # every window and "new chat" leaves a draft
            return
        if isinstance(data.get("_v"), int) and data["_v"] > KNOWN_V:
            notes.newer += 1

        s = Sess(cid, self.path, "editor")
        marks, asked_of, reply, after_tool = False, None, None, False
        for _, rec in sorted(found, key=lambda f: f[0]):
            if rec[0] == "u":
                marks = marks or rec[3]
                s.recs.append(["p", rec[1], "typed" if rec[3] or not marks else "injected", rec[2]])
                asked_of, reply, after_tool = rec[4] or asked_of, None, False
            elif rec[0] == "t":
                if reply is None:  # a reply that is only tool calls
                    reply = ["r", rec[1][1], None, asked_of]
                    s.recs.append(reply)
                s.recs.append(rec[1])
                after_tool = True
            elif reply is None or after_tool:  # text or reasoning after a tool call is the model's next reply
                reply, after_tool = ["r", rec[1], None, rec[2] or asked_of], False
                s.recs.append(reply)
            elif rec[2]:
                reply[3] = rec[2]
        cfg = sub(data, "modelConfig")  # the model picked last: only for a conversation whose bubbles name none
        s.model = asked_of or name_of(cfg.get("modelName"))
        s.effort = next((p["value"] for m in seq(cfg.get("selectedModels")) for p in seq(sub(m).get("parameters"))
                         if isinstance(p, dict) and p.get("id") == "effort" and isinstance(p.get("value"), str)), None)
        s.title, s.start, s.bytes = data.get("name"), stamp(data.get("createdAt")), size
        s.dir = self.folder(cid, data)
        self.out.add(s, notes)


def read_editor(out, notes, base):
    path = os.path.join(base, "User", "globalStorage", "state.vscdb")
    if not os.path.isfile(path):
        return
    notes.files["editor databases"] += 1
    try:
        ed = Editor(out, notes, base, path)
    except sqlite3.Error as e:  # locked, or not a database
        out.failed(e)
        return
    try:
        ed.read()
    except sqlite3.Error as e:
        out.failed(e)
    finally:
        ed.db.close()


# ---------------------------------------------------------------- 2. the command-line agent

def blobs(db, ids):
    """(id, data) for these blob ids, in their order, a few hundred at a time. An id the store lacks is passed over."""
    for i in range(0, len(ids), 200):
        part = ids[i:i + 200]
        got = dict(db.execute("SELECT id, data FROM blobs WHERE id IN (%s) AND length(data) <= ?"
                              % ",".join("?" * len(part)), part + [BLOB_CAP]))
        for k in part:
            if isinstance(got.get(k.encode()), bytes):
                yield k, got[k.encode()]


def read_state(db, root, depth=0):
    """One conversation state (agent.v1.ConversationStateStructure, by field number) -> (records, compactions,
    [(subagent id, its start, its model, its own state)])."""
    asked, called, users, steps = {}, {}, {}, []
    for _, raw in blobs(db, hashes(root, 8)):  # a turn's field 1: {1 user message, 2 steps, 3 request id}
        try:
            turn = pb(first(pb(raw), 1) or b"")
        except ValueError:
            continue
        if text_of(first(turn, 3)):
            users.update((h, text_of(first(turn, 3))) for h in hashes(turn, 1))
        steps += hashes(turn, 2)
    for k, raw in blobs(db, list(users)):  # UserMessage {5 written by the app, 25 started at}
        try:
            msg = pb(raw)
        except ValueError:
            continue
        asked[users[k]] = (bool(first(msg, 5, 0)), stamp(first(msg, 25, 0)))
    for _, raw in blobs(db, steps):  # ConversationStep.2 = ToolCall {57 id, 59 started at, 60 completed at}
        try:
            call = pb(first(pb(raw), 2) or b"")
        except ValueError:
            continue
        if text_of(first(call, 57)):
            called[text_of(first(call, 57))] = (stamp(first(call, 59, 0)), stamp(first(call, 60, 0)))

    order = []
    for _, raw in blobs(db, hashes(root, 13)):  # one archive per compaction: the messages a summary replaced
        try:
            order += hashes(pb(raw), 1)
        except ValueError:
            pass
    recs, seen, waiting = [], set(), {}
    for k, raw in blobs(db, order + hashes(root, 1)):
        if k in seen:
            continue
        seen.add(k)
        m = loads(raw)
        if not isinstance(m, dict):
            continue
        role, content, opts = m.get("role"), m.get("content"), sub(m, "providerOptions", "cursor")
        if role == "user" and not opts.get("isSummary"):
            text = parts_text(content)
            query = user_query(text)
            if query is not None:  # any other user message is context the app put in
                simulated, t = asked.get(name_of(opts.get("requestId")), (False, None))
                recs.append(["p", t or tag_ms(text), "injected" if simulated else "typed", query])
        elif role == "assistant" and isinstance(content, list):
            parts = [p for p in content if isinstance(p, dict)]
            calls = [p for p in parts if p.get("type") == "tool-call"]
            if not (calls or any(p.get("type") in ("reasoning", "redacted-reasoning") or p.get("text") for p in parts)):
                continue  # a placeholder left by a step that was cut off
            model = next((n for n in (sub(p, "providerOptions", "cursor").get("modelName") for p in parts)
                          if isinstance(n, str) and n), None)
            recs.append(["r", None, None, model])
            for p in calls:
                name, args = named_tool(p.get("toolName"), p.get("args"))
                t0, t1 = called.get(name_of(p.get("toolCallId")), (None, None))
                rec = ["t", t0, t1 - t0 if t0 and t1 and t1 >= t0 else None, name, None, tool_arg(args), None]
                recs.append(rec)
                waiting[name_of(p.get("toolCallId"))] = rec
        elif role == "tool":
            result = sub(opts, "highLevelToolCallResult")
            for p in seq(content):
                rec = waiting.get(name_of(p.get("toolCallId")) or name_of(m.get("id"))) if isinstance(p, dict) else None
                if rec is None or not isinstance(result.get("isError"), bool):
                    continue
                rec[4] = 0 if result["isError"] else 1
                took = sub(result, "output", "success").get("localExecutionTimeMs")
                if rec[2] is None and isinstance(took, (int, float)) and not isinstance(took, bool) and took >= 0:
                    rec[2] = int(took)
                if rec[4] == 0:
                    why = next((e for e in seq(result.get("rawErrorMessages")) if isinstance(e, str) and e), None)
                    why = why or (p.get("result") if isinstance(p.get("result"), str) else None)
                    how = sub(result, "output")
                    rec[6] = clean((why or next((k for k in ("rejected", "failure", "timeout", "error") if k in how),
                                                "error"))[:ERR_CAP])

    subs = []
    for f, w, v in root if depth < 3 else ():  # 16: subagents inline, 31: subagents as blobs; both map<id, state>
        if f in (16, 31) and w == 2:
            try:
                entry = pb(v)
                kept = first(entry, 2) or b""
                if f == 31:
                    kept = next((raw for _, raw in blobs(db, hashes(entry, 2))), b"")
                state = pb(kept)  # SubagentPersistedState {1 conversation state, 2 created at, 5 model}
                inner = read_state(db, pb(first(state, 1) or b""), depth + 1)
            except ValueError:
                continue
            if text_of(first(entry, 1)):
                subs.append((text_of(first(entry, 1)), stamp(first(state, 2, 0)), text_of(first(state, 5)), inner))
    return recs, len(hashes(root, 13)), subs


def read_store(path, sid, info):
    """One chat store -> the sessions in it: the chat, then the subagents kept inside it."""
    db = open_ro(path)
    try:
        row = db.execute("SELECT value FROM meta WHERE key = '0'").fetchone()
        meta = {}
        for decode in (lambda v: bytes.fromhex(v.decode("ascii")), lambda v: v):  # hex of JSON; plain JSON just in case
            try:
                meta = json.loads(decode(row[0])) if row and row[0] else {}
                break
            except (ValueError, AttributeError, TypeError):
                pass
        meta = meta if isinstance(meta, dict) else {}
        root = None
        if isinstance(meta.get("latestRootBlobId"), str) and RE_HEX64.match(meta["latestRootBlobId"]):
            try:
                root = next((pb(raw) for _, raw in blobs(db, [meta["latestRootBlobId"]])), None)
            except ValueError:
                pass
        if root is None:  # no pointer: the newest blob that has the shape of a root (message ids and a start time)
            for (raw,) in db.execute("SELECT data FROM blobs WHERE length(data) <= ? ORDER BY rowid DESC LIMIT 400",
                                     (BLOB_CAP,)):
                try:
                    fields = pb(raw) if isinstance(raw, bytes) and raw[:1] != b"{" else []
                except ValueError:
                    continue
                if hashes(fields, 1) and first(fields, 26, 0) and next(blobs(db, hashes(fields, 1)[:1]), None):
                    root = fields
                    break
        if root is None:
            if meta.get("latestRootBlobId") == "" or not db.execute("SELECT count(*) FROM blobs").fetchone()[0]:
                return []  # a chat that never got a checkpoint
            raise LookupError("no root blob")
        recs, n_compact, subs = read_state(db, root)
        if not info.get("dir"):  # the folder name is the md5 of the working directory: only a path that matches is it
            for uri in (text_of(v) for f, w, v in root if f == 9 and w == 2):
                p = uri_path(uri)
                if p and hashlib.md5(p.encode("utf-8", "replace")).hexdigest() == info.get("md5"):
                    info["dir"] = p
    finally:
        db.close()

    s = Sess(sid, path, "command line", info["origin"])
    s.recs, s.n_compact = recs, n_compact
    s.dir, s.end = info.get("dir"), info.get("end")
    s.start = info.get("start") or stamp(meta.get("createdAt"), loose=True) or stamp(first(root, 26, 0))
    s.title = info.get("title") or (meta.get("name") if meta.get("name") != "New Agent" else None)
    s.model = name_of(meta.get("lastUsedModel"))
    try:
        s.bytes = os.path.getsize(path)
    except OSError:
        pass
    born = sub(meta, "subagentInfo")
    if born:
        s.origin = "subagent"
        s.agent = born.get("typeName") if isinstance(born.get("typeName"), str) else None
        info["parent"] = (born.get("parentAgentId"), s.agent, born.get("rootParentAgentId"))
    sessions = [s]

    def inside(parent, kids):
        for name, created, model, (krecs, kcompact, more) in kids:
            k = Sess(sub_id(name, parent.id), path, "command line", "subagent")
            k.recs, k.n_compact, k.dir, k.model = krecs, kcompact, parent.dir, model
            k.start = created or parent.start
            k.parent = parent.id
            sessions.append(k)
            inside(k, more)
    inside(s, subs)
    return sessions


def read_chats(out, notes, base):
    chats = [(d, False) for d in sorted(glob.glob(os.path.join(glob.escape(base), "chats", "*", "*")))]
    chats += [(d, True) for d in sorted(glob.glob(os.path.join(glob.escape(base), "acp-sessions", "*")))]
    listed = []
    for cdir, acp in chats:
        if not os.path.isdir(cdir):
            continue
        meta = read_json(os.path.join(cdir, "meta.json"))
        try:
            with open(os.path.join(cdir, "prompt_history.json"), "rb") as fh:
                typed = bool(seq(loads(fh.read())))
        except OSError:
            typed = False
        notes.seen_dir(meta.get("cwd"))
        listed.append((cdir, acp, meta, typed, stamp(meta.get("createdAtMs"), loose=True)))
    since = min((start for _, _, _, typed, start in listed if typed and start), default=None)
    for cdir, acp, meta, typed, start in listed:
        sid = os.path.basename(cdir)
        md5 = os.path.basename(os.path.dirname(cdir))
        origin = ("dispatched" if acp else "subagent" if meta.get("isSubagent") is True else "typed" if typed
                  else "dispatched" if since and start and start >= since else "unknown")
        info = {"dir": notes.seen_dir(meta.get("cwd")) or (None if acp else notes.dirs.get(md5)), "md5": md5,
                "title": meta.get("title"), "start": start, "end": stamp(meta.get("updatedAtMs"), loose=True),
                "origin": origin}
        notes.known.setdefault(sid, info)
        store = os.path.join(cdir, "store.db")
        notes.files["command-line chats"] += 1
        if not os.path.isfile(store):
            notes.pending.add(sid)  # started and nothing sent, unless a transcript of it turns up
            continue
        try:
            sessions = read_store(store, sid, info)
        except Exception as e:  # counted; its transcript is read instead when there is one
            out.failed(e)
            continue
        if not sessions:
            notes.pending.add(sid)
            continue
        notes.seen_dir(info.get("dir"))
        if info.get("parent"):
            notes.child(sid, *info["parent"])
        for s in sessions:
            if s is not sessions[0]:
                notes.child(s.id, s.parent)
            out.add(s, notes)


# ---------------------------------------------------------------- 3. transcripts and the new store

def read_host(out, notes, base):
    """sessions/<id>/meta.json of the new store: what its transcripts do not say. session.sqlite is not read."""
    ids = []
    for sdir in sorted(glob.glob(os.path.join(glob.escape(base), "sessions", "*"))):
        if not any(os.path.isfile(os.path.join(sdir, name)) for name in ("meta.json", "session.sqlite")):
            continue
        meta = read_json(os.path.join(sdir, "meta.json"))
        sid = os.path.basename(sdir)
        folder = next((p for p in seq(meta.get("workspacePaths")) if isinstance(p, str) and p), None)
        notes.known.setdefault(sid, {"dir": notes.seen_dir(folder), "title": meta.get("title"), "origin": "typed",
                                     "start": stamp(meta.get("createdAtMs"), loose=True),
                                     "end": stamp(meta.get("updatedAtMs"), loose=True)})
        notes.files["sessions of the new store"] += 1
        ids.append(sid)
    notes.host += ids
    path = os.path.join(base, "data.sqlite")  # the chat that started a helper chat
    if not ids or not os.path.isfile(path):
        return
    try:
        db = open_ro(path)
    except sqlite3.Error:
        return
    try:
        for sid in ids:
            row = db.execute("SELECT value FROM ItemTable WHERE key = ?",
                             ("agentHostDaemon:execConfig:" + sid,)).fetchone()
            parent = sub(loads(row[0]) if row else None, "parent").get("parentSessionId")
            if isinstance(parent, str) and parent and parent != sid:
                notes.child(sid, parent)
    except sqlite3.Error:
        pass
    finally:
        db.close()


def scan_transcript(path):
    """One JSON object per line: {"role": "user" | "assistant", "message": {"content": [...]}}, {"type": "turn_ended"}.
    -> (records, lines that are not that, turns the person stopped)"""
    recs, bad, aborted = [], 0, 0
    with open(path, "rb") as fh:
        for raw in fh:
            if not raw.strip():
                continue
            d = loads(raw)
            if not isinstance(d, dict):
                bad += 1
                continue
            content = sub(d, "message").get("content")
            if d.get("role") == "user":
                text = parts_text(content)
                query = user_query(text)
                if query is not None:
                    recs.append(["p", tag_ms(text), "typed", query])
                elif RE_TAG.sub("", text).strip():
                    recs.append(["p", tag_ms(text), "injected", RE_TAG.sub("", text)])
            elif d.get("role") == "assistant":
                recs.append(["r", None, None, None])
                for p in seq(content):
                    if isinstance(p, dict) and p.get("type") == "tool_use":
                        name, args = named_tool(p.get("name"), p.get("input"))
                        recs.append(["t", None, None, name, None, tool_arg(args), None])
            elif d.get("type") == "turn_ended":
                aborted += d.get("status") == "aborted"
    return recs, bad, aborted


def read_transcripts(out, notes, base):
    for tdir in sorted(glob.glob(os.path.join(glob.escape(base), "projects", "*", "agent-transcripts"))):
        files = []  # (path, session id, parent session id)
        try:
            names = sorted(os.listdir(tdir))
        except OSError:
            continue
        for name in names:
            p = os.path.join(tdir, name)
            if name.endswith(".jsonl"):
                files.append((p, name[:-6], None))
            elif name.endswith(".txt"):
                notes.txt.add(name[:-4])  # the plain-text transcripts of older builds are not read
            elif os.path.isdir(p):
                if os.path.isfile(os.path.join(p, name + ".jsonl")):
                    files.append((os.path.join(p, name + ".jsonl"), name, None))
                elif os.path.isfile(os.path.join(p, name + ".txt")):
                    notes.txt.add(name)
                files += [(f, sub_id(os.path.basename(f)[:-6], name), name)
                          for f in sorted(glob.glob(os.path.join(glob.escape(p), "subagents", "*.jsonl")))]
        project = os.path.dirname(tdir)
        folder = read_json(os.path.join(project, ".workspace-trusted")).get("workspacePath")
        folder = folder if isinstance(folder, str) and folder else notes.dirs.get(os.path.basename(project)) or None
        for path, sid, parent in files:
            notes.files["transcript files"] += 1
            if sid in out.ids or out.ids.get(parent) == "editor":  # a copy of what another store gave
                notes.mirrors += 1
                continue
            try:
                recs, bad, aborted = scan_transcript(path)
            except Exception as e:
                out.failed(e)
                continue
            notes.bad += bad
            info = notes.known.get(sid) or {}
            s = Sess(sid, path, "transcripts", info.get("origin") or "unknown")
            s.recs, s.n_abort = recs, aborted
            s.dir, s.title = info.get("dir") or folder, info.get("title")
            s.start, s.end = info.get("start"), info.get("end")
            if parent:  # a subagent's transcript comes after its parent's, and it did not start before its parent
                notes.child(sid, parent)
                s.start = s.start or (notes.known.get(parent) or {}).get("start")
            if sid in notes.parent:
                s.origin = "subagent"
            try:
                s.bytes = os.path.getsize(path)
            except OSError:
                pass
            began = out.add(s, notes)
            if began is not None and not info.get("start"):
                notes.known.setdefault(sid, info)["start"] = began


# ---------------------------------------------------------------- main

def link(out, notes):
    """Subagents: who started each one, learned from whichever store said so, whenever it said so."""
    for child, rid in notes.spawned.items():
        if notes.parent.get(child) is None and notes.requests.get(rid) not in (None, child):
            notes.parent[child] = notes.requests[rid]
    for child, parent in notes.parent.items():
        if child not in out.ids:
            continue
        parent = parent if isinstance(parent, str) and parent != child else None
        root, hops = notes.root.get(child) if isinstance(notes.root.get(child), str) else None, 0
        up = parent
        while not root and up and hops < 20:
            nxt = notes.parent.get(up)
            if not isinstance(nxt, str) or nxt == up:
                root = up
            up, hops = nxt, hops + 1
        out.db.execute("UPDATE session SET origin = 'subagent', parent_id = ?, root_id = ?, agent = coalesce(agent, ?) "
                       "WHERE harness = ? AND id = ?", tuple(clean(v) if isinstance(v, str) else v for v in (
                           parent, root or parent or child, notes.agent.get(child), HARNESS, child)))
    out.db.execute("UPDATE prompt SET kind = 'agent' WHERE kind IN ('typed', 'command') AND session_id IN "
                   "(SELECT id FROM session WHERE origin IN ('subagent', 'dispatched'))")


def left_out(out, notes):
    """The closing lines about what was not read, as (count, what) pairs with a count."""
    host = sum(1 for sid in notes.host if sid not in out.ids)
    return [(n, what) for n, what in (
        (notes.unused + sum(1 for sid in notes.pending if sid not in out.ids), "conversations opened and never used"),
        (notes.legacy, "conversations kept inside their composerData row"),
        (host, "sessions of the new store without a transcript"),
        (out.undated, "sessions with no recorded time"),
        (out.undated_recs, "records with no time and no bound"),
        (out.repeated, "sessions repeating an id"),
        (notes.bad, "unparseable rows and lines"),
        (notes.other, "bubbles of an unknown type"),
        (sum(1 for sid in notes.txt if sid not in out.ids), "plain-text transcripts of older builds"),
        (sum(out.errors.values()), "stores or conversations that failed to read%s" % (
            " (%s)" % ", ".join(sorted(out.errors)) if out.errors else "")),
    ) if n]


def main():
    t_run = time.time()
    out, notes = Out(), Notes()
    for read, bases in ((read_editor, EDITOR), (read_chats, CLI), (read_host, HOST), (read_transcripts, CLI + HOST)):
        for base in bases:
            try:
                read(out, notes, base)
            except Exception as e:  # whatever a store holds, the others are still read
                out.failed(e)
    if not notes.files:
        common.skipped(HARNESS, "no chat database, chat store or transcript in %s, %s or %s" % (APP, DOT, DAEMON))
    left = left_out(out, notes)
    if out.db is None:
        common.skipped(HARNESS, "no session could be read from %s, %s or %s (%s)" % (
            APP, DOT, DAEMON, ", ".join("%s %d" % (what, n) for n, what in left) or "nothing in them"))
    db = out.db
    link(out, notes)
    db.commit()

    one = lambda sql, *a: db.execute(sql, a).fetchone()[0]
    print("cursor: %s in %.1fs" % (
        ", ".join("%d %s" % (n, what) for what, n in notes.files.items()), time.time() - t_run))
    print("  " + "  ".join("%s %d" % (tbl, one("SELECT count(*) FROM %s" % tbl))
                           for tbl in ("session", "prompt", "tool_call", "response")))
    origins = dict(db.execute("SELECT origin, count(*) FROM session WHERE t_start>=? AND t_start<? GROUP BY 1",
                              (common.Y0, common.Y1)))
    print("  in %d: %d sessions started (%s), %d prompts typed" % (
        common.YEAR, sum(origins.values()),
        ", ".join("%s %d" % (o, origins[o]) for o in ("typed", "dispatched", "subagent", "unknown") if o in origins),
        one("SELECT count(*) FROM prompt WHERE kind IN ('typed','command') AND ts>=? AND ts<?", common.Y0, common.Y1)))
    print("  read from: %s; transcript copies of sessions already read %d" % (
        ", ".join("%s %d" % (store, n) for store, n in out.by.items()), notes.mirrors))
    if out.bound:
        print("  times: %d records carry none and took a bound (the reply after, the record before, the session's "
              "start)" % out.bound)
    if notes.newer or notes.tokens:
        print("  not verified: conversations in a layout newer than _v %d, read as that one %d; bubbles with a token "
              "count, not read %d" % (KNOWN_V, notes.newer, notes.tokens))
    if left:
        print("  left out: " + ", ".join("%s %d" % (what, n) for n, what in left))
    db.close()
    print("  wrote %s" % os.path.join(common.OUT, "src_%s.sqlite" % HARNESS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
