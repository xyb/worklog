"""Tests for logs (extracted from the original test_wl.py monolith)."""
import sqlite3
import pytest


def _disp_width(s):
    return sum(2 if ord(c) > 0x7F else 1 for c in s)


class TestLogsLineWidth:
    """flat logs row must fit the terminal width — a wide CJK title used to push
    the body past the edge and wrap to a second line (fixed indent_cols was too small)."""

    def test_flat_logs_row_fits_width_with_cjk_title(self, cli, monkeypatch):
        from worklog import helpers
        monkeypatch.setattr(helpers, "_term_width", lambda: 80)
        cli("add", "标" * 30)          # 30 CJK chars = 60 display cols
        cli("log", "1", "a very long log body to test wrapping" * 4)
        _, out, _ = cli("logs", "today")
        body_lines = [ln for ln in out.splitlines() if ln.strip() and not ln.startswith("(")]
        assert body_lines
        for ln in body_lines:
            assert _disp_width(ln) <= 80, f"line overflowed 80 cols ({_disp_width(ln)}): {ln!r}"


class TestLogs:
    def test_logs_list_all(self, cli):
        cli("add", "a")
        cli("add", "b")
        cli("log", "1", "log A1")
        cli("log", "1", "log A2")
        cli("log", "2", "log B1")
        code, out, _ = cli("logs")
        assert "log A1" in out
        assert "log A2" in out
        assert "log B1" in out

    def test_logs_filter_by_id(self, cli):
        cli("add", "a")
        cli("add", "b")
        cli("log", "1", "log A1")
        cli("log", "2", "log B1")
        code, out, _ = cli("logs", "--id", "1")
        assert "log A1" in out
        assert "log B1" not in out

    def test_logs_group_day(self, cli):
        cli("add", "2026", "--prop", "type.date=year")
        cli("add", "proj", "--para", "project", "-t", "work", "--parent", "1")
        cli("add", "t", "-t", "work", "--parent", "2")
        cli("log", "3", "progressX", "--date", "2026-05-28")
        code, out, _ = cli("logs", "--group", "day", "--since", "2026-05-01")
        assert "2026-05-28" in out  # date header
        assert "work" in out         # bucket
        assert "proj" in out         # project
        assert "progressX" in out

    def test_logs_default_recent_window(self, cli):
        cli("add", "a")
        cli("log", "1", "today log", )                       # default today
        cli("log", "1", "long ago", "--date", "2020-01-01")
        code, out, _ = cli("logs")  # no args = last 7 days
        assert "today log" in out
        assert "long ago" not in out  # outside default window

    def test_logs_since_overrides_window(self, cli):
        cli("add", "a")
        cli("log", "1", "long ago", "--date", "2020-01-01")
        code, out, _ = cli("logs", "--since", "2020-01-01")
        assert "long ago" in out

    def test_logs_period_flags_resolve_window(self, cli):
        # --week/--month/--quarter/--year must resolve to a date range (they were silently
        # ignored — cmd_logs read args.since directly and skipped _resolve_window).
        cli("add", "a")
        cli("log", "1", "q2 log", "--date", "2026-05-15")
        cli("log", "1", "q3 log", "--date", "2026-08-15")
        _, out, _ = cli("logs", "--quarter", "2026-Q2")
        assert "q2 log" in out and "q3 log" not in out
        _, oy, _ = cli("logs", "--year", "2020")
        assert "q2 log" not in oy   # 2020 window excludes 2026 logs

    def test_logs_date_beats_period_window(self, cli):
        # a concrete --date is more specific than a period window; the window must not AND a
        # range onto the day-equality clause (that would make a real day report empty).
        cli("add", "a")
        cli("log", "1", "may log", "--date", "2026-05-15")
        _, out, _ = cli("logs", "--date", "2026-05-15", "--month", "2026-06")
        assert "may log" in out


# --- edge cases / cascade ---


