"""worklog commands: query group."""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from .. import render
from .. import timeutil as _tu
from .. import db_table as _db
from .. import node_types as _nt
from ..models import Clock, Link, Node
from ..node_schema import (
    node_view as _node_view, node_summary_view as _node_summary_view,
    SUMMARY as _SUMMARY, FULL as _FULL,
    NodeSummaryView as _NodeSummaryView,
)
from .metric import _fmt_value, metric_rows
from .output import output_format, text_renderer, TextRenderable
from .dtos import ProjectCounts, ProjectResult
from ..helpers import _ORDER_BY_PRI_ID, _TIME_LEVELS  # noqa: F401
from ..helpers import (
    _apply_top_limit,
    _fmt_dur,
    _is_brief,
    _log_full,
    _norm_sched,
    _resolve_at_ts,
    _resolve_concrete_date,
    _resolve_log_tail,
    _resolve_window,
    _window_period,
    _sched_anchor,
    _sched_display,
    _sched_level,
    _sched_sort_key,
    _status_marker,
    _term_width,
    _truncate_log_body,
    _display_width,
    GENERIC_TAGS,
    TERMINAL_STATUSES,
)
from ..queries import (
    _check_ids_exist,
    _has_tag,
    node_type,
    node_props,
    nodes_with_type,
    filter_workitems,
    make_node_filter,
    nodes_with_tag,
    _insert_log,
    _node_clock_min,
    _last_checkin,
    _node_exists,
    _node_tags,
    _status_filter_sql,
    _upsert_prop,
    _RELATION_KEY_LABEL,
)
from ..graph import (
    _ancestors_chain,
    _collect_descendants,
    _project_members,
    _node_project,
    relation_view,
    _backrels,
    node_ready_view,
)
from ..render import (
    _PRI_STYLE,
    _STATUS_STYLE,
    _RICH_AVAIL,
    _resolve_theme,
    THEMES,
    _c,
    die,
    _hl,
    _pri_marker,
    _group_header,
    _node_line,
    _detail_line,
    _print_truncation_hint,
    _snippet,
    out,
)
from ..xdg import _resolve_db_path, _resolve_aliases_path, _xdg_data_home, _xdg_config_home

# Lazy access to cli module (for DB wrappers + module state).
# Used at function call time (not at import) to avoid the cli ↔ commands
# import cycle.
from .. import cli as _cli  # noqa: E402


from .bulk import _VALID_FIND_FIELDS
from .state import _ids_list
from .views import (
    _print_tree, _print_day_activity, _render_day_group, _scheduled_node_ids, _pinned_at,
    _emit_time_goal_header, _emit_goal_block, _goal_target_rows, _DAY_MARKERS,
)

def _node_to_dict(con, n):
    """Full structured form of a node + its relations — the `wl show -o json` payload. Stable
    field names (the DB columns) so it can serve as an API contract. Timestamp convention: `*_at`
    are UTC instants (verbatim, as stored), `*_date` are local calendar days. Timeline data is
    emitted in full (no tail elision) — machine output wants everything."""
    nid = n["id"]
    sched_rows = _db.query(con, "sched", cols="on_date, recurrence", node_id=nid, order="on_date NULLS LAST, recurrence")
    # The contract + key order live in node_schema.NodeView; here we just populate the full-only
    # fields (their sub-queries belong with the other readers). A field not declared on NodeView
    # can't be emitted — the guard against silent drift.
    nv = _node_view(con, n, _FULL)   # core + summary + orthogonal type facet already populated
    nv.body = n["body"]
    nv.ancestors = [{"id": p["id"], "title": p["title"], "type": node_type(con, p["id"])}
                    for p in _ancestors_chain(con, nid)[:-1]]
    # relation.* props surface under "relations" (resolved bidirectionally), not in props
    nv.props = {r["key"]: r["value"] for r in _db.query(con, "prop", cols="key, value", node_id=nid)
                if r["key"] not in _RELATION_KEY_LABEL}
    nv.relations = relation_view(con, nid)
    ready_view = node_ready_view(con, nid)   # None unless nid touches a `block` edge
    if ready_view is not None:
        nv.relations["ready"], nv.relations["waiting"] = ready_view
    nv.backrels = _backrels(con, nid)   # node ids whose text references this node
    nv.links = [r.vault_doc for r in Link.query(con, node_id=nid)]
    nv.schedule = {
        "dates": list(dict.fromkeys(r["on_date"] for r in sched_rows if r["on_date"])),
        "recurrences": list(dict.fromkeys(r["recurrence"] for r in sched_rows if r["recurrence"])),
    }
    nv.children = [{"id": c.id, "title": c.title,
                    "type": node_type(con, c.id),
                    "status": c.status, "priority": c.priority}
                   for c in Node.query(con, parent_id=nid, order="priority NULLS LAST, id")]
    nv.logs = [{"id": r["id"], "logged_at": r["logged_at"], "tag": r["tag"], "body": r["body"]}
               for r in _db.query(con, "log", cols="id, logged_at, body, tag", node_id=nid, order="id")]
    nv.metrics = [{"log_id": r["log_id"], "tag": r["tag"], "value_num": r["value_num"],
                   "value_text": r["value_text"], "unit": r["unit"], "note": r["note"], "at": r["at"]}
                  for r in _db.query(con, "metric", cols="log_id, tag, value_num, value_text, unit, note, at",
                                     node_id=nid, order="id")]
    nv.clock = [{"start_at": r.start_at, "end_at": r.end_at, "elapsed_sec": r.elapsed_sec}
                for r in Clock.query(con, node_id=nid, order="id")]
    return nv.to_dict(_FULL)


def _node_summary_dict(con, n) -> dict:
    """Compact node dict — use only where dict unpacking (**) is needed.
    For TextRenderable payloads use :func:`_node_summary_view` instead."""
    return _node_view(con, n, _SUMMARY).to_dict(_SUMMARY)



@output_format
def cmd_show(args, con):
    ids = _ids_list(args)
    nodes = []
    for nid, n in zip(ids, Node.gets(con, ids)):
        if not n:
            die(f"node #{nid} not found")
        nodes.append(_node_to_dict(con, n))
    json_data = nodes[0] if len(nodes) == 1 else nodes
    captured_ids = list(ids)

    import argparse as _ap

    def _render():
        for i, nid in enumerate(captured_ids):
            if i > 0:
                out("")
            _show_one(_ap.Namespace(**{**vars(args), "id": nid}), con)

    return TextRenderable(json_data, _render)

def _ls_text_line(con, n, *, brief):
    """One `wl ls` text row. Brief drops tags; status, parent, and the full
    `scheduled_date` stay — agent sessions auto-apply `-q` to `ls`, so those
    columns must not depend on brief. The date is the stored value (`YYYY-MM-DD`
    for a day), not the shortened `@MM-DD` form."""
    line = _node_line(con, n, tags=not brief, sched=False)
    parent = n["parent_id"] if n["parent_id"] is not None else "-"
    scheduled = n["scheduled_date"] or "-"
    status = n["status"] or "-"
    return line + " " + _c(f"status={status} parent={parent} scheduled={scheduled}", "meta")


def _ls_ids(con, args):
    """`wl ls --ids 1 2 3`: list specific nodes directly (like `ls file1 file2`), skipping filters.
    Returns (rows, render_fn) — rows for JSON data, render_fn for text output."""
    rows = [r for r in Node.gets(con, args.ids) if r]
    captured_rows = list(rows)
    brief = getattr(args, "brief", False)

    def _render():
        if not captured_rows:
            out("(no nodes matched given ids)")
        else:
            for n in captured_rows:
                out(_ls_text_line(con, n, brief=brief))

    return rows, _render


def _ls_build_query(con, args):
    """Build the `wl ls` SQL + params from its ls-specific dimensions (--parent / --root /
    --unscheduled / --recent / --sort / --reverse + the default DONE-hide). The shared
    --tag/--para/--status filter is applied separately as a post-pass (make_node_filter).
    Returns (sql, params)."""
    inc_cancel = getattr(args, "show_canceled", False)
    simple = {}
    if args.parent is not None:
        simple["parent_id"] = args.parent
    where, params = _db.clause(**simple)
    where.append(_db.ALIVE)  # hide soft-deleted nodes
    if getattr(args, "root", None) is not None:
        # --root: the whole subtree under this node (all descendants, flat), vs --parent (1 level)
        desc = _collect_descendants(con, args.root)
        if desc:
            where.append(f"id IN ({','.join('?' * len(desc))})")
            params.extend(desc)
        else:
            where.append("0")  # a leaf root has no descendants -> empty result
    if not args.status and not args.all:
        # default: list non-DONE only (DONE hidden); --show-canceled decides CANCELED visibility separately
        frag, p = _status_filter_sql(inc_cancel, hide_done=True)
        if frag:
            where.append(frag)
            params.extend(p)
    if getattr(args, "unscheduled", False):
        where.append(f"id NOT IN (SELECT node_id FROM sched WHERE {_db.ALIVE})")
    if getattr(args, "not_checked_in", None) is not None:
        # recurring items still ACTIVE today (a recurrence not stopped-in-the-past) not checked in
        # within N days (or never). A recurrence stopped via `wl sched stop` keeps a non-NULL recurrence
        # (`base;until=DATE`); the active test goes through the single-source `_recurrence_is_active` helper
        # (not a hand-rolled SQL mirror of the ;until= parse) so it can't drift from `_split_until`.
        from datetime import timedelta
        from .views import _recurrence_is_active
        if args.not_checked_in < 0:
            die("--not-checked-in N must be >= 0 (days back)")
        d0 = _tu.today_date()
        today, cutoff = d0.isoformat(), (d0 - timedelta(days=args.not_checked_in)).isoformat()
        active_ids = sorted({row["node_id"] for row in
                             con.execute(f"SELECT node_id, recurrence FROM sched WHERE recurrence IS NOT NULL AND {_db.ALIVE}")
                             if _recurrence_is_active(row["recurrence"], today)})
        if not active_ids:
            where.append("0")   # no active recurring items → empty result
        else:
            where.append(f"id IN ({','.join('?' * len(active_ids))})")
            params.extend(active_ids)
            where.append(f"id NOT IN (SELECT node_id FROM metric WHERE tag = 'checkin' "
                         f"AND {_tu.local_day_sql('at')} >= ? AND {_db.ALIVE})")
            params.append(cutoff)
    if getattr(args, "recent", None):
        from datetime import date, timedelta
        cutoff = (_tu.today_date() - timedelta(days=args.recent)).isoformat()
        where.append(f"({_tu.local_day_sql('created_at')} >= ? OR {_tu.local_day_sql('closed_at')} >= ? "
                     f"OR id IN (SELECT node_id FROM log WHERE {_tu.local_day_sql('logged_at')} >= ? AND {_db.ALIVE}))")
        params.extend([cutoff, cutoff, cutoff])

    sort_key = getattr(args, "sort", "pri") or "pri"
    if sort_key == "updated":
        # subquery: each node's latest log time; nodes with no log fall back to created_at
        sql = (f"SELECT n.*, COALESCE((SELECT MAX(logged_at) FROM log WHERE node_id = n.id AND {_db.ALIVE}), n.created_at) "
               "AS _last FROM node n")
        order_by = "_last DESC, id DESC"
    else:
        sql = "SELECT * FROM node"
        order_by = _LS_SORT_SQL[sort_key]
    if where:
        sql += " WHERE " + " AND ".join(where)
    if getattr(args, "reverse", False):
        # simple ASC/DESC swap; columns without ASC/DESC get DESC appended
        flipped = []
        for piece in order_by.split(","):
            piece = piece.strip()
            if " DESC" in piece:
                flipped.append(piece.replace(" DESC", " ASC"))
            elif " ASC" in piece:
                flipped.append(piece.replace(" ASC", " DESC"))
            else:
                flipped.append(piece + " DESC")
        order_by = ", ".join(flipped)
    sql += f" ORDER BY {order_by}"
    return sql, params


