#!/usr/bin/env python3
"""One command: read what your coding agents left on this machine, and turn the year into a deck.

    python3 run.py                 # this year (in January: the year that just ended)
    python3 run.py --year 2025     # another year
    python3 run.py --stills        # also save every card as a picture for Instagram
    python3 run.py --skip-ingest   # reuse what was read last time; only redo the numbers and the deck

Everything stays on your machine. The one thing fetched is a public price list (models.dev), and only when
opencode has not already cached it.
"""
import argparse
import glob
import os
import subprocess
import sys
import webbrowser
from pathlib import Path

parser = argparse.ArgumentParser(description="Your year with the coding agents, as a Wrapped-style deck.")
parser.add_argument("--year", type=int, help="the year to wrap (default: this year, or last year during January)")
parser.add_argument("--stills", action="store_true", help="also save every card as a PNG, sized for Instagram")
parser.add_argument("--skip-ingest", action="store_true", help="reuse the transcripts read last time")
parser.add_argument("--no-open", action="store_true", help="do not open the deck in a browser at the end")
args = parser.parse_args()
if args.year:
    os.environ["WRAPPED_YEAR"] = str(args.year)

from common import HOME, OUT, ROOT, YEAR, drop  # noqa: E402  (reads WRAPPED_YEAR, so it comes after --year)

# One reader per tool: what it writes (out/src_<key>.sqlite) and how it is started. A reader whose tool has left
# nothing on this machine says so in one line and writes nothing. readers/omp.py is not here: it runs inside omp.
READERS = {"claude": ["readers.claude"], "codex": ["readers.codex"], "opencode": ["readers.opencode"],
           "kilo": ["readers.opencode", "--kilo"], "kimi": ["readers.kimi"], "antigravity": ["readers.antigravity"],
           "gemini": ["readers.gemini"], "copilot": ["readers.copilot"], "cursor": ["readers.cursor"],
           "cline": ["readers.cline"], "aider": ["readers.aider"], "droid": ["readers.droid"]}


def step(title, script, *extra):
    print(f"\n== {title}", flush=True)
    done = subprocess.run([sys.executable, os.path.join(ROOT, script), *extra])
    if done.returncode:
        sys.exit(done.returncode)


failed = []
if not args.skip_ingest:
    print("\n== Reading what each tool left on this machine", flush=True)
    for key, command in READERS.items():
        if subprocess.run([sys.executable, "-m", *command], cwd=ROOT).returncode:
            drop(key)  # whatever it wrote before it failed is incomplete
            failed.append(key)
            print(f"!! The {key} reader failed, so that tool is left out. The rest carries on.", flush=True)
if os.path.isdir(os.path.join(HOME, ".omp")) and not os.path.exists(os.path.join(OUT, "src_omp.sqlite")):
    print("\nomp is installed but has not been read. That step runs inside omp: see the top of readers/omp.py.")
if not glob.glob(os.path.join(OUT, "src_*.sqlite")):
    sys.exit("\nNo transcripts found: none of the tools this reads has left anything on this machine where it "
             "was expected. The README lists the tools and the folders.")
step("Putting it together", "build.py")
step(f"Counting {YEAR}", "metrics.py")
step("Drawing the deck", "wrapped.py", *(["--stills"] if args.stills else []))
deck = os.path.join(OUT, "wrapped.html")
print(f"\nDone: {deck}")
if failed:
    print(f"Left out, because the reader failed: {', '.join(failed)}. The error is further up; please report it.")
if not args.no_open:
    webbrowser.open(Path(deck).as_uri())
