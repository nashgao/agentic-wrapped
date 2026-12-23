#!/usr/bin/env python3
"""Claude Code -> src_claude.sqlite

    python3 -m readers.claude        (from the folder that holds run.py)

Reads Claude Code's own folder, ~/.claude or $CLAUDE_CONFIG_DIR, and never writes to it:
  history.jsonl          one line per prompt typed
  projects/**/*.jsonl    session transcripts, subagent transcripts included

Writes src_claude.sqlite into the output folder (./out, or $WRAPPED_OUT) with the unified session / prompt /
tool_call / response tables that build.py merges. The file is recreated on every run.
With no Claude Code data on this machine the step is skipped: one line, no output file, exit status 0.

Python 3.9+, standard library only.
"""
import calendar
import collections
import datetime
import glob
import json
import multiprocessing
import os
import re
import sqlite3
import sys
import time

import common

HARNESS = "claude-code"
CLAUDE = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(common.HOME, ".claude")
HISTORY = os.path.join(CLAUDE, "history.jsonl")
PROJECTS = os.path.join(CLAUDE, "projects")
OUT = os.path.join(common.OUT, "src_claude.sqlite")

TEXT_CAP = 20000
ARG_CAP = 300
ERR_CAP = 200
TS_LO = 1577836800000  # 2020-01-01T00:00:00Z, before any of this existed; the upper bound is the clock

DDL = """
CREATE TABLE session(
  harness TEXT NOT NULL,            -- 'codex' or 'claude-code'
  id TEXT NOT NULL,                 -- native session id
  parent_id TEXT,                   -- parent session id when spawned by another session, else NULL
  root_id TEXT NOT NULL,            -- top-level ancestor id (= id when top-level)
  origin TEXT NOT NULL,             -- 'typed' | 'dispatched' | 'subagent' | 'unknown'
  dir TEXT,                         -- absolute working directory
  title TEXT,                       -- native title/summary if any
  agent TEXT,                       -- agent/subagent type name if any
  model TEXT,                       -- model with the most responses in this session
  provider TEXT,
  effort TEXT,                      -- reasoning effort if recorded
  profile TEXT,                     -- leave NULL
  version TEXT,                     -- harness CLI version
  t_start INTEGER NOT NULL,         -- first record, unix epoch MILLISECONDS UTC
  t_end INTEGER NOT NULL,           -- last record, unix ms UTC
  n_user INTEGER NOT NULL DEFAULT 0,       -- transcript prompt rows of kind typed|command|agent
  n_assistant INTEGER NOT NULL DEFAULT 0,  -- response rows
  n_tool INTEGER NOT NULL DEFAULT 0,
  n_tool_err INTEGER NOT NULL DEFAULT 0,
  tok_in INTEGER, tok_out INTEGER, tok_reason INTEGER, tok_cache_read INTEGER, tok_cache_write INTEGER,
  cost_usd REAL,
  n_compact INTEGER NOT NULL DEFAULT 0,    -- context compactions
  n_abort INTEGER NOT NULL DEFAULT 0,      -- user interrupts / aborted turns
  bytes INTEGER,                    -- uncompressed transcript bytes
  src_file TEXT,                    -- transcript file path
  PRIMARY KEY(harness, id)
);
CREATE TABLE prompt(
  harness TEXT NOT NULL, session_id TEXT, ts INTEGER NOT NULL, dir TEXT,
  kind TEXT NOT NULL,               -- 'typed' | 'command' | 'injected' | 'agent'
  text TEXT NOT NULL,               -- full text capped at 20000 chars
  chars INTEGER NOT NULL,           -- original length before the cap
  src TEXT NOT NULL                 -- 'history' | 'transcript'
);
CREATE TABLE tool_call(
  harness TEXT NOT NULL, session_id TEXT NOT NULL, ts INTEGER NOT NULL, dur_ms INTEGER,
  tool TEXT NOT NULL,               -- native tool name as recorded
  ok INTEGER,                       -- 1 success, 0 error, NULL unknown
  arg TEXT,                         -- main argument, max 300 chars
  err TEXT                          -- first 200 chars of error text when ok=0
);
CREATE TABLE response(
  harness TEXT NOT NULL, session_id TEXT NOT NULL, ts INTEGER NOT NULL, dur_ms INTEGER,
  model TEXT, provider TEXT, effort TEXT,
  tok_in INTEGER, tok_out INTEGER, tok_reason INTEGER, tok_cache_read INTEGER, tok_cache_write INTEGER,
  cost_usd REAL, stop TEXT          -- stop/finish reason, or error name if the response failed
);
"""

# ---------------------------------------------------------------- helpers

_MINUTE = {}
RE_ISO = re.compile(r"^(\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?$")