@output_format
def cmd_ls(args, con):
    """list nodes. Mirrors shell ls multi-dimensional query conventions (ls -t / -S / -r etc.):
    - default --sort pri (priority+id), like ls default-by-name
    - --sort created/closed/scheduled/updated/title/id similar to ls -t / -S
    - --reverse / -r reverses (like ls -r)
    - --recent N anything that changed in the last N days (created/log/closed)
    - --unscheduled tasks not in sched
    - --ids 1 2 3 list specific ids directly (like ls file1 file2)
    """
    # --ids mode: list specific ids directly (like ls file1 file2), skipping filters
    if getattr(args, "ids", None):
        rows, ids_render = _ls_ids(con, args)
        json_data = [_node_summary_view(con, n) for n in rows]
        return TextRenderable(json_data, ids_render)

    # ls-specific dimensions (--parent / --unscheduled / --recent / --sort) build the SQL; the
    # shared --tag/--para/--status filter is applied below as a post-pass via make_node_filter.
    sql, params = _ls_build_query(con, args)
    rows = [Node.from_row(r) for r in con.execute(sql, params)]
    nf = make_node_filter(con, args)
    if nf:
        rows = [n for n in rows if nf(n["id"])]
    # machine output: honor an explicit --limit/--top, but skip the display-only default 20-cap
    json_rows = rows
    if getattr(args, "limit", None) or getattr(args, "top", None):
        json_rows, _ = _apply_top_limit(rows, args)
    json_data = [_node_summary_view(con, n) for n in json_rows]

    if not rows:
        return TextRenderable(json_data, lambda: out("(no nodes)"))

    # default limit 20 (avoids flooding on bare ls); --all / --limit 0 removes it; --limit N / --top N is explicit
    explicit_limit = getattr(args, "limit", None)
    explicit_top = getattr(args, "top", None)
    _ls_args = args
    if explicit_limit is None and explicit_top is None and not args.all:
        _ls_args = argparse.Namespace(**{**vars(args), "limit": 20})  # don't mutate caller's args
    display_rows, total = _apply_top_limit(rows, _ls_args)
    brief = getattr(args, "brief", False)
    captured_display_rows = display_rows
    captured_total = total

    def _render():
        _print_truncation_hint(len(captured_display_rows), captured_total,
                               extra="--limit N to adjust / --all to see all")
        for n in captured_display_rows:
            out(_ls_text_line(con, n, brief=brief))

    return TextRenderable(json_data, _render)

@output_format
def cmd_find(args, con):
    """Full-text search nodes: title/body/log/tag/prop/link; mark hits + show hit content not in the title line in indented expansion."""
    q = args.query
    if not q or not q.strip():
        die("search term cannot be empty (empty query would dump all nodes)")
    q = q.strip()
    term = q if args.wildcards else q.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    like = f"%{term}%"
    escape = "" if args.wildcards else " ESCAPE '!'"
    if args.log_offset < 0 or (args.log_limit is not None and args.log_limit < 0):
        die("--log-limit and --log-offset must be >= 0")
    paged = args.log_limit is not None or args.log_offset > 0
    if args.in_:
        fields = set(args.in_.split(","))
        bad = fields - _VALID_FIND_FIELDS
        if bad:
            die(f"invalid --in fields: {sorted(bad)} (valid: {sorted(_VALID_FIND_FIELDS)})")
    else:
        fields = _VALID_FIND_FIELDS
    para = getattr(args, "para", None)   # exact type.para role filter (area/project/task)
    root_id = getattr(args, "root", None)
    parent_id = getattr(args, "parent", None)
    scope_ids = None
    if root_id is not None:
        if not _node_exists(con, root_id):
            die(f"node #{root_id} not found")
        scope_ids = set(_collect_descendants(con, root_id))
    if parent_id is not None:
        if not _node_exists(con, parent_id):
            die(f"node #{parent_id} not found")
        direct_ids = {r["id"] for r in _db.query(con, "node", cols="id", parent_id=parent_id)}
        scope_ids = direct_ids if scope_ids is None else (scope_ids & direct_ids)

    hits = {}  # node_id -> set of fields with hits
    log_hit_ids = {}
    log_totals = {}

    # Leave one bind slot for LIKE. Python before 3.11 lacks Connection.getlimit.
    variable_limit = con.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) if hasattr(con, "getlimit") else 999

    def batches(ids):
        size = max(1, variable_limit - 1)
        for start in range(0, len(ids), size):
            yield ids[start:start + size]

    scopes = [None] if scope_ids is None else list(batches(sorted(scope_ids)))

    def matches(table, column, projection, *, nid=None):
        # Each node belongs to just one batch, so per-node log order is stable.
        owner = "id" if table == "node" else "node_id"
        for scope in scopes if nid is None else [[nid]]:
            conditions = {} if scope is None else {owner + "__in": scope}
            where, params = _db.clause(**conditions)
            where.extend([_db.ALIVE, f"{column} LIKE ?{escape}"])
            params.append(like)
            sql = f"SELECT {projection} FROM {table} WHERE {' AND '.join(where)}"
            if table == "log":
                sql += " ORDER BY id"
                if nid is not None and paged:
                    sql += " LIMIT ? OFFSET ?"
                    params.extend([args.log_limit or -1, args.log_offset])
            yield from con.execute(sql, params)

    for field, table, column in (("title", "node", "title"), ("body", "node", "body"),
                                 ("tag", "tag", "tag"), ("link", "link", "vault_doc"),
                                 ("prop", "prop", "value"), ("prop", "prop", "key")):
        if field not in fields:
            continue
        projection = "id" if table == "node" else "DISTINCT node_id"
        if column == "key":
            projection = "node_id, key"
        for row in matches(table, column, projection):
            if column == "key" and row["key"].startswith((_nt.TYPE_NS, _nt.DATE_NS)):
                continue
            hits.setdefault(row[0], set()).add(field)

    if "log" in fields:
        # Stream IDs for exact counts without retaining omitted matches or reading previews.
        for row in matches("log", "body", "node_id, id"):
            nid = row["node_id"]
            hits.setdefault(nid, set()).add("log")
            log_totals[nid] = log_totals.get(nid, 0) + 1
            ids = log_hit_ids.setdefault(nid, [])
            if log_totals[nid] > args.log_offset and (not args.log_limit or len(ids) < args.log_limit):
                ids.append(row["id"])

    inc_cancel = getattr(args, "show_canceled", False)
    rows = []
    candidates = (node for batch in batches(list(hits)) for node in Node.gets(con, batch))
    for n in candidates:
        if not n:
            continue  # a hit on a live spoke row whose node is soft-deleted (or missing) — skip
        if para and node_props(con, n["id"]).get(_nt.K_PARA) != para:   # exact type.para role
            continue
        if not inc_cancel and n["status"] == "CANCELED":
            continue
        rows.append(n)
    if not rows:
        return TextRenderable([], lambda: out(_c(f"(no matches for '{q}')")))
    rows.sort(key=lambda n: (n["priority"] or "Z", n["id"]))
    total = len(rows)
    # --limit: default 20 to avoid flooding; --limit 0 / --all shows all
    limit = getattr(args, "limit", None)
    show_all = getattr(args, "all", False)
    if limit is None and not show_all:
        limit = 20
    if limit and limit > 0 and total > limit:
        display_rows = rows[:limit]
        header_msg = _c(f"'{q}' {total} hits (showing first {limit}; use --all or --limit 0 to see all):", "header")
    else:
        display_rows = rows
        header_msg = _c(f"'{q}' {total} hits:", "header")

    def log_fields(nid):
        if nid not in log_hit_ids:
            return {}
        ids = log_hit_ids[nid]
        result = {"matched_log_ids": ids}
        if paged:
            count = log_totals[nid]
            end = args.log_offset + len(ids)
            result.update(matched_log_total=count, matched_log_omitted=count - len(ids),
                          matched_log_next_offset=end if end < count else None)
        return result

    json_result = [{
        "id": n["id"], "title": n["title"], "type": node_type(con, n),
        "status": n["status"], "priority": n["priority"],
        "matched_fields": sorted(hits[n["id"]]),
        **log_fields(n["id"]),
    } for n in display_rows]
    captured_display_rows = display_rows
    captured_hits = hits
    captured_header = header_msg
    captured_q2 = q

    def _render():
        out(captured_header)
        for n, item in zip(captured_display_rows, json_result):
            nid = n["id"]
            where = captured_hits[nid]
            out(_node_line(con, n, hl=captured_q2) + "  " + _c(f"«{'/'.join(sorted(where))}»", "meta"))
            # show hit contents not in the title line (title already highlighted, no expansion needed)
            if "body" in where and n["body"]:
                out(_detail_line("body:", _snippet(n["body"], captured_q2)))
            if "log" in where:
                for r in matches("log", "body", "id, body", nid=nid):
                    out(_detail_line("log:", f"#L{r['id']} " + _snippet(r["body"], captured_q2)))
                if item.get("matched_log_omitted"):
                    next_offset = item["matched_log_next_offset"]
                    hint = f"next --log-offset {next_offset}" if next_offset is not None else "end of matches"
                    out(_c(f"    {len(log_hit_ids[nid])}/{log_totals[nid]} logs, {item['matched_log_omitted']} omitted, {hint}", "meta"))
            if "tag" in where:
                tags = [r["tag"] for r in matches("tag", "tag", "tag", nid=nid)]
                out(_detail_line("tag:", _hl(", ".join(tags), captured_q2)))
            if "prop" in where:
                for r in con.execute(f"SELECT key,value FROM prop WHERE node_id=? AND {_db.ALIVE} "
                                     f"AND (key LIKE ?{escape} OR value LIKE ?{escape})", (nid, like, like)):
                    out(_detail_line("prop:", _hl(f"{r['key']}={r['value']}", captured_q2)))
            if "link" in where:
                for r in matches("link", "vault_doc", "vault_doc", nid=nid):
                    out(_detail_line("link:", _hl(f"[[{r['vault_doc']}]]", captured_q2)))

    return TextRenderable(json_result, _render)

