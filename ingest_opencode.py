#!/usr/bin/env python3
"""opencode -> src_opencode.sqlite

    python3 ingest_opencode.py                          both steps below, in order
    python3 ingest_opencode.py scan [max_part_rowid]    read-only pass over opencode.db into oc_* staging tables
    python3 ingest_opencode.py derive                   staging -> unified session / prompt / tool_call / response

Reads opencode's database, opencode/opencode.db under ~/.local/share or $XDG_DATA_HOME. It is only ever
opened with mode=ro. The scan reads every message and part, so it is the slow step on a large database.

Writes src_opencode.sqlite into the output folder (./out, or $WRAPPED_OUT): the staging tables, plus the
unified tables that build.py merges. `scan` recreates the file, `derive` rebuilds the unified tables in it.
With no opencode database on this machine the step is skipped: one line, no output file, exit status 0.

Python 3.9+, standard library only.
"""
import json
import os
import pathlib
import re
import sqlite3
import sys
import time
from collections import Counter
from multiprocessing import Pool

import common

SRC = os.path.abspath(os.path.join(
    os.environ.get("XDG_DATA_HOME") or os.path.join(common.HOME, ".local", "share"), "opencode", "opencode.db"))
OUT = os.path.join(common.OUT, "src_opencode.sqlite")
H = "opencode"
WORKERS = min(12, os.cpu_count() or 1)

STAGING = """
create table oc_session(id text primary key, parent_id text, directory text, title text, version text,
  time_created int, time_updated int, time_compacting int, agent text, model text, cost real,
  tokens_input int, tokens_output int, tokens_reasoning int, tokens_cache_read int, tokens_cache_write int,
  summary_additions int, summary_deletions int, summary_files int);
create table oc_message(id text, session_id text, ts int, role text, agent text, model text, provider text,
  variant text, cost real, tok_in int, tok_out int, tok_reason int, tok_cr int, tok_cw int, t_done int,
  err text, err_msg text, finish text, is_summary int, bytes int);
create table oc_tool(session_id text, message_id text, ts int, dur_ms int, tool text, status text, arg text,
  err text, exit_code int, out_chars int, child text, bytes int);
create table oc_user_text(part_id text, message_id text, session_id text, ts int, synthetic int, text text, chars int);
create table oc_part_stat(session_id text, type text, n int, bytes int);
"""

UNIFIED = """
CREATE TABLE session(
  harness TEXT NOT NULL, id TEXT NOT NULL, parent_id TEXT, root_id TEXT NOT NULL, origin TEXT NOT NULL,
  dir TEXT, title TEXT, agent TEXT, model TEXT, provider TEXT, effort TEXT, profile TEXT, version TEXT,
  t_start INTEGER NOT NULL, t_end INTEGER NOT NULL,
  n_user INTEGER NOT NULL DEFAULT 0, n_assistant INTEGER NOT NULL DEFAULT 0,
  n_tool INTEGER NOT NULL DEFAULT 0, n_tool_err INTEGER NOT NULL DEFAULT 0,
  tok_in INTEGER, tok_out INTEGER, tok_reason INTEGER, tok_cache_read INTEGER, tok_cache_write INTEGER,
  cost_usd REAL, n_compact INTEGER NOT NULL DEFAULT 0, n_abort INTEGER NOT NULL DEFAULT 0,
  bytes INTEGER, src_file TEXT, PRIMARY KEY(harness, id));
CREATE TABLE prompt(harness TEXT NOT NULL, session_id TEXT, ts INTEGER NOT NULL, dir TEXT, kind TEXT NOT NULL,
  text TEXT NOT NULL, chars INTEGER NOT NULL, src TEXT NOT NULL);
CREATE TABLE tool_call(harness TEXT NOT NULL, session_id TEXT NOT NULL, ts INTEGER NOT NULL, dur_ms INTEGER,
  tool TEXT NOT NULL, ok INTEGER, arg TEXT, err TEXT);
CREATE TABLE response(harness TEXT NOT NULL, session_id TEXT NOT NULL, ts INTEGER NOT NULL, dur_ms INTEGER,
  model TEXT, provider TEXT, effort TEXT, tok_in INTEGER, tok_out INTEGER, tok_reason INTEGER,
  tok_cache_read INTEGER, tok_cache_write INTEGER, cost_usd REAL, stop TEXT);
"""


