"""Tests for day (extracted from the original test_wl.py monolith)."""
import sqlite3
import pytest


class TestDay:
    """cmd_day driven by log dates: bucket(work/personal) → project/priority/plan-status → task → log"""

    def _seed(self, cli, date="2026-05-28"):
        cli("add", "2026", "--prop", "type.date=year")                                          # 1
        cli("add", "2026-05", "--prop", "type.date=month", "--parent", "1")                     # 2
        cli("add", "biz aggregation", "--para", "project", "-t", "work", "--parent", "2")     # 3
        cli("add", "czbooks", "--para", "project", "-t", "personal", "--parent", "2")  # 4
        cli("add", "agg taskA", "-p", "A", "-t", "work", "--parent", "3")     # 5
        cli("add", "crawler taskB", "-p", "C", "-t", "personal", "--parent", "4")  # 6
        cli("done", "5")
        cli("log", "5", "aggregated progress", "--date", date)
        cli("log", "6", "crawler progress", "--date", date)

    def test_day_groups_by_bucket_and_project(self, cli):
        self._seed(cli)
        code, out, _ = cli("day", "2026-05-28", "--by", "project")
        assert code == 0
        assert "work" in out and "personal" in out
        assert "biz aggregation" in out and "czbooks" in out
        assert "aggregated progress" in out and "crawler progress" in out
        assert "#5" in out and "#6" in out

    def test_day_default_by_plan(self, cli):
        # default --by plan: tasks not scheduled that day → unplanned (no separate
        # "(untagged)" bucket — that migration-era distinction was merged away)
        self._seed(cli)
        code, out, _ = cli("day", "2026-05-28")
        assert code == 0
        assert "unplanned" in out
        assert "untagged" not in out  # the misleading label is gone
        assert "aggregated progress" in out and "crawler progress" in out

    def test_day_stats_line(self, cli):
        self._seed(cli)
        code, out, _ = cli("day", "2026-05-28")
        assert "2 tasks with progress" in out  # 2/2
        assert "DONE 1" in out

    def test_day_default_today(self, cli):
        from datetime import date
        today = date.today().isoformat()
        self._seed(cli, date=today)
        code, out, _ = cli("day")  # no date arg = today
        assert code == 0
        assert today in out
        assert "aggregated progress" in out

    def test_day_header_shows_node_id(self, cli):
        import json
        cli("goal", "ship it")          # creates today's day node + a goal
        nid = json.loads(cli("day", "-o", "json")[1])["node_id"]
        assert nid
        _, out, _ = cli("day")
        assert f"#{nid}" in out.splitlines()[0]   # day node id leads the header

    def test_day_empty_no_fail(self, cli):
        self._seed(cli)
        code, out, _ = cli("day", "2099-01-01")  # a date with no logs
        assert code == 0  # no longer fails
        assert "no log progress" in out

    def test_day_by_priority(self, cli):
        self._seed(cli)
        code, out, _ = cli("day", "2026-05-28", "--by", "priority")
        assert "P0" in out  # taskA priority A → P0
        assert "P2" in out  # taskB priority C → P2

    def test_day_by_plan(self, cli):
        cli("add", "2026", "--prop", "type.date=year")
        cli("add", "proj", "--para", "project", "-t", "work", "--parent", "1")
        cli("add", "planned task", "-t", "work,planned", "--parent", "2")    # 3
        cli("add", "temp task", "-t", "work,unplanned", "--parent", "2")  # 4
        cli("log", "3", "planned progress", "--date", "2026-05-28")
        cli("log", "4", "temp progress", "--date", "2026-05-28")
        code, out, _ = cli("day", "2026-05-28", "--by", "plan")
        assert "planned" in out and "unplanned" in out

    def test_day_by_plan_unscheduled_is_unplanned(self, cli):
        # not scheduled that day + no planned tag → unplanned (no "(untagged)" suffix)
        cli("add", "2026", "--prop", "type.date=year")
        cli("add", "proj", "--para", "project", "-t", "work", "--parent", "1")
        cli("add", "some task", "-t", "work", "--parent", "2")  # 3
        cli("log", "3", "some progress", "--date", "2026-05-28")
        code, out, _ = cli("day", "2026-05-28", "--by", "plan")
        assert "unplanned" in out
        assert "untagged" not in out