@output_format
def cmd_focus(args, con):
    """Focus on a node: upstream path + self + downstream subtree."""
    n = Node.get(con, args.id)
    if not n:
        die(f"node #{args.id} not found")

    chain = _ancestors_chain(con, args.id)
    upstream = chain[:-1]

    # downstream data collection
    is_day = node_type(con, n) == "day"
    if is_day:
        children = []
        pinned = []
    else:
        children = Node.query(con, parent_id=args.id, order="priority NULLS LAST, id")
        inc_cancel = getattr(args, "show_canceled", False)
        pinned = [p for p in _pinned_at(con, n) if inc_cancel or p["status"] != "CANCELED"]

    # related data collection (deferred to render if args.related; collect early for json)
    json_result = {
        "node": _node_summary_view(con, n),
        "upstream": [{"id": p["id"], "title": p["title"], "type": node_type(con, p)} for p in upstream],
        "downstream": [_node_summary_view(con, c) for c in children] + [_node_summary_view(con, p) for p in pinned],
    }

    captured_n = n
    captured_chain = chain
    captured_upstream = upstream
    captured_children = children
    captured_pinned = pinned
    captured_is_day = is_day
    captured_args = args

    def _render():
        # upstream path (excludes self)
        if captured_upstream:
            out(_c("upstream:", "meta") + " " + " / ".join(_c(f"#{p['id']}", "id") + " " + _c(p['title']) for p in captured_upstream))

        # self
        mk = _c(_status_marker(captured_n["status"]), _STATUS_STYLE.get(captured_n["status"], "todo"))
        pri = _pri_marker(captured_n["priority"]) + " "
        out("▶ focus " + mk + " " + _c(f"#{captured_n['id']}", "id") + " " + pri + _c(f"[{node_type(con, captured_n)}]", "type") + " " + _c(captured_n["title"], "header"))

        # downstream subtree
        if captured_is_day:
            out(_c("downstream (day activity):", "meta"))
            _print_day_activity(con, captured_n, depth=0, max_depth=captured_args.depth)
        else:
            if captured_children or captured_pinned:
                out(_c("downstream:", "meta"))
                for p in captured_pinned:
                    out(_node_line(con, p, indent="  ", sched=True))
                for c in captured_children:
                    _print_tree(con, c, depth=1, max_depth=captured_args.depth)
            else:
                out(_c("downstream: (no children)", "meta"))

        # related: other nodes sharing semantic tags
        if captured_args.related:
            own_tags = _node_tags(con, captured_args.id)
            sem_tags = [t for t in own_tags if t not in GENERIC_TAGS]
            if not sem_tags:
                out(_c("related: (only generic-dimension tags; no project/topic tag to link by)", "meta"))
            else:
                exclude = set(c["id"] for c in captured_children) | {p["id"] for p in captured_pinned} | {p["id"] for p in captured_chain}
                rel = nodes_with_tag(con, sem_tags, order="id")
                rel = [r for r in rel if r["id"] not in exclude]
                if rel:
                    out(_c(f"related (shared tag {'/'.join(sem_tags)}):", "header"))
                    for r in rel:
                        out(_node_line(con, r, indent="  "))
                else:
                    out(_c(f"related (tag {'/'.join(sem_tags)}): (no other nodes)", "meta"))

    return TextRenderable(json_result, _render)

@text_renderer("ancestors")
def _render_ancestors(data):
    if not data:
        return
    target_id = data[-1]["id"]
    for depth, r in enumerate(data):
        indent = "  " * depth
        arrow = "▶ " if r["id"] == target_id else ""
        out(f"{indent}{arrow}" + _c(f"#{r['id']}", "id") + " " + _c(f"[{r['type']}]", "type") + " " + _c(r["title"], "header" if r["id"] == target_id else None))


@output_format
def cmd_ancestors(args, con):
    """Show only the upstream path (root -> node)."""
    chain = _ancestors_chain(con, args.id)
    if not chain:
        die(f"node #{args.id} not found")
    json_result = [{"id": p["id"], "title": p["title"], "type": node_type(con, p),
                    "status": p["status"], "priority": p["priority"]} for p in chain]
    return TextRenderable(json_result, cmd_name="ancestors")

@output_format
def cmd_descendants(args, con):
    """Show only the downstream subtree (node -> all descendants)."""
    n = Node.get(con, args.id)
    if not n:
        die(f"node #{args.id} not found")
    desc_ids = sorted(_collect_descendants(con, args.id))
    live_nodes = [n for n in Node.gets(con, desc_ids) if n]
    json_data = [_node_summary_view(con, nd) for nd in live_nodes]
    captured_n = n
    captured_depth = args.depth

    def _render():
        _print_tree(con, captured_n, depth=0, max_depth=captured_depth)

    return TextRenderable(json_data, _render)

@output_format
def cmd_agenda(args, con):
    """Cross-time-range scheduling overview: every node scheduled within [start, end],
    regardless of granularity (day / week / month / quarter / year), ordered by anchor
    date. A single-month tree view misses items pinned at @month / @someday — this
    lists them all in one place so planning can spot duplicates."""
    try:
        start = _resolve_concrete_date(args.start)
        end = _resolve_concrete_date(args.end)
    except ValueError as e:
        die(f"bad date: {e}")
    if start > end:
        start, end = end, start
    inc_cancel = getattr(args, "show_canceled", False)
    show_all = getattr(args, "all", False)

    # Two schedule sources, both matter (else we recreate the very bug this guards against —
    # month/someday-level plans live in node.scheduled_date, not the sched table):
    #   - sched table on_date: concrete one-off days (+ recurrence, handled elsewhere)
    #   - node.scheduled_date:    a single fuzzy-granularity pin (@2026-06 / someday / ...)
    entries = []  # (node_id, sched_value)
    for r in _db.query(con, "sched", cols="node_id, on_date", on_date__ne=None):
        entries.append((r["node_id"], r["on_date"]))
    for r in _db.query(con, "node", cols="id, scheduled_date", scheduled_date__ne=None):
        entries.append((r["id"], r["scheduled_date"]))

    nf = make_node_filter(con, args)  # shared --tag/--para/--status filter
    hits = []          # (sort_key, node, value) for in-range scheds
    someday = []       # (node, value) for someday/unparseable, listed at the end
    seen = set()       # (node_id, value) dedup
    for node_id, val in entries:
        key = (node_id, val)
        if key in seen:
            continue
        seen.add(key)
        n = Node.get(con, node_id)
        if not n:
            continue
        if nf and not nf(node_id):
            continue
        # an explicit --status filter (handled by nf) overrides the default DONE/CANCELED
        # hide — otherwise `agenda --status DONE` would drop everything it just selected.
        if (not show_all and not getattr(args, "status", None)
                and n["status"] in TERMINAL_STATUSES
                and not (inc_cancel and n["status"] == "CANCELED")):
            continue
        level = _sched_level(val)
        if level in ("someday", "fuzzy"):
            someday.append((n, val))
            continue
        anchor = _sched_anchor(val)
        if start <= anchor <= end:
            hits.append((_sched_sort_key(val), n, val))

    hits.sort(key=lambda x: (x[0], x[1]["id"]))
    sd = [_node_summary_view(con, nd) for nd, od in sorted(someday, key=lambda x: x[0]["id"])] if args.someday else []
    json_result = {
        "range": {"start": start, "end": end},
        "items": [_node_summary_view(con, nd) for _, nd, od in hits],
        "someday": sd,
    }
    captured_hits = hits
    captured_someday = someday
    captured_start = start
    captured_end = end
    show_someday = args.someday

    def _render():
        if not captured_hits and not (show_someday and captured_someday):
            out(_c(f"(nothing scheduled between {captured_start} and {captured_end})", "meta"))
            return
        out(_c(f"agenda {captured_start} → {captured_end}:", "header"))
        for _, n, od in captured_hits:
            out(_node_line(con, n, sched=True))
        if show_someday and captured_someday:
            out(_c(f"someday / fuzzy ({len(captured_someday)}):", "meta"))
            for n, od in sorted(captured_someday, key=lambda x: x[0]["id"]):
                out(_node_line(con, n, sched=True))

    return TextRenderable(json_result, _render)



@output_format
def cmd_projects(args, con):
    """List active projects + per-project todo/done counts + recent activity.
    brief or no --since: skip the "recent YYYY-MM-DD" segment. --since: only list projects with logs after that day."""
    inc_cancel = getattr(args, "show_canceled", False)
    brief = getattr(args, "brief", False)
    # if any window flag (--since/--until or a period grain) is set, use _resolve_window to get
    # since as cutoff; otherwise since=None (no filter). Gate on _window_period (the single source
    # of the period grains) so a newly-added grain never silently slips through here. until has no
    # meaning here (we only check "active after that day").
    if getattr(args, "since", None) or getattr(args, "until", None) or _window_period(args)[0]:
        resolved_since, _ = _resolve_window(args)
        since = resolved_since
    else:
        since = None
    where = ("WHERE EXISTS(SELECT 1 FROM prop WHERE node_id=node.id AND key='type.para' "
             f"AND value='project' AND {_db.ALIVE}) AND node.{_db.ALIVE}")
    proj_params = []
    if not args.all:
        frag, p = _status_filter_sql(inc_cancel, hide_done=True)
        if frag:
            where += " AND " + frag
            proj_params.extend(p)
    projects = [
        Node.from_row(r) for r in con.execute(
            f"SELECT * FROM node {where} {_ORDER_BY_PRI_ID}",
            proj_params,
        )
    ]
    if not projects:
        return TextRenderable([], lambda: out("(no active projects)"))

    # collect per-project stats -> apply --since/--top/--limit -> render (text or json)
    items = []   # (proj_row, done, doing, pending, total, recent)
    for proj in projects:
        ids = _project_members(con, proj["id"])
        done = doing = pending = total = 0
        recent = None
        if ids:
            qm = ",".join("?" * len(ids))
            for r in con.execute(
                f"SELECT status, COUNT(*) c FROM node WHERE id IN ({qm}) AND {_db.ALIVE} GROUP BY status",
                list(ids),
            ):
                c = r["c"]
                total += c
                s = r["status"]
                if s == "DONE":
                    done += c
                elif s == "DOING":
                    doing += c
                elif s in ("CANCELED",):
                    pass
                else:
                    pending += c
            r1 = _db.query(con, "log", cols="MAX(logged_at) AS m", node_id__in=ids)[0]["m"]
            r2 = _db.query(con, "node", cols="MAX(COALESCE(closed_at, created_at)) AS m", id__in=ids)[0]["m"]
            cands = [x for x in (r1, r2) if x]
            recent = max(cands) if cands else None

        # --since filter: based on real activity signals (log time / closed_at), not created_at
        # (a newly-created task doesn't count as "active"; if it sits idle a few days it still gets filtered out)
        if since:
            r_log = _db.query(con, "log", cols="MAX(logged_at) AS m", node_id__in=ids)[0]["m"]
            r_closed = _db.query(con, "node", cols="MAX(closed_at) AS m", id__in=ids)[0]["m"]
            activity = max([x for x in (r_log, r_closed) if x], default=None)
            if not activity or _tu.local_day_of(activity) < since:
                continue
        items.append((proj, done, doing, pending, total, recent))

    items, total_items = _apply_top_limit(items, args)

    json_result = [
        ProjectResult(
            project=_node_summary_view(con, proj),
            counts=ProjectCounts(done=done, doing=doing, pending=pending, total=total),
            latest_activity=recent,
        )
        for proj, done, doing, pending, total, recent in items
    ]
    captured_items = items
    captured_total_items = total_items
    captured_brief = brief

    def _render():
        _print_truncation_hint(len(captured_items), captured_total_items)
        for proj, done, doing, pending, total, recent in captured_items:
            pri = _pri_marker(proj["priority"])
            parts = [f"done {done}/{total}"]
            if doing:
                parts.append(f"doing {doing}")
            if pending:
                parts.append(f"todo {pending}")
            stat = " · ".join(parts)
            if recent and not captured_brief:
                stat += f" · latest {_tu.utc_to_local(recent)[:16]}"
            out(_c(f"#{proj['id']:<3d}", "id") + " " + pri + " " + _c(proj["title"], "header") + " — " + _c(stat, "meta"))

    return TextRenderable(json_result, _render)