def ro(path=SRC):
    return sqlite3.connect(pathlib.Path(path).as_uri() + "?mode=ro", uri=True)


def ranges(table, step, cap=None):
    c = ro()
    lo, hi = c.execute(f"select min(rowid), max(rowid) from {table}").fetchone()
    c.close()
    if lo is None:
        return []
    if cap:
        hi = min(hi, cap)
    return [(a, min(a + step - 1, hi)) for a in range(lo, hi + 1, step)]


def scan_messages(rng):
    c = ro()
    out = []
    q = ("select id, session_id, time_created, length(cast(data as blob)), data "  # length in bytes
         "from message where rowid between ? and ?")
    for mid, sid, tc, nbytes, data in c.execute(q, rng):
        try:
            d = json.loads(data)
        except Exception:
            continue
        m = d.get("model") if isinstance(d.get("model"), dict) else {}
        tok = d.get("tokens") if isinstance(d.get("tokens"), dict) else {}
        cache = tok.get("cache") if isinstance(tok.get("cache"), dict) else {}
        t = d.get("time") if isinstance(d.get("time"), dict) else {}
        err = d.get("error") if isinstance(d.get("error"), dict) else {}
        errdata = err.get("data") if isinstance(err.get("data"), dict) else {}
        out.append((
            mid, sid, t.get("created") or tc, d.get("role"), d.get("agent") or d.get("mode"),
            d.get("modelID") or m.get("modelID"), d.get("providerID") or m.get("providerID"),
            d.get("variant") or m.get("variant"), d.get("cost"),
            tok.get("input"), tok.get("output"), tok.get("reasoning"), cache.get("read"), cache.get("write"),
            t.get("completed"), err.get("name"), (str(errdata.get("message") or "")[:200] or None),
            d.get("finish"), 1 if d.get("summary") is True else 0, nbytes,
        ))
    c.close()
    return out


USER = frozenset()
ARG_KEYS = ("command", "filePath", "file_path", "path", "pattern", "url", "query", "q", "name", "code")


def init_parts():
    global USER
    c = ro(OUT)
    USER = frozenset(r[0] for r in c.execute("select id from oc_message where role='user'"))
    c.close()


def tool_arg(inp):
    if not isinstance(inp, dict) or not inp:
        return None
    if "subagent_type" in inp or ("category" in inp and "prompt" in inp):
        return f'{inp.get("subagent_type") or inp.get("category")}: {inp.get("description") or ""}'[:300]
    for k in ARG_KEYS:
        v = inp.get(k)
        if isinstance(v, str) and v:
            return v[:300]
    return json.dumps(inp, ensure_ascii=False)[:300]


def scan_parts(rng):
    c = ro()
    tools, texts, n, b = [], [], Counter(), Counter()
    q = ("select id, message_id, session_id, time_created, length(cast(data as blob)), data "
         "from part where rowid between ? and ?")
    for pid, mid, sid, tc, nbytes, data in c.execute(q, rng):
        try:
            d = json.loads(data)
        except Exception:
            d = {}
        t = d.get("type") or "?"
        if t == "file":
            t = "file:" + str(d.get("mime") or "?").split("/")[0]
        if mid in USER:
            t += ":user"
        n[(sid, t)] += 1
        b[(sid, t)] += nbytes
        if t.startswith("tool"):
            st = d.get("state") if isinstance(d.get("state"), dict) else {}
            tm = st.get("time") if isinstance(st.get("time"), dict) else {}
            md = st.get("metadata") if isinstance(st.get("metadata"), dict) else {}
            start, end = tm.get("start") or tc, tm.get("end")
            ex, out = md.get("exit"), st.get("output")
            tools.append((
                sid, mid, start, (end - start) if isinstance(end, (int, float)) else None, d.get("tool"),
                st.get("status"), tool_arg(st.get("input")), (str(st["error"])[:200] if st.get("error") else None),
                ex if isinstance(ex, int) else None, len(out) if isinstance(out, str) else None,
                md.get("sessionId") or md.get("sessionID"), nbytes,
            ))
        elif t == "text:user":
            tx = d.get("text") or ""
            texts.append((pid, mid, sid, tc, 1 if d.get("synthetic") else 0, tx[:20000], len(tx)))
    c.close()
    return tools, texts, [(s, t, k, b[(s, t)]) for (s, t), k in n.items()]


