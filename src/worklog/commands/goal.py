"""worklog commands: `wl goal` group (goal/set/ls/rm) + `wl recap`.

`goal` (forward) and `summary` (backward recap) are the two reserved-tag logs (`log.tag`):
history-preserving (each write appends, latest = current), a distinct store from props. A goal
is the same `goal` tag at every time level — the node's type (day/week/month/year) is the level.
A goal can carry structured target node ids (priority order), stored as `goal` metrics."""
from __future__ import annotations

import re

from .. import timeutil as _tu
from .. import db_table as _db
from ..models import Log, Metric, Node
from ..queries import (
    _check_ids_exist,
    _node_exists,
    _require_node,
    _latest_typed_log,
    _set_typed_log,
    _RESERVED_LOG_TAGS,
    time_node_by_period,
)
from ..helpers import _resolve_concrete_date, _truncate_log_body
from ..render import _c, die, dispatch_group, out
from .timenodes import _ensure_day, _ensure_today_day
from .views import _goal_progress, _emit_goal_targets, _goal_text
from .output import output_format, TextRenderable, text_renderer
from .dtos import GoalSetTargetsResult, RecapDiffEntry, RecapDiffResult


_GOAL_ID_MENTION = re.compile(r"(?:WL)?#(\d+)")


def _mentioned_goal_ids(con, body, already):
    """Live node ids NAMED in a goal's prose (`#42` / `WL#42`) that aren't already supplied as
    structured targets — for a *hint only* (we never parse them into storage; that's too fragile).
    Skips `PR#42` / `ABC#42` (a `#` glued to an alnum char) and dead ids. Order-preserving, deduped."""
    found, seen = [], set()
    excl = set(already or ())
    for m in _GOAL_ID_MENTION.finditer(body or ""):
        if m.start() > 0 and body[m.start() - 1].isalnum():
            continue   # PR#42 / ABC#42 — not a node ref
        i = int(m.group(1))
        if i in seen or i in excl:
            continue
        seen.add(i)
        if _node_exists(con, i):
            found.append(i)
    return found


def _set_goal_targets(con, node_id, ids):
    """SET a node's CURRENT (latest) goal's structured targets to exactly `ids` (priority order) —
    the 'I wrote the whole goal as text, now attach its ids' shortcut: no new log, no re-typing.
    REPLACES any existing targets on that goal log (the text is the complete goal, so the ids are
    the complete set, not an append). Errors if the node has no goal yet."""
    row = Log.query_one(con, node_id=node_id, tag="goal", order="id DESC")
    if not row:
        die(f'#{node_id} has no goal yet — write one first (wl goal "...")')
    _check_ids_exist(con, ids)
    want = []
    for i in ids:        # dedupe, preserve priority order
        if i not in want:
            want.append(i)
    current = [int(r.value_num) for r in Metric.query(con, log_id=row.id, tag="goal") if r.value_num is not None]
    shown = " ".join("#" + str(i) for i in want)
    if current == want:
        return _c(f"= #{node_id} goal targets already {shown}", "meta")
    for r in Metric.query(con, log_id=row.id, tag="goal"):
        Metric.delete(con, id=r.id)   # replace: clear the old set first
    for i in want:
        Metric.insert(con, {"log_id": row.id, "node_id": node_id, "tag": "goal",
                            "value_num": i, "at": _tu.utc_now()})
    con.commit()
    return _c(f"✓ #{node_id} goal targets: {shown}", "meta")


def _goal_id_hint(con, body, already, set_stem, full_stem):
    """After writing a goal, nudge toward structured target nodes (so every goal links to the
    tasks it delivers). `already` is the structured ids set THIS write (empty if none).
      • prose NAMES live ids not yet structured → offer two ready-to-run lines: `set_stem` sets
        them on the goal now (no re-typing), `full_stem` is the one-shot form for next time.
      • goal ended up with NO targets at all → a one-line nudge with the `--ids` command template.
    No-op only when the goal already has structured targets."""
    ids = _mentioned_goal_ids(con, body, already)
    if ids:
        shown = " ".join(f"#{i}" for i in ids)
        tail = " ".join(str(i) for i in ids)
        out(_c(f"  💡 {shown} in the text aren't structured targets yet — set them on this goal:", "meta"))
        out(f"  {set_stem} {tail}")
        out(_c("  (or include them inline next time:)", "meta"))
        out(_c(f"  {full_stem} {tail}"))
    elif not already:
        out(_c("  💡 no target nodes — link the goal to the tasks it delivers (priority order):", "meta"))
        out(f"  {set_stem} <id…>")


@text_renderer("goal_rm")
def _render_goal_rm(result):
    nid = result["node_id"]
    field = result["field"]
    n = result["cleared"]
    msg = _c(f"✓ #{nid} {field} cleared ({n} log(s))" if n else f"(#{nid} has no {field})", "meta")
    out(msg)