def parse_iso(v):
    """datetime.fromisoformat, plus the 'Z' suffix and odd fraction lengths that Python < 3.11 rejects."""
    try:
        return datetime.datetime.fromisoformat(v)
    except ValueError:
        m = RE_ISO.match(v)
        if not m:
            raise
        base, frac, tz = m.groups()
        if tz == "Z":
            tz = "+00:00"
        elif tz and ":" not in tz:
            tz = tz[:3] + ":" + tz[3:]
        return datetime.datetime.fromisoformat("%s.%s%s" % (base, (frac or "")[:6].ljust(6, "0"), tz or ""))


def ts_ms(v):
    """ISO-8601 string or epoch number -> unix ms UTC, None when unparseable."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v) if v > 1e11 else int(v * 1000)
    if not isinstance(v, str):
        return None
    n = len(v)
    if (n == 24 or n == 20) and v[-1] == "Z" and v[10] == "T":
        base = _MINUTE.get(v[:16])
        try:
            if base is None:
                base = calendar.timegm((int(v[0:4]), int(v[5:7]), int(v[8:10]), int(v[11:13]), int(v[14:16]), 0)) * 1000
                _MINUTE[v[:16]] = base
            return base + int(v[17:19]) * 1000 + (int(v[20:23]) if n == 24 else 0)
        except ValueError:
            return None
    try:
        dt = parse_iso(v)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return calendar.timegm(dt.utctimetuple()) * 1000 + dt.microsecond // 1000


def clean(s):
    """Make a str safe for SQLite (lone surrogates from JSON escapes)."""
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return s.encode("utf-8", "replace").decode("utf-8")


def block_text(content):
    """Text of a message content (str, or list of blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


ARG_KEYS = (
    "command", "file_path", "notebook_path", "pattern", "query", "url", "path", "skill",
    "task_id", "file", "prompt", "description", "code", "message", "function",
)


def tool_arg(name, inp):
    """Main argument of a tool invocation."""
    if not isinstance(inp, dict):
        return None if inp is None else str(inp)[:ARG_CAP]
    if name in ("Agent", "Task"):
        return ("%s: %s" % (inp.get("subagent_type") or "", inp.get("description") or ""))[:ARG_CAP]
    if name == "SendMessage":
        to = inp.get("to") or inp.get("recipient") or ""
        return ("%s: %s" % (to, inp.get("summary") or ""))[:ARG_CAP]
    if name == "Skill":
        return ("%s %s" % (inp.get("skill") or "", inp.get("args") or "")).strip()[:ARG_CAP]
    if name == "Artifact":
        tgt = inp.get("url") or inp.get("file_path") or inp.get("path") or inp.get("root") or ""
        return ("%s %s" % (inp.get("action") or "", tgt)).strip()[:ARG_CAP]
    if name == "AskUserQuestion":
        qs = inp.get("questions")
        if isinstance(qs, list) and qs and isinstance(qs[0], dict):
            return str(qs[0].get("question") or "")[:ARG_CAP]
    for key in ("commands", "queries", "requests"):
        v = inp.get(key)
        if isinstance(v, list) and v:
            parts = []
            for x in v:
                if isinstance(x, dict):
                    x = x.get("command") or x.get("url") or x.get("query") or json.dumps(x, ensure_ascii=False)
                parts.append(str(x))
            return "; ".join(parts)[:ARG_CAP]
    for key in ARG_KEYS:
        v = inp.get(key)
        if isinstance(v, str) and v:
            return v[:ARG_CAP]
    return json.dumps(inp, ensure_ascii=False)[:ARG_CAP] if inp else None


COMPACT_PREFIX = "This session is being continued from a previous conversation"
LOCAL_OUT = (
    "<local-command-stdout>", "<local-command-stderr>", "<local-command-caveat>",
    "<bash-stdout>", "<bash-stderr>",
)
RE_CMD_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.S)
RE_CMD_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
RE_BASH_IN = re.compile(r"<bash-input>(.*?)</bash-input>", re.S)
RE_SENDER = re.compile(r'<(?:teammate-message\s+teammate_id|agent-message\s+from)="([^"]+)"')
RE_PROTO = re.compile(r'<teammate-message[^>]*>\s*\{\s*"type"\s*:')
RE_TEAMMATE_AID = re.compile(r"^a(.+)-[0-9a-f]{16}$")


