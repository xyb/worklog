"""Tests for find (extracted from the original test_wl.py monolith)."""
import sqlite3
import pytest

ESC = "["  # ANSI escape prefix


class TestFind:
    def _seed(self, cli):
        cli("add", "reporting project", "--para", "project", "-t", "reporting,work")  # 1
        cli("add", "other task")                             # 2
        cli("log", "2", "this log mentions the reporting keyword")
        cli("add", "with prop")                              # 3
        cli("set", "3", "owner", "reporting-team")
        cli("add", "with link")                              # 4
        cli("link", "4", "reporting doc")

    def test_find_title(self, cli):
        self._seed(cli)
        code, out, _ = cli("find", "reporting")
        assert code == 0
        # title hit highlighted (plain uses *…*), title field marked
        assert "*reporting* project" in out and "title" in out

    def test_find_in_log(self, cli):
        self._seed(cli)
        code, out, _ = cli("find", "reporting")
        assert "other task" in out  # matched via log
        line = [l for l in out.split("\n") if "other task" in l][0]
        assert "log" in line

    def test_find_in_prop(self, cli):
        self._seed(cli)
        code, out, _ = cli("find", "reporting-team")
        assert "with prop" in out

    def test_find_in_link(self, cli):
        self._seed(cli)
        code, out, _ = cli("find", "reporting doc", "--in", "link")
        assert "with link" in out

    def test_find_in_restricts(self, cli):
        self._seed(cli)
        # only search title; reporting inside log should not match #2
        code, out, _ = cli("find", "reporting", "--in", "title")
        assert "*reporting* project" in out
        assert "other task" not in out

    def test_find_para_filter(self, cli):
        self._seed(cli)
        code, out, _ = cli("find", "reporting", "--para", "project")
        assert "*reporting* project" in out
        assert "other task" not in out

    def test_find_no_match(self, cli):
        self._seed(cli)
        code, out, _ = cli("find", "nonexistent-word-xyz")
        assert "no matches" in out

    def test_find_does_not_match_reserved_prop_keys(self, cli):
        # regression: every classified node carries type.*/date.* prop KEYS post-cutover; a prop
        # search like `find date` must NOT flood with every time node by key name — only real
        # content (title/value) should match, not the system metadata key.
        cli("add", "2026-06-20", "--prop", "type.date=day")   # carries date.period/date.start... keys
        cli("add", "talk about the date")                      # real content with "date"
        code, out, _ = cli("find", "date")
        assert "talk about the" in out   # the content node matches (find highlights the term as *date*)
        assert "1 hits" in out           # exactly one — not flooded
        assert "2026-06-20" not in out   # the day node must NOT be dragged in by its date.* prop keys

    def test_find_expands_log_hit(self, cli):
        """match in log -> indented expansion of the matched fragment with *…* around the keyword"""
        self._seed(cli)
        code, out, _ = cli("find", "reporting")
        # #2 matched via log, should expand log content
        assert "log: " in out
        assert "*reporting*" in out

    def test_find_expands_link_and_prop(self, cli):
        self._seed(cli)
        code, out, _ = cli("find", "reporting-team")
        # prop hit content is shown AND the matched term is hit-marked (plain mode → *…*)
        assert "prop: owner=*reporting-team*" in out

    def test_find_title_hit_not_expanded(self, cli):
        """match only in title (already in the row) -> no extra body/log expansion"""
        cli("add", "pure title hit reporting")
        code, out, _ = cli("find", "pure title hit")
        # no log:/body:/tag: expansion lines (title is already on the node row)
        assert "log: " not in out and "body: " not in out


class TestFindTitleHighlight:
    def test_title_hit_marked_plain(self, cli):
        cli("add", "Uni-Game project", "--para", "project")
        code, out, _ = cli("--color", "never", "find", "Game")
        assert "Uni-*Game* project" in out  # title hit is marked

    def test_title_hit_highlighted_styled(self, cli):
        cli("add", "Uni-Game project", "--para", "project")
        code, out, _ = cli("--color", "always", "find", "Game")
        assert ESC in out
        assert "*Game*" not in out  # styled uses color, not asterisks

    def test_title_no_match_no_marker(self, cli):
        """hit in log but not title -> title should not be marked with *…*"""
        cli("add", "title-only task")
        cli("log", "1", "log has the needle word")
        code, out, _ = cli("--color", "never", "find", "needle")
        assert "title-only task" in out  # title verbatim, no marker
        assert "*pure" not in out


