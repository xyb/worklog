"""worklog commands: state group."""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

from .. import render
from .. import timeutil as _tu
from .output import output_format, TextRenderable, text_renderer
from .. import db_table as _db
from .. import node_types as _nt
from ..models import Clock, Link, Log, Metric, Node, Prop, Sched, Tag
from .dtos import (
    ClockEditResult, ClockRmResult, LogShowResult, LogWriteResult, NodeEditResult,
    NodeReparentResult, NodeRmResult, PropRmResult, RelogResult, RetagResult,
    SetLogResult, SetResult, SpentResult, TickResult, UnlogResult,
)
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
    _sched_anchor,
    _sched_display,
    _sched_level,
    _sched_sort_key,
    _status_marker,
    _term_width,
    _truncate_log_body,
    _validate_deadline,
    _validate_log_body,
    _validate_priority,
    _validate_status,
    _validate_title,
    _display_width,
    _parse_duration_mins,
    _resolve_log_at,
    GENERIC_TAGS,
    TERMINAL_STATUSES,
)
from ..queries import (
    _check_ids_exist,
    _has_tag,
    _insert_log,
    _node_clock_min,
    _node_exists,
    _require_node,
    _node_tags,
    _status_filter_sql,
    _upsert_prop,
    _insert_clock_span,
    _norm_log_tag,
    node_type,
    node_type_from_props,
    sync_time_node_dates,
    _strip_wikilink,
    _upsert_link,
    _delete_link,
    _set_typed_log,
    _RESERVED_LOG_TAGS,
    _reserved_prop_hint,
    _RELATION_TYPES,
    _immediate_txn,
)
from ..graph import (
    _collect_descendants,
    soft_delete_log,
    soft_delete_node,
    relation_view,
    _backrels,
    _apply_relation,
    RelationCycleError,
    _block_graph,
    _reachable,
    _status_map,
    node_is_ready,
    node_waiting_on,
)
from ..node import create_node
from .. import node_types as _nt
from .agent_runtime import (
    AGENT_HOOK_CHOICES,
    AGENT_RUNTIMES,
    runtime_by_name as _agent_runtime,
    resolve_runtime_name as _resolve_runtime_name,
    resolve_session_id as _resolve_session_id,
    session_env_hints as _session_env_hints,
)
from .metric import attach_metric_specs, checkin_metric, _CARRIER_TYPE
from ..render import (
    _PRI_STYLE,
    _STATUS_STYLE,
    _RICH_AVAIL,
    _resolve_theme,
    THEMES,
    _c,
    die,
    dispatch_group,
    _hl,
    _pri_marker,
    _node_line,
    _print_truncation_hint,
    _snippet,
    out,
)
from ..xdg import _resolve_db_path, _resolve_aliases_path, _xdg_data_home, _xdg_config_home, _xdg_state_home

# Lazy access to cli module (for DB wrappers + module state).
# Used at function call time (not at import) to avoid the cli ↔ commands
# import cycle.
from .. import cli as _cli  # noqa: E402


def _norm_title(s):
    """Normalize a title for fuzzy comparison: lowercase, drop spaces/punctuation."""
    import re as _re
    return _re.sub(r"[\s\W_]+", "", (s or "").lower())

def _find_similar_open(con, title, node_type):
    """Open (non-terminal) task/project nodes whose title looks like a duplicate of
    `title`: identical after normalization, or one normalized title contains the other
    (with the shorter ≥4 chars, to avoid trivial substring noise). Best-effort, used
    only to warn before creating a possible duplicate."""
    if node_type not in ("task", "project"):
        return []
    nt = _norm_title(title)
    if not nt:
        return []
    terminal_ph = ", ".join("?" * len(TERMINAL_STATUSES))
    rows = [
        Node.from_row(r) for r in con.execute(
            # derived type IN ('task','project'): an explicit type.para=task/project,
            # OR a bare node (no type.* classification at all → a plain task).
            "SELECT * FROM node n WHERE "
            "(EXISTS(SELECT 1 FROM prop WHERE node_id=n.id AND key='type.para' "
            f"        AND value IN ('task','project') AND {_db.ALIVE}) "
            f" OR NOT EXISTS(SELECT 1 FROM prop WHERE node_id=n.id AND key LIKE 'type.%' AND {_db.ALIVE})) "
            # project status is NULL (DESIGN §40); NULL NOT IN (...) is NULL, not TRUE, so
            # guard explicitly or projects would never match.
            f"AND (n.status IS NULL OR n.status NOT IN ({terminal_ph})) AND n.{_db.ALIVE} ORDER BY id",
            tuple(TERMINAL_STATUSES),
        )
    ]
    hits = []
    for r in rows:
        rn = _norm_title(r["title"])
        if not rn:
            continue
        if rn == nt:
            hits.append(r)
        elif len(min(rn, nt, key=len)) >= 4 and (rn in nt or nt in rn):
            hits.append(r)
    return hits

def _add_sched(con, node_id, args):
    """`wl add --sched`: schedule the new node for a day (writes the sched table directly).
    Returns the ` @<date>` echo hint, or '' when no --sched."""
    if not getattr(args, "sched", None):
        return ""
    try:
        d = _resolve_concrete_date(args.sched)
    except ValueError:
        die(f"invalid --sched date '{args.sched}' (use YYYY-MM-DD / today / tomorrow / day-after-tomorrow / yesterday)")
    Sched.insert(con, {"node_id": node_id, "on_date": d, "created_at": _tu.utc_now()})
    return " " + _c(f"@{d}", "planned")


def _add_link(con, node_id, args):
    """`wl add --link`: attach a vault doc. Returns the ` → [[doc]]` hint, or '' when no/empty --link."""
    if not getattr(args, "link", None):
        return ""
    link_doc = _strip_wikilink(args.link)
    if not link_doc:
        return ""
    _upsert_link(con, node_id, link_doc)
    return " → " + _c(f"[[{link_doc}]]", "meta")


def _add_relations(con, node_id, args):
    """`wl add --relation` (repeatable): write task↔task relation(s) — SINGLE-WRITE, only
    on the newly created node — at creation. Returns the ` + N relation(s)` hint, or ''
    when none. A `block` spec that would close a dependency cycle dies with a clear
    message (same check as `wl relation`, see `graph._apply_relation`)."""
    rel_specs = getattr(args, "relation", None)
    if not rel_specs:
        return ""
    rel_n = 0
    for spec in rel_specs:
        rtype, ids = _parse_relation_spec(spec)
        _check_ids_exist(con, ids)
        try:
            rel_n += len(_apply_relation(con, node_id, rtype, ids))
        except RelationCycleError as e:
            die(str(e))
    return f" + {rel_n} relation(s)" if rel_n else ""


def _add_log_and_metrics(con, node_id, args, at_ts):
    """`wl add --log` / `--metric`: insert the log (sharing the resolved --at instant), then attach
    datapoint(s) onto that carrier — or a dedicated `metric` carrier log when there's no --log, so
    every datapoint still hangs off a log. Returns (log_hint, metric_hint, created_log_id)."""
    log_hint = ""
    created_log_id = None
    log_body = getattr(args, "log", None)
    if log_body and log_body.strip():
        if at_ts:
            # at_ts is already a UTC instant — insert directly (don't round-trip through
            # _insert_log's dict path, which would re-apply local→UTC)
            created_log_id = Log.insert(con, {"node_id": node_id, "logged_at": at_ts, "body": log_body.strip()})
        else:
            created_log_id = _insert_log(con, node_id, log_body.strip())
        log_hint = f" + log #L{created_log_id}" if getattr(args, "receipt", False) else " + log"
    metric_hint = ""
    specs = getattr(args, "metric", None)
    if specs:
        if created_log_id is not None:
            mlog_id = created_log_id
        else:
            mlog_id = Log.insert(con, {
                "node_id": node_id, "logged_at": at_ts or _tu.utc_now(),
                "body": "", "tag": _CARRIER_TYPE,
            })
        nm = attach_metric_specs(con, mlog_id, node_id, specs, at=at_ts or None)
        metric_hint = f" + {nm} metric(s)"
    return log_hint, metric_hint, created_log_id


@output_format
def cmd_add(args, con):
    try:
        args.title = _validate_title(args.title)
    except ValueError as e:
        die(str(e))
    # The node's classification is the type.* props written below. `para` is just a local token
    # for the duplicate-check + the echo line: --para names a PARA role; otherwise a bare add is a
    # loose `task` (any other classification comes via --prop and is derived afterwards from the
    # props actually written).
    para = getattr(args, "para", None)
    if args.sched and args.scheduled:
        die("--sched (precise, writes sched table) and --scheduled (rough hint, writes node.scheduled_date) are mutually exclusive; use --sched day-to-day")
    tags = [t.strip() for t in (args.tag or "").split(",") if t.strip()]
    props = {}
    if args.proj:
        props["project"] = args.proj
    # gather --prop K=V now (before the status default) so the node's classification is known up front
    prop_warnings = []
    for spec in (getattr(args, "prop", None) or []):
        key, _, val = spec.partition("=")
        key = key.strip()
        val = val.strip()
        if key:
            if key in props and props[key] != val:
                # don't silently drop a conflicting earlier value (e.g. --proj X + --prop project=Y)
                prop_warnings.append(_c(f"⚠ {key}={val} overrides earlier {key}={props[key]}", "later"))
            props[key] = val
    if args.deadline:
        try:
            deadline = _validate_deadline(args.deadline)
        except ValueError as e:
            die(str(e))
    else:
        deadline = None

    # Derive the node's classification ONCE from para + the type.* props just gathered, and reuse
    # it for both the TODO-status default and the duplicate probe — so `wl add 2026-06-20 --prop
    # type.date=day` is a date node (not a TODO task) AND isn't dup-checked as a task.
    _eff = dict(props)
    if para:
        _eff[_nt.K_PARA] = para
    derived_type = node_type_from_props(_eff)
    # Default a work item (task / habit) to TODO — but NOT a time node / meetlog / area / project.
    try:
        status = _validate_status(args.status)
        priority = _validate_priority(args.priority)
        if getattr(args, "log", None) is not None:
            _validate_log_body(args.log)
    except ValueError as e:
        die(str(e))
    if not status and derived_type in ("task", "habit"):
        status = "TODO"
    # Duplicate check (warn only, never block): a related open task/project may already exist,
    # pinned at @month/@someday and easy to miss. Probe with the DERIVED type so a date/meetlog
    # add isn't searched as a task. Run before insert so the new node can't match itself.
    similar = _find_similar_open(con, args.title, derived_type)
    # --done overrides status directly (one-shot retrospective entry)
    if getattr(args, "done", False):
        status = "DONE"

    # --at affects --log timestamp + (if --done) closed_at
    at_ts = None
    if getattr(args, "at", None):
        try:
            at_ts = _resolve_at_ts(args.at)
        except ValueError as e:
            die(f"{e}")
    closed_at = None
    if status == "DONE":
        closed_at = at_ts if at_ts else "__NOW__"  # placeholder, SQL below decides

    try:
        scheduled = _norm_sched(args.scheduled)
    except ValueError as e:
        die(f"{e}")

    # created_at is always stamped (UTC); closed_at only when --done (now) or --done --at (a
    # resolved instant). One `now` read shared by both so a created-and-done task has
    # created_at == closed_at.
    now = _tu.utc_now()
    # The ONE create path: node.create_node is the only INSERT INTO node. Classification is
    # --para (type.para) + props (type.*), validated there.
    try:
        node_id = create_node(
            con, title=args.title, parent_id=args.parent, status=status,
            priority=priority, scheduled_date=scheduled, deadline_date=deadline,
            body=args.body, created_at=now,
            closed_at=(now if closed_at == "__NOW__" else (closed_at or None)),
            para=para, props=props)
    except ValueError as e:
        die(f"{e}")
    for t in tags:
        Tag.upsert(con, {"node_id": node_id, "tag": t})
    # creation-time side effects, each returning its echo hint (order fixed by the output line below)
    sched_hint = _add_sched(con, node_id, args)
    link_hint = _add_link(con, node_id, args)
    rel_hint = _add_relations(con, node_id, args)
    log_hint, metric_hint, created_log_id = _add_log_and_metrics(con, node_id, args, at_ts)

    con.commit()
    from .query import _node_summary_view
    result = _node_summary_view(con, Node.get(con, node_id))
    if getattr(args, "receipt", False):
        from dataclasses import asdict
        result = {**asdict(result), "log_id": created_log_id}
    st = (" " + _c(f"[{status}]", _STATUS_STYLE.get(status, "todo"))) if status else ""
    # echo the node's DERIVED type (post --prop) so a `--prop type.habit` add reports "habit", not "task"
    echo_type = node_type(con, node_id)

    # nudge (with a copy-paste fix on its own line) when a custom type.* facet was created empty
    for _k, _v in props.items():
        _h = _nt.existence_empty_hint(node_id, _k, _v)
        if _h:
            print(f"  tip: {_h[0]}", file=sys.stderr)
            print(f"  {_h[1]}", file=sys.stderr)

    def _render():
        for w in prop_warnings:
            out(w)
        out(_c("✓", "done") + " " + _c(f"#{node_id}", "id") + " " + _c(f"{echo_type} '{args.title}'")
            + st + sched_hint + link_hint + rel_hint + log_hint + metric_hint
            + _c(f"  @{_tu.local_now()[:16]}", "meta"))   # stamp "now" so the caller (esp. an AI) sees the real current time
        if similar:
            out(_c(f"⚠ {len(similar)} similar open {echo_type}(s) already exist — reuse instead of duplicating?", "later"))
            for r in similar[:5]:
                out("  " + _node_line(con, r, sched=True))
            out(_c("  if it's the same thing: wl sched <id> <day> to reschedule, or wl link / wl log it", "meta"))

    return TextRenderable(result, _render)


