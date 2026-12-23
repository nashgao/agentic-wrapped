#!/usr/bin/env python3
"""out/metrics.json -> out/wrapped.html: the year as a Wrapped-style deck, one fact per full-screen card.

    python3 wrapped.py            # the deck
    python3 wrapped.py --stills   # the deck, plus every card as a PNG for Instagram (out/instagram/)

Every figure is read from metrics.json. A card whose data is missing (a harness you never used, no git,
no price list) is left out rather than shown empty.
"""
import glob
import html
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

from common import HOME, NAMES, OUT, ROOT

if not os.path.exists(os.path.join(OUT, "metrics.json")):
    sys.exit(f"{OUT}/metrics.json is missing: run metrics.py first (or just run.py)")
M = json.load(open(os.path.join(OUT, "metrics.json")))
YEAR = M["year"]
H, E, L, R, P, F, S, O, W, SU = (M[k] for k in ("headline", "eras", "leverage", "rhythm", "prompting", "friction",
                                                "spend", "outcome", "work", "super"))
MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
MONTH = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
         "November", "December"]
HN = {h: NAMES.get(h, h) for h in M["harnesses"]}
esc = html.escape


def n(x):
    return f"{x:,.0f}"


def pc(x, d=0):
    return f"{x * 100:.{d}f}%"


def words(k):
    return ["No", "One", "Two", "Three", "Four", "Five", "Six"][k] if k < 7 else str(k)


def plural(k, word):
    return f"{n(k)} {word}{'' if round(k) == 1 else 's'}"


def short(x):
    """634k, 1.5k, 1.5M, 38.9B"""
    for size, unit in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if x >= size:
            return f"{x / size:.1f}{unit}" if x / size < (10 if unit == "k" else 100) else f"{x / size:,.0f}{unit}"
    return n(x)


def usd(x):
    return f"${x / 1e3:.1f}k" if x >= 1e4 else f"${x:,.0f}"


def spell(x, d=1):
    """1.52 million, 208.7 billion, 320 million"""
    for size, word in ((1e9, "billion"), (1e6, "million")):
        if x >= size:
            return f"{x / size:.{d}f}".rstrip("0").rstrip(".") + f" {word}"
    return n(x)


def day(s, long=True):
    d = datetime.strptime(s[:10], "%Y-%m-%d")
    return f"{d.day} {(MONTH if long else MON)[d.month - 1]}"


def clock(h):
    m = round(h * 60) % 1440  # a last prompt after midnight is stored as 24 and over
    return f"{m // 60:02d}:{m % 60:02d}"


def ampm(h):
    return "midnight" if h == 0 else "noon" if h == 12 else f"{h}am" if h < 12 else f"{h - 12}pm"


def cnt(value, dec=0, pre="", suf=""):
    """A number that counts up when its card is first shown; the markup already holds the final value."""
    return (f'<span data-to="{value}" data-dec="{dec}" data-pre="{pre}" data-suf="{suf}">'
            f'{pre}{value:,.{dec}f}{suf}</span>')


def rise(i):
    return f'class="rise" style="--i:{i}"'


HOURS = [f"{h:02d}:00" for h in range(24)]
HOUR_TICKS = [f"{h:02d}" if h % 6 == 0 else "" for h in range(24)]


def eq(values, tones, labels=None, fmt=n, inner=None, names=None):
    """Equalizer: one pill bar per value. tones: a class per bar. inner: optional 0-1 fill share per bar."""
    top = max(v or 0 for v in values) or 1
    names = names or labels
    bars = []
    for i, v in enumerate(values):
        h = max(100 * (v or 0) / top, 1.5) if v else 0
        fill = f'<b style="--h:{100 * inner[i]:.0f}%"></b>' if inner and v else ""
        tip = f"{names[i]}: {fmt(v)}" if names and v is not None else ""
        bars.append(f'<i class="{tones[i]}" style="--h:{h:.1f}%;--i:{i}" title="{esc(tip)}">{fill}</i>')
    x = ('<div class="eq-x">' + "".join(f"<span>{esc(a)}</span>" for a in labels) + "</div>") if labels else ""
    return f'<div class="eq">{"".join(bars)}</div>{x}'


def rank(rows):
    """rows: [(name, detail, tone class)] -> a top-five list with cover squares."""
    return '<ol class="rank">' + "".join(
        f'<li {rise(i + 2)}><b>{i + 1}</b><i class="cover {tone}"></i><span class="nm">{esc(name)}</span><em>{esc(detail)}</em></li>'
        for i, (name, detail, tone) in enumerate(rows)) + "</ol>"


def slide(theme, tone, label, body, solo=False):
    i = len(SLIDES) + 1
    SLIDES.append(f'<section class="slide {theme} {tone}{" solo" if solo else ""}" data-screen-label="{i:02d} {esc(label)}" '
                  f'aria-roledescription="slide" aria-label="{esc(label)}">{body}</section>')


# ---- figures more than one card uses ------------------------------------------------------------------------------
stats = R["stats"]
# harnesses in the order you first used them
ORDER = sorted(M["harnesses"], key=lambda h: next(i for i in range(12) if E["prompts"][h][i]))
prompts_m = [sum(E["prompts"][h][i] for h in ORDER) for i in range(12)]
lead = [max(ORDER, key=lambda h: E["prompts"][h][i]) for i in range(12)]
# A colour each. The busiest harness picks first: its usual colour if it has one, else the strongest one left.
# There are six colours; a seventh harness and any after it share grey.
USUAL = {"claude-code": "a-paper", "opencode": "a-green", "codex": "a-orange", "omp": "a-pink"}
TONE = {}
for h in M["harnesses"]:
    left = [t for t in ("a-paper", "a-green", "a-orange", "a-pink", "a-green2", "a-orange2") if t not in TONE.values()]
    TONE[h] = USUAL[h] if USUAL.get(h) in left else (left or ["a-mute"])[0]
leaders = [h for h in ORDER if any(lead[i] == h and prompts_m[i] for i in range(12))]
LEGEND = [(TONE[h], HN[h]) for h in leaders if TONE[h] != "a-mute"] + [("a-mute", "Others")] * any(
    TONE[h] == "a-mute" for h in leaders)
# Months where the transcripts survive for most of what you typed. Without them there is no record of the
# agents' work, so per-prompt and per-commit figures only speak for these months.
covered = [i for i in range(12) if prompts_m[i] and L["linked_prompts"][i] >= 0.8 * prompts_m[i]]
mean_tools = L["runs"]["mean_tools"]
# share of tool calls that ran with nobody typing nearby; a month with hardly any tool calls says nothing
busy = max(L["tool_calls"]) * 0.05
unattended = [x if L["tool_calls"][i] >= busy else None for i, x in enumerate(L["unattended_share"])]
approval = P.get("flags_total", {}).get("approval", P["overall"]["approve_share"])
median_chars = round(P["overall"]["median_chars"])
days_off = stats["days_elapsed"] - stats["active_days"]
calls, errors = F["total"]["calls"], F["total"]["errors"]
one_in = round(calls / errors) if errors else 0
CAT = {"shell": "Running commands", "read": "Reading files", "search": "Searching", "delegate": "Delegating",
       "edit": "Editing", "plan": "Planning and todos", "web": "Browsing the web", "lsp": "Checking diagnostics"}
fb = P.get("frustrated_by_hour") or [None] * 24
rated = [i for i in range(24) if fb[i] is not None]
worst_h = max(rated, key=lambda i: fb[i]) if rated else None
best_h = min(rated, key=lambda i: fb[i]) if rated else None
moody = len(rated) >= 2 and fb[worst_h] > 0