class TestLogsCoverageGaps:
    """cmd_logs gaps: yesterday preset / bad --date / missing id hint / empty window hint /
    brief + by_task date-listing branch."""

    def test_logs_yesterday_preset(self, cli):
        from datetime import date, timedelta
        cli("add", "t1")
        yday = (date.today() - timedelta(days=1)).isoformat()
        cli("log", "1", "y-log", "--date", yday)
        _, out, _ = cli("logs", "yesterday")
        assert "y-log" in out

    def test_logs_invalid_date(self, cli):
        cli("add", "t1")
        code, _, _ = cli("logs", "--date", "garbage")
        assert code != 0

    def test_logs_unknown_id_hint(self, cli):
        _, out, _ = cli("logs", "--id", "9999")
        assert "does not exist" in out

    def test_logs_id_exists_but_empty_window(self, cli):
        cli("add", "t1")  # no log
        _, out, _ = cli("logs", "--id", "1")
        assert "no logs" in out

    def test_logs_empty_window_hint(self, cli):
        from datetime import date, timedelta
        # window from a year ago; nothing there
        old = (date.today() - timedelta(days=400)).isoformat()
        _, out, _ = cli("logs", "--since", old, "--until", old)
        assert "no logs" in out

    def test_logs_by_task_brief_no_body(self, cli):
        """cmd_logs brief + by_task: list each log's date without expanding the body."""
        cli("add", "t1")
        cli("log", "1", "aaaa-body")
        cli("log", "1", "bbbb-body")
        _, out, _ = cli("logs", "--by-task", "--no-body")
        from datetime import date
        today = date.today().isoformat()
        assert "t1" in out
        assert today in out  # date string should appear
        assert "aaaa-body" not in out and "bbbb-body" not in out


class TestLogsJson:
    def test_logs_json_array(self, cli):
        cli("add", "t")
        cli("log", "1", "first"); cli("log", "1", "second")
        import json
        code, out, _ = cli("logs", "--id", "1", "-o", "json")
        d = json.loads(out)
        assert code == 0 and [l["body"] for l in d] == ["first", "second"]
        assert set(d[0].keys()) >= {"id", "node_id", "logged_at", "tag", "body", "node_title"}

    def test_logs_json_empty_is_array(self, cli):
        cli("add", "t")
        import json
        _, out, _ = cli("logs", "--id", "1", "-o", "json")
        assert json.loads(out) == []


# --- log-rendering format (merged from test_log_format.py): tail elision + --log-format ---

class TestLogTailDefault:
    """wl day / wl logs --by-task / wl tree day-activity / wl show timeline:
    logs default to last 3 only (timeline last 5), middle elided; --all-logs/--all-timelines expands all.
    """

    def test_day_default_tail_3(self, cli):
        from datetime import date
        today = date.today().isoformat()
        cli("add", "t1")
        cli("sched", "1", today)
        for i in range(6):
            cli("log", "1", f"log-{i}")
        _, out, _ = cli("day", today)
        assert "log-5" in out and "log-4" in out and "log-3" in out
        assert "log-0" not in out and "log-1" not in out
        assert "3 earlier logs elided" in out

    def test_day_all_logs_full(self, cli):
        from datetime import date
        today = date.today().isoformat()
        cli("add", "t1")
        cli("sched", "1", today)
        for i in range(6):
            cli("log", "1", f"log-{i}")
        _, out, _ = cli("day", today, "--all-logs")
        for i in range(6):
            assert f"log-{i}" in out
        assert "elided" not in out

    def test_day_log_tail_n_override(self, cli):
        from datetime import date
        today = date.today().isoformat()
        cli("add", "t1")
        cli("sched", "1", today)
        for i in range(6):
            cli("log", "1", f"log-{i}")
        _, out, _ = cli("day", today, "--log-tail", "1")
        assert "log-5" in out
        assert "log-4" not in out
        assert "5 earlier logs elided" in out

    def test_logs_by_task_default_tail_3(self, cli):
        from datetime import date
        today = date.today().isoformat()
        cli("add", "t1")
        for i in range(5):
            cli("log", "1", f"x{i}")
        _, out, _ = cli("logs", "--by-task", "--date", today)
        assert "showing last 3" in out
        assert "x4" in out and "x3" in out and "x2" in out
        assert "x0" not in out

    def test_logs_all_logs(self, cli):
        from datetime import date
        today = date.today().isoformat()
        cli("add", "t1")
        for i in range(5):
            cli("log", "1", f"x{i}")
        _, out, _ = cli("logs", "--by-task", "--date", today, "--all-logs")
        for i in range(5):
            assert f"x{i}" in out
        assert "showing last" not in out

    def test_show_timeline_default_tail_5(self, cli):
        cli("add", "t1")
        for i in range(10):
            cli("log", "1", f"e{i}")
        _, out, _ = cli("show", "1")
        # 10 logs + 1 created = 11 events; default tail=5, 6 elided
        assert "showing last 5" in out
        assert "e9" in out and "e5" in out
        assert "e0" not in out

    def test_show_all_timelines(self, cli):
        cli("add", "t1")
        for i in range(10):
            cli("log", "1", f"e{i}")
        _, out, _ = cli("show", "1", "--all-timelines")
        for i in range(10):
            assert f"e{i}" in out
        assert "elided" not in out