@text_renderer("log")
def _render_log(result):
    progress = " (status: TODO → DOING)" if result.status_changed else ""
    metrics = f" + {result.metrics_added} metric(s)" if result.metrics_added else ""
    at = _tu.utc_to_local(result.logged_at)[11:16]
    out(f"✓ log added to #{result.node_id}{progress}{metrics}  @{at}")
    if result.time_defaulted:
        out(_c(f"  ↳ --date had no --time, so the time was set to now ({at}); add --time HH:MM to set a specific time", "meta"))


@output_format
def cmd_log(args, con):
    _require_node(con, args.id)
    if not args.body or not args.body.strip():
        die("log body cannot be empty")
    args.body = args.body.strip()
    date = getattr(args, "date", None)
    time_ = getattr(args, "time", None)
    if date or time_:
        entry = {"date": date, "time": time_, "body": args.body}
    else:
        entry = args.body
    try:
        log_id = _insert_log(con, args.id, entry)
    except ValueError as e:
        die(f"invalid date: {e}")
    # auto TODO -> DOING (when no --date, "I logged something" implies "I'm working on it")
    # backfilling history (--date) does not change status; --keep-status explicitly disables
    status_changed = False
    if not getattr(args, "keep_status", False) and not date:
        row = Node.get(con, args.id)
        if row and row.status == "TODO":
            Node.update(con, args.id, {"status": "DOING"})
            status_changed = True
    # --metric: attach structured datapoint(s) to this log (inherit its timestamp)
    metrics_added = 0
    specs = getattr(args, "metric", None)
    if specs:
        log_at = Log.get(con, log_id).logged_at
        metrics_added = attach_metric_specs(con, log_id, args.id, specs, at=log_at)
    con.commit()
    row = Log.get(con, log_id)
    return TextRenderable(
        LogWriteResult(id=log_id, node_id=args.id, body=row.body, logged_at=row.logged_at,
                       status_changed=status_changed, metrics_added=metrics_added,
                       time_defaulted=bool(date and not time_)),
        cmd_name="log",
    )


@output_format
def cmd_done(args, con):
    from .views import _recurrence_is_active, _format_recurrence
    ids = _ids_list(args)
    today = _tu.today()
    # only warn for a still-ACTIVE recurrence — one stopped in the past no longer fires, so the
    # "use wl tick for today's occurrence" advice would be misleading. Display via _format_recurrence
    # so the internal ;until= suffix never leaks.
    recurring = []
    for nid in ids:
        active = [r.recurrence for r in Sched.query(con, node_id=nid) if r.recurrence and _recurrence_is_active(r.recurrence, today)]
        if active:
            recurring.append((nid, ", ".join(_format_recurrence(r) for r in active)))
    inner = _bulk_status_change(con, args, "DONE", close=True)

    def _render():
        for nid, rules_disp in recurring:
            out(_c(
                f"! #{nid} is recurring ({rules_disp}): `wl done` retires the whole task "
                f"(shows done on all scheduled days). For just today's occurrence use `wl tick {nid}`.",
                "planned"))
        inner.render()

    return TextRenderable(inner.data, _render)

@output_format
def cmd_defer(args, con):
    ids = _ids_list(args)
    _check_ids_exist(con, ids)
    try:
        when = _norm_sched(args.date)
    except ValueError as e:
        die(f"{e}")
    for nid in ids:
        Node.update(con, nid, {"status": "LATER", "scheduled_date": when})
    con.commit()
    from .query import _node_summary_view
    result = [_node_summary_view(con, n) for n in Node.gets(con, ids) if n]
    _ids, _when = ids, when

    def _render():
        for nid in _ids:
            out(_c("✓", "done") + " " + _c(f"#{nid}", "id") + " → LATER, scheduled " + _c(_sched_display(_when), "planned"))

    return TextRenderable(result, _render)


@output_format
def cmd_start(args, con):
    ids = _ids_list(args)
    _check_ids_exist(con, ids)
    # --at: backfill past start time. None -> NOW
    try:
        ts = _resolve_at_ts(getattr(args, "at", None))
    except ValueError as e:
        die(f"{e}")
    note = f" @{_tu.utc_to_local(ts)[11:16]}" if getattr(args, "at", None) else ""
    skipped = []
    started = []
    for nid in ids:
        # don't open a second interval on a node that's already running (would leave
        # a stale open clock + duplicate wl active rows); stop the current one first.
        if Clock.exists(con, node_id=nid, end_at=None):
            skipped.append(nid)
            continue
        Node.update(con, nid, {"status": "DOING"})
        Clock.insert(con, {"node_id": nid, "start_at": ts})
        started.append(nid)
    con.commit()
    from .query import _node_summary_view
    result = [_node_summary_view(con, n) for n in Node.gets(con, started) if n]
    _skipped, _started, _note = skipped, started, note

    def _render():
        for nid in _skipped:
            out(_c(f"⚠ #{nid} already has a running clock — wl stop it first (skipped)", "later"))
        for nid in _started:
            out(f"✓ #{nid} → DOING, clocked in{_note}")

    return TextRenderable(result, _render)


@output_format
def cmd_stop(args, con):
    ids = _ids_list(args)
    _check_ids_exist(con, ids)
    # --at: backfill past stop time (must be later than the open clock's start)
    try:
        stop_ts = _resolve_at_ts(getattr(args, "at", None))
    except ValueError as e:
        die(f"{e}")
    stop_lines = []
    for nid in ids:
        row = Clock.query_one(con, node_id=nid, end_at=None, order="id DESC")
        if not row:
            die(f"no open clock for #{nid}")
        if _tu.parse_ts(stop_ts) < _tu.parse_ts(row.start_at):
            die(f"--at {stop_ts} is earlier than the clock start {row.start_at} (#{nid})")
        secs = max(60, _tu.elapsed_sec(row.start_at, stop_ts))    # floor at 1 min
        Clock.update(con, row.id, {"end_at": stop_ts, "elapsed_sec": secs})
        stop_lines.append((nid, secs))
    con.commit()
    from .query import _node_summary_view
    result = [_node_summary_view(con, n) for n in Node.gets(con, ids) if n]
    _stop_lines = stop_lines

    def _render():
        for nid, secs in _stop_lines:
            out(f"✓ #{nid} stopped, elapsed {secs // 60} min")

    return TextRenderable(result, _render)


# ponytail: a forgotten `wl start` would otherwise time forever (open clock, end_at NULL, its
# time silently excluded from every day total). 12h is a sane "no single sitting runs this long"
# backstop / warn threshold; tune here if real sessions ever exceed it.
_STALE_CLOCK_HOURS = 12
# below the auto-cap: an open clock this old is probably forgotten — warn (don't mutate) so you
# can set the real end. ponytail: tune if you routinely run single sittings past this.
_WARN_CLOCK_HOURS = 6


def _capped_clock_warning(nid):
    """Single source for the 'auto-closed a forgotten clock' warning, shared by `wl active` and
    `wl day` so both report the same threshold + wording (and track `_STALE_CLOCK_HOURS`)."""
    return (f"⚠ #{nid} ran >{_STALE_CLOCK_HOURS}h — auto-closed a forgotten clock (capped at "
            f"{_STALE_CLOCK_HOURS}h). Fix the real end with wl stop {nid} --at \"HH:MM\" after "
            f"reopening, or edit the clock.")


def _autocap_stale_clocks(con, max_hours=_STALE_CLOCK_HOURS):
    """Backstop for forgotten clocks: close any open clock running longer than max_hours, capping
    its recorded duration at max_hours (end = start + max_hours) rather than losing the whole
    session. Returns [node_id, ...] capped. Called opportunistically by wl active / wl day —
    the natural moments you'd notice timing. No commit; caller commits."""
    capped = []
    for row in con.execute(f"SELECT id, node_id, start_at FROM clock WHERE end_at IS NULL AND {_db.ALIVE}").fetchall():
        if (_tu.elapsed_sec(row["start_at"]) or 0) > max_hours * 3600:
            end = _tu.shift_ts(row["start_at"], minutes=max_hours * 60)
            Clock.update(con, row["id"], {"end_at": end, "elapsed_sec": max_hours * 3600})
            capped.append(row["node_id"])
    return capped


def _close_open_clocks(con, ids, at=None):
    """Close any open clock (end_at IS NULL) on these nodes. Single source reused by
    wait/done/cancel/tick --done so a terminal/suspend status never leaves a clock timing.
    `at`: UTC ts for the stop time (defaults to now). Returns the count closed."""
    now_s = _tu.utc_now()
    closed = 0
    for nid in ids:
        row = Clock.query_one(con, node_id=nid, end_at=None, order="id DESC")
        if not row:
            continue
        # a backdated close (`wl done/cancel --at`) earlier than the running clock's start is
        # contradictory — you can't finish before you started timing. Reject it (same guard as
        # `wl stop --at`) rather than invent an end time; otherwise close at `at` (valid backdate)
        # or now. Compare as datetimes so a format variant can't skew a string compare.
        if at and _tu.parse_ts(at) < _tu.parse_ts(row.start_at):
            die(f"--at {at} is earlier than #{nid}'s running clock start ({row.start_at}); "
                f"use a time at/after it, or `wl stop {nid}` first")
        end_s = at or now_s
        secs = max(60, _tu.elapsed_sec(row.start_at, end_s))
        Clock.update(con, row.id, {"end_at": end_s, "elapsed_sec": secs})
        closed += 1
    return closed


@text_renderer("spent")
def _render_spent(result):
    out(f"✓ #{result.node_id} spent {result.mins}min ({_tu.utc_to_local(result.start_at)[11:16]} → {_tu.utc_to_local(result.end_at)[11:16]})")


@output_format
def cmd_spent(args, con):
    """Record a past time spent without opening a live CLOCK pair (retrospective entries).
    wl spent <id> 45            45 minutes (default: start = NOW - 45m, end = NOW)
    wl spent <id> 45 --at 14:30  specify end time (start = at - 45m, end = at)
    wl spent <id> 1h30m          supports 1h / 30m / 1h30m
    """
    nid = args.id
    _require_node(con, nid)
    try:
        mins = _parse_duration_mins(args.duration)
    except ValueError as e:
        die(str(e))
    try:
        end_ts = _resolve_at_ts(getattr(args, "at", None))
    except ValueError as e:
        die(f"{e}")
    cid = _insert_clock_span(con, nid, mins, end_ts)
    con.commit()
    r = Clock.get(con, cid)
    return TextRenderable(
        SpentResult(id=r.id, node_id=r.node_id,
                    start_at=r.start_at, end_at=r.end_at, elapsed_sec=r.elapsed_sec,
                    mins=mins),
        cmd_name="spent",
    )


@output_format
def cmd_link(args, con):
    doc = _strip_wikilink(args.vault_doc)
    if not doc:
        die("vault_doc cannot be empty")
    ids = _ids_list(args)
    _check_ids_exist(con, ids)
    for nid in ids:
        _upsert_link(con, nid, doc)
    con.commit()
    result = []
    for nid in ids:
        links = [r.vault_doc for r in Link.query(con, node_id=nid, order="vault_doc")]
        result.append({"node_id": nid, "links": links})
    payload = result if len(result) > 1 else result[0]
    _ids, _doc = ids, doc

    def _render():
        for nid in _ids:
            out(_c("✓", "done") + " " + _c(f"#{nid}", "id") + " " + _c(f"linked → [[{_doc}]]"))

    return TextRenderable(payload, _render)

@output_format
def cmd_unlink(args, con):
    """Remove a single vault-doc link from a node. Symmetric with wl link;
    previously a mistaken link could only be cleared wholesale via `wl set links ''`."""
    doc = _strip_wikilink(args.vault_doc)
    if not doc:
        die("vault_doc cannot be empty")
    ids = _ids_list(args)
    _check_ids_exist(con, ids)
    unlink_results = []
    for nid in ids:
        _, n = _delete_link(con, nid, doc)
        unlink_results.append((nid, bool(n)))
    con.commit()
    all_links = []
    for nid in ids:
        all_links.extend(r.vault_doc for r in Link.query(con, node_id=nid, order="vault_doc"))
    _unlink_results, _doc = unlink_results, doc

    def _render():
        for nid, found in _unlink_results:
            if found:
                out(_c("✓", "done") + " " + _c(f"#{nid}", "id") + " " + _c(f"unlinked [[{_doc}]]"))
            else:
                out(_c(f"#{nid} had no link to [[{_doc}]]", "meta"))

    return TextRenderable(all_links, _render)