@output_format
def cmd_overview(args, con):
    """`wl overview <id>` — bounded project/node overview in one command.
    Separates three membership scopes explicitly:
      - direct_children: nodes with parent_id == id
      - subtree: all live descendants (excluding id itself)
      - tag_linked: workitems outside subtree sharing a semantic tag with id
    Projects columns and limits at query time; skips log bodies except bounded previews."""
    nid = args.id
    node = Node.get(con, nid)
    if not node:
        die(f"node #{nid} not found")
    limit = getattr(args, "limit", None)
    if limit is None:
        limit = 5
    if limit < 0:
        die("--limit must be >= 0")
    logs_limit = getattr(args, "logs", None)
    if logs_limit is None:
        logs_limit = 2
    if logs_limit < 0:
        die("--logs must be >= 0")
    inc_cancel = getattr(args, "show_canceled", False)
    cfrag, cparams = _status_filter_sql(include_canceled=inc_cancel, col="status")
    cancel_sql = (" AND " + cfrag) if cfrag else ""

    # 1. Direct children: projected columns only
    direct_rows = con.execute(
        f"SELECT id, title, status, priority FROM node "
        f"WHERE parent_id = ? AND {_db.ALIVE}{cancel_sql} "
        f"ORDER BY priority NULLS LAST, id",
        [nid] + cparams,
    ).fetchall()
    direct_by_status = {}
    direct_active = []
    for r in direct_rows:
        st = r["status"] or "TODO"
        direct_by_status[st] = direct_by_status.get(st, 0) + 1
        if st in ("DOING", "WAIT") and (not limit or len(direct_active) < limit):
            direct_active.append({
                "id": r["id"],
                "title": r["title"],
                "status": st,
                "priority": r["priority"],
            })

    active_total = sum(direct_by_status.get(status, 0) for status in ("DOING", "WAIT"))

    # 2. Subtree (all descendants, excluding self)
    desc_ids = sorted(i for i in _collect_descendants(con, nid) if i != nid)
    subtree_by_status = {}
    subtree_total = 0
    recent_items = []
    if desc_ids:
        ph = ",".join("?" * len(desc_ids))
        for r in con.execute(
            f"SELECT COALESCE(status, 'TODO') AS st, COUNT(*) AS c FROM node "
            f"WHERE id IN ({ph}) AND {_db.ALIVE}{cancel_sql} GROUP BY st",
            desc_ids + cparams,
        ):
            subtree_by_status[r["st"]] = r["c"]
            subtree_total += r["c"]

        # Top-N recent descendants ordered by latest log time (fallback created_at), then id desc
        sql_limit = "" if limit == 0 else f" LIMIT {int(limit)}"
        recent_rows = con.execute(
            f"""SELECT n.id, n.title, n.status, n.priority, n.created_at,
                       l.id AS last_log_id, l.logged_at AS last_log_at,
                       COALESCE(l.logged_at, n.created_at) AS sort_at
                FROM node n
                LEFT JOIN log l ON l.id = (
                    SELECT l2.id FROM log l2
                    WHERE l2.node_id = n.id AND l2.{_db.ALIVE}
                    ORDER BY l2.logged_at DESC, l2.id DESC LIMIT 1
                )
                WHERE n.id IN ({ph}) AND n.{_db.ALIVE}{cancel_sql}
                ORDER BY sort_at DESC, n.id DESC{sql_limit}""",
            desc_ids + cparams,
        ).fetchall()
        for r in recent_rows:
            item = {
                "id": r["id"],
                "title": r["title"],
                "status": r["status"] or "TODO",
                "priority": r["priority"],
                "updated_at": r["sort_at"],
                "last_log_id": r["last_log_id"],
            }
            if r["last_log_id"] is not None:
                item["log_cmd"] = f"wl log show L{r['last_log_id']}"
            recent_items.append(item)

    # 3. Tag-linked workitems OUTSIDE the subtree (shares semantic tags with project)
    proj_tags = sorted({r["tag"] for r in _db.query(con, "tag", cols="tag", node_id=nid)} - GENERIC_TAGS)
    tag_linked_by_status = {}
    tag_linked_total = 0
    if proj_tags:
        desc_set = set(desc_ids) | {nid}
        tag_rows = nodes_with_tag(con, proj_tags, types=("task", "meetlog", "habit"), cols="id, status")
        for r in tag_rows:
            if r["id"] in desc_set:
                continue
            st = r["status"] or "TODO"
            if not inc_cancel and st == "CANCELED":
                continue
            tag_linked_by_status[st] = tag_linked_by_status.get(st, 0) + 1
            tag_linked_total += 1

    # 4. Node's own recent logs (COUNT + LIMIT at SQL level)
    own_logs_total = con.execute(
        f"SELECT COUNT(*) FROM log WHERE node_id = ? AND {_db.ALIVE}", (nid,)
    ).fetchone()[0]
    own_logs = []
    if logs_limit > 0 and own_logs_total > 0:
        for r in con.execute(
            f"SELECT id, logged_at, body FROM log WHERE node_id = ? AND {_db.ALIVE} "
            f"ORDER BY logged_at DESC, id DESC LIMIT ?",
            (nid, logs_limit),
        ):
            first_line = next((ln.strip() for ln in (r["body"] or "").splitlines() if ln.strip()), "")
            preview = (first_line[:80] + "…") if len(first_line) > 80 else first_line
            own_logs.append({
                "id": r["id"],
                "logged_at": r["logged_at"],
                "preview": preview,
                "full_cmd": f"wl log show L{r['id']}",
            })

    data = {
        "node": {
            "id": node["id"],
            "title": node["title"],
            "status": node["status"],
            "priority": node["priority"],
            "parent_id": node["parent_id"],
            "type": node_type(con, nid),
        },
        "direct_children": {
            "total": len(direct_rows),
            "by_status": direct_by_status,
        },
        "direct_active": direct_active,
        "direct_active_total": active_total,
        "direct_active_omitted": active_total - len(direct_active),
        "direct_active_full_cmd": f"wl ls --parent {nid} --status DOING,WAIT --limit 0",
        "subtree": {
            "total": subtree_total,
            "by_status": subtree_by_status,
            "excludes_self": True,
        },
        "tag_linked": {
            "total": tag_linked_total,
            "by_status": tag_linked_by_status,
            "shared_tags": proj_tags,
            "excludes_subtree": True,
        },
        "recent_descendants": {
            "total": subtree_total,
            "shown": len(recent_items),
            "omitted": max(0, subtree_total - len(recent_items)),
            "sort": "last_log_at_desc_fallback_created_at",
            "includes_terminal": True,
            "items": recent_items,
            "full_cmd": f"wl ls --root {nid} --all --sort updated",
        },
        "recent_logs": {
            "total": own_logs_total,
            "shown": len(own_logs),
            "omitted": max(0, own_logs_total - len(own_logs)),
            "items": own_logs,
            "more_cmd": f"wl logs --id {nid} --tail {max(own_logs_total, 5)} --no-body",
        },
        "detail_cmd": f"wl show {nid}",
    }

    def _render():
        n = data["node"]
        pri = _pri_marker(n["priority"])
        st = f" [{n['status']}]" if n["status"] else ""
        parent = n["parent_id"] if n["parent_id"] is not None else "-"
        out(_c(f"#{n['id']}", "id") + " " + pri + _c(st, "meta") + " " + _c(n["title"], "header")
            + " " + _c(f"parent={parent}", "meta"))

        def _fmt_counts(by_st):
            order = ("DOING", "WAIT", "TODO", "LATER", "DEFERRED", "DONE", "CANCELED")
            bits = [f"{k}:{by_st[k]}" for k in order if by_st.get(k)]
            return ", ".join(bits) if bits else "none"

        dc = data["direct_children"]
        st_sub = data["subtree"]
        tl = data["tag_linked"]
        out(_c(f"  direct children ({dc['total']}): {_fmt_counts(dc['by_status'])}", "meta"))
        out(_c(f"  subtree ({st_sub['total']}, excl. self): {_fmt_counts(st_sub['by_status'])}", "meta"))
        if tl["shared_tags"]:
            out(_c(f"  tag-linked ({tl['total']}, tags={','.join(tl['shared_tags'])}, excl. subtree): "
                   f"{_fmt_counts(tl['by_status'])}", "meta"))
        else:
            out(_c("  tag-linked (0): none", "meta"))

        if data["direct_active"]:
            out(_c(f"  direct active ({len(direct_active)}/{active_total}):", "header"))
            if data["direct_active_omitted"]:
                out(_c(f"    {data['direct_active_omitted']} omitted, see {data['direct_active_full_cmd']}", "meta"))
            for item in data["direct_active"]:
                mk = _c(_status_marker(item["status"]), _STATUS_STYLE.get(item["status"], "todo"))
                out("    " + mk + " " + _c(f"#{item['id']}", "id") + " " + _c(item["title"]))

        rd = data["recent_descendants"]
        if rd["items"]:
            out(_c(f"  recent descendants ({rd['shown']}/{rd['total']}, by last log time, incl. terminal):", "header"))
            for item in rd["items"]:
                lid_str = f" (L{item['last_log_id']})" if item["last_log_id"] else ""
                mk = _c(_status_marker(item["status"]), _STATUS_STYLE.get(item["status"], "todo"))
                out("    " + mk + " " + _c(f"#{item['id']}", "id") + " "
                    + _c(item["title"]) + _c(lid_str, "meta"))
            if rd["omitted"]:
                out(_c(f"    … {rd['omitted']} omitted; all: {rd['full_cmd']}", "meta"))

        rl = data["recent_logs"]
        if rl["items"]:
            out(_c(f"  project logs ({rl['shown']}/{rl['total']}):", "header"))
            for lg in rl["items"]:
                when = _tu.utc_to_local(lg["logged_at"])[:16] if lg["logged_at"] else ""
                out("    " + _c(f"L{lg['id']}", "id") + " " + _c(when, "meta") + " "
                    + _c(lg["preview"]) + " " + _c(f"({lg['full_cmd']})", "meta"))
            if rl["omitted"]:
                out(_c(f"    … {rl['omitted']} earlier log(s) omitted; list: {rl['more_cmd']}", "meta"))

    return TextRenderable(data, _render)


@text_renderer("types")
def _render_types(data):
    from collections import OrderedDict
    if not data:
        out("(no type.*/date.* props yet)")
        return
    by_key = OrderedDict()
    for r in data:
        by_key.setdefault(r["key"], []).append((r["value"], r["count"]))
    # type.* facets first (the classification), then date.* time values; alphabetical within each
    keys = sorted(by_key, key=lambda k: (0 if k.startswith("type.") else 1, k))
    lv = _nt.DATE_LEVELS
    for k in keys:
        vs = by_key[k]
        # type.date: order by time level (finest first → lifetime last), not by count
        if k == _nt.K_DATE:
            vs = sorted(vs, key=lambda vc: lv.index(vc[0]) if vc[0] in lv else -1, reverse=True)
        # date.period/start/end are high-cardinality time values — show the total, not every value
        if k.startswith("date.") and len(vs) > 6:
            body = f"{sum(c for _, c in vs)} ({len(vs)} distinct)"
        else:
            # an existence facet with no sub-value (custom type.<x> stored as "") shows just its count
            body = " · ".join(f"{v} {c}" if v else str(c) for v, c in vs)
        out(_c(f"{k:13}", "type") + " " + _c(body, "meta"))


@output_format
def cmd_types(args, con):
    """List the ``type.*`` / ``date.*`` classification props in use + counts — the RAW vocabulary
    grouped by key, each facet shown on its own. Exposes the underlying namespaced
    props directly (no auto-mapping): a node appears under every facet it carries, so the orthogonal
    model is visible (a habit task counts under both ``type.para=task`` and ``type.habit``)."""
    from collections import OrderedDict
    rows = con.execute(
        "SELECT key, value, COUNT(*) c FROM prop "
        f"WHERE {_db.ALIVE} AND (key LIKE 'type.%' OR key LIKE 'date.%') "
        "GROUP BY key, value ORDER BY key, c DESC, value").fetchall()
    by_key = OrderedDict()
    for r in rows:
        by_key.setdefault(r["key"], []).append((r["value"], r["c"]))
    # type.* facets first (the classification), then date.* time values; alphabetical within each
    keys = sorted(by_key, key=lambda k: (0 if k.startswith("type.") else 1, k))
    json_result = [{"key": k, "value": v, "count": c} for k in keys for v, c in by_key[k]]
    return TextRenderable(json_result, cmd_name="types")


