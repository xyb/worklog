"""Tests for import_apply (extracted from the original test_wl.py monolith)."""
import sqlite3
import pytest


class TestImport:
    def test_import_nested_children(self, cli, tmp_db):
        import json, tempfile, os
        spec = {"add": [
            {"ref": "m", "title": "2026-05", "props": {"type.date": "month"}, "children": [
                {"ref": "p", "title": "project", "props": {"type.para": "project"}, "priority": "A", "tags": ["work"],
                 "children": [
                     {"title": "children", "priority": "B", "status": "DONE",
                      "tags": ["x"], "logs": ["finished"]}
                 ]}
            ]}
        ]}
        f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(spec, f)
        f.close()
        code, out, _ = cli("import", f.name)
        os.unlink(f.name)
        assert code == 0
        assert "added 3" in out
        con = tmp_db.db_connect()
        # parent-child link
        p = con.execute("SELECT id FROM node WHERE title='project'").fetchone()
        c = con.execute("SELECT parent_id, status FROM node WHERE title='children'").fetchone()
        assert c["parent_id"] == p["id"]
        assert c["status"] == "DONE"
        # log + tag
        assert con.execute("SELECT COUNT(*) FROM log WHERE body='finished'").fetchone()[0] == 1

    def test_import_parent_ref(self, cli, tmp_db):
        import json, tempfile, os
        spec = {"add": [
            {"ref": "proj", "title": "P", "props": {"type.para": "project"}},
            {"title": "task under P", "parent_ref": "proj"},
        ]}
        f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(spec, f); f.close()
        code, out, _ = cli("import", f.name)
        os.unlink(f.name)
        assert code == 0
        con = tmp_db.db_connect()
        proj = con.execute("SELECT id FROM node WHERE title='P'").fetchone()
        t = con.execute("SELECT parent_id FROM node WHERE title='task under P'").fetchone()
        assert t["parent_id"] == proj["id"]

    def test_import_classifies_via_props(self, cli, tmp_db):
        # import carries the real type.* props. Classification derives from them, and the
        # TODO-default is derived too: a bare node / habit → TODO, a project / date node → not.
        import json, tempfile, os
        from worklog import queries
        spec = {"add": [
            {"ref": "p", "title": "proj", "props": {"type.para": "project"}},
            {"title": "bare"},                                   # no type.* → plain task
            {"title": "run", "props": {"type.habit": "true"}},
            {"title": "2026-W25", "props": {"type.date": "week"}, "parent_ref": "p"},
        ]}
        f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(spec, f); f.close()
        code, _, _ = cli("import", f.name)
        os.unlink(f.name)
        assert code == 0
        con = tmp_db.db_connect()
        def info(title):
            r = con.execute("SELECT id, status FROM node WHERE title=?", (title,)).fetchone()
            return queries.node_type_from_props(queries.node_props(con, r["id"])), r["status"]
        assert info("proj") == ("project", None)    # project: classified, no TODO default
        assert info("bare") == ("task", "TODO")      # bare work item → TODO
        assert info("run") == ("habit", "TODO")       # habit work item → TODO
        # a type.date import auto-completes the span from the canonical title (straight from type.*)
        wk = con.execute("SELECT id FROM node WHERE title='2026-W25'").fetchone()
        assert info("2026-W25")[0] == "week"
        assert queries._prop_value(con, wk["id"], "date.period") == "2026-W25"
        assert queries._prop_value(con, wk["id"], "date.start") == "2026-06-15"
        con.close()

    def test_import_update(self, cli, tmp_db):
        cli("add", "task")
        import json, tempfile, os
        spec = {"update": [{"id": 1, "status": "DONE", "add_tags": ["urgent"], "add_logs": ["backfilled"]}]}
        f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(spec, f); f.close()
        code, out, _ = cli("import", f.name)
        os.unlink(f.name)
        assert "updated 1" in out
        con = tmp_db.db_connect()
        n = con.execute("SELECT status, closed_at FROM node WHERE id=1").fetchone()
        assert n["status"] == "DONE" and n["closed_at"]
        assert con.execute("SELECT 1 FROM tag WHERE node_id=1 AND tag='urgent'").fetchone()

    def test_import_update_tags_key_rejected(self, cli, tmp_db):
        """update {tags: ...} is a footgun — silently ignored (not add_tags). Reject it
        with a pointer to add_tags/remove_tags instead of no-op'ing."""
        cli("add", "task")
        import json, tempfile, os
        spec = {"update": [{"id": 1, "tags": "sneaky"}]}
        f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(spec, f); f.close()
        code, out, err = cli("import", f.name)
        os.unlink(f.name)
        assert code != 0
        assert "add_tags" in (out + err)

    def test_import_dry_run_no_write(self, cli, tmp_db):
        import json, tempfile, os
        spec = {"add": [{"title": "should-not-write"}]}
        f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(spec, f); f.close()
        code, out, _ = cli("import", f.name, "--dry-run")
        os.unlink(f.name)
        assert "dry-run" in out and "add 1" in out
        con = tmp_db.db_connect()
        assert con.execute("SELECT COUNT(*) FROM node WHERE title='should-not-write'").fetchone()[0] == 0

    def test_import_bad_parent_ref_rolls_back(self, cli, tmp_db):
        import json, tempfile, os
        spec = {"add": [
            {"title": "good"},
            {"title": "bad", "parent_ref": "does not exist"},
        ]}
        f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(spec, f); f.close()
        code, _, err = cli("import", f.name)
        os.unlink(f.name)
        assert code != 0 and "rolled back" in err
        con = tmp_db.db_connect()
        # rollback: good should not remain either
        assert con.execute("SELECT COUNT(*) FROM node WHERE title='good'").fetchone()[0] == 0