def _print_relations(con, nid):
    """Render a node's resolved relations block (own + derived reverse). Shared by
    `wl relation <id>` (list mode) and `wl show`; one node per line, width-aware
    (see render._relations_lines)."""
    lines = render._relations_lines(con, relation_view(con, nid), backrels=_backrels(con, nid))
    if not lines:
        out(_c(f"#{nid} has no relations", "meta"))
        return
    for ln in lines:
        out(ln)


def _norm_relation_type(rtype):
    """Normalize a relation type token (`SPLIT` / `Related` → `split` / `related`),
    exiting with a clear message on an unknown type. Single source for cmd_relation_set +
    the `wl add --relation` spec parser."""
    rt = (rtype or "").strip().lower().replace("_", "-")
    if rt not in _RELATION_TYPES:
        die(f"unknown relation type '{rtype}' — use one of: " + ", ".join(_RELATION_TYPES))
    return rt


def _parse_relation_spec(spec):
    """Parse a `wl add --relation` spec string '<type> <id> [<id>…]' → (rtype, [ids]).
    e.g. 'split 42' or 'related 42 43'."""
    parts = (spec or "").split()
    if len(parts) < 2:
        die(f"--relation '{spec}': need '<type> <id>' (e.g. 'split 42' / 'related 42 43')")
    rtype = _norm_relation_type(parts[0])
    ids = []
    for tok in parts[1:]:
        try:
            ids.append(int(tok.lstrip("#")))
        except ValueError:
            die(f"--relation '{spec}': '{tok}' is not a node id")
    return rtype, ids


def cmd_relation(args, con):
    """Dispatch `wl relation <set|ready|deps|unclaimed|claim|unclaim>` (the metric-style
    entity group). `set` is the default verb — the legacy CRUD/list form
    (`wl relation <id> …` == `wl relation set <id> …`) keeps working unchanged; the other
    four are the query (`ready`/`deps`/`unclaimed`) and claim (`claim`/`unclaim`)
    subcommands added alongside it."""
    return dispatch_group(args, con, "relation_sub", {
        "set": cmd_relation_set,
        "ready": cmd_relation_ready,
        "deps": cmd_relation_deps,
        "unclaimed": cmd_relation_unclaimed,
        "claim": cmd_relation_claim,
        "unclaim": cmd_relation_unclaim,
    }, usage="usage: wl relation <id> [<type> <other…>] [--rm]  |  "
             "wl relation <set|ready|deps|unclaimed|claim|unclaim> … (see `wl relation --help`)")


@output_format
def cmd_relation_set(args, con):
    """Record / list task↔task relations (relation.* props). `wl relation <id>` lists a
    node's relations; `wl relation <id> <type> <other…>` adds them — SINGLE-WRITE, only on
    `<id>` (the reverse is derived, never stored); `--rm` removes it. Types: block / split
    / related. Distinct from ancestors (parent/child hierarchy) — these express
    derivation / association / dependency (this task blocks / was split out of / relates
    to that one). Adding a `block` edge that would close a dependency cycle dies with a
    clear message instead of writing (see `graph._apply_relation`). The default verb of
    the `wl relation` entity group (see `cmd_relation`) — reachable bare (the legacy form)
    or as `wl relation set …`."""
    _require_node(con, args.id)
    rtype = getattr(args, "rtype", None)
    others_raw = list(args.others or [])
    if rtype is None:
        _nid = args.id
        result = relation_view(con, _nid)
        return TextRenderable(result, lambda: _print_relations(con, _nid))
    if rtype not in _RELATION_TYPES:
        # the type word was omitted: the first token is actually a node id → default to `related`
        others_raw.insert(0, rtype)
        rtype = "related"
    others = []
    for raw in others_raw:
        s = str(raw).lstrip("#").strip()
        try:
            others.append(int(s))
        except ValueError:
            die(f"'{raw}' is not a node id")
    if not others:
        die(f"give at least one related node id, e.g. `wl relation {args.id} {rtype} 42`")
    _check_ids_exist(con, others)
    rm = getattr(args, "rm", False)
    self_refs = [o for o in others if o == args.id]
    try:
        done = _apply_relation(con, args.id, rtype, others, rm=rm)
    except RelationCycleError as e:
        die(str(e))
    con.commit()
    result = relation_view(con, args.id)
    verb = "removed" if rm else "set"

    def _render():
        for o in self_refs:
            out(_c(f"(skip #{o}: a node can't relate to itself)", "meta"))
        if done:
            out(_c("✓", "done") + " " + _c(f"#{args.id}", "id") + f" {rtype} {verb}: "
                + _c(", ".join(f"#{o}" for o in done)))
        _print_relations(con, args.id)

    return TextRenderable(result, _render)


def _block_graph_status(con, blocks, blocked_by, *extra_ids):
    """Batch status map covering every id in the block graph (either end of any `block`
    edge) plus any extra anchor ids the caller needs (e.g. `ready`'s anchor, which may
    have zero block relations of its own). One query for the whole command."""
    ids = set(blocks) | set(blocked_by)
    ids.update(extra_ids)
    return _status_map(con, ids)


@output_format
def cmd_relation_ready(args, con):
    """`wl relation ready <id> [--chain]` — frontier query: whether `<id>` itself is ready
    to work on right now, plus which of its BLOCK-GRAPH downstream (what `<id>`
    transitively blocks — NOT its tree children) have become fully unblocked (considering
    ALL of their own blockers, not just `<id>`). `--chain` also lists the full upstream
    chain (everything that transitively blocks `<id>`) for lineage context. Requires an
    anchor id — not a global scan (most nodes carry no block relation at all; a global
    ready list would drown the few that matter in noise). Typical flow: `wl done <id>` →
    `wl relation ready <id>` to see what just opened up."""
    nid = args.id
    _require_node(con, nid)
    anchor_node = Node.get(con, nid)
    blocks, blocked_by = _block_graph(con)
    downstream_ids = _reachable(blocks, nid)
    chain = bool(getattr(args, "chain", False))
    upstream_ids = _reachable(blocked_by, nid) if chain else []
    status_of = _block_graph_status(con, blocks, blocked_by, nid, *downstream_ids, *upstream_ids)
    anchor = {
        "id": nid, "title": anchor_node.title, "status": anchor_node.status,
        "ready": node_is_ready(nid, blocked_by, status_of),
        "waiting_on": node_waiting_on(nid, blocked_by, status_of),
    }
    id_to_node = {n.id: n for n in Node.gets(con, downstream_ids + upstream_ids) if n}
    unlocked = [{"id": d, "title": id_to_node[d].title, "status": id_to_node[d].status}
                for d in downstream_ids if d in id_to_node and node_is_ready(d, blocked_by, status_of)]
    result = {"anchor": anchor, "unlocked": unlocked}
    if chain:
        result["chain"] = [{"id": u, "title": id_to_node[u].title, "status": id_to_node[u].status}
                            for u in upstream_ids if u in id_to_node]

    def _render():
        state = _c("ready", "done") if anchor["ready"] else \
            _c("waiting on " + ", ".join(f"#{w}" for w in anchor["waiting_on"]), "later")
        out(_c(f"#{nid}", "id") + " " + anchor["title"] + "  " + state)
        if unlocked:
            out(_c("unlocked:", "meta"))
            for u in unlocked:
                out("  " + _c(f"#{u['id']}", "id") + " " + u["title"])
        elif downstream_ids:
            out(_c("(downstream tasks exist but none are ready yet)", "meta"))
        if chain:
            if result["chain"]:
                out(_c("upstream chain:", "meta"))
                for c in result["chain"]:
                    mark = "✓" if c["status"] in TERMINAL_STATUSES else "…"
                    out(f"  {mark} " + _c(f"#{c['id']}", "id") + " " + c["title"])
            else:
                out(_c("(no upstream chain)", "meta"))

    return TextRenderable(result, _render)


@output_format
def cmd_relation_deps(args, con):
    """`wl relation deps [<root>]` — the full (cascaded) block-dependency graph: `<root>`
    (if given) + everything it transitively blocks, else every node that participates in
    at least one `block` edge (global, but NOT literally every node — most carry no block
    relation at all). Each entry: id, title, status, what it directly blocks, and whether
    it's ready right now. Unlike `wl show`'s direct-layer-only `=blocked-by`, this
    cascades the whole chain — the "load a dependency map" query for wayfinder."""
    root = getattr(args, "root", None)
    blocks, blocked_by = _block_graph(con)
    if root is not None:
        _require_node(con, root)
        ids = [root] + _reachable(blocks, root)
    else:
        ids = sorted(set(blocks) | set(blocked_by))
    status_of = _block_graph_status(con, blocks, blocked_by, *ids)
    id_to_node = {n.id: n for n in Node.gets(con, ids) if n}
    nodes = []
    for nid in ids:
        n = id_to_node.get(nid)
        if not n:
            continue
        nodes.append({
            "id": nid, "title": n.title, "status": n.status,
            "blocks": sorted(blocks.get(nid, ())),
            "ready": node_is_ready(nid, blocked_by, status_of),
        })
    result = {"root": root, "nodes": nodes}

    def _render():
        if not nodes:
            out(_c(f"(no block relations{f' under #{root}' if root else ''})", "meta"))
            return
        for n in nodes:
            state = _c("ready", "done") if n["ready"] else _c("blocked", "later")
            tail = "  → blocks " + ", ".join(f"#{b}" for b in n["blocks"]) if n["blocks"] else ""
            out(_c(f"#{n['id']}", "id") + " " + n["title"] + f"  [{state}]" + tail)

    return TextRenderable(result, _render)


@output_format
def cmd_relation_unclaimed(args, con):
    """`wl relation unclaimed [<root>]` — open (non-terminal) tickets with no active claim
    (never claimed, or a claim gone stale — `_STALE_CLAIM_HOURS`), scoped to `<root>`'s
    TREE subtree (project/area descendants — this is a backlog-under-a-project query, NOT
    the block graph, unlike `ready`/`deps`) if given, else global. Intersect with `ready`
    for wayfinder's frontier: ready ∩ unclaimed."""
    root = getattr(args, "root", None)
    if root is not None:
        _require_node(con, root)
        ids = [root] + _collect_descendants(con, root)
        candidates = [n for n in Node.gets(con, ids) if n]
    else:
        candidates = Node.query(con)
    claimed_by_map = {r.node_id: r.value for r in Prop.query(con, key="claimed_by")}
    claimed_at_map = {r.node_id: r.value for r in Prop.query(con, key="claimed_at")}
    result = []
    for n in candidates:
        if n.status in TERMINAL_STATUSES:
            continue
        prior = claimed_by_map.get(n.id)
        if prior and not _claim_is_stale(claimed_at_map.get(n.id)):
            continue   # actively (freshly) claimed — not in the unclaimed pool
        result.append({"id": n.id, "title": n.title, "status": n.status})

    def _render():
        if not result:
            out(_c(f"(no unclaimed open tickets{f' under #{root}' if root else ''})", "meta"))
            return
        for r in result:
            out(_c(f"#{r['id']}", "id") + " " + r["title"])

    return TextRenderable(result, _render)


# --- claim / unclaim: orthogonal to block/ready — "who's working it", not
# "can it be worked". `claimed_by` (free string identity) / `claimed_at` (UTC ISO
# timestamp) are plain UDA props (not relation.* — a claim isn't a task↔task edge), so
# they show up in `wl show`'s normal props: block with no extra rendering needed.
_STALE_CLAIM_HOURS = 24   # a claim this old is treated as abandoned — reclaimable/releasable
                          # by anyone, no --force needed (tune here if real usage differs)


def _claim_identity(args):
    """Resolve "who is claiming/releasing" — `--as IDENTITY` (a free string: a human name,
    a custom label) if given, else `<agent>:<session id>` the same way `wl agent` derives
    it (so a claim and an agent-session bind naturally use the same identity). Dies asking
    for `--as` when run outside any known agent session and none was given — claim always
    needs SOME identity to write (unlike unclaim, which only needs one for the ownership
    check, and skips it entirely for --force / an already-stale claim)."""
    explicit = getattr(args, "claimed_as", None)
    if explicit and explicit.strip():
        return explicit.strip()
    sid = _current_session_id()
    if not sid:
        envs = " / ".join(_session_env_hints())
        die(f"no session id ({envs}) and no --as given — run inside an agent session or pass --as <identity>")
    return f"{_current_agent()}:{sid}"


def _claim_is_stale(claimed_at, max_hours=_STALE_CLAIM_HOURS):
    """Whether a `claimed_at` timestamp is old enough to treat the claim as abandoned.
    Missing/unparseable timestamps count as stale (fail open — never let a garbled
    timestamp permanently wedge a claim)."""
    if not claimed_at:
        return True
    if _tu.parse_ts(claimed_at) is None:
        return True
    return (_tu.elapsed_sec(claimed_at) or 0) > max_hours * 3600