class TestFindBody:
    def test_find_in_body_shows_snippet(self, cli):
        cli("add", "plain title", "--body", "the secret needle lives in the body")
        code, out, _ = cli("find", "needle")
        assert code == 0
        assert "body:" in out and "needle" in out


class TestFindLimit:
    """--limit / --all on `wl find` (default cap 20, lifts)."""
    def test_find_default_limits_20(self, cli):
        for i in range(30):
            cli("add", f"hello {i}")
        _, out, _ = cli("find", "hello")
        assert "30 hits" in out
        assert "showing first 20" in out
        # only 20 rows expected
        import re
        ids = re.findall(r"#\d+", out)
        # header "30 hits" also contains the string 30; counting by hash form is more reliable
        assert out.count("hello") <= 22  # 20 task rows + 2 occurrences in the header
    def test_find_all_shows_everything(self, cli):
        for i in range(25):
            cli("add", f"abc {i}")
        _, out, _ = cli("find", "abc", "--all")
        assert "25 hits" in out
        assert "showing first" not in out
    def test_find_limit_explicit(self, cli):
        for i in range(15):
            cli("add", f"xyz {i}")
        _, out, _ = cli("find", "xyz", "--limit", "5")
        assert "15 hits" in out
        assert "showing first 5" in out


class TestFindValidation:
    """empty query + invalid --in/--para rejected (from test_ux)"""
    def test_find_empty_rejected(self, cli):
        code, _, err = cli("find", "")
        assert code != 0
        code2, _, err2 = cli("find", "   ")
        assert code2 != 0

    def test_find_invalid_field_rejected(self, cli):
        cli("add", "t1")
        code, _, _ = cli("find", "t1", "--in", "bogus")
        assert code != 0

    def test_find_invalid_para_rejected(self, cli):
        cli("add", "t1")
        with pytest.raises(SystemExit):  # argparse choices rejects 'bogus' at parse time
            cli("find", "t1", "--para", "bogus")


class TestFindScopeAndLogIds:
    """`wl find` scope filtering (`--root` / `--parent`) and real log IDs (`#L<id>`) on log hits."""

    def test_find_root_and_parent_scope(self, cli):
        import json
        cli("add", "Proj A", "--para", "project")               # #1
        cli("add", "Dedup task direct", "--parent", "1")        # #2
        cli("add", "Dedup task nested", "--parent", "2")        # #3
        cli("add", "Proj B", "--para", "project")               # #4
        cli("add", "Dedup task other", "--parent", "4")         # #5

        # --root 1 includes subtree (#2, #3), excludes #5
        code, out, _ = cli("-o", "json", "find", "Dedup", "--in", "title", "--root", "1", "--all")
        assert code == 0
        ids = [r["id"] for r in json.loads(out)]
        assert ids == [2, 3]

        code, unscoped, _ = cli("-o", "json", "find", "Dedup", "--in", "title", "--all")
        assert code == 0 and [row["id"] for row in json.loads(unscoped)] == [2, 3, 5]
        assert len(out.encode()) < len(unscoped.encode())

        # --parent 1 includes direct child only (#2)
        code2, out2, _ = cli("-o", "json", "find", "Dedup", "--in", "title", "--parent", "1", "--all")
        assert code2 == 0
        ids2 = [r["id"] for r in json.loads(out2)]
        assert ids2 == [2]

    def test_find_log_hits_carry_real_log_ids(self, cli):
        import json
        cli("add", "Task with log hit")                         # #1
        cli("log", "1", "found unique_needle_xyz in trace")
        code, txt, _ = cli("--color", "never", "find", "unique_needle_xyz")
        assert code == 0
        assert "#L1" in txt
        code_j, out_j, _ = cli("-o", "json", "find", "unique_needle_xyz")
        assert code_j == 0
        rows = json.loads(out_j)
        assert rows[0]["matched_log_ids"] == [1]




