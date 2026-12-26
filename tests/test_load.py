"""cswap load: the fleet's quota load normalised to 1 (load.py)."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from claude_swap import load

NOW = datetime(2026, 12, 20, 22, 0, tzinfo=timezone.utc).timestamp()
H = 3600.0


def iso(hours: float) -> str:
    return datetime.fromtimestamp(NOW + hours * H, tz=timezone.utc).isoformat()


def row(number, seven, five=0.0, *, seven_reset=100.0, five_reset=3.0, age=60.0, threshold=None, disabled=False):
    r = {
        "number": number,
        "usage": {
            "fiveHour": {"pct": five, "resetsAt": iso(five_reset)},
            "sevenDay": {"pct": seven, "resetsAt": iso(seven_reset)},
        },
        "usageAgeSeconds": age,
    }
    if threshold is not None:
        r["threshold"] = threshold
    if disabled:
        r["disabled"] = True
    return r


def accounts(*rows, threshold=100.0, weekly=None):
    return load.accounts_of({"accounts": list(rows)}, threshold, weekly)


def history(per_hour: dict, hours: int = 6, window: str = "7d", start: float = 0.0) -> list:
    """Readings rising by `per_hour` points per account each hour, over `hours`."""
    other = "5h" if window == "7d" else "7d"
    return [
        {"at": NOW - h * H, window: {str(n): start + rate * (hours - h) for n, rate in per_hour.items()}, other: {}}
        for h in range(hours, -1, -1)
    ]


def test_below_one_when_the_burn_fits_the_headroom():
    fleet = accounts(row(1, 20), row(2, 40))  # 80 + 60 points of headroom
    doc = load.report(fleet, history({1: 0.2}) + history({1: 0.0}, window="5h"), NOW)
    assert doc["window"] == "7d"
    assert 0 < doc["load"] < 1


def test_above_one_when_the_burn_outruns_the_headroom():
    fleet = accounts(row(1, 90), row(2, 95))  # 15 points, the resets 100 h away
    assert load.window_ratio(fleet, "7d", 1.0, NOW) == pytest.approx(100 / 15, abs=0.01)


def test_a_reset_inside_the_window_refills_the_headroom():
    late = accounts(row(1, 90, seven_reset=150))
    soon = accounts(row(1, 90, seven_reset=5))
    assert load.window_ratio(late, "7d", 1.0, NOW) == pytest.approx(15.0)
    # Refilled after 5 h, the 10 points need last 5 h; the week's end asks 168 of the whole 100.
    assert load.window_ratio(soon, "7d", 1.0, NOW) == pytest.approx(1.68)


def test_a_switch_line_counts_the_account_only_up_to_it():
    held = accounts(row(3, 60, seven_reset=200, threshold=70))
    free = accounts(row(3, 60, seven_reset=200))
    assert load.window_ratio(held, "7d", 0.05, NOW) == pytest.approx(0.05 * 168 / 10)
    assert load.window_ratio(free, "7d", 0.05, NOW) == pytest.approx(0.05 * 168 / 40)
    # The weekly line governs the 7d window once it is set.
    weekly = accounts(row(3, 60, seven_reset=200), weekly=80)
    assert weekly[0]["7d"]["line"] == 80 and weekly[0]["5h"]["line"] == 100


def test_a_disabled_account_holds_no_headroom():
    fleet = accounts(row(1, 99), row(2, 0, disabled=True))
    assert [a["number"] for a in fleet] == [1]
    assert load.window_ratio(fleet, "7d", 0.5, NOW) > 1


def test_the_5h_window_binds_when_it_runs_out_first():
    fleet = accounts(row(1, 10, five=95, five_reset=4))
    doc = load.report(fleet, history({1: 2.0}, window="5h", start=80) + history({1: 0.0}), NOW)
    assert doc["window"] == "5h" and doc["load"] > 1


def test_a_reset_drop_is_no_burn():
    rows = [{"at": NOW - 2 * H, "7d": {"1": 50}}, {"at": NOW - H, "7d": {"1": 2}}, {"at": NOW, "7d": {"1": 4}}]
    assert load.burn_rate(rows, "7d", NOW) == pytest.approx(1.0)


def test_a_missing_or_stale_reading_gives_no_load():
    unread = load.accounts_of({"accounts": [{"number": 5, "usage": None}]}, 90, None)
    assert load.report(unread, history({5: 1}), NOW)["reason"] == "Account-5 has no reading"
    stale = load.report(accounts(row(1, 20, age=7200)), history({1: 1}), NOW)
    assert stale["load"] is None and stale["ageSeconds"] == 7200
    short = load.report(accounts(row(1, 20)), history({1: 1}, hours=0), NOW)
    assert short["load"] is None and "30 minutes" in short["reason"]


def test_a_row_without_decision_usage_falls_back_to_last_good():
    r = {"number": 2, "usage": None, "lastGoodUsage": row(2, 30)["usage"], "lastGoodAgeSeconds": 900}
    (a,) = load.accounts_of({"accounts": [r]}, 90, None)
    assert a["7d"]["pct"] == 30 and a["age"] == 900


def test_the_next_weekly_resets_soonest_first():
    fleet = accounts(row(4, 50, seven_reset=32), row(14, 5, seven_reset=150), row(9, 0, seven_reset=1, disabled=True), row(2, 1, seven_reset=60))
    assert load.report(fleet, [], NOW)["resets"] == [
        {"number": 4, "resetsAt": "2026-12-22T06:00:00Z"},
        {"number": 2, "resetsAt": "2026-12-23T10:00:00Z"},
    ]


def test_history_keeps_fresh_readings_and_drops_old_lines(tmp_path):
    fleet = accounts(row(1, 20, five=3), row(2, 5, age=9000))
    line = load.history_row(fleet, NOW)
    assert line == {
        "at": NOW, "5h": {"1": 3}, "7d": {"1": 20},
        "resets": {"5h": {"1": NOW + 3 * H}, "7d": {"1": NOW + 100 * H}},
    }
    path = tmp_path / "cache" / load.HISTORY_NAME
    path.parent.mkdir()
    path.write_text(json.dumps({"at": NOW - 9 * H, "7d": {}}) + "\n")
    kept = load.append_history(path, load.read_history(path), line, NOW)
    assert kept == [line] and load.read_history(path) == [line]
    load.append_history(path, kept, line, NOW)
    assert len(load.read_history(path)) == 2


def test_load_command_json(tmp_path, monkeypatch, capsys):
    from claude_swap import cli

    class Stub:
        backup_dir = tmp_path

        def list_accounts(self, json_output=False):
            assert json_output
            return {"accounts": [row(1, 20)]}

    monkeypatch.setattr(cli, "ClaudeAccountSwitcher", Stub)
    cli._load_command(["--json"])
    doc = json.loads(capsys.readouterr().out)
    assert doc["schemaVersion"] == 1 and doc["load"] is None and doc["reason"].startswith("burn measured")
    assert (tmp_path / "cache" / load.HISTORY_NAME).is_file()


# Minutes before NOW and the 7d use of one account, as `cswap load` recorded
# them: two readings of 18 between readings of 65, twice.
DIPS = [(125, 65), (94, 65), (92, 18), (91, 18), (89, 65), (28, 65), (27, 65), (26, 18), (25, 65), (0, 65)]


def readings(points, resets=None):
    rows = []
    for i, (minutes, pct) in enumerate(points):
        r = {"at": NOW - minutes * 60, "7d": {"6": pct}}
        if resets is not None:
            r["resets"] = {"7d": {"6": resets[i]}}
        rows.append(r)
    return rows


def test_a_dip_that_jumps_back_is_no_burn():
    assert load.burn_rate(readings(DIPS), "7d", NOW) == 0


def test_use_beside_a_dip_still_counts():
    rose = [(m, pct + 1 if m <= 25 else pct) for m, pct in DIPS]
    assert load.burn_rate(readings(rose), "7d", NOW) == pytest.approx(1 / (125 / 60))


def test_use_after_a_reset_counts_even_past_the_old_level():
    slow = [(120, 10), (100, 0), (60, 6), (0, 12)]
    assert load.burn_rate(readings(slow), "7d", NOW) == pytest.approx(6.0)
    # Back at the old level within minutes, but in a window that resets later.
    fast = [(60, 10), (10, 0), (5, 10), (0, 12)]
    later = [NOW, NOW + 5 * H, NOW + 5 * H, NOW + 5 * H]
    assert load.burn_rate(readings(fast, later), "7d", NOW) == pytest.approx(12.0)
    same = [NOW + H, NOW + 9 * H, NOW + H + 0.4, NOW + H]
    assert load.burn_rate(readings(fast, same), "7d", NOW) == pytest.approx(2.0)