@output_format
def cmd_relation_claim(args, con):
    """`wl relation claim <id> [--as IDENTITY]` — exclusive claim: writes `claimed_by` +
    `claimed_at` if the ticket is unclaimed or its claim has gone stale (older than
    `_STALE_CLAIM_HOURS`, 24h by default); dies if it's held by someone else and still
    fresh. Re-claiming under your own identity is a no-op that just refreshes
    `claimed_at` (a heartbeat)."""
    nid = args.id
    _require_node(con, nid)
    identity = _claim_identity(args)
    # Hold the write lock across the read-check-write so a concurrent claimer can't slip in
    # between (else two sessions both read "unclaimed" and both win — see _immediate_txn).
    with _immediate_txn(con):
        cur_by = Prop.query_one(con, node_id=nid, key="claimed_by")
        cur_at = Prop.query_one(con, node_id=nid, key="claimed_at")
        prior = cur_by.value if cur_by else None
        prior_at = cur_at.value if cur_at else None
        stale_reclaim = False
        if prior and prior != identity:
            if not _claim_is_stale(prior_at):
                die(f"#{nid} already claimed by {prior} (since {prior_at or '?'}) — wait, or "
                    f"`wl relation unclaim {nid} --force` to override")
            stale_reclaim = True
        same_identity_refresh = prior == identity and prior is not None
        now = _tu.utc_now()
        _upsert_prop(con, nid, "claimed_by", identity)
        _upsert_prop(con, nid, "claimed_at", now)
    result = {"node_id": nid, "claimed_by": identity, "claimed_at": now}

    def _render():
        if stale_reclaim:
            out(_c("✓", "done") + " " + _c(f"#{nid}", "id")
                + f" claimed by {identity} (previous claim by {prior} was stale — reclaimed)")
        elif same_identity_refresh:
            out(_c(f"(#{nid} already claimed by you — refreshed)", "meta"))
        else:
            out(_c("✓", "done") + " " + _c(f"#{nid}", "id") + f" claimed by {identity}")

    return TextRenderable(result, _render)


@output_format
def cmd_relation_unclaim(args, con):
    """`wl relation unclaim <id> [--as IDENTITY] [--force]` — release a claim, clearing
    `claimed_by`/`claimed_at`. Releasing an already-unclaimed ticket is a friendly no-op
    (not an error — the desired end state already holds). Refuses to release someone
    else's still-fresh claim unless `--force`; a stale claim can be released by anyone,
    no `--force` needed, and never even resolves an identity (nothing to compare)."""
    nid = args.id
    _require_node(con, nid)
    # Same write-lock hold as claim: a concurrent claim/unclaim can't interleave the check-then-clear.
    with _immediate_txn(con):
        cur_by = Prop.query_one(con, node_id=nid, key="claimed_by")
        if not cur_by or not cur_by.value:
            result = {"node_id": nid, "released": False}
            return TextRenderable(result, lambda: out(_c(f"(#{nid} wasn't claimed)", "meta")))
        prior = cur_by.value
        cur_at = Prop.query_one(con, node_id=nid, key="claimed_at")
        force = getattr(args, "force", False)
        stale = _claim_is_stale(cur_at.value if cur_at else None)
        if not force and not stale:
            identity = _claim_identity(args)
            if prior != identity:
                die(f"#{nid} is claimed by {prior}, not you ({identity}) — pass --force to override")
        Prop.delete(con, node_id=nid, key="claimed_by")
        Prop.delete(con, node_id=nid, key="claimed_at")
    result = {"node_id": nid, "released": True, "was_claimed_by": prior}

    def _render():
        out(_c("✓", "done") + " " + _c(f"#{nid}", "id") + f" unclaimed (was {prior})")

    return TextRenderable(result, _render)


@output_format
def cmd_set(args, con):
    _require_node(con, args.id)
    if not args.key or not args.key.strip():
        die("prop key cannot be empty")
    args.key = args.key.strip()
    hint = _reserved_prop_hint(args.key)
    if hint:
        # a reserved key: either a core node field (status/priority/title/…) that a prop would
        # shadow, or a system-managed prop (plan.*). Reject with a pointer to the right command.
        die(f"'{args.key}' is reserved, not a free UDA prop — {hint}")
    if args.key in _RESERVED_LOG_TAGS:
        # goal/summary are history-preserving reserved-tag logs, stored in the log table (not
        # single-value props): each write appends a log, the latest is current. This is the
        # key-routed shortcut for `wl goal set` — keep the output identical (prose only, no ids).
        log_id = _set_typed_log(con, args.id, args.key, args.value)
        con.commit()
        log = Log.get(con, log_id)
        result = SetLogResult(node_id=args.id, key=args.key, body=log.body,
                              logged_at=log.logged_at, value=args.value)
        return TextRenderable(result, cmd_name="set_log")
    try:
        _upsert_prop(con, args.id, args.key, args.value)
        # Setting type.date / date.period must keep the time node COHERENT: re-derive its full
        # date.* set (period + start/end) from the current level + period source, and CLEAR any
        # stale date.* a prior level/period left (e.g. week→day drops the week's date.start/end;
        # →lifetime drops the period+span). Otherwise the node carries a level but no period (or a
        # mismatched span) and is mis-placed by date-range queries.
        if args.key in (_nt.K_DATE, _nt.K_PERIOD):
            sync_time_node_dates(con, args.id)
    except ValueError as e:
        # the reserved type.*/date.* validator (or a shadow-field backstop) rejected the value
        die(f"{e}")
    con.commit()
    _h = _nt.existence_empty_hint(args.id, args.key, args.value)
    if _h:
        print(f"  tip: {_h[0]}", file=sys.stderr)
        print(f"  {_h[1]}", file=sys.stderr)
    result = SetResult(node_id=args.id, key=args.key, value=args.value)
    return TextRenderable(result, cmd_name="set")


@text_renderer("set_log")
def _render_set_log(result):
    out(_c(f"✓ #{result.node_id} {result.key} (logged at {result.logged_at}): {result.value}", "meta"))


@text_renderer("set")
def _render_set(result):
    out(f"✓ #{result.node_id} {result.key}={result.value}")


@output_format
def cmd_tag(args, con):
    """Add/remove real tags on a node (the tag table): `wl tag <id> +work -planned`.
    A bare word adds (same as +word); no ops lists current tags. This is the direct
    editor for the real tag field — `wl set <id> tags ...` is rejected on purpose so
    it can't quietly create a shadow prop."""
    _require_node(con, args.id)
    ops = [o.strip() for o in (args.ops or []) if o.strip()]
    tags = [r.tag for r in Tag.query(con, node_id=args.id, order="tag")]
    if not ops:
        _nid = args.id
        return TextRenderable(tags, lambda: out(_c(f"#{_nid} tags: " + (":".join(tags) if tags else "(none)"), "meta")))
    added, removed = [], []
    for op in ops:
        if op.startswith("-"):
            t = op[1:].strip()
            if t:
                Tag.delete(con, node_id=args.id, tag=t)
                removed.append(t)
        else:
            t = op[1:].strip() if op.startswith("+") else op
            if t:
                Tag.upsert(con, {"node_id": args.id, "tag": t})
                added.append(t)
    con.commit()
    result = [r.tag for r in Tag.query(con, node_id=args.id, order="tag")]
    _nid = args.id
    _added, _removed = added, removed

    def _render():
        parts = []
        if _added:
            parts.append(_c("+" + ",".join(_added), "planned"))
        if _removed:
            parts.append(_c("-" + ",".join(_removed), "later"))
        out(_c("✓", "done") + " " + _c(f"#{_nid}", "id") + " tags " + " ".join(parts))

    return TextRenderable(result, _render)


@output_format
def cmd_tag_ls(args, con):
    """List a node's real tags — the read verb of the tag group (= bare `wl tag <id>`)."""
    _require_node(con, args.id)
    tags = [r.tag for r in Tag.query(con, node_id=args.id, order="tag")]
    _nid = args.id
    return TextRenderable(tags, lambda: out(_c(f"#{_nid} tags: " + (":".join(tags) if tags else "(none)"), "meta")))


@output_format
def cmd_tag_rm(args, con):
    """Remove tag(s) from a node — the delete verb of the tag group (= `wl tag <id> -tag`).
    Each argument is a plain tag name (a leading + is stripped; to pass a `-tag` use the
    inline form `wl tag <id> -tag`, since argparse would read a leading - as a flag)."""
    _require_node(con, args.id)
    removed = []
    for raw in args.tags:
        t = raw.lstrip("+-").strip()
        if t:
            Tag.delete(con, node_id=args.id, tag=t)
            removed.append(t)
    con.commit()
    result = [r.tag for r in Tag.query(con, node_id=args.id, order="tag")]
    _nid = args.id
    _removed = removed

    def _render():
        if _removed:
            out(_c("✓", "done") + " " + _c(f"#{_nid}", "id") + " tags "
                + _c("-" + ",".join(_removed), "later"))
        else:
            out(_c(f"#{_nid} no tags removed", "meta"))

    return TextRenderable(result, _render)


def cmd_tag_group(args, con):
    """Dispatch `wl tag <add|ls|rm>` (the metric-style entity group).
    `add` is the default verb (`wl tag <id> +x -y` == `wl tag add <id> +x -y`) and keeps the
    full +add / -remove / bare-add / empty-list grammar; `ls` / `rm` are single-purpose."""
    return dispatch_group(args, con, "tag_sub",
        {"add": cmd_tag, "ls": cmd_tag_ls, "rm": cmd_tag_rm},
        usage="usage: wl tag <id> +x -y  |  wl tag <add|ls|rm> … (see `wl tag --help`)")

@output_format
def cmd_tick(args, con):
    """Quick check-in: add a log for today to one or more nodes (default body='✓ done', overridable with --note).
    --done also marks the node DONE. Bulk habit check-in: `wl tick 39 40 41 --note "..."`."""
    ids = _ids_list(args)
    _check_ids_exist(con, ids)
    # empty note (--note '') falls back to default; we don't allow inserting a truly empty log
    note = (args.note or "").strip()
    body = note if note else "✓ done"
    today = _tu.today()
    result = []
    for nid in ids:
        log_id = _insert_log(con, nid, body)
        # structured "done today" signal (one per node per day) — not "a log exists"
        checkin_metric(con, log_id, nid, today)
        if args.done:
            _close_open_clocks(con, [nid])  # --done is terminal → stop timing
            Node.update(con, nid, {"status": "DONE", "closed_at": _tu.utc_now()})
        result.append(TickResult(node_id=nid, log_id=log_id, done=bool(args.done)))
    con.commit()
    return TextRenderable(result, cmd_name="tick")


@text_renderer("tick")
def _render_tick(result):
    for item in result:
        out(_c(f"✓ #{item.node_id} checked in", "meta") + (_c(" + DONE", "done") if item.done else ""))


@output_format
def cmd_wait(args, con):
    """Mark WAIT status (blocked on others / external input). Optional --note adds a log explaining what we're waiting on.
    If the task has an open clock, closes it (WAIT = suspended, no longer timing)."""
    ids = _ids_list(args)
    _check_ids_exist(con, ids)
    # WAIT = suspended, no longer timing → close any open clock
    _close_open_clocks(con, ids)
    for nid in ids:
        Node.update(con, nid, {"status": "WAIT"})
        if args.note:
            _insert_log(con, nid, f"WAIT: {args.note}")
    con.commit()
    from .query import _node_summary_view
    result = [_node_summary_view(con, n) for n in Node.gets(con, ids) if n]
    _ids, _note = ids, args.note

    def _render():
        for nid in _ids:
            msg = f"✓ #{nid} → WAIT"
            if _note:
                msg += f" ({_note})"
            out(msg)

    return TextRenderable(result, _render)


@output_format
def cmd_reopen(args, con):
    """Undo DONE/CANCELED: back to TODO, clear closed_at. Common when a task was mistakenly closed."""
    return _bulk_status_change(con, args, "TODO", reopen=True)

@output_format
def cmd_cancel(args, con):
    """Mark CANCELED + write closed_at. Parallel to done semantically but different status (dropped / not doing).
    Different from `wl set <id> status CANCELED`: set writes the prop table, cancel changes node.status."""
    return _bulk_status_change(con, args, "CANCELED", close=True)

