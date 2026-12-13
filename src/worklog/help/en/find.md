---
title: find — full-text search
category: command
see_also: ls, tree
---
`wl find "<text>"` searches across titles, log bodies, tags, props, and links, and lists the
nodes that match anywhere. By default `%` and `_` match literally. Use `--wildcards`
for the previous SQL LIKE behavior (`%` matches any sequence and `_` one character).
`--root ID` searches descendants. `--parent ID` searches direct children.
Together they search the intersection.

  wl find backup               # any node mentioning "backup"
  wl find "stale token"        # phrase
  wl find anthropic --limit 0  # no cap (default shows the first 20)
  wl find skill --in title,tag # restrict to certain fields (default: all)

  wl find backup --in log --log-limit 2 -o json
  wl find backup --in log --log-limit 2 --log-offset 2 -o json

`--limit` applies to nodes. By default each node includes all matching log IDs or text
previews. `--log-limit N` pages each node independently in ascending log ID order.
Zero removes the cap. For log hits, JSON keeps `matched_log_ids` and adds
`matched_log_total`, `matched_log_omitted` (outside this page) and `matched_log_next_offset`.
Repeat the search with that `--log-offset` until null. Use `wl log show L42` for a full entry.

Use it when `wl query` cannot run, for example a missing library. An empty `wl query` result is not this case. For a structured list with sorting/filters
use `wl ls`; for the raw log stream in a time window use `wl logs`.

Tip: before creating a new task/log, `wl query` first. Use `wl find` only when that command cannot run. Merge into an existing node instead
of duplicating it.
