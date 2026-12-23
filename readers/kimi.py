#!/usr/bin/env python3
"""Kimi Code -> src_kimi.sqlite

    python3 -m readers.kimi        (from the folder that holds run.py)

Reads Kimi's own folders and never writes to them:
  ~/.kimi-code or $KIMI_CODE_HOME, Kimi Code CLI 2.x
    sessions/<workspace>/session_<uuid>/state.json                 title, working directory, the agents
    sessions/<workspace>/session_<uuid>/agents/<agent>/wire.jsonl  one event log per agent, subagents included
    projects.json                                                  the folder behind each workspace key
    user-history/<md5 of working directory>.jsonl                  every line typed into the terminal UI there
  ~/.kimi or $KIMI_SHARE_DIR, Kimi CLI 1.x
    sessions/<md5 of working directory>/<uuid>/wire.jsonl          one event log per session
    kimi.json, user-history/                                       the working directories, the typed lines

Writes src_kimi.sqlite into the output folder (./out, or $WRAPPED_OUT) with the unified session / prompt /
tool_call / response tables that build.py merges. The file is recreated on every run.
With no Kimi event log on this machine the step is skipped: one line, no output file, exit status 0.

Typed or dispatched. An event log marks every prompt that came from outside as "user", whoever sent it, so the
session's origin is read from what Kimi records around it, in this order:
  1. bound to an Agent Client Protocol runtime ("acp:..."), or client kind "acp": another program drove it -> dispatched
  2. client kind is one of Kimi's own windows other than the terminal (desktop app, web, editor panel) -> typed
  3. one of its prompts is in the terminal UI's input history for its working directory -> typed
  4. it has prompts, none of them in that history, and Kimi keeps such a history here: nobody typed them into
     the terminal (a --prompt run, or a protocol client from before bindings were logged) -> dispatched
  5. no input history folder at all -> unknown, prompts counted as typed; no prompt at all -> unknown
In a dispatched session the "user" prompts are kind 'agent'.

Python 3.9+, standard library only.
"""
import collections
import glob
import hashlib
import json
import os
import re
import sys
import time

import common

HARNESS = "kimi"
KIMI = os.environ.get("KIMI_CODE_HOME") or os.path.join(common.HOME, ".kimi-code")
LEGACY = os.environ.get("KIMI_SHARE_DIR") or os.path.join(common.HOME, ".kimi")

TEXT_CAP = 20000
ARG_CAP = 300
ERR_CAP = 200

UI_CLIENTS = ("desktop", "desktop/rc", "cli/web", "cli/rc", "vscode")
USAGE = ("inputOther", "output", "inputCacheRead", "inputCacheCreation")
USAGE_LEGACY = ("input_other", "output", "input_cache_read", "input_cache_creation")
ARG_KEYS = ("command", "path", "file_path", "pattern", "query", "url", "skill", "task_id", "description", "prompt")
RE_IMAGE = re.compile(r"\[image #\d+ \([^)]*\)\]")  # what the input history keeps where an image was pasted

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
            d = json.load(fh)
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def parts_text(v):
    """Text of an input or output: a str, or a list of parts whose text parts are joined as they were split."""
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return "".join(p.get("text") or "" for p in v if isinstance(p, dict) and p.get("type") == "text")
    return ""


def tokens(u, keys):
    """-> (in, out, cache read, cache write), None where the log has no number."""
    if not isinstance(u, dict):
        return None
    return tuple(u.get(k) if isinstance(u.get(k), int) else None for k in keys)


def tool_arg(name, a):
    """Main argument of a tool call: the command, the path, the query."""
    if not isinstance(a, dict):
        return a[:ARG_CAP] if isinstance(a, str) and a else None
    if "subagent_type" in a or "subagent_name" in a or name in ("Agent", "Task"):
        kind = a.get("subagent_type") or a.get("subagent_name")
        return ("%s: %s" % (kind, a.get("description") or "") if kind else str(a.get("description") or ""))[:ARG_CAP]
    if name == "Skill":
        return ("%s %s" % (a.get("skill") or "", a.get("args") or "")).strip()[:ARG_CAP]
    qs = a.get("questions")
    if isinstance(qs, list) and qs and isinstance(qs[0], dict):
        return str(qs[0].get("question") or "")[:ARG_CAP]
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