SLIDES = []

# ---- cover ---------------------------------------------------------------------------------------------------------
facts = [f"{words(len(ORDER))} harness{'' if len(ORDER) == 1 else 'es'}"]
if E["n_models"]:
    facts.append(f"{n(E['n_models'])} model{'' if E['n_models'] == 1 else 's'}")
if H["tool_calls"]:
    facts.append(f"{spell(H['tool_calls'], 2)} tool call{'' if H['tool_calls'] == 1 else 's'}")
slide("hero dark", "", "Cover", f"""
<div class="say">
  <p class="kicker rise">Agentic coding, wrapped</p>
  <h1 class="mega xl rise" style="--i:1">{YEAR}</h1>
  <p class="title rise" style="--i:2">Your year with the agents.</p>
  <p class="sub rise" style="--i:3">{", ".join(facts)}. Here is how it went.</p>
  <p class="hint rise" style="--i:4">Press the arrow keys, or scroll</p>
</div>
<div class="art rise" style="--i:2">
  {eq(prompts_m, [TONE[h] for h in lead], MON)}
  <ul class="key">{"".join(f'<li><i class="dot {tone}"></i>{name}</li>' for tone, name in LEGEND)}</ul>
  <p class="cap">Prompts you typed each month{", coloured by the harness you used most" if len(ORDER) > 1 else ""}.</p>
</div>""")

# ---- showing up ----------------------------------------------------------------------------------------------------
share = stats["active_days"] / stats["days_elapsed"]
verdict = ("You barely took one off." if share >= 0.95 else "Most days, you were here." if share >= 0.75
           else "More days on than off." if share >= 0.5 else "You picked your moments.")
streak = (f"A {stats['longest_streak']}-day streak, still running." if stats["streak_now"] == stats["longest_streak"] > 1
          else f"Your longest streak was {plural(stats['longest_streak'], 'day')}.")
if not stats["last_off"]:
    streak += " Not one day off."
elif share >= 0.75:  # only worth saying when days off are rare
    streak += f" Your last day off was {day(stats['last_off'])}."
hollow = "" if not days_off else " The hollow one is the day off." if days_off == 1 else f" The {days_off} hollow ones are the days off."


def calendar():
    """One dot per day, in date order. Days without a prompt are hollow."""
    d = dict(R["daily"])
    cur, end = date(YEAR, 1, 1), datetime.strptime(H["as_of"], "%Y-%m-%d").date()
    busy = max(d.values())
    cells = []
    while cur <= end:
        v = d.get(cur.isoformat(), 0)
        o = 0.35 if v < busy * 0.08 else 0.55 if v < busy * 0.2 else 0.75 if v < busy * 0.36 else 0.9 if v < busy * 0.6 else 1
        cells.append(f'<i {"class=off" if not v else f"style=--o:{o}"} title="{cur.day} {MON[cur.month - 1]}: {plural(v, "prompt")}"></i>')
        cur = date.fromordinal(cur.toordinal() + 1)
    return f'<div class="cal">{"".join(cells)}</div>'


slide("light", "t-green", "Showing up", f"""
<div class="say">
  <p class="kicker rise">Showing up</p>
  <p class="mega xl rise" style="--i:1">{cnt(stats["active_days"])}</p>
  <h2 class="title rise" style="--i:2">of {stats["days_elapsed"]} days. {verdict}</h2>
  <p class="sub rise" style="--i:3">{streak}</p>
</div>
<div class="art rise" style="--i:2">{calendar()}<p class="cap">Every day of the year, in order. Darker means more prompts.{hollow}</p></div>""")

# ---- prompts -------------------------------------------------------------------------------------------------------
typical = f"About {n(stats['median_per_active_day'])} on a typical day."
if stats["median_first"] is not None:
    typical += f" The first lands around {clock(stats['median_first'])}, the last around {clock(stats['median_last'])}."
slide("dark", "", "Prompts", f"""
<div class="say">
  <p class="kicker rise">What you typed</p>
  <p class="mega rise" style="--i:1">{cnt(H["human_prompts"])}</p>
  <h2 class="title rise" style="--i:2">prompt{"" if H["human_prompts"] == 1 else "s"}.</h2>
  <p class="sub rise" style="--i:3">{typical}</p>
</div>
<div class="art rise" style="--i:2">
  {eq(R["human_hours"], ["a-green"] * 24, HOUR_TICKS, names=HOURS)}
  <p class="cap">Prompts by hour of the day. {pc(stats["late_night_share"]) if stats["late_night_share"] >= 0.005 else "None"} arrive between midnight and 5am.</p>
</div>""")

