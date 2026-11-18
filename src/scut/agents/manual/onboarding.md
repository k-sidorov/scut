# Operating scut: instructions for an AI agent

You are driving `scut` on someone's behalf. Experiments are long and expensive, and
you will often not be the session that sees one finish. The rules below make your
actions verifiable and resumable.

## Always

- Pass `--json` to `build`, `submit --local`, `status`, `collect`, `schedule list`,
  `schedule cancel` and `alerts`. Stdout is
  then exactly one JSON object and logs go to stderr. On a refusal the object is
  `{"error": ..., "remedy": ...}` and the exit code is 1. Act on `remedy`; do not try
  to work around the refusal.
- Run `scut plan` before running anything. Read the resolved `argv` and check that it
  runs what the user asked for.
- After scheduling, **read `scheduled_for` back and tell the user**. `--at 22:00`
  means the *next* 22:00, which may be tomorrow.

## How scut works

A config (`sweep.toml`) names inputs, programs and factor levels. `scut build` turns it into
a campaign: a numbered directory with `tasks.json`, one task per input × program × level
combination, in an order that keeps the arms of a comparison together. `scut submit` (or
`submit --local`) runs the tasks; each leaves a run directory with its output, an events
file and an `outcome.json`. `scut status` counts them, and `scut collect` gathers the files
they produced.