_TYPED = {}


def typed_lines(home, workdir):
    """Every line submitted in the terminal UI in this working directory, images taken out. None: no such file."""
    key = (home, workdir)
    if key not in _TYPED:
        lines = None
        name = hashlib.md5(workdir.encode("utf-8", "replace")).hexdigest() + ".jsonl"
        try:
            with open(os.path.join(home, "user-history", name), "rb") as fh:
                lines = set()
                for raw in fh:
                    try:
                        c = json.loads(raw).get("content")
                    except (ValueError, AttributeError):
                        continue
                    if isinstance(c, str):
                        lines.add(RE_IMAGE.sub("", c).strip())
        except OSError:
            pass
        _TYPED[key] = lines
    return _TYPED[key]


def how_started(home, workdir, acp, client, prompts):
    """Origin of a top-level session, by the rules in the module docstring."""
    if acp or client == "acp":
        return "dispatched"
    if client in UI_CLIENTS:
        return "typed"
    texts = [p[2].strip() for p in prompts if p[1] in ("user", "slash")]
    if not texts:
        return "unknown"
    lines = typed_lines(home, workdir) if workdir else None
    if lines and any(t in lines for t in texts):
        return "typed"
    return "dispatched" if os.path.isdir(os.path.join(home, "user-history")) else "unknown"


# ---------------------------------------------------------------- one event log

class Log:
    """What one event log says, before it is known which session it belongs to."""

    def __init__(self):
        self.t0 = self.t1 = None
        self.bad = 0
        self.version = self.cwd = self.profile = self.effort = None
        self.acp = False
        self.prompts = []   # [ts, 'user' | 'slash' | 'agent' | 'injected', text]
        self.calls = {}     # tool call id -> [ts, tool, arg, dur_ms, ok, err]
        self.resps = []     # [ts, dur_ms, model, provider, effort, tokens, stop]
        self.spawned = {}   # subagent id -> (name, description, parent agent id)
        self.n_abort = self.n_compact = 0

    def seen(self, t):
        if self.t0 is None or t < self.t0:
            self.t0 = t
        if self.t1 is None or t > self.t1:
            self.t1 = t