class TestDayMeta:
    """reserved-tag logs: day recap / today's goal, shown at the top of wl day"""

    def _seed_day(self, cli):
        cli("add", "2026", "--prop", "type.date=year", "--prop", "date.period=2026")                                     # 1
        cli("add", "2026-05", "--prop", "type.date=month", "--prop", "date.period=2026-05", "--parent", "1")                # 2
        cli("add", "2026-05-20", "--prop", "type.date=day", "--prop", "date.period=2026-05-20", "--parent", "2")               # 3
        cli("add", "t", "-t", "work")                          # 4
        cli("log", "4", "did something", "--date", "2026-05-20")

    def test_day_shows_goal_and_summary(self, cli):
        self._seed_day(cli)
        cli("set", "3", "goal", "deliver X today")
        cli("set", "3", "summary", "daily recap Y")
        code, out, _ = cli("day", "2026-05-20")
        assert "🎯 deliver X today" in out
        assert "Recap: daily recap Y" in out


class TestDayMetaRendering:
    """cmd_day: today's goal / day recap / week-goal / month-goal rendering branches."""

    def _setup_day_with_props(self, cli, **props):
        from datetime import date
        today = date.today().isoformat()
        # create the day node and write props via wl goal/recap/set
        cli("add", today, "--prop", "type.date=day", "--prop", f"date.period={today}")
        for k, v in props.items():
            cli("set", "1", k, v)
        return today

    def test_day_renders_goal(self, cli):
        today = self._setup_day_with_props(cli, goal="today goal")
        _, out, _ = cli("day", today)
        assert "🎯" in out and "today goal" in out

    def test_day_renders_summary(self, cli):
        today = self._setup_day_with_props(cli, summary="end-of-day review content")
        _, out, _ = cli("day", today)
        assert "Recap" in out and "end-of-day review content" in out

    def test_day_renders_month_goal(self, cli):
        day = "2026-05-28"
        # month → week → day chain; the month's goal shows under "This month"
        cli("add", "2026-05", "--prop", "type.date=month", "--prop", "date.period=2026-05")                      # 1
        cli("add", "2026-W22", "--prop", "type.date=week", "--prop", "date.period=2026-W22", "--parent", "1")     # 2
        cli("add", day, "--prop", "type.date=day", "--prop", f"date.period={day}", "--parent", "2")               # 3
        cli("set", "1", "goal", "month goal content")
        _, out, _ = cli("day", day)
        assert "This month" in out and "month goal content" in out

    def test_day_month_goal_by_date_not_week_ancestry(self, cli):
        # a cross-month week (W27 hung under June) must NOT surface June's Top5 for its
        # July days — the month is resolved by the day's own date.period, not the week's parent.
        cli("add", "2026-06", "--prop", "type.date=month", "--prop", "date.period=2026-06")                       # 1
        cli("add", "2026-07", "--prop", "type.date=month", "--prop", "date.period=2026-07")                       # 2
        cli("add", "2026-W27", "--prop", "type.date=week", "--prop", "date.period=2026-W27", "--parent", "1")      # 3
        cli("add", "2026-07-01", "--prop", "type.date=day", "--prop", "date.period=2026-07-01", "--parent", "3")   # 4
        cli("set", "1", "goal", "JUNE top5")
        cli("set", "2", "goal", "JULY top5")
        _, out, _ = cli("day", "2026-07-01")
        assert "JULY top5" in out and "JUNE top5" not in out
        import json
        _, jout, _ = cli("day", "2026-07-01", "-o", "json")
        assert json.loads(jout)["month_goal"] == "JULY top5"

    def test_day_renders_week_goal(self, cli):
        from datetime import date
        today = date.today().isoformat()
        # week → day chain, write the goal on the week (was the old "overview")
        cli("add", "2026-W22", "--prop", "type.date=week", "--prop", "date.period=2026-W22")  # id 1
        cli("add", today, "--prop", "type.date=day", "--prop", f"date.period={today}", "--parent", "1")  # id 2
        cli("set", "1", "goal", "this week's focus")
        _, out, _ = cli("day", today)
        assert "This week" in out and "this week's focus" in out

    def test_day_renders_clock_total(self, cli):
        from datetime import date
        today = date.today().isoformat()
        cli("add", "t1")
        cli("sched", "1", today)
        cli("start", "1")
        cli("stop", "1")
        _, out, _ = cli("day", today)
        assert "CLOCK" in out


