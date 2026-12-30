---
id: config
order: 2
group: about
situation: write or change a config
summary: the sweep.toml format: variables, inputs, programs and factors; checking it with plan
---
# Writing a config

A config (`sweep.toml`) describes one experiment: which inputs, which programs, which
factor levels. `scut build` turns it into one task per input × program × combination of
levels. Write it so that the arms of the user's comparison differ in exactly what is being
compared, and so that `scut plan` shows that.

```toml
experiment_root = "${here}/experiments"      # campaigns go to <root>/1, <root>/2, ...

[input.cases]                                # [input.<name>], one per input set
arguments = ["dzn", "path|${data}/**/*.dzn"] # a kind, then path|<glob>

[factors]
seed = [1, 2, 3]                             # a list factor: values

[factors.solver]                             # a table factor: named levels
cp-sat = ["--solver", "cp-sat"]
pumpkin = ["--solver", "pumpkin", "--lazy"]

[program.run]
command  = ["uv", "run", "--frozen", "--project", "${here}", "main.py",
            "--seed=${seed}", "${solver}", "--input", "${input}"]
products = ["result.json"]                   # optional

[dependency.main]                            # optional: agent-help dependencies
git = "${here}"

[slurm]                                      # optional for local runs; Slurm needs it, and build refuses without it there
experiment_name = "solver-cmp"
partition = "compute-p2"
account = "my-account"                       # optional; omitted, Slurm charges the default
constraint = "amd"                           # optional: sbatch --constraint (node features)
qos = "normal"                               # optional: sbatch --qos
array_size = 1000                            # optional: tasks per array; leave it unset
max_running = 16                             # optional: tasks at once; GPU campaigns default to 8

[resource_limits]                            # per task; same: optional locally, required for Slurm
time_limit_minutes = 40
cpus = 1
mem_per_cpu = 4000
gpus = 1                                     # optional: GPUs per task; locally only --jobs 1
# (each run's outcome.json then has `gpus`: name and uuid; `scut nodes` lists them)

[postprocess]                                # optional: runs once the campaign has finished
command = ["python3", "report.py", "${summary_json}", "--out", "${postprocess_dir}/results.csv"]
time_limit_minutes = 180                     # required with a command; mem_per_cpu optional
cpus = 1                                     # the job's; summary reads this many at once
summary = true                               # default; false: no summary.json
```

## Variables

- `${name}` that is not a factor is a variable, filled at build from `-Dname=value`, else
  from a value the user typed in an earlier build of that config, else a prompt. Use
  variables for every path on this machine (`${here}`, `${data}`), not literal paths, so
  the user can rebuild elsewhere.
- Substitution is textual, before TOML is read. Inside a string, a value is text; outside
  one, it can supply TOML: `arm = [${arms}]` with `-Darms='"a", "b"'`.
- Only `${name}` is a placeholder: a bare `$` (`$1`, `$HOME`) is literal and needs no
  escape, and comments are never substituted. `$${` is a literal `${`. If `build` asks for
  a variable you did not mean to define, fix the config; do not supply a dummy `-D`.
- Pass `--no-input` so a missing value fails instead of waiting at a prompt (or at the
  full-screen form people get; it never appears with `--no-input` or without a terminal,
  and `-i` is for people only). `build` logs
  `using stored KEY=...` for each remembered value; a remembered value can be one that
  caused an earlier refusal, so check each against what the user intends.

## Inputs

- Each `[input.<name>]` is `[kind, "path|<glob>"]`. `**` recurses. The kind is passed to the
  program as `${kind}`.
- A task's run name is its input's path **relative to the fixed part of the glob** (before
  the first wildcard), without extension, so `"${data}/*/*.dzn"` keeps the subdirectory in
  the name. Two files that differ only in extension (`p1.dzn`, `p1.json`) would share a
  name, and are refused at build: narrow the glob's extension.
- A glob that matches nothing is a warning, and an empty campaign is an error: read the
  task count `build` reports.

## Programs and factors

- `command` is a list of tokens. Nothing runs through a shell; for a pipe or a redirect,
  write a script and run that. Put `${input}` where the program takes its input. Without
  it, the kind and the path are **appended** to the command.
- Every program runs with every combination of factor levels. Use **several programs**
  for different executables. Use **factors** for variations of one: that keeps the
  variations in one place, where they cannot drift apart.
- A **list factor** (`seed = [1, 2]`) gives values, which are substituted inside a token
  (`"--seed=${seed}"`). Levels must be strings, numbers or booleans.
- A **table factor** (`[factors.<name>]`) names each level and gives the tokens it
  stands for, possibly none (`off = []`). Its `${name}` must be a token of its own, and is
  replaced by those tokens. Use it when arms differ in more than one token, or in a flag
  being present, rather than writing one program per cell: a flag missed in one copy of
  twelve is a confound `plan` will not show. Level names become run dir names: letters,
  digits, `_`, `.`, `-`, not starting with `-` or `.`. A level's tokens may use variables,
  not other factors or `${input}`.
- Factors combine in file order, **the last one varying fastest**: put the factor being
  compared last, so that its levels are adjacent in the array, share a submission, and run
  on the same nodes.
- If timings matter and `scut doctor` shows a partition whose nodes have different CPU
  features (e.g. Intel and AMD), set `[slurm] constraint` to one of them, and tell the
  user: a mixed partition can put two inputs on different CPU types even when each
  input's arms share a node pool. After a run, `scut nodes` writes each task's node
  features to `nodes.tsv` and warns if more than one kind was used.
- Leave `[slurm] array_size` unset unless the user asks for it: larger arrays mean later,
  coarser `array.finished` alerts. The cluster's limits cut it anyway; `scut plan` shows the
  arrays it makes.

## Postprocess

- `[postprocess]` is for the script that turns the runs' files into a table, when it takes
  longer than a login node should be asked for: scut runs it as one more job after the last
  task (on Slurm), or after the last task of a local run. Do not start such a script on a
  login node by hand if the config can declare it. See `scut agent-help run`.
- Its `command` is a token list, like a program's, run by the node's `python3` (no
  environment of scut's or the project's). Only it may use `${tasks_json}`,
  `${campaign_dir}`, `${postprocess_dir}` and `${summary_json}`: write output into
  `${postprocess_dir}`, since every run of the hook has a directory of its own.
- Without `[postprocess]`, every campaign still ends with the job, for its `summary.json`:
  every task's `outcome.json` in one file. A script should read that rather than walk the
  run dirs (one file per task is slow on a cluster filesystem), and must not hardcode the
  cluster's paths: the campaign may be finished elsewhere (`scut agent-help postprocess`).
  The job keeps one quota slot; `summary = false` (and no command) turns it off, if the user's quota is tight.

## Checking it

- Build it (over a narrow glob first, if inputs are many), then `scut plan TASKS`. Check
  the task count against inputs × programs × levels, and read the resolved `argv`.
- Read `scut plan TASKS --index N` for one task of **each level** of each table factor,
  and check that the tokens are the ones the user meant.
- Check the `dependencies` lines of `plan` against what the user intends, and report them:
  they say which versions the results come from.