def scan_wire(path):
    """Kimi Code 2.x: one JSON object per line with `type` and `time` (unix ms)."""
    log = Log()
    step = None  # the model step that is open: [time it began, its llm.request, usage reported before it closed]
    side = None  # an llm.request outside the steps (compaction), waiting for its usage record
    with open(path, "rb") as fh:
        for raw in fh:
            try:
                d = json.loads(raw)
            except ValueError:
                log.bad += 1
                continue
            if not isinstance(d, dict):
                log.bad += 1
                continue
            typ = d.get("type")
            t = d.get("created_at" if typ == "metadata" else "time")
            if isinstance(t, (int, float)) and not isinstance(t, bool):
                t = int(t)
                log.seen(t)
            else:
                t = log.t1
                if t is None:
                    continue

            if typ == "context.append_loop_event":
                e = d.get("event") or {}
                et = e.get("type")
                if et == "step.begin":
                    if step is not None and step[2] is not None:  # cut off after the model had answered
                        log.resps.append(reply(step, None, None, None))
                    step = [t, None, None]
                elif et == "step.end":
                    if step is None:
                        step = [t, None, None]
                    a, b = e.get("llmFirstTokenLatencyMs"), e.get("llmStreamDurationMs")
                    dur = int(a + b) if isinstance(a, (int, float)) and isinstance(b, (int, float)) else None
                    log.resps.append(reply(step, tokens(e.get("usage"), USAGE), dur, e.get("finishReason")))
                    step = None
                elif et == "tool.call":
                    arg = tool_arg(e.get("name"), e.get("args"))
                    log.calls.setdefault(e.get("toolCallId") or len(log.calls),
                                         [t, e.get("name") or "?", clean(arg) if arg else arg, None, None, None])
                elif et == "tool.result":
                    c = log.calls.get(e.get("toolCallId"))
                    r = e.get("result")
                    if c is not None and c[4] is None and isinstance(r, dict):
                        ms = r.get("durationMs")
                        c[3] = int(ms) if isinstance(ms, (int, float)) else max(0, t - c[0])
                        c[4] = 0 if r.get("isError") else 1
                        if not c[4]:
                            c[5] = clean(parts_text(r.get("output"))[:ERR_CAP])
            elif typ == "llm.request":
                req = (t, d.get("model"), d.get("provider"), d.get("thinkingEffort"), d.get("kind"))
                if req[4] != "loop":
                    side = req
                elif step is not None:
                    step[1] = req
            elif typ == "usage.record":
                u = tokens(d.get("usage"), USAGE)
                if d.get("usageScope") != "turn":  # a request of its own, outside the steps
                    s = side or (t, None, None, None, d.get("usageScope"))
                    log.resps.append([s[0], max(0, t - s[0]), s[1], s[2], s[3], u, s[4]])
                    side = None
                elif step is not None:  # repeated by step.end; kept for a step that ends without usage
                    step[2] = u
                elif log.resps and log.resps[-1][5] is None:  # arrived after an interrupted step had closed
                    log.resps[-1][5] = u
            elif typ in ("turn.prompt", "turn.steer"):
                o = d.get("origin") if isinstance(d.get("origin"), dict) else {}
                kind = o.get("kind")
                text = parts_text(d.get("input"))
                if kind == "user":
                    log.prompts.append([t, "user", text])
                elif kind in ("skill_activation", "plugin_command") and o.get("trigger") == "user-slash":
                    # the input is the skill's own text; what the person typed is its name and arguments
                    name = "/%s %s" % (o.get("skillName") or o.get("name") or "", o.get("skillArgs") or "")
                    log.prompts.append([t, "slash", name.strip()])
                elif kind == "system_trigger" and o.get("name") == "subagent":
                    log.prompts.append([t, "agent", text])  # the task the parent agent wrote
                else:  # task notifications, skills the model loaded, continuations
                    log.prompts.append([t, "injected", text])
            elif typ == "metadata":
                log.version = d.get("protocol_version")
            elif typ in ("runtime.set_binding", "environment.set_binding"):
                rid = d.get("runtimeId") or d.get("environmentId")
                if isinstance(rid, str) and rid.startswith("acp:"):
                    log.acp = True
            elif typ in ("profile.bind", "config.update"):
                env = d.get("environmentDisclosure")
                cwd = env.get("cwd") if isinstance(env, dict) else d.get("cwd")
                if isinstance(cwd, str) and cwd and log.cwd is None:
                    log.cwd = cwd
                if d.get("profileName"):
                    log.profile = d["profileName"]
                if d.get("thinkingEffort"):
                    log.effort = d["thinkingEffort"]
            elif typ == "turn.cancel":
                log.n_abort += 1
            elif typ == "full_compaction.complete":
                log.n_compact += 1
            elif typ == "subagent.spawned":
                log.spawned[d.get("subagentId")] = (d.get("subagentName"), d.get("description"), d.get("parentAgentId"))
    if step is not None and step[2] is not None:
        log.resps.append(reply(step, None, None, None))
    return log


def reply(step, usage, dur, stop):
    """Response record of a model step; model and provider come from the llm.request that opened it."""
    req = step[1] or (step[0], None, None, None)
    return [req[0], dur, req[1], req[2], req[3], usage or step[2], stop]


