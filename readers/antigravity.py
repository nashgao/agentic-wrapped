#!/usr/bin/env python3
"""Antigravity -> src_antigravity.sqlite

    python3 -m readers.antigravity        (from the folder that holds run.py)

Reads Google Antigravity's own folders and never writes to them. The command-line agent `agy` keeps its data in
~/.gemini/antigravity-cli and the desktop app in ~/.gemini/antigravity (one page of the documentation says
~/.gemini/antigravity-ide). All three are checked for the same layout:
  brain/<conversation>/.system_generated/logs/transcript_full.jsonl   one step per line: what was typed, each reply
                                     with its tokens and tool calls, each tool result
  conversation_summaries.db          title, working directory, agent name, parent conversation
  cache/conversation_metadata.json   title and working directory again, used where the database has no row
  history.jsonl                      every line typed into the terminal UI, slash commands included
  conversations/<conversation>.db    only the token counts in gen_metadata, to split thinking from output
  log/acp-front-*.log                which conversations were served to an Agent Client Protocol client
transcript.jsonl beside the full log and the chunks/ folder repeat it and are not read; transcript.jsonl is read
only where the full log is missing, and there the tool has cut long text. `agy` documents no environment
variable that moves its folder (the ones it has are for terminal rendering and the like), so none is honoured.

Writes src_antigravity.sqlite into the output folder (./out, or $WRAPPED_OUT) with the unified session / prompt /
tool_call / response tables that build.py merges. The file is recreated on every run.
With no transcript log on this machine the step is skipped: one line, no output file, exit status 0.

Measured on files agy 1.5.25 wrote (December 2026). agy's changelog mentions the logs from 1.2.4; no older or
newer file was seen. This reader has run on three real `agy` conversations and never on one from the desktop
app, a subagent, a fork, or a canceled step: those parts follow the documentation and have not yet run on a
real machine.

What is stored, and where the format leaves a choice:
  - A prompt is a USER_INPUT step: the text inside <USER_REQUEST>, without the metadata blocks the tool adds
    after it. Its `source` says who wrote it: USER_EXPLICIT is the person, anything else is 'injected', and so
    is a SYSTEM_MESSAGE step (a background task reporting back).
  - history.jsonl lines that no transcript step accounts for are prompts too: slash commands never reach a
    transcript, and a conversation can lose its log. The file is trimmed to its last 2000 lines when agy exits.
    A line counts as accounted for when its conversation has a typed step with the same text, or one within two
    seconds of it. These rows do not move their session's start or end.
  - Typed or dispatched, for a conversation without a parent, in this order:
      1. named in a log/acp-front-*.log as served to a client: another program drove it -> dispatched
      2. it has a line in history.jsonl, or one of its prompts does -> typed
      3. history.jsonl spans its start and has nothing of it: nobody typed it into the terminal -> dispatched
      4. otherwise unknown, prompts counted as typed
    A conversation with a parent is a subagent. In a dispatched or subagent conversation the prompts are 'agent'.
  - Tool results carry no call id. The steps a reply's tool calls produce follow it in the same order, so the
    n-th result after a reply belongs to its n-th call. A call's time and duration are its result's `Created At`
    and `Completed At` lines, whole seconds. A call with no result keeps the time of the reply that made it.
    ok is 1 for DONE, 0 for ERROR or a shell command that reports a non-zero exit code, NULL otherwise (RUNNING:
    a background task whose end the log never notes).
  - Tokens: input_tokens is input that was not read from the cache. output_tokens includes thinking; the split is
    only in the conversation's database, an unpublished protobuf, so it is used for a reply only when that
    record's input, output and cache-read numbers equal the transcript's and its two parts add up to the output.
    Otherwise tok_out is stored as recorded, thinking included, and tok_reason is NULL.
  - /fork copies a conversation's steps into a new one. Logs whose first two lines are the same bytes are read as
    one family, and a step two of them hold is kept for the one that ended first.
  - n_abort counts the turns in which a step is marked CANCELED or INTERRUPTED.

Not recorded by the tool, so NULL here: provider, effort, stop reason, cache writes, reply duration, cost, the
agy version behind a conversation, compactions. Not read: conversations kept only as encrypted .pb files (the
desktop app before 2.0), and conversations that have a database but no transcript log, because the database's
step records have no published schema. Both are counted in the closing output.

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
from urllib.parse import unquote, urlsplit

import common

HARNESS = "antigravity"
GEMINI = os.path.join(common.HOME, ".gemini")
FOLDERS = tuple(os.path.join(GEMINI, name) for name in ("antigravity-cli", "antigravity", "antigravity-ide"))

TEXT_CAP = 20000
ARG_CAP = 300
ERR_CAP = 200
KEY_CAP = 2000  # history.jsonl cuts long lines; texts are compared on this many characters

ARG_KEYS = ("CommandLine", "Path", "TargetFile", "Url", "query", "Query", "Pattern", "Prompt", "Description",
            "Action", "command", "path", "file_path", "pattern", "url", "prompt", "description")
CUT_SHORT = ("CANCELED", "INTERRUPTED")
RE_TIME = re.compile(r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)$")
RE_HEAD = re.compile(r"Created At: (\S+)\n(?:Completed At: (\S+)\n)?")
RE_EXIT = re.compile(r"^Command exited with code (-?\d+)\.?$", re.M)
RE_SERVED = re.compile(rb"front: session ([0-9A-Za-z-]{8,64}) served by worker")

# ---------------------------------------------------------------- helpers


def clean(s):
    """Make a str safe for SQLite (lone surrogates from JSON escapes)."""
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return s.encode("utf-8", "replace").decode("utf-8")


def when(s):
    """A time with its zone, as the logs write it ('2026-03-05T10:00:00Z') -> unix ms. None for anything else."""
    m = RE_TIME.match(s) if isinstance(s, str) else None
    if m is None:
        return None
    try:
        t = calendar.timegm(tuple(int(x) for x in m.groups()[:6]) + (0, 0, 0)) * 1000
    except (ValueError, OverflowError):
        return None
    if m.group(7):
        t += int(m.group(7)[:3].ljust(3, "0"))
    zone = m.group(8)
    if zone != "Z":
        t -= (1 if zone[0] == "+" else -1) * (int(zone[1:3]) * 60 + int(zone[-2:])) * 60000
    return t


def num(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def read_json(path):
    try:
        with open(path, "rb") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def uri_path(uri):
    """'file:///work/app' -> '/work/app'"""
    if not isinstance(uri, str) or not uri:
        return None
    if not uri.startswith("file:"):
        return uri if uri.startswith("/") else None
    path = unquote(urlsplit(uri).path)
    if re.match(r"/[A-Za-z]:", path):  # file:///c:/work
        path = path[1:]
    return path or None


def first_dir(uris):
    """Working directory out of a list of workspace URIs, or the JSON text of one: the first that is a folder."""
    if isinstance(uris, str):
        try:
            uris = json.loads(uris)
        except ValueError:
            return None
    for u in uris if isinstance(uris, list) else ():
        path = uri_path(u)
        if path:
            return path
    return None


def request_text(content):
    """What was typed, out of a user step: the inside of <USER_REQUEST>, without the blocks the tool appends."""
    a, b = content.find("<USER_REQUEST>"), content.rfind("</USER_REQUEST>")
    if 0 <= a < b:
        text = content[a + 14:b]
    else:
        cut = content.find("<ADDITIONAL_METADATA>")
        text = content if cut < 0 else content[:cut]
    if text.startswith("\n"):
        text = text[1:]
    return text[:-1] if text.endswith("\n") else text


def tool_arg(a):
    """Main argument of a tool call: the command, the path, the query."""
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except ValueError:
            return a[:ARG_CAP] or None
    if not isinstance(a, dict):
        return None
    for key in ARG_KEYS:
        v = a.get(key)
        if isinstance(v, str) and v:
            return v[:ARG_CAP]
    qs = a.get("questions")
    if isinstance(qs, list) and qs and isinstance(qs[0], dict):
        return str(qs[0].get("question") or "")[:ARG_CAP]
    return json.dumps(a, ensure_ascii=False)[:ARG_CAP] if a else None


def top(counter):
    """Most common key; ties broken by first insertion."""
    best = None
    for k, v in counter.items():
        if best is None or v > counter[best]:
            best = k
    return best


def near(seconds, s, back=1, on=2):
    """Did a step begin in one of these seconds that a history line stamped in second s would have submitted?
    The step's time is whole seconds and was the same second in every pair measured."""
    return any(x in seconds for x in range(s - back, s + on + 1))


