"""Fleet load: one number for the quota of all enabled accounts, normalised to 1.

Below 1 the measured burn leaves quota unused before the windows reset; above 1
it runs the fleet into its switch lines before they do. ``cswap load`` computes
it from the ``list --json`` rows and its own reading history.

Per window (5h and 7d) and per enabled account:

* the account's LINE is its switch line for that window (``lines.window_line``
  over the account's threshold or ``autoswitch.threshold``, and
  ``autoswitch.weeklyThreshold`` for 7d), so an account held back at 50 %
  counts only up to 50 %;
* its HEADROOM is ``line - pct`` (never below 0);
* when it resets inside the window, it GAINS ``min(pct, line)``: after the
  reset it holds its whole line again.

The BURN is the rise of every enabled account's use per hour over the last
``BURN_WINDOW_S`` of the history this module keeps (``HISTORY_NAME`` in the
cache folder, one line per ``cswap load``, ``KEEP_S`` kept). A drop between two
readings of one account is its reset, and counts as no burn.

The RATIO of a window is the largest share of the headroom the burn uses up
before a reset refills it: checked just before each reset inside the window
(the burn up to then against the headroom plus what earlier resets gained) and
at the window's end, by which every account has reset once, so that check is
the plain weekly (or five-hourly) budget. The load is the larger of the two
windows' ratios; ``window`` names the one that binds.

Pure functions over the JSON rows, plus the history file's read and append.
Nothing here fetches or locks the usage store.
"""

from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path

from claude_swap.lines import window_line
from claude_swap.oauth import FIVE_HOUR_LABEL

SCHEMA_VERSION = 1
HISTORY_NAME = "load-history.jsonl"
BURN_WINDOW_S = 6 * 3600.0
# A burn measured over less than this is no rate yet.
MIN_SPAN_S = 1800.0
KEEP_S = 8 * 3600.0
# A reading older than this is no basis for the load.
STALE_S = 3600.0
# The ratio shown when the burn meets no headroom at all.
RATIO_CAP = 99.0
RESETS_SHOWN = 2