def scan_legacy(path):
    """Kimi CLI 1.x: {"timestamp": unix seconds, "message": {"type", "payload"}} per line, after a metadata line."""
    log = Log()
    step_t = None
    call = None
    with open(path, "rb") as fh:
        for raw in fh:
            try:
                d = json.loads(raw)
            except ValueError:
                log.bad += 1
                continue
            if not isinstance(d, dict):
                log.bad += 1
                continue
            if d.get("type") == "metadata":
                log.version = d.get("protocol_version")
                continue
            t, msg = d.get("timestamp"), d.get("message")
            if not isinstance(t, (int, float)) or isinstance(t, bool) or not isinstance(msg, dict):
                continue
            t = int(t * 1000)
            log.seen(t)
            typ = msg.get("type")
            p = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
            if typ in ("TurnBegin", "SteerInput"):
                log.prompts.append([t, "user", parts_text(p.get("user_input"))])
            elif typ == "StepBegin":
                step_t = t
            elif typ == "ToolCall":
                fn = p.get("function") if isinstance(p.get("function"), dict) else {}
                call = log.calls.setdefault(p.get("id") or len(log.calls),
                                            [t, fn.get("name") or "?", fn.get("arguments") or "", None, None, None])
            elif typ == "ToolCallPart":  # the arguments arrive in pieces
                if call is not None and isinstance(call[2], str) and isinstance(p.get("arguments_part"), str):
                    call[2] += p["arguments_part"]
            elif typ == "ToolResult":
                c = log.calls.get(p.get("tool_call_id"))
                r = p.get("return_value")
                if c is not None and c[4] is None and isinstance(r, dict):
                    c[3] = max(0, t - c[0])
                    c[4] = 0 if r.get("is_error") else 1
                    if not c[4]:
                        c[5] = clean((parts_text(r.get("message")) or parts_text(r.get("output")))[:ERR_CAP])
            elif typ == "StatusUpdate":
                u = tokens(p.get("token_usage"), USAGE_LEGACY)
                if u is not None:
                    log.resps.append([step_t or t, max(0, t - step_t) if step_t else None, None, None, None, u, None])
            elif typ == "StepInterrupted":
                log.n_abort += 1
            elif typ == "CompactionBegin":
                log.n_compact += 1
    for c in log.calls.values():
        try:
            a = json.loads(c[2]) if c[2] else None
        except ValueError:
            a = c[2]
        arg = tool_arg(c[1], a)
        c[2] = clean(arg) if arg else arg
    return log


# ---------------------------------------------------------------- rows

class Rows:
    def __init__(self):
        self.session, self.prompt, self.tool, self.resp = [], [], [], []
        self.ids = set()
        self.errors = collections.Counter()
        self.bad = self.empty = self.repeated = self.unused = 0

    def read(self, scan, path):
        """-> Log, or None for a file that cannot be read (counted) or holds no dated record (counted)."""
        try:
            log = scan(path)
        except Exception as e:  # count and leave out the file rather than abort the whole run
            self.errors[type(e).__name__] += 1
            return None
        self.bad += log.bad
        if log.t0 is None:
            self.empty += 1
            return None
        return log

    def add(self, sid, parent, root, origin, cwd, title, agent, log, path):
        if not (log.prompts or log.resps or log.calls):  # opened and closed again without a word
            self.unused += 1
            return
        if sid in self.ids:
            self.repeated += 1
            return
        self.ids.add(sid)
        n_user = 0
        person = origin in ("typed", "unknown")  # otherwise whatever is marked "user" came from a program
        for ts, kind, text in log.prompts:
            if kind in ("user", "slash"):
                kind = "agent" if not person else "command" if text.lstrip().startswith("/") else "typed"
            if kind != "injected":
                n_user += 1
            self.prompt.append((HARNESS, sid, ts, cwd, kind, clean(text[:TEXT_CAP]), len(text), "transcript"))
        n_err = 0
        for ts, tool, arg, dur, ok, err in log.calls.values():
            n_err += ok == 0
            self.tool.append((HARNESS, sid, ts, dur, tool, ok, arg, err))
        models, providers, efforts = collections.Counter(), collections.Counter(), collections.Counter()
        tok = [None] * 4
        for ts, dur, model, provider, effort, usage, stop in log.resps:
            usage = usage or (None,) * 4
            for k in range(4):
                if usage[k] is not None:
                    tok[k] = (tok[k] or 0) + usage[k]
            if model:
                models[model] += 1
            if provider:
                providers[provider] += 1
            if effort:
                efforts[effort] += 1
            self.resp.append((HARNESS, sid, ts, dur, model, provider, effort,
                              usage[0], usage[1], None, usage[2], usage[3], None, stop))
        try:
            size = os.path.getsize(path)
        except OSError:
            size = None
        self.session.append((
            HARNESS, sid, parent, root, origin, cwd, clean(title) if isinstance(title, str) and title else None,
            agent, top(models), top(providers), top(efforts) or log.effort, None, log.version, log.t0, log.t1,
            n_user, len(log.resps), len(log.calls), n_err, tok[0], tok[1], None, tok[2], tok[3],
            None, log.n_compact, log.n_abort, size, path,
        ))