# ---------------------------------------------------------------- the thinking split, from conversations/<id>.db

def varint(buf, i, end):
    x = shift = 0
    while i < end and shift < 64:
        c = buf[i]
        i += 1
        x |= (c & 0x7F) << shift
        if c < 0x80:
            return x, i
        shift += 7
    return None, i


def fields(buf, i, end):
    """Fields of the protobuf message between two offsets: (number, wire type, value). The value of a
    length-delimited field is its (start, end). Stops where the bytes stop being a message."""
    while i < end:
        key, i = varint(buf, i, end)
        if key is None:
            return
        wire = key & 7
        if wire == 0:
            v, i = varint(buf, i, end)
            if v is None:
                return
        elif wire == 2:
            n, i = varint(buf, i, end)
            if n is None or i + n > end:
                return
            v = (i, i + n)
            i += n
        elif wire == 1 or wire == 5:
            v = None
            i += 8 if wire == 1 else 4
        else:
            return
        yield key >> 3, wire, v


def thinking(path):
    """{(input, output, cache read): [thinking tokens, ...]} of the model calls in a conversation's database.
    A gen_metadata row holds the call's metadata in field 1 and, in that, its usage in field 4: input 2,
    output 3, cache read 5, thinking output 9, response output 10 (the numbers in the agy 1.5.30 binary). A
    record is taken only when 9 and 10 add up to 3; the caller takes it only for a reply with the same three
    numbers."""
    out = collections.defaultdict(collections.deque)
    db = common.readonly(path)
    try:
        for (blob,) in db.execute("SELECT data FROM gen_metadata ORDER BY idx"):
            if not isinstance(blob, bytes):
                continue
            for n1, w1, v1 in fields(blob, 0, len(blob)):
                if n1 != 1 or w1 != 2:
                    continue
                for n2, w2, v2 in fields(blob, v1[0], v1[1]):
                    if n2 != 4 or w2 != 2:
                        continue
                    u = {n: v for n, w, v in fields(blob, v2[0], v2[1]) if w == 0}
                    if u.get(3) and u.get(9, 0) + u.get(10, 0) == u[3]:
                        out[(u.get(2, 0), u[3], u.get(5, 0))].append(u.get(9, 0))
    finally:
        db.close()
    return out