class TestApply:
    def _apply(self, cli, text, *extra):
        import tempfile, os
        f = tempfile.NamedTemporaryFile("w", suffix=".wld", delete=False, encoding="utf-8")
        f.write(text)
        f.close()
        code, out, err = cli("apply", f.name, *extra)
        os.unlink(f.name)
        return code, out, err

    def test_apply_add_nested(self, cli, tmp_db):
        code, out, _ = self._apply(cli,
            "+ [ ] [#A] P :work:\n"
            "+   [x] [#A] subtask :x:\n")
        assert code == 0 and "added 2" in out
        con = tmp_db.db_connect()
        p = con.execute("SELECT id FROM node WHERE title='P'").fetchone()
        c = con.execute("SELECT parent_id, status FROM node WHERE title='subtask'").fetchone()
        assert c["parent_id"] == p["id"] and c["status"] == "DONE"

    def test_apply_add_with_type_para_prop_classifies(self, cli, tmp_db):
        # a `+` node carrying @prop type.para=project derives node_type=project
        # (classification reads back from the type.* props)
        from worklog import node_types as nt, queries
        code, out, _ = self._apply(cli,
            "+ [ ] new-thing\n"
            "  @prop type.para=project\n")
        assert code == 0
        con = tmp_db.db_connect()
        nid = con.execute("SELECT id FROM node WHERE title='new-thing'").fetchone()["id"]
        assert queries.node_type_from_props(queries.node_props(con, nid)) == "project"
        con.close()

    def test_apply_add_with_type_date_prop_completes_period(self, cli, tmp_db):
        # regression: a `+` node carrying a raw @prop type.date=week must still get its
        # date.period/start/end derived — the prop path sets the level, sync_time_node_dates
        # completes the span.
        from worklog import queries
        code, out, _ = self._apply(cli,
            "+ [ ] 2026-W25\n"
            "  @prop type.date=week\n")
        assert code == 0
        con = tmp_db.db_connect()
        nid = con.execute("SELECT id FROM node WHERE title='2026-W25'").fetchone()["id"]
        assert queries._prop_value(con, nid, "date.period") == "2026-W25"
        assert queries._prop_value(con, nid, "date.start") == "2026-06-15"
        assert queries._prop_value(con, nid, "date.end") == "2026-06-21"
        con.close()

    def test_apply_update_type_date_prop_completes_period(self, cli, tmp_db):
        # regression: `~ #id` + `prop type.date=week` on an existing node must complete it too.
        from worklog import queries
        cli("add", "2026-W25")
        self._apply(cli, "~ #1\n  prop type.date=week\n")
        con = tmp_db.db_connect()
        assert queries._prop_value(con, 1, "date.period") == "2026-W25"
        assert queries._prop_value(con, 1, "date.start") == "2026-06-15"
        con.close()

    def test_apply_anchor_parent(self, cli, tmp_db):
        cli("add", "project", "--para", "project")  # id 1
        code, out, _ = self._apply(cli,
            "  #1 project\n"
            "+   [ ] [#B] new subtask\n")
        assert code == 0 and "added 1" in out
        con = tmp_db.db_connect()
        c = con.execute("SELECT parent_id FROM node WHERE title='new subtask'").fetchone()
        assert c["parent_id"] == 1

    def test_apply_update_fields(self, cli, tmp_db):
        cli("add", "task")  # id 1, TODO
        code, out, _ = self._apply(cli, "~ #1\n  status DONE\n  priority A\n")
        assert "updated 1" in out
        con = tmp_db.db_connect()
        n = con.execute("SELECT status, priority, closed_at FROM node WHERE id=1").fetchone()
        assert n["status"] == "DONE" and n["priority"] == "A" and n["closed_at"]

    # ── anti-wipe: core safety tests (2026-05-28 safety hardening requirement) ──
    def test_apply_update_only_touches_declared_fields(self, cli, tmp_db):
        """only status changes; priority/title/tag/prop all preserved (no wipe)"""
        cli("add", "original title", "-p", "A", "-t", "keep1,keep2")
        cli("set", "1", "owner", "xyb")
        cli("link", "1", "some doc")
        # only update status
        self._apply(cli, "~ #1\n  status DONE\n")
        con = tmp_db.db_connect()
        n = con.execute("SELECT title, priority, status FROM node WHERE id=1").fetchone()
        assert n["status"] == "DONE"
        assert n["title"] == "original title"      # untouched
        assert n["priority"] == "A"        # untouched
        tags = {r["tag"] for r in con.execute("SELECT tag FROM tag WHERE node_id=1 AND deleted_at IS NULL")}
        assert tags == {"keep1", "keep2"}  # not wiped
        assert con.execute("SELECT value FROM prop WHERE node_id=1 AND key='owner'").fetchone()["value"] == "xyb"
        assert con.execute("SELECT 1 FROM link WHERE node_id=1 AND vault_doc='some doc'").fetchone()  # not wiped

    def test_apply_clear_priority(self, cli, tmp_db):
        cli("add", "t", "-p", "A")
        self._apply(cli, "~ #1\n  priority -\n")
        con = tmp_db.db_connect()
        assert con.execute("SELECT priority FROM node WHERE id=1").fetchone()["priority"] is None

    def test_apply_add_remove_tag(self, cli, tmp_db):
        cli("add", "t", "-t", "old1,old2")
        self._apply(cli, "~ #1\n  +tag new\n  -tag old1\n")
        con = tmp_db.db_connect()
        tags = {r["tag"] for r in con.execute("SELECT tag FROM tag WHERE node_id=1 AND deleted_at IS NULL")}
        assert tags == {"old2", "new"}

    def test_apply_set_remove_prop(self, cli, tmp_db):
        cli("add", "t")
        cli("set", "1", "a", "1")
        self._apply(cli, "~ #1\n  prop b=2\n  -prop a\n")
        con = tmp_db.db_connect()
        props = {r["key"]: r["value"] for r in con.execute("SELECT key,value FROM prop WHERE node_id=1 AND deleted_at IS NULL")}
        assert props == {"b": "2"}

    def test_apply_set_relation_via_prop(self, cli, tmp_db):
        # Relations are `relation.*` props, so apply's `prop k=v` field-op is the declarative
        # path for a dependency edge — the AI can express "block" without a dedicated op, and the
        # reverse (`=blocked-by`) still derives at read time. (Capability matrix, wl safety net.)
        from worklog.graph import relation_view
        cli("add", "upstream")    # 1
        cli("add", "downstream")  # 2
        self._apply(cli, "~ #1\n  prop relation.block=2\n")
        con = tmp_db.db_connect()
        assert 2 in relation_view(con, 1)["block"]
        assert 1 in relation_view(con, 2)["blocked_by"]

    def test_apply_plus_log_does_not_set_a_goal(self, cli, tmp_db):
        # Footgun guard: `+log` writes a PLAIN log — it does NOT set a reserved-tag goal, even if
        # the text starts "goal:". The declarative goal op is the dedicated `goal` field-op below;
        # `+log goal: …` is just a note, so a writer isn't fooled into thinking it set the goal.
        cli("add", "t")
        self._apply(cli, "~ #1\n  +log goal: ship it today\n")
        con = tmp_db.db_connect()
        assert con.execute("SELECT COUNT(*) FROM log WHERE tag='goal' AND deleted_at IS NULL").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM log WHERE deleted_at IS NULL").fetchone()[0] >= 1

    def test_apply_goal_field_op(self, cli, tmp_db):
        # `goal <text>` field-op — the declarative form of `wl goal set`: a reserved-tag `goal` log.
        cli("add", "t")
        self._apply(cli, "~ #1\n  goal ship the report today\n")
        con = tmp_db.db_connect()
        row = con.execute("SELECT body FROM log WHERE node_id=1 AND tag='goal' AND deleted_at IS NULL "
                          "ORDER BY id DESC LIMIT 1").fetchone()
        assert row is not None and row["body"] == "ship the report today"

    def test_apply_summary_field_op(self, cli, tmp_db):
        # `summary <text>` field-op — the declarative form of `wl recap`: a reserved-tag `summary` log.
        cli("add", "t")
        self._apply(cli, "~ #1\n  summary shipped it, copy still TBD\n")
        con = tmp_db.db_connect()
        row = con.execute("SELECT body FROM log WHERE node_id=1 AND tag='summary' AND deleted_at IS NULL "
                          "ORDER BY id DESC LIMIT 1").fetchone()
        assert row is not None and row["body"] == "shipped it, copy still TBD"

    def test_apply_metric_field_op(self, cli, tmp_db):
        # `+metric tag [value] [unit]` field-op — a node-level metric datapoint (carrier log + point),
        # the declarative form of `wl metric add` / `wl log --metric`.
        cli("add", "t")
        self._apply(cli, "~ #1\n  +metric steps 5000 count\n")
        con = tmp_db.db_connect()
        row = con.execute("SELECT tag, value_num, unit FROM metric WHERE node_id=1 AND deleted_at IS NULL "
                          "ORDER BY id DESC LIMIT 1").fetchone()
        assert row["tag"] == "steps" and row["value_num"] == 5000 and row["unit"] == "count"

    def test_apply_metric_marker_no_value(self, cli, tmp_db):
        # a bare `+metric checkin` (no value) is a marker datapoint — like `wl tick` / `wl checkin`.
        cli("add", "t")
        self._apply(cli, "~ #1\n  +metric checkin\n")
        con = tmp_db.db_connect()
        assert con.execute("SELECT COUNT(*) FROM metric WHERE node_id=1 AND tag='checkin' "
                           "AND deleted_at IS NULL").fetchone()[0] == 1

    def test_apply_add_node_with_metric_sub(self, cli, tmp_db):
        # `@metric` sub-line on a `+` add — a new node can carry a datapoint at creation.
        self._apply(cli, "+ [ ] health check\n  @metric glucose 5.4 mmol/L\n")
        con = tmp_db.db_connect()
        nid = con.execute("SELECT id FROM node WHERE title='health check' AND deleted_at IS NULL").fetchone()["id"]
        row = con.execute("SELECT tag, value_num, unit FROM metric WHERE node_id=? AND deleted_at IS NULL",
                          (nid,)).fetchone()
        assert row["tag"] == "glucose" and row["value_num"] == 5.4 and row["unit"] == "mmol/L"

    def test_apply_scheduled_sets_rough_column_not_precise_sched(self, cli, tmp_db):
        # The two schedule field-ops are distinct: `scheduled` writes the ROUGH node.scheduled_date
        # hint and no sched-table row; `sched` (below) writes the PRECISE row that makes `wl day`
        # call the task "planned". Pinned so the pair can't silently merge.
        cli("add", "t")
        self._apply(cli, "~ #1\n  scheduled 2026-08-01\n")
        con = tmp_db.db_connect()
        assert con.execute("SELECT scheduled_date FROM node WHERE id=1").fetchone()["scheduled_date"] is not None
        assert con.execute("SELECT COUNT(*) FROM sched WHERE node_id=1").fetchone()[0] == 0

    def test_apply_sched_field_op_writes_precise_row(self, cli, tmp_db):
        # `sched <date>` — the declarative `wl sched`: a real sched-table row (idempotent per date).
        cli("add", "t")
        self._apply(cli, "~ #1\n  sched 2026-08-01\n")
        self._apply(cli, "~ #1\n  sched 2026-08-01\n")   # idempotent — still one row
        con = tmp_db.db_connect()
        rows = con.execute("SELECT on_date FROM sched WHERE node_id=1 AND deleted_at IS NULL").fetchall()
        assert len(rows) == 1 and rows[0]["on_date"] == "2026-08-01"

    def test_apply_recur_field_op(self, cli, tmp_db):
        # `recur <rule>` — the declarative `wl sched --recur`: a normalised recurrence row.
        cli("add", "t")
        self._apply(cli, "~ #1\n  recur weekly:Mon,Fri\n")
        con = tmp_db.db_connect()
        row = con.execute("SELECT recurrence FROM sched WHERE node_id=1 AND recurrence IS NOT NULL "
                          "AND deleted_at IS NULL").fetchone()
        assert row is not None and "weekly" in row["recurrence"]

    def test_apply_sched_clear(self, cli, tmp_db):
        # `-sched` clears every schedule row for the node (declarative `wl sched --clear`).
        cli("add", "t")
        self._apply(cli, "~ #1\n  sched 2026-08-01\n")
        self._apply(cli, "~ #1\n  -sched\n")
        con = tmp_db.db_connect()
        assert con.execute("SELECT COUNT(*) FROM sched WHERE node_id=1 AND deleted_at IS NULL").fetchone()[0] == 0

    # --- regressions for the #L-target / reuse defects found in review ---

    def test_apply_delete_node_is_not_hijacked_by_an_L_token_in_the_line(self, cli, tmp_db):
        # `#L<n>` only names a log when it is the line's FIRST token. A GitHub permalink (or any
        # `#L42` in trailing text) must not turn a node delete into a log delete (was: data loss).
        cli("add", "doomed")           # node 1 — the intended delete target, no logs of its own
        cli("add", "unrelated")        # node 2
        cli("log", "2", "a log")       # log 1, on the UNRELATED node
        self._apply(cli, "- #1 (superseded by https://github.com/o/r/blob/main/f.py#L1)\n")
        con = tmp_db.db_connect()
        # the node went (so the node path ran), and the unrelated log #L1 was NOT touched
        assert con.execute("SELECT deleted_at FROM node WHERE id=1").fetchone()["deleted_at"] is not None
        assert con.execute("SELECT deleted_at FROM log WHERE id=1").fetchone()["deleted_at"] is None
        assert con.execute("SELECT deleted_at FROM node WHERE id=2").fetchone()["deleted_at"] is None

    def test_apply_update_node_is_not_hijacked_by_a_lowercase_l_token(self, cli, tmp_db):
        # `#l10n` in a title must not be read as log #L10 (case-sensitive + anchored).
        cli("add", "old title")        # node 1
        self._apply(cli, "~ #1 fix #l10n rendering\n")
        con = tmp_db.db_connect()
        assert con.execute("SELECT title FROM node WHERE id=1").fetchone()["title"] == "fix #l10n rendering"

    def test_apply_log_at_keeps_the_logs_own_date(self, cli, tmp_db):
        # a bare HH:MM re-times the log within ITS OWN local day — never moves it to today
        # (parity with `wl relog --at`, which both now share via helpers._resolve_log_at).
        from worklog import timeutil as _tu
        cli("add", "t")
        cli("log", "1", "backfilled", "-d", "2026-06-01")
        con = tmp_db.db_connect()
        lid = con.execute("SELECT id FROM log WHERE node_id=1 AND deleted_at IS NULL").fetchone()["id"]
        self._apply(cli, f"~ #L{lid}\n  at 09:30\n")
        ts = con.execute("SELECT logged_at FROM log WHERE id=?", (lid,)).fetchone()["logged_at"]
        assert _tu.local_day_of(ts) == "2026-06-01"
        assert _tu.utc_to_local(ts)[11:16] == "09:30"

    def test_apply_recur_resumes_a_stopped_rule_instead_of_duplicating(self, cli, tmp_db):
        # idempotent by BASE rule (like `wl sched --recur`): re-adding `daily` over a stopped
        # `daily;until=…` reactivates that row rather than leaving a stale duplicate behind.
        cli("add", "t")
        cli("sched", "1", "--recur", "daily")
        cli("sched", "stop", "1")
        self._apply(cli, "~ #1\n  recur daily\n")
        con = tmp_db.db_connect()
        rows = con.execute("SELECT recurrence FROM sched WHERE node_id=1 AND recurrence IS NOT NULL "
                           "AND deleted_at IS NULL").fetchall()
        assert len(rows) == 1 and rows[0]["recurrence"] == "daily"

    def test_apply_body_dash_clears_a_node_body_and_is_rejected_on_a_log(self, cli, tmp_db):
        # `-` clears, matching every other settable field; a log body can't be cleared (delete it).
        cli("add", "t")
        self._apply(cli, "~ #1\n  body some text\n")
        self._apply(cli, "~ #1\n  body -\n")
        con = tmp_db.db_connect()
        assert con.execute("SELECT body FROM node WHERE id=1").fetchone()["body"] is None
        cli("log", "1", "a log")
        lid = con.execute("SELECT id FROM log WHERE node_id=1 AND deleted_at IS NULL").fetchone()["id"]
        code, _, err = self._apply(cli, f"~ #L{lid}\n  body -\n")
        assert code != 0 and "cannot be cleared" in err

    def test_apply_metric_unit_matches_the_command_tokenizer(self, cli, tmp_db):
        # apply and `wl metric` share one spec tokenizer, so a trailing word can't drift into the unit
        cli("add", "t")
        self._apply(cli, "~ #1\n  +metric glucose 5.4 mmol/L extra\n")
        con = tmp_db.db_connect()
        row = con.execute("SELECT unit FROM metric WHERE node_id=1 AND deleted_at IS NULL").fetchone()
        assert row["unit"] == "mmol/L"

    def test_apply_date_label_set_and_clear(self, cli, tmp_db):
        # top-level `@date <date> <label>` writes the date_meta table (declarative `wl dateinfo`);
        # it hangs off no node — the table is keyed by date. A `-` label clears it.
        self._apply(cli, "@date 2026-10-01 National Day\n")
        con = tmp_db.db_connect()
        row = con.execute("SELECT label FROM date_meta WHERE date='2026-10-01' "
                          "AND deleted_at IS NULL").fetchone()
        assert row is not None and row["label"] == "National Day"
        self._apply(cli, "@date 2026-10-01 -\n")
        assert con.execute("SELECT COUNT(*) FROM date_meta WHERE date='2026-10-01' "
                           "AND deleted_at IS NULL").fetchone()[0] == 0

    def test_apply_date_invalid_rejected_before_write(self, cli, tmp_db):
        code, _, err = self._apply(cli, "@date notadate Holiday\n")
        assert code != 0 and "invalid @date" in err
        con = tmp_db.db_connect()
        assert con.execute("SELECT COUNT(*) FROM date_meta").fetchone()[0] == 0

    def _one_log_id(self, tmp_db):
        con = tmp_db.db_connect()
        return con.execute("SELECT id FROM log WHERE deleted_at IS NULL ORDER BY id LIMIT 1").fetchone()["id"]

    def test_apply_log_target_body_rewrites_the_log(self, cli, tmp_db):
        # `~ #L<id>` with `body <text>` — the declarative `wl relog`.
        cli("add", "t")
        cli("log", "1", "original")
        lid = self._one_log_id(tmp_db)
        self._apply(cli, f"~ #L{lid}\n  body corrected content\n")
        con = tmp_db.db_connect()
        assert con.execute("SELECT body FROM log WHERE id=?", (lid,)).fetchone()["body"] == "corrected content"

    def test_apply_log_target_retag_and_clear(self, cli, tmp_db):
        # `retag <tag>` — the declarative `wl retag`; `note`/`none`/`-`/empty clears back to a plain note.
        cli("add", "t")
        cli("log", "1", "x")
        lid = self._one_log_id(tmp_db)
        self._apply(cli, f"~ #L{lid}\n  retag goal\n")
        con = tmp_db.db_connect()
        assert con.execute("SELECT tag FROM log WHERE id=?", (lid,)).fetchone()["tag"] == "goal"
        self._apply(cli, f"~ #L{lid}\n  retag note\n")
        assert con.execute("SELECT tag FROM log WHERE id=?", (lid,)).fetchone()["tag"] is None

    def test_apply_delete_log_target(self, cli, tmp_db):
        # `- #L<id>` deletes ONE log (declarative `wl unlog`), not a node subtree.
        cli("add", "t")
        cli("log", "1", "x")
        lid = self._one_log_id(tmp_db)
        self._apply(cli, f"- #L{lid}\n")
        con = tmp_db.db_connect()
        assert con.execute("SELECT deleted_at FROM log WHERE id=?", (lid,)).fetchone()["deleted_at"] is not None
        assert con.execute("SELECT COUNT(*) FROM node WHERE id=1 AND deleted_at IS NULL").fetchone()[0] == 1

    def test_apply_node_body_field_op(self, cli, tmp_db):
        # `body <text>` on a NODE target sets node.body (the column wl-diff previously couldn't reach).
        cli("add", "t")
        self._apply(cli, "~ #1\n  body some node body\n")
        con = tmp_db.db_connect()
        assert con.execute("SELECT body FROM node WHERE id=1").fetchone()["body"] == "some node body"

    def test_apply_log_target_validation(self, cli, tmp_db):
        # a missing log, and a log-only field-op used on a node, both fail whole-diff validation
        cli("add", "t")
        code, _, err = self._apply(cli, "~ #L9999\n  body x\n")
        assert code != 0 and "no log #L9999" in err
        code, _, err = self._apply(cli, "~ #1\n  retag goal\n")
        assert code != 0 and "only applies to a log target" in err

    def test_apply_spent_field_op_records_a_clock(self, cli, tmp_db):
        # `spent <duration>` — a COMPLETED clock ending now (declarative `wl spent`); `90` / `1h30m`.
        # Live `start`/`stop` stay command-only: a timer running "now" is imperative state.
        cli("add", "t")
        self._apply(cli, "~ #1\n  spent 1h30m\n")
        con = tmp_db.db_connect()
        row = con.execute("SELECT elapsed_sec FROM clock WHERE node_id=1 AND deleted_at IS NULL").fetchone()
        assert row["elapsed_sec"] == 90 * 60

    def test_apply_spent_invalid_duration_rejected_before_write(self, cli, tmp_db):
        cli("add", "t")
        code, _, err = self._apply(cli, "~ #1\n  spent bogus\n")
        assert code != 0 and "duration" in err
        con = tmp_db.db_connect()
        assert con.execute("SELECT COUNT(*) FROM clock WHERE node_id=1").fetchone()[0] == 0

    def test_apply_sched_and_recur_invalid_rejected_before_write(self, cli, tmp_db):
        # Whole-diff validation: a bad date / rule aborts before ANY write (no partial apply).
        cli("add", "t")
        code, _, err = self._apply(cli, "~ #1\n  sched notadate\n")
        assert code != 0 and "invalid sched date" in err
        code, _, err = self._apply(cli, "~ #1\n  recur bogus\n")
        assert code != 0 and "recurrence" in err
        con = tmp_db.db_connect()
        assert con.execute("SELECT COUNT(*) FROM sched WHERE node_id=1").fetchone()[0] == 0

    def test_apply_move_parent(self, cli, tmp_db):
        cli("add", "p1", "--para", "project")  # 1
        cli("add", "p2", "--para", "project")  # 2
        cli("add", "t", "--parent", "1")  # 3
        self._apply(cli, "~ #3\n  parent 2\n")
        con = tmp_db.db_connect()
        assert con.execute("SELECT parent_id FROM node WHERE id=3").fetchone()["parent_id"] == 2

    def test_apply_unindented_fieldop_hints_indent(self, cli, tmp_db):
        """A field op written flush-left under ~ (a common mistake) must produce an
        actionable 'indent it' error, not a bare 'cannot parse'."""
        cli("add", "p1", "--para", "project")  # 1
        cli("add", "t")      # 2
        code, out, err = self._apply(cli, "~ #2\nparent 1\n")  # parent not indented
        msg = out + err
        assert code != 0
        assert "indent" in msg.lower(), f"expected an indent hint, got: {msg!r}"
        assert "parent 1" in msg  # name the offending line
        assert "cannot parse" not in msg.lower()  # the old misleading error is gone

    def test_apply_update_bad_priority_rejected(self, cli, tmp_db):
        cli("add", "t", "-p", "A")
        code, _, err = self._apply(cli, "~ #1\n  priority Z\n")
        assert code != 0 and "invalid priority" in err
        con = tmp_db.db_connect()
        assert con.execute("SELECT priority FROM node WHERE id=1").fetchone()["priority"] == "A"  # not corrupted

    def test_apply_update_bad_status_rejected(self, cli, tmp_db):
        cli("add", "t")
        code, _, err = self._apply(cli, "~ #1\n  status FINISHED\n")
        assert code != 0 and "invalid status" in err

    def test_apply_update_bad_parent_rejected(self, cli, tmp_db):
        cli("add", "t")
        code, _, err = self._apply(cli, "~ #1\n  parent 999\n")
        assert code != 0 and "parent #999 does not exist" in err

    def test_apply_update_unknown_fieldop_rejected(self, cli, tmp_db):
        cli("add", "t")
        code, _, err = self._apply(cli, "~ #1\n  frobnicate yes\n")
        assert code != 0 and "unparseable field-op" in err

    def test_apply_update_title_clear_rejected(self, cli, tmp_db):
        cli("add", "t")
        code, _, err = self._apply(cli, "~ #1\n  title -\n")
        assert code != 0 and "title cannot be cleared" in err

    def test_apply_update_no_fieldops_rejected(self, cli, tmp_db):
        cli("add", "t")
        code, _, err = self._apply(cli, "~ #1\n")
        assert code != 0 and "has no field operations" in err

    def test_apply_delete(self, cli, tmp_db):
        cli("add", "delete me")  # id 1
        code, out, _ = self._apply(cli, "- #1 delete me\n")
        assert "deleted 1" in out
        con = tmp_db.db_connect()
        assert con.execute("SELECT COUNT(*) FROM node WHERE id=1 AND deleted_at IS NULL").fetchone()[0] == 0

    def test_apply_subfields(self, cli, tmp_db):
        code, out, _ = self._apply(cli,
            "+ [x] [#A] task\n"
            "+   @log progress note\n"
            "+   @link some doc\n"
            "+   @prop owner=xyb\n")
        assert code == 0
        con = tmp_db.db_connect()
        nid = con.execute("SELECT id FROM node WHERE title='task'").fetchone()["id"]
        assert con.execute("SELECT 1 FROM log WHERE node_id=? AND body='progress note'", (nid,)).fetchone()
        assert con.execute("SELECT 1 FROM link WHERE node_id=? AND vault_doc='some doc'", (nid,)).fetchone()
        assert con.execute("SELECT value FROM prop WHERE node_id=? AND key='owner'", (nid,)).fetchone()["value"] == "xyb"


    def test_apply_dry_run_no_write(self, cli, tmp_db):
        code, out, _ = self._apply(cli, "+ [ ] no-write\n", "--dry-run")
        assert "dry-run" in out
        con = tmp_db.db_connect()
        assert con.execute("SELECT COUNT(*) FROM node WHERE title='no-write'").fetchone()[0] == 0

    def test_apply_validation_errors(self, cli, tmp_db):
        code, _, err = self._apply(cli,
            "+ [ ] #99 new with id\n"
            "- #888 delete missing\n")
        assert code != 0
        assert "add should not carry #id" in err and "#888 does not exist" in err

    def test_apply_tilde_no_id_rejected(self, cli, tmp_db):
        code, _, err = self._apply(cli, "~ [x] no id\n")
        assert code != 0 and "requires #id" in err

    def test_apply_status_doing(self, cli, tmp_db):
        cli("add", "t")  # id 1
        self._apply(cli, "~ #1\n  status DOING\n")
        con = tmp_db.db_connect()
        assert con.execute("SELECT status FROM node WHERE id=1").fetchone()["status"] == "DOING"

    # ── inline shorthand (same as node list; only touches declared fields) ──
    def test_apply_inline_marker_only(self, cli, tmp_db):
        """~ [x] #1 only updates status, leaves priority/title alone"""
        cli("add", "original name", "-p", "A")
        self._apply(cli, "~ [x] #1\n")
        con = tmp_db.db_connect()
        n = con.execute("SELECT status, priority, title FROM node WHERE id=1").fetchone()
        assert n["status"] == "DONE"
        assert n["priority"] == "A" and n["title"] == "original name"  # not declared = unchanged

    def test_apply_inline_priority_only_no_marker(self, cli, tmp_db):
        """~ [#B] #1 no marker → status untouched"""
        cli("add", "t")  # status TODO
        self._apply(cli, "~ [#B] #1\n")
        con = tmp_db.db_connect()
        n = con.execute("SELECT status, priority FROM node WHERE id=1").fetchone()
        assert n["priority"] == "B"
        assert n["status"] == "TODO"  # no marker = status unchanged

    def test_apply_inline_title_only(self, cli, tmp_db):
        cli("add", "old title", "-p", "A")
        self._apply(cli, "~ #1 new title\n")
        con = tmp_db.db_connect()
        n = con.execute("SELECT title, priority, status FROM node WHERE id=1").fetchone()
        assert n["title"] == "new title"
        assert n["priority"] == "A"  # untouched

    def test_apply_inline_all_three(self, cli, tmp_db):
        cli("add", "old")
        self._apply(cli, "~ [x] [#A] #1 new name\n")
        con = tmp_db.db_connect()
        n = con.execute("SELECT status, priority, title FROM node WHERE id=1").fetchone()
        assert n["status"] == "DONE" and n["priority"] == "A" and n["title"] == "new name"

    def test_apply_inline_plus_fieldops(self, cli, tmp_db):
        """inline shorthand combined with following indented field operations"""
        cli("add", "t", "-t", "old")
        self._apply(cli, "~ [x] #1\n  +tag urgent\n  -tag old\n")
        con = tmp_db.db_connect()
        n = con.execute("SELECT status FROM node WHERE id=1").fetchone()
        assert n["status"] == "DONE"
        tags = {r["tag"] for r in con.execute("SELECT tag FROM tag WHERE node_id=1 AND deleted_at IS NULL")}
        assert tags == {"urgent"}

    def test_apply_inline_bad_priority_rejected(self, cli, tmp_db):
        cli("add", "t", "-p", "A")
        code, _, err = self._apply(cli, "~ [#Z] #1\n")
        # [#Z] is not a valid priority marker; _parse_node_line treats it as no priority + title
        # verify at least that priority is not corrupted
        con = tmp_db.db_connect()
        assert con.execute("SELECT priority FROM node WHERE id=1").fetchone()["priority"] == "A"