def classify(text, sub, disp, okind, psrc, meta, compact, sender, beside, syscmd):
    """-> (kind, rule, text, abort, sender). kind '?peer' is resolved after subagent linking."""
    t = text.lstrip()
    if compact or t.startswith(COMPACT_PREFIX):
        return "injected", "compact-summary", text, 0, None
    if t.startswith("[Request interrupted by user"):
        return "injected", "interrupt-marker", text, 1, None
    if t.startswith("<command-name>") or t.startswith("<command-message>"):
        m = RE_CMD_NAME.search(t)
        if m:
            cmd = m.group(1).strip()
            if not cmd.startswith("/"):
                cmd = "/" + cmd
            a = RE_CMD_ARGS.search(t)
            args = a.group(1).strip() if a else ""
            text = cmd + (" " + args if args else "")
        return "command", "slash-wrapper", text, 0, None
    if syscmd and t.startswith("/"):
        return "command", "slash-plain", t, 0, None
    if t.startswith("<bash-input>"):
        m = RE_BASH_IN.search(t)
        return "typed", "bash-input", "!" + (m.group(1) if m else t), 0, None
    if t.startswith(LOCAL_OUT):
        return "injected", "local-command-output", text, 0, None
    if okind == "task-notification" or t.startswith("<task-notification>") or t.startswith("[SYSTEM NOTIFICATION"):
        return "injected", "task-notification", text, 0, None
    if t.startswith("<fork-boilerplate>"):
        return "agent", "fork-directive", text, 0, None
    if okind == "coordinator" or t.startswith("The coordinator sent a message"):
        if sub:
            return "agent", "coordinator-message", text, 0, None
        return "injected", "agent-message-to-main", text, 0, None
    if (
        okind == "peer"
        or t.startswith("Another Claude session sent a message")
        or t.startswith("<teammate-message")
        or t.startswith("<agent-message")
    ):
        head = t[:600]
        if not sub:
            return "injected", "agent-message-to-main", text, 0, None
        if "[Subagent hand-back]" in head:
            return "injected", "child-handback", text, 0, None
        if RE_PROTO.search(head):
            return "injected", "teammate-protocol", text, 0, None
        m = RE_SENDER.search(head)
        return "?peer", "agent-message", text, 0, (m.group(1) if m else sender)
    if meta:
        return "injected", "meta-line", text, 0, None
    if t.startswith("<system-reminder>"):
        return "injected", "system-reminder", text, 0, None
    if beside:
        return "injected", "text-beside-tool-result", text, 0, None
    if psrc == "sdk":
        return "agent", "sdk-prompt", text, 0, None
    if okind == "human" or psrc in ("typed", "queued", "suggestion_accepted"):
        return "typed", "human-origin", text, 0, None
    if psrc == "system" or (okind and okind != "human"):
        return "injected", "system-origin", text, 0, None
    if sub:
        return "agent", "subagent-plain", text, 0, None
    if disp:
        return "agent", "dispatched-plain", text, 0, None
    return "typed", "plain-fallback", text, 0, None


# ---------------------------------------------------------------- per-file scan (worker)