@output_format
def cmd_goal(args, con):
    """The default (bare) form of `wl goal`: read/write TODAY's goal. `wl goal` reads; `wl goal
    'text' [ids]` writes (today's day-node auto-created). Stored as a tag=goal log (history-
    preserving): each write appends, latest is current. Trailing ids (priority order) are the
    goal's target nodes, stored as `goal` metrics. `wl goal set/ls/rm` reach any node."""
    nid = _ensure_today_day(con)
    text = getattr(args, "text", None)
    if not text:
        row = _latest_typed_log(con, nid, "goal")
        if not (row and row.body):
            return TextRenderable(None, lambda: out(_c("(no goal set for today)", "meta")))
        _body = row.body
        _progress = _goal_progress(con, nid, _body)
        result = {"body": _body, "logged_at": row.logged_at}
        return TextRenderable(result, lambda: (
            out(_goal_text(_body) + _c(_progress, "meta")) or _emit_goal_targets(con, nid)
        ))
    goals = getattr(args, "goals", None) or []
    if goals:
        _check_ids_exist(con, goals)
    log_id = _set_typed_log(con, nid, "goal", text, goals=goals)
    con.commit()
    at = Log.get(con, log_id).logged_at
    extra = ("  [" + ", ".join(f"#{i}" for i in goals) + "]") if goals else ""
    _msg = _c(f"✓ today's goal: {text}{extra}", "meta")
    _set_stem = f"wl goal set {nid} --ids"
    _full_stem = f'wl goal "{text}"'
    result = {"node_id": nid, "body": text, "logged_at": at, "goals": goals}

    def _render():
        out(_msg)
        _goal_id_hint(con, text, goals, _set_stem, _full_stem)

    return TextRenderable(result, _render)


@output_format
def cmd_summary_prop(args, con):
    """`wl recap` — read/write a day's end-of-day summary (default today; --date for a past day).
    Stored as a tag=summary log; each write appends a new log (history kept), and the log's
    own logged_at is the 'written at' time used to detect changes added after the recap."""
    from datetime import date as _date
    target = getattr(args, "date", None)
    if target:
        try:
            iso = _resolve_concrete_date(target)
        except ValueError as e:
            die(f"bad --date '{target}': {e}")
        d = _date.fromisoformat(iso)
        label = iso
    else:
        d = _tu.today_date()
        label = "today"
    if getattr(args, "diff", False):
        day = time_node_by_period(con, "day", d.isoformat())
        if not day:
            return TextRenderable(RecapDiffResult(recap_at=None, changes=[]),
                                  lambda: out(_c(f"(no recap for {label} — nothing to diff)", "meta")))
        return _recap_diff(con, day["id"], d.isoformat(), label)
    if not args.text:
        day = time_node_by_period(con, "day", d.isoformat())
        if not day:
            return TextRenderable(None, lambda: out(_c(f"(no summary set for {label})", "meta")))
        row = _latest_typed_log(con, day["id"], "summary")
        if not row or not row.body:
            return TextRenderable(None, lambda: out(_c(f"(no summary set for {label})", "meta")))
        at = row.logged_at
        result = {"body": row.body, "logged_at": at}
        _body = row.body
        _when = _tu.utc_to_local(at)[:16] + " local" if at else ""
        _suffix = _c(f"  (written at {_when})", "meta") if _when else ""
        return TextRenderable(result, lambda: out(_goal_text(_body) + _suffix))
    nid = _ensure_day(con, d)
    log_id = _set_typed_log(con, nid, "summary", args.text)
    con.commit()
    at = Log.get(con, log_id).logged_at
    _when = _tu.utc_to_local(at)[:16] + " local" if at else ""
    _msg = _c(f"✓ {label}'s summary (written at {_when}): {args.text}", "meta")
    result = {"node_id": nid, "body": args.text, "logged_at": at}
    return TextRenderable(result, lambda: out(_msg))


def _recap_diff(con, nid, day_iso, label):
    """`wl recap --diff`: list the plain-note logs added that day AFTER the recap was
    written — the same set `wl day`'s '⚠ N change(s) after recap' counts (tag IS NULL,
    logged_at > the summary's write time), minus metric-carrier logs (checkin / tick /
    `metric add`), which are tracking noise, not missed prose. Lets you judge whether real
    content was logged after recapping (rewrite) vs only cross-day status/clock churn (skip).
    Returns structured data (for -o json callers)."""
    row = _latest_typed_log(con, nid, "summary")
    if not row or not row.body:
        return TextRenderable(RecapDiffResult(recap_at=None, changes=[]),
                              lambda: out(_c(f"(no recap for {label} — nothing to diff)", "meta")))
    at = row.logged_at
    when = _tu.utc_to_local(at)[5:16] if at else "?"
    rows = con.execute(
        f"SELECT id, node_id, logged_at, body FROM log l "
        f"WHERE l.logged_at > ? AND {_tu.local_day_sql('l.logged_at')} = ? "
        f"AND l.tag IS NULL AND l.{_db.ALIVE} "
        f"AND NOT EXISTS (SELECT 1 FROM metric m WHERE m.log_id = l.id AND m.{_db.ALIVE}) "
        f"ORDER BY l.logged_at, l.id",
        (at, day_iso),
    ).fetchall()
    if not rows:
        return TextRenderable(RecapDiffResult(recap_at=at, changes=[]),
                              lambda: out(_c(f"(no changes after {label}'s recap, written {when})", "meta")))
    render_lines = []
    render_lines.append(_c(f"{len(rows)} change(s) after {label}'s recap (written {when}) — judge: real content → rewrite via wl recap; only churn → skip", "doing"))
    result_rows = []
    for r in rows:
        node = Node.get(con, r["node_id"])
        title = node.title if node else "?"
        body = _truncate_log_body(r["body"], 0)
        render_lines.append("  " + _c(f"#L{r['id']}", "id") + " "
                            + _c(f"[{_tu.utc_to_local(r['logged_at'])[11:16]}]", "meta") + " "
                            + _c(f"#{r['node_id']} '{title}'", "meta") + ": " + _goal_text(body))
        result_rows.append(RecapDiffEntry(log_id=r["id"], node_id=r["node_id"], title=title,
                                          logged_at=r["logged_at"], body=r["body"]))
    return TextRenderable(RecapDiffResult(recap_at=at, changes=result_rows),
                          lambda: [out(line) for line in render_lines])


