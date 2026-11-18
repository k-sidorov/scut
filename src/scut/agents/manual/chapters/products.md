---
id: products
order: 4
group: about
situation: collect products, or add inputs to a campaign
summary: products and `produced`, `scut collect`, `scut build --extend`
---
# Products, extending, collecting

- When the user cares about an output file, list it in `products` (paths relative to the
  run dir). A task is then `produced` only if it exited 0, was not signalled, and left every
  product non-empty, which `status` and `collect` report.
- `produced` is a field next to `status`: `done` alone means only "exit 0". Report
  `produced` counts from `scut status --json` (`{counts, produced}`) when the user cares
  about outputs.
- `scut collect TASKS --product NAME --into DIR [--suffix .ext] --json` places the produced
  files under unique names. Run it as often as you like, including while the campaign
  runs. Report `not_produced`, the inputs that never made it, so the denominator stays
  honest. A refusal means a collected file would change; pass `--replace` only if the user
  agrees that whoever consumed the old file is fine.
- `scut build CONFIG -D... --extend TASKS --json` adds new inputs to an existing campaign
  and returns `{added, total}`. Use the **same** `-D` values as the original build, except
  those that only widen an input glob. A refusal names the first task that would change.
  Do not work around it with a fresh build unless the user wants a separate campaign.
  Never add `--allow-new-arms` without asking: it puts new factor levels on a different
  schedule from the old ones.
- Pass every `-D` explicitly when you extend, and do not rely on stored values: a stale
  one changes the tasks.