class TestLogFormatOneline:
    """global --log-format {oneline,full}: default oneline truncates log body by terminal width; full expands.
    Unified across wl day / wl tree / wl logs / wl show."""

    LONG_BODY = "x" * 200  # 200 chars exceeds any reasonable terminal width

    def test_truncate_helper_oneline_default(self):
        from worklog import cli as wl
        out = wl._truncate_log_body(self.LONG_BODY, indent_cols=10, full=False)
        assert out.endswith("…")
        assert len(out) < 200

    def test_truncate_helper_full(self):
        from worklog import cli as wl
        out = wl._truncate_log_body(self.LONG_BODY, indent_cols=10, full=True)
        assert out == self.LONG_BODY

    def test_truncate_helper_short_body_unchanged(self):
        from worklog import cli as wl
        assert wl._truncate_log_body("short", 10, full=False) == "short"

    def test_log_full_helper(self):
        from worklog import cli as wl
        from types import SimpleNamespace
        assert wl._log_full(SimpleNamespace(log_format="full")) is True
        assert wl._log_full(SimpleNamespace(log_format="oneline")) is False
        assert wl._log_full(SimpleNamespace()) is False  # missing attr defaults to False

    def test_day_oneline_truncates(self, cli):
        from datetime import date
        today = date.today().isoformat()
        cli("add", "t1")
        cli("sched", "1", today)
        cli("log", "1", self.LONG_BODY)
        _, out, _ = cli("day", today)
        # after body truncation there should be no run of 200 x's
        assert self.LONG_BODY not in out
        assert "…" in out

    def test_day_full_keeps_body(self, cli):
        from datetime import date
        today = date.today().isoformat()
        cli("add", "t1")
        cli("sched", "1", today)
        cli("log", "1", self.LONG_BODY)
        _, out, _ = cli("--log-format", "full", "day", today)
        assert self.LONG_BODY in out

    def test_logs_by_task_oneline(self, cli):
        cli("add", "t1")
        cli("log", "1", self.LONG_BODY)
        _, out, _ = cli("logs", "--by-task", "today")
        assert self.LONG_BODY not in out
        assert "…" in out

    def test_logs_by_task_full(self, cli):
        cli("add", "t1")
        cli("log", "1", self.LONG_BODY)
        _, out, _ = cli("--log-format", "full", "logs", "--by-task", "today")
        assert self.LONG_BODY in out

    def test_show_timeline_oneline(self, cli):
        cli("add", "t1")
        cli("log", "1", self.LONG_BODY)
        _, out, _ = cli("show", "1")
        assert self.LONG_BODY not in out
        assert "…" in out

    def test_show_timeline_full(self, cli):
        cli("add", "t1")
        cli("log", "1", self.LONG_BODY)
        _, out, _ = cli("--log-format", "full", "show", "1")
        assert self.LONG_BODY in out

    def test_invalid_log_format_rejected(self, cli):
        import pytest
        with pytest.raises(SystemExit):
            cli("--log-format", "garbage", "day")


