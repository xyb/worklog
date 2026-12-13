"""Tests for projects (extracted from the original test_wl.py monolith)."""
import sqlite3
import pytest


class TestProjects:
    def _seed(self, cli):
        cli("add", "month", "--prop", "type.date=month")                                              # 1
        cli("add", "projectA", "--para", "project", "-p", "A", "-t", "projA", "--parent", "1")  # 2
        cli("add", "projectB done", "--para", "project", "-p", "B", "-t", "projB", "--parent", "1")  # 3
        cli("add", "A task1", "-t", "projA", "--parent", "1")             # 4
        cli("add", "A task2", "-t", "projA", "--parent", "1")             # 5
        cli("add", "A subtask", "--parent", "2")                           # 6 (structural subtask)
        cli("done", "4")
        cli("done", "3")  # mark projectB done

    def test_projects_lists_active(self, cli):
        self._seed(cli)
        code, out, _ = cli("projects")
        assert code == 0
        assert "projectA" in out
        # projectB is DONE, not listed by default
        assert "projectB" not in out

    def test_projects_all_includes_done(self, cli):
        self._seed(cli)
        code, out, _ = cli("projects", "--all")
        assert "projectB" in out

    def test_projects_stats(self, cli):
        self._seed(cli)
        code, out, _ = cli("projects")
        # projectA: A task1(done) + A task2(todo) + A subtask(todo, structural) = 3, done 1
        line = [l for l in out.split("\n") if "projectA" in l][0]
        assert "done 1/3" in line
        assert "todo 2" in line

    def test_projects_empty(self, cli):
        code, out, _ = cli("projects")
        assert "no active projects" in out


class TestProjectFilters:
    def test_projects_since(self, cli):
        cli("add", "P1", "--para", "project")
        cli("add", "t1", "--parent", "1")
        cli("log", "2", "p")
        _, out, _ = cli("projects", "--since", "2020-01-01")
        assert "P1" in out


class TestProjectsJson:
    def test_projects_json_array_with_counts(self, cli):
        cli("add", "proj", "--para", "project", "-p", "A")          # 1
        cli("add", "t1", "--parent", "1")          # 2
        cli("add", "t2", "--parent", "1")          # 3
        cli("done", "2")
        import json
        code, out, _ = cli("projects", "-o", "json")
        d = json.loads(out)
        assert code == 0 and isinstance(d, list) and len(d) == 1
        p = d[0]
        assert p["project"]["id"] == 1 and p["project"]["title"] == "proj"
        assert p["counts"]["done"] == 1 and p["counts"]["total"] == 2
        assert "latest_activity" in p

    def test_projects_json_empty_is_array(self, cli):
        import json
        _, out, _ = cli("projects", "-o", "json")
        assert json.loads(out) == []


class TestTypes:
    def test_types_groups_raw_facets_by_key(self, cli):
        cli("add", "t1"); cli("add", "t2")   # bare tasks carry NO type.* prop → absent from output
        cli("add", "p", "--para", "project"); cli("add", "a", "--para", "area")
        code, out, _ = cli("types")
        assert code == 0
        # raw type.para facet with per-value counts; no collapse, no auto-mapped "task" for bares
        assert "type.para" in out and "project" in out and "area" in out

    def test_types_json(self, cli):
        cli("add", "p", "--para", "project")   # a bare task would have no facet → []
        import json
        _, out, _ = cli("types", "-o", "json")
        d = json.loads(out)
        assert {"key": "type.para", "value": "project", "count": 1} in d

    def test_types_date_ordered_by_level_lifetime_last(self, cli):
        # type.date values render in time-level order (finest first → lifetime last), not by count
        cli("add", "L", "--prop", "type.date=lifetime")
        cli("add", "d1", "--prop", "type.date=day"); cli("add", "d2", "--prop", "type.date=day")
        cli("add", "w", "--prop", "type.date=week")
        line = next(l for l in cli("types")[1].splitlines() if l.startswith("type.date"))
        assert line.index("day") < line.index("week") < line.index("lifetime")

    def test_types_empty_value_facet_shows_count_only(self, cli):
        # a custom existence facet stored with no sub-value ("") shows just its count, no leading
        # space — so the column lines up with valued facets (e.g. type.habit "true N")
        cli("add", "c", "--prop", "type.pet")
        line = next(l for l in cli("types")[1].splitlines() if l.startswith("type.pet"))
        # body is just "1" (count) at the same column as valued facets — not " 1" (leading space)
        assert line == f"{'type.pet':13} 1"