@output_format
def cmd_unlog(args, con):
    """Delete log entries. Two usages:
       wl unlog 282                       delete by exact log.id (find id from wl show timeline)
       wl unlog --node 39                 delete the latest non-CLOCK log for that node today (undo a mistaken tick)
       wl unlog --node 39 --date yesterday delete the latest log for that node on that day
       wl unlog --node 39 --all           delete all non-CLOCK logs for that node that day
    """
    import re as _re

    log_id = getattr(args, "log_id", None)
    nid = getattr(args, "node", None)
    if (log_id is None) == (nid is None):
        die("provide either positional <log_id> or --node <id>; pick one")

    if log_id is not None:
        row = Log.get(con, log_id)
        if not row:
            die(f"log #{log_id} not found")
        nmetric = Metric.count(con, log_id=log_id)
        soft_delete_log(con, log_id)
        con.commit()
        body_preview = row.body[:60] + ("…" if len(row.body) > 60 else "")
        extra = f" + {nmetric} metric(s)" if nmetric else ""
        msg = f"✓ deleted log #{log_id}{extra} (node #{row.node_id}, {_tu.utc_to_local(row.logged_at)}): {body_preview}"
        result = UnlogResult(deleted=[log_id], node_id=row.node_id, metrics_deleted=nmetric, messages=[msg])
        return TextRenderable(result, cmd_name="unlog")

    # --node <id>: delete latest log for that day
    _require_node(con, nid)
    date = getattr(args, "date", None)
    if date:
        try:
            date = _resolve_concrete_date(date)
        except ValueError:
            die(f"invalid --date '{date}'")
    else:
        date = _tu.today()

    sql = (f"SELECT id, logged_at, body FROM log WHERE node_id = ? AND {_tu.local_day_sql('logged_at')} = ? "
           f"AND {_db.ALIVE} ORDER BY id DESC")
    if not args.all:
        sql += " LIMIT 1"
    rows = list(con.execute(sql, (nid, date)))
    if not rows:
        return TextRenderable(
            UnlogResult(deleted=[], node_id=nid, metrics_deleted=0,
                        messages=[f"(node #{nid} has no non-CLOCK logs on {date})"]),
            cmd_name="unlog",
        )
    deleted_lines = []
    deleted_ids = []
    total_metrics = 0
    for r in rows:
        nmetric = Metric.count(con, log_id=r["id"])
        soft_delete_log(con, r["id"])
        deleted_ids.append(r["id"])
        total_metrics += nmetric
        body_preview = r["body"][:60] + ("…" if len(r["body"]) > 60 else "")
        extra = f" + {nmetric} metric(s)" if nmetric else ""
        deleted_lines.append(f"✓ deleted log #{r['id']}{extra} (node #{nid}, {_tu.utc_to_local(r['logged_at'])}): {body_preview}")
    con.commit()
    return TextRenderable(
        UnlogResult(deleted=deleted_ids, node_id=nid, metrics_deleted=total_metrics, messages=deleted_lines),
        cmd_name="unlog",
    )


@text_renderer("unlog")
def _render_unlog(result):
    for msg in result.messages:
        out(_c(msg, "meta"))


@text_renderer("relog")
def _render_relog(result):
    if result.canceled:
        out(_c("(no change; relog canceled)", "meta"))
        return
    preview = result.body[:60] + ("…" if len(result.body) > 60 else "")
    out(_c(f"✓ relog #{result.id} (node #{result.node_id}, {_tu.utc_to_local(result.logged_at)}): {preview}", "meta"))


@output_format
def cmd_relog(args, con):
    """Rewrite an existing log: body or timestamp.

       wl relog L282 "fixed content"       positional = new body
       wl relog L282 -m "fixed content"    -m explicit
       wl relog L282 --at 14:30            only change time (same day HH:MM, date auto-prepended)
       wl relog L282 --at 2026-05-30 14:30   full ts (YYYY-MM-DD or YYYY-MM-DD HH:MM)
       wl relog L282                        no body/--at -> open $EDITOR to edit body

    Constraints:
    - Timing lives in the clock table, not logs (use wl stop --at to fix a clock interval)
    - Cannot move across nodes (that's unlog + log, not relog)
    """
    import re as _re

    log_id = args.log_id
    row = Log.get(con, log_id)
    if not row:
        die(f"log #{log_id} not found")

    # body: positional or -m, mutually exclusive; both empty -> EDITOR (only when --at also missing)
    new_body = None
    if args.body and args.message:
        die("positional body and -m/--message are mutually exclusive; pick one")
    if args.body:
        new_body = " ".join(args.body).strip()
    elif args.message:
        new_body = args.message.strip()

    # --at: accepts HH:MM (keep original date) / YYYY-MM-DD / YYYY-MM-DD HH:MM
    new_ts = None
    at = args.at
    if at:
        try:
            new_ts = _resolve_log_at(row.logged_at, at)
        except ValueError:
            die(f"invalid --at '{at.strip()}': supported formats: HH:MM / YYYY-MM-DD / YYYY-MM-DD HH:MM[:SS]")

    if new_body is None and new_ts is None:
        # nothing given -> open EDITOR to edit body
        new_body = _edit_in_editor(row.body, suffix=".log.txt")
        if new_body is None or new_body.strip() == row.body:
            return TextRenderable(
                RelogResult(id=row.id, node_id=row.node_id, tag=row.tag,
                            body=row.body, logged_at=row.logged_at, canceled=True),
                cmd_name="relog",
            )
        new_body = new_body.strip()

    changes = {}
    if new_body is not None:
        changes["body"] = new_body
    if new_ts is not None:
        changes["logged_at"] = new_ts
    Log.update(con, log_id, changes)
    con.commit()

    new_row = Log.get(con, log_id)
    return TextRenderable(
        RelogResult(id=new_row.id, node_id=new_row.node_id, tag=new_row.tag,
                    body=new_row.body, logged_at=new_row.logged_at),
        cmd_name="relog",
    )


@output_format
def cmd_log_ls(args, con):
    """List a node's log entries — the read verb of the log group. A simple node-scoped
    stream (`#L<id> [time] body`); for the full filterable / windowed view use `wl logs
    --id <id>` (presets, --since/--until, --by-task, --group, …)."""
    _require_node(con, args.id)
    result = Log.query(con, node_id=args.id, order="logged_at")
    _nid = args.id
    full = _log_full(args)

    def _render():
        if not result:
            out(_c(f"#{_nid} has no logs", "meta"))
        else:
            for r in result:
                prefix = f"#L{r.id} [{_tu.utc_to_local(r.logged_at)}] "
                body = _truncate_log_body(r.body, len(prefix), full=full)
                out(_c(f"#L{r.id}", "id") + " "
                    + _c(f"[{_tu.utc_to_local(r.logged_at)}]", "meta") + " " + body)

    return TextRenderable(result, _render)


def _render_one_log_show(result):
    # logged_at on the result is already local wall time (to the second)
    out(_c(f"#L{result.id}", "id") + " "
        + _c(f"[{result.logged_at}]", "meta") + " "
        + _c(result.label, "meta") + " "
        + _c(f"#{result.node_id}", "id") + " " + _c(f"'{result.title}'", "meta"))
    for line in (result.body or "").split("\n"):
        out(_c(line))


@text_renderer("log_show")
def _render_log_show(result):
    items = result if isinstance(result, list) else [result]
    for i, item in enumerate(items):
        if i:
            out("")
        _render_one_log_show(item)


def _log_show_result(con, row):
    node = Node.get(con, row.node_id)
    return LogShowResult(id=row.id, node_id=row.node_id, tag=row.tag,
                         body=row.body, logged_at=_tu.utc_to_local(row.logged_at),
                         title=node.title if node else "?", label=row.tag or "note")


@output_format
def cmd_log_show(args, con):
    """Show one or more log entries' full (untruncated) content by log id
    (`wl log show #L282` / `wl log show #L282 #L283`). The list views truncate each
    log to one line; this prints the whole body, newlines kept. Accepts #L282 / L282 / 282.
    One id → one JSON object; several → an array. `logged_at` is local time to the second."""
    raw = args.log_id
    ids = raw if isinstance(raw, list) else [raw]
    results = []
    for lid in ids:
        row = Log.get(con, lid)
        if row is None:
            die(f"no log #L{lid}")
        results.append(_log_show_result(con, row))
    payload = results[0] if len(results) == 1 else results
    return TextRenderable(payload, cmd_name="log_show")


@text_renderer("retag")
def _render_retag(result):
    out(_c("✓", "done") + " " + _c(f"#L{result.log_id}", "id") + f" tag → {result.tag or 'note'}")


@output_format
def cmd_retag(args, con):
    """Change one log's `tag` directly (`wl retag #L282 goal`). The tag classifies a log's
    role (goal / summary / a custom marker); a plain note has no tag. Passing `note` / `none`
    / `-` / empty clears it back to a plain note (NULL). Accepts #L282 / L282 / 282."""
    row = Log.get(con, args.log_id)
    if row is None:
        die(f"no log #L{args.log_id}")
    raw = (args.tag or "").strip()
    new = _norm_log_tag(raw)
    Log.update(con, args.log_id, {"tag": new})
    con.commit()
    result = RetagResult(log_id=args.log_id, tag=new)
    return TextRenderable(result, cmd_name="retag")


def cmd_log_group(args, con):
    """Dispatch `wl log <add|ls|edit|rm|show>` (the metric-style entity group).
    `add` is the default verb (`wl log <id> "body"` == `wl log add <id> "body"`); `edit`
    is `wl relog` and `rm` is `wl unlog` (both keep their top-level shortcuts); `show`
    prints one log's full content."""
    return dispatch_group(args, con, "log_sub",
        {"add": cmd_log, "ls": cmd_log_ls, "edit": cmd_relog, "rm": cmd_unlog, "show": cmd_log_show},
        usage="usage: wl log <id> \"body\"  |  wl log <add|ls|edit|rm|show> … (see `wl log --help`)")


@output_format
def cmd_active(args, con):
    """List tasks running right now: tasks with an open clock interval (actually timing).
    Each task shows: id / title / current-session elapsed + today's total + latest log (context).

    Use cases:
    - Before lunch / a meeting, glance at which task is timing right now
    - Late in the day, find a task you forgot to stop and wrap up with wl stop <id>
    - When juggling several tasks, confirm current focus

    Difference from wl day: wl day = full single-day view (done / not-yet-started included); wl active = what's timing right now.
    `-q` skips total / log detail, listing only id + elapsed.
    """
    from datetime import datetime as _dt, date as _date

    capped = _autocap_stale_clocks(con)   # backstop: close forgotten clocks running >12h
    if capped:
        con.commit()

    rows = con.execute(f"""
        SELECT c.node_id, c.start_at, n.title, n.status, n.priority
        FROM clock c JOIN node n ON c.node_id = n.id
        WHERE c.end_at IS NULL AND c.{_db.ALIVE} AND n.{_db.ALIVE}
        ORDER BY c.start_at DESC
    """).fetchall()

    if capped:
        _capped = capped
        def _cap_note():
            for nid in _capped:
                out(_c(_capped_clock_warning(nid), "later"))
        out_cap = _cap_note
    else:
        out_cap = None

    if not rows:
        if out_cap:
            return TextRenderable([], out_cap)
        return TextRenderable([], lambda: out(_c("(no active task right now; use wl start <id> to start timing, wl day for today's progress)", "meta")))

    brief = getattr(args, "brief", False)
    today = _tu.today()
    today_start = _tu.parse_ts(_tu.local_to_utc(f"{today} 00:00:00"))  # today's local midnight, in UTC
    full = _log_full(args)
    result = []
    render_rows = []
    for r in rows:
        started = _tu.parse_ts(r["start_at"])
        mins = _tu.elapsed_sec(r["start_at"]) // 60      # full current session (for display + warning)
        result.append({"node_id": r["node_id"], "title": r["title"],
                       "status": r["status"], "priority": r["priority"],
                       "start_at": r["start_at"], "elapsed_min": mins})
        if not brief:
            done_sec = con.execute(
                f"SELECT COALESCE(SUM(elapsed_sec), 0) AS s FROM clock WHERE node_id = ? AND {_tu.local_day_sql('end_at')} = ? AND {_db.ALIVE}",
                (r["node_id"], today),
            ).fetchone()["s"]
            # clip the live session to today so a session started before midnight doesn't add
            # its pre-midnight minutes to *today's* total
            sess_today_min = max(0, int((_tu.now_dt() - max(started, today_start)).total_seconds() / 60))
            total_min = sess_today_min + int((done_sec or 0) / 60)
            crossed = sess_today_min < mins   # session started before today's midnight
            last = Log.query_one(con, node_id=r["node_id"], tag=None, order="id DESC")
            last_body = last.body if last else None
        else:
            total_min = None
            crossed = False
            last_body = None
        render_rows.append((r, mins, total_min, last_body, crossed))

    def _render():
        if out_cap:
            out_cap()
        for r, mins, total_min, last_body, crossed in render_rows:
            pri = _pri_marker(r["priority"]) + " "
            head_tail = "" if brief else " " + _c(f"({mins}min, since {_tu.utc_to_local(r['start_at'])[11:16]})", "meta")
            out(_c("⏱", "clock") + " " + _c(f"#{r['node_id']}", "id") + " " + pri + _c(r["title"]) + head_tail)
            if mins >= _WARN_CLOCK_HOURS * 60:  # long-running open clock → likely forgotten
                out("    " + _c(f"⚠ running {mins // 60}h{mins % 60}m — forgot to stop? wl stop {r['node_id']} --at \"HH:MM\" to set the real end", "later"))
            if brief:
                continue
            # when the session crossed midnight, only its post-midnight part counts toward today —
            # say so, else the smaller "total" next to a bigger "since" reads as lost time
            sess_note = "session's part today" if crossed else "includes current session"
            out("    " + _c(f"today's total {total_min}min ({total_min // 60}h{total_min % 60}m), {sess_note}", "meta"))
            if last_body:
                body_one = _truncate_log_body(last_body, indent_cols=_display_width("    latest log: "), full=full)
                out("    " + _c(f"latest log: {body_one}", "meta"))

    return TextRenderable(result, _render)