def _list_vocab(con, table, col, *, style, sort_by_count=True):
    """List the distinct `col` values in use (live rows) + a count of each — the shared engine for
    the `tags`/`props`/`metrics` "what vocabulary is in use" lists. `table`/`col` are
    code-controlled (never user input). Returns TextRenderable(json_data, render_fn)."""
    rows = con.execute(
        f"SELECT {col} AS v, COUNT(*) c FROM {table} WHERE {_db.ALIVE} GROUP BY {col}"
    ).fetchall()
    key = (lambda r: (-r["c"], str(r["v"]))) if sort_by_count else (lambda r: str(r["v"]))
    rows = sorted(rows, key=key)
    json_data = [{col: r["v"], "count": r["c"]} for r in rows]
    captured_rows = rows
    captured_style = style
    captured_col = col

    def _render():
        if not captured_rows:
            out("(none)")
        else:
            w = max((len(str(r["v"])) for r in captured_rows), default=0)
            for r in captured_rows:
                out(_c(f"{str(r['v']):{w}}", captured_style) + "  " + _c(str(r["c"]), "meta"))

    return TextRenderable(json_data, _render)


@output_format
def cmd_tags(args, con):
    """List every tag in use + a count of nodes carrying it (most-used first). The cross-node
    companion to `wl tag <id>`; pair with `wl ls -t <tag>` to list a tag's nodes."""
    return _list_vocab(con, "tag", "tag", style="tag")


@output_format
def cmd_props(args, con):
    """List every prop key in use + a count (alphabetical, so namespaces like github.* / linear.*
    group). The cross-node companion to `wl prop ls <id>`; pair with `wl ls --prop <key>`."""
    return _list_vocab(con, "prop", "key", style="meta", sort_by_count=False)


@output_format
def cmd_metrics(args, con):
    """List every metric tag in use + a count of datapoints (most-used first). The cross-node
    companion to `wl metric ls <id>`."""
    return _list_vocab(con, "metric", "tag", style="tag")


@output_format
def cmd_changes(args, con):
    """Per-project changes in a time window: closed / added / log activity (input for weekly reports / Linear update)."""
    since, until = _resolve_window(args)

    def in_win(ts):
        return bool(ts) and since <= _tu.local_day_of(ts) <= until

    projects = nodes_with_type(con, "type.para", "project", order="priority NULLS LAST, id")

    buckets = []
    for proj in projects:
        members = list(_project_members(con, proj["id"]))
        done, added_open, logged = [], [], 0
        for mid, n in zip(members, Node.gets(con, members)):
            d = in_win(n["closed_at"])
            if d:
                done.append(n)
            elif in_win(n["created_at"]):
                added_open.append(n)
            has_log = con.execute(
                f"SELECT 1 FROM log WHERE node_id = ? AND {_tu.local_day_sql('logged_at')} BETWEEN ? AND ? AND {_db.ALIVE} LIMIT 1",
                (mid, since, until),
            ).fetchone()
            if has_log:
                logged += 1
        if not (done or added_open or logged):
            continue
        buckets.append((proj, done, added_open, logged))

    json_result = [{
        "project": _node_summary_view(con, proj),
        "done": [_node_summary_view(con, n) for n in done],
        "added_open": [_node_summary_view(con, n) for n in added_open],
        "logged": logged,
    } for proj, done, added_open, logged in buckets]
    captured_buckets = buckets
    captured_since = since
    captured_until = until

    def _render():
        out(_c(f"📅 {captured_since} ~ {captured_until} change summary", "header"))
        if not captured_buckets:
            out(_c("(no project changes in window)", "meta"))
            return
        for proj, done, added_open, logged in captured_buckets:
            _group_header(proj["title"], pri=proj["priority"])
            if done:
                out("  " + _c("✓ done", "done") + f" {len(done)}: " + _c(", ".join(f"#{n['id']} {n['title']}" for n in done)))
            if added_open:
                out(f"  + added open {len(added_open)}: " + _c(", ".join(f"#{n['id']} {n['title']}" for n in added_open)))
            if logged:
                out("  " + _c(f"· {logged} node(s) with progress logs", "meta"))

    return TextRenderable(json_result, _render)





_HOURS_GAP_SEC = 60 * 60   # a gap larger than this is a break (lunch / meeting / overnight), not work — dropped whole, not capped, so a real break never counts


def _hm(minutes):
    """Minutes -> compact 2h05m / 45m / 0 (no brackets, for the hours breakdown)."""
    m = int(minutes)
    if m <= 0:
        return "0"
    h, mm = divmod(m, 60)
    return f"{h}h{mm:02d}m" if h else f"{mm}m"


def _hours_group(con, node_id, title, logged_at, by):
    """(group key, display title) for a log's node under the chosen `--by` dimension."""
    if by == "task":
        return node_id, title
    if by == "day":
        day = _tu.local_day_of(logged_at)
        return day, day
    pid, ptitle = _node_project(con, node_id)
    return (pid if pid is not None else ptitle), ptitle


def _hours_spans_result(con, since, until, rows):
    """Chronological continuous-activity spans (for overlaying against other presence sources).
    A span = a maximal run of back-to-back same-node intervals (gap ≤ 60 min); a node switch or a
    break ends it. start/end are UTC instants (wl convention); the text view renders local time."""
    spans = []
    for i in range(len(rows) - 1):
        t0, t1 = rows[i]["logged_at"], rows[i + 1]["logged_at"]
        dur = (_tu.parse_ts(t1) - _tu.parse_ts(t0)).total_seconds()
        if dur <= 0 or dur > _HOURS_GAP_SEC:
            continue
        nid = rows[i]["node_id"]
        if spans and spans[-1]["node_id"] == nid and spans[-1]["end"] == t0:
            spans[-1]["end"] = t1   # contiguous same node -> extend
        else:
            spans.append({"start": t0, "end": t1, "node_id": nid, "title": rows[i]["title"]})
    for s in spans:
        s["min"] = round((_tu.parse_ts(s["end"]) - _tu.parse_ts(s["start"])).total_seconds() / 60)
        pid, ptitle = _node_project(con, s["node_id"])
        s["project_id"], s["project"] = pid, ptitle
    spans = [{"start": s["start"], "end": s["end"], "min": s["min"], "node_id": s["node_id"],
              "title": s["title"], "project_id": s["project_id"], "project": s["project"]} for s in spans]
    total_min = sum(s["min"] for s in spans)
    result = {"since": since, "until": until, "spans": spans, "total_min": total_min}

    def _render():
        out(_c(f"⏱  {since} ~ {until} · activity spans", "header"))
        if not spans:
            out(_c("(no log activity in window)", "meta"))
            return
        prev_end = None
        for s in spans:
            if prev_end and s["start"] != prev_end:
                gap = round((_tu.parse_ts(s["start"]) - _tu.parse_ts(prev_end)).total_seconds() / 60)
                out(_c(f"        ····· break {_hm(gap)} ·····", "meta"))
            st, en = _tu.utc_to_local(s["start"])[11:16], _tu.utc_to_local(s["end"])[11:16]
            out(f"  {st}–{en} {_hm(s['min']):>6}  " + _c(f"#{s['node_id']} {s['title']}"[:52], "body"))
            prev_end = s["end"]
        out(_c(f"── {len(spans)} spans · active {_hm(total_min)} · log-activity, overlay other sources to find real presence", "meta"))

    return TextRenderable(result, _render)


@output_format
def cmd_hours(args, con):
    """Where time went, reconstructed from the log stream: each adjacent-log interval (capped at
    60 min) is attributed to the EARLIER log's node, then grouped by project / task / day. This
    measures log-activity time (work happening on a node, human or agent) — not pure human
    presence, which needs the external multi-source tool."""
    date = getattr(args, "date", None)
    if date:
        try:
            since = until = _resolve_concrete_date(date)
        except ValueError:
            die(f"invalid date '{date}' (use YYYY-MM-DD / today / yesterday)")
    elif getattr(args, "since", None) or getattr(args, "until", None) or _window_period(args)[0]:
        since, until = _resolve_window(args)
    else:
        since = until = _tu.today()
    by = getattr(args, "by", None) or "project"

    rows = con.execute(
        f"SELECT log.node_id AS node_id, log.logged_at AS logged_at, node.title AS title "
        f"FROM log JOIN node ON log.node_id = node.id "
        f"WHERE {_tu.local_day_sql('log.logged_at')} BETWEEN ? AND ? AND log.{_db.ALIVE} "
        f"ORDER BY log.logged_at",
        (since, until),
    ).fetchall()

    if getattr(args, "spans", False):
        return _hours_spans_result(con, since, until, rows)

    secs, titles = {}, {}
    for i in range(len(rows) - 1):
        dur = (_tu.parse_ts(rows[i + 1]["logged_at"]) - _tu.parse_ts(rows[i]["logged_at"])).total_seconds()
        if dur <= 0 or dur > _HOURS_GAP_SEC:   # non-positive or a break -> not continuous work
            continue
        key, title = _hours_group(con, rows[i]["node_id"], rows[i]["title"], rows[i]["logged_at"], by)
        secs[key] = secs.get(key, 0) + dur
        titles[key] = title

    total_sec = sum(secs.values())
    groups = sorted(
        [{"id": k if isinstance(k, int) else None, "title": titles[k],
          "min": round(v / 60), "pct": round(v / total_sec * 100, 1)}
         for k, v in secs.items()],
        key=lambda g: g["min"], reverse=True,
    )
    result = {"since": since, "until": until, "by": by,
              "total_min": round(total_sec / 60), "groups": groups}
    cap_res = result

    def _render():
        out(_c(f"⏱  {cap_res['since']} ~ {cap_res['until']} · hours by {by}", "header"))
        gs = cap_res["groups"]
        if not gs:
            out(_c("(no log activity in window)", "meta"))
            return
        width, mx = 20, gs[0]["min"] or 1
        for g in gs:
            fill = max(1, round(g["min"] / mx * width))
            bar = "█" * fill + " " * (width - fill)
            label = (f"#{g['id']} " if g["id"] else "") + g["title"]
            out("  " + _c(bar, "id") + f" {_hm(g['min']):>6} {g['pct']:>4.0f}%  " + _c(label[:56], "body"))
        out(_c(f"── total {_hm(cap_res['total_min'])} · from log cadence (gaps >60m = breaks, dropped); activity not presence", "meta"))

    return TextRenderable(result, _render)


# --- DRY helpers: filter / truncate / bulk status change, reused across commands ---






def _summary_buckets(con, args):
    """Compute the [since, until] window + the node buckets a summary needs: done / added-open /
    doing / pending lists and total clock minutes, all scoped to that local-day window."""
    since, until = _resolve_window(args)
    inc_cancel = getattr(args, "show_canceled", False)

    def inw(ts):
        # ts is a UTC *_at instant -> compare on its local calendar day
        return bool(ts) and since <= _tu.local_day_of(ts) <= until

    sql = f"SELECT * FROM node n WHERE n.{_db.ALIVE}"
    sm_params = []
    frag, p = _status_filter_sql(include_canceled=inc_cancel)
    if frag:
        sql += " AND " + frag
        sm_params.extend(p)
    # candidate = status-filtered nodes; work-item classification is a Python pass over just this batch
    nodes = filter_workitems(con, [Node.from_row(r) for r in con.execute(sql, sm_params)])
    done = [n for n in nodes if inw(n["closed_at"])]
    added_open = [n for n in nodes if inw(n["created_at"]) and not inw(n["closed_at"])]
    doing = [n for n in nodes if n["status"] == "DOING"]

    clock_min = 0
    for r in Clock.query(con, end_at__ne=None):
        if inw(r.end_at):
            clock_min += int((r.elapsed_sec or 0) / 60)

    # pending (window-relevant): planned / doing / added-in-window and not done
    pending = [
        n for n in nodes
        if (n["status"] or "TODO") not in TERMINAL_STATUSES
        and (_has_tag(con, n["id"], "planned") or n["status"] == "DOING" or inw(n["created_at"]))
    ]
    return {"since": since, "until": until, "nodes": nodes, "done": done,
            "added_open": added_open, "doing": doing, "clock_min": clock_min, "pending": pending}