# ---------------------------------------------------------------- what sits around the logs

class Folder:
    """One app folder: its logs, and what its other files say about each conversation."""

    def __init__(self, root):
        self.root = root
        self.logs = {}          # conversation id -> transcript log
        self.meta = {}          # conversation id -> [title, working directory, agent name, parent id]
        self.lines = {}         # conversation id -> [(unix ms, text, is a slash command, working directory)]
        self.loose = []         # the same, for lines typed before their conversation had an id
        self.loose_typed = set()  # the seconds of those that are not slash commands
        self.lo = self.hi = None  # first and last time in history.jsonl
        self.dirs = {}          # conversation id -> working directory, from history.jsonl
        self.served = set()     # conversation ids an Agent Client Protocol client was served
        self.bad = 0            # unparseable history lines
        self.errors = collections.Counter()
        logs = os.path.join(glob.escape(root), "brain", "*", ".system_generated", "logs")
        for name in ("transcript.jsonl", "transcript_full.jsonl"):  # the full log wins
            for path in glob.glob(os.path.join(logs, name)):
                self.logs[os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(path))))] = path
        stored = os.path.join(glob.escape(root), "conversations")
        self.pb = set(os.path.basename(p)[:-3] for p in glob.glob(os.path.join(stored, "*.pb")))
        self.db = set(os.path.basename(p)[:-3] for p in glob.glob(os.path.join(stored, "*.db")))

    def load(self):
        self.summaries()
        cached = read_json(os.path.join(self.root, "cache", "conversation_metadata.json")).get("conversations")
        for cid, entry in cached.items() if isinstance(cached, dict) else ():
            s = entry.get("summary") if isinstance(entry, dict) else None
            if isinstance(s, dict):
                m = self.meta.setdefault(cid, [None, None, None, None])
                m[0] = m[0] or (s.get("Title") if isinstance(s.get("Title"), str) else None)
                m[1] = m[1] or first_dir(s.get("WorkspaceURIs"))
                m[2] = m[2] or (s.get("AgentName") if isinstance(s.get("AgentName"), str) else None) or None
        self.history()
        for path in glob.glob(os.path.join(glob.escape(self.root), "log", "acp-front-*.log")):
            try:
                with open(path, "rb") as fh:
                    self.served.update(m.decode("ascii") for m in RE_SERVED.findall(fh.read()))
            except OSError:
                pass

    def summaries(self):
        """conversation_summaries.db: one row per conversation, and the parent of each subagent."""
        path = os.path.join(self.root, "conversation_summaries.db")
        if not os.path.isfile(path):
            return
        want = ("title", "workspace_uris", "agent_name", "parent_conversation_id")
        try:
            db = common.readonly(path)
            try:
                have = set(r[1] for r in db.execute("PRAGMA table_info(conversation_summaries)"))
                cols = [c if c in have else "NULL" for c in want]
                for row in db.execute("SELECT conversation_id, %s FROM conversation_summaries" % ", ".join(cols)):
                    if isinstance(row[0], str):
                        text = [v if isinstance(v, str) and v else None for v in row[1:]]
                        self.meta[row[0]] = [text[0], first_dir(text[1]), text[2], text[3]]
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='conversation_parents'").fetchone():
                    for cid, parent in db.execute("SELECT conversation_id, parent_id FROM conversation_parents"):
                        if isinstance(cid, str) and isinstance(parent, str) and parent:
                            self.meta.setdefault(cid, [None, None, None, None])[3] = parent
            finally:
                db.close()
        except sqlite3.Error as e:  # locked, damaged, or not the tables expected
            self.errors[type(e).__name__] += 1

    def history(self):
        """history.jsonl: {"display", "timestamp" (unix ms), "workspace", "type"?: "slash_command",
        "conversationId"?} per line; the first line typed in a conversation has no id yet."""
        try:
            fh = open(os.path.join(self.root, "history.jsonl"), "rb")
        except OSError:
            return
        with fh:
            for raw in fh:
                try:
                    d = json.loads(raw)
                    text, t = d.get("display"), num(d.get("timestamp"))
                except (ValueError, AttributeError):
                    self.bad += 1
                    continue
                if not isinstance(text, str) or t is None:
                    self.bad += 1
                    continue
                self.lo = t if self.lo is None else min(self.lo, t)
                self.hi = t if self.hi is None else max(self.hi, t)
                cid, work = d.get("conversationId"), d.get("workspace")
                work = work if isinstance(work, str) and work else None
                line = (t, text, d.get("type") == "slash_command" or text.lstrip().startswith("/"), work)
                if isinstance(cid, str) and cid:
                    self.lines.setdefault(cid, []).append(line)
                    if work:
                        self.dirs.setdefault(cid, work)
                else:
                    self.loose.append(line)
                    if not line[2]:
                        self.loose_typed.add(t // 1000)

    def steps_in(self, cid):
        """How many steps a conversation's database holds. None: it cannot be told."""
        try:
            db = common.readonly(os.path.join(self.root, "conversations", cid + ".db"))
            try:
                return db.execute("SELECT count(*) FROM steps").fetchone()[0]
            finally:
                db.close()
        except sqlite3.Error:
            return None


# ---------------------------------------------------------------- one transcript log

class Log:
    def __init__(self):
        self.steps = []   # [signature, type, unix ms or None, source, status, what the step holds]
        self.bad = 0
        self.head = None  # what two logs share when one began as a copy of the other: their first two lines

    def end(self):
        return max((s[2] for s in self.steps if s[2] is not None), default=0)


def scan(path):
    """One JSON object per line: {"step_index", "type", "source", "status", "created_at", ...}."""
    log = Log()
    steps = {}
    opening = []
    with open(path, "rb") as fh:
        for line, raw in enumerate(fh):
            if not raw.strip():
                continue
            if log.head is None:
                opening.append(raw.strip())
                if len(opening) == 2:
                    log.head = hashlib.md5(b"\n".join(opening)).digest()
            try:
                d = json.loads(raw)
            except ValueError:
                log.bad += 1
                continue
            if not isinstance(d, dict) or not isinstance(d.get("type"), str):
                log.bad += 1
                continue
            typ, made = d["type"], d.get("created_at")
            content = d.get("content") if isinstance(d.get("content"), str) else ""
            sig = (d.get("step_index"), typ, made if isinstance(made, str) else None,
                   len(content), num(d.get("input_tokens")), num(d.get("output_tokens")))
            if typ == "USER_INPUT":
                text = request_text(content)
                what = (text[:TEXT_CAP], len(text))
            elif typ == "SYSTEM_MESSAGE":
                what = (content[:TEXT_CAP], len(content))
            elif typ == "PLANNER_RESPONSE":
                calls = []
                for c in d.get("tool_calls") if isinstance(d.get("tool_calls"), list) else ():
                    if isinstance(c, dict):
                        args = c.get("args")
                        calls.append((str(c.get("name") or "?"), tool_arg(args),
                                      isinstance(args, dict) and "CommandLine" in args))
                what = (d.get("model") if isinstance(d.get("model"), str) and d.get("model") else None,
                        num(d.get("input_tokens")), num(d.get("output_tokens")), num(d.get("cache_read_tokens")),
                        calls)
            else:  # a tool's result
                m = RE_HEAD.match(content)
                t0 = when(m.group(1)) if m else None
                t1 = when(m.group(2)) if m and m.group(2) else None
                code = RE_EXIT.search(content, m.end() if m else 0, (m.end() if m else 0) + 600)
                err = d.get("error") if isinstance(d.get("error"), str) and d.get("error") else None
                if err is None and d.get("status") == "ERROR":
                    err = content[m.end() if m else 0:].strip() or None
                what = (t0, max(0, t1 - t0) if t0 is not None and t1 is not None else None,
                        int(code.group(1)) if code else None, err[:ERR_CAP] if err else None)
            # a step written twice keeps its place and its later state
            key = sig[:3] if sig[0] is not None else (line,)
            steps[key] = [sig, typ, when(made), d.get("source"), d.get("status"), what]
    log.steps = list(steps.values())
    return log


# ---------------------------------------------------------------- rows

class Rows:
    def __init__(self):
        self.session, self.prompt, self.tool, self.resp = [], [], [], []
        self.at = {}            # session id -> its place in self.session
        self.texts = {}         # session id -> the typed texts of its user steps, cut to KEY_CAP
        self.seconds = {}       # session id -> the seconds its user steps began in
        self.all_seconds = set()
        self.errors = collections.Counter()
        self.bad = self.empty = self.unused = self.inherited = 0
        self.undated = self.unpaired = self.orphans = self.other = self.split = self.db_errors = 0
        self.echoed = self.from_history = 0

    def read(self, path):
        """-> Log, or None for a file that cannot be read (counted)."""
        try:
            log = scan(path)
        except Exception as e:  # count and leave out the file rather than abort the whole run
            self.errors[type(e).__name__] += 1
            return None
        self.bad += log.bad
        return log

    def add(self, sid, parent, root, origin, cwd, title, agent, log, path, db_path):
        times = [s[2] for s in log.steps if s[2] is not None]
        if not times:
            self.empty += 1
            return
        person = origin in ("typed", "unknown")  # otherwise whatever is marked as the user's came from a program
        prompts, resps, calls = [], [], []
        waiting = collections.deque()  # the last reply's tool calls that have no result yet
        texts, seconds = set(), set()
        n_abort, cut_short = 0, False
        for sig, typ, t, source, status, what in log.steps:
            if typ == "USER_INPUT":
                cut_short = False
            if status in CUT_SHORT and not cut_short:
                cut_short = True
                n_abort += 1
            if typ in ("USER_INPUT", "SYSTEM_MESSAGE"):
                if t is None:
                    self.undated += 1
                    continue
                kind = "injected"
                if typ == "USER_INPUT" and source in ("USER_EXPLICIT", None):
                    kind = "agent" if not person else "command" if what[0].lstrip().startswith("/") else "typed"
                    texts.add(what[0].strip()[:KEY_CAP])
                    seconds.add(t // 1000)
                prompts.append((HARNESS, sid, t, cwd, kind, clean(what[0]), what[1], "transcript"))
            elif typ == "PLANNER_RESPONSE":
                self.unpaired += len(waiting)
                waiting.clear()
                for name, arg, shell in what[4]:
                    call = [t, None, name, None, clean(arg) if arg else arg, None, shell]
                    calls.append(call)
                    waiting.append(call)
                if t is None:
                    self.undated += 1
                else:
                    resps.append([t, what[0], what[1], what[2], None, what[3]])
            elif typ == "GENERIC" or source == "MODEL":
                if not waiting:
                    self.orphans += 1
                    continue
                call = waiting.popleft()
                call[0] = what[0] if what[0] is not None else t if t is not None else call[0]
                call[1] = what[1]
                failed = status == "ERROR" or (call[6] and what[2] not in (None, 0))
                call[3] = 0 if failed else 1 if status == "DONE" else None
                if failed:
                    call[5] = clean(what[3]) if what[3] else "exit %d" % what[2] if what[2] else None
            else:
                self.other += 1
        self.unpaired += len(waiting)
        if not (prompts or resps or calls):
            self.unused += 1
            return

        if db_path and any(r[3] is not None for r in resps):  # tok_out as recorded includes thinking
            try:
                known = thinking(db_path)
            except Exception:  # locked, damaged, another schema: the replies keep what the log says
                known = {}
                self.db_errors += 1
            for r in resps:
                parts = known.get((r[2] or 0, r[3], r[5] or 0)) if r[3] else None
                if parts:
                    r[4] = parts.popleft()
                    r[3] -= r[4]
                    self.split += 1
        models = collections.Counter()
        tok = [None] * 4
        for ts, model, t_in, t_out, t_reason, t_cache in resps:
            for k, v in enumerate((t_in, t_out, t_reason, t_cache)):
                if v is not None:
                    tok[k] = (tok[k] or 0) + v
            if model:
                models[model] += 1
            self.resp.append((HARNESS, sid, ts, None, model, None, None, t_in, t_out, t_reason, t_cache, None, None,
                              None))
        n_tool = n_err = 0
        for ts, dur, name, ok, arg, err, shell in calls:
            if ts is None:  # neither its result nor the reply that made it has a time
                self.undated += 1
                continue
            n_tool += 1
            n_err += ok == 0
            self.tool.append((HARNESS, sid, ts, dur, name, ok, arg, err))
        self.prompt += prompts
        try:
            size = os.path.getsize(path)
        except OSError:
            size = None
        self.at[sid] = len(self.session)
        self.texts[sid], self.seconds[sid] = texts, seconds
        self.all_seconds |= seconds
        self.session.append([
            HARNESS, sid, parent, root, origin, cwd, clean(title) if title else None, agent, top(models), None, None,
            None, None, min(times), max(times), sum(1 for p in prompts if p[4] != "injected"), len(resps), n_tool,
            n_err, tok[0], tok[1], tok[2], tok[3], None, None, 0, n_abort, size, path,
        ])

    def add_history(self, folder):
        """The lines of a history.jsonl that no transcript step accounts for."""
        for cid, lines in list(folder.lines.items()) + [(None, folder.loose)]:
            at = self.at.get(cid)
            for t, text, command, work in lines:
                if cid is None:
                    seen = near(self.all_seconds, t // 1000)
                else:
                    seen = at is not None and (text.strip()[:KEY_CAP] in self.texts[cid]
                                               or near(self.seconds[cid], t // 1000))
                if seen:
                    self.echoed += 1
                    continue
                self.prompt.append((HARNESS, cid, t, work or (self.session[at][5] if at is not None else None),
                                    "command" if command else "typed", clean(text[:TEXT_CAP]), len(text),
                                    "transcript"))
                self.from_history += 1
                if at is not None:
                    self.session[at][15] += 1


def how_started(folder, cid, log):
    """Origin of a conversation that has no parent, by the rules in the module docstring."""
    if cid in folder.served:
        return "dispatched"
    if folder.lo is None:
        return "unknown"
    if cid in folder.lines:
        return "typed"
    typed = [s[2] for s in log.steps if s[1] == "USER_INPUT" and s[3] in ("USER_EXPLICIT", None) and s[2] is not None]
    if any(near(folder.loose_typed, t // 1000, back=2, on=1) for t in typed):  # typed before it had an id
        return "typed"
    start = min((s[2] for s in log.steps if s[2] is not None), default=None)
    if typed and start is not None and folder.lo <= start <= folder.hi:
        return "dispatched"
    return "unknown"


def main():
    t_run = time.time()
    folders = [Folder(root) for root in FOLDERS if os.path.isdir(root)]
    owner = {}  # conversation id -> the folder whose log is read
    n_logs = n_twice = 0
    for f in folders:
        for cid, path in f.logs.items():
            n_logs += 1
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
            if cid in owner:  # the same conversation in two app folders: the longer log is the one read
                n_twice += 1
                if size <= owner[cid][1]:
                    continue
            owner[cid] = (f, size)
    n_pb = len(set(c for f in folders for c in f.pb) - set(owner))
    no_log = sorted(dict((c, f) for f in folders for c in f.db if c not in owner).items())
    if not owner:
        why = "no transcript logs in %s" % " or ".join(FOLDERS[:2])
        if n_pb:
            why += ", %d encrypted .pb conversations cannot be read" % n_pb
        if no_log:
            why += ", %d conversation databases without a log are not read" % len(no_log)
        common.skipped(HARNESS, why)

    rows = Rows()
    meta, parents = {}, {}
    for f in folders:
        f.load()
        for cid, m in f.meta.items():  # one folder's index also lists the other's conversations
            have = meta.setdefault(cid, [None, None, None, None])
            for k in range(4):
                have[k] = have[k] or m[k]
    for cid, m in meta.items():
        if m[3] and m[3] != cid:
            parents[cid] = m[3]

    families = collections.defaultdict(list)  # logs that open with the same steps: a conversation and its forks
    for cid in sorted(owner):
        f = owner[cid][0]
        log = rows.read(f.logs[cid])
        if log is not None:
            families[log.head or cid].append((log.end(), cid, f, log))
    for family in families.values():
        family.sort(key=lambda m: m[:2])
        seen = set()
        for _, cid, f, log in family:
            if len(family) > 1:
                own = [s for s in log.steps if s[0] not in seen]
                rows.inherited += len(log.steps) - len(own)
                seen.update(s[0] for s in log.steps)
                log.steps = own
            title, cwd, agent, _ = meta.get(cid) or (None, None, None, None)
            parent = parents.get(cid)
            root, hops = cid, 0
            while root in parents and hops < 64:
                root, hops = parents[root], hops + 1
            origin = "subagent" if parent else how_started(f, cid, log)
            db_path = os.path.join(f.root, "conversations", cid + ".db") if cid in f.db else None
            rows.add(cid, parent, root, origin, cwd or f.dirs.get(cid), title, agent, log, f.logs[cid], db_path)
    for f in folders:
        rows.add_history(f)

    db = common.fresh(HARNESS)
    db.executemany("INSERT INTO session VALUES(%s)" % ",".join("?" * 29), rows.session)
    db.executemany("INSERT INTO prompt VALUES(?,?,?,?,?,?,?,?)", rows.prompt)
    db.executemany("INSERT INTO tool_call VALUES(?,?,?,?,?,?,?,?)", rows.tool)
    db.executemany("INSERT INTO response VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows.resp)
    db.commit()

    one = lambda sql, *a: db.execute(sql, a).fetchone()[0]
    print("antigravity: %d transcript logs in %.1fs" % (n_logs, time.time() - t_run))
    print("  " + "  ".join("%s %d" % (tbl, one("SELECT count(*) FROM %s" % tbl))
                           for tbl in ("session", "prompt", "tool_call", "response")))
    origins = dict(db.execute("SELECT origin, count(*) FROM session WHERE t_start>=? AND t_start<? GROUP BY 1",
                              (common.Y0, common.Y1)))
    print("  in %d: %d sessions started (%s), %d prompts typed" % (
        common.YEAR, sum(origins.values()),
        ", ".join("%s %d" % (o, origins[o]) for o in ("typed", "dispatched", "subagent", "unknown") if o in origins),
        one("SELECT count(*) FROM prompt WHERE kind IN ('typed','command') AND ts>=? AND ts<?", common.Y0, common.Y1)))
    print("  thinking tokens split from output for %d of %d replies; %d prompts taken from history.jsonl, %d of its "
          "lines already in a log" % (rows.split, len(rows.resp), rows.from_history, rows.echoed))
    n_hist_bad = sum(f.bad for f in folders)
    n_index = sum(sum(f.errors.values()) for f in folders)
    if (rows.bad or rows.empty or rows.unused or rows.errors or rows.undated or rows.orphans or rows.other
            or rows.inherited or n_twice or n_hist_bad or n_index or rows.db_errors):
        print("  left out: unparseable lines %d, logs without a dated step %d, logs without a prompt, reply or tool "
              "call %d, logs that failed to read %d%s, steps without a time %d, tool results without a call %d, "
              "steps of another kind %d, steps a fork copied %d, logs repeating a conversation %d, unparseable "
              "history lines %d, summary databases that failed to read %d, conversation databases that failed to "
              "read %d" % (rows.bad, rows.empty, rows.unused, sum(rows.errors.values()),
                           " (%s)" % ", ".join(sorted(rows.errors)) if rows.errors else "", rows.undated,
                           rows.orphans, rows.other, rows.inherited, n_twice, n_hist_bad, n_index, rows.db_errors))
    if rows.unpaired:
        print("  tool calls without a result (ok unknown): %d" % rows.unpaired)
    if n_pb or no_log:
        stepless = sum(1 for c, f in no_log if f.steps_in(c) == 0)
        print("  not read: %d encrypted .pb conversations, %d conversations with a database but no transcript log "
              "(%d of them without a step)" % (n_pb, len(no_log), stepless))
    db.close()
    print("  wrote %s" % os.path.join(common.OUT, "src_%s.sqlite" % HARNESS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