def _ids_list(args):
    """argparse compat: if args.ids (list, nargs='+') is set use it, else fall back to [args.id] (older type=int)."""
    if hasattr(args, "ids") and args.ids:
        return args.ids
    return [args.id]

def _bulk_status_change(con, args, new_status, *, close=False, reopen=False, msg=None):
    """Unified batch status change: done/cancel/reopen all go through this path.
    - close=True: write closed_at = NOW (or args.at if given)
    - reopen=True: clear closed_at = NULL
    - otherwise: only change status

    If args has a .log field, insert a log per id first (via _insert_log, supporting args.at).
    Returns TextRenderable so callers (done/reopen/cancel) can compose render phases.
    """
    ids = _ids_list(args)
    _check_ids_exist(con, ids)

    # --at parse (reuses _resolve_at_ts; affects closed_at + log time)
    at_ts = None
    if close and getattr(args, "at", None):
        try:
            at_ts = _resolve_at_ts(args.at)
        except ValueError as e:
            die(f"{e}")

    # --log validation before any clock/status write
    raw_log = getattr(args, "log", None)
    log_body = None
    if raw_log is not None:
        try:
            log_body = _validate_log_body(raw_log).strip()
        except ValueError as e:
            die(str(e))

    # terminal (done/cancel) → close any open clock so it doesn't keep timing after close. Done
    # FIRST, before any write below, because it validates the backdated --at and may die() on a
    # contradictory one — no --log/status write should land if the whole op is rejected.
    if close:
        _close_open_clocks(con, ids, at=at_ts)

    # --log: insert log first (use at_ts; default to NOW if no at)
    log_ids = {}
    if log_body:
        for nid in ids:
            if at_ts:
                # at_ts is already UTC — insert directly (avoid _insert_log re-localizing)
                lid = Log.insert(con, {"node_id": nid, "logged_at": at_ts, "body": log_body})
            else:
                lid = _insert_log(con, nid, log_body)
            log_ids[nid] = lid

    changes = {"status": new_status}
    if close:
        changes["closed_at"] = at_ts if at_ts else _tu.utc_now()
    elif reopen:
        changes["closed_at"] = None   # -> SET closed_at = NULL
    for nid in ids:
        Node.update(con, nid, changes)
    con.commit()
    label = msg or ("reopened → " + new_status if reopen else "→ " + new_status)
    note = f" @{_tu.utc_to_local(at_ts)[11:16]}" if at_ts else ""
    receipt = bool(getattr(args, "receipt", False))
    from .query import _node_summary_view
    from dataclasses import asdict
    result = []
    for n in Node.gets(con, ids):
        if not n:
            continue
        summary = _node_summary_view(con, n)
        if receipt:
            result.append({**asdict(summary), "log_id": log_ids.get(n["id"])})
        else:
            result.append(summary)

    def _render():
        for nid in ids:
            if nid in log_ids:
                lhint = f" + log #L{log_ids[nid]}" if receipt else " + log"
            else:
                lhint = ""
            out(f"✓ #{nid} {label}{note}{lhint}")

    return TextRenderable(result, _render)


# --- scheduled time: precise dates + fuzzy granularity (month/week/quarter/year/someday) ---

def _edit_in_editor(initial_text, suffix=".txt"):
    """Open $EDITOR to edit a piece of text; return the new content, or None if canceled or unchanged."""
    import os
    import subprocess
    import tempfile

    editor = os.environ.get("EDITOR", "vi")
    with tempfile.NamedTemporaryFile("w+", suffix=suffix, delete=False) as f:
        f.write(initial_text)
        path = f.name
    try:
        rc = subprocess.call([editor, path])
        if rc != 0:
            return None
        with open(path, encoding="utf-8") as f:
            return f.read()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass



@text_renderer("node_reparent")
def _render_node_reparent(result):
    out(_c(f"✓ #{result.node_id} moved under {result.where}", "meta"))


@output_format
def cmd_node_reparent(args, con):
    """Move a node under a new parent — changes the real `parent_id`,
    not a UDA prop. 'none'/'root'/0 detaches to the top level. Refuses a cycle (the new
    parent must not be the node itself or one of its descendants)."""
    nid = args.id
    _require_node(con, nid)
    p = (args.parent or "").strip().lower()
    if p in ("none", "root", "0", ""):
        new_parent = None
    else:
        try:
            new_parent = int(args.parent)
        except ValueError:
            die(f"parent must be a node id or 'none'/'root'/'0' (detach), got {args.parent!r}")
        if not _node_exists(con, new_parent):
            die(f"parent node #{new_parent} not found")
        if new_parent == nid:
            die("a node cannot be its own parent")
        # include_deleted: catch a live descendant reachable through a tombstoned intermediate
        if new_parent in _collect_descendants(con, nid, include_deleted=True):
            die(f"#{new_parent} is a descendant of #{nid} — reparenting there would make a cycle")
    Node.update(con, nid, {"parent_id": new_parent})
    con.commit()
    where = "the top level" if new_parent is None else f"#{new_parent}"
    result = NodeReparentResult(node_id=nid, parent_id=new_parent, where=where)
    return TextRenderable(result, cmd_name="node_reparent")


@text_renderer("node_rm")
def _render_node_rm(result):
    out(_c(f"✓ soft-deleted {result.count} node(s) + subtree (reversible; clear deleted_at to restore)", "meta"))


@output_format
def cmd_node_rm(args, con):
    """Soft-delete node(s) and their subtree (reversible tombstone) — the
    primitive single-node form of `wl apply - #id`. Clearing `deleted_at` restores."""
    for nid in args.ids:
        _require_node(con, nid)
    for nid in args.ids:
        # include_deleted: tombstone the FULL structural subtree, so a live node hanging
        # under an already-tombstoned intermediate doesn't get orphaned.
        for did in [nid] + _collect_descendants(con, nid, include_deleted=True):
            soft_delete_node(con, did)
    con.commit()
    result = NodeRmResult(deleted=list(args.ids), count=len(args.ids))
    return TextRenderable(result, cmd_name="node_rm")


@text_renderer("node_edit")
def _render_node_edit(result):
    out(_c(f"✓ #{result.id} updated: {result.summary}", "meta"))
    if result.conflicts:
        nid, para = result.id, result.para
        out(_c(f"⚠ #{nid} still carries {', '.join(result.conflicts)} alongside type.para={para} — "
               f"clear the stale one with `wl prop rm {nid} <key>` if this should be a plain {para}", "later"))


@output_format
def cmd_node_edit(args, con):
    """Edit a node's own fields: title / priority / body / scheduled / deadline, plus --para to
    set the PARA role (writes type.para). (Status has its own verbs done/cancel/…; parent →
    `node reparent`; tags → `wl tag`; other classifications → `wl set type.<x>` / `wl prop rm`.)"""
    nid = args.id
    _require_node(con, nid)
    changes = {}
    if args.title is not None:
        try:
            changes["title"] = _validate_title(args.title)
        except ValueError as e:
            die(str(e))
    if args.priority is not None:
        try:
            changes["priority"] = _validate_priority(args.priority)
        except ValueError as e:
            die(str(e))
    if args.body is not None:
        changes["body"] = args.body
    if args.scheduled is not None:
        try:
            changes["scheduled_date"] = _norm_sched(args.scheduled) if args.scheduled else None
        except ValueError as e:
            die(f"{e}")
    if args.deadline is not None:
        try:
            changes["deadline_date"] = _validate_deadline(args.deadline) if args.deadline else None
        except ValueError as e:
            die(str(e))
    para = getattr(args, "para", None)
    if not changes and para is None:
        die("nothing to edit (give --title / --priority / --para / --body / --scheduled / --deadline)")
    if changes:
        Node.update(con, nid, changes)
    conflicts = []
    if para is not None:
        # set the PARA role via the type.* namespace (the column is gone). Replace any prior role.
        Prop.delete(con, node_id=nid, key=_nt.K_PARA)
        _upsert_prop(con, nid, _nt.K_PARA, para)
        changes["para"] = para
        # The type.* model is orthogonal, so --para does NOT auto-clear a node's OTHER
        # classification (type.date / type.habit / type.meetlog) — but a node that is e.g. a
        # meetlog AND now type.para=project reads inconsistently (node_type_from_props shows the role by
        # precedence, yet `--prop type.meetlog` / checkin still match it). Surface it so the user
        # can clear the stale one with `wl prop rm` rather than silently leaving a hybrid.
        _LABELS = {_nt.K_DATE: "type.date", _nt.K_HABIT: "type.habit", _nt.K_MEETLOG: "type.meetlog"}
        have = {r["key"] for r in _db.query(con, "prop", cols="key", node_id=nid)}
        conflicts = [_LABELS[k] for k in (_nt.K_DATE, _nt.K_HABIT, _nt.K_MEETLOG) if k in have]
    con.commit()
    row = Node.get(con, nid)
    summary = ", ".join(f"{k}={v}" if k == "para" else k for k, v in changes.items())
    result = NodeEditResult(
        id=nid, title=row.title, status=row.status, priority=row.priority,
        scheduled_date=row.scheduled_date, deadline_date=row.deadline_date,
        summary=summary, conflicts=conflicts, para=para,
    )
    return TextRenderable(result, cmd_name="node_edit")


# --- prop entity group: set / ls / rm ---
@output_format
def cmd_prop_ls(args, con):
    """List UDA props (key=value) for one or more nodes. `--prefix` keeps keys that start
    with that string (`agent_session` matches `agent_session` and `agent_session.claude`).
    Values are printed in full, newlines kept. The read primitive for prop (props are also
    shown inline by `wl show`)."""
    ids = list(args.ids) if getattr(args, "ids", None) else [args.id]
    for nid in ids:
        _require_node(con, nid)
    prefix = (getattr(args, "prefix", None) or "").strip()
    if getattr(args, "prefix", None) is not None and not prefix:
        die("--prefix cannot be empty")
    like = None
    if prefix:
        like = prefix if prefix.endswith("%") else prefix + "%"
    result = []
    for nid in ids:
        conds = {"node_id": nid}
        if like:
            conds["key__like"] = like
        rows = _db.query(con, "prop", cols="node_id, key, value", order="key", **conds)
        result.extend(Prop.from_row(r) for r in rows)

    def _render():
        if not result:
            if prefix and len(ids) == 1:
                out(_c(f"(#{ids[0]} has no props with prefix {prefix!r})", "meta"))
            elif prefix:
                out(_c(f"(no props with prefix {prefix!r})", "meta"))
            elif len(ids) == 1:
                out(_c(f"(#{ids[0]} has no props)", "meta"))
            else:
                out(_c("(no props)", "meta"))
        else:
            for r in result:
                # value in full — do not width-truncate; a newline stays a newline
                out(_c(f"#{r.node_id} ", "id") + _c(f"{r.key}=") + _c(r.value))

    return TextRenderable(result, _render)


@text_renderer("prop_rm")
def _render_prop_rm(result):
    key, nid, n = result.key, result.node_id, result.removed
    if result.from_log:
        out(_c(f"✓ #{nid} {key} cleared ({n} log(s))" if n else f"(#{nid} has no {key})", "meta"))
    else:
        out(_c(f"✓ #{nid} prop '{key}' removed" if n else f"(#{nid} has no prop '{key}')", "meta"))


@output_format
def cmd_prop_rm(args, con):
    """Remove a UDA prop from a node (soft-delete the row). Also the `wl unset`
    shortcut. The delete counterpart of `wl set`."""
    _require_node(con, args.id)
    key = (args.key or "").strip()
    if not key:
        die("prop key cannot be empty")
    if key in _RESERVED_LOG_TAGS:
        # key-routed shortcut, symmetric with `wl set`: goal/summary live in the log table
        # as reserved-tag logs, not props — clear it there (= wl goal rm).
        n = Log.delete(con, node_id=args.id, tag=key)
        con.commit()
        return TextRenderable(PropRmResult(key=key, node_id=args.id, removed=n, from_log=True),
                              cmd_name="prop_rm")
    n = Prop.delete(con, node_id=args.id, key=key)
    if n and (key.startswith("type.") or key.startswith("date.")):
        # a structural classification key just changed what this node IS — surface it (non-blocking),
        # since removing e.g. type.para demotes a project to a bare task, or type.date un-places a
        # time node. Hint to stderr so stdout/JSON stays clean.
        new_type = node_type(con, args.id)
        print(f"⚠ #{args.id} is now '{new_type}' (removing '{key}' changed its classification)",  # noqa
              file=sys.stderr)
    con.commit()
    return TextRenderable(PropRmResult(key=key, node_id=args.id, removed=n, from_log=False),
                          cmd_name="prop_rm")


def cmd_prop(args, con):
    """Dispatch `wl prop <set|ls|rm>` (the metric-style entity group)."""
    return dispatch_group(args, con, "prop_sub",
        {"set": cmd_set, "ls": cmd_prop_ls, "rm": cmd_prop_rm},
        usage="usage: wl prop <set|ls|rm> … (see `wl prop --help`)")