# --- relog by #L id + logs recent preset (from test_ux) ---

class TestUnstubbedHelpers:
    """additional unit/edge cases to improve overall coverage."""

    def test_relog_log_id_with_hash_L_prefix(self, cli):
        cli("add", "t1")
        cli("log", "1", "old")
        cli("relog", "#L1", "new")
        _, show, _ = cli("show", "1")
        assert "new" in show

    def test_logs_recent_preset(self, cli):
        cli("add", "t1")
        cli("log", "1", "x")
        _, out, _ = cli("logs", "recent")
        from datetime import date
        assert date.today().isoformat() in out


# --- short flags -d/-n on log/logs/tick/recap (from test_ux) ---

class TestShortFlags:
    """single-letter short flags for high-frequency args (-d/--date, -n/--note)."""

    def test_log_dash_d_date(self, cli, tmp_db):
        from worklog import timeutil as _tu
        cli("add", "t")
        cli("log", "1", "backfilled", "-d", "2026-06-01")
        con = tmp_db.db_connect()
        row = con.execute("SELECT logged_at FROM log WHERE node_id=1 AND deleted_at IS NULL").fetchone()
        # `-d` anchors the log to the given LOCAL day. Assert the LOCAL day, not the raw UTC
        # prefix — the stored instant is `2026-06-01 <local-now>` in UTC, which is the PREVIOUS
        # UTC date for the tz-offset window around local midnight (the exact off-by-a-day that
        # timeutil.local_day_of exists to avoid). The old `startswith` flaked there.
        assert _tu.local_day_of(row[0]) == "2026-06-01"

    def test_logs_dash_d_date(self, cli):
        cli("add", "t")
        cli("log", "1", "x", "-d", "2026-06-01")
        _, out, _ = cli("logs", "-d", "2026-06-01")
        assert "backfilled" in out or "x" in out

    def test_tick_dash_n_note(self, cli, tmp_db):
        cli("add", "h", "--prop", "type.habit=true")
        cli("tick", "1", "-n", "6 pullups")
        con = tmp_db.db_connect()
        bodies = [r[0] for r in con.execute("SELECT body FROM log WHERE node_id=1 AND deleted_at IS NULL")]
        assert "6 pullups" in bodies

    def test_recap_dash_d_date(self, cli):
        cli("recap", "-d", "2026-06-01", "past recap")
        _, out, _ = cli("recap", "-d", "2026-06-01")
        assert "past recap" in out


