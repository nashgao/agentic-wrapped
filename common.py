"""Shared settings for every step: the year being wrapped and where the working files go.

    WRAPPED_YEAR=2025 python3 run.py        # another year
    WRAPPED_OUT=/somewhere python3 run.py   # another output folder (default: ./out)

All times are local: this machine's time zone, daylight saving included. Set TZ to use another one.
"""
import os
from datetime import date, datetime, timedelta

HOME = os.path.expanduser("~")
ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.abspath(os.environ.get("WRAPPED_OUT") or os.path.join(ROOT, "out"))
# In January the year you want is almost always the one that just ended.
YEAR = int(os.environ.get("WRAPPED_YEAR") or (date.today() - timedelta(days=31)).year)
Y0 = int(datetime(YEAR, 1, 1).timestamp() * 1000)       # the year starts here, in unix ms
Y1 = int(datetime(YEAR + 1, 1, 1).timestamp() * 1000)   # and ends just before here
os.makedirs(OUT, exist_ok=True)