def _summary_json_data(con, b):
    """`wl summary -o json`: window + totals + by-direction done counts + flat done/pending lists."""
    since, until = b["since"], b["until"]
    nodes, done, doing = b["nodes"], b["done"], b["doing"]
    added_open, pending, clock_min = b["added_open"], b["pending"], b["clock_min"]
    # machine view: window + totals + by-direction done counts + flat done/pending node lists
    # (group by parent/project from the summaries if needed; the text view does the grouping).
    return {
        "since": since, "until": until,
        "totals": {"done": len(done), "doing": len(doing),
                   "added_open": len(added_open), "clock_min": clock_min},
        "by_direction": {d: len([n for n in done if _has_tag(con, n["id"], d)])
                         for d in ("work", "personal")},
        "done": [_node_summary_view(con, n) for n in done],
        "pending": [_node_summary_view(con, n) for n in pending],
    }


def _render_summary(con, args, b):
    """Text summary: totals line, by-direction counts, then the by-day or by-project grouping."""
    since, until = b["since"], b["until"]
    nodes, done, doing = b["nodes"], b["done"], b["doing"]
    added_open, pending, clock_min = b["added_open"], b["pending"], b["clock_min"]
    out(_c(f"📊 {since} ~ {until} summary", "header"))
    line = f"done {len(done)} · doing {len(doing)} · added-open {len(added_open)}"
    if clock_min:
        line += f" · clock {clock_min // 60}h{clock_min % 60}m"
    out(_c(line))

    # dashboard header: when the window names one time node (--week/--month/--quarter/--year),
    # show that node's goal + [done/total] + target nodes, aligning summary with the wl day header
    _level, _period = _window_period(args)
    if _level:
        _emit_time_goal_header(con, _level, _period)

    # by direction
    dir_lines = []
    for d in ("work", "personal"):
        dd = [n for n in done if _has_tag(con, n["id"], d)]
        if dd:
            dir_lines.append(f"  {d}: done {len(dd)}")
    if dir_lines:
        out(_c("\nby direction:", "header"))
        out(_c("\n".join(dir_lines)))

    # === by project: per-project done + pending (grouped by status), each with priority + clock ===
    done_map = {n["id"]: n for n in done}
    pend_map = {n["id"]: n for n in pending}

    def _print_block(p_done, p_pending, p_worked=None, indent="    "):
        if p_done:
            for n in sorted(p_done, key=lambda n: (n["priority"] or "Z", n["id"])):
                out(_node_line(con, n, indent=indent, done=True, planned=True, clock=True, sched=True))
        if p_worked:
            out(_c(f"{indent}· worked (有进展):", "meta"))
            for n in sorted(p_worked, key=lambda n: (n["priority"] or "Z", n["id"])):
                out(_node_line(con, n, indent=indent + "  ", planned=True, clock=True, sched=True))
        if p_pending:
            by_status = {}
            for n in p_pending:
                by_status.setdefault(n["status"] or "TODO", []).append(n)
            for st, label in (("DOING", "doing"), ("TODO", "todo"), ("LATER", "later"), ("WAIT", "waiting")):
                grp = by_status.get(st, [])
                if not grp:
                    continue
                out(_c(f"{indent}· {label} ({st}):", "meta"))
                for n in sorted(grp, key=lambda n: (n["priority"] or "Z", n["id"])):
                    out(_node_line(con, n, indent=indent + "  ", planned=True, clock=True, sched=True))

    if args.by == "day":
        from collections import defaultdict

        day_done = defaultdict(list)
        for n in done:
            day_done[_tu.local_day_of(n["closed_at"])].append(n)
        day_pend = defaultdict(list)
        for n in pending:
            # scheduled_date is a literal date; created_at is a UTC instant -> local day
            d = (n["scheduled_date"][:10] if n["scheduled_date"]
                 else (_tu.local_day_of(n["created_at"]) if n["created_at"] else "")) or "unscheduled"
            day_pend[d].append(n)
        # worked: tasks with log activity on a given local day (log-centric). This is the piece the
        # node-centric done/pending buckets miss — a day's progress on a task created/closed another
        # day. Universe = the same task/meetlog/habit nodes; logged_at (a UTC instant) -> local day.
        nmap = {n["id"]: n for n in nodes}
        day_worked = defaultdict(list)
        seen = defaultdict(set)
        rows = con.execute(
            f"SELECT DISTINCT node_id, {_tu.local_day_sql('logged_at')} AS d FROM log "
            f"WHERE {_db.ALIVE} AND {_tu.local_day_sql('logged_at')} BETWEEN ? AND ?",
            (since, until)).fetchall()
        for r in rows:
            n = nmap.get(r["node_id"])
            d = r["d"]
            if n is None or n["id"] in seen[d]:
                continue
            # don't repeat a task already shown as done that same day
            if any(x["id"] == n["id"] for x in day_done.get(d, [])):
                continue
            seen[d].add(n["id"])
            day_worked[d].append(n)
        # a worked task created the same day is also in pending[d]; show it once, under worked
        for d, ws in day_worked.items():
            wset = {n["id"] for n in ws}
            if d in day_pend:
                day_pend[d] = [n for n in day_pend[d] if n["id"] not in wset]
        if day_done or day_pend or day_worked:
            out(_c("\n=== by day ===", "header"))
            for d in sorted(set(day_done) | set(day_pend) | set(day_worked)):
                pd = day_done.get(d, [])
                pw = day_worked.get(d, [])
                pp = day_pend.get(d, [])
                _group_header(d, suffix=f"(done {len(pd)} / worked {len(pw)} / pending {len(pp)})")
                _print_block(pd, pp, p_worked=pw)
    elif done_map or pend_map:
        out(_c("\n=== by project ===", "header"))
        projects = nodes_with_type(con, "type.para", "project", order="priority NULLS LAST, id")
        # by default dedup by task id: a task appearing in multiple projects is listed only in the first match;
        # --no-dedup restores the old behavior (task repeated in each project bucket).
        dedup = not getattr(args, "no_dedup", False)
        projects_only = getattr(args, "brief", False) or getattr(args, "projects_only", False)
        top_n = getattr(args, "top", None)
        claimed = set()
        # compute pd/pp per project first, used for --top sort; dedup happens here
        plan = []  # [(proj, pd, pp)]
        for proj in projects:
            members = _project_members(con, proj["id"])
            if dedup:
                pd = [done_map[i] for i in members if i in done_map and i not in claimed]
                pp = [pend_map[i] for i in members if i in pend_map and i not in claimed]
            else:
                pd = [done_map[i] for i in members if i in done_map]
                pp = [pend_map[i] for i in members if i in pend_map]
            if not (pd or pp):
                continue
            # claimed is always tracked (dedup uses it to exclude in later projects; no-dedup only affects the "unassigned" segment)
            claimed |= {n["id"] for n in pd} | {n["id"] for n in pp}
            plan.append((proj, pd, pp))
        if top_n is not None:
            plan.sort(key=lambda x: (len(x[1]) + len(x[2])), reverse=True)
            plan = plan[:top_n]
        for proj, pd, pp in plan:
            _group_header(proj["title"], pri=proj["priority"], suffix=f"(done {len(pd)} / pending {len(pp)})")
            if not projects_only:
                _print_block(pd, pp)
        # window nodes not in any project
        od = [done_map[i] for i in done_map if i not in claimed]
        op = [pend_map[i] for i in pend_map if i not in claimed]
        if (od or op) and top_n is None:
            _group_header("(unassigned)", suffix=f"(done {len(od)} / pending {len(op)})")
            if not projects_only:
                _print_block(od, op)


@output_format
def cmd_summary(args, con):
    """Time-window summary: aggregate counts + sliced by direction/project + completion list (input for weekly / monthly reports)."""
    b = _summary_buckets(con, args)
    json_data = _summary_json_data(con, b)
    captured_b = b
    captured_args = args

    def _render():
        _render_summary(con, captured_args, captured_b)

    return TextRenderable(json_data, _render)

def _render_logs(con, args, rows):
    """Render fetched log rows in text mode: --group day (day-view grouping), --by-task
    (per-task last-N), or the flat one-line-per-log list. Tail/brief/limit all resolved here.
    Returns the (possibly tail/limit-sliced) rows so the caller can use them for JSON output."""
    brief = _is_brief(args, "no_body")
    by_task = getattr(args, "by_task", False)
    grouped = getattr(args, "group", "none") == "day"
    # tail default 3 (aligns with wl day / wl tree); 0 = no expansion; --all-logs / large number = full expansion
    tail = _resolve_log_tail(args, brief, default_tail=3)

    if grouped:
        # date header -> bucket -> project -> task -> log (reuse day-view grouping)
        from collections import OrderedDict

        by_date = OrderedDict()
        for r in rows:
            by_date.setdefault(_tu.local_day_of(str(r["logged_at"])), []).append(r)
        log_tail = tail  # reuse (default 3 / 0 when brief / None when --all-logs)
        for d, drows in by_date.items():
            out(_c(d, "header"))
            items = {}
            for r in drows:
                items.setdefault(r["node_id"], {"node": r, "logs": []})["logs"].append(r["body"])
            _render_day_group(con, items, by=getattr(args, "by", "project"),
                              sched_ids=_scheduled_node_ids(con, d), log_tail=log_tail,
                              full=_log_full(args))
            out("")
        return rows

    if by_task:
        # aggregate by task: last N per task (default all)
        from collections import OrderedDict

        groups = OrderedDict()
        for r in rows:
            groups.setdefault(r["node_id"], {"title": r["title"], "rows": []})["rows"].append(r)
        full = _log_full(args)
        for nid, g in groups.items():
            if tail is None:
                picks = g["rows"]
            elif tail <= 0:
                picks = []  # tail 0 = no expansion (same as brief 'header only')
            else:
                picks = g["rows"][-tail:]
            title = g["title"] if full else g["title"][:60]
            head = _c(f"#{nid}", "id") + " " + _c(f"'{title}'")
            if tail is not None and len(g["rows"]) > tail:
                head += " " + _c(f"({len(g['rows'])} total, showing last {tail})", "meta")
            else:
                head += " " + _c(f"({len(g['rows'])} entries)", "meta")
            out(head)
            if brief:
                # brief + by_task: list all dates, no body (bypassing tail=0-truncated picks)
                dates = ", ".join(_tu.local_day_of(r["logged_at"]) for r in g["rows"])
                out("    " + _c(dates, "meta"))
                continue
            for r in picks:
                lat = _tu.utc_to_local(r["logged_at"])
                if full:
                    tag = r["tag"] or "note"
                    out("    " + _c(f"[{lat}]", "meta") + " " + _c(tag, "meta"))
                    for line in (r["body"] or "").split("\n"):
                        out("    " + _c(line))
                else:
                    # --by-task indent "    [YYYY-MM-DD HH:MM:SS] " ~ 26 cols
                    body = _truncate_log_body(r["body"], indent_cols=26, full=False)
                    out("    " + _c(f"[{lat}]", "meta") + " " + _c(body))
        return rows

    # --tail N also works in --id single-task mode (consistent with --by-task tail)
    # without --by-task, tail directly slices the flat list tail, coordinating with _apply_top_limit
    raw_tail = getattr(args, "tail", None)
    if raw_tail is not None and raw_tail > 0 and len(rows) > raw_tail:
        omitted = len(rows) - raw_tail
        rows = rows[-raw_tail:]
        out(_c(f"… ({omitted} earlier elided, showing last {raw_tail}); use --all-logs or --limit 0 to see all", "meta"))
    elif raw_tail is None:
        rows, total = _apply_top_limit(rows, args)
        _print_truncation_hint(len(rows), total, extra="--limit 0 for all")
    full = _log_full(args)
    for r in rows:
        lid = _c(f"#L{r['id']}", "id")
        lat = _tu.utc_to_local(r["logged_at"])  # UTC stored -> local for display
        if brief:
            out(_c(f"[{_tu.local_day_of(r['logged_at'])}]", "meta") + " " + lid + " " + _c(f"#{r['node_id']}", "id") + " " + _c(f"{r['title'][:50]}"))
        elif full:
            # title, tag, and body in full; newlines in the body stay on their own lines
            tag = r["tag"] or "note"
            out(_c(f"[{lat}]", "meta") + " " + lid + " " + _c(f"#{r['node_id']}", "id") + " "
                + _c(tag, "meta") + " " + _c(f"'{r['title']}'"))
            for line in (r["body"] or "").split("\n"):
                out(_c(line))
        else:
            # flat logs row "[YYYY-MM-DD HH:MM:SS] #L<id> #<node> 'title': <body>" — one
            # line. Both the title and the body are variable / CJK-wide, so budget the
            # terminal width across them instead of a fixed indent guess: a wide CJK
            # title alone used to fill the line and push the body to a second row.
            fixed_w = _display_width(f"[{lat}] #L{r['id']} #{r['node_id']} '': ")
            rem = max(20, _term_width() - fixed_w)
            # title takes up to ~40% of the remaining width, body the rest
            title_disp = _truncate_log_body(r["title"], indent_cols=_term_width() - max(8, int(rem * 0.4)))
            body_indent = fixed_w + _display_width(title_disp)
            body = _truncate_log_body(r["body"], indent_cols=body_indent, full=False)
            out(_c(f"[{lat}]", "meta") + " " + lid + " " + _c(f"#{r['node_id']}", "id") + " " + _c(f"'{title_disp}': {body}"))
    return rows