# ---- seasons: only when you moved between harnesses ----------------------------------------------------------------
floor = min(100, max(5, max(prompts_m) // 20))  # a harness has a season in the months it took this many prompts


def spans_of(h):
    """Contiguous month ranges [start, end) where a harness took `floor` or more prompts."""
    v, start, spans = E["prompts"][h], None, []
    for i in range(13):
        on = i < 12 and v[i] >= floor
        if on and start is None:
            start = i
        if not on and start is not None:
            spans.append((start, i))
            start = None
    return spans


SPANS = {h: spans_of(h) for h in ORDER}
seasonal = [h for h in ORDER if SPANS[h]]
if len(seasonal) >= 2:
    # the card has room for six lanes: with more seasons than that, the six that held the most prompts
    busiest = sorted(seasonal, key=lambda h: -sum(sum(E["prompts"][h][a:b]) for a, b in SPANS[h]))[:6]
    shown = [h for h in seasonal if h in busiest]
    opener = lead[next(i for i in range(12) if prompts_m[i])]
    moves = []
    for h in shown:
        if h != opener:
            took = next((i for i in range(12) if lead[i] == h and prompts_m[i]), None)
            moves.append((SPANS[h][0][0], "joined", h) if took is None else (took, "took over", h))
    moves.sort()
    moved = [f"{HN[h]} in {MONTH[i]}" if k and moves[k - 1][1] == verb else f"{HN[h]} {verb} in {MONTH[i]}"
             for k, (i, verb, h) in enumerate(moves)]  # a repeated verb is said once
    story = f"{HN[opener]} opened the year. " + (", ".join(moved[:-1]) + (", and " if len(moved) > 2 else " and ")
                                                 if len(moved) > 1 else "") + moved[-1] + "."
    lanes = []
    for h in shown:
        v, cells = E["prompts"][h], []
        ink = TONE[h] if TONE[h] in ("a-paper", "a-green", "a-orange", "a-pink") else "a-paper"  # legible on the bar
        for k, (a, b) in enumerate(SPANS[h]):
            name, count = HN[h] if k == 0 else "", n(sum(v[a:b]))  # a lane is named once, on its first stretch
            label = (f"<b>{name}</b> " if name else "") + count
            bar = f'<span class="pill {ink}" style="grid-column:{a + 1}/{b + 1}">'
            # months a bar must span to hold its label at the tightest size, a still: about 0.28 of a month a letter
            if b - a >= math.ceil(len(f"{name} {count}".strip()) * 0.28 + 0.75):
                cells.append(f"{bar}{label}</span>")
                continue
            # too short a stretch for that: the label goes beside the bar, on the side with more room
            before = a - (SPANS[h][k - 1][1] if k else 0)
            after = (SPANS[h][k + 1][0] if k + 1 < len(SPANS[h]) else 12) - b
            cells.append(f'{bar}</span><span class="tag" style="grid-column:{b + 1}/{b + 1 + after}">{label}</span>'
                         if after >= before else
                         f'{bar}</span><span class="tag left" style="grid-column:{a + 1 - before}/{a + 1}">{label}</span>')
        lanes.append('<div class="lane">' + "".join(cells) + "</div>")
    gantt = (f'<div class="gantt" style="--lanes:{len(lanes)}">' + "".join(lanes) + '<div class="lane months">'
             + "".join(f"<span>{m}</span>" for m in MON) + "</div></div>")
    count = words(len(seasonal))  # a harness you barely touched has no season, so it is not in the count either
    slide("light", "t-orange", "Seasons", f"""
<div class="say">
  <p class="kicker rise">Your seasons</p>
  <h2 class="title big mid rise" style="--i:1">{f"<span>{count} harnesses.</span> " if len(seasonal) == len(ORDER) else ""}<span>{count} seasons.</span></h2>
  <p class="sub rise" style="--i:2">{story}</p>
</div>
<div class="art wide rise" style="--i:3">{gantt}<p class="cap">{f"The six busiest of {len(seasonal)}. " if len(shown) < len(seasonal) else ""}Months with {floor} or more prompts in a harness, and the prompts typed in that stretch.</p></div>""", solo=True)

# ---- top models ----------------------------------------------------------------------------------------------------
models = [m for m in E["models"] if m["tokens"]]
FAM_TONE = {"GPT": "a-green", "Claude": "a-orange", "Kimi": "a-pink"}
if models:
    these = "This one" if len(models) == 1 else f"These {words(len(models)).lower()}"
    crowd = ("One model did all the talking." if E["n_models"] == 1 else f"{words(len(models))} answered this year."
             if E["n_models"] == len(models) else f"{n(E['n_models'])} answered at least once. {these} did most of the talking.")
    slide("dark", "", "Top models", f"""
<div class="say">
  <p class="kicker rise">Top models</p>
  <h2 class="title big rise" style="--i:1">Your most-played model{"" if len(models) == 1 else "s"}.</h2>
  <p class="sub rise" style="--i:2">{crowd}</p>
</div>
<div class="art">{rank([(m["model"], f'{short(m["tokens"])} tokens', FAM_TONE.get(m["family"], "a-paper")) for m in models])}</div>""")

# ---- tool calls ----------------------------------------------------------------------------------------------------
cats = [c for c in F["by_category"] if c["category"] in CAT][:5]
if H["tool_calls"] and cats:
    total = H["tool_calls"]
    per_prompt = sum(L["tool_calls"]) / sum(L["linked_prompts"]) if sum(L["linked_prompts"]) else 0
    slide("light", "t-pink", "Tool calls", f"""
<div class="say">
  <p class="kicker rise">What the agents did</p>
  <p class="mega rise" style="--i:1">{cnt(round(total / 1e6, 2), 2, suf="M") if total >= 1e6 else cnt(total)}</p>
  <h2 class="title rise" style="--i:2">tool call{"" if total == 1 else "s"}.</h2>
  {f'<p class="sub rise" style="--i:3">About {per_prompt:.0f} for every prompt you typed.</p>' if per_prompt >= 1 else ""}
</div>
<div class="art">{rank([(CAT[c["category"]], f'{short(c["calls"])} call{"" if c["calls"] == 1 else "s"}', "a-ink") for c in cats])}</div>""")

# ---- the shift: how far one prompt went --------------------------------------------------------------------------
ran = [i for i in covered if mean_tools[i] is not None]
if len(ran) >= 2 and max(mean_tools[i] for i in ran) >= 1:
    first_i, peak_i = ran[0], max(ran, key=lambda i: mean_tools[i])
    grew = peak_i != first_i and mean_tools[peak_i] >= 30 and mean_tools[peak_i] >= 3 * mean_tools[first_i]
    headline = "You stopped pairing and started dispatching." if grew else f"One prompt, {mean_tools[peak_i]:.0f} tool calls."
    detail = (f"{mean_tools[first_i]:.0f} tool calls per prompt in {MONTH[first_i]}. {mean_tools[peak_i]:.0f} in {MONTH[peak_i]}."
              if grew else f"That was the average in {MONTH[peak_i]}, your peak.")
    helpers = ""
    if H["sub_sessions"]:
        helpers = f"{plural(H['sub_sessions'], 'subagent session')} in all."
        if L["agents"]:
            helpers += f" Your favourite was {esc(L['agents'][0]['agent'])}, with {n(L['agents'][0]['sessions'])}."
    sub_share = L["sub_tool_calls"][peak_i] / L["tool_calls"][peak_i] if L["tool_calls"][peak_i] else 0
    slide("dark", "", "The shift", f"""
<div class="say">
  <p class="kicker rise">The shift</p>
  <h2 class="title big rise" style="--i:1">{headline}</h2>
  <p class="sub rise" style="--i:2">{detail}</p>
  {f'<p class="sub dim rise" style="--i:3">{helpers}</p>' if helpers else ""}
</div>
<div class="art rise" style="--i:2">
  {eq(mean_tools, ["a-pink" if i == peak_i else "a-green" for i in range(12)], MON, lambda v: f"{v:.0f}")}
  <p class="cap">Tool calls per prompt, monthly average.{f" In {MONTH[peak_i]} subagents made {pc(sub_share)} of them." if sub_share >= 0.05 else ""}</p>
</div>""")

# ---- biggest hit: the prompt that set off the most work ------------------------------------------------------------
run = SU["most_tools_run"]
if run and run["tools"] and run["prompt"]:
    quote = run["prompt"] if run["prompt_chars"] <= 60 else run["prompt"][:60].rsplit(" ", 1)[0] + "…"
    run_dt = datetime.strptime(run["date"], "%Y-%m-%d %H:%M")
    chips = [plural(run["prompt_chars"], "character"), plural(run["tools"], "tool call")]
    if run["subagents"]:
        chips.append(plural(run["subagents"], "subagent session"))
    if run["gap_min"]:
        wait = plural(round(run["gap_min"] / 60), "hour") if run["gap_min"] >= 90 else plural(run["gap_min"], "minute")
        chips.append(f"{wait} before you typed again")
    slide("hero light", "t-paper", "Biggest hit", f"""
<div class="say">
  <p class="kicker rise">Your biggest hit</p>
  <h2 class="quote{" long" if len(quote) > 30 else ""} rise" style="--i:1">“{esc(quote)}”</h2>
  <ul class="chips">{"".join(f"<li {rise(i + 2)}>{c}</li>" for i, c in enumerate(chips))}</ul>
  <p class="sub rise" style="--i:6">{run_dt.day} {MONTH[run_dt.month - 1]}, {run_dt:%H:%M}, in {HN[run["harness"]]}.</p>
</div>""", solo=True)

# ---- on repeat -----------------------------------------------------------------------------------------------------
top = SU["top_prompt"]
if top and top[1] >= 3:
    word = top[0] if len(top[0]) <= 26 else top[0][:25].rstrip() + "…"
    slide("dark", "", "On repeat", f"""
<div class="say">
  <p class="kicker rise">On repeat</p>
  <p class="mega word rise" style="--i:1;--n:{len(word) + 2}">“{esc(word)}”</p>
  <h2 class="title rise" style="--i:2">You typed it {n(top[1])} times.</h2>
  <p class="sub rise" style="--i:3">{pc(approval)} of your prompts are a bare go-ahead. Your median prompt is {median_chars} characters.</p>
</div>
<div class="art">{rank([(f"“{t}”", plural(c, "time"), ["a-green", "a-orange", "a-pink", "a-paper", "a-green"][i]) for i, (t, c) in enumerate(P["top_prompts"][:5])])}</div>""")

# ---- personality: two halves read off the numbers, so the label cannot drift from them --------------------------
away = max((x for x in unattended if x is not None), default=0)
when = "Night" if stats["late_night_share"] >= 0.15 else ("Weekend" if stats["weekend_share"] >= 0.3 else "Daylight")
how = "Dispatcher" if away >= 0.4 else ("Approver" if approval >= 0.2 else "Pair Programmer")
habit = {"Dispatcher": "You hand out work in parallel", "Approver": "You wave things through",
         "Pair Programmer": "You stay in the loop"}[how]
hours = {"Night": "check in after midnight", "Weekend": "keep going at the weekend", "Daylight": "keep office hours"}[when]
together = [x for x in L["concurrency"]["share_2"] if x is not None]
# the first month with agents is often a partial one, so the floor is taken over the rest
side_by_side = min(together[1:]) if len(together) > 1 else together[0] if together else 0
peak_month = MONTH[max(range(12), key=lambda i: unattended[i] or 0)]
traits = [(b, s) for ok, b, s in (  # the first four that have something to say
    (stats["late_night_share"] >= 0.01, pc(stats["late_night_share"]), "of your prompts arrive between midnight and 5am"),
    (away >= 0.01, pc(away), f"of tool calls ran with you away, at the {peak_month} peak"),
    (side_by_side >= 0.01, pc(side_by_side) + ("+" if len(together) > 1 else ""),
     "of your active time had two or more sessions running"),
    (True, str(median_chars), "characters in your median prompt"),
    (stats["weekend_share"] >= 0.01, pc(stats["weekend_share"]), "of your prompts land on a weekend"),
    (True, n(stats["busiest_day"][1]),
     f"prompt{'' if stats['busiest_day'][1] == 1 else 's'} on your busiest day, {day(stats['busiest_day'][0], False)}"),
) if ok][:4]
slide("light", "t-green", "Personality", f"""
<div class="say">
  <p class="kicker rise">Your coding personality</p>
  <h2 class="title big rise" style="--i:1">The {when} {how}.</h2>
  <p class="sub rise" style="--i:2">{habit} and {hours}.</p>
</div>
<ul class="tiles traits{" four" if len(traits) == 4 else ""}">{"".join(f"<li {rise(i + 2)}><b>{b}</b><span>{s}</span></li>" for i, (b, s) in enumerate(traits))}</ul>""", solo=True)

# ---- the work: needs labels ----------------------------------------------------------------------------------------
TASK = {"bugfix": ("Fixing bugs", "fixing things"), "ops": ("Operations", "keeping things running"),
        "plan": ("Planning", "planning"), "investigate": ("Investigating", "finding out why"),
        "feature": ("New features", "building new things"), "setup": ("Tool setup", "setting up tools")}
tasks = W.get("task_prompts") or {}
if sum(tasks.get(k, 0) for k in TASK):
    task_total = sum(tasks.values())
    rows = [(TASK[k][0], tasks.get(k, 0) / task_total) for k in TASK]
    rows.append(("Everything else", 1 - sum(v for _, v in rows)))
    top_task = max(TASK, key=lambda k: tasks.get(k, 0))
    top_share = tasks[top_task] / task_total
    part = ("Half" if top_share >= 0.45 else "A third" if top_share >= 0.3 else "A quarter" if top_share >= 0.225
            else "A fifth" if top_share >= 0.175 else pc(top_share))
    proj = W["projects"]
    went = (f"Most of it went into {esc(proj[0]['project'])} ({n(proj[0]['prompts'])} prompts)"
            + (f" and {esc(proj[1]['project'])} ({n(proj[1]['prompts'])})." if len(proj) > 1 else ".")) if proj else ""
    seg = ["a-green", "a-orange", "a-pink", "a-paper", "a-green2", "a-orange2", "a-mute"]
    slide("dark", "", "The work", f"""
<div class="say">
  <p class="kicker rise">What it was for</p>
  <h2 class="title big rise" style="--i:1">{part} of it was {TASK[top_task][1]}.</h2>
  {f'<p class="sub rise" style="--i:2">{went}</p>' if went else ""}
</div>
<div class="art rise" style="--i:2">
  <div class="stack">{"".join(f'<i class="{seg[i]}" style="--w:{v * 100:.1f}" title="{esc(k)}: {pc(v)}"></i>' for i, (k, v) in enumerate(rows))}</div>
  <ul class="legend">{"".join(f'<li><i class="dot {seg[i]}"></i><span>{esc(k)}</span><b>{pc(v)}</b></li>' for i, (k, v) in enumerate(rows))}</ul>
  <p class="cap">Share of your prompts by kind of work, judged from how each session opened.</p>
</div>""")

# ---- mood: needs labels --------------------------------------------------------------------------------------------
if moody:
    slide("light", "t-pink", "Mood", f"""
<div class="say">
  <p class="kicker rise">Mood</p>
  <h2 class="title big rise" style="--i:1">{ampm(worst_h).capitalize()} you is not having a good time.</h2>
  <div class="versus rise" style="--i:2">
    <p><b>{pc(fb[worst_h], 1)}</b><span>of prompts at {ampm(worst_h)} show frustration</span></p>
    <p><b>{pc(fb[best_h], 1)}</b><span>at {ampm(best_h)}</span></p>
  </div>
</div>
<div class="art rise" style="--i:2">
  {eq(fb, ["a-paper" if i == worst_h else "a-ink" for i in range(24)], HOUR_TICKS, lambda v: pc(v, 1), names=HOURS)}
  <p class="cap">Share of prompts that show frustration, by hour. Hours with too few prompts are left empty.</p>
</div>""")

# ---- friction ------------------------------------------------------------------------------------------------------
if errors and 2 <= one_in <= 400:
    cols = max(3, round((one_in * 2) ** 0.5))
    worst = max(F["by_category"], key=lambda c: c["errors"])
    blame = (f"{CAT[worst['category']]} is behind {pc(worst['errors'] / errors)} of the failures."
             if worst["category"] in CAT and worst["errors"] >= 0.3 * errors else f"{n(errors)} of {n(calls)} came back with an error.")
    marked = cols + 1 if one_in > cols + 1 else 0
    slide("dark", "", "Friction", f"""
<div class="say">
  <p class="kicker rise">Friction</p>
  <p class="mega rise" style="--i:1">1 in {one_in}</p>
  <h2 class="title rise" style="--i:2">tool calls failed.</h2>
  <p class="sub rise" style="--i:3">{blame}</p>
</div>
<div class="art rise" style="--i:2"><div class="dots" style="--cols:{cols}">{"".join(f'<i class="{"a-pink" if i == marked else "a-mute"}"></i>' for i in range(one_in))}</div></div>""")

# ---- spend: needs a price for most of the year's tokens ----------------------------------------------------------
priced = S["total_usd"] >= 1 and S["priced_share"] >= 0.8
if priced:
    spent = S["total_usd"]
    bill = (cnt(round(spent / 1e6, 2), 2, "$", "M") if spent >= 1e6 else cnt(round(spent / 1e3, 1), 1, "$", "k")
            if spent >= 1e4 else cnt(round(spent), 0, "$"))
    peak_usd = max(range(12), key=lambda i: S["usd_month"][i])
    reread = f", {pc(S['cache_read_share'])} of them re-reading context" if S["cache_read_share"] else ""
    slide("light", "t-orange", "Spend", f"""
<div class="say">
  <p class="kicker rise">The bill that wasn't</p>
  <p class="mega rise" style="--i:1">{bill}</p>
  <h2 class="title rise" style="--i:2">at API list price.</h2>
  <p class="sub rise" style="--i:3">{spell(S["total_tokens"])} tokens{reread}. This is the sticker price, not what you were billed.</p>
</div>
<div class="art rise" style="--i:2">
  {eq(S["usd_month"], ["a-paper" if i == peak_usd else "a-ink" for i in range(12)], MON, lambda v: f"${v:,.0f}")}
  <p class="cap">List-price spend per month. {MONTH[peak_usd]} peaked at {usd(S["usd_month"][peak_usd])}.</p>
</div>""")

# ---- shipping: needs git -------------------------------------------------------------------------------------------
if O["total"] >= 10:
    agent_m = O["with_agent"]
    told = "Counted across every repository your agents worked in."
    if covered and sum(O["commits"][i] for i in covered):
        on_scene = sum(agent_m[i] for i in covered) / sum(O["commits"][i] for i in covered)
        late = covered[0] > next(i for i in range(12) if prompts_m[i])  # the record starts after the year did
        told = f"{f'Since {MONTH[covered[0]]} an' if late else 'An'} agent was on the scene for {pc(on_scene)} of them."
        as_of = datetime.strptime(H["as_of"], "%Y-%m-%d")
        whole = [i for i in covered if prompts_m[i] >= 100  # whole months with enough prompts to mean something
                 and (i + 1 < as_of.month or (as_of.month, as_of.day) == (12, 31))]
        if len(whole) >= 2:
            a, b = (O["commits_per_100_prompts"][i] for i in (whole[0], whole[-1]))
            if max(a, b) >= 1.5 * max(min(a, b), 1):
                told += f" Commits per 100 prompts went from {a:.0f} in {MONTH[whole[0]]} to {b:.0f} in {MONTH[whole[-1]]}."
    slide("dark", "", "Shipping", f"""
<div class="say">
  <p class="kicker rise">What landed</p>
  <p class="mega rise" style="--i:1">{cnt(O["total"])}</p>
  <h2 class="title rise" style="--i:2">commit{"" if O["total"] == 1 else "s"}.</h2>
  <p class="sub rise" style="--i:3">{told}</p>
</div>
<div class="art rise" style="--i:2">
  {eq(O["commits"], ["a-mute"] * 12, MON, n, inner=[(agent_m[i] / O["commits"][i]) if O["commits"][i] else 0 for i in range(12)])}
  <ul class="key"><li><i class="dot a-green"></i>An agent ran the commit or was working nearby</li><li><i class="dot a-mute"></i>No local agent activity</li></ul>
</div>""")

# ---- records -------------------------------------------------------------------------------------------------------
records = [("Busiest day", day(stats["busiest_day"][0], False), plural(stats["busiest_day"][1], "prompt"))]
long_run = SU["longest_run"]
if long_run and long_run["active_min"] >= 10:
    lasted = f"{long_run['active_min'] / 60:.0f} hours" if long_run["active_min"] >= 90 else f"{long_run['active_min']} minutes"
    records.append(("Longest run on one prompt", lasted, f"{plural(long_run['tools'], 'tool call')}, {day(long_run['date'], False)}"))
if SU["biggest_fanout"] and SU["biggest_fanout"]["subagents"] >= 2:
    records.append(("Biggest fan-out", n(SU["biggest_fanout"]["subagents"]), "subagents under one session"))
if SU["peak_concurrency"] and SU["peak_concurrency"]["n"] >= 2:
    records.append(("Most at once", f"{SU['peak_concurrency']['n']} sessions", day(SU["peak_concurrency"]["date"], False)))
if priced and SU["priciest_day"]:
    records.append(("Dearest day", f"${SU['priciest_day']['usd']:,}", f"{day(SU['priciest_day']['date'], False)}, at list price"))
if stats["busiest_tool_day"]:
    records.append(("Busiest day for agents", n(stats["busiest_tool_day"][1]),
                    f"tool call{'' if stats['busiest_tool_day'][1] == 1 else 's'}, {day(stats['busiest_tool_day'][0], False)}"))
if len(records) >= 3:
    slide("light", "t-green", "Records", f"""
<div class="say">
  <p class="kicker rise">The records</p>
  <h2 class="title big rise" style="--i:1">{words(len(records))} for the wall.</h2>
</div>
<ul class="tiles{" four" if len(records) == 4 else ""}">{"".join(f"<li {rise(i + 2)}><span>{a}</span><b>{b}</b><span>{c}</span></li>" for i, (a, b, c) in enumerate(records))}</ul>""", solo=True)

# ---- next year: up to three suggestions, each one read off the numbers ---------------------------------------------
advice = []
for h in ORDER:  # a harness whose transcripts were cleaned up before they could be read
    lost = sum(E["prompts"][h]) - L["linked_by_harness"].get(h, 0)
    if lost >= 200 and lost >= 0.3 * sum(E["prompts"][h]):
        advice.append(f"<b>Keep the transcripts.</b> {n(lost)} of this year's {HN[h]} prompts have no record of what the agent did.")
        break
if errors and one_in <= 10:
    advice.append(f"<b>Chase the failures.</b> 1 in {one_in} tool calls came back with an error.")
if moody and worst_h < 5 and fb[worst_h] >= 2 * fb[best_h]:
    advice.append(f"<b>Stop prompting at {ampm(worst_h)}.</b> The numbers say it does not go well.")
elif stats["late_night_share"] >= 0.15:
    advice.append(f"<b>Go to bed.</b> {pc(stats['late_night_share'])} of your prompts came between midnight and 5am.")
if share >= 0.9 and stats["days_elapsed"] >= 30:
    took = "You did not take one all year." if not days_off else f"You managed {words(days_off).lower()} all year."
    advice.append(f"<b>Take a day off.</b> {took}")
slide("hero dark", "", "Next year", f"""
<div class="say">
  <p class="kicker rise">Next year</p>
  <h2 class="title big rise" style="--i:1">See you in {YEAR + 1}.</h2>
  {f'<ol class="todo">{"".join(f"<li {rise(i + 2)}>{a}</li>" for i, a in enumerate(advice[:3]))}</ol>' if advice else ""}
  <p class="cap rise" style="--i:6">Every figure is computed from the transcripts on your machine.{" List price is not what you were billed." if priced else ""}</p>
</div>""", solo=True)

CSS = """
:root{
  /* Wrapped is the brand's campaign register. The app scale stops at 24px, so the deck gets its own steps. */
  --pad:clamp(20px,5vmin,84px);
  --deck-big:clamp(40px,min(6.4vw,11vh),118px);
  --deck-title:clamp(28px,min(3.6vw,6.5vh),66px);
  --deck-body:clamp(18px,min(2vw,3.4vh),36px);
  --deck-label:clamp(13px,min(1.25vw,2.2vh),24px);
  /* Colour comes from the "cover art", never from chrome: the three brand hues plus black and white. */
  --art-green:var(--accent);--art-orange:var(--warn);--art-pink:var(--danger);
  --art-ink:var(--accent-on);--art-paper:var(--fg);
  --art-green2:color-mix(in oklab,var(--accent),var(--bg) 45%);
  --art-orange2:color-mix(in oklab,var(--warn),var(--bg) 45%);
  --art-mute:var(--border);
  --motion-slide:460ms;--ease-out:cubic-bezier(0.2,0,0,1);
}
*{box-sizing:border-box;margin:0}
html,body{height:100%}
body{background:var(--bg);color:var(--fg);font-family:var(--font-body);font-size:var(--text-base);line-height:var(--leading-body);overflow:hidden;-webkit-font-smoothing:antialiased}
#deck{position:relative;height:100vh;height:100dvh;overflow-y:auto;scroll-snap-type:y mandatory;overscroll-behavior:contain;scrollbar-width:none}
#deck::-webkit-scrollbar{display:none}
.slide{min-height:100vh;min-height:100dvh;scroll-snap-align:start;scroll-snap-stop:always;display:grid;grid-template-columns:minmax(0,1.05fr) minmax(0,1fr);gap:var(--pad);align-items:center;padding:calc(var(--pad) + var(--space-6)) var(--pad) calc(var(--pad) + var(--space-12));background:var(--bg);color:var(--fg);overflow:hidden;--rule:color-mix(in oklab,currentColor 22%,transparent)}
.slide.solo{grid-template-columns:minmax(0,1fr);align-content:center}
.slide.light{color:var(--art-ink)}
.t-green{background:var(--art-green)}.t-orange{background:var(--art-orange)}.t-pink{background:var(--art-pink)}.t-paper{background:var(--art-paper)}
.a-green{--a:var(--art-green)}.a-orange{--a:var(--art-orange)}.a-pink{--a:var(--art-pink)}.a-paper{--a:var(--art-paper)}
.a-ink{--a:var(--art-ink)}.a-mute{--a:var(--art-mute)}.a-green2{--a:var(--art-green2)}.a-orange2{--a:var(--art-orange2)}
/* type is sized against its own column (cqi) and the card height (vh), so nothing outgrows its card */
.say{display:grid;gap:clamp(10px,2.2vmin,30px);align-content:center;min-width:0;container-type:inline-size}
h1,h2{font-family:var(--font-display);font-weight:700}
.kicker{font-size:var(--deck-label);font-weight:700;text-transform:uppercase;letter-spacing:.14em}
.mega{font-family:var(--font-display);font-size:clamp(64px,min(25cqi,34vh),330px);font-weight:700;line-height:.86;letter-spacing:-.05em;font-variant-numeric:tabular-nums;white-space:nowrap}
.mega.xl{font-size:clamp(84px,min(40cqi,40vh),400px)}
.mega.word{font-size:clamp(16px,min(25cqi,34vh,calc(165cqi / var(--n,6))),330px);letter-spacing:-.04em}
.title{font-family:var(--font-display);font-size:clamp(26px,min(5.8cqi,6.5vh),66px);font-weight:700;line-height:1.02;letter-spacing:-.025em;max-width:20ch}
.title.big{font-size:clamp(38px,min(10cqi,11vh),118px);line-height:.96;letter-spacing:-.035em;max-width:14ch}
.title.mid{font-size:clamp(34px,min(8cqi,8.4vh),96px);max-width:none}
.title span{display:inline-block}
.quote{font-size:clamp(44px,min(11cqi,17vh),190px);line-height:.92;letter-spacing:-.045em;max-width:13ch;overflow-wrap:anywhere}
.quote.long{font-size:clamp(30px,min(7cqi,11vh),120px);line-height:.96;max-width:22ch}
.sub{font-size:clamp(18px,min(3.7cqi,3.4vh),36px);line-height:1.28;max-width:30ch;font-weight:500}
.solo .sub{max-width:54ch}
.sub.dim,.cap{opacity:.72}
.cap{font-size:var(--deck-label);line-height:1.35;max-width:46ch;margin-top:var(--space-4)}
.hint{font-size:var(--deck-label);font-weight:700;text-transform:uppercase;letter-spacing:.12em;opacity:.6;margin-top:var(--space-4)}
.art{min-width:0}
.eq{display:flex;align-items:flex-end;gap:clamp(3px,.7vmin,10px);height:min(46vh,460px)}
.eq i{position:relative;flex:1;height:var(--h);border-radius:var(--radius-pill);background:var(--a);overflow:hidden}
.eq i b{position:absolute;left:0;right:0;bottom:0;height:var(--h);background:var(--art-green);border-radius:var(--radius-pill)}
.eq-x{display:flex;gap:clamp(3px,.7vmin,10px);margin-top:var(--space-2);font-size:var(--deck-label);opacity:.72}
.eq-x span{flex:1;text-align:center;overflow:visible;white-space:nowrap}
.key,.legend{list-style:none;padding:0;display:flex;flex-wrap:wrap;gap:var(--space-2) var(--space-5);margin-top:var(--space-4);font-size:var(--deck-label);font-weight:700}
.key li,.legend li{display:flex;align-items:center;gap:var(--space-2)}
.dot{width:.8em;height:.8em;border-radius:50%;background:var(--a);flex:none}
.legend{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));font-weight:500}
.legend span{flex:1}.legend b{font-variant-numeric:tabular-nums}
.cal{display:grid;grid-template-columns:repeat(var(--cal,27),minmax(0,1fr));gap:clamp(2px,.45vmin,6px);max-width:min(100%,92vh)}
.cal i{aspect-ratio:1;border-radius:50%;background:currentColor;opacity:var(--o)}
.cal .off{background:none;box-shadow:inset 0 0 0 2px currentColor;opacity:1}
.gantt{display:grid;gap:clamp(6px,1.2vmin,14px)}
.lane{display:grid;grid-template-columns:repeat(12,minmax(0,1fr));gap:clamp(3px,.6vmin,8px);min-height:clamp(28px,4.6vh,60px)}
.pill{display:flex;align-items:center;gap:.5em;padding:0 1.1em;border-radius:var(--radius-pill);background:var(--art-ink);color:var(--a);font-size:var(--deck-label);font-weight:500;white-space:nowrap;overflow:hidden}
.pill b,.tag b{font-size:1.15em}
.lane>*{grid-row:1}
.tag{display:flex;align-items:center;gap:.5em;padding:0 .5em;font-size:var(--deck-label);font-weight:500;white-space:nowrap}
.tag.left{justify-content:flex-end}
.lane.months{min-height:0;font-size:var(--deck-label);font-weight:700;opacity:.72}
.lane.months span{text-align:center}
.rank{list-style:none;padding:0;display:grid}
.rank li{display:grid;grid-template-columns:1.6ch auto minmax(0,1fr);grid-template-areas:"n c nm" "n c em";column-gap:clamp(12px,1.6vw,28px);align-items:center;padding:clamp(8px,1.6vh,20px) 0;border-top:1px solid var(--rule)}
.rank li:first-child{border-top:0}
.rank b{grid-area:n;font-family:var(--font-display);font-size:var(--deck-title);font-weight:700;font-variant-numeric:tabular-nums;opacity:.6}
.cover{grid-area:c;width:clamp(40px,min(5vw,8vh),84px);aspect-ratio:1;border-radius:var(--radius-md);background:var(--a)}
.nm{grid-area:nm;font-family:var(--font-display);font-size:clamp(20px,min(2.6vw,4.4vh),46px);font-weight:700;line-height:1.05;letter-spacing:-.02em;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.rank em{grid-area:em;font-style:normal;font-size:var(--deck-label);opacity:.72}
.chips{list-style:none;padding:0;display:flex;flex-wrap:wrap;gap:var(--space-3)}
.chips li{padding:.5em 1.15em;border-radius:var(--radius-pill);background:var(--art-ink);color:var(--art-paper);font-size:var(--deck-body);font-weight:700;white-space:nowrap}
.tiles{list-style:none;padding:0;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:clamp(8px,1.4vmin,18px);min-width:0}
.tiles li{display:grid;gap:var(--space-1);align-content:center;padding:clamp(14px,2.6vmin,34px);border-radius:var(--radius-lg);background:var(--art-ink);color:var(--art-paper)}
.tiles b{font-family:var(--font-display);font-size:var(--deck-title);font-weight:700;line-height:1;letter-spacing:-.03em;color:var(--art-green)}
.tiles span{font-size:var(--deck-label);line-height:1.3;opacity:.82}
.versus{display:flex;flex-wrap:wrap;gap:var(--space-6) var(--pad)}
.versus p{display:grid;gap:var(--space-1)}
.versus b{font-family:var(--font-display);font-size:clamp(40px,min(15cqi,11vh),118px);font-weight:700;line-height:.9;letter-spacing:-.04em}
.versus span{font-size:var(--deck-label);font-weight:700;max-width:18ch}
.stack{display:flex;gap:var(--space-1);height:clamp(54px,11vh,120px)}
.stack i{flex:var(--w) 1 0%;border-radius:var(--radius-pill);background:var(--a);min-width:var(--space-2)}
.dots{display:grid;grid-template-columns:repeat(var(--cols,6),minmax(0,1fr));gap:clamp(2px,calc(10.8vmin / var(--cols,6)),26px);max-width:min(100%,62vh)}
.dots i{aspect-ratio:1;border-radius:50%;background:var(--a)}
.todo{padding-left:1.2em;display:grid;gap:var(--space-3);font-size:var(--deck-body);line-height:1.3;max-width:36ch}
.todo li:only-child{list-style:none;margin-left:-1.2em}
.nav button:focus-visible{outline:none;box-shadow:var(--focus-ring)}
/* chrome: achromatic, green only for what is current or next */
.hud{position:fixed;inset:0;pointer-events:none;z-index:5;--hud:var(--fg);--hud-on:var(--bg)}
body[data-tone=light] .hud{--hud:var(--art-ink);--hud-on:var(--art-paper)}
.segs{position:absolute;top:var(--space-4);left:var(--pad);right:var(--pad);display:flex;gap:var(--space-1);list-style:none;padding:0}
.segs li{flex:1;height:var(--space-1);border-radius:var(--radius-pill);background:color-mix(in oklab,var(--hud) 22%,transparent);transition:background var(--motion-base) var(--ease-standard)}
.segs .past{background:color-mix(in oklab,var(--hud) 62%,transparent)}
.segs .now{background:var(--accent)}
body[data-tone=light] .segs .now{background:var(--hud)}
.ct{position:absolute;left:var(--pad);bottom:var(--space-6);font-size:var(--text-sm);font-weight:700;letter-spacing:.14em;color:var(--hud);opacity:.72;font-variant-numeric:tabular-nums}
.nav{position:absolute;right:var(--pad);bottom:var(--space-4);display:flex;gap:var(--space-2);pointer-events:auto}
.nav button{width:var(--space-12);height:var(--space-12);border-radius:50%;border:0;display:grid;place-items:center;cursor:pointer;background:color-mix(in oklab,var(--hud) 16%,transparent);color:var(--hud);transition:background var(--motion-fast) var(--ease-standard)}
.nav button:hover{background:color-mix(in oklab,var(--hud) 28%,transparent)}
.nav #next{background:var(--accent);color:var(--accent-on)}
body[data-tone=light] .nav #next{background:var(--hud);color:var(--hud-on)}
.nav svg{width:var(--space-5);height:var(--space-5);fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
/* one-shot entrance: cards build once, the first time they are shown */
.js .rise{opacity:0;transform:translateY(26px);transition:opacity var(--motion-slide) var(--ease-out),transform var(--motion-slide) var(--ease-out);transition-delay:calc(var(--i,0)*70ms)}
.js .seen .rise{opacity:1;transform:none}
.js .eq i{transform:scaleY(0);transform-origin:bottom;transition:transform 620ms var(--ease-out);transition-delay:calc(180ms + var(--i,0)*24ms)}
.js .seen .eq i{transform:none}
@media (prefers-reduced-motion:reduce){.js .rise{transform:none;transition:opacity var(--motion-base) linear;transition-delay:0s}.js .eq i{transform:none;transition:none}#deck{scroll-behavior:auto}}
@media (max-width:860px),(orientation:portrait){
  .slide{grid-template-columns:minmax(0,1fr);align-content:center;gap:clamp(16px,3.2vh,40px)}
  .eq{height:min(24vh,260px)}
  .tiles,.tiles.four{grid-template-columns:repeat(2,minmax(0,1fr))}
  .tiles li:last-child:nth-child(odd){grid-column:1/-1}
  .legend{grid-template-columns:minmax(0,1fr)}
  .pill{padding:0 .7em}.pill b,.tag b{font-size:1em}
  .dots{max-width:min(100%,30vh)}
}
@media (min-width:861px) and (orientation:landscape){.tiles{grid-template-columns:repeat(3,minmax(0,1fr))}.tiles.four{grid-template-columns:repeat(4,minmax(0,1fr))}}
/* stills for sharing: ?still=post is a 4:5 frame and ?still=story a 9:16 one; &card=N picks the card.
   No chrome and nothing animated. The headline sits at the top and the art takes the height that is left. */
.still{--top:calc(var(--pad) + var(--space-3));--foot:var(--pad);--cal:32;--deck-label:2.7vw}
.still.story{--top:24vw;--foot:28vw;--cal:27} /* Instagram draws its own controls over the top and bottom of a story */
.still #deck{counter-reset:card}
.still .hud,.still .hint{display:none}
.still .slide{counter-increment:card;position:relative;height:100vh;grid-template-rows:auto minmax(0,1fr);align-content:normal;padding:var(--top) var(--pad) calc(var(--foot) + var(--space-8))}
.still .slide::before,.still .slide::after{position:absolute;bottom:var(--foot);font-size:var(--text-sm);line-height:1;font-weight:700;text-transform:uppercase;letter-spacing:.14em;opacity:.6}
.still .slide::before{content:"Agentic coding, wrapped THE_YEAR";left:var(--pad)}
.still .slide::after{content:counter(card,decimal-leading-zero) " / N_CARDS";right:var(--pad)}
.still .slide:first-child::before{content:none}
.still .say:only-child{grid-row:1/-1}
.still .title,.still .sub,.still .cap,.still .todo{max-width:none}
.still .quote{font-size:16cqi;max-width:none}
.still .quote.long{font-size:10cqi}
.still .art,.still .tiles{align-self:stretch}
.still .art{display:flex;flex-direction:column;justify-content:center;min-height:0}
.still .eq{flex:1 1 0;height:auto;min-height:0}
.still .rank{flex:1 1 auto;min-height:0;grid-auto-rows:minmax(min-content,17vw);align-content:center}
.still .rank li{padding-block:1.5vw}
.still .tiles{grid-auto-rows:1fr}
.still .tiles b{font-size:6.4vw}
.still .tiles.traits b{font-size:14vw}
.still .gantt{grid-template-rows:repeat(var(--lanes),minmax(0,11vw)) auto;min-height:0}
.still .lane:not(.months){min-height:0}
.still .pill,.still .tag{font-size:var(--deck-body)}
.still .legend{grid-template-columns:repeat(2,minmax(0,1fr))}
.still .dots{max-width:none}
"""

JS = """
(() => {
  const deck = document.getElementById('deck'), slides = [...deck.children];
  const segs = [...document.querySelectorAll('.segs li')], counter = document.getElementById('cur');
  const KEY = 'agentic-wrapped-THE_YEAR:card', calm = matchMedia('(prefers-reduced-motion: reduce)').matches;
  let cur = 0, settle = 0;
  const go = (i, smooth = true) => {
    i = Math.max(0, Math.min(slides.length - 1, i));
    deck.scrollTo({ top: slides[i].offsetTop, behavior: smooth && !calm ? 'smooth' : 'auto' });
  };
  // a still shows its one card and leaves the rest of the deck's behaviour off
  if (document.documentElement.classList.contains('still')) return go((+new URLSearchParams(location.search).get('card') || 1) - 1, false);
  const show = (el, v) => {
    const d = +el.dataset.dec || 0;
    el.textContent = el.dataset.pre + v.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d }) + el.dataset.suf;
  };
  const countUp = el => {
    const to = +el.dataset.to, t0 = performance.now();
    const tick = t => {
      const p = Math.min(1, (t - t0) / 900);
      show(el, to * (1 - Math.pow(1 - p, 3)));
      if (p < 1) requestAnimationFrame(tick); else show(el, to);
    };
    requestAnimationFrame(tick);
  };
  const activate = i => {
    cur = i;
    const s = slides[i];
    document.body.dataset.tone = s.classList.contains('light') ? 'light' : 'dark';
    segs.forEach((g, k) => { g.className = k < i ? 'past' : k === i ? 'now' : ''; });
    counter.textContent = String(i + 1).padStart(2, '0');
    try { localStorage.setItem(KEY, String(i)); } catch (e) {}
    // a card builds once, and only when you stop on it: cards flown past on the way elsewhere stay unplayed
    clearTimeout(settle);
    settle = setTimeout(() => {
      if (cur !== i || s.classList.contains('seen')) return;
      s.classList.add('seen');
      if (!calm) s.querySelectorAll('[data-to]').forEach(countUp);
    }, 140);
  };
  const watch = new IntersectionObserver(es => es.forEach(e => { if (e.isIntersecting) activate(slides.indexOf(e.target)); }), { root: deck, threshold: 0.55 });
  slides.forEach(s => watch.observe(s));
  document.getElementById('next').addEventListener('click', () => go(cur + 1));
  document.getElementById('prev').addEventListener('click', () => go(cur - 1));
  addEventListener('keydown', e => {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    const k = e.key, onControl = e.target.closest && e.target.closest('a,button');
    if ((k === ' ' || k === 'Enter') && onControl) return;
    if (k === ' ' && e.shiftKey) { e.preventDefault(); go(cur - 1); }
    else if (['ArrowDown', 'ArrowRight', 'PageDown', ' ', 'Enter'].includes(k)) { e.preventDefault(); go(cur + 1); }
    else if (['ArrowUp', 'ArrowLeft', 'PageUp'].includes(k)) { e.preventDefault(); go(cur - 1); }
    else if (k === 'Home') { e.preventDefault(); go(0); }
    else if (k === 'End') { e.preventDefault(); go(slides.length - 1); }
  });
  addEventListener('resize', () => go(cur, false));
  let saved = 0;
  try { saved = parseInt(localStorage.getItem(KEY) || '0', 10) || 0; } catch (e) {}
  if (saved > 0 && saved < slides.length) go(saved, false);
})();
"""


def fill(text):
    return text.replace("N_CARDS", f"{len(SLIDES):02d}").replace("THE_YEAR", str(YEAR))


root = re.search(r":root\s*\{.*?\n\}", open(os.path.join(ROOT, "tokens.css"), encoding="utf-8").read(), re.S).group(0)
arrow = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="{}"/></svg>'
page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Agentic Coding Wrapped, {YEAR}</title>
<script>(() => {{ const m = /[?&]still=(post|story)/.exec(location.search); document.documentElement.className = m ? 'still ' + m[1] : 'js'; }})()</script>
<style>
{root}
{fill(CSS)}</style>
</head>
<body data-tone="dark">
<main id="deck">
{chr(10).join(SLIDES)}
</main>
<div class="hud">
  <ol class="segs" aria-hidden="true">{"<li></li>" * len(SLIDES)}</ol>
  <p class="ct"><span id="cur">01</span> / {len(SLIDES):02d}</p>
  <div class="nav">
    <button id="prev" type="button" aria-label="Previous card">{arrow.format("M12 19V5M5 12l7-7 7 7")}</button>
    <button id="next" type="button" aria-label="Next card">{arrow.format("M12 5v14M5 12l7 7 7-7")}</button>
  </div>
</div>
<script>{fill(JS)}</script>
</body>
</html>
"""
out = os.path.join(OUT, "wrapped.html")
open(out, "w", encoding="utf-8").write(page)
print(f"{out}: {len(SLIDES)} cards")

# CSS px per frame, captured at 2x: a 1080x1350 feed post (4:5) and a 1080x1920 story (9:16)
STILLS = {"post": (540, 675), "story": (540, 960)}
# Chrome's screenshot-only build, which Playwright keeps in its cache (macOS first, then Linux). A regular
# Chrome's own `--headless --screenshot` can hang, so it is not used.
SHELLS = [os.path.join(HOME, cache, "ms-playwright", "chromium_headless_shell-*", "*", "*headless*shell")
          for cache in ("Library/Caches", ".cache")]


def stills():
    """Every card as a PNG in both Instagram frames, under out/instagram/<frame>/."""
    shell = os.environ.get("HEADLESS_SHELL") or next(iter(sorted((p for g in SHELLS for p in glob.glob(g)), reverse=True)), None)
    if not shell:
        sys.exit("No headless Chrome found for the pictures. Run `npx playwright install chromium-headless-shell`, "
                 "or point HEADLESS_SHELL at a chrome-headless-shell binary, then run this again.")
    with tempfile.TemporaryDirectory() as tmp:
        def shoot(job):
            kind, i = job
            w, h = STILLS[kind]
            done = subprocess.run([shell, f"--user-data-dir={tmp}/{kind}-{i}", "--hide-scrollbars",
                                   "--force-device-scale-factor=2", f"--window-size={w},{h}",
                                   f"--screenshot={OUT}/instagram/{kind}/{kind}-{i:02d}.png",
                                   f"{Path(out).as_uri()}?still={kind}&card={i}"], capture_output=True, text=True, timeout=120)
            if done.returncode:
                sys.exit(f"{shell} could not take the pictures:\n{done.stderr.strip()[-600:]}")

        for kind in STILLS:
            folder = os.path.join(OUT, "instagram", kind)
            os.makedirs(folder, exist_ok=True)
            for old in glob.glob(os.path.join(folder, "*.png")):  # a shorter deck must not keep last time's extra cards
                os.remove(old)
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(shoot, [(kind, i) for kind in STILLS for i in range(1, len(SLIDES) + 1)]))
    for kind, (w, h) in STILLS.items():
        print(f"{OUT}/instagram/{kind}/: {len(SLIDES)} pictures, {w * 2}x{h * 2}")


if "--stills" in sys.argv:
    stills()