class TestVocabLists:
    """wl tags / props / metrics — cross-node 'list the vocabulary in use' commands."""

    def test_tags(self, cli):
        cli("add", "a", "-t", "work")
        cli("add", "b", "-t", "work,urgent")
        code, out, _ = cli("tags")
        assert code == 0 and "work" in out and "urgent" in out
        assert out.index("work") < out.index("urgent")   # most-used first (work=2, urgent=1)

    def test_props_alpha_grouped(self, cli):
        cli("add", "a")
        cli("set", "1", "owner", "xyb"); cli("set", "1", "github.pr", "5")
        _, out, _ = cli("props")
        assert "github.pr" in out and "owner" in out
        assert out.index("github.pr") < out.index("owner")   # alphabetical (namespaces group)

    def test_metrics(self, cli):
        cli("add", "a")
        cli("log", "1", "x", "--metric", "pullups 8")
        _, out, _ = cli("metrics")
        assert "pullups" in out

    def test_vocab_json(self, cli):
        cli("add", "a", "-t", "work")
        import json
        _, out, _ = cli("tags", "-o", "json")
        assert {"tag": "work", "count": 1} in json.loads(out)

    def test_props_json(self, cli):
        cli("add", "a")
        cli("set", "1", "owner", "xyb")
        import json
        _, out, _ = cli("props", "-o", "json")
        assert {"key": "owner", "count": 1} in json.loads(out)

    def test_metrics_json(self, cli):
        cli("add", "a")
        cli("log", "1", "x", "--metric", "pullups 8")
        import json
        _, out, _ = cli("metrics", "-o", "json")
        assert {"tag": "pullups", "count": 1} in json.loads(out)

    def test_empty(self, cli):
        _, out, _ = cli("tags")
        assert "(none)" in out


class TestTypesEmpty:
    def test_types_on_empty_db(self, cli):
        code, out, _ = cli("types")
        assert code == 0 and "no type.*/date.* props yet" in out