class TestImportUpdateMove:
    """import update supports parent(move) + remove_tags (fix for silent parent-ignore bug)"""

    def _imp(self, cli, tmp_path, obj):
        import json
        f = tmp_path / "u.json"
        f.write_text(json.dumps(obj), encoding="utf-8")
        return cli("import", str(f))

    def test_import_update_parent_moves_node(self, cli, tmp_path):
        cli("add", "p1", "--para", "project")   # 1
        cli("add", "p2", "--para", "project")   # 2
        cli("add", "t", "--parent", "1")  # 3
        self._imp(cli, tmp_path, {"update": [{"id": 3, "parent": 2}]})
        code, out, _ = cli("focus", "3")
        assert "#2" in out  # upstream is now p2

    def test_import_update_bad_parent_rejected(self, cli, tmp_path):
        cli("add", "t")  # 1
        code, _, _ = self._imp(cli, tmp_path, {"update": [{"id": 1, "parent": 999}]})
        assert code != 0

    def test_import_update_remove_tags(self, cli, tmp_path):
        cli("add", "t", "-t", "a,b")  # 1
        self._imp(cli, tmp_path, {"update": [{"id": 1, "remove_tags": ["a"]}]})
        code, out, _ = cli("show", "1")
        assert ":b:" in out and ":a:" not in out