def scan(path):
    """Parse one transcript file into compact records. Never writes."""
    parts = path.split(os.sep)
    is_sub = len(parts) >= 3 and parts[-2] == "subagents"
    base = os.path.basename(path)[: -len(".jsonl")]
    file_sid = parts[-3] if is_sub else base
    file_aid = base[len("agent-"):] if is_sub and base.startswith("agent-") else None

    out = {
        "path": path, "bytes": os.path.getsize(path), "bad": 0, "typed_lines": 0,
        "recs": [], "span": {}, "meta": {}, "titles": {}, "cost": {}, "nlines": collections.Counter(),
        "fork_tu": {}, "final": {},
    }
    recs = out["recs"]
    span = out["span"]
    meta = out["meta"]
    uts = {}

    with open(path, "rb") as fh:
        for ln, raw in enumerate(fh):
            try:
                d = json.loads(raw)
            except ValueError:
                out["bad"] += 1
                continue
            if not isinstance(d, dict):
                out["bad"] += 1
                continue
            typ = d.get("type")
            if not isinstance(typ, str):
                continue
            out["typed_lines"] += 1

            sid = d.get("sessionId") or file_sid
            if is_sub:
                aid = d.get("agentId") or file_aid
            elif d.get("isSidechain"):
                # sidechain lines kept inside a main file (no separate agent transcript)
                aid = d.get("agentId") or "sidechain"
            else:
                aid = None
            tkey = (sid, aid)
            home = sid == file_sid and aid == file_aid
            sub = aid is not None
            ts = ts_ms(d.get("timestamp"))
            uuid = d.get("uuid")
            if uuid and ts is not None:
                uts[uuid] = ts
            if ts is not None:
                sp = span.get(tkey)
                if sp is None:
                    span[tkey] = [ts, ts]
                elif ts < sp[0]:
                    sp[0] = ts
                elif ts > sp[1]:
                    sp[1] = ts
            out["nlines"][tkey] += 1
            cwd = d.get("cwd")
            mt = meta.get(tkey)
            if mt is None:
                mt = meta[tkey] = {"cwd": None, "version": None, "eps": collections.Counter(), "sdk": 0}
            if cwd and mt["cwd"] is None:
                mt["cwd"] = cwd
            if d.get("version") and mt["version"] is None:
                mt["version"] = d["version"]
            if d.get("entrypoint"):
                mt["eps"][d["entrypoint"]] += 1
            entry = d.get("entrypoint") or ""
            disp = entry.startswith("sdk")

            if typ == "user":
                msg = d.get("message") or {}
                content = msg.get("content")
                results = []
                if isinstance(content, list):
                    tur = d.get("toolUseResult")
                    spawned = tur.get("agentId") if isinstance(tur, dict) else None
                    for b in content:
                        if isinstance(b, dict) and b.get("type") == "tool_result":
                            is_err = bool(b.get("is_error"))
                            err = None
                            if is_err:
                                c = b.get("content")
                                err = clean((c if isinstance(c, str) else block_text(c))[:ERR_CAP])
                            results.append((b.get("tool_use_id"), is_err, err, spawned))
                text = block_text(content)
                prompt = None
                abort = 0
                if text.strip() or not results:
                    origin = d.get("origin")
                    okind = origin.get("kind") if isinstance(origin, dict) else (origin if isinstance(origin, str) else None)
                    sender = origin.get("from") if isinstance(origin, dict) else None
                    psrc = d.get("promptSource")
                    if psrc == "sdk":
                        mt["sdk"] += 1
                    kind, rule, ptxt, abort, snd = classify(
                        text, sub, disp, okind, psrc, bool(d.get("isMeta")),
                        bool(d.get("isCompactSummary")), sender, bool(results), False,
                    )
                    if rule == "fork-directive":
                        # Everything above this line is the parent's history, inherited by the fork.
                        # Its copies can carry the final usage that the parent's own file lacks.
                        for r in recs:
                            if r[0] == "A" and r[10] and not r[13]:
                                out["final"][r[7]] = (r[9], r[10])
                        recs.clear()
                        span.clear()
                        meta.clear()
                        meta[tkey] = {
                            "cwd": cwd, "version": d.get("version"), "sdk": 0,
                            "eps": collections.Counter([entry] if entry else []),
                        }
                        out["titles"].clear()
                        out["nlines"].clear()
                        out["nlines"][tkey] = 1
                        if ts is not None:
                            span[tkey] = [ts, ts]
                        for r in results:
                            out["fork_tu"][tkey] = r[0]
                        results = []
                    prompt = (kind, "user-line/" + rule, clean(ptxt[:TEXT_CAP]), len(ptxt), snd)
                if ts is not None:
                    recs.append(("U", uuid, tkey, home, ts, ln, cwd, results, prompt, abort))

            elif typ == "assistant":
                msg = d.get("message") or {}
                mid = msg.get("id") or uuid
                model = msg.get("model")
                synth = model == "<synthetic>"
                errname = None
                if d.get("isApiErrorMessage") or d.get("error"):
                    e = d.get("error")
                    errname = e if isinstance(e, str) and e else "api_error"
                u = msg.get("usage") or {}
                think = (u.get("output_tokens_details") or {}).get("thinking_tokens")
                usage = (
                    u.get("input_tokens"), u.get("output_tokens"), think,
                    u.get("cache_read_input_tokens"), u.get("cache_creation_input_tokens"),
                )
                tus = []
                content = msg.get("content")
                if isinstance(content, list):
                    for b in content:
                        if isinstance(b, dict) and b.get("type") == "tool_use":
                            name = b.get("name") or "?"
                            inp = b.get("input")
                            spawn = None
                            if name in ("Agent", "Task") and isinstance(inp, dict):
                                spawn = (inp.get("subagent_type"), inp.get("description"), inp.get("name"))
                            arg = tool_arg(name, inp)
                            tus.append((b.get("id"), name, clean(arg) if arg else arg, spawn))
                eff = d.get("effort")
                if ts is not None:
                    recs.append((
                        "A", uuid, tkey, home, ts, ln, cwd, mid, None if synth else model, usage,
                        msg.get("stop_reason"), eff if isinstance(eff, str) else None, errname, synth,
                        tus, uts.get(d.get("parentUuid")),
                    ))

            elif typ == "system":
                st = d.get("subtype")
                if st == "compact_boundary" and ts is not None:
                    recs.append(("C", uuid, tkey, home, ts, ln))
                elif st == "local_command" and ts is not None and isinstance(d.get("content"), str):
                    kind, rule, ptxt, _, snd = classify(
                        d["content"], sub, disp, None, None, False, False, None, False, True
                    )
                    recs.append(("P", uuid, tkey, home, ts, ln, cwd,
                                 (kind, "system-local-command/" + rule, clean(ptxt[:TEXT_CAP]), len(ptxt), snd)))

            elif typ == "attachment":
                att = d.get("attachment")
                if isinstance(att, dict) and att.get("type") == "queued_command" and ts is not None:
                    text = block_text(att.get("prompt"))
                    origin = att.get("origin")
                    okind = origin.get("kind") if isinstance(origin, dict) else None
                    if att.get("commandMode") == "task-notification":
                        okind = "task-notification"
                    kind, rule, ptxt, _, snd = classify(
                        text, sub, disp, okind, None, bool(att.get("isMeta")), False,
                        origin.get("from") if isinstance(origin, dict) else None, False, False,
                    )
                    recs.append(("P", uuid, tkey, home, ts, ln, cwd,
                                 (kind, "queued-attachment/" + rule, clean(ptxt[:TEXT_CAP]), len(ptxt), snd)))

            elif typ in ("ai-title", "custom-title", "summary"):
                title = d.get("aiTitle") or d.get("customTitle") or d.get("summary")
                if isinstance(title, str) and title:
                    rank = {"summary": 0, "ai-title": 1, "custom-title": 2}[typ]
                    cur = out["titles"].get(tkey)
                    if cur is None or rank >= cur[0]:
                        out["titles"][tkey] = (rank, clean(title))

            elif typ == "cost-state":
                c = d.get("totalCostUSD")
                if isinstance(c, (int, float)):
                    runs = out["cost"].setdefault(tkey, {})
                    k = d.get("startTime")
                    if c > runs.get(k, -1.0):
                        runs[k] = float(c)
    return out