# --- agent entity group: bind the current agent session to a node, stored as an
# `agent_session.<app>` prop on that node (no new table). The prefix `agent_session.` finds a
# node's bindings across apps; the suffix is the app (claude / cursor / …). CRUD:
#   wl agent <id> (set) · wl agent (show current) · wl agent ls (list all) · wl agent rm (unbind).
_AGENT_PREFIX = "agent_session."            # cross-app prefix: prop key is agent_session.<agent>
_SESSION_METRIC_TAG = "agent_session"        # bind-history metric: the session id (value_text = sid); tag string mirrors the prop namespace
_AGENT_LS_CAP = 12                            # `wl agent ls` shows the N most-recently-active bindings by default; --all (or plain/piped) shows every one
AGENT_STALE_DAYS = 3                          # `wl agent ls`: days with no log on the node before the binding reads 💤 stale (--stale-days overrides)
_AGENT_METRIC_TAG = "agent"                  # bind-history metric: the runtime name (value_text = prop-key suffix, e.g. claude)
_AGENT_RUNTIMES = AGENT_RUNTIMES             # compatibility alias used by tests/tools

def _current_agent():
    """Which agent runtime drives this `wl` — recorded with the session so the bind history
    shows *what* worked the node (claude / cursor / codex / …), not just an opaque sid.
    `$WL_AGENT` (a per-agent SessionStart hook can set it) wins; else the first registry
    runtime whose env marker matches (e.g. Cursor sets `$CURSOR_AGENT=1`); otherwise `claude`,
    the runtime this CLI ships for. Lowercased + trimmed so the prop key / metric note stay tidy."""
    return _resolve_runtime_name()

def _agent_key(agent):
    """Prop key for an agent's live binding: `agent_session.<agent>` (the cross-app convention)."""
    return _AGENT_PREFIX + agent

def _agent_cache_dir():
    """Where integrations cache a session's binding: `$XDG_STATE_HOME/worklog/agent/`."""
    return _xdg_state_home() / "worklog" / "agent"

def _invalidate_agent_cache(sid):
    """Drop a session's cached binding so an integration (the UserPromptSubmit context hook, a
    status line) re-fetches via `wl agent context` next time. Called on every bind /
    rebind / unbind — the binding changed, so the cache is stale. Best-effort."""
    d = _agent_cache_dir()
    try:
        (d / sid).unlink()
    except OSError:
        pass

def _agent_context_line(con, sid):
    """The current binding for `sid` as a machine line `<node_id>\\t<title>` (empty if unbound).
    The single query an integration calls (via `wl agent context`) — so a hook never hand-writes
    SQL and never reads the DB on its hot path; it caches this and invalidates on rebind."""
    if not sid:
        return ""
    # by sid alone (unique) across any agent's key — the live pointer regardless of runtime
    row = Prop.query_one(con, key__like=_AGENT_PREFIX + "%", value=sid)
    if not row:
        return ""
    node = Node.get(con, row.node_id)
    if not node:
        return ""
    return f"{node.id}\t{node.title}"

def _agent_binding_message(con, sid):
    """Short binding reminder for hook integrations, or "" if unbound."""
    line = _agent_context_line(con, sid)
    if not line:
        return ""
    nid, _, title = line.partition("\t")
    return (f"📌 This session is bound to WL#{nid}: {title}. "
            f"Keep this session's work on it; prefer logging progress to WL#{nid}.")

def _has_agent_history(con, nid, sid):
    """Whether the (node, session) bind is already in the history trail — dedup by the
    `session` metric, so re-binding the same pair never duplicates it, yet a pair that was
    bound without a history record still gets one on a later bind."""
    return Metric.exists(con, node_id=nid, tag=_SESSION_METRIC_TAG, value_text=sid)

def _record_bind_history(con, nid, sid, agent):
    """Append-only record that session `sid` (run by `agent`) was bound to node `nid`.

    Two stores with different jobs:
      * the prop `agent_session.<agent>` is the *live* pointer — one session → one node, and it
        MOVES on rebind, so it always names the node a session is currently on;
      * this log + its two metrics are the *history* — they stay on the node forever, so
        `wl show <id>` / `wl metric ls <id> --tag session` recover every session a node was worked
        under. The bind carries **two separate metrics** on one carrier log: `session` (value =
        the full session id) and `agent` (value = the runtime name — claude / cursor / …, the
        `agent_session.<agent>` prop-key suffix), so each is its own queryable datapoint.

    Written once per (node, session) bind, NOT stamped onto every later log — one row per
    association instead of tagging every write, which is the whole point of the light design."""
    now = _tu.utc_now()
    log_id = Log.insert(con, {
        "node_id": nid, "logged_at": now,
        "body": f"agent session bound · {agent}:{sid[:8]}…",
        "tag": "metric",   # auto metric-carrier log (same convention as `wl metric add`)
    })
    # the session id, as its own metric
    Metric.insert(con, {
        "log_id": log_id, "node_id": nid, "tag": _SESSION_METRIC_TAG,
        "value_num": None, "value_text": sid, "unit": None,
        "note": None, "at": now,
    })
    # the agent runtime name, as its own metric (value = the prop-key suffix)
    Metric.insert(con, {
        "log_id": log_id, "node_id": nid, "tag": _AGENT_METRIC_TAG,
        "value_num": None, "value_text": agent, "unit": None,
        "note": None, "at": now,
    })

def _short(s, n=50):
    """Truncate a title for one-line bind output (plain char count is fine here)."""
    s = s or ""
    return s if len(s) <= n else s[: n - 1] + "…"


_STALE = "💤"          # only the ANOMALY gets a marker; a healthy row wears no badge


def _age_short(ts):
    """Compact "how long ago" for a UTC stamp: 40m / 5h / 12d. Coarse on purpose — the exact minute
    of the last log is noise here; the order of magnitude is the whole signal. Legacy date-only
    stamps (`2026-06-20`, still present in migrated DBs) parse as that day's midnight rather than
    degrading to `—`; the stalest rows are exactly the old ones, so they must keep their number."""
    mins = _tu.age_min(ts)
    if mins is None:
        return "—"
    if mins < 60:
        return f"{mins}m"
    if mins < 60 * 24:
        return f"{mins // 60}h"
    return f"{mins // (60 * 24)}d"


def _stale_marker(it, show):
    """The trailing activity column for one `wl agent ls` row: how long since the node was last
    logged on (`12d`), plus 💤 when that exceeds `--stale-days` — the session is bound but the work
    isn't moving. "" when off. Derived at render time; a *time-varying* signal must never become a
    stored tag, or it's wrong the moment the clock ticks."""
    if not show:
        return ""
    return f"  {_age_short(it['act'])}" + (f" {_STALE}" if it["stale"] else "")


def _agent_ls_row(it, idw, agw, sidlen, plain, indent="", activity=True):
    """Format one `wl agent ls` row. plain → full sid + full title (no truncation); else the full
    sid when it fits (shrunk to `sidlen` with … when tight) + title truncated to one line. `indent`
    prefixes the row (e.g. under a day-group header) and is counted in the title's width budget."""
    idstr = f"#{it['id']}".ljust(idw)
    ag = (it["agent"] + ":").ljust(agw + 1)
    mark = _stale_marker(it, activity)
    if plain:
        return f"{indent}{idstr} ← {ag}{it['sid']} · {it['title']}{mark}"
    sid = it["sid"]
    sid_show = sid if len(sid) <= sidlen else sid[: sidlen - 1] + "…"
    seg = f"{ag}{sid_show}"
    prefix_plain = f"{indent}{idstr} ← {seg} · "
    # the marker rides at the end of the title line, so it eats into the title's width budget
    title = _truncate_log_body(it["title"], indent_cols=_display_width(prefix_plain) + _display_width(mark),
                               full=False)
    return indent + _c(idstr, "id") + " ← " + _c(seg, "meta") + " · " + title + _c(mark, "meta")

def _current_session_id():
    """Session id of the running agent shell. Prefer $WL_SESSION_ID (a session-start hook can
    freeze the official session id under this stable name), then fall back to each registry
    runtime's own env var in order (claude's $CLAUDE_CODE_SESSION_ID, cursor's
    $CURSOR_CONVERSATION_ID, …). None if none — callers fail closed (GPT review)."""
    return _resolve_session_id()

def _agent_need_sid():
    sid = _current_session_id()
    if not sid:
        envs = " / ".join(_session_env_hints())
        die(f"no session id ({envs}) — run inside an agent session")
    return sid

def _agent_set(args, con):
    sid = _agent_need_sid()
    agent = (getattr(args, "agent", None) or _current_agent())
    key = _agent_key(agent)
    nid = args.id
    _require_node(con, nid)
    cur = Prop.query_one(con, node_id=nid, key=key)
    if cur and cur.value != sid:
        out(_c(f"⚠ #{nid} 已被 session {cur.value[:8]}… 绑定,将被覆盖", "later"))
    # Record the history trail unless told not to AND it isn't already recorded — dedup by the
    # actual metric (not "is the prop already set"), so a pair bound before history existed
    # (an early auto-bind, or a --no-record bind) still gets recorded on a later bind.
    do_record = getattr(args, "record", True) and not _has_agent_history(con, nid, sid)
    # one session → one node: drop this sid's live pointer under ANY agent key before re-binding
    Prop.delete(con, key__like=_AGENT_PREFIX + "%", value=sid)
    _upsert_prop(con, nid, key, sid)
    if do_record:
        _record_bind_history(con, nid, sid, agent)   # append-only history trail
    con.commit()
    _invalidate_agent_cache(sid)   # binding changed → integrations re-fetch via `wl agent context`
    _node = Node.get(con, nid)
    title = _node.title if _node else ""
    line = _c("✓", "done") + " " + _c(f"#{nid}", "id") + " ← " + _c(f"{agent}:{sid[:8]}…", "meta") + " · " + _short(title)
    if do_record:
        line += _c("  +history", "meta")
    out(line)
    return

def _is_stale(act, stale_days):
    """Has this node gone quiet? True when its latest log/update (`act`, a UTC stamp) is older than
    `stale_days` days. The bound session may well still be open — what this measures is whether the
    WORK moved, which is the thing worth knowing.

    Both sides of the comparison are LOCAL days (`_tu.days_ago` for the cutoff, `local_day_of` for
    the activity). Deriving the cutoff from the UTC date instead would shift the threshold by a day
    for the hours when the local date runs ahead of (or behind) UTC.

    An unreadable stamp counts as stale, not as fresh. It has to be decided by *parsing*, not by
    comparing strings: a garbage value sorts above any real date (`'not-a-time' > '2026-07-11'`),
    so a string compare would quietly report the most broken row as the most recently worked."""
    if _tu.parse_ts(act) is None:
        return True
    return _tu.local_day_of(act) < _tu.days_ago(stale_days)


@output_format
def _agent_ls(args, con):
    stale_days = getattr(args, "stale_days", AGENT_STALE_DAYS)
    rows = _db.query(con, "prop", cols="node_id, key, value", key__like=_AGENT_PREFIX + "%")
    if not rows:
        return TextRenderable([], lambda: out(_c("(no session bindings)", "meta")))
    # two time axes per binding: `act` = node's latest log/update time (most-recently-worked);
    # `bound` = when this session was bound to the node (latest agent_session bind-history log).
    items = []
    for r in rows:
        nid, sid = r["node_id"], r["value"]
        node = Node.get(con, nid)
        title = node.title if node else "(deleted)"
        # latest REAL work on the node. The bind itself writes a history log, so counting every log
        # would make a freshly-bound node look active forever — exactly the thing this view exists
        # to disprove. Exclude the bind-history carriers; a check-in / metric log still counts.
        last = con.execute(
            "SELECT MAX(l.logged_at) AS m FROM log l WHERE l.node_id = ? AND NOT EXISTS("
            "  SELECT 1 FROM metric mt WHERE mt.log_id = l.id AND mt.tag = ?"
            f") AND l.{_db.ALIVE}", (nid, _SESSION_METRIC_TAG)).fetchone()
        act = (last["m"] if last else None) or (node.created_at if node else "") or ""
        bl = con.execute(
            "SELECT MAX(l.logged_at) AS m FROM log l JOIN metric mt ON mt.log_id = l.id "
            f"WHERE l.node_id = ? AND mt.tag = ? AND mt.value_text = ? AND l.{_db.ALIVE}",
            (nid, _SESSION_METRIC_TAG, sid)).fetchone()
        bound = (bl["m"] if bl else None) or ""
        items.append({"id": nid, "agent": r["key"][len(_AGENT_PREFIX):],
                      "sid": sid, "title": title, "act": act, "bound": bound,
                      "stale": _is_stale(act, stale_days)})
    by = getattr(args, "by", "active")
    # Sorting/grouping takes the LATER of the two stamps, so a session bound to a long-dormant task
    # still sorts to today and survives the row cap — otherwise the binding you just made would fall
    # below the fold, under an ancient date header. The 💤 column keeps telling the truth about the
    # work regardless: `stale` is computed from `act` alone, which never counts the bind.
    keyf = (lambda it: it["bound"] or it["act"]) if by == "bound" else (lambda it: max(it["act"], it["bound"]))
    items.sort(key=keyf, reverse=True)                 # most-recent (by chosen axis) first
    plain = render.is_plain()
    # plain/piped or --all → show all (a script needs the lot); else elide older to avoid flood
    show_all = plain or getattr(args, "all", False)
    shown = items if show_all else items[:_AGENT_LS_CAP]
    hidden = len(items) - len(shown)
    idw = max(len(f"#{it['id']}") for it in shown)
    agw = max(len(it["agent"]) for it in shown)
    # full sid when it fits leaving the title room; shrink uniformly (≥8) when tight (TTY only)
    W = _term_width()
    MIN_TITLE = 16
    sidlen = max(len(it["sid"]) for it in shown)
    if idw + 3 + (agw + 1) + 3 + sidlen + MIN_TITLE > W:
        sidlen = max(8, W - (idw + 3 + (agw + 1) + 3) - MIN_TITLE)
    group = getattr(args, "group", False)
    activity = getattr(args, "activity", True)

    def _render():
        if group:
            today = _tu.today()
            yday = (_tu.today_date() - timedelta(days=1)).isoformat()
            cur = object()
            for it in shown:
                key = keyf(it)
                day = _tu.utc_to_local(key)[:10] if key else "(no date)"
                if day != cur:
                    cur = day
                    lbl = day + (" (today)" if day == today else " (yesterday)" if day == yday else "")
                    out(_c(lbl, "planned"))
                out(_agent_ls_row(it, idw, agw, sidlen, plain, indent="  ", activity=activity))
        else:
            for it in shown:
                out(_agent_ls_row(it, idw, agw, sidlen, plain, activity=activity))
        if hidden > 0:
            out(_c(f"  … +{hidden} older — wl agent ls --all", "meta"))

    return TextRenderable(items, _render)

