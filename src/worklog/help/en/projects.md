---
title: projects — list active projects
category: command
see_also: para, tree, summary
---
`wl projects` lists active projects with their subtask counts and most recent activity — a
quick "what am I actually working on?" across areas.

  wl projects
  wl projects -o json   # machine-readable: each project + counts (done/doing/pending/total)

A project (`type.para=project`) is an outcome with an end, usually living under an area (see
`wl help para`). To see a project's subtree use `wl tree --root <id>`; for time-window
progress across projects use `wl summary` / `wl changes`.

`wl overview 42 --limit 5` shows up to five direct DOING or WAIT children in priority
and ID order and up to five recent descendants. Zero shows all. JSON keeps the
`direct_active` array and reports `direct_active_total`, `direct_active_omitted` and
`direct_active_full_cmd`. Expand with `wl ls --parent 42 --status DOING,WAIT --limit 0`.