def remove_out():
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            os.remove(OUT + suffix)
        except FileNotFoundError:
            pass


def scan(cap=None):
    remove_out()
    out = sqlite3.connect(OUT)
    out.executescript("pragma journal_mode=off; pragma synchronous=off;" + STAGING)
    c = ro()
    have = {r[1] for r in c.execute("pragma table_info(session)")}  # older opencode has fewer session columns
    cols = ("id, parent_id, directory, title, version, time_created, time_updated, time_compacting, agent, model, "
            "cost, tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, tokens_cache_write, "
            "summary_additions, summary_deletions, summary_files").split(", ")
    out.executemany(f"insert into oc_session values ({','.join('?' * 19)})",
                    c.execute(f"select {', '.join(k if k in have else 'null' for k in cols)} from session"))
    c.close()
    out.commit()
    t0 = time.time()
    with Pool(WORKERS) as pool:
        for rows in pool.imap_unordered(scan_messages, ranges("message", 5000)):
            out.executemany(f"insert into oc_message values ({','.join('?' * 20)})", rows)
    out.commit()
    print(f"messages {out.execute('select count(*) from oc_message').fetchone()[0]} in {time.time() - t0:.0f}s", flush=True)
    t0 = time.time()
    rs = ranges("part", 2000, cap)
    done_bytes = 0
    with Pool(WORKERS, initializer=init_parts) as pool:
        for i, (tools, texts, stats) in enumerate(pool.imap_unordered(scan_parts, rs), 1):
            out.executemany(f"insert into oc_tool values ({','.join('?' * 12)})", tools)
            out.executemany(f"insert into oc_user_text values ({','.join('?' * 7)})", texts)
            out.executemany("insert into oc_part_stat values (?,?,?,?)", stats)
            done_bytes += sum(s[3] for s in stats)
            if i % 100 == 0 or i == len(rs):
                out.commit()
                el = time.time() - t0
                print(f"parts chunk {i}/{len(rs)}  {done_bytes / 1e9:.1f} GB  {el:.0f}s  "
                      f"eta {el / i * (len(rs) - i):.0f}s", flush=True)
    out.commit()
    out.close()


# User-role messages the human did not write (oh-my-openagent / guardian / team-mode hooks).
INJECT = re.compile(
    r"^(<system-reminder>|\[SYSTEM DIRECTIVE|\[BACKGROUND TASK|\[ALL BACKGROUND|You have \d+ new team messages|"
    r"Resume the sealed task set|Use the guardian_\w+ native tool|task-report validation failed|"
    r"\[restore checkpointed session|Continue if you have next steps|\[Directory Context:)")
# Root-session prompts written by a program or expanded from a command template.
TEMPLATE = (("## 1.0 SYSTEM DIRECTIVE", "command", "/conductor"), ("## **NO EXCUSES.", "command", "/no-excuses"),
            ("You are a memory extractor", "agent", None))
MODE = re.compile(r"^(\[[a-z-]+-mode\]|<[a-z-]+-mode>)")  # keyword-detector block prepended to typed text
SEP = "\n\n---\n\n"


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40]