def scan_safe(path):
    try:
        return scan(path)
    except Exception as e:  # count and exclude the file rather than abort the whole run
        return {"error": type(e).__name__}


def size_or_zero(path):
    try:
        return os.path.getsize(path)
    except OSError:  # gone since it was listed: scan_safe reports it
        return 0


# ---------------------------------------------------------------- merge

class Thread:
    __slots__ = (
        "sid", "aid", "t0", "t1", "cwd", "version", "eps", "sdk", "title", "cost", "files",
        "home", "n_compact", "n_abort", "tus", "trs", "prompts", "resp", "fork_tu",
        "parent", "agent", "origin",
    )

    def __init__(self, sid, aid):
        self.sid, self.aid = sid, aid
        self.t0 = self.t1 = None
        self.cwd = self.version = self.title = self.home = None
        self.eps = collections.Counter()
        self.sdk = 0
        self.cost = {}
        self.files = collections.Counter()
        self.n_compact = self.n_abort = 0
        self.tus = {}      # tool_use id -> (ts, name, arg, spawn)
        self.trs = {}      # tool_use id -> (ts, is_error, err, spawned_aid)
        self.prompts = []  # (ts, cwd, kind, rule, text, chars, sender)
        self.resp = []     # message ids owned, in order
        self.fork_tu = None
        self.parent = None
        self.agent = None
        self.origin = None

    @property
    def id(self):
        return self.sid if self.aid is None else "%s/agent-%s" % (self.sid, self.aid)


def provider_of(model):
    if not model:
        return None
    if model.startswith("claude"):
        return "anthropic"
    if model.startswith("kimi"):
        return "kimi"
    return None


def top(counter):
    """Most common key; ties broken by first insertion."""
    best = None
    for k, v in counter.items():
        if best is None or v > counter[best]:
            best = k
    return best


def remove_out():
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            os.remove(OUT + suffix)
        except FileNotFoundError:
            pass