# window -> (JSON key of the row's usage, the lines.py label, its length in s)
WINDOWS = {
    "5h": ("fiveHour", FIVE_HOUR_LABEL, 5 * 3600.0),
    "7d": ("sevenDay", "7d", 7 * 86400.0),
}


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _ts(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.timestamp()


def accounts_of(
    payload: dict, threshold: float, weekly_threshold: float | None
) -> list[dict]:
    """The enabled accounts of a ``list --json`` payload, each with its two
    windows: ``pct``, ``resets`` (epoch s or None) and ``line``, plus the
    reading's ``age`` in seconds. A row without a decision-grade ``usage``
    falls back to its ``lastGoodUsage``; a window the reading lacks is None."""
    out = []
    for row in payload.get("accounts") or []:
        if not isinstance(row, dict) or row.get("disabled"):
            continue
        usage, age = row.get("usage"), row.get("usageAgeSeconds")
        if not isinstance(usage, dict):
            usage, age = row.get("lastGoodUsage"), row.get("lastGoodAgeSeconds")
        usage = usage if isinstance(usage, dict) else {}
        own = _num(row.get("threshold"))
        line_of = own if own is not None else threshold
        account: dict = {"number": row.get("number"), "age": _num(age)}
        for name, (key, label, _length) in WINDOWS.items():
            window = usage.get(key)
            pct = _num(window.get("pct")) if isinstance(window, dict) else None
            account[name] = None if pct is None else {
                "pct": pct,
                "resets": _ts(window.get("resetsAt")),
                "line": window_line(label, line_of, weekly_threshold),
            }
        out.append(account)
    return out


def burn_rate(history: list[dict], window: str, now: float) -> float | None:
    """Points per hour the enabled accounts rose by in the last BURN_WINDOW_S,
    a drop (a reset) counted as none; None while the readings span less than
    MIN_SPAN_S."""
    rows = sorted((
        (at, row)
        for row in history
        if (at := _num(row.get("at"))) is not None and now - BURN_WINDOW_S <= at <= now
    ), key=lambda pair: pair[0])
    if len(rows) < 2 or rows[-1][0] - rows[0][0] < MIN_SPAN_S:
        return None
    last: dict[str, float] = {}
    rise = 0.0
    for _at, row in rows:
        for number, pct in ((row.get(window) or {})).items():
            pct = _num(pct)
            if pct is None:
                continue
            if number in last and pct > last[number]:
                rise += pct - last[number]
            last[number] = pct
    return rise / ((rows[-1][0] - rows[0][0]) / 3600)


def window_ratio(accounts: list[dict], window: str, rate: float, now: float) -> float:
    """The largest share of the headroom the burn uses up before a reset
    refills it (module docstring); RATIO_CAP when it meets none."""
    length = WINDOWS[window][2]
    readings = [a[window] for a in accounts]
    headroom = sum(max(0.0, w["line"] - w["pct"]) for w in readings)
    resets = sorted(
        (w["resets"] - now, min(w["pct"], w["line"]))
        for w in readings
        if w["resets"] is not None and 0 < w["resets"] - now <= length
    )
    worst, gained = 0.0, 0.0
    for after_s, gain in [*resets, (length, 0.0)]:
        need = rate * after_s / 3600
        have = headroom + gained
        if need > 0:
            worst = max(worst, need / have if have > 0 else RATIO_CAP)
        gained += gain
    return min(worst, RATIO_CAP)


def report(accounts: list[dict], history: list[dict], now: float) -> dict:
    """The ``cswap load --json`` document (docs/json-output.md § load)."""
    doc: dict = {"schemaVersion": SCHEMA_VERSION, "load": None, "window": None}
    ages = [a["age"] for a in accounts if a["age"] is not None]
    if ages:
        doc["ageSeconds"] = round(max(ages), 1)
    doc["resets"] = [
        {"number": n, "resetsAt": _iso(at)}
        for at, n in sorted(
            (a["7d"]["resets"], a["number"])
            for a in accounts
            if a["7d"] and a["7d"]["resets"] is not None and a["7d"]["resets"] > now
        )[:RESETS_SHOWN]
    ]
    if not accounts:
        return {**doc, "reason": "no enabled account"}
    unread = [a["number"] for a in accounts if a["5h"] is None or a["7d"] is None or a["age"] is None]
    if unread:
        return {**doc, "reason": f"Account-{unread[0]} has no reading"}
    if max(ages) > STALE_S:
        return {**doc, "reason": "a reading is older than an hour"}
    windows = {}
    for name in WINDOWS:
        rate = burn_rate(history, name, now)
        if rate is None:
            return {**doc, "reason": "burn measured for less than 30 minutes"}
        windows[name] = {
            "ratio": round(window_ratio(accounts, name, rate, now), 2),
            "burnPerHour": round(rate, 2),
            "headroom": round(sum(max(0.0, a[name]["line"] - a[name]["pct"]) for a in accounts), 1),
        }
    binding = max(windows, key=lambda n: windows[n]["ratio"])
    return {**doc, "load": windows[binding]["ratio"], "window": binding, "windows": windows}


def _iso(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def history_row(accounts: list[dict], now: float) -> dict:
    """This run's line: each enabled account's fresh 5h and 7d use."""
    row: dict = {"at": now, "5h": {}, "7d": {}}
    for a in accounts:
        if a["age"] is None or a["age"] > STALE_S:
            continue
        for name in WINDOWS:
            if a[name] is not None:
                row[name][str(a["number"])] = a[name]["pct"]
    return row


def read_history(path: Path) -> list[dict]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    rows = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def append_history(path: Path, history: list[dict], row: dict, now: float) -> list[dict]:
    """Appends ``row``; once lines older than KEEP_S gather, the file is
    rewritten without them (temp file and replace). A write that fails leaves
    the load computed on what was read."""
    kept = [r for r in history if (_num(r.get("at")) or 0.0) > now - KEEP_S]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if len(kept) < len(history):
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            tmp.write_text("".join(json.dumps(r) + "\n" for r in [*kept, row]), encoding="utf-8")
            os.replace(tmp, path)
        else:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row) + "\n")
    except OSError:
        pass
    return [*kept, row]
