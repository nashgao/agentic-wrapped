"""omp -> out/src_omp.sqlite

omp's transcripts are read through its own `archive` API rather than parsed from disk, so this one step runs
inside omp instead of from run.py. Start omp in this folder and run, in an eval cell:

    %load "ingest_omp.py"

Then run `python3 run.py` as usual; it picks the result up. This file is not a standalone script: it relies on the
kernel's top-level `await` and its `archive` global, so `python3 ingest_omp.py` will not work.

Model replies, tokens and cost come from each profile's stats.db, which is what `omp stats` shows. Bring those
up to date first, from a terminal:

    env -u OMP_PROFILE -u PI_PROFILE -u PI_CODING_AGENT_DIR omp stats --json >/dev/null
    for p in $(ls ~/.omp/profiles 2>/dev/null); do omp --profile $p stats --json >/dev/null; done

Prompts and tool calls come from `archive.messages(file)`. Sessions copied between files or profiles keep each
record once, in the oldest session.
"""
import asyncio
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime

sys.path.insert(0, os.getcwd())  # the eval kernel starts in the folder omp was started in
from common import HOME, OUT, ROOT  # noqa: E402

PROFILES = sorted(os.listdir(f"{HOME}/.omp/profiles")) if os.path.isdir(f"{HOME}/.omp/profiles") else []
ROOTS = {"default": f"{HOME}/.omp/agent/sessions", **{p: f"{HOME}/.omp/profiles/{p}/agent/sessions" for p in PROFILES}}
STATS_DB = {"default": f"{HOME}/.omp/stats.db", **{p: f"{HOME}/.omp/profiles/{p}/stats.db" for p in PROFILES}}
UNIFIED = open(os.path.join(ROOT, "ingest_opencode.py")).read().split('UNIFIED = """')[1].split('"""')[0]
ARG_KEYS = ("command", "path", "pattern", "query", "url", "title", "op", "file", "name")
DISPATCH = re.compile(r"^(Reply with exactly|reply (with|:)|You are working inside Orca|User: )", re.I)
INJECTED = re.compile(r"^(\[budget notice\]|The working directory changed from|<system-reminder>|<system-notice>)")


def ms(at):
    return int(datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp() * 1000)


def ids(root, path):
    """(id, parent_id, root_id, agent) for a transcript path under a sessions root."""
    rel = os.path.relpath(path, root).split(os.sep)
    if len(rel) == 2:
        u = rel[1][:-6].split("_", 1)[-1]
        return u, None, u, None
    u = rel[1].split("_", 1)[-1]
    parent = u if len(rel) == 3 else u + "/" + "/".join(rel[2:-1])
    return f"{u}/{'/'.join(rel[2:])[:-6]}", parent, u, rel[-1][:-6]


def arg_of(tool, a):
    if not isinstance(a, dict) or not a:
        return None
    if tool == "task" and isinstance(a.get("tasks"), list):
        return "; ".join(f"{t.get('agent') or 'task'}: {t.get('name') or ''}" for t in a["tasks"] if isinstance(t, dict))[:300]
    for k in ARG_KEYS:
        if isinstance(a.get(k), str) and a[k]:
            return a[k][:300]
    for k in ("input", "code", "content"):
        if isinstance(a.get(k), str) and a[k]:
            return a[k].split("\n", 1)[0][:300]
    return json.dumps(a, ensure_ascii=False)[:300]


meta, raw = {}, {}
gate = asyncio.Semaphore(8)


