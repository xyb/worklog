---
title: logs — the flat log stream across nodes
category: command
see_also: log, day, find, window, output
---
`wl logs` lists log entries as a flat, time-ordered stream (task title + one line per log) —
the cross-cutting view of progress, vs `wl day`'s single structured day or `wl log`'s
single-node history.

  wl logs today / yesterday / week / recent   # presets
  wl logs --id 42 43 --tail 5                  # last 5 for one or more tasks
  wl logs --match "shipped"                    # body substring; all history unless a window is set
  wl logs --id 42 --log-format full            # full title, tag, and body; newlines kept
  wl logs --since 2026-06-01 --by-task         # aggregate by task
  wl logs --group day --by project             # group by day → project → task
  wl logs -d 2026-06-01                         # a single day (also --date)
  wl logs --id 42 -o json                       # legacy machine-readable array of all matching rows
  wl logs --id 42 --compact --no-body -o json   # bounded machine output (default 10, no body; --limit 0 for all)
  wl logs --id 42 --compact --tail 5 --no-body -o json  # latest 5 logs without bodies
  wl logs --id 42 --compact --limit 10 --offset 10 -o json  # next page using next_offset
  wl log show L282 L283                         # one or more logs, full body, newlines kept

Defaults to the last 7 days to avoid flooding; widen with the window flags (`wl help window`).
`--id` or `--match` with no window searches all history. The window is the **local** calendar
day of each log, not the stored UTC date.
`-o json` emits the matching log rows (id / node_id / logged_at / tag / body / node_title) as a
JSON array, ignoring the text grouping/tail flags — for scripts and `jq`. Add `--compact` for
bounded machine/text output: defaults to 10 logs (`--limit 0` for all), returns `total`, `shown`,
`omitted`, `offset`, `next_offset`, and per-item `full_cmd` (`wl log show L<id>`). Pair with
`--no-body` first to skip reading bodies (when combined with `--match`, bodies are still read for
matching and omitted from output), paginate forward with `--limit` / `--offset`, or use
`--tail N` alone for the latest N entries (cannot combine with `--limit` or `--offset`).
`logged_at` is local time to the second, the same instant the text view prints. `--log-format full`
does not clip the title, prints the tag (`note` when the log has none), and keeps newlines in the body.

`--compact` returns a flat page across tasks. Omit it for `--by-task` or `--group day`.