class TestDayPlannedNotDoneSuppression:
    """A DONE task scheduled on a day with no logs must not be tagged «planned·not-done»."""

    def test_done_task_no_planned_not_done(self, cli):
        cli("add", "done task", "-t", "work")
        cli("sched", "1", "2026-06-15")
        cli("done", "1")
        _, out, _ = cli("day", "2026-06-15")
        assert "#1" in out
        assert "planned·not-done" not in out

    def test_open_task_still_planned_not_done(self, cli):
        cli("add", "todo task", "-t", "work")
        cli("sched", "1", "2026-06-15")
        _, out, _ = cli("day", "2026-06-15")
        assert "planned·not-done" in out          # footer stat count is still present

    def test_long_title_suffix_not_split_across_wrap(self, cli):
        # a long title + «planned·not-done» suffix at a narrow width: the suffix must ride a
        # hung continuation line intact, never split (the old bug spilled "…not-don\ne»" to col 0)
        long_title = "晚上日终总结 worklog end of day planning 这是一个相当长的任务标题用来触发折行换行"
        cli("add", long_title, "-t", "work")
        cli("sched", "1", "2026-06-15")
        _, out, _ = cli("--width", "70", "day", "2026-06-15", "--by", "project")
        assert "«planned·not-done»" in out        # contiguous, not broken by a wrap

    def test_row_hint_suppressed_under_by_plan(self, cli):
        # under the default --by plan the `▸ planned` group header + the `[ ]` marker
        # already convey it, so the per-row «planned·not-done» hint is redundant → hidden.
        cli("add", "todo task", "-t", "work")
        cli("sched", "1", "2026-06-15")
        _, plan, _ = cli("day", "2026-06-15")                 # default by=plan
        assert "«planned·not-done»" not in plan               # row hint hidden
        assert "· planned·not-done" in plan                   # footer stat still shown
        _, proj, _ = cli("day", "2026-06-15", "--by", "project")
        assert "«planned·not-done»" in proj                   # kept under --by project


class TestDayNature:
    """The wl day header states what kind of day it is — workday / weekend, refined to
    holiday / leave / workday by a date_meta label (set via wl dateinfo)."""

    def test_weekday_is_workday(self, cli):
        # 2026-06-05 is a Friday, no date_meta -> workday baseline
        _, out, _ = cli("day", "2026-06-05")
        assert "2026-06-05 Fri · workday" in out

    def test_weekend_is_weekend(self, cli):
        # 2026-06-06 is a Saturday
        _, out, _ = cli("day", "2026-06-06")
        assert "Sat · weekend" in out

    def test_holiday_label_classified(self, cli):
        # a weekday holiday shows the label, not a contradictory "workday"
        cli("dateinfo", "2026-06-01", "Children's Day holiday")  # a Monday
        _, out, _ = cli("day", "2026-06-01")
        assert "Children's Day holiday" in out
        assert "workday" not in out

    def test_leave_label_classified(self, cli):
        cli("dateinfo", "2026-06-08", "annual leave")  # a Monday
        _, out, _ = cli("day", "2026-06-08")
        assert "annual leave" in out
        assert "workday" not in out

    def test_makeup_workday_on_weekend(self, cli):
        # a Saturday makeup workday: the label says working, so no "weekend"
        cli("dateinfo", "2026-06-13", "makeup workday (swap)")  # a Saturday
        _, out, _ = cli("day", "2026-06-13")
        assert "makeup workday" in out
        assert "weekend" not in out

    def test_neutral_label_keeps_weekday_baseline(self, cli):
        # a solar term is neither work nor rest: keep the weekday baseline + append the label
        cli("dateinfo", "2026-05-21", "Grain Buds solar term")  # a Thursday
        _, out, _ = cli("day", "2026-05-21")
        assert "workday (Grain Buds solar term)" in out

    # regression: cross-model review (GPT-5.5) found the keyword classifier too loose
    def test_office_label_not_misclassified_as_off(self, cli):
        # "office" contains "off" but must NOT be read as a day off
        cli("dateinfo", "2026-06-05", "office maintenance")  # a Friday
        _, out, _ = cli("day", "2026-06-05")
        assert "workday (office maintenance)" in out

    def test_makeup_work_chinese_not_leave(self, cli):
        # 调休上班 = working a makeup day; the bare 休 inside must not flip it to leave
        cli("dateinfo", "2026-06-13", "调休上班")  # a Saturday
        _, out, _ = cli("day", "2026-06-13")
        assert "leave" not in out and "weekend" not in out
        assert "workday" in out

    def test_swap_to_workday_beats_holiday_word(self, cli):
        # an explicit working-day signal wins over a co-occurring "holiday" word
        cli("dateinfo", "2026-06-13", "swap to workday for the holiday")  # a Saturday
        _, out, _ = cli("day", "2026-06-13")
        assert "workday" in out

    def test_swap_meet_not_workday(self, cli):
        # regression (Kimi): bare "swap" was too loose; "swap meet" on a Saturday is an
        # event, not a workday — stays weekend
        cli("dateinfo", "2026-06-13", "swap meet")  # a Saturday
        _, out, _ = cli("day", "2026-06-13")
        assert "weekend (swap meet)" in out