class TestLogsCompactMachine:
    """Explicit `--compact` mode on `wl logs`: enforces --tail/--limit/--no-body across
    JSON/JSONL/TOON, stable (logged_at, id) ordering, total + next pagination, and keeps
    legacy default JSON array unchanged."""

    def test_compact_tail_no_body_and_formats(self, cli):
        import json
        cli("add", "task alpha")
        for i in range(1, 7):
            cli("log", "1", f"entry {i} " + ("body " * 30), "--date", f"2026-06-{i:02d}", "--keep-status")
        # Legacy JSON ignores --tail and returns plain list of all 6
        code_old, out_old, _ = cli("-o", "json", "logs", "--id", "1", "--tail", "2")
        assert code_old == 0
        old_rows = json.loads(out_old)
        assert isinstance(old_rows, list) and len(old_rows) == 6

        # Compact JSON honours --tail 2 and --no-body, returns pagination envelope
        code_c, out_c, _ = cli("-o", "json", "logs", "--id", "1", "--compact", "--tail", "2", "--no-body")
        assert code_c == 0
        data = json.loads(out_c)
        assert data["total"] == 6
        assert data["shown"] == 2
        assert data["omitted"] == 4
        assert len(data["items"]) == 2
        assert all("body" not in item for item in data["items"])
        # Last 2 logs in stable chronological order (entry 5 then entry 6)
        assert data["items"][0]["id"] < data["items"][1]["id"]
        assert data["items"][1]["full_cmd"] == f"wl log show L{data['items'][1]['id']}"
        # Expand exact log
        code_s, out_s, _ = cli("log", "show", f"L{data['items'][1]['id']}")
        assert code_s == 0 and "entry 6" in out_s

        # JSONL and TOON also honour --compact
        code_jl, out_jl, _ = cli("-o", "jsonl", "logs", "--id", "1", "--compact", "--tail", "2", "--no-body")
        assert code_jl == 0
        assert json.loads(out_jl.strip())["total"] == 6
        code_t, out_t, _ = cli("-o", "toon", "logs", "--id", "1", "--compact", "--tail", "2", "--no-body")
        assert code_t == 0 and "total: 6" in out_t

    def test_compact_limit_offset_and_zero_results(self, cli):
        import json
        cli("add", "task beta")
        for i in range(1, 6):
            cli("log", "1", f"step {i}", "--date", f"2026-06-{i:02d}", "--keep-status")
        # Page 1: limit 2, offset 0 -> next_offset 2
        _, p1_out, _ = cli("-o", "json", "logs", "--id", "1", "--compact", "--limit", "2", "--offset", "0")
        p1 = json.loads(p1_out)
        assert p1["total"] == 5 and p1["shown"] == 2 and p1["next_offset"] == 2
        # Page 2: limit 2, offset 2 -> next_offset 4
        _, p2_out, _ = cli("-o", "json", "logs", "--id", "1", "--compact", "--limit", "2", "--offset", "2")
        p2 = json.loads(p2_out)
        assert p2["shown"] == 2 and p2["next_offset"] == 4
        # No overlap between pages
        assert {x["id"] for x in p1["items"]}.isdisjoint({x["id"] for x in p2["items"]})
        # Zero results
        _, z_out, _ = cli("-o", "json", "logs", "--id", "1", "--match", "nonexistent", "--compact")
        z = json.loads(z_out)
        assert z["total"] == 0 and z["items"] == [] and z["next_offset"] is None

    def test_compact_default_limit_10_and_explicit_limit_0_and_legacy_unchanged(self, cli):
        import json
        cli("add", "task long")
        for i in range(1, 13):
            assert cli("log", "1", f"long entry {i} " + ("x" * 1024), "--keep-status")[0] == 0

        # Legacy non-compact JSON still returns all 12 as a plain list
        code_legacy, out_legacy, _ = cli("-o", "json", "logs", "--id", "1")
        assert code_legacy == 0
        legacy = json.loads(out_legacy)
        assert isinstance(legacy, list) and len(legacy) == 12

        # Bare --compact defaults to 10 items with stable next_offset
        code1, out1, _ = cli("-o", "json", "logs", "--id", "1", "--compact")
        assert code1 == 0
        p1 = json.loads(out1)
        assert p1["total"] == 12 and p1["shown"] == 10 and p1["omitted"] == 2
        assert p1["offset"] == 0 and p1["next_offset"] == 10

        # Next page via --offset 10 returns remaining 2 with no overlap
        code2, out2, _ = cli("-o", "json", "logs", "--id", "1", "--compact", "--offset", "10")
        assert code2 == 0
        p2 = json.loads(out2)
        assert p2["total"] == 12 and p2["shown"] == 2 and p2["omitted"] == 10
        assert p2["offset"] == 10 and p2["next_offset"] is None
        ids1 = [x["id"] for x in p1["items"]]
        ids2 = [x["id"] for x in p2["items"]]
        assert ids1 + ids2 == [row["id"] for row in legacy]
        assert [item["body"] for item in p1["items"]] == [row["body"] for row in legacy[:10]]
        code, brief, _ = cli("-o", "json", "logs", "--id", "1", "--compact", "--no-body")
        assert code == 0
        items = json.loads(brief)["items"]
        assert [item["id"] for item in items] == ids1 and all("body" not in item for item in items)
        assert len(out1.encode()) < len(out_legacy.encode())
        assert len(brief.encode()) * 4 < len(out_legacy.encode())

        # Explicit --limit 0 returns all 12
        code_all, out_all, _ = cli("-o", "json", "logs", "--id", "1", "--compact", "--limit", "0")
        assert code_all == 0
        all_data = json.loads(out_all)
        assert all_data["total"] == 12 and all_data["shown"] == 12
        assert all_data["omitted"] == 0 and all_data["next_offset"] is None

    def test_compact_tail_rejects_limit_or_offset_and_tail_zero(self, cli):
        import json
        cli("add", "task tail")
        for i in range(1, 6):
            cli("log", "1", f"entry {i}", "--date", f"2026-06-{i:02d}", "--keep-status")

        # --tail cannot be combined with --limit or --offset
        c1, _, e1 = cli("-o", "json", "logs", "--id", "1", "--compact", "--tail", "3", "--limit", "2")
        assert c1 != 0 and "--tail" in e1
        c2, _, e2 = cli("-o", "json", "logs", "--id", "1", "--compact", "--tail", "3", "--offset", "1")
        assert c2 != 0 and "--tail" in e2
        c3, _, e3 = cli("-o", "json", "logs", "--id", "1", "--compact", "--tail", "3", "--offset", "0")
        assert c3 != 0 and "--tail" in e3

        # --tail 0 returns empty items without falling through to full list
        c0, out0, _ = cli("-o", "json", "logs", "--id", "1", "--compact", "--tail", "0")
        assert c0 == 0
        d0 = json.loads(out0)
        assert d0["total"] == 5 and d0["shown"] == 0 and d0["omitted"] == 5 and d0["next_offset"] is None

    def test_compact_sql_fast_path_and_no_body(self, cli, monkeypatch):
        import json
        from worklog import cli as wl_cli
        cli("add", "task sql")
        for i in range(1, 6):
            cli("log", "1", f"secret-body-{i}", "--date", f"2026-06-{i:02d}", "--keep-status")

        traced = []
        orig_connect = wl_cli.db_connect

        def traced_connect(*a, **kw):
            c = orig_connect(*a, **kw)
            c.set_trace_callback(traced.append)
            return c

        monkeypatch.setattr(wl_cli, "db_connect", traced_connect)

        # Forward pagination with --no-body uses SQL COUNT + LIMIT/OFFSET and skips log.body
        code, out, _ = cli("-o", "json", "logs", "--id", "1", "--compact", "--no-body", "--limit", "2", "--offset", "1")
        assert code == 0
        data = json.loads(out)
        assert data["total"] == 5 and data["shown"] == 2 and data["next_offset"] == 3
        assert any("SELECT COUNT(*)" in q for q in traced)
        assert any("LIMIT" in q and "OFFSET" in q for q in traced)
        assert all("log.body" not in q for q in traced)

        # --tail with --no-body uses SQL COUNT + DESC LIMIT and restores ascending order
        traced.clear()
        code_t, out_t, _ = cli("-o", "json", "logs", "--id", "1", "--compact", "--no-body", "--tail", "2")
        assert code_t == 0
        dt = json.loads(out_t)
        assert dt["total"] == 5 and dt["shown"] == 2 and dt["offset"] == 3 and dt["next_offset"] is None
        assert dt["items"][0]["id"] < dt["items"][1]["id"]
        assert any("SELECT COUNT(*)" in q for q in traced)
        assert any("ORDER BY log.logged_at DESC, log.id DESC LIMIT" in q for q in traced)
        assert all("log.body" not in q for q in traced)

    def test_compact_complex_filter_casefold_and_tag(self, cli):
        import json
        cli("add", "task one", "-t", "alpha")
        cli("add", "task two", "-t", "beta")
        cli("log", "1", "Straße alpha 1", "--date", "2026-06-01", "--keep-status")
        cli("log", "1", "STRASSE alpha 2", "--date", "2026-06-02", "--keep-status")
        cli("log", "1", "other alpha 3", "--date", "2026-06-03", "--keep-status")
        cli("log", "2", "Straße beta 1", "--date", "2026-06-04", "--keep-status")

        # --match casefold + --tag node filter keeps accurate total and pagination
        code, out, _ = cli("-o", "json", "logs", "--tag", "alpha", "--match", "strasse", "--compact", "--limit", "1", "--offset", "0")
        assert code == 0
        data = json.loads(out)
        assert data["total"] == 2 and data["shown"] == 1 and data["omitted"] == 1 and data["next_offset"] == 1
        assert "Straße alpha 1" in data["items"][0]["body"]

    def test_compact_color_always_escapes_markup_in_body(self, cli):
        """Real Rich color output renders literal [/] and Rich tags in compact log bodies."""
        import re
        title = "Task [/] [cyan]title[/cyan]"
        body = "Note with [/] and [bold]tag[/bold] inside"
        cli("add", title)
        cli("log", "1", body, "--date", "2026-06-18", "--keep-status")

        code, out, err = cli("--color", "always", "logs", "--id", "1", "--compact")
        assert code == 0, f"unexpected error: {err}"
        assert "\x1b[" in out  # real Rich ANSI color output
        plain = re.sub(r"\x1b\[[0-9;]*m", "", out)
        assert title in plain
        assert body in plain



