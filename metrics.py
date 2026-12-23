#!/usr/bin/env python3
"""out/data.sqlite -> out/metrics.json: every number the deck shows, for one calendar year in local time.

    python3 metrics.py

Every section survives missing data (a harness you never used, no git, no price list): it writes zeros or
null and the deck leaves out the cards it cannot fill. If out/labels.json exists, labels() adds the two
sections that need a model's judgement.
"""
import bisect
import hashlib
import json
import os
import re
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from common import OUT, Y0, Y1, YEAR

DATA = os.path.join(OUT, "data.sqlite")
MONTHS = [f"{YEAR}-{m:02d}" for m in range(1, 13)]
HARNESSES = ["claude-code", "opencode", "codex", "omp"]
MQ = "strftime('%Y-%m', ts/1000, 'unixepoch', 'localtime')"
DAY = "date(ts/1000, 'unixepoch', 'localtime')"
TOK = ("coalesce(tok_in,0)+coalesce(tok_out,0)+coalesce(tok_reason,0)+coalesce(tok_cache_read,0)"
       "+coalesce(tok_cache_write,0)")


def q(sql, *a):
    return db.execute(sql, a).fetchall()


def local(ts):
    return datetime.fromtimestamp(ts / 1000)


def mon(ts):
    return local(ts).strftime("%Y-%m")


def series(rows, key=None):
    """rows of (month, value) or (key, month, value) -> 12-slot lists."""
    if key is None:
        d = dict(rows)
        return [d.get(m, 0) or 0 for m in MONTHS]
    out = defaultdict(lambda: [0] * 12)
    for k, m, v in rows:
        if m in MONTHS:
            out[k][MONTHS.index(m)] = v or 0
    return dict(out)


FAMILIES = [("Claude", r"claude"), ("GPT", r"^gpt|codex"), ("Kimi", r"kimi|^k\d"), ("GLM", r"glm"),
            ("MiniMax", r"minimax"), ("Gemini", r"gemini")]


def family(model):
    for name, pat in FAMILIES:
        if re.search(pat, model or "", re.I):
            return name
    return "Other"


TOOL_CATS = [  # first match wins; tool names are lowercased first
    ("plan", r"^task(create|update|list|get)$"),  # Claude Code's to-do tools, which the delegate rule would claim
    ("delegate", r"^(task|agent|call_omo_agent|background_|sendmessage|subagenthandback|team_)|spawn_agent|"
                 r"collaboration__|multi_agent|wait_agent|^wait$|^yield$|vibe_|^advise$"),
    ("shell", r"^(bash|exec|exec_command|shell|shell_command|local_shell|write_stdin|eval|\._bash|/_bash)$|"
              r"ctx_(batch_)?execute"),
    ("edit", r"^(edit|write|apply_patch|multiedit|patch|notebookedit)$"),
    ("read", r"^(read|view_image|look_at|session_read)$|get_code_snippet|get_file_contents"),
    ("search", r"^(grep|glob|find|list|ls|toolsearch|session_search)$|search|codegraph|trace_path|list_projects"),
    ("plan", r"todo|update_plan|^goal$|guardian|checkpoint"),
    ("web", r"web|context7|github_|fetch|grep_app|playwright|browser|chrome"),
    ("lsp", r"^lsp"),
    ("ask", r"^(question|ask|askuserquestion)$"),
    ("skill", r"skill"),
]


def tool_cat(tool):
    t = (tool or "").lower()
    for name, pat in TOOL_CATS:
        if re.search(pat, t):
            return name
    return "other"