def _gap_candidates(con):
    """The work that OUGHT to have a session pushing it, as {nid: reason}:

      * `goal` — a still-open target of today's goal: what you said you'd deliver TODAY. Settled
        ones drop out (`_target_settled`), so a recurring target already ticked today isn't flagged.
      * `DOING` — a P0 you've declared you're actively working. Claiming to be on it while nothing
        is pushing it is the real risk signal.

    Deliberately NOT "every open P0": priority is a standing ranking, not a statement that a thing
    is in flight today. That reading sweeps in nearly every open P0 — including calendar-only nodes
    (a weekly sync) that will never have a session — and an alert that always fires is no alert."""
    from .views import _goal_target_rows, _has_active_recurrence
    from ..queries import time_node_by_period, node_type, node_props
    gaps = {}
    for n in Node.query(con, priority="A", status="DOING"):
        # A recurring item is NOT "claimed in flight": `wl tick` never moves the status, so a habit
        # sits at DOING forever. Its "am I keeping up" signal is the check-in, not a bound session —
        # it would otherwise be flagged as unattended every single day.
        if node_type(con, n.id) == "habit" or _has_active_recurrence(con, n.id, _tu.today()):
            continue
        # Nor is a CONTAINER (a project / area): it stays DOING for as long as anything under it is
        # live, and it's pushed through its children — a session binds to a task, not to the bucket
        # the task sits in. Flagging it would fire every day for months.
        if node_props(con, n.id).get(_nt.K_PARA) in ("project", "area"):
            continue
        gaps[n.id] = "DOING"
    day = time_node_by_period(con, "day", _tu.today())
    if day:
        for r in _goal_target_rows(con, day["id"]):
            if not r["done"]:
                gaps[r["id"]] = "goal"     # today's delivery wins the label when a node is both
    return gaps


@output_format
def _agent_gaps(args, con):
    """`wl agent gaps` — the reverse of `wl agent ls`: important work with NO session bound to it.
    The risk list ("is everything that matters actually being pushed?"), which the forward listing
    can't answer: it only ever shows what IS bound."""
    bound = {r["node_id"] for r in _db.query(con, "prop", cols="node_id", key__like=_AGENT_PREFIX + "%")}
    rows = []
    for nid, reason in _gap_candidates(con).items():
        if nid in bound:
            continue
        n = Node.get(con, nid)
        if n:
            rows.append({"id": nid, "title": n.title, "priority": n.priority,
                         "status": n.status or "TODO", "reason": reason})
    # priority first (the DOING P0s are the headline), then id — the Python twin of the project's
    # `_ORDER_BY_PRI_ID` (priority ASC, NULLS LAST, id). NOT sorted by reason: a low-priority goal
    # target must not outrank an in-flight P0 just because its node id happens to be smaller.
    rows.sort(key=lambda r: (r["priority"] is None, r["priority"] or "", r["id"]))

    def _render():
        if not rows:
            out(_c("✓ no gaps — every P0 / today's goal target has a session on it", "done"))
            return
        out(_c(f"⚠ important but no session pushing it ({len(rows)}):", "later"))
        for r in rows:
            n = Node.get(con, r["id"])
            out(_node_line(con, n, indent="  ") + _c(f"  ({r['reason']})", "meta"))

    return TextRenderable(rows, _render)


def _agent_rm(args, con):
    sid = _agent_need_sid()
    n = Prop.delete(con, key__like=_AGENT_PREFIX + "%", value=sid)   # any agent's key
    con.commit()
    _invalidate_agent_cache(sid)   # drop cached binding so the hook stops injecting
    out(_c(f"✓ unbound (session {sid[:8]}…)" if n else f"(session {sid[:8]}… 本来就没绑定)", "meta"))
    return

def _agent_context(args, con):
    # Machine output for integrations (the context hook): a `<node_id>\t<title>` line, or
    # with --hook <runtime> the ready-to-emit hook JSON in that runtime's shape (see the
    # AgentRuntime registry — Claude UserPromptSubmit, Cursor sessionStart, …). Empty when
    # there is nothing to emit. Plain print (not out()) — consumed by scripts; title can
    # contain Rich markup chars like [tag] that out() would mangle.
    sid = _current_session_id()
    hook = getattr(args, "hook", None)
    if hook:
        rt = _agent_runtime(hook)
        print(rt.hook_json(sid, _agent_binding_message(con, sid)))  # noqa: hook/context output is intentionally machine-readable, not suppressed by out()
    else:
        print(_agent_context_line(con, sid))  # noqa: hook/context output is intentionally machine-readable, not suppressed by out()

@output_format
def _agent_show(args, con):
    # bare `wl agent` → show the current session's binding (under whichever agent key it lives)
    sid = _agent_need_sid()
    row = Prop.query_one(con, key__like=_AGENT_PREFIX + "%", value=sid)
    if not row:
        result = {"node_id": None, "title": None, "agent": None, "session_id": sid}
        return TextRenderable(result, lambda: out(_c(f"(session {sid[:8]}… 未绑定任何任务)", "meta")))
    agent = row.key[len(_AGENT_PREFIX):]
    _n = Node.get(con, row.node_id)
    title = _n.title if _n else ""
    idstr = f"#{row.node_id}"
    result = {"node_id": row.node_id, "title": title, "agent": agent, "session_id": sid}

    def _render():
        if render.is_plain():
            out(f"{idstr} ← {agent}:{sid} · {title}")    # plain: full sid + full title, no truncation
        else:
            # interactive: full sid when it fits leaving the title room; shrink uniformly when tight
            base = len(idstr) + len(" ← ") + len(agent) + 1 + len(" · ")
            MIN_TITLE = 16
            sidlen = len(sid)
            if base + sidlen + MIN_TITLE > _term_width():
                sidlen = max(8, _term_width() - base - MIN_TITLE)
            sid_show = sid if len(sid) <= sidlen else sid[:sidlen - 1] + "…"
            seg = f"{agent}:{sid_show}"
            prefix_plain = f"{idstr} ← {seg} · "
            shown = _truncate_log_body(title, indent_cols=_display_width(prefix_plain), full=False)
            out(_c(idstr, "id") + " ← " + _c(seg, "meta") + " · " + shown)

    return TextRenderable(result, _render)

def cmd_agent(args, con):
    """`wl agent` — bind the current agent session to a node.
    wl agent <id> = set · wl agent = show current · wl agent ls = list all · wl agent rm = unbind."""
    # set/ls/rm/context dispatch like every other entity group; bare `wl agent` → show
    return dispatch_group(args, con, "agent_sub",
        {"set": _agent_set, "ls": _agent_ls, "gaps": _agent_gaps, "rm": _agent_rm,
         "context": _agent_context},
        default=_agent_show)

# --- clock entity group: ls / edit / rm (create = start/stop/spent) ---
@output_format
def cmd_clock_ls(args, con):
    """List a node's clock intervals (start → end, duration). Read primitive for clock."""
    _require_node(con, args.id)
    result = Clock.query(con, node_id=args.id, order="id")
    _nid = args.id

    def _render():
        if not result:
            out(_c(f"(#{_nid} has no clock intervals)", "meta"))
        else:
            for r in result:
                st = _tu.utc_to_local(r.start_at)
                en = _tu.utc_to_local(r.end_at) if r.end_at else "(running)"
                dur = _fmt_dur(int((r.elapsed_sec or 0) / 60)) if r.elapsed_sec else ""
                out(_c(f"#C{r.id}", "id") + " " + _c(f"{st} → {en}", "meta") + (" " + _c(dur, "clock") if dur else ""))

    return TextRenderable(result, _render)


@text_renderer("clock_edit")
def _render_clock_edit(result):
    out(_c(f"✓ clock #C{result.clock_id} updated: {result.summary}", "meta"))


@output_format
def cmd_clock_edit(args, con):
    """Edit a clock interval's start / end (recomputes elapsed_sec). Fix a mistimed
    `wl start/stop/spent` entry."""
    row = Clock.get(con, args.clock_id)
    if not row:
        die(f"clock interval #C{args.clock_id} not found")
    changes = {}
    start_at = row.start_at
    end_at = row.end_at
    if args.start is not None:
        try:
            start_at = _resolve_at_ts(args.start)
        except ValueError as e:
            die(f"--start: {e}")
        changes["start_at"] = start_at
    if args.end is not None:
        try:
            end_at = _resolve_at_ts(args.end) if args.end else None
        except ValueError as e:
            die(f"--end: {e}")
        changes["end_at"] = end_at
    if not changes:
        die("nothing to edit (give --start / --end)")
    # recompute elapsed from the resulting start/end when both are present
    if start_at and end_at:
        secs = _tu.elapsed_sec(start_at, end_at)     # signed: negative = end before start (rejected below)
        if secs is not None and secs < 0:
            die(f"end {end_at} is before start {start_at}")
        if secs is not None:
            changes["elapsed_sec"] = secs
    elif "end_at" in changes and end_at is None:
        changes["elapsed_sec"] = None  # --end '' cleared the end → back to running
    Clock.update(con, args.clock_id, changes)
    con.commit()
    r = Clock.get(con, args.clock_id)
    result = ClockEditResult(
        id=r.id, node_id=r.node_id, start_at=r.start_at,
        end_at=r.end_at, elapsed_sec=r.elapsed_sec,
        clock_id=args.clock_id, summary=", ".join(changes),
    )
    return TextRenderable(result, cmd_name="clock_edit")


@text_renderer("clock_rm")
def _render_clock_rm(result):
    out(_c(f"✓ removed {result.count} clock interval(s)", "meta"))


@output_format
def cmd_clock_rm(args, con):
    """Soft-delete a clock interval — remove a wrong `wl spent`/start-stop entry."""
    for cid in args.clock_ids:
        if not Clock.exists(con, id=cid):
            die(f"clock interval #C{cid} not found")
    for cid in args.clock_ids:
        Clock.delete(con, id=cid)
    con.commit()
    result = ClockRmResult(deleted=list(args.clock_ids), count=len(args.clock_ids))
    return TextRenderable(result, cmd_name="clock_rm")


def cmd_clock(args, con):
    """Dispatch `wl clock <ls|edit|rm>` (the metric-style entity group).
    Creating intervals stays with the `start` / `stop` / `spent` composite helpers."""
    return dispatch_group(args, con, "clock_sub",
        {"ls": cmd_clock_ls, "edit": cmd_clock_edit, "rm": cmd_clock_rm},
        usage="usage: wl clock <ls|edit|rm> … (create with start/stop/spent; see `wl clock --help`)")


# --- link entity group: add / ls / rm, default verb `add` ---
@output_format
def cmd_link_ls(args, con):
    """List a node's vault-doc links. Read primitive for link (also shown by `wl show`)."""
    _require_node(con, args.id)
    result = [r.vault_doc for r in Link.query(con, node_id=args.id, order="vault_doc")]
    _nid = args.id

    def _render():
        if not result:
            out(_c(f"(#{_nid} has no links)", "meta"))
        else:
            for doc in result:
                out(_c(f"#{_nid} ", "id") + _c(f"→ [[{doc}]]", "meta"))

    return TextRenderable(result, _render)


def cmd_link_group(args, con):
    """Dispatch `wl link <add|ls|rm>`. `add` is the default verb, so the legacy
    `wl link 42 doc` still works (the parser expands it to `wl link add 42 doc`). `rm` also
    has the top-level shortcut `wl unlink`."""
    return dispatch_group(args, con, "link_sub",
        {"add": cmd_link, "ls": cmd_link_ls, "rm": cmd_unlink},
        usage="usage: wl link <id…> <doc>  |  wl link <add|ls|rm> … (see `wl link --help`)")