def classify(text, child, h1_counts):
    """Return (kind, text) for one user-role message."""
    t = text.strip()
    if not t or INJECT.match(t):  # an empty user message is a programmatic or attachment-only turn
        return "injected", t
    if child:  # written by the parent agent (task prompts carry the OMO marker and often the synthetic flag)
        return "agent", t
    if "OMO_INTERNAL_INITIATOR" in t:  # plugin-initiated turn in a root session
        return "injected", t
    if MODE.match(t):
        i = t.find(SEP)
        if i < 0:
            return "injected", t
        t = t[i + len(SEP):].strip()
    for prefix, kind, name in TEMPLATE:
        if t.startswith(prefix):
            return kind, name or t
    if t.startswith("<auto-slash-command>"):
        m = re.search(r"^# /(\S+) Command", t, re.M)
        a = re.search(r"^\*\*User Arguments\*\*: ?(.*)$", t, re.M)
        return "command", f"/{m.group(1) if m else 'unknown'} {a.group(1) if a else ''}".strip()
    if t.startswith(("<command-instruction>", "<skill-instruction>")):
        body = t.split(">", 1)[1].strip()
        h = re.search(r"^#+ +(.+)$", body, re.M)
        title = h.group(1) if h else body.split("\n", 1)[0]
        name = title.split()[0][1:] if title.startswith("/") else slug(title)
        a = re.search(r"<user-request>\s*(.*?)\s*</user-request>", t, re.S)
        return "command", f"/{name} {a.group(1) if a else ''}".strip()
    if re.match(r"^/[a-z][\w:-]*(\s|$)", t):
        return "command", t
    if t.startswith("# ") and (len(t) > 3000 or (len(t) > 300 and h1_counts[t.split("\n", 1)[0]] >= 3)):
        title = t.split("\n", 1)[0][2:].strip()
        return "command", "/" + (title.split()[0][1:] if title.startswith("/") else slug(title))
    return "typed", t