class TestDayMetaMarkersAndGoalProgress:
    """distinct header markers · continued blockquote · goal achievement [done/total]."""

    def _day(self, cli, **props):
        from datetime import date
        today = date.today().isoformat()
        cli("add", today, "--prop", "type.date=day", "--prop", f"date.period={today}")        # id 1
        for k, v in props.items():
            cli("set", "1", k, v)
        return today

    def test_distinct_markers(self, cli):
        day = "2026-05-04"
        cli("add", "2026-05", "--prop", "type.date=month", "--prop", "date.period=2026-05")                   # 1
        cli("add", "2026-W19", "--prop", "type.date=week", "--prop", "date.period=2026-W19", "--parent", "1")  # 2
        cli("add", day, "--prop", "type.date=day", "--prop", f"date.period={day}", "--parent", "2")           # 3
        cli("set", "3", "goal", "G")
        cli("set", "3", "summary", "S")
        cli("set", "1", "goal", "T")     # month-level goal
        cli("set", "2", "goal", "O")     # week-level goal
        _, out, _ = cli("day", day)
        assert "🎯 G" in out          # today's goal
        assert "📝 Recap: S" in out   # summary distinct from goal
        assert "⭐ This month: T" in out
        assert "📅 This week: O" in out

    def test_recap_blockquote_continuation(self, cli):
        """only the FIRST line carries `> `; continuation lines align (spaces) under the `> `
        content column — not flush-left, not a repeated `> ` on every line."""
        today = self._day(cli, summary="line one\nline two\nline three")
        _, out, _ = cli("day", today)
        l1 = next(ln for ln in out.splitlines() if "line one" in ln)
        l2 = next(ln for ln in out.splitlines() if "line two" in ln)
        l3 = next(ln for ln in out.splitlines() if "line three" in ln)
        assert "> " in l1                              # first line quoted
        assert ">" not in l2 and ">" not in l3         # continuations carry no `>`
        # continuations align under the `> ` content (same column as line 1's text start)
        col = l1.index(">") + 2                         # where text after "> " begins
        assert l2.startswith(" " * col) and l2[col] != " "
        assert l3.startswith(" " * col) and l3[col] != " "

    def test_goal_progress_partial(self, cli):
        cli("add", "a")   # 1
        cli("add", "b")   # 2
        cli("add", "c")   # 3
        cli("done", "1")
        today = self._day_after(cli)
        cli("set", str(self._day_id), "goal", "ship #1 #2 #3")
        _, out, _ = cli("day", today)
        assert "[1/3]" in out and "🟡" in out

    def test_goal_progress_all_done(self, cli):
        cli("add", "a")   # 1
        cli("add", "b")   # 2
        cli("done", "1"); cli("done", "2")
        today = self._day_after(cli)
        cli("set", str(self._day_id), "goal", "do #1 and #2")
        _, out, _ = cli("day", today)
        assert "[2/2]" in out and "✅" in out

    def test_goal_no_ids_no_indicator(self, cli):
        today = self._day(cli, goal="just a free-text goal, no ids")
        _, out, _ = cli("day", today)
        assert "🎯" in out
        assert "[" not in out.split("🎯")[1].split("\n")[0]   # no [n/m] on the goal line

    # helper: create the day node AFTER some tasks exist, tracking its id
    def _day_after(self, cli):
        from datetime import date
        today = date.today().isoformat()
        code, out, _ = cli("add", today, "--prop", "type.date=day", "--prop", f"date.period={today}")
        import re
        self._day_id = int(re.search(r"#(\d+)", out).group(1))
        return today