def prep():
    """Slice every table to the year, then build the four working tables the sections share."""
    db.executescript(f"""
        create temp view prompt as select * from main.prompt where ts>={Y0} and ts<{Y1};
        create temp view tool_call as select * from main.tool_call where ts>={Y0} and ts<{Y1};
        create temp view response as select * from main.response where ts>={Y0} and ts<{Y1};
        create temp view commit_ as select * from main.commit_ where ts>={Y0} and ts<{Y1};
        create temp view session as select * from main.session where t_start<{Y1};
        -- hp: the prompts a person typed. sp: the ones that still have a transcript, by top-level session.
        -- ev: every tool call and model reply, tagged with its top-level session. sess: sessions begun this year.
        create temp table hp as
          select p.harness, p.session_id, p.ts, coalesce(d.project,'(none)') project, p.kind, p.text, p.chars
          from prompt p left join dirmap d on d.dir=p.dir
          where p.canon=1 and p.kind in ('typed','command');
        create temp table sp as
          select p.harness, p.session_id root_id, p.ts, p.chars
          from prompt p join session s on s.harness=p.harness and s.id=p.session_id
          where p.src='transcript' and p.kind in ('typed','command') and s.parent_id is null;
        create temp table ev as
          select t.harness, s.root_id, t.ts, (s.parent_id is not null) sub, 1 is_tool
            from tool_call t join session s on s.harness=t.harness and s.id=t.session_id
          union all
          select r.harness, s.root_id, r.ts, (s.parent_id is not null), 0
            from response r join session s on s.harness=r.harness and s.id=r.session_id
            where r.purpose is null;
        create index temp.ev_root on ev(harness, root_id, ts);
        create temp table sess as
          select s.*, coalesce(d.project,'(none)') project, d.repo
          from session s left join dirmap d on d.dir=s.dir where s.t_start>={Y0};
    """)


def last_day():
    """The last day the year covers so far: 31 December once it is over, otherwise today, or yesterday while
    nothing has happened yet today (so a morning run does not end a streak)."""
    today, year_end = date.today(), date(YEAR, 12, 31)
    if today > year_end:
        return year_end
    latest = q("select max(ts) from (select max(ts) ts from hp union all select max(ts) from ev)")[0][0]
    return today if local(latest).date() == today else today - timedelta(days=1)


def headline(M, end):
    H = M["headline"] = {}
    H["human_prompts"] = q("select count(*) from hp")[0][0]
    H["sub_sessions"] = q("select count(*) from sess where parent_id is not null")[0][0]
    H["tool_calls"] = q("select count(*) from tool_call")[0][0]
    H["as_of"] = end.isoformat()


def eras(M):
    E = M["eras"] = {}
    E["prompts"] = series(q(f"select harness, {MQ}, count(*) from hp group by 1,2"), key=True)
    models = q(f"select model, sum({TOK}) from response where model is not null group by 1 order by 2 desc")
    E["models"] = [{"model": m, "family": family(m), "tokens": t or 0} for m, t in models[:5]]
    E["n_models"] = len(models)


