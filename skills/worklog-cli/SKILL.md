---
name: worklog-cli
description: Use wl to read and write tasks, logs, a day, schedules, and metrics. Use when the user says wl, worklog, log progress, show today, list tasks, or apply a batch. Read with wl, not sqlite.
---

# worklog-cli (wl)

`wl` is the execution record: tasks, logs, a day, schedules, and metrics, in one local database. Use it instead of a markdown worklog or a direct SQL read. A markdown file cannot answer what was planned, what is still open, or what happened in a week. SQL drops columns, clips body text, and treats a stored UTC timestamp as a local date.

This skill says which command to run, and the rules that stop a wrong write. It does not copy the manual. The map of what to read is `references/help-index.md`: topic name, then `wl help <topic>`. `wl <cmd> -h` is that command's flags. `wl help --all` is the same topic list on the installed command. Changing `wl` itself: read repo `DESIGN.md`.

## Read by intent

Start with the smallest query that answers the question. Keep IDs and any elision notice. Read full detail when the answer depends on it.

| Need | Run |
|---|---|
| Confirm node identity, state, parent and rough date (`scheduled_date`) | `wl -q ls --ids 42` |
| Read a node description or inspect its associations | `wl -q show 42`. This still includes the description, properties and children and can be large. |
| Discover candidates by intent | `wl -q query "release notes" --limit 5`. Use `find` for keyword matching or if semantic search is unavailable. |
| Find duplicate-title candidates | `wl -q find "release notes" --in title --root 42 --all` (or `--parent 42` for direct children). Log hits include `#L<id>` (`matched_log_ids` in JSON). Older `wl` fallback: `wl -q find … --in title --all` or `wl ls --root 42 --all --limit 0`. |
| See one project's bounded overview | `wl overview 42` (default `--limit 5 --logs 2`; `-o json` for structured counts). Separates direct children, full subtree, and tag-linked workitems, with real node/log IDs. Older `wl` fallback: `wl -q ls --root 42 --all --sort updated --limit 5`. |
| See projects and a few open tasks | `wl -q projects --limit 10`; `wl -q ls --root 42 --status TODO,DOING,WAIT --sort pri --limit 10`. Use `--parent 42` for direct children only. |
| See a day's bounded overview, plan or recap | `wl day yesterday --overview` (full planned/unplanned + check-in counts, goal, top open tasks with `--limit N` / `--limit 0`, recap preview). `wl recap --date yesterday` reads the full recap read-only without creating nodes. Older `wl` fallback: `wl -q day yesterday`. |
| Locate recent logs without their bodies | `wl logs --id 42 --compact --tail 5 --no-body -o json` (latest 5 logs; cannot combine `--tail` with `--limit`/`--offset`). Forward pagination from the earliest logs: `wl logs --id 42 --compact --no-body -o json` (defaults to the earliest 10; paginate with `--limit N --offset M` using `next_offset`, or `--limit 0` for all). Expand one with `wl log show L<id>`. Text: `wl logs --id 42 --tail 5 --no-body`. |
| Read the most recent log in full | `wl logs --id 42 --tail 1 --log-format full --no-brief` |
| Read one known log, including newlines | `wl log show L100` |
| Verify a write | Use the JSON/text receipt's node ID, log ID, and status change (`add`/`log`/`done` `-o json` return IDs and state directly). When extra confirmation is needed, check `wl -q ls --ids 42` or `wl log show L100`. |

## Rules

- **Dedup before `wl add`.** Use `query` to discover candidates and `find --in title --all` for all title matches for the chosen term. Check relevant variants and the complete candidate set within the intended project (`ls --root … --all --limit 0`, filter locally) or schedule window. `agenda` is useful for explicit dates. Check `day` or the node's schedules for recurrences. Search limits and canceled-task filters matter. Zero hits or a top-N result cannot establish that an equivalent task is absent. Compare scope before reusing a task. Check existing dates before rescheduling, since `wl sched <id> <date>` adds a date.
- **Confirm the node before a write.** `wl -q ls --ids <id>` verifies identity. A bare `#NNN` might refer to an external task or PR. Use `wl log show L…` for one log and `wl logs --id <node>` to list. `wl log <node> ls` writes the text `ls`.
- **Dates near now come from wl.** Bare `wl day` is today. Use `today` / `yesterday` / `tomorrow` / `+N` / `-N`. Type `YYYY-MM-DD` only for a fixed date. Text shown to a person still uses `YYYY-MM-DD`.
- **Read and write only through wl.** No `sqlite3` on the DB. A missing query means a new wl command. Oneline output clips body text. Full text: `wl log show L…`, or `wl logs --id … --match … --log-format full`. Node id, title, status, parent, and full `scheduled_date` stay on `wl show` and `wl ls --ids`, including under `-q`. `wl day <date>` says `(no day node)` when there is none. Soft-deleted schedule rows: `wl sched <id> --deleted`. Several nodes and a key prefix: `wl prop ls <id>… --prefix …`.
- **Use brief for scanning.** Agent sessions already use brief for `day`, `ls`, `projects`, `active` and `summary`. `-q` can still produce large output. For log bodies use `--no-brief` and omit `-q` and `--no-body`, even with `--log-format full`.
- **Limit results before formatting.** JSON, JSONL and TOON encode the same fields. Use an explicit `--limit` for a short machine `ls` or `find` list. For recent machine logs, prefer `wl logs --compact --tail 5 --no-body` (latest N; cannot combine `--tail` with `--limit`/`--offset`). For forward pagination from the earliest logs, omit `--tail`: `wl logs --compact --no-body` defaults to the earliest 10 (`--limit 0` for all; paginate with `--limit N --offset M` and `next_offset`), then expand chosen entries with `wl log show L<id>`. `--no-body` skips reading bodies except when combined with `--match`, which still reads bodies to filter and omits them from output. Without `--compact`, legacy `logs -o json` ignores `--tail` and emits the full array. For exact totals or fields, process `wl -o json` locally and send only the needed counts or fields into context.
- **Several nodes go through `wl apply` or `wl import`.** `--dry-run` first. Do not loop `wl add`. Field list: `references/bulk.md`. A clock that is still running is the exception: `wl start` / `wl stop`.
- **Do not `wl reset`** unless asked. Confirm before a delete.