class TestDayJson:
    def test_day_json_structure(self, cli):
        from datetime import date
        today = date.today().isoformat()
        cli("add", today, "--prop", "type.date=day", "--prop", f"date.period={today}")                      # 1
        cli("add", "task a", "-t", "work")     # 2
        cli("sched", "2", "today")
        cli("log", "2", "did it")
        cli("set", "1", "goal", "do #2")
        import json
        code, out, _ = cli("day", today, "-o", "json")
        d = json.loads(out)
        assert code == 0 and d["date"] == today
        assert d["goal"] == "do #2"
        assert d["goal_progress"] == {"done": 0, "total": 1}
        t = next(t for t in d["tasks"] if t["id"] == 2)
        assert t["planned"] is True and t["logs"] == ["did it"]
        # day tasks carry the representative type token
        assert isinstance(t["type"], str)

    def test_day_json_empty_day(self, cli):
        import json
        _, out, _ = cli("day", "2099-01-01", "-o", "json")
        d = json.loads(out)
        assert d["date"] == "2099-01-01" and d["tasks"] == []


class TestDayTitleWrap:
    """wl day's custom task-line renderer wraps long titles with hang-indent (shared _hang_wrap)."""

    def test_day_long_title_wraps_hang_indented(self, cli):
        from worklog import helpers
        long = "x" * 200
        cli("add", long, "-t", "work")
        cli("sched", "1", "today")
        cli("log", "1", "did")
        from datetime import date
        helpers._set_width_cap(50)
        try:
            _, out, _ = cli("--color", "never", "day", date.today().isoformat())
        finally:
            helpers._set_width_cap(None)
        body = [ln for ln in out.splitlines() if "x" in ln and "did" not in ln]
        assert len(body) > 1                       # the title wrapped onto multiple lines
        first = body[0]
        col = first.index("xxx")                    # where the title text starts
        for cont in body[1:]:
            assert cont.startswith(" " * col)       # continuations hang-indent to the title column
            assert cont.strip().startswith("x")


class TestDayShorthand:
    """day today/yesterday shorthand + invalid date (from test_ux)"""
    def test_day_accepts_today_shorthand(self, cli):
        cli("add", "work item")
        cli("log", "1", "today thing")
        _, out, _ = cli("day", "today")
        assert "today thing" in out

    def test_day_accepts_yesterday_shorthand(self, cli):
        cli("add", "work item")
        cli("log", "1", "yesterday thing", "--date", "yesterday")
        _, out, _ = cli("day", "yesterday")
        assert "yesterday thing" in out

    def test_day_invalid_date_errors(self, cli):
        code, _, err = cli("day", "not-a-date")
        assert code != 0