def leverage(M):
    L = M["leverage"] = {}
    L["linked_prompts"] = series(q(f"select {MQ}, count(*) from sp group by 1"))
    L["linked_by_harness"] = dict(q("select harness, count(*) from sp group by 1"))
    L["tool_calls"] = series(q(f"select {MQ}, sum(is_tool) from ev group by 1"))
    L["sub_tool_calls"] = series(q(f"select {MQ}, sum(is_tool) from ev where sub=1 group by 1"))

    # a run: what the agents did between one typed prompt and the next, in the same top-level session
    roots = {}
    for h, r, ts in q("select harness, root_id, ts from sp order by ts"):
        roots.setdefault((h, r), {"p": [], "t": [], "a": []})["p"].append(ts)
    for h, r, ts, is_tool in db.execute("select harness, root_id, ts, is_tool from ev order by ts"):
        d = roots.get((h, r))
        if d is not None:
            d["a"].append(ts)
            if is_tool:
                d["t"].append(ts)
    runs = []
    for (h, r), d in roots.items():
        P, A, T = d["p"], d["a"], d["t"]
        for i, p in enumerate(P):
            end = P[i + 1] if i + 1 < len(P) else float("inf")
            lo, hi = bisect.bisect_left(A, p), bisect.bisect_left(A, end)
            nt = bisect.bisect_left(T, end) - bisect.bisect_left(T, p)
            active, prev = 0, p
            for x in A[lo:hi]:
                if x - prev <= 600000:  # gaps over ten minutes are waiting, not working
                    active += x - prev
                prev = x
            runs.append((h, r, p, nt, active))
    by_m = defaultdict(list)
    for h, r, p, nt, active in runs:
        by_m[mon(p)].append(nt)
    L["runs"] = {"mean_tools": [round(statistics.fmean(by_m[m]), 1) if by_m.get(m) else None for m in MONTHS]}

    def describe(run):
        h, r, p, nt, active = run
        P = roots[(h, r)]["p"]
        nxt = P[P.index(p) + 1] if P.index(p) + 1 < len(P) else None
        text, chars = (q("select text, chars from prompt where harness=? and session_id=? and ts=? "
                         "and kind in ('typed','command') limit 1", h, r, p) or [("", 0)])[0]
        subs = q("select count(*) from session where harness=? and root_id=? and parent_id is not null and t_start>=? "
                 "and t_start<?", h, r, p, nxt or p + 10 * 86400000)[0][0]
        return {"harness": h, "date": local(p).strftime("%Y-%m-%d %H:%M"), "tools": nt,
                "active_min": round(active / 60000), "prompt": " ".join(text.split())[:90], "prompt_chars": chars,
                "gap_min": round((nxt - p) / 60000) if nxt else None, "subagents": subs}

    M["super"]["longest_run"] = describe(max(runs, key=lambda x: x[4])) if runs else None
    M["super"]["most_tools_run"] = describe(max(runs, key=lambda x: x[3])) if runs else None

    # how many sessions were working at once, and whether you were around, in five-minute buckets
    buckets = defaultdict(set)
    tool_b = Counter()
    for h, r, ts in db.execute("select harness, root_id, ts from ev where is_tool=1"):
        b = ts // 300000
        buckets[b].add((h, r))
        tool_b[b] += 1
    human_all = {ts // 300000 for (ts,) in q("select ts from sp")} | {ts // 300000 for (ts,) in q("select ts from hp")}
    cm = defaultdict(list)
    for b, s in buckets.items():
        cm[mon(b * 300000)].append(len(s))
    L["concurrency"] = {"share_2": [sum(x >= 2 for x in cm[m]) / len(cm[m]) if cm.get(m) else None for m in MONTHS]}
    att, tot = Counter(), Counter()
    for b, n in tool_b.items():
        m = mon(b * 300000)
        tot[m] += n
        if any((b + k) in human_all for k in range(-3, 4)):  # a prompt within fifteen minutes either side
            att[m] += n
    L["unattended_share"] = [1 - att[m] / tot[m] if tot.get(m) else None for m in MONTHS]
    peak = max(buckets, key=lambda b: len(buckets[b])) if buckets else None
    M["super"]["peak_concurrency"] = peak and {"n": len(buckets[peak]),
                                               "date": local(peak * 300000).strftime("%Y-%m-%d %H:%M")}

    L["agents"] = [dict(zip(("harness", "agent", "sessions"), r)) for r in q(
        "select harness, agent, count(*) from sess where parent_id is not null and agent is not null "
        "and harness in ('opencode','codex','claude-code') group by 1,2 order by 3 desc limit 5")]
    fan = q("select harness, root_id, count(*)-1 n from sess group by 1,2 order by n desc limit 1")
    M["super"]["biggest_fanout"] = {"harness": fan[0][0], "subagents": fan[0][2]} if fan else None


def rhythm(M, end):
    R = M["rhythm"] = {}
    days, hours, weekend = Counter(), [0] * 24, 0
    first, last = {}, {}
    for (ts,) in q("select ts from hp"):
        d = local(ts)
        k = d.strftime("%Y-%m-%d")
        days[k] += 1
        hours[d.hour] += 1
        weekend += d.weekday() >= 5
        h = d.hour + d.minute / 60
        if d.hour >= 5:
            first[k] = min(first.get(k, 24), h)
            last[k] = max(last.get(k, 0), h)
        else:  # still up from the night before: the previous day's last prompt, not this day's first
            k = (d.date() - timedelta(days=1)).isoformat()
            last[k] = max(last.get(k, 0), h + 24)
    R["human_hours"] = hours
    R["daily"] = sorted(days.items())
    tool_days = q(f"select {DAY}, sum(is_tool) n from ev group by 1 order by n desc limit 1")
    cur, streak, best, last_off = date(YEAR, 1, 1), 0, (0, ""), None
    while cur <= end:
        k = cur.isoformat()
        if days.get(k):
            streak += 1
            best = max(best, (streak, k))
        else:
            streak, last_off = 0, k
        cur += timedelta(days=1)
    total = sum(days.values())
    R["stats"] = {
        "active_days": len(days), "days_elapsed": (end - date(YEAR, 1, 1)).days + 1,
        "longest_streak": best[0], "streak_now": streak, "last_off": last_off,
        "busiest_day": max(days.items(), key=lambda x: x[1]), "median_per_active_day": statistics.median(days.values()),
        "late_night_share": sum(hours[0:5]) / total, "weekend_share": weekend / total,
        "busiest_tool_day": tool_days[0] if tool_days and tool_days[0][1] else None,
        # hours of the day as decimals; a last prompt after midnight reads as 24 and over
        "median_first": statistics.median(first.values()) if first else None,
        "median_last": statistics.median(last.values()) if last else None,
    }


APPROVE = re.compile(r"^(sure|ok(ay)?|yes|yep|yeah|go|go ahead|continue|cont|do it|proceed|approve[d]?|next|merge|lgtm|"
                     r"right|great|good|nice|please do|k|y|1|2|3|done|go on|carry on|keep going|so\?|and\?|what'?s next)"
                     r"\b[\s\S]{0,24}$", re.I)


def prompting(M):
    P = M["prompting"] = {}
    rows = q("select kind, text, chars from hp")
    typed = [r for r in rows if r[0] == "typed"]
    measured = typed or rows
    P["overall"] = {"median_chars": statistics.median(r[2] for r in measured),
                    "approve_share": sum(bool(APPROVE.match(r[1].strip())) for r in measured) / len(measured)}
    # the same short prompt, typed again and again
    norm = Counter(re.sub(r"[^\w' ]+", "", r[1].lower()).strip() for r in typed if r[2] <= 60)
    P["top_prompts"] = [(k, n) for k, n in norm.most_common(24) if k][:8]
    M["super"]["top_prompt"] = P["top_prompts"][0] if P["top_prompts"] else None


def friction(M):
    F = M["friction"] = {}
    cat = defaultdict(lambda: [0, 0])
    for tool, n, e in q("select tool, count(*), sum(ok=0) from tool_call where ok is not null group by 1"):
        c = cat[tool_cat(tool)]
        c[0] += n
        c[1] += e or 0
    F["by_category"] = sorted(({"category": c, "calls": n, "errors": e} for c, (n, e) in cat.items()),
                              key=lambda x: -x["calls"])
    F["total"] = {"calls": sum(v[0] for v in cat.values()), "errors": sum(v[1] for v in cat.values())}


def spend(M):
    """Tokens are counted as recorded. Dollars are list price (build.py price), null where no price is known."""
    S = M["spend"] = {}
    parts = [x or 0 for x in q("select sum(coalesce(tok_in,0)), sum(coalesce(tok_out,0)+coalesce(tok_reason,0)), "
                               "sum(coalesce(tok_cache_read,0)), sum(coalesce(tok_cache_write,0)) from response")[0]]
    S["total_tokens"] = sum(parts)
    S["cache_read_share"] = parts[2] / sum(parts) if sum(parts) else None
    # how much of the year a price is known for: the deck only quotes dollars when that is most of it
    S["priced_share"] = (q(f"select sum({TOK}) from response where list_usd is not null")[0][0] or 0) / max(sum(parts), 1)
    S["usd_month"] = series(q(f"select {MQ}, sum(list_usd) from response group by 1"))
    S["total_usd"] = sum(S["usd_month"])
    day = q(f"select {DAY}, sum(list_usd) u from response where list_usd is not null group by 1 order by u desc limit 1")
    M["super"]["priciest_day"] = {"date": day[0][0], "usd": round(day[0][1])} if day and round(day[0][1]) else None


GITCOMMIT = re.compile(r"\bgit\b[^|;&\n]*\bcommit\b")
# Some harnesses commit through a helper rather than a shell command: omp's eval `commit`, and a worktree
# guardian plugin for opencode.
COMMIT_TOOL = re.compile(r"^(eval:.*\bcommit|guardian_done:)", re.I)


def outcome(M):
    """Your commits (author matches a git identity configured on this machine), and whether an agent was there."""
    O = M["outcome"] = {}
    me = {(k, v.lower()) for k, v in q("select kind, value from me")}
    repo_tools, repo_commit_calls = defaultdict(list), defaultdict(list)
    for repo, ts, tool, arg in db.execute(
            "select d.repo, t.ts, t.tool, t.arg from main.tool_call t join main.session s on s.harness=t.harness "
            "and s.id=t.session_id join dirmap d on d.dir=s.dir "
            f"where d.repo is not null and t.ts>={Y0 - 600000} and t.ts<{Y1 + 600000}"):
        repo_tools[repo].append(ts)
        if (arg and GITCOMMIT.search(arg)) or COMMIT_TOOL.match(f"{tool}:{arg or ''}"):
            repo_commit_calls[repo].append(ts)
    for v in list(repo_tools.values()) + list(repo_commit_calls.values()):
        v.sort()

    def near(xs, lo, hi):
        i = bisect.bisect_left(xs, lo)
        return i < len(xs) and xs[i] <= hi

    seen = {}  # one entry per commit, however many clones hold it: (month, was an agent there)
    for repo, sha, ts, author, email in q("select repo, hash, ts, author, email from commit_"):
        if ("email", (email or "").lower()) not in me and ("name", (author or "").lower()) not in me:
            continue
        # an agent ran `git commit` just before it, or was at work in that repository within ten minutes
        there = (near(repo_commit_calls[repo], ts - 600000, ts + 5000)
                 or near(repo_tools[repo], ts - 600000, ts + 600000))
        seen[sha] = (MONTHS.index(mon(ts)), there or seen.get(sha, (0, False))[1])
    n_m, with_agent = [0] * 12, [0] * 12
    for i, there in seen.values():
        n_m[i] += 1
        with_agent[i] += there
    O["commits"] = n_m
    O["with_agent"] = with_agent
    O["total"] = sum(n_m)
    prompts = [sum(v[i] for v in M["eras"]["prompts"].values()) for i in range(12)]
    O["commits_per_100_prompts"] = [round(100 * n_m[i] / prompts[i], 1) if prompts[i] else None for i in range(12)]


def work(M):
    M["work"] = {"projects": [{"project": p, "prompts": n} for p, n in q(
        "select project, count(*) from hp where project != '(none)' group by 1 order by 2 desc limit 5")]}


def labels(M):
    """Optional: a model's judgement of what cannot be counted. With it the deck gains a work-mix card and a
    mood card. out/labels.json looks like

        {"thresholds": {"frustrated": 0.8, "approval": 0.8},
         "tasks": {"<harness>|<top-level session id>":
                     {"ts": <unix ms>, "harness": "...", "task": "bugfix", "n": <typed prompts in it>}},
         "flags": {"<harness>|<prompt ts>|<first 12 hex of md5(prompt text)>": {"frustrated": 0.1, "approval": 0.9}}}

    task is one of bugfix, ops, plan, investigate, feature, setup (anything else lands in "everything else");
    a flag counts when its score reaches the threshold.
    """
    L = json.load(open(os.path.join(OUT, "labels.json")))
    T = L["thresholds"]
    tasks = Counter()
    for u in L["tasks"].values():
        if mon(u["ts"]) in MONTHS:
            tasks[u["task"]] += u["n"]
    M["work"]["task_prompts"] = dict(tasks)
    hit, seen, hour = Counter(), Counter(), [[0, 0] for _ in range(24)]
    for h, ts, text in q("select harness, ts, text from hp where kind='typed'"):
        v = L["flags"].get(f"{h}|{ts}|{hashlib.md5(text.encode()).hexdigest()[:12]}")
        if not v:
            continue
        for f, th in T.items():
            seen[f] += 1
            hit[f] += v[f] >= th
        if "frustrated" in T:
            hour[local(ts).hour][0] += 1
            hour[local(ts).hour][1] += v["frustrated"] >= T["frustrated"]
    P = M["prompting"]
    P["flags_total"] = {f: hit[f] / seen[f] for f in T if seen[f]}
    P["frustrated_by_hour"] = [(b / a if a >= 100 else None) for a, b in hour]  # too few prompts says nothing


if __name__ == "__main__":
    if not os.path.exists(DATA):
        sys.exit(f"{DATA} is missing: run build.py first (or just run.py)")
    db = sqlite3.connect(DATA)
    prep()
    if not q("select count(*) from hp")[0][0]:
        sys.exit(f"No prompts found for {YEAR}. Try a year you used a coding agent in: python3 run.py --year YYYY")
    end = last_day()
    M = {"year": YEAR, "super": {}}
    headline(M, end)
    eras(M)
    M["harnesses"] = [h for h in HARNESSES if any(M["eras"]["prompts"].get(h, []))]
    leverage(M)
    rhythm(M, end)
    prompting(M)
    friction(M)
    spend(M)
    outcome(M)
    work(M)
    if os.path.exists(os.path.join(OUT, "labels.json")):
        labels(M)
    json.dump(M, open(os.path.join(OUT, "metrics.json"), "w"), indent=1, default=str)
    H, S = M["headline"], M["rhythm"]["stats"]
    print(f"{YEAR}: {H['human_prompts']:,} prompts on {S['active_days']} days, {H['tool_calls']:,} tool calls, "
          f"{M['outcome']['total']:,} commits, harnesses: {', '.join(M['harnesses'])}")