async def collect(profile, root, path):
    async with gate:
        records, until = [], None
        while True:  # `messages` returns the newest 10,000 records: page backwards through long transcripts
            kw = dict(kinds=["user", "call", "result"], limit=10000, silent=True)
            if until:
                kw["until"] = until
            page = await archive.messages(path, **kw)  # noqa: F821  (kernel global)
            records = page + records
            if len(page) < 10000:
                break
            until = page[0]["at"]
        sid, parent, root_id, agent = ids(root, path)
        m = {"profile": profile, "path": path, "parent": parent, "root": root_id, "agent": agent,
             "bytes": os.path.getsize(path), "title": None, "project": None,
             "started": os.path.relpath(path, root).split(os.sep)[1][:24]}
        if parent is None:
            s = await archive.session(path, limit=1, silent=True)  # noqa: F821
            m.update(title=s.get("title"), project=s.get("project"))
        users, tools, calls = [], [], {}
        for r in records:
            if r["kind"] == "user":
                users.append((ms(r["at"]), r["text"] or ""))
            elif r["kind"] == "call":
                calls[r["callId"]] = (ms(r["at"]), r["tool"], arg_of(r["tool"], r["args"]))
            elif r["callId"] in calls:
                ts, tool, a = calls.pop(r["callId"])
                err = bool(r["isError"])
                tools.append((ts, ms(r["at"]) - ts, tool, 0 if err else 1, a, (r["text"] or "")[:200] if err else None, r["callId"]))
        tools += [(ts, None, tool, None, a, None, cid) for cid, (ts, tool, a) in calls.items()]
        meta[sid], raw[sid] = m, (users, tools)


files = [(p, root, os.path.join(d, f)) for p, root in ROOTS.items() for d, _, fs in os.walk(root) for f in fs if f.endswith(".jsonl")]
await asyncio.gather(*(collect(*f) for f in files))  # noqa: F704  (top-level await in the eval kernel)

# every record once, in the session whose file was created first
order = sorted(meta, key=lambda s: (meta[s]["started"], s))
seen_u, seen_t, users, tools = set(), set(), {}, []
for sid in order:
    for ts, text in raw[sid][0]:
        if (ts, text) not in seen_u:
            seen_u.add((ts, text))
            users.setdefault(sid, []).append((ts, text))
    for row in raw[sid][1]:
        if (row[6], row[0]) not in seen_t:
            seen_t.add((row[6], row[0]))
            tools.append((sid, *row[:6]))

path2sid = {m["path"]: s for s, m in meta.items()}
resp, compactions, judged = [], Counter(), 0
for p, f in STATS_DB.items():
    if not os.path.exists(f):
        continue
    c = sqlite3.connect(f"file:{f}?mode=ro", uri=True)
    q = ("select session_file, entry_id, timestamp, duration, model, provider, stop_reason, input_tokens, output_tokens, "
         "cache_read_tokens, cache_write_tokens, cost_total, purpose, ttft, folder from messages")
    for r in c.execute(q):
        if r[12] == "judge_batch":  # bulk classification run from an eval cell: analysis, not an agent at work
            judged += 1
            continue
        resp.append((path2sid.get(r[0]) or ids(ROOTS[p], r[0])[0], p, *r[1:]))
    for sf, k in c.execute("select session_file, count(*) from snapcompact_compactions group by 1"):
        compactions[path2sid.get(sf)] += k
    c.close()


def started(sid):
    m = meta.get(sid) or meta.get(sid.split("/")[0])
    return (m["started"] if m else "9", sid)


resp.sort(key=lambda r: started(r[0]))
seen, responses, folder = set(), [], {}
for r in resp:
    if (r[2], r[3]) not in seen:
        seen.add((r[2], r[3]))
        responses.append(r)
        folder.setdefault(r[0], r[15])


def project(sid):
    base = sid.split("/")[0]
    return (meta.get(sid) or {}).get("project") or (meta.get(base) or {}).get("project") or folder.get(sid) or folder.get(base)


def classify(sid, i, text):
    m, t = meta[sid], text.strip()
    if (m["agent"] or "").startswith("__") or INJECTED.match(t):  # advisor feed, harness notices
        return "injected", t
    if m["parent"] is not None:  # task prompt, or a message from the parent agent
        return ("agent" if i == 0 or t.startswith(("[Wait interrupted by message]", "<irc ")) else "typed"), t
    if DISPATCH.match(t):
        return "agent", t
    if re.match(r"^/[a-z][\w:-]*(\s|$)", t):
        return "command", t
    if t.startswith("# ") and len(t) > 3000:
        return "command", "/" + re.sub(r"[^a-z0-9]+", "-", t.split("\n", 1)[0][2:].lower()).strip("-")[:40]
    return "typed", t