class TestApplyAndImportEdges:
    def test_import_invalid_json(self, cli, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text("{not valid json")
        code, _, _ = cli("import", str(p))
        assert code != 0

    def test_import_top_level_not_dict(self, cli, tmp_path):
        p = tmp_path / "list.json"
        p.write_text("[]")
        code, _, _ = cli("import", str(p))
        assert code != 0

    def test_import_dry_run(self, cli, tmp_path):
        import json as _json
        p = tmp_path / "ok.json"
        p.write_text(_json.dumps({"add": [{"title": "from-import"}]}))
        _, out, _ = cli("import", str(p), "--dry-run")
        assert "dry-run" in out

    def test_apply_dry_run(self, cli, tmp_path):
        p = tmp_path / "wld.txt"
        p.write_text("+ [ ] new-task\n")
        _, out, _ = cli("apply", str(p), "--dry-run")
        assert "dry-run" in out

    def test_apply_invalid_marker(self, cli, tmp_path):
        p = tmp_path / "bad.txt"
        # ~ #999 does not exist
        p.write_text("~ #999\n  status DONE\n")
        code, _, _ = cli("apply", str(p))
        assert code != 0


class TestImportEdges:
    def test_import_update_with_field_changes(self, cli, tmp_path):
        import json as _json
        cli("add", "before")  # id 1
        spec = {"update": [{"id": 1, "title": "after", "priority": "A", "add_tags": ["lab"]}]}
        p = tmp_path / "u.json"
        p.write_text(_json.dumps(spec))
        cli("import", str(p))
        _, show, _ = cli("show", "1")
        assert "after" in show
        assert "lab" in show

    def test_import_update_dry_run(self, cli, tmp_path):
        import json as _json
        cli("add", "x")
        p = tmp_path / "u.json"
        p.write_text(_json.dumps({"update": [{"id": 1, "title": "new"}]}))
        _, out, _ = cli("import", str(p), "--dry-run")
        assert "dry-run" in out
        _, show, _ = cli("show", "1")
        assert "new" not in show  # dry-run did not actually modify

    def test_import_update_node_missing(self, cli, tmp_path):
        import json as _json
        p = tmp_path / "u.json"
        p.write_text(_json.dumps({"update": [{"id": 999, "title": "x"}]}))
        code, _, _ = cli("import", str(p))
        assert code != 0

    def test_import_with_links_props_tags(self, cli, tmp_path):
        import json as _json
        spec = {"add": [{"title": "rich", "tags": ["foo"],
                          "props": {"k": "v"}, "links": ["DocA"]}]}
        p = tmp_path / "rich.json"
        p.write_text(_json.dumps(spec))
        cli("import", str(p))
        _, show, _ = cli("show", "1")
        assert ":foo:" in show
        assert "DocA" in show


class TestApplyExtended:
    def test_apply_update_status(self, cli, tmp_path):
        cli("add", "x")
        p = tmp_path / "a.txt"
        p.write_text("~ [x] #1\n")  # mark DONE
        cli("apply", str(p))
        _, show, _ = cli("show", "1")
        assert "DONE" in show

    def test_apply_delete(self, cli, tmp_path):
        cli("add", "byebye")
        p = tmp_path / "d.txt"
        p.write_text("- #1\n")
        _, out, _ = cli("apply", str(p))
        assert "1" in out or "delete" in out or out
        # should actually be deleted
        from worklog import cli as wl
        con = wl.db_connect()
        assert not con.execute("SELECT 1 FROM node WHERE id = 1 AND deleted_at IS NULL").fetchone()

    def test_apply_add_with_log_sub(self, cli, tmp_path):
        p = tmp_path / "add.txt"
        p.write_text("+ [ ] new\n  @log first log entry\n  @link DocB\n  @prop k=v\n")
        cli("apply", str(p))
        _, show, _ = cli("show", "1")
        assert "new" in show
        assert "DocB" in show

    def test_apply_update_no_changes_errors(self, cli, tmp_path):
        """~ #id with no field operations → validation fails"""
        cli("add", "x")
        p = tmp_path / "u.txt"
        p.write_text("~ #1\n")  # bare ~ with no fields; not inline shorthand
        code, _, _ = cli("apply", str(p))
        assert code != 0

    def test_apply_update_nonexistent(self, cli, tmp_path):
        p = tmp_path / "u.txt"
        p.write_text("~ [x] #999\n")
        code, _, _ = cli("apply", str(p))
        assert code != 0


class TestApplyExtra:
    def test_apply_delete_with_subtree(self, cli, tmp_path):
        cli("add", "parent")
        cli("add", "child", "--parent", "1")
        p = tmp_path / "del.txt"
        p.write_text("- #1\n")
        cli("apply", str(p))
        from worklog import cli as wl
        con = wl.db_connect()
        # both parent and child are gone
        assert not con.execute("SELECT 1 FROM node WHERE id IN (1, 2) AND deleted_at IS NULL").fetchone()

    def test_apply_update_with_log_sub_via_fieldop(self, cli, tmp_path):
        """~ #id followed by '+log msg' field op → _exec_update log branch"""
        cli("add", "t1")
        p = tmp_path / "u.txt"
        p.write_text("~ #1\n  +log progress-via-apply\n")
        cli("apply", str(p))
        _, show, _ = cli("show", "1")
        assert "progress-via-apply" in show

    def test_apply_update_link_add_remove(self, cli, tmp_path):
        cli("add", "t1")
        cli("link", "1", "DocA")
        p = tmp_path / "u.txt"
        p.write_text("~ #1\n  +link DocB\n  -link DocA\n")
        cli("apply", str(p))
        _, show, _ = cli("show", "1")
        assert "DocB" in show
        assert "DocA" not in show

    def test_apply_update_prop(self, cli, tmp_path):
        cli("add", "t1")
        p = tmp_path / "u.txt"
        p.write_text("~ #1\n  prop owner=xyb\n")
        cli("apply", str(p))
        _, show, _ = cli("show", "1")
        assert "owner" in show and "xyb" in show

    def test_apply_subs_log_link_prop(self, cli, tmp_path):
        """+ new node + @log/@link/@prop subs → exercise all _apply_sub branches"""
        p = tmp_path / "anc.txt"
        p.write_text("+ [ ] new-with-subs\n  @log first-log\n  @link DocX\n  @prop k=v\n")
        cli("apply", str(p))
        _, show, _ = cli("show", "1")
        assert "DocX" in show
        assert "k=v" in show or "k" in show

    def test_apply_delete_without_id(self, cli, tmp_path):
        """- delete must include #id"""
        p = tmp_path / "bad.txt"
        p.write_text("- something-no-id\n")
        code, _, _ = cli("apply", str(p))
        assert code != 0

    def test_apply_at_log_without_anchor(self, cli, tmp_path):
        """@log without a leading + or anchor → error"""
        p = tmp_path / "bad.txt"
        p.write_text("@log orphan-log\n")
        code, _, _ = cli("apply", str(p))
        assert code != 0

    def test_apply_anchor_missing_id(self, cli, tmp_path):
        """leading whitespace but no #id"""
        p = tmp_path / "bad.txt"
        p.write_text(" something\n")
        code, _, _ = cli("apply", str(p))
        assert code != 0

    def test_apply_plus_with_id(self, cli, tmp_path):
        """+ add should not carry #id"""
        p = tmp_path / "bad.txt"
        p.write_text("+ [ ] #5 explicit-id\n")
        code, _, _ = cli("apply", str(p))
        assert code != 0


class TestExecUpdateDirect:
    """direct _exec_update calls covering log/link/prop/tag branches"""

    def test_exec_update_all_field_ops(self, cli):
        cli("add", "t1")
        cli("link", "1", "DocA")
        cli("set", "1", "k1", "v0")
        from worklog import cli as wl
        con = wl.db_connect()
        op = {
            "id": 1,
            "fieldops": [
                (10, ("set", "title", "new title")),
                (11, ("set", "status", "DONE")),  # triggers DONE auto closed_at
                (12, ("clear", "scheduled", None)),
                (13, ("add", "log", "from-exec-update")),
                (14, ("add", "link", "DocB")),
                (15, ("remove", "link", "DocA")),
                (16, ("set", "prop", ("k1", "v1"))),
                (17, ("remove", "prop", "k1")),
                (18, ("add", "tag", "newtag")),
                (19, ("remove", "tag", "newtag")),
            ],
        }
        wl._exec_update(con, op)
        con.commit()
        _, show, _ = cli("show", "1")
        assert "new title" in show
        assert "from-exec-update" in show
        assert "DocB" in show


class TestImportNodeRefMap:
    def test_import_with_parent_ref(self, cli, tmp_path):
        import json as _json
        spec = {"add": [
            {"ref": "P", "title": "Parent", "props": {"type.para": "project"}},
            {"parent_ref": "P", "title": "Child"},
        ]}
        p = tmp_path / "ref.json"
        p.write_text(_json.dumps(spec))
        cli("import", str(p))
        _, show, _ = cli("show", "2")
        assert "Parent" in show  # child #2 upstream should include Parent

    def test_import_unresolved_parent_ref(self, cli, tmp_path):
        import json as _json
        spec = {"add": [{"parent_ref": "X", "title": "orphan"}]}
        p = tmp_path / "bad.json"
        p.write_text(_json.dumps(spec))
        code, _, _ = cli("import", str(p))
        assert code != 0

    def test_import_missing_title(self, cli, tmp_path):
        import json as _json
        spec = {"add": [{}]}  # missing title
        p = tmp_path / "bad.json"
        p.write_text(_json.dumps(spec))
        code, _, _ = cli("import", str(p))
        assert code != 0


class TestParseWldEdges:
    def test_parse_wld_empty_lines_skipped(self, cli, tmp_path):
        p = tmp_path / "e.txt"
        p.write_text("\n\n# this is a comment\n+ [ ] real\n")
        cli("apply", str(p))
        _, show, _ = cli("show", "1")
        assert "real" in show

    def test_parse_wld_update_with_inline_marker(self, cli, tmp_path):
        """~ [x] #1 inline shorthand → marker+status"""
        cli("add", "t1")
        p = tmp_path / "i.txt"
        p.write_text("~ [x] #1\n")
        cli("apply", str(p))
        _, show, _ = cli("show", "1")
        assert "DONE" in show

    def test_parse_wld_at_log_after_anchor(self, cli, tmp_path):
        """+ followed by @log → subs array"""
        p = tmp_path / "a.txt"
        p.write_text("+ [ ] task\n@log inline-log\n")
        cli("apply", str(p))
        _, show, _ = cli("show", "1")
        assert "inline-log" in show


class TestWriteValidationParity:
    """Single-write, edit, bulk import, and --dry-run share identical title/status/log
    validation while preserving metric-carrier logs and existing historical titles."""

    def test_single_write_and_edit_reject_multiline_title(self, cli):
        code, _, err = cli("add", "line one\nline two")
        assert code != 0 and "single line" in err
        cli("add", "valid title")
        code2, _, err2 = cli("node", "edit", "1", "--title", "a\nb")
        assert code2 != 0 and "single line" in err2
        # Editing another field on an existing node does not trigger title validation
        code3, _, _ = cli("node", "edit", "1", "--priority", "A")
        assert code3 == 0

    def test_import_dry_run_and_apply_parity(self, cli, tmp_path):
        import json
        cli("add", "existing task")
        # 1. Whitespace-only title in import add rejected in BOTH dry-run and real import
        f_blank = tmp_path / "blank.json"
        f_blank.write_text(json.dumps({"add": [{"title": "   "}]}), encoding="utf-8")
        c_dry, _, e_dry = cli("import", str(f_blank), "--dry-run")
        c_real, _, e_real = cli("import", str(f_blank))
        assert c_dry != 0 and c_real != 0
        assert "empty" in e_dry and "empty" in e_real

        # 2. Invalid update (bad status, bad scheduled_date) rejected in BOTH dry-run and real import
        f_upd = tmp_path / "bad_upd.json"
        f_upd.write_text(json.dumps({"update": [{"id": 1, "status": "BOGUS"}]}), encoding="utf-8")
        u_dry, _, _ = cli("import", str(f_upd), "--dry-run")
        u_real, _, _ = cli("import", str(f_upd))
        assert u_dry != 0 and u_real != 0

        f_sched = tmp_path / "bad_sched.json"
        f_sched.write_text(json.dumps({"update": [{"id": 1, "scheduled_date": "not-a-date"}]}), encoding="utf-8")
        s_dry, _, _ = cli("import", str(f_sched), "--dry-run")
        s_real, _, _ = cli("import", str(f_sched))
        assert s_dry != 0 and s_real != 0

        # 3. Empty plain log rejected, but metric-carrier log with empty body is preserved
        f_log_bad = tmp_path / "bad_log.json"
        f_log_bad.write_text(json.dumps({"add": [{"title": "t", "logs": ["   "]}]}), encoding="utf-8")
        lb_dry, _, _ = cli("import", str(f_log_bad), "--dry-run")
        assert lb_dry != 0

        f_metric = tmp_path / "metric_carrier.json"
        f_metric.write_text(json.dumps({
            "add": [{"title": "habit node", "logs": [{"body": "", "metrics": [{"tag": "checkin"}]}]}]
        }), encoding="utf-8")
        m_dry, _, _ = cli("import", str(f_metric), "--dry-run")
        m_real, _, _ = cli("import", str(f_metric))
        assert m_dry == 0 and m_real == 0

    def test_apply_and_import_mutual_cycle_rejected_in_dry_run_and_real(self, cli, tmp_db, tmp_path):
        """Two independent nodes setting each other as parent must fail in both dry-run and real."""
        import json
        cli("add", "node A")  # #1
        cli("add", "node B")  # #2

        wld = tmp_path / "mutual.wld"
        wld.write_text("~ #1\n  parent 2\n~ #2\n  parent 1\n", encoding="utf-8")
        a_dry, _, e_dry = cli("apply", str(wld), "--dry-run")
        a_real, _, e_real = cli("apply", str(wld))
        assert a_dry != 0 and "cycle" in e_dry
        assert a_real != 0 and "cycle" in e_real

        imp = tmp_path / "mutual.json"
        imp.write_text(json.dumps({"update": [{"id": 1, "parent": 2}, {"id": 2, "parent": 1}]}), encoding="utf-8")
        i_dry, _, ie_dry = cli("import", str(imp), "--dry-run")
        i_real, _, ie_real = cli("import", str(imp))
        assert i_dry != 0 and "cycle" in ie_dry
        assert i_real != 0 and "cycle" in ie_real

        con = tmp_db.db_connect()
        assert con.execute("SELECT parent_id FROM node WHERE id=1").fetchone()[0] is None
        assert con.execute("SELECT parent_id FROM node WHERE id=2").fetchone()[0] is None

    def test_valid_reverse_tree_move_allowed_in_dry_run_and_real(self, cli, tmp_db, tmp_path):
        """Reversing parent/child (#1 -> #2 flipped to #2 -> #1) succeeds regardless of op order."""
        import json
        cli("add", "root")                 # #1
        cli("add", "child", "--parent", "1")  # #2

        # import: child-parent flip with #1 listed BEFORE #2
        imp = tmp_path / "flip.json"
        imp.write_text(json.dumps({
            "update": [{"id": 1, "parent": 2}, {"id": 2, "parent": None}]
        }), encoding="utf-8")
        c_dry, out_dry, err_dry = cli("import", str(imp), "--dry-run")
        assert c_dry == 0, err_dry
        assert "dry-run" in out_dry
        con = tmp_db.db_connect()
        # dry-run must leave DB untouched
        assert con.execute("SELECT parent_id FROM node WHERE id=1").fetchone()[0] is None
        assert con.execute("SELECT parent_id FROM node WHERE id=2").fetchone()[0] == 1

        c_real, _, err_real = cli("import", str(imp))
        assert c_real == 0, err_real
        assert con.execute("SELECT parent_id FROM node WHERE id=1").fetchone()[0] == 2
        assert con.execute("SELECT parent_id FROM node WHERE id=2").fetchone()[0] is None

        # apply: flip back (#2 -> #1 back to #1 -> #2), #2 listed BEFORE #1
        wld = tmp_path / "flip_back.wld"
        wld.write_text("~ #2\n  parent 1\n~ #1\n  parent -\n", encoding="utf-8")
        a_dry, _, ae_dry = cli("apply", str(wld), "--dry-run")
        assert a_dry == 0, ae_dry
        assert con.execute("SELECT parent_id FROM node WHERE id=1").fetchone()[0] == 2
        a_real, _, ae_real = cli("apply", str(wld))
        assert a_real == 0, ae_real
        assert con.execute("SELECT parent_id FROM node WHERE id=1").fetchone()[0] is None
        assert con.execute("SELECT parent_id FROM node WHERE id=2").fetchone()[0] == 1

    def test_import_update_add_logs_writes_metrics_and_validates_dry_run(self, cli, tmp_db, tmp_path):
        """update.add_logs with metrics must persist metrics on real import and validate on dry-run."""
        import json
        cli("add", "health tracker")  # #1
        spec = {
            "update": [{
                "id": 1,
                "add_logs": [
                    {"body": "morning reading", "metrics": [{"tag": "glucose", "value": 5.4, "unit": "mmol/L"}]},
                    {"metrics": [{"tag": "checkin"}]},
                ],
            }]
        }
        f = tmp_path / "upd_metrics.json"
        f.write_text(json.dumps(spec), encoding="utf-8")

        c_dry, _, err_dry = cli("import", str(f), "--dry-run")
        assert c_dry == 0, err_dry
        con = tmp_db.db_connect()
        assert con.execute("SELECT COUNT(*) FROM log WHERE node_id=1").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM metric WHERE node_id=1").fetchone()[0] == 0

        c_real, _, err_real = cli("import", str(f))
        assert c_real == 0, err_real
        rows = con.execute("SELECT tag, value_num, unit FROM metric WHERE node_id=1 ORDER BY id").fetchall()
        assert [(r["tag"], r["value_num"], r["unit"]) for r in rows] == [
            ("glucose", 5.4, "mmol/L"),
            ("checkin", 1.0, None),
        ]

        # Invalid metric inside update.add_logs fails in BOTH dry-run and real
        f_bad = tmp_path / "upd_bad_metric.json"
        f_bad.write_text(json.dumps({"update": [{"id": 1, "add_logs": [{"body": "x", "metrics": [{"tag": ""}]}]}]}), encoding="utf-8")
        bm_dry, _, _ = cli("import", str(f_bad), "--dry-run")
        bm_real, _, _ = cli("import", str(f_bad))
        assert bm_dry != 0 and bm_real != 0

    def test_import_update_rejects_bad_priority_deadline_and_log_time_in_dry_run(self, cli, tmp_db, tmp_path):
        """Bad priority, deadline_date, and log time fail identically in dry-run and real import."""
        import json
        cli("add", "target", "-p", "A")  # #1
        cases = [
            ({"update": [{"id": 1, "priority": "Z"}]}, "priority"),
            ({"update": [{"id": 1, "deadline_date": "invalid"}]}, "deadline"),
            ({"update": [{"id": 1, "add_logs": [{"date": "2026-06-01", "time": "25:99", "body": "bad"}]}]}, "time"),
            ({"add": [{"title": "x", "priority": "Z"}]}, "priority"),
            ({"add": [{"title": "x", "deadline": "invalid"}]}, "deadline"),
            ({"add": [{"title": "x", "logs": [{"date": "2026-06-01", "time": "25:99", "body": "bad"}]}]}, "time"),
        ]
        for i, (payload, needle) in enumerate(cases):
            p = tmp_path / f"case_{i}.json"
            p.write_text(json.dumps(payload), encoding="utf-8")
            c_dry, _, e_dry = cli("import", str(p), "--dry-run")
            c_real, _, e_real = cli("import", str(p))
            assert c_dry != 0 and needle in e_dry.lower(), f"dry case {i}: {e_dry}"
            assert c_real != 0 and needle in e_real.lower(), f"real case {i}: {e_real}"

        con = tmp_db.db_connect()
        row = con.execute("SELECT priority, deadline_date FROM node WHERE id=1").fetchone()
        assert row["priority"] == "A" and row["deadline_date"] is None

    def test_shared_validation_on_add_edit_and_apply_deadline(self, cli, tmp_db, tmp_path):
        """add/edit/apply enforce shared status/deadline/log validation while allowing deadline clear."""
        c1, _, e1 = cli("add", "bad status", "--status", "BOGUS")
        assert c1 != 0 and "status" in e1.lower()
        c2, _, e2 = cli("add", "bad deadline", "--deadline", "invalid")
        assert c2 != 0 and "deadline" in e2.lower()
        c3, _, e3 = cli("add", "bad log", "--log", "   ")
        assert c3 != 0 and "empty" in e3.lower()

        cli("add", "good task", "--deadline", "2026-06-30")  # #1
        c4, _, e4 = cli("node", "edit", "1", "--deadline", "invalid")
        assert c4 != 0 and "deadline" in e4.lower()
        c5, _, _ = cli("node", "edit", "1", "--deadline", "")  # clearing still works
        assert c5 == 0

        wld = tmp_path / "bad_dl.wld"
        wld.write_text("~ #1\n  deadline invalid\n", encoding="utf-8")
        c6, _, e6 = cli("apply", str(wld), "--dry-run")
        c7, _, e7 = cli("apply", str(wld))
        assert c6 != 0 and "deadline" in e6.lower()
        assert c7 != 0 and "deadline" in e7.lower()

        con = tmp_db.db_connect()
        assert con.execute("SELECT COUNT(*) FROM node").fetchone()[0] == 1
        assert con.execute("SELECT deadline_date FROM node WHERE id=1").fetchone()[0] is None

    def test_dry_run_does_not_kick_reindex_despite_total_changes(self, tmp_db, tmp_path, monkeypatch):
        """Savepoint dry-run increments sqlite3 total_changes before rolling back;
        _maybe_kick_reindex must explicitly skip args.dry_run and never spawn Popen."""
        import json, subprocess
        from worklog import cli as wl_cli, config as wl_config

        tmp_db.ensure_db()
        spawned = []
        monkeypatch.setattr(wl_config, "auto_reindex_enabled", lambda: True)
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: spawned.append(a))

        # 1. import --dry-run
        f_imp = tmp_path / "dry.json"
        f_imp.write_text(json.dumps({"add": [{"title": "rolled back"}]}), encoding="utf-8")
        con = tmp_db.db_connect()
        args_imp = wl_cli.build_parser().parse_args(["import", str(f_imp), "--dry-run"])
        wl_cli.HANDLERS["import"](args_imp, con)
        assert con.total_changes > 0  # savepoint wrote then rolled back
        wl_cli._maybe_kick_reindex(args_imp, con)
        assert spawned == []
        con.close()

        # 2. apply --dry-run
        f_wld = tmp_path / "dry.wld"
        f_wld.write_text("+ [ ] rolled back\n", encoding="utf-8")
        con2 = tmp_db.db_connect()
        args_app = wl_cli.build_parser().parse_args(["apply", str(f_wld), "--dry-run"])
        wl_cli.HANDLERS["apply"](args_app, con2)
        assert con2.total_changes > 0
        wl_cli._maybe_kick_reindex(args_app, con2)
        assert spawned == []

        # 3. real import (dry_run=False) DOES spawn reindex
        args_real = wl_cli.build_parser().parse_args(["import", str(f_imp)])
        wl_cli.HANDLERS["import"](args_real, con2)
        wl_cli._maybe_kick_reindex(args_real, con2)
        assert len(spawned) == 1
        con2.close()