def add_session(rows, sdir, paths, root):
    """Kimi Code 2.x: a session folder with state.json and one event log per agent."""
    state = read_json(os.path.join(sdir, "state.json"))
    agents = state.get("agents") if isinstance(state.get("agents"), dict) else {}
    sid = os.path.basename(sdir)
    if sid.startswith("session_"):
        sid = sid[len("session_"):]
    logs = {}
    spawned = {}
    for path in paths:
        log = rows.read(scan_wire, path)
        if log is not None:
            logs[os.path.basename(os.path.dirname(path))] = (log, path)
            spawned.update(log.spawned)
    for aid in sorted(logs, key=lambda a: (a != "main", a)):
        log, path = logs[aid]
        meta = agents.get(aid) if isinstance(agents.get(aid), dict) else {}
        cwd = state.get("cwd") or state.get("workDir") or log.cwd or root
        if aid == "main" or meta.get("type") == "main":
            origin = how_started(KIMI, cwd, log.acp, state.get("clientKind"), log.prompts)
            rows.add(sid, None, sid, origin, cwd, state.get("title"), None, log, path)
            continue
        name, title, parent = spawned.get(aid) or (None, None, None)
        labels = meta.get("labels") if isinstance(meta.get("labels"), dict) else {}
        parent = meta.get("parentAgentId") or parent or "main"
        rows.add("%s/%s" % (sid, aid), sid if parent == "main" else "%s/%s" % (sid, parent), sid, "subagent",
                 log.cwd or cwd, title, name or labels.get("profileName") or log.profile, log, path)


def add_legacy(rows, sdir, path, cwd):
    """Kimi CLI 1.x: a session folder with one event log."""
    log = rows.read(scan_legacy, path)
    if log is None:
        return
    state = read_json(os.path.join(sdir, "state.json"))
    origin = how_started(LEGACY, cwd, False, None, log.prompts)
    rows.add(os.path.basename(sdir), None, os.path.basename(sdir), origin, cwd, state.get("custom_title"), None,
             log, path)


def undated(sdir):
    """A 1.x session with prompts in context.jsonl and no event log: it happened, but nothing says when."""
    try:
        with open(os.path.join(sdir, "context.jsonl"), "rb") as fh:
            for raw in fh:
                if b'"user"' in raw:
                    try:
                        if json.loads(raw).get("role") == "user":
                            return True
                    except (ValueError, AttributeError):
                        pass
    except OSError:
        pass
    return False