class TestDayMetricCarrierBodies:
    """A metric added without --on-log creates an empty-body carrier log; its datapoint shows as a
    ↳ metric line, so the empty body must NOT render as a blank `· ` row in wl day (regression)."""

    def test_metric_only_node_has_no_blank_body_rows(self, cli):
        cli("add", "measurements", "-p", "C")
        cli("metric", "add", "1", "height", "138", "--unit", "cm")
        cli("metric", "add", "1", "weight", "25.2", "--unit", "kg")
        _, out, _ = cli("--color", "never", "day")
        # the datapoints still show
        assert "[height] 138 cm" in out and "[weight] 25.2 kg" in out
        # but no empty `· ` body line (a `·` followed only by whitespace/end)
        blank = [ln for ln in out.splitlines() if ln.strip() == "·"]
        assert not blank, f"blank carrier body rows leaked: {blank!r}"

    def test_real_log_not_crowded_out_by_carriers(self, cli):
        # a real progress log must still show even when metric carriers are also present
        cli("add", "mixed task", "-p", "A")
        cli("log", "1", "actual progress note")
        cli("metric", "add", "1", "pullups", "12")
        _, out, _ = cli("--color", "never", "day")
        assert "· actual progress note" in out
        assert "[pullups] 12" in out


class TestDayOverview:
    """Explicit bounded day overview (`wl day --overview`): full-set counts, check-in/goal
    semantics, bounded open tasks with real IDs and omission count, recap preview with
    read-only expansion, reduced query reads, and backward compatibility."""

    def _seed_day(self, cli, target="2026-06-15"):
        """Populate an isolated day fixture with planned/unplanned, priorities, habit check-in,
        goal + targets, and a long recap."""
        # 12 planned tasks (3 DONE, 9 open: 6 A, 2 B, 1 C)
        for i in range(1, 13):
            pri = "A" if i <= 7 else ("B" if i <= 10 else "C")
            cli("add", f"Planned task {i:02d} with scope details", "-p", pri, "-t", "work", "--sched", target)
        # mark 3 planned tasks DONE (#1 A, #8 B, #11 C)
        for nid in (1, 8, 11):
            cli("log", str(nid), f"finished task {nid}", "--date", target)
            cli("done", str(nid))
        # add extra logs to some open tasks to verify overview skips log bodies
        for nid in (2, 3, 4):
            for k in range(4):
                cli("log", str(nid), f"verbose progress note {k} " + ("x" * 120), "--date", target, "--keep-status")
        # 3 unplanned tasks logged on target (1 DONE, 2 open)
        cli("add", "Unplanned bugfix", "-p", "A", "-t", "work")       # #13
        cli("log", "13", "fixed hotfix", "--date", target)
        cli("done", "13")
        cli("add", "Unplanned review", "-p", "B", "-t", "personal")   # #14
        cli("log", "14", "started review", "--date", target)
        cli("add", "Unplanned followup", "-p", "C", "-t", "personal") # #15
        cli("log", "15", "noted followup", "--date", target)
        # 2 recurring habits scheduled daily: 1 checked in on target, 1 not
        cli("add", "Morning walk", "--prop", "type.habit=true")   # #16
        cli("sched", "16", "--recur", "daily")
        cli("add", "Evening reading", "--prop", "type.habit=true")  # #17
        cli("sched", "17", "--recur", "daily")
        cli("log", "16", "walked 30m", "--date", target, "--metric", "checkin", "--keep-status")
        # day node via recap + goal with targets (#1 DONE, #2 TODO, #16 checked-in habit)
        long_recap = "Shipped planned items and handled hotfix. " + ("Detailed reflection sentence. " * 12)
        cli("recap", "--date", target, long_recap)
        return target, long_recap

    def test_overview_json_full_counts_and_bounded_open_tasks(self, cli, tmp_db):
        """Counts reflect the full matched set even when --limit truncates open_tasks."""
        import json
        target, long_recap = self._seed_day(cli)
        # attach goal + targets on the day node
        con = tmp_db.db_connect()
        day_id = con.execute(
            "SELECT n.id FROM node n JOIN prop p ON p.node_id = n.id "
            "WHERE p.key = 'type.date' AND p.value = 'day' AND n.title LIKE ? AND n.deleted_at IS NULL",
            (target + "%",),
        ).fetchone()["id"]
        cli("goal", "set", str(day_id), "Finish core work", "1", "2", "16")

        code, out, _ = cli("-o", "json", "day", target, "--overview", "--limit", "5")
        assert code == 0
        data = json.loads(out)
        assert data["date"] == target
        assert data["node_id"] == day_id
        # Full-set counts: 12 planned + 2 recurring habits (planned via daily) = 14 planned; 3 unplanned
        counts = data["counts"]
        assert counts["planned"]["total"] == 14
        assert counts["planned"]["done"] == 3
        assert counts["planned"]["open"] == 11
        assert counts["unplanned"]["total"] == 3
        assert counts["unplanned"]["done"] == 1
        assert counts["unplanned"]["open"] == 2
        assert counts["total"] == 17
        # Recurring check-in semantics separated from one-off status=DONE
        assert counts["checkins"] == {"done": 1, "total": 2}
        # Goal & targets
        assert data["goal"] == "Finish core work"
        assert data["goal_progress"] == {"done": 2, "total": 3}
        assert [t["id"] for t in data["goal_targets"]] == [1, 2, 16]
        # Bounded open tasks (excluding already-checked-in recurring #16 -> 12 open actionable)
        open_tasks = data["open_tasks"]
        assert open_tasks["shown"] == 5
        assert open_tasks["omitted"] == open_tasks["total"] - 5
        assert open_tasks["omitted"] > 0
        assert len(open_tasks["items"]) == 5
        # Highest priority (A) tasks come first with real IDs
        assert all(item["priority"] == "A" for item in open_tasks["items"])
        assert all(isinstance(item["id"], int) for item in open_tasks["items"])
        assert open_tasks["full_cmd"] == f"wl day {target} --overview --limit 0"
        # Recap preview + exact read-only expansion
        recap = data["recap"]
        assert recap["present"] is True
        assert recap["written_at"] is not None
        assert recap["written_at_local"] is not None
        assert recap["omitted_chars"] > 0
        assert recap["full_cmd"] == f"wl recap --date {target}"
        # Expand recap read-only and verify full text matches
        code_r, out_r, _ = cli("-o", "json", "recap", "--date", target)
        assert code_r == 0
        assert json.loads(out_r)["body"] == long_recap

    def test_overview_text_jsonl_toon_and_limit_zero(self, cli):
        """Text, JSONL, and TOON formats all work, and --limit 0 shows all open tasks."""
        import json
        target, _ = self._seed_day(cli)
        # text
        code, text_out, _ = cli("--color", "never", "day", target, "--overview", "--limit", "5")
        assert code == 0
        assert target in text_out
        assert "planned" in text_out and "unplanned" in text_out
        assert "check-ins" in text_out
        assert "omitted" in text_out
        assert f"wl recap --date {target}" in text_out
        assert f"wl day {target} --overview --limit 0" in text_out
        # --limit 0 shows all open tasks with omitted == 0
        code0, out0, _ = cli("-o", "json", "day", target, "--overview", "--limit", "0")
        assert code0 == 0
        d0 = json.loads(out0)
        assert d0["open_tasks"]["omitted"] == 0
        assert d0["open_tasks"]["shown"] == d0["open_tasks"]["total"]
        # jsonl
        code_jl, out_jl, _ = cli("-o", "jsonl", "day", target, "--overview", "--limit", "5")
        assert code_jl == 0
        lines = [ln for ln in out_jl.splitlines() if ln.strip()]
        assert len(lines) == 1
        assert json.loads(lines[0])["date"] == target
        # toon
        code_t, out_t, _ = cli("-o", "toon", "day", target, "--overview", "--limit", "5")
        assert code_t == 0 and target in out_t

    def test_overview_empty_no_day_node_and_old_day_unchanged(self, cli):
        """Empty day without a day node reports (no day node) and creates nothing; old day stays intact."""
        import json
        code, out, _ = cli("--color", "never", "day", "2026-01-05", "--overview")
        assert code == 0 and "(no day node)" in out
        code_j, out_j, _ = cli("-o", "json", "day", "2026-01-05", "--overview")
        assert code_j == 0
        data = json.loads(out_j)
        assert data["node_id"] is None
        assert data["counts"]["total"] == 0
        assert data["recap"]["present"] is False
        # Old day JSON without --overview still has the original top-level keys (`tasks`, no `counts`)
        code_old, out_old, _ = cli("-o", "json", "day", "2026-01-05")
        assert code_old == 0
        old_data = json.loads(out_old)
        assert "tasks" in old_data and "counts" not in old_data

    def test_overview_reduces_query_reads_and_bytes(self, cli, tmp_db):
        """Overview executes fewer SQL queries and produces fewer UTF-8 bytes than full wl day."""
        target, _ = self._seed_day(cli)
        con = tmp_db.db_connect()

        def _measure(argv):
            queries = []
            con.set_trace_callback(queries.append)
            try:
                from worklog import cli as wl_cli
                import io, contextlib
                buf = io.StringIO()
                p = wl_cli.build_parser()
                ns = p.parse_args(argv)
                with contextlib.redirect_stdout(buf):
                    wl_cli.HANDLERS[ns.cmd](ns, con)
                return len(queries), len(buf.getvalue().encode("utf-8"))
            finally:
                con.set_trace_callback(None)

        full_q, full_b = _measure(["day", target])
        ov_q, ov_b = _measure(["day", target, "--overview", "--limit", "5"])
        assert ov_q < full_q, f"expected fewer SQL queries: overview={ov_q} vs full={full_q}"
        assert ov_b < full_b, f"expected fewer UTF-8 bytes: overview={ov_b} vs full={full_b}"

    def test_overview_checked_in_goal_is_open_but_not_actionable(self, cli):
        import json
        cli("add", "Daily walk", "--prop", "type.habit=true")
        cli("sched", "1", "--recur", "daily")
        cli("goal", "Move", "1")
        cli("tick", "1")
        data = json.loads(cli("-o", "json", "day", "--overview")[1])
        target, = data["goal_targets"]
        assert target["done"] and target["status"] == "TODO"
        assert data["counts"]["planned"]["open"] == 1
        assert data["open_tasks"]["total"] == sum(data["counts"]["open_by_priority"].values()) == 0
        text = cli("day", "--overview")[1]
        assert "Move [1/1]" in text and "  [x] #1 Daily walk" in text

    def test_overview_invalid_limit_preserves_stale_clock(self, cli, tmp_db):
        from datetime import datetime, timedelta
        cli("add", "Task")
        start = (datetime.now() - timedelta(hours=30)).strftime("%Y-%m-%d %H:%M")
        assert cli("start", "1", "--at", start)[0] == 0
        con = tmp_db.db_connect()
        query = "SELECT * FROM clock WHERE node_id=1"
        before = con.execute(query).fetchone()
        assert before["end_at"] is None
        code, _, error = cli("day", "--overview", "--limit", "-1")
        assert code != 0 and "--limit must be >= 0" in error
        assert con.execute(query).fetchone() == before
        assert cli("day", "--overview")[0] == 0
        assert con.execute(query).fetchone()["elapsed_sec"] == 12 * 3600

    def test_overview_color_always_escapes_status_marker_and_markup(self, cli):
        """Real Rich color output renders DOING [/] and markup-bearing titles without MarkupError."""
        import json, re
        target = "2026-06-18"
        title = "Fix [/] and [bold]tag[/bold] in [[doc]]"
        cli("add", title, "-p", "A", "--sched", target)
        cli("log", "1", "working on [/] markup")  # TODO -> DOING (status marker is [/])
        cli("add", "Goal target [/] [red]x[/red]", "-p", "B", "--sched", target)
        cli("log", "2", "goal target in progress")  # TODO -> DOING (status marker is [/])
        cli("recap", "recap with [/] and [italic]note[/italic]", "--date", target)
        code_g, out_g, _ = cli("-o", "json", "day", target, "--overview")
        assert code_g == 0
        day_id = json.loads(out_g)["node_id"]
        cli("goal", "set", str(day_id), "Ship [/] safely", "2")

        code, out, err = cli("--color", "always", "day", target, "--overview")
        assert code == 0, f"unexpected error: {err}"
        assert "\x1b[" in out  # real Rich ANSI color output
        plain = re.sub(r"\x1b\[[0-9;]*m", "", out)
        assert "  [/] " in plain
        assert title in plain
        assert "Goal target [/] [red]x[/red]" in plain


