---
id: dependencies
order: 3
group: about
situation: pin code or binaries a campaign depends on
summary: [dependency.*]: what to declare, `expect`, and what a dependency refusal means
---
# Dependencies

## Declaring them

- When you know of a program the campaign relies on that its `command` does not name (a
  solver that `minizinc` finds through its registry, a binary built from another repo, the
  experiment's own Python project), **declare it** in `[dependency.<name>]`: `git` for a
  source work tree, `file` for a compiled binary (with `git` on its repo), `command` for what
  is chosen at run time (`["minizinc", "--solvers-json"]`, paired with `file` on the
  executable it names). Only declared ones are checked. A Python project run with
  `uv run --frozen` is its work tree: `git` alone.
- Do not ask the user for commit hashes: `build` pins each work tree to the commit checked
  out and logs it. Add `expect` only when the user names a version, as they named it (a tag
  or a hash).

## Dependency refusals

- A refusal at `build` means a work tree is dirty (changes, or untracked files that are not
  ignored) or not at `expect`. Never pass `--allow-dirty` unless the user explicitly accepts
  a campaign that no commit reproduces.
- A refusal at `submit`, `submit --local`, `--at` or `build --extend` means a dependency
  changed since the campaign was built; it lists every one. **Tell the user** which and
  both values; do not check out, rebuild or reinstall anything yourself to make the refusal
  go away, and do not edit `tasks.json`. The remedy is the user's choice: restore the
  recorded version, or `scut build` a new campaign.
- A scheduled run that refused when it fired is `failed`, with the reason in its outcome's
  `error`.