def _logs_json_data(rows):
    """`wl logs -o json`: one flat object per log row (empty window → [])."""
    return [
        {"id": r["id"], "node_id": r["node_id"],
         "logged_at": _tu.utc_to_local(r["logged_at"]),
         "tag": r["tag"], "body": r["body"], "node_title": r["title"]}
        for r in rows]



@output_format
def cmd_logs(args, con):
    """List all log entries in a time range. Default: last N days only, to avoid full-history flooding."""
    from datetime import date, timedelta

    # presets: wl logs today / yesterday / week / recent
    preset = getattr(args, "preset", None)
    if preset == "today":
        args.date = _tu.today()
    elif preset == "yesterday":
        args.date = (_tu.today_date() - timedelta(days=1)).isoformat()
    elif preset == "week":
        # this Monday
        today = _tu.today_date()
        args.since = (today - timedelta(days=today.weekday())).isoformat()
    elif preset == "recent":
        args.days = 1
        args.brief = True  # explicit brief

    # several node ids, plus an optional body substring. The day-range filters below
    # use local_day_sql (an expression), so they stay explicit — a stored UTC instant
    # whose local morning is "today" must not be dropped by comparing the UTC date.
    raw_ids = getattr(args, "id", None)
    if not raw_ids:
        node_ids = []
    elif isinstance(raw_ids, int):
        node_ids = [raw_ids]
    else:
        node_ids = list(raw_ids)
    match = (getattr(args, "match", None) or "").strip()
    if getattr(args, "match", None) is not None and not match:
        die("--match cannot be empty")
    where, params = [], []
    if node_ids:
        where.append(f"log.node_id IN ({','.join('?' * len(node_ids))})")
        params.extend(node_ids)
    if args.date:
        try:
            args.date = _resolve_concrete_date(args.date)
        except ValueError:
            die(f"invalid --date '{args.date}' (use YYYY-MM-DD / today / yesterday)")
        where.append(f"{_tu.local_day_sql('logged_at')} = ?")
        params.append(args.date)
    # --week/--month/--quarter/--year resolve to a since/until range via the shared window helper
    # (else they'd be silently ignored); --since/--until pass through; otherwise fall back below.
    # A concrete --date is more specific than a period window, so it wins (don't AND a day-equality
    # clause with a range that excludes it — that yields an unsatisfiable "no logs" for a real day).
    since = args.since
    until = getattr(args, "until", None)
    if not args.date and _window_period(args)[0]:
        since, until = _resolve_window(args)
    # default time window: when no id/date/window/match given, only the last N days (default 7).
    # --match searches the whole history unless a window is given — a 7-day clip is what
    # sent people to SQL for a body they could not see in the recent list.
    if not node_ids and not args.date and not since and not match:
        since = (_tu.today_date() - timedelta(days=getattr(args, "days", 7) or 7)).isoformat()
    if since:
        where.append(f"{_tu.local_day_sql('logged_at')} >= ?")
        params.append(since)
    if until:
        where.append(f"{_tu.local_day_sql('logged_at')} <= ?")
        params.append(until)
    where.append(f"log.{_db.ALIVE}")
    where.append(f"node.{_db.ALIVE}")
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    from_sql = f"FROM log JOIN node ON log.node_id = node.id{where_sql}"

    if getattr(args, "compact", False):
        if args.by_task or args.group == "day":
            die("--compact cannot be combined with --by-task or --group day")
        default_limit = 10
        raw_offset = getattr(args, "offset", None)
        offset = 0 if raw_offset is None else raw_offset
        if offset < 0:
            die("--offset must be >= 0")
        tail = getattr(args, "tail", None)
        limit = getattr(args, "limit", None)
        no_body = getattr(args, "no_body", False)
        if tail is not None and tail < 0:
            die("--tail must be >= 0")
        if limit is not None and limit < 0:
            die("--limit must be >= 0")
        if tail is not None and (limit is not None or raw_offset is not None):
            die("--tail cannot be combined with --limit or --offset")

        nf = make_node_filter(con, args)
        has_complex_filter = bool(nf or match)
        need_body = (not no_body) or bool(match)
        select_cols = ("log.id, log.node_id, log.logged_at, log.tag, log.body, node.title"
                       if need_body else
                       "log.id, log.node_id, log.logged_at, log.tag, node.title")

        if not has_complex_filter:
            total = con.execute(f"SELECT COUNT(*) {from_sql}", params).fetchone()[0]
            if tail is not None:
                if tail == 0 or total == 0:
                    selected = []
                else:
                    selected = con.execute(
                        f"SELECT {select_cols} {from_sql} ORDER BY log.logged_at DESC, log.id DESC LIMIT ?",
                        [*params, tail],
                    ).fetchall()
                    selected.reverse()
                effective_offset = max(0, total - len(selected))
                next_offset = None
            else:
                effective_limit = default_limit if limit is None else (None if limit == 0 else limit)
                if total == 0 or offset >= total:
                    selected = []
                    next_offset = None
                elif effective_limit is not None:
                    selected = con.execute(
                        f"SELECT {select_cols} {from_sql} ORDER BY log.logged_at, log.id LIMIT ? OFFSET ?",
                        [*params, effective_limit, offset],
                    ).fetchall()
                    next_offset = (offset + len(selected)) if (offset + len(selected) < total) else None
                else:
                    selected = con.execute(
                        f"SELECT {select_cols} {from_sql} ORDER BY log.logged_at, log.id LIMIT -1 OFFSET ?",
                        [*params, offset],
                    ).fetchall()
                    next_offset = None
                effective_offset = offset
        else:
            rows = con.execute(f"SELECT {select_cols} {from_sql} ORDER BY log.logged_at, log.id", params).fetchall()
            if nf:
                rows = [r for r in rows if nf(r["node_id"])]
            if match:
                needle = match.casefold()
                rows = [r for r in rows if needle in (r["body"] or "").casefold()]
            total = len(rows)
            if tail is not None:
                selected = [] if tail == 0 else rows[-tail:]
                effective_offset = max(0, total - len(selected))
                next_offset = None
            else:
                effective_limit = default_limit if limit is None else (None if limit == 0 else limit)
                sliced = rows[offset:]
                if effective_limit is not None:
                    selected = sliced[:effective_limit]
                    next_offset = (offset + len(selected)) if (offset + len(selected) < total) else None
                else:
                    selected = sliced
                    next_offset = None
                effective_offset = offset

        compact_items = []
        for r in selected:
            item = {
                "id": r["id"],
                "node_id": r["node_id"],
                "logged_at": _tu.utc_to_local(r["logged_at"]),
                "tag": r["tag"],
                "title": r["title"],
                "full_cmd": f"wl log show L{r['id']}",
            }
            if not no_body:
                item["body"] = r["body"]
            compact_items.append(item)
        compact_payload = {
            "total": total,
            "shown": len(compact_items),
            "omitted": max(0, total - len(compact_items)),
            "offset": effective_offset,
            "next_offset": next_offset,
            "items": compact_items,
        }

        def _render_compact():
            out(_c(f"logs: {compact_payload['shown']}/{total} shown"
                   + (f" (next --offset {next_offset})" if next_offset is not None else ""), "meta"))
            for it in compact_items:
                line = _c(f"#L{it['id']}", "id") + " " + _c(it["logged_at"][:16], "meta") + " " + _c(f"#{it['node_id']}", "id") + " " + _c(it["title"])
                if not no_body and it.get("body"):
                    first = next((ln.strip() for ln in it["body"].splitlines() if ln.strip()), "")
                    line += " · " + _c(first[:80] + "…" if len(first) > 80 else first)
                out(line)

        return TextRenderable(compact_payload, _render_compact)

    grouped = getattr(args, "group", "none") == "day"
    cols = "log.id, log.node_id, log.logged_at, log.tag, log.body, node.title"
    if grouped:
        cols += ", node.status, node.priority"
    sql = f"SELECT {cols} {from_sql} ORDER BY log.logged_at, log.id"
    rows = con.execute(sql, params).fetchall()
    # shared --tag/--para/--status filter: drop logs whose node doesn't match
    nf = make_node_filter(con, args)
    if nf:
        rows = [r for r in rows if nf(r["node_id"])]
    if match:
        needle = match.casefold()
        rows = [r for r in rows if needle in (r["body"] or "").casefold()]

    json_data = _logs_json_data(rows)

    if not rows:
        # provide a useful hint explaining why empty
        captured_ids = list(node_ids)
        captured_date = args.date
        captured_since = since
        captured_until = getattr(args, "until", None)
        captured_match = match

        def _render_empty():
            missing = [i for i in captured_ids if not _node_exists(con, i)]
            if missing:
                out(_c(f"(node #{missing[0]} does not exist)", "meta"))
            elif captured_ids:
                listed = ", ".join(f"#{i}" for i in captured_ids)
                extra = f" matching {captured_match!r}" if captured_match else ""
                out(_c(f"(node {listed} has no logs in this window{extra})", "meta"))
            else:
                hint = []
                if captured_date:
                    hint.append(f"on {captured_date}")
                elif captured_since:
                    hint.append(f"since {captured_since}")
                    if captured_until:
                        hint.append(f"until {captured_until}")
                if captured_match:
                    hint.append(f"matching {captured_match!r}")
                out(_c(f"(no logs {' '.join(hint)})", "meta"))

        return TextRenderable(json_data, _render_empty)

    captured_rows = rows
    captured_args2 = args

    def _render():
        _render_logs(con, captured_args2, captured_rows)

    return TextRenderable(json_data, _render)
# --- completion generator (argparse -> fish/bash/zsh) ---
# loaded via ~/.config/<shell>/<config> | source pattern; does not write a persistent file

# action attribute name -> fish helper function (dynamic completion)





# --- bash backend ---

# bash does not show descriptions, only completes tokens. helper is a bash function that emits a token list.



# --- zsh backend ---