def main():
    t_run = time.time()
    files = sorted(glob.glob(os.path.join(PROJECTS, "**", "*.jsonl"), recursive=True))
    have_history = os.path.isfile(HISTORY)
    if not files and not have_history:
        remove_out()
        print("claude-code: skipped, no history.jsonl or transcripts in %s" % CLAUDE)
        return 0

    # ---- history
    hist_rows = []
    hist_bad = 0
    hist_by_sid = collections.Counter()
    hist_t = []
    if have_history:
        with open(HISTORY, "rb") as fh:
            for raw in fh:
                if not raw.strip():
                    continue
                try:
                    d = json.loads(raw)
                    disp = d["display"]
                    ts = ts_ms(d["timestamp"])
                    if not isinstance(disp, str) or ts is None:
                        raise ValueError
                except (ValueError, KeyError, TypeError):
                    hist_bad += 1
                    continue
                sid = d.get("sessionId") or None
                if sid:
                    hist_by_sid[sid] += 1
                hist_t.append(ts)
                hist_rows.append((
                    HARNESS, sid, ts, d.get("project") or None,
                    "command" if disp.startswith("/") else "typed",
                    clean(disp[:TEXT_CAP]), len(disp), "history",
                ))
    hist_lo, hist_hi = (min(hist_t), max(hist_t)) if hist_t else (None, None)

    # ---- transcripts
    order = sorted(files, key=size_or_zero, reverse=True)
    with multiprocessing.Pool(min(len(order) or 1, max(2, (os.cpu_count() or 4) - 2))) as pool:
        scans = pool.map(scan_safe, order, chunksize=1)
    errors = collections.Counter(s["error"] for s in scans if "error" in s)
    scans = [s for s in scans if "error" not in s]
    scans.sort(key=lambda s: s["path"])

    n_empty = sum(1 for s in scans if s["typed_lines"] == 0)
    scans = [s for s in scans if s["typed_lines"] > 0]
    bad_lines = sum(s["bad"] for s in scans)

    threads = {}

    def thread(tkey):
        t = threads.get(tkey)
        if t is None:
            t = threads[tkey] = Thread(*tkey)
        return t

    size_of = {}
    inherited_final = {}
    for s in scans:
        size_of[s["path"]] = s["bytes"]
        for tkey, (a, b) in s["span"].items():
            t = thread(tkey)
            t.t0 = a if t.t0 is None or a < t.t0 else t.t0
            t.t1 = b if t.t1 is None or b > t.t1 else t.t1
        for tkey, n in s["nlines"].items():
            t = thread(tkey)
            t.files[s["path"]] += n
            if _is_home(s["path"], tkey):
                t.home = s["path"]
        for tkey, mt in s["meta"].items():
            t = thread(tkey)
            is_home = _is_home(s["path"], tkey)
            if mt["cwd"] and (t.cwd is None or is_home):
                t.cwd = mt["cwd"]
            if mt["version"] and (t.version is None or is_home):
                t.version = mt["version"]
            t.eps.update(mt["eps"])
            t.sdk += mt["sdk"]
        for tkey, (rank, title) in s["titles"].items():
            t = thread(tkey)
            if t.title is None or rank >= t.title[0]:
                t.title = (rank, title)
        for tkey, runs in s["cost"].items():
            t = thread(tkey)
            for k, v in runs.items():
                if v > t.cost.get(k, -1.0):
                    t.cost[k] = v
        for tkey, tu in s["fork_tu"].items():
            thread(tkey).fork_tu = tu
        inherited_final.update(s["final"])

    # Home lines first, so a line copied into another file stays with its original thread.
    recs = []
    for s in scans:
        p = s["path"]
        recs.extend((not r[3], p, r[5], r) for r in s["recs"])
    recs.sort(key=lambda x: x[:3])

    seen_uuid = set()
    resp = {}
    for _, _path, _ln, r in recs:
        uuid = r[1]
        if uuid:
            if uuid in seen_uuid:
                continue
            seen_uuid.add(uuid)
        t = thread(r[2])
        tag = r[0]
        if tag == "U":
            _, _, _, _, ts, _, cwd, results, prompt, abort = r
            for tid, is_err, err, spawned in results:
                if tid and tid not in t.trs:
                    t.trs[tid] = (ts, is_err, err, spawned)
            if prompt:
                t.prompts.append((ts, cwd) + prompt)
            t.n_abort += abort
        elif tag == "A":
            (_, _, tkey, _, ts, _, _cwd, mid, model, usage, stop, eff, errname, synth, tus, pts) = r
            if synth and not errname:
                continue
            m = resp.get(mid)
            if m is None:
                m = resp[mid] = {
                    "tkey": tkey, "ts": ts, "last": ts, "pts": pts, "model": model, "usage": usage,
                    "stop": stop, "eff": eff, "err": errname, "synth": synth,
                }
                t.resp.append(mid)
            elif m["tkey"] != tkey:
                continue
            else:
                if ts > m["last"]:
                    m["last"] = ts
                if ts < m["ts"]:
                    m["ts"] = ts
                if stop or not m["stop"]:
                    m["usage"] = usage
                    if stop:
                        m["stop"] = stop
                if model and not m["model"]:
                    m["model"] = model
                if eff:
                    m["eff"] = eff
                if errname:
                    m["err"] = errname
            for tid, name, arg, spawn in tus:
                if tid and tid not in t.tus:
                    t.tus[tid] = (ts, name, arg, spawn)
        elif tag == "C":
            t.n_compact += 1
        elif tag == "P":
            t.prompts.append((r[4], r[6]) + r[7])

    for mid, (usage, stop) in inherited_final.items():
        m = resp.get(mid)
        if m is not None and not m["stop"]:
            m["usage"], m["stop"] = usage, stop

    # ---- drop threads with no timestamped record
    for k in [k for k, t in threads.items() if t.t0 is None]:
        del threads[k]

    # ---- link subagent threads to the tool call that spawned them
    by_sid = collections.defaultdict(list)
    for t in threads.values():
        by_sid[t.sid].append(t)
    for sid, ts_ in by_sid.items():
        spawned = {}   # agentId -> (owner thread, tool_use)
        owner = {}     # tool_use id -> owner thread
        named = collections.defaultdict(list)
        for t in ts_:
            for tid, tu in t.tus.items():
                if tu[3] is None:
                    continue
                owner[tid] = t
                res = t.trs.get(tid)
                if res and res[3]:
                    spawned.setdefault(res[3], (t, tu))
                if tu[3][2] and not (res and res[1]):
                    named[tu[3][2]].append((tu[0], t, tu))
        for t in ts_:
            if t.aid is None:
                continue
            hit = spawned.get(t.aid)  # the spawning tool result names this agent id
            if hit is None and t.fork_tu in owner:  # a fork: its first line answers the spawning tool call
                o = owner[t.fork_tu]
                hit = (o, o.tus[t.fork_tu])
            if hit is None:  # a teammate: its agent id starts with the name it was spawned under
                m = RE_TEAMMATE_AID.match(t.aid)
                cands = sorted(named.get(m.group(1), ()), key=lambda c: c[0]) if m else []
                if cands:
                    before = [c for c in cands if c[0] <= t.t0 + 5000]
                    c = before[-1] if before else cands[0]
                    hit = (c[1], c[2])
            if hit is None:
                continue
            if hit[0] is not t:
                t.parent = hit[0]
            t.agent = hit[1][3][0]
            if t.title is None and hit[1][3][1]:
                t.title = (0, clean(str(hit[1][3][1])))

    # ---- origin
    for t in threads.values():
        if t.aid is not None:
            t.origin = "subagent"
        elif t.eps:  # the entrypoint recorded on most lines
            t.origin = "dispatched" if top(t.eps).startswith("sdk") else "typed"
        elif t.sdk:  # no entrypoint: prompts marked as coming from the SDK
            t.origin = "dispatched"
        elif hist_by_sid.get(t.sid):  # no entrypoint: the session has rows in history.jsonl
            t.origin = "typed"
        elif hist_lo is not None and hist_lo <= t.t0 <= hist_hi:  # history covers the period and has none
            t.origin = "dispatched"
        else:
            t.origin = "unknown"

    # ---- resolve agent-to-agent messages inside subagent threads
    def from_parent(t, sender):
        p = t.parent
        if not sender:
            return False
        if p is None or p.aid is None:
            return sender in ("team-lead", "main")
        if sender == p.aid:
            return True
        m = RE_TEAMMATE_AID.match(p.aid)
        return bool(m and m.group(1) == sender)

    # ---- rows
    session_rows, prompt_rows, tool_rows, resp_rows = [], [], [], []
    for tkey in sorted(threads, key=lambda k: (threads[k].t0, k[0], k[1] or "")):
        t = threads[tkey]
        sid_ = t.id
        n_user = 0
        for ts, cwd, kind, _rule, text, chars, sender in t.prompts:
            if kind == "?peer":
                kind = "agent" if from_parent(t, sender) else "injected"
            if kind != "injected":
                n_user += 1
            prompt_rows.append((HARNESS, sid_, ts, cwd or t.cwd, kind, text, chars, "transcript"))

        n_tool = n_err = 0
        for tid, (ts, name, arg, _spawn) in t.tus.items():
            res = t.trs.get(tid)
            if res is None:
                tool_rows.append((HARNESS, sid_, ts, None, name, None, arg, None))
            else:
                ok = 0 if res[1] else 1
                n_err += 1 - ok
                tool_rows.append((HARNESS, sid_, ts, max(0, res[0] - ts), name, ok, arg, res[2] if not ok else None))
            n_tool += 1

        models, efforts = collections.Counter(), collections.Counter()
        tok = [None] * 5
        for mid in t.resp:
            m = resp[mid]
            row_tok = [None] * 5
            if not m["synth"]:
                i, o, th, cr, cw = m["usage"]
                if isinstance(th, int) and isinstance(o, int) and 0 <= th <= o:
                    o -= th
                else:
                    th = None
                row_tok = [i, o, th, cr, cw]
                for k in range(5):
                    if isinstance(row_tok[k], int):
                        tok[k] = (tok[k] or 0) + row_tok[k]
            if m["model"]:
                models[m["model"]] += 1
            if m["eff"]:
                efforts[m["eff"]] += 1
            dur = m["last"] - m["pts"] if m["pts"] is not None and m["last"] >= m["pts"] else None
            resp_rows.append((
                HARNESS, sid_, m["ts"], dur, m["model"], provider_of(m["model"]), m["eff"],
                row_tok[0], row_tok[1], row_tok[2], row_tok[3], row_tok[4], None,
                m["err"] if (m["err"] and (m["synth"] or not m["stop"])) else m["stop"],
            ))

        model = top(models)
        src = t.home or top(t.files)
        root = t.sid
        parent = None if t.aid is None else (t.parent.id if t.parent is not None else t.sid)
        session_rows.append((
            HARNESS, sid_, parent, root, t.origin, t.cwd, t.title[1] if t.title else None, t.agent,
            model, provider_of(model), top(efforts), None, t.version, t.t0, t.t1,
            n_user, len(t.resp), n_tool, n_err, tok[0], tok[1], tok[2], tok[3], tok[4],
            sum(t.cost.values()) if t.cost else None, t.n_compact, t.n_abort,
            size_of.get(src), src,
        ))

    # ---- write
    remove_out()
    db = sqlite3.connect(OUT)
    db.executescript(DDL)
    db.executemany("INSERT INTO session VALUES(%s)" % ",".join("?" * 29), session_rows)
    db.executemany("INSERT INTO prompt VALUES(?,?,?,?,?,?,?,?)", hist_rows)
    db.executemany("INSERT INTO prompt VALUES(?,?,?,?,?,?,?,?)", prompt_rows)
    db.executemany("INSERT INTO tool_call VALUES(?,?,?,?,?,?,?,?)", tool_rows)
    db.executemany("INSERT INTO response VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", resp_rows)
    db.commit()

    # ---- summary and self-check
    one = lambda sql, *a: db.execute(sql, a).fetchone()[0]
    print("claude-code: %d transcript files, %d history lines in %.1fs"
          % (len(scans), len(hist_rows), time.time() - t_run))
    print("  " + "  ".join("%s %d" % (tbl, one("SELECT count(*) FROM %s" % tbl))
                           for tbl in ("session", "prompt", "tool_call", "response")))
    print("  in %d: %d sessions started, %d history prompts" % (
        common.YEAR, one("SELECT count(*) FROM session WHERE t_start>=? AND t_start<?", common.Y0, common.Y1),
        one("SELECT count(*) FROM prompt WHERE src='history' AND ts>=? AND ts<?", common.Y0, common.Y1)))
    if hist_bad or bad_lines or n_empty or errors:
        print("  left out: unparseable history lines %d, unparseable transcript lines %d, files without records %d, "
              "files that failed to read %d%s"
              % (hist_bad, bad_lines, n_empty, sum(errors.values()),
                 " (%s)" % ", ".join(sorted(errors)) if errors else ""))
    ts_hi = int((time.time() + 2 * 86400) * 1000)
    failed = []
    if one("SELECT count(*) FROM session WHERE t_end < t_start"):
        failed.append("a session ends before it starts")
    if sum(one("SELECT count(*) FROM %s WHERE %s < ? OR %s >= ?" % (tbl, col, col), TS_LO, ts_hi)
           for tbl, col in (("session", "t_start"), ("session", "t_end"), ("prompt", "ts"),
                            ("tool_call", "ts"), ("response", "ts"))):
        failed.append("timestamps before 2020 or in the future")
    if one(
        "SELECT count(*) FROM session s"
        " LEFT JOIN (SELECT session_id, count(*) n FROM prompt WHERE src='transcript'"
        "            AND kind IN ('typed','command','agent') GROUP BY 1) p ON p.session_id=s.id"
        " LEFT JOIN (SELECT session_id, count(*) n, sum(ok=0) e FROM tool_call GROUP BY 1) t ON t.session_id=s.id"
        " LEFT JOIN (SELECT session_id, count(*) n, sum(tok_in) a, sum(tok_out) b, sum(tok_reason) c,"
        "            sum(tok_cache_read) d, sum(tok_cache_write) e FROM response GROUP BY 1) r ON r.session_id=s.id"
        " WHERE s.n_user != coalesce(p.n,0) OR s.n_assistant != coalesce(r.n,0) OR s.n_tool != coalesce(t.n,0)"
        " OR s.n_tool_err != coalesce(t.e,0) OR coalesce(s.tok_in,0) != coalesce(r.a,0)"
        " OR coalesce(s.tok_out,0) != coalesce(r.b,0) OR coalesce(s.tok_reason,0) != coalesce(r.c,0)"
        " OR coalesce(s.tok_cache_read,0) != coalesce(r.d,0) OR coalesce(s.tok_cache_write,0) != coalesce(r.e,0)"
    ):
        failed.append("session counters differ from their rows")
    if sum(one("SELECT count(*) FROM %s WHERE %s session_id NOT IN (SELECT id FROM session)" % (tbl, extra))
           for tbl, extra in (("prompt", "src='transcript' AND"), ("tool_call", ""), ("response", ""))):
        failed.append("rows without a session")
    db.close()
    if failed:
        print("  warning, self-check failed: %s" % "; ".join(failed))
    print("  wrote %s" % OUT)
    return 0


def _is_home(path, tkey):
    parts = path.split(os.sep)
    base = os.path.basename(path)[: -len(".jsonl")]
    if len(parts) >= 3 and parts[-2] == "subagents":
        return tkey == (parts[-3], base[len("agent-"):] if base.startswith("agent-") else None)
    return tkey == (base, None)


if __name__ == "__main__":
    sys.exit(main())