# --- goal group: set / ls / rm for the reserved-tag logs (goal / summary) on ANY node.
# `wl set <node> <key>` routes here as a documented shortcut (parallel to `wl set` → `wl prop
# set`); bare `wl goal` / `wl recap` are the today-auto shortcuts. ---
@output_format
def cmd_goal_set(args, con):
    """Set a goal (or summary, via --summary) on a node — the create/update verb of the goal
    group. Each write appends a reserved-tag log (history kept; latest is current). `--ids`
    instead sets the existing goal's structured targets. Also reachable as `wl set <node> <key>`."""
    _require_node(con, args.id)
    set_ids = getattr(args, "ids", None)
    if set_ids:                   # set the node's existing goal targets (no new log, no text)
        if args.value:
            die("give a goal text OR --ids <ids>, not both")
        target_msg = _set_goal_targets(con, args.id, set_ids)
        return TextRenderable(GoalSetTargetsResult(node_id=args.id, targets=set_ids),
                              lambda: out(target_msg))
    if not args.value:
        die('need a goal/summary text (or --ids <ids> to set targets on the current goal)')
    field = "summary" if getattr(args, "summary", False) else "goal"
    goals = getattr(args, "goals", None) or []
    if goals:
        if field != "goal":
            die("target node ids only apply to a goal, not --summary")
        _check_ids_exist(con, goals)
    log_id = _set_typed_log(con, args.id, field, args.value, goals=goals)
    con.commit()
    at = Log.get(con, log_id).logged_at
    extra = ("  [" + ", ".join(f"#{i}" for i in goals) + "]") if goals else ""
    result = {"node_id": args.id, "field": field, "log_id": log_id, "body": args.value, "logged_at": at}
    _msg = _c(f"✓ #{args.id} {field} (logged at {at}): {args.value}{extra}", "meta")
    _nid, _val, _gs = args.id, args.value, goals

    def _render():
        out(_msg)
        if field == "goal":
            _goal_id_hint(con, _val, _gs,
                          f"wl goal set {_nid} --ids", f'wl goal set {_nid} "{_val}"')

    return TextRenderable(result, _render)


@output_format
def cmd_goal_ls(args, con):
    """List a node's reserved-tag logs (current goal / summary) — the read verb of the goal group.
    Each shows its latest typed log (the current value)."""
    _require_node(con, args.id)
    result = {}
    for field in _RESERVED_LOG_TAGS:
        row = _latest_typed_log(con, args.id, field)
        if row and row.body:
            result[field] = {"body": row.body, "logged_at": row.logged_at}
    _nid = args.id

    def _render():
        for field in _RESERVED_LOG_TAGS:
            if field in result:
                out(_c(f"  #{_nid} {field}", "id") + _c(": ", "meta") + _goal_text(result[field]["body"]))
                if field == "goal":
                    _emit_goal_targets(con, _nid, indent="       ")
        if not result:
            out(_c(f"#{_nid} has no goal / summary", "meta"))

    return TextRenderable(result, _render)


@output_format
def cmd_goal_rm(args, con):
    """Clear a node's goal (or summary, via --summary) — the delete verb of the goal group.
    Soft-deletes the field's typed logs (reversible). Also reachable as `wl unset <node> <key>`."""
    _require_node(con, args.id)
    field = "summary" if getattr(args, "summary", False) else "goal"
    n = Log.delete(con, node_id=args.id, tag=field)
    con.commit()
    result = {"node_id": args.id, "field": field, "cleared": n}
    return TextRenderable(result, cmd_name="goal_rm")


def cmd_goal_group(args, con):
    """Dispatch `wl goal` — bare (or the `today` default verb) reads/writes today's goal via
    cmd_goal; `set`/`ls`/`rm` reach any node's reserved-tag logs (goal / summary)."""
    return dispatch_group(args, con, "goal_sub",
        {"today": cmd_goal, "set": cmd_goal_set, "ls": cmd_goal_ls, "rm": cmd_goal_rm},
        default=cmd_goal)