def main():
    t_run = time.time()
    sessions = collections.defaultdict(list)
    for path in sorted(glob.glob(os.path.join(glob.escape(KIMI), "sessions", "*", "*", "agents", "*", "wire.jsonl"))):
        sessions[os.path.dirname(os.path.dirname(os.path.dirname(path)))].append(path)
    legacy = sorted(glob.glob(os.path.join(glob.escape(LEGACY), "sessions", "*", "*", "wire.jsonl")))
    with_log = set(os.path.dirname(p) for p in legacy)
    n_undated = sum(1 for p in glob.glob(os.path.join(glob.escape(LEGACY), "sessions", "*", "*", "context.jsonl"))
                    if os.path.dirname(p) not in with_log and undated(os.path.dirname(p)))
    if not sessions and not legacy:
        common.skipped(HARNESS, "no event logs in %s or %s%s" % (
            KIMI, LEGACY, ", %d sessions without one cannot be dated" % n_undated if n_undated else ""))

    rows = Rows()
    projects = read_json(os.path.join(KIMI, "projects.json")).get("projects")
    projects = projects if isinstance(projects, dict) else {}
    for sdir in sessions:
        project = projects.get(os.path.basename(os.path.dirname(sdir)))
        add_session(rows, sdir, sessions[sdir], project.get("root") if isinstance(project, dict) else None)
    work_dirs = read_json(os.path.join(LEGACY, "kimi.json")).get("work_dirs")
    by_hash = {}
    for w in work_dirs if isinstance(work_dirs, list) else ():
        if isinstance(w, dict) and isinstance(w.get("path"), str):
            by_hash[hashlib.md5(w["path"].encode("utf-8", "replace")).hexdigest()] = w["path"]
    for path in legacy:
        sdir = os.path.dirname(path)
        add_legacy(rows, sdir, path, by_hash.get(os.path.basename(os.path.dirname(sdir))))

    db = common.fresh(HARNESS)
    db.executemany("INSERT INTO session VALUES(%s)" % ",".join("?" * 29), rows.session)
    db.executemany("INSERT INTO prompt VALUES(?,?,?,?,?,?,?,?)", rows.prompt)
    db.executemany("INSERT INTO tool_call VALUES(?,?,?,?,?,?,?,?)", rows.tool)
    db.executemany("INSERT INTO response VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows.resp)
    db.commit()

    one = lambda sql, *a: db.execute(sql, a).fetchone()[0]
    n_logs = sum(len(v) for v in sessions.values())
    print("kimi: %d event logs%s in %.1fs" % (
        n_logs + len(legacy), ", %d of them from Kimi CLI 1.x" % len(legacy) if legacy else "", time.time() - t_run))
    print("  " + "  ".join("%s %d" % (tbl, one("SELECT count(*) FROM %s" % tbl))
                           for tbl in ("session", "prompt", "tool_call", "response")))
    origins = dict(db.execute("SELECT origin, count(*) FROM session WHERE t_start>=? AND t_start<? GROUP BY 1",
                              (common.Y0, common.Y1)))
    print("  in %d: %d sessions started (%s), %d prompts typed" % (
        common.YEAR, sum(origins.values()),
        ", ".join("%s %d" % (o, origins[o]) for o in ("typed", "dispatched", "subagent", "unknown") if o in origins),
        one("SELECT count(*) FROM prompt WHERE kind IN ('typed','command') AND ts>=? AND ts<?", common.Y0, common.Y1)))
    left = [("sessions opened and never used", rows.unused), ("unparseable lines", rows.bad),
            ("logs without a dated record", rows.empty), ("logs repeating a session id", rows.repeated),
            ("logs that failed to read (%s)" % ", ".join(sorted(rows.errors)), sum(rows.errors.values())),
            ("1.x sessions with prompts but no event log", n_undated)]
    if any(n for _, n in left):
        print("  left out: " + ", ".join("%s %d" % (what, n) for what, n in left if n))
    db.close()
    print("  wrote %s" % os.path.join(common.OUT, "src_%s.sqlite" % HARNESS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