class TestLogsLimitAndIdTail:
    """--limit cap + --id --tail (from test_ux)"""
    def test_logs_limit(self, cli):
        cli("add", "t1")
        for i in range(20):
            cli("log", "1", f"log {i}")
        _, out, _ = cli("logs", "--since", "1970-01-01", "--limit", "5")
        assert "showing 5/20" in out

    def test_logs_id_tail_single_task(self, cli):
        """wl logs --id N --tail K: tail also takes effect in single-task mode, no need for --by-task"""
        cli("add", "t1")
        for i in range(7):
            cli("log", "1", f"e{i}")
        _, out, _ = cli("logs", "--id", "1", "--tail", "3")
        # should return last 3 + display omission hint
        assert "e6" in out and "e5" in out and "e4" in out
        assert "e0" not in out and "e1" not in out
        assert "showing last 3" in out or "elided" in out



class TestLogsDateWords:
    """logs --date today/yesterday alias + week preset + by-task tail0 + case-insensitive (from test_ux)"""
    def test_logs_date_today_alias(self, cli):
        cli("add", "t1")
        cli("log", "1", "today thing")
        _, out, _ = cli("logs", "--date", "today")
        assert "today thing" in out

    def test_logs_date_yesterday_alias(self, cli):
        cli("add", "t1")
        cli("log", "1", "yesterday thing", "--date", "yesterday")
        _, out, _ = cli("logs", "--date", "yesterday")
        assert "yesterday thing" in out

    def test_logs_preset_week(self, cli):
        cli("add", "t1")
        cli("log", "1", "this week's items")
        _, out, _ = cli("logs", "week")
        assert "this week's items" in out

    def test_logs_by_task_tail_zero(self, cli):
        """tail 0 = show header only, no expansion (edge-case bug fix for Python lst[-0:] = full list)"""
        cli("add", "t1")
        cli("log", "1", "a")
        cli("log", "1", "b")
        _, out, _ = cli("logs", "--since", "1970-01-01", "--by-task", "--tail", "0")
        assert "#1" in out
        assert "2 total" in out
        assert "[" not in out.split("\n")[1] if len(out.split("\n")) > 1 else True
        # body not expanded; strip header words then check
        cleaned = out.replace("'t1'", "").replace("total", "").replace("last", "")
        assert "a" not in cleaned
        assert "b" not in cleaned

    def test_date_case_insensitive(self, cli):
        cli("add", "t1")
        cli("log", "1", "today thing")
        _, out, _ = cli("day", "TODAY")
        assert "today thing" in out
        _, out2, _ = cli("day", "Yesterday")
        # "Yesterday" should resolve successfully (no error even with no content)
        assert "✗" not in out2



def test_compact_rejects_grouping(cli):
    """A global page must never masquerade as a per-task or daily tail."""
    for flags in (('--by-task',), ('--group', 'day')):
        args = ('logs', '--tail', '2', *flags)
        assert cli(*args)[0] == 0
        code, _, error = cli(*args, '--compact')
        assert code and '--compact' in error and flags[0] in error