## Commands

| Need | Command |
|---|---|
| Today | `wl day`. Planned means a `sched` or `--recur` hits that day. Do not add a `:planned:` tag |
| One node | `wl show <id>` |
| Add | `wl add "…" -p A -t work --parent N`. Also `--para project`, `--prop type.habit`, `--sched <day>`, `--scheduled <fuzzy>`, `--relation 'related 7'`, `--log`, `--done`, `--link` |
| Progress | `wl log <id> "…"`. A TODO becomes DOING. `--keep-status` skips that. Backfill with `--date` / `--time` |
| Close | `wl done` / `wl wait` / `wl cancel` / `wl reopen`. `done` and `cancel` take `--log`. These close a running clock |
| Check in | `wl tick <id>` or `wl checkin`. A check-in marks that day `[x]` for a habit or a recurring task. The node stays recurring |
| A number | `wl log <id> "…" --metric checkin --metric 'tag value unit' --keep-status`. Later, `wl metric add … --on-log L<id>` (a bare add starts a second log). Reuse the node's unit. `references/metrics.md` |
| Schedule | `wl sched <id> <day>` or `--recur <rule>`. `wl sched stop <id>` ends future hits and keeps history. Fuzzy: `wl defer <id> next-month` |
| Clock | `wl start` / `wl stop` / `wl spent <id> 90m` |
| Goal / recap | Today: `wl goal "…" [ids]` and `wl recap "…"`. Another node: `wl goal set <node> "…" [ids]`. A past day: `wl recap --date <day>` (no text reads it). `wl goal` has no `--date`. Read with `wl goal` or `wl goal ls <node>`. `wl log` does not change a goal. `wl goal 408` writes the text `408` |
| Logs | `wl logs` is the last 7 local days. `--match` with no window searches all history. Full body: `--log-format full` or `wl log show L…`. Edit: `wl relog` / `wl retag` / `wl unlog` |
| Search | `wl query "<text>"` ranks candidates. `wl find <kw>` matches literal text. Both hide CANCELED unless `--show-canceled` |
| Range | `wl ls` / `wl tree` / `wl projects` / `wl summary --week` / `wl changes --week` / `wl hours` |
| Link / tag / prop | `wl link <id> "doc"` (no `.md`). Remove one with `wl unlink <id> "doc"`. `wl tag <id> +work` — not `wl set <id> tags`. Before a new prop key or metric tag: `wl props` / `wl metrics`, then `references/props.md` |
| Relation | `wl relation <id> related\|block\|split <other>`. `wl relation ready <id>`. `wl relation claim <id>` (a claim older than 24h is free) |
| This session | `wl agent <id>` binds it. `wl agent gaps` lists important work with no session. `wl help agent` |

## Write for later retrieval

- **Title** — one short line. Put the object and action first. Add the project, component or scope if it distinguishes the task. Example: `Reduce worklog output for daily reviews`.
- **Description** (`--body`) — stable background, scope and what counts as done. Put the essentials in the first paragraph.
- **Log** — one event or decision. On the first nonempty line, name the action and result. Add the actual blocker or next step if known. Keep details and evidence references below. Example: `Verified daily task counts against the full result. Waiting for review.`
- **Structured fields** — record state, priority, dates and relations through their commands or flags. Use `sched` for a plan and a log for what happened. Use a `family.key` property for a single filterable value and a metric for measurements over time. Avoid flat `type` or `relation` keys.

A vault doc is the archive. The DB is the execution record. `wl link` stores the doc name.

## Where to read

Open `references/help-index.md` to find the topic, then `wl help <topic>` for the page. The index lists the topics that exist. It does not replace them.

Other files here are extra notes, not a second copy of those topics:

- `references/bulk.md` — assembling one `import` / `apply` diff (`wl help bulk`, `wl help apply`, `wl help import`)
- `references/props.md` / `references/metrics.md` — before inventing a prop key or metric tag (`wl help prop`, `wl help metric`)
- `references/features.md` — longer flag notes; the topic page is still `wl help <topic>`
- `references/setup.md` — install this skill, completion, agent hooks (`wl help admin`)