class TestProjectOverview:
    """Bounded project overview (`wl overview <id>`): answers the 5 project questions in one
    command, separates direct children / subtree / tag-linked scopes, projects & limits at query
    time, and supports exact expansion via real node and log IDs."""

    def _seed_project(self, cli):
        cli("add", "Core Platform", "--para", "project", "-p", "A", "-t", "work", "-t", "plat")  # #1
        # Add 15 own project logs (so overview --logs 2 actually bounds them)
        for i in range(1, 16):
            cli("log", "1", f"project milestone {i} " + ("detail " * 20), "--date", f"2026-06-{i:02d}", "--keep-status")
        # Direct children: 2 DOING, 1 WAIT, 2 DONE, 2 TODO
        cli("add", "Direct doing 1", "--parent", "1", "-p", "A")    # #2
        cli("log", "2", "working on API", "--date", "2026-06-20")
        cli("start", "2")
        cli("stop", "2")
        cli("add", "Direct doing 2", "--parent", "1", "-p", "B")    # #3
        cli("log", "3", "working on cache", "--date", "2026-06-19")
        cli("start", "3")
        cli("stop", "3")
        cli("add", "Direct wait 1", "--parent", "1", "-p", "A")     # #4
        cli("log", "4", "blocked on vendor", "--date", "2026-06-21")
        cli("wait", "4")
        cli("add", "Direct done 1", "--parent", "1", "-p", "B")     # #5
        cli("log", "5", "shipped v1", "--date", "2026-06-22")
        cli("done", "5")
        cli("add", "Direct done 2", "--parent", "1", "-p", "C")     # #6
        cli("done", "6")
        cli("add", "Direct todo 1", "--parent", "1", "-p", "C")     # #7
        cli("add", "Direct todo 2", "--parent", "1", "-p", "C")     # #8
        # Grandchild under #2 (in subtree, NOT a direct child)
        cli("add", "Nested subtask", "--parent", "2", "-p", "A")    # #9
        cli("log", "9", "deepest recent update", "--date", "2026-06-23", "--keep-status")
        # Tag-linked task outside subtree (shares semantic tag `plat`, parent is root)
        cli("add", "External tag-linked task", "-t", "plat", "-p", "B")  # #10
        return 1

    def test_overview_five_questions_and_scopes_json(self, cli):
        """JSON overview answers A-E and explicitly separates direct/subtree/tag_linked scopes."""
        import json
        pid = self._seed_project(cli)
        code, out, _ = cli("-o", "json", "overview", str(pid), "--limit", "5", "--logs", "2")
        assert code == 0
        data = json.loads(out)
        # A: identity
        assert data["node"]["id"] == pid
        assert data["node"]["title"] == "Core Platform"
        assert data["node"]["priority"] == "A"
        # B: direct children counts (7 direct children: 2 DOING, 1 WAIT, 2 DONE, 2 TODO)
        assert data["direct_children"]["total"] == 7
        assert data["direct_children"]["by_status"] == {"DOING": 2, "WAIT": 1, "DONE": 2, "TODO": 2}
        # C: direct active (DOING/WAIT)
        active_ids = {item["id"] for item in data["direct_active"]}
        assert active_ids == {2, 3, 4}
        # Scopes separated: subtree has 8 (7 direct + 1 grandchild #9); tag_linked has 1 (#10)
        assert data["subtree"]["total"] == 8
        assert data["tag_linked"]["total"] == 1
        assert "plat" in data["tag_linked"]["shared_tags"]
        # D: recent descendants (top 5 by last log time, fallback created_at; includes terminal)
        recent = data["recent_descendants"]
        assert recent["total"] == 8
        assert recent["shown"] == 5
        assert recent["omitted"] == 3
        assert recent["includes_terminal"] is True
        # Matches `wl ls --root <pid> --all --sort updated --limit 5 -o json`
        code_ls, out_ls, _ = cli("-o", "json", "ls", "--root", str(pid), "--all", "--sort", "updated", "--limit", "5")
        assert code_ls == 0
        expected_ids = [row["id"] for row in json.loads(out_ls)]
        assert [item["id"] for item in recent["items"]] == expected_ids
        # Exact expansion of grandchild #9's latest log via real LID
        item_9 = next(item for item in recent["items"] if item["id"] == 9)
        lid_9 = item_9["last_log_id"]
        assert isinstance(lid_9, int)
        code_l, out_l, _ = cli("log", "show", f"L{lid_9}")
        assert code_l == 0 and "deepest recent update" in out_l
        # E: project's own recent logs (2 of 15)
        plogs = data["recent_logs"]
        assert plogs["total"] == 15
        assert plogs["shown"] == 2
        assert plogs["omitted"] == 13
        assert plogs["items"][0]["full_cmd"] == f"wl log show L{plogs['items'][0]['id']}"

    def test_overview_text_jsonl_toon_and_missing_node(self, cli):
        """Text, JSONL, TOON formats work; missing node exits non-zero."""
        import json
        pid = self._seed_project(cli)
        code, txt, _ = cli("--color", "never", "overview", str(pid))
        assert code == 0
        assert f"#{pid}" in txt and "Core Platform" in txt
        assert "direct children" in txt and "subtree" in txt and "tag-linked" in txt
        assert "wl log show L" in txt
        code_jl, jl, _ = cli("-o", "jsonl", "overview", str(pid))
        assert code_jl == 0 and json.loads(jl.strip())["node"]["id"] == pid
        code_t, toon, _ = cli("-o", "toon", "overview", str(pid))
        assert code_t == 0 and "Core Platform" in toon
        code_err, _, _ = cli("overview", "99999")
        assert code_err != 0

    def test_overview_reduces_reads_and_bytes_vs_show(self, cli, tmp_db):
        """wl overview uses fewer SQL queries and fewer UTF-8 bytes than wl show."""
        pid = self._seed_project(cli)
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

        show_q, show_b = _measure(["show", str(pid), "--all-timeline"])
        ov_q, ov_b = _measure(["overview", str(pid)])
        assert ov_q < show_q, f"expected fewer SQL queries: overview={ov_q} vs show={show_q}"
        assert ov_b < show_b, f"expected fewer UTF-8 bytes: overview={ov_b} vs show={show_b}"

    def test_overview_color_always_escapes_status_marker_and_markup(self, cli):
        """Real Rich color output renders DOING [/] and markup-bearing titles without MarkupError."""
        import re
        cli("add", "Project [/] [bold]Core[/bold]", "--para", "project", "-p", "A")
        child_title = "Child [/] [red]alert[/red]"
        cli("add", child_title, "--parent", "1", "-p", "A")
        cli("log", "2", "active with [/] markup")  # TODO -> DOING (status marker is [/])

        code, out, err = cli("--color", "always", "overview", "1")
        assert code == 0, f"unexpected error: {err}"
        assert "\x1b[" in out  # real Rich ANSI color output
        plain = re.sub(r"\x1b\[[0-9;]*m", "", out)
        assert "    [/] " in plain
        assert "Project [/] [bold]Core[/bold]" in plain
        assert child_title in plain




