---
id: alerts
order: 7
group: happened
situation: an alert appeared in a banner
summary: the alert store, acknowledging, muting, ~/.config/scut, every kind of alert
---
# Alerts

scut records what happened while nobody was watching as alerts, in a per-user store
(`~/.local/state/scut/alerts/`). Each has an `id`, a `kind`, a `severity` (`info`,
`warning`, `error`), a one-line `subject` (`<experiment>#<version>: <what happened>`), a
`detail` object, and, when it concerns one, its `campaign` (`tasks_path`, ...).

- **When you pick up a session, run `scut alerts --json`** (`{"alerts": [...]}`, the
  unacknowledged ones) and report them before doing anything else. Every command also
  prints them on stderr; read it.
- Acknowledge (`scut alerts ack ID --json`) only alerts you have reported to the user, or
  that they told you to clear. Never `--all` on your own: other campaigns' alerts are in
  the same store.
- Pushing alerts (desktop, mail, webhooks, a command) is set up in
  `~/.config/scut/alerts.toml`. **Everything under `~/.config/scut` is the user's, and
  holds secrets** (webhook URLs, in the file or in the `url_file`s it names). Do not read,
  print, create or edit anything there, even when asked to debug alerts: ask the user what
  it sets up, and suggest changes for them to make. After they change it,
  `scut alerts test --json` checks every channel (`channels`) and says what else to fix
  (`advice`); it pushes a test alert, so run it only when they ask.
- If `scut agent-help` ends with **"Tell the user, before anything else"** (`tell_the_user`
  with `--json`), relay it to the user first. It recommends settings that stop you reading
  `~/.config/scut`; never add them yourself. A harness other than Claude Code gets no such
  note: if yours can deny you a directory, recommend that the user deny `~/.config/scut`.
- `scut alerts show ID --json` gives one alert in full, with `means`, what its kind means.
  `scut alerts kinds --json` gives the table below.
- **Mute a campaign nobody needs to hear about**: a smoke test, or a throwaway run you
  start on your own (overnight, say). `scut alerts mute [TASKS_PATH] --json` before you
  submit it; its alerts are then recorded (`"muted": true`, still in `scut alerts`) but
  pushed on no channel, not shown in the banner, and Slurm sends no job mail for its
  arrays. It works the same locally and on Slurm, and `scut status --json` says
  `"muted"`. Never mute a campaign the user started, or unmute one, without asking;
  `scut alerts unmute` affects only alerts emitted after it.

- No `campaign.started` yet, long after `scut submit`, means the arrays are still queued
  (`squeue`, or `scut status`): not a fault in itself. It is `info`, so it reaches a channel
  only if the user set `min_severity = "info"`. A local run has none: it starts at once.
- An `array.finished` alert whose `failed_by_host` piles up on one node points at a broken
  node, not a flaky program: report the node to the user.

| kind                   | severity  | means |
| ---------------------- | --------- | ----- |
| `campaign.started`     | `info`    | the first task of a Slurm campaign has started running on a node |
| `campaign.finished`    | `info`, or `warning` if a task failed or was not produced | nothing is `pending` or `submitted` any more |
| `array.finished`       | `info`, or `warning` if a task failed | every task of one Slurm array has finished; `detail` counts failures per node (`failed_by_host`) |
| `wrapper.unstarted`    | `error`   | a task's wrapper never started on its node (the interpreter recorded at build does not run there); sent once per campaign and interpreter |
| `campaign.halted`      | `error`   | a dependency changed under a running campaign |
| `schedule.done`        | `info`    | a timed local run finished cleanly |
| `schedule.failed`      | `error`   | a timed local run ran and tasks failed, or it refused to start (see its `detail.error`) |
| `schedule.interrupted` | `warning` | a timed local run was cut off by `--until` or a signal; its tasks are `pending` again |
| `schedule.halted`      | `error`   | a timed local run was stopped by a dependency change |
| `schedule.missed`      | `warning` | a timed local run started too late and was skipped, or its timer never fired |
| `schedule.lost`        | `error`   | a timed local run started and never recorded an end (reboot, OOM) |
| `postprocess.finished` | `info`, or `warning` if `detail.oom` is not empty | the postprocess hook succeeded; its output is in `detail.directory`; `detail.oom` lists tasks that exited 0 although Slurm ended a step of their job `OUT_OF_MEMORY` (then it is a warning, and a hook with no command sends it only for that) |
| `postprocess.failed`   | `error`   | the postprocess hook exited nonzero or was killed (the time limit, `scancel`); see `detail.directory`; `detail.oom` is as for `postprocess.finished` |