prompts, n_user, first_kind, agg = [], Counter(), {}, {}


def A(sid):
    return agg.setdefault(sid, {"t0": 1 << 62, "t1": 0, "m": Counter(), "n": 0, "tok": [0, 0, 0, 0], "cost": 0.0,
                                "abort": 0, "cmp": 0, "tool": 0, "terr": 0})


for sid, rows in users.items():
    rows.sort()
    a = A(sid)
    a["t0"], a["t1"] = min(a["t0"], rows[0][0]), max(a["t1"], rows[-1][0])
    for i, (ts, t) in enumerate(rows):
        kind, text = classify(sid, i, t)
        first_kind.setdefault(sid, kind)
        n_user[sid] += kind != "injected"
        prompts.append(("omp", sid, ts, project(sid), kind, text[:20000], len(text), "transcript"))
for sid, ts, dur, tool, ok, arg, err in tools:
    a = A(sid)
    a["t0"], a["t1"] = min(a["t0"], ts), max(a["t1"], ts + (dur or 0))
    a["tool"] += 1
    a["terr"] += ok == 0
for sid, p, eid, ts, dur, model, prov, stop, ti, to, cr, cw, cost, purpose, ttft, _ in responses:
    a = A(sid)
    a["t0"], a["t1"] = min(a["t0"], ts), max(a["t1"], ts + (dur or 0))
    if not purpose:
        a["m"][(model, prov)] += 1
        a["n"] += 1
    for i, x in enumerate((ti, to, cr, cw)):
        a["tok"][i] += x or 0
    a["cost"] += cost or 0
    a["abort"] += stop == "aborted"
    a["cmp"] += (purpose or "").startswith("compaction")
profile_of = {r[0]: r[1] for r in responses}
sessions = []
for sid, a in agg.items():
    m, base = meta.get(sid), sid.split("/")[0]
    parent = m["parent"] if m else (base if "/" in sid else None)
    origin = "subagent" if parent else (("dispatched" if first_kind[sid] == "agent" else "typed") if sid in users else "unknown")
    model, prov = a["m"].most_common(1)[0][0] if a["m"] else (None, None)
    sessions.append(("omp", sid, parent, base, origin, project(sid), m and m["title"], m and m["agent"], model, prov, None,
                     m["profile"] if m else profile_of.get(sid), None, a["t0"], max(a["t0"], a["t1"]), n_user[sid], a["n"],
                     a["tool"], a["terr"], a["tok"][0], a["tok"][1], None, a["tok"][2], a["tok"][3], a["cost"],
                     a["cmp"] + compactions[sid], a["abort"], m and m["bytes"], m and m["path"]))

out = os.path.join(OUT, "src_omp.sqlite")
if os.path.exists(out):
    os.remove(out)
db = sqlite3.connect(out)
db.executescript(UNIFIED + "alter table response add column purpose text; alter table response add column ttft_ms integer;")
db.executemany(f"insert into session values ({','.join('?' * 29)})", sessions)
db.executemany("insert into prompt values (?,?,?,?,?,?,?,?)", prompts)
db.executemany("insert into tool_call values ('omp',?,?,?,?,?,?,?)", tools)
db.executemany("insert into response values ('omp',?,?,?,?,?,NULL,?,?,NULL,?,?,?,?,?,?)",
               [(sid, ts, dur, model, prov, ti, to, cr, cw, cost, stop, purpose or None, ttft)
                for sid, p, eid, ts, dur, model, prov, stop, ti, to, cr, cw, cost, purpose, ttft, _ in responses])
db.commit()
print(out, {t: db.execute(f"select count(*) from {t}").fetchone()[0] for t in ("session", "prompt", "tool_call", "response")},
      "| judge calls left out:", judged)
db.close()