def _next_sched_fire(rules, start):
    """Earliest date in [start, start+365d] (366 days incl. today) that any recurrence fires, as YYYY-MM-DD,
    or None. Reuses `_sched_fires` — the same predicate `wl day` / `agenda` use — so the
    shown "next" is exactly when the task will reappear, not a re-derived guess."""
    from datetime import timedelta
    from .views import _sched_fires
    d = start
    for _ in range(366):
        ds = d.isoformat()
        if any(_sched_fires(None, r, ds) for r in rules):
            return ds
        d += timedelta(days=1)
    return None


def _show_detail(con, args, n):
    """`wl show` static detail block: header, status, ancestors, dates, body, tags, props (+ the
    nested relation sub-block), links, schedule, and direct children."""
    out(_c(f"#{n['id']}", "id") + " " + _c(f"[{node_type(con, n)}]", "type") + " " + _c(n["title"], "header"))
    if n["status"]:
        st = _c(n["status"], _STATUS_STYLE.get(n["status"], "todo"))
        pr = " " + (_pri_marker(n["priority"]))
        out("  " + _c("status:", "meta") + "   " + st + pr)
    pid = n["parent_id"]
    pid_s = _c(f"#{pid}", "id") if pid is not None else _c("-")
    out("  " + _c("parent_id:", "meta") + " " + pid_s)
    chain = _ancestors_chain(con, args.id)
    if len(chain) > 1:
        out("  " + _c("ancestors:", "meta") + " " + " / ".join(_c(f"#{p['id']}", "id") + " " + _c(p['title']) for p in chain[:-1]))
    for k in ("created_at", "scheduled_date", "deadline_date", "closed_at"):
        if n[k]:
            # *_at are UTC instants -> render local; *_date / scheduled / deadline are literal dates
            v = _tu.utc_to_local(n[k]) if k in ("created_at", "closed_at") else n[k]
            out("  " + _c(f"{k:9s}", "meta") + " " + _c(v))
    # a node's goal (any node — a day/week/month/year time node OR a project/task) gets the same
    # dashboard treatment as the wl day header: 🎯 marker + [done/total] + structured target nodes.
    # Single source `_emit_goal_block`; no-op when the node carries no goal.
    _emit_goal_block(con, n, _DAY_MARKERS["goal"])
    if n["body"]:
        # align continuation lines under the value (prefix "  body:     " = 12 cols)
        blines = n["body"].split("\n")
        out("  " + _c("body:", "meta") + "     " + _c(blines[0]))
        for bl in blines[1:]:
            out(" " * 12 + _c(bl))
    tags = _node_tags(con, args.id)
    if tags:
        out("  " + _c("tags:", "meta") + "     " + _c(f":{':'.join(tags)}:", "tag"))
    # props block. relation.* props ARE props but get their own richer display, nested
    # under `props:` as a `relation:` sub-block (the flat key=value rows show the rest).
    props = [r for r in _db.query(con, "prop", cols="key, value", node_id=args.id)
             if r["key"] not in _RELATION_KEY_LABEL]
    rel_lines = render._relations_lines(con, relation_view(con, args.id),
                                        backrels=_backrels(con, args.id), indent=4,
                                        ready_view=node_ready_view(con, args.id))
    if props or rel_lines:
        out("  " + _c("props:", "meta"))
        for r in props:
            # prop key (the attribute name) renders grey like every other field label; value default
            out("    " + _c(f"{r['key']:12s} =", "meta") + " " + _c(r["value"]))
        for ln in rel_lines:   # nested relation: sub-block (split/related + =backrels)
            out(ln)
    links = [r.vault_doc for r in Link.query(con, node_id=args.id)]
    if links:
        out("  " + _c("links:", "meta") + "    " + _c(", ".join(f"[[{d}]]" for d in links)))
    # schedule (sched table): one-off dates + recurring rules. First-hand info for debugging
    # recurring tasks (e.g. why a task shows on multiple days); previously only visible via raw SQL.
    sched_rows = _db.query(con, "sched", cols="on_date, recurrence", node_id=args.id, order="on_date NULLS LAST, recurrence")
    if sched_rows:
        # dedup at display (order-preserving): pre-idempotency-fix data can hold duplicate
        # (node_id, on_date) / (node_id, recurrence) rows; show each once, don't mutate the source.
        from .views import _format_recurrence, _split_until
        dates = list(dict.fromkeys(r["on_date"] for r in sched_rows if r["on_date"]))
        # dedup by BASE rule: a live `weekly:Wed` and its stopped twin `weekly:Wed;until=...` are
        # the same recurrence — collapse to one segment (keep the first, which sorts live-before-stopped).
        rules, _seen = [], set()
        for r in sched_rows:
            if not r["recurrence"]:
                continue
            base = _split_until(r["recurrence"])[0]
            if base not in _seen:
                _seen.add(base)
                rules.append(r["recurrence"])
        parts = []
        if rules:
            seg = "recur " + ", ".join(_format_recurrence(r) for r in rules)
            nxt = _next_sched_fire(rules, _tu.today_date())   # when the rule next fires (until-aware)
            if nxt:
                from datetime import date as _date
                seg += f" (next {nxt} {_date.fromisoformat(nxt).strftime('%a')})"
            parts.append(seg)
        if dates:
            parts.append("on " + ", ".join(dates))
        out("  " + _c("schedule:", "meta") + " " + _c("; ".join(parts), "planned"))
    # last check-in — only a still-ACTIVE recurring item / habit gets this line (check-in is a
    # recurring concept; a one-off task closed with `tick --done` also has a checkin metric, and a
    # recurrence stopped in the past is retired — neither should show it). Computed read-time from
    # checkin metrics, never a cached prop, so `wl unlog` of the last check-in leaves no stale date.
    from .views import _recurrence_is_active
    _today = _tu.today()
    if any(r["recurrence"] and _recurrence_is_active(r["recurrence"], _today) for r in sched_rows) or node_type(con, n) == "habit":
        last_ci = _last_checkin(con, args.id)
        out("  " + _c("last check-in:", "meta") + " " + _c(last_ci or "never", "planned"))
    # children (direct only) — minus any already shown above as goal targets (the goal block lists
    # those in priority order with their status; don't render a child node twice)
    target_ids = {r["id"] for r in _goal_target_rows(con, args.id)}
    children = [c for c in Node.query(con, parent_id=args.id, order="priority NULLS LAST, id")
                if c["id"] not in target_ids]
    if children:
        out("  " + _c(f"children ({len(children)}):", "meta"))
        for c in children:
            out(_node_line(con, c, indent="    "))


def _show_timeline(con, args, n):
    """`wl show` timeline/changes: created / scheduled / closed / each log (with folded metrics) /
    clock intervals, merged by time and tail-elided (--no-timeline skips, --all-timelines full)."""
    # timeline / changes: created / scheduled / closed / each log (including CLOCK events), merged by time
    # brief / --no-timeline -> skip entire section; --timeline-tail N -> only the latest N
    brief = _is_brief(args, "no_timeline")
    if brief:
        return
    logs = _db.query(con, "log", cols="id, logged_at, body, tag", node_id=args.id, order="id")
    # event tuple: (ts, label, extra, log_id, metrics) — log_id only for log events, meta events None;
    # metrics folded under their log line
    def _mline(m):
        return f"[{m['tag']}] {_fmt_value(m['value_num'], m['value_text'], m['unit'])}".rstrip()

    events = []
    if n["created_at"]:
        events.append((n["created_at"], "● created", "", None, ()))
    if n["scheduled_date"]:
        events.append((n["scheduled_date"], "◷ scheduled", "", None, ()))
    if n["closed_at"]:
        events.append((n["closed_at"], f"✓ {n['status'] or 'closed'}", "", None, ()))
    for r in logs:
        mrows = tuple(_db.query(con, "metric", cols="tag, value_num, value_text, unit", log_id=r["id"], order="id"))
        # an empty type='metric' carrier log shows its datapoints directly (no blank ✎ log line)
        if r["tag"] == "metric" and not (r["body"] or "").strip() and mrows:
            events.append((r["logged_at"], "📊 metric", _mline(mrows[0]), None, mrows[1:]))
        else:
            # timeline log row: "    YYYY-MM-DD HH:MM:SS  #L<id>  ✎ <label>  <body>". The label
            # shows the log's tag when it has one (goal/summary reserved-tag logs, or any custom
            # tag) so a tagged log is distinguishable, not rendered the same as a plain note; an
            # untagged log is just "✎ log". Budget body against the *actual* prefix width.
            label = f"✎ {r['tag']}" if r["tag"] else "✎ log"
            prefix = f"    {_tu.utc_to_local(r['logged_at'])}  #L{r['id']}  {label}  "
            head = _truncate_log_body(r["body"], indent_cols=_display_width(prefix), full=_log_full(args))
            events.append((r["logged_at"], label, head, r["id"], mrows))
    # structured clock intervals (start→end, from the clock table)
    for c in Clock.query(con, node_id=args.id, order="id"):
        if c.end_at:
            extra = f"{_tu.utc_to_local(c.start_at)[11:16]}→{_tu.utc_to_local(c.end_at)[11:16]} ({(c.elapsed_sec or 0) // 60}min)"
        else:
            extra = f"{_tu.utc_to_local(c.start_at)[11:16]}→… (running)"
        events.append((c.start_at, "⏱ clock", extra, None, ()))
    if events:
        events.sort(key=lambda e: e[0])
        # tail: --no-timeline/brief=0 / --all-timelines=None full expansion / --timeline-tail N / default 5
        # default 5 (slightly more than wl day, since wl show is a detail command, but still elides middle)
        tail = _resolve_log_tail(args, brief=False, default_tail=5)
        shown = events if tail is None else (events[-tail:] if tail else [])
        title = f"timeline / changes ({len(events)})"
        if tail is not None and len(events) > tail:
            title += f", showing last {tail}"
        out("  " + _c(title + ":", "meta"))
        if tail is not None and len(events) > tail:
            out("    " + _c(f"… ({len(events) - tail} earlier elided; use --all-timelines for full)", "meta"))
        # log.id used for operations (wl unlog #L<id>); meta events have no id, just a placeholder for alignment
        # prefix #L<id> mirrors node #123 with '#'; 'L' distinguishes (letter prefix = log, plain digits = node)
        for ts, label, extra, lid, metrics in shown:
            lid_str = _c(f"#L{lid}", "id") if lid is not None else _c("     ", "meta")
            # a multi-line body (only in --log-format full; the truncated default is one line) hangs
            # its continuation lines under the body column instead of spilling to column 0
            if extra and "\n" in extra:
                pre_w = _display_width(f"    {_tu.utc_to_local(ts)}  {'#L' + str(lid) if lid is not None else '     '}  {label}  ")
                extra = extra.replace("\n", "\n" + " " * pre_w)
            # instants (created/closed/log/clock, len-19) render local; literal dates (scheduled) pass through
            out("    " + _c(_tu.utc_to_local(ts), "meta") + "  " + lid_str + "  " + _c(label) + (f"  {_c(extra)}" if extra else ""))
            # fold a log's metrics beneath it (over-count elision keeps it tidy)
            for line in metric_rows(metrics, "           "):
                out(line)


def _show_one(args, con):
    n = Node.get(con, args.id)
    if not n:
        die(f"node #{args.id} not found")
    _show_detail(con, args, n)
    _show_timeline(con, args, n)

_LS_SORT_SQL = {
    "pri": "priority NULLS LAST, id",
    "created": "created_at DESC, id DESC",     # like shell ls -t (newest first)
    "closed": "closed_at DESC NULLS LAST, id DESC",
    "scheduled": "scheduled_date DESC NULLS LAST, id DESC",
    "title": "title COLLATE NOCASE, id",
    "id": "id",
    # updated goes through a subquery, not here
}