class TestFindPages:
    @pytest.mark.parametrize('term', ['%', '_', '!', r'\%'])
    def test_literal(self, cli, term):
        """LIKE punctuation matches literally in discovery and previews."""
        import json
        cli('add', 'prefix' + term)
        cli('add', 'prefixX')
        cli('log', '1', 'yes' + term)
        cli('log', '1', 'decoy')
        rows = json.loads(cli('find', term, '-o', 'json')[1])
        assert [row['id'] for row in rows] == [1]
        assert rows[0]['matched_log_ids'] == [1]
        assert 'decoy' not in cli('find', term)[1]
        assert len(json.loads(cli('find', 'pre%_', '--wildcards', '-o', 'json')[1])) == 2

    def test_pages(self, cli):
        """Page only matching logs, leaving the node limit and legacy shape intact."""
        import json
        cli('add', 'first', '-p', 'A')
        cli('add', 'second', '-p', 'B')
        for body in ('hit one', 'miss', 'hit two', 'hit three with enough context for a preview'):
            cli('log', '1', body)
        cli('log', '2', 'hit four')
        args = ('find', 'hit', '--limit', '1')
        legacy, = json.loads(cli(*args, '-o', 'json')[1])
        assert legacy['matched_log_ids'] == [1, 3, 4] and 'matched_log_total' not in legacy
        page = (*args, '--log-limit', '2')
        first, = json.loads(cli(*page, '-o', 'json')[1])
        assert first['matched_log_total'] == 3 and first['matched_log_omitted'] == 1
        assert first['matched_log_next_offset'] == 2
        second, = json.loads(cli(*page, '--log-offset', str(first['matched_log_next_offset']), '-o', 'json')[1])
        assert first['matched_log_ids'] + second['matched_log_ids'] == legacy['matched_log_ids']
        assert second['matched_log_next_offset'] is None
        text = cli(*page)[1]
        assert text.count('log: ') == 2 and 'three' not in text and '--log-offset 2' in text
        full = cli(*args)[1]
        assert 'three' in full and 'three' in cli(*page, '--log-offset', '2')[1]
        assert '#L1 ' in text and '#L3 ' in text and len(text.encode()) < len(full.encode())
        both = json.loads(cli('find', 'hit', '--log-limit', '2', '-o', 'json')[1])
        assert [row['matched_log_ids'] for row in both] == [[1, 3], [5]]
        assert both[1]['matched_log_next_offset'] is None
        for option in ('--log-offset', '--log-limit'):
            assert cli(*args, option, '-1')[0] != 0

    def test_scope_at_variable_limit(self, cli, tmp_db, monkeypatch):
        """Reserve SQL parameters for the search term even when the scope fills a batch."""
        import json
        cli("add", "root")
        for title in ("one", "two", "three", "four", "five"):
            cli("add", title, "--parent", "1")
        connect = tmp_db.db_connect

        def small_connection():
            con = connect()
            if hasattr(con, "setlimit"):
                con.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 4)
            return con

        monkeypatch.setattr(tmp_db, "db_connect", small_connection)
        result = cli("find", "%", "--wildcards", "--parent", "1", "--in", "title", "-o", "json")
        assert [row["id"] for row in json.loads(result[1])] == [2, 3, 4, 5, 6]

    def test_scope_sql(self, cli, tmp_db, monkeypatch):
        """Every LIKE probe includes the intersection of both scopes in SQL."""
        cli('add', 'root')
        cli('add', 'target', '--parent', '1')
        cli('add', 'target nested', '--parent', '2')
        statements = []
        connect = tmp_db.db_connect

        def trace():
            con = connect()
            con.set_trace_callback(statements.append)
            return con

        monkeypatch.setattr(tmp_db, 'db_connect', trace)
        text = cli('find', 'target', '--root', '1', '--parent', '1')[1]
        assert '1 hits' in text and 'nested' not in text
        probes = [sql for sql in statements if ' LIKE ' in sql]
        assert probes and all(' IN (2)' in sql for sql in probes)