def derive():
    db = sqlite3.connect(OUT)
    db.executescript("pragma journal_mode=off; pragma synchronous=off;"
                     "drop table if exists session; drop table if exists prompt;"
                     "drop table if exists tool_call; drop table if exists response;" + UNIFIED)
    sess = {r[0]: r for r in db.execute(
        "select id, parent_id, directory, title, version, time_created, agent from oc_session")}

    def root(i):
        seen = set()
        while sess[i][1] in sess and i not in seen:
            seen.add(i)
            i = sess[i][1]
        return i

    # prompts: one per user message that carries text
    parts = {}
    for mid, syn, text in db.execute("select message_id, synthetic, text from oc_user_text order by message_id, part_id"):
        parts.setdefault(mid, []).append((syn, text))
    h1 = Counter(t.split("\n", 1)[0] for ps in parts.values() for s, t in ps if not s and t.startswith("# "))
    # Forked sessions copy earlier messages and parts with their original timestamps: every record is
    # kept once, in the session created first.
    rows, n_user, seen = [], Counter(), set()
    q = ("select m.id, m.session_id, m.ts from oc_message m join oc_session s on s.id=m.session_id "
         "where m.role='user' order by s.time_created, m.ts")
    for mid, sid, ts in db.execute(q):
        if mid not in parts:
            continue
        child = sess[sid][1] is not None
        human = [t for s, t in parts[mid] if child or not s]
        if human:
            kind, text = classify("\n".join(human), child, h1)
        else:
            kind, text = "injected", parts[mid][0][1].strip()
        if (ts, text) in seen:
            continue
        seen.add((ts, text))
        if kind != "injected":
            n_user[sid] += 1
        rows.append((H, sid, ts, sess[sid][2], kind, text, len(text), "transcript"))
    db.executemany("insert into prompt values (?,?,?,?,?,?,?,?)", rows)

    db.execute("""insert into tool_call select ?, session_id, ts, dur_ms, coalesce(tool,'?'),
        case when status in ('pending','running') then null
             when status='error' or coalesce(exit_code,0)!=0 then 0 else 1 end,
        arg, coalesce(err, case when coalesce(exit_code,0)!=0 then 'exit '||exit_code end)
        from (select t.*, row_number() over (partition by t.ts, t.tool, t.dur_ms, t.arg order by s.time_created) rn
              from oc_tool t join oc_session s on s.id=t.session_id) where rn=1""", (H,))
    db.executescript("""drop table if exists temp.resp;
        create temp table resp as select * from (
          select m.*, row_number() over (partition by m.ts, m.t_done, m.tok_out, m.tok_cr, m.model
                                         order by s.time_created) rn
          from oc_message m join oc_session s on s.id=m.session_id where m.role='assistant') where rn=1;""")
    db.execute("""insert into response select ?, session_id, ts, t_done-ts, model, provider, variant,
        tok_in, tok_out, tok_reason, tok_cr, tok_cw, cost, coalesce(err, finish) from resp""", (H,))

    # per-session aggregates
    agg = {}
    q = ("select session_id, model, provider, variant, agent, coalesce(t_done, ts), tok_in, tok_out, tok_reason, "
         "tok_cr, tok_cw, cost, err from resp")
    for sid, model, prov, var, agent, t, ti, to, tr, cr, cw, cost, err in db.execute(q):
        a = agg.setdefault(sid, {"m": Counter(), "v": Counter(), "a": Counter(), "end": 0, "n": 0,
                                 "tok": [0, 0, 0, 0, 0], "cost": 0.0, "abort": 0})
        a["m"][(model, prov)] += 1
        a["v"][var] += 1
        a["a"][agent] += 1
        a["end"] = max(a["end"], t or 0)
        a["n"] += 1
        for i, x in enumerate((ti, to, tr, cr, cw)):
            a["tok"][i] += x or 0
        a["cost"] += cost or 0
        a["abort"] += err == "MessageAbortedError"
    tools = {r[0]: r[1:] for r in db.execute(
        "select session_id, count(*), sum(ok=0), max(ts+coalesce(dur_ms,0)) from tool_call group by 1")}
    stat = {}
    for sid, typ, n, b in db.execute("select session_id, type, sum(n), sum(bytes) from oc_part_stat group by 1,2"):
        s = stat.setdefault(sid, [0, 0])
        s[0] += b
        s[1] += n if typ == "compaction:user" else 0
    mbytes = dict(db.execute("select session_id, sum(bytes) from oc_message group by 1"))
    out = []
    for sid, (_, parent, directory, title, version, created, agent) in sess.items():
        a, tl, st = agg.get(sid), tools.get(sid, (0, 0, 0)), stat.get(sid, [0, 0])
        (model, prov), var = (a["m"].most_common(1)[0][0], a["v"].most_common(1)[0][0]) if a else ((None, None), None)
        origin = "subagent" if parent else ("typed" if n_user[sid] else ("dispatched" if a else "unknown"))
        out.append((
            H, sid, parent, root(sid), origin, directory, title,
            agent or (a["a"].most_common(1)[0][0] if a else None), model, prov, var, None, version,
            created, max(created, a["end"] if a else 0, tl[2] or 0),
            n_user[sid], a["n"] if a else 0, tl[0], tl[1] or 0,
            *(a["tok"] if a else [None] * 5), a["cost"] if a else None, st[1], a["abort"] if a else 0,
            st[0] + (mbytes.get(sid) or 0), None,
        ))
    db.executemany(f"insert into session values ({','.join('?' * 29)})", out)
    db.commit()
    count = lambda sql, *a: db.execute(sql, a).fetchone()[0]
    print("opencode: " + "  ".join(f"{t} {count(f'select count(*) from {t}')}"
                                   for t in ("session", "prompt", "tool_call", "response")))
    n_year = count("select count(*) from session where t_start>=? and t_start<?", common.Y0, common.Y1)
    print(f"  in {common.YEAR}: {n_year} sessions started")
    db.close()
    print(f"  wrote {OUT}")


def main(args):
    cmd = args[0] if args else ""
    if cmd not in ("", "scan", "derive"):
        sys.exit(__doc__)
    if not os.path.isfile(SRC):
        remove_out()
        print(f"opencode: skipped, no database at {SRC}")
        return 0
    if cmd != "derive":
        scan(int(args[1]) if len(args) > 1 else None)
    elif not os.path.isfile(OUT):
        sys.exit("ingest_opencode.py derive: nothing to derive from, run scan first")
    if cmd != "scan":
        derive()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