class TestProjectsLimitWindow:
    """--limit + --week window (from test_ux)"""
    def test_projects_limit(self, cli):
        for i in range(5):
            cli("add", f"p{i}", "--para", "project")
        _, out, _ = cli("projects", "--limit", "2")
        assert "(showing 2/5)" in out

    def test_projects_window_week(self, cli):
        """projects uses the window parent parser; --week resolves to a since cutoff"""
        cli("add", "old", "--para", "project")
        cli("add", "t-old", "--parent", "1")
        cli("log", "2", "old", "--date", "2020-01-01")
        cli("add", "new", "--para", "project")
        cli("add", "t-new", "--parent", "3")
        cli("log", "4", "today")
        # use the current week for wl
        from datetime import date
        today = date.today()
        iso_week = today.isocalendar()
        wk = f"{iso_week[0]}-W{iso_week[1]:02d}"
        _, out, _ = cli("projects", "--week", wk)
        assert "new" in out
        assert "old" not in out

    def test_projects_window_year_gates(self, cli):
        """--quarter/--year must gate the window too — cmd_projects used to check only
        since/until/week/month, so --year alone was silently ignored (since=None)."""
        cli("add", "old", "--para", "project")
        cli("add", "t-old", "--parent", "1")
        cli("log", "2", "old", "--date", "2020-01-01")
        _, out, _ = cli("projects", "--year", "2099")
        assert "old" not in out   # a 2099 window excludes the 2020 activity



def test_overview_active_limit(cli):
    """The direct active list stays an array with exact totals and an executable expansion."""
    import json
    cli('add', 'root')
    for nid in range(2, 5):
        cli('add', f'child {nid}', '--parent', '1')
        cli('wait', str(nid))
    args = ('overview', '1', '--limit', '2')
    data = json.loads(cli(*args, '-o', 'json')[1])
    assert [item['id'] for item in data['direct_active']] == [2, 3]
    assert data['direct_active_total'] == 3 and data['direct_active_omitted'] == 1
    command = data['direct_active_full_cmd']
    assert command in cli(*args)[1]
    expanded = json.loads(cli(*command.split()[1:], '-o', 'json')[1])
    assert [item['id'] for item in expanded] == [2, 3, 4]
    assert len(json.loads(cli('overview', '1', '--limit', '0', '-o', 'json')[1])['direct_active']) == 3
