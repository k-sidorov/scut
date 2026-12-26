"""``scut`` -- the command line.

Verbs, in the order a campaign uses them::

    scut build  sweep.toml -Dproject_dir=$PWD    # config -> a numbered tasks.json
    scut plan                                    # what it will run, without running it
    scut submit                                  # into the queue, within quota
    scut status                                  # how far along
    scut view                                    # the same, full-screen and live
    scut collect --into corpus/                  # produced files, uniquely named
    scut nodes                                   # which node ran what
    scut replay --root experiments/latest        # re-parse captured output

    scut submit --local --at 22:00 --until 07:30 --jobs 8   # here, later
    scut build sweep.toml --extend experiments/3/tasks.json # more inputs, same campaign
    scut schedule list                           # what is scheduled, and how it went
    scut alerts                                  # what happened while nobody watched
    scut agent-help                              # the operating manual for agents
    scut doctor [--todo]                         # what scut infers about this machine

``plan``/``submit``/``status``/``view``/``nodes``/``collect`` default to
``<experiment_root>/latest/tasks.json`` when given no path, because that is the
one you almost always mean.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import textwrap
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeAlias

from loguru import logger

from scut import __version__, clock, config, dependencies, halt, host, nodes, version
from scut import tasks as tasks_mod
from scut import variables as variables_mod
from scut.config import Refusal, ScutError
from scut.model import Config, TasksFile, WrapperInvocation
from scut.submit import local, slurm
from scut.systemd import DEFAULT_GRACE

from . import prompt

if TYPE_CHECKING:
    Subcommands: TypeAlias = argparse._SubParsersAction[argparse.ArgumentParser]


def _setup_logging(verbose: bool) -> None:
    logger.remove()
    logger.add(sys.stderr, level="DEBUG" if verbose else "INFO")


def _default_tasks_path(explicit: str | Path | None) -> Path:
    if explicit:
        return Path(explicit)
    for candidate in (
        Path("experiments/latest/tasks.json"),
        Path("latest/tasks.json"),
        Path("tasks.json"),
    ):
        if candidate.exists():
            return candidate
    raise ScutError(
        "no tasks.json given and none found at experiments/latest/tasks.json — "
        "pass the path explicitly, or run `scut build` first"
    )


def _source_commit() -> str | None:
    """``git describe`` of the checkout scut is imported from, or ``None``.

    In an editable checkout (``uv run scut`` on a branch) ``__version__`` is
    frozen at the last ``uv sync`` and goes stale as commits land; this is the
    ground truth for what code built a campaign.  An installed (non-editable)
    scut is not a work tree, and its ``__version__`` is already exact.
    """
    pkg = Path(__file__).resolve().parent.parent  # src/scut, not src/scut/cli

    def git(*argv: str) -> str | None:
        try:
            done = subprocess.run(
                ["git", "-C", str(pkg), *argv], capture_output=True, text=True, check=False
            )
        except FileNotFoundError:  # no git on this machine
            return None
        return done.stdout.strip() if done.returncode == 0 else None

    toplevel = git("rev-parse", "--show-toplevel")
    # Installed inside *someone else's* repo (a project .venv): their commit,
    # not ours, so record nothing rather than something wrong.
    if toplevel is None or Path(toplevel).resolve() / "src" / "scut" != pkg:
        return None
    return git("describe", "--tags", "--dirty", "--always")


def cmd_build(args: argparse.Namespace) -> int:
    if args.interactive and args.no_input:
        raise Refusal("-i shows a form and --no-input forbids asking; give one or the other")
    loaded = _from_form(args)
    if loaded is None:
        loaded = config.load(
            args.config,
            args.defines,
            ask=None if args.no_input else prompt.ask,
            forget=tuple(args.forget),
            reprompt=args.reprompt,
        )
    # What was typed is stored unless the build failed with an error.  A typo
    # that globbed 0 files is a ScutError and is not kept; a refusal (a dirty
    # dependency, an extension that would change a task) declines values that
    # were good enough to get that far, and retyping all of them to fix the
    # one that was wrong is what `--reprompt` with defaults is for.
    try:
        _build(args, loaded.config, loaded.variables, loaded.sources)
    except Refusal:
        variables_mod.save_stored(args.config, loaded.prompted, refused=True)
        raise
    variables_mod.save_stored(args.config, loaded.prompted)
    return 0


def _from_form(args: argparse.Namespace) -> config.Loaded | None:
    """The build form (`scut.tui.form`), when it applies; None means: use the prompts.

    It applies in a terminal, with the tui extra, when values are missing or
    ``-i`` asks for it.  If it cannot start, the line prompts take over.
    """
    if args.no_input:
        return None
    plan = config.Plan.resolve(
        args.config, args.defines, forget=tuple(args.forget), reprompt=args.reprompt
    )
    if not (plan.missing() or args.interactive):
        return None
    try:
        from scut.tui import form
    except ImportError:
        if args.interactive:
            logger.warning("-i needs the tui extra (Textual); asking at the prompt instead")
        return None
    if not form.available():
        return None
    try:
        typed = form.ask(
            plan,
            title=f"scut build {args.config.name}: values for its ${{variables}}",
            allow_dirty=args.allow_dirty,
        )
    except Exception as e:  # the form is a convenience: never let it block a build
        logger.warning(f"the build form failed ({e!r}); asking at the prompt instead")
        return None
    if typed is None:
        raise ScutError("aborted in the form; nothing was stored")
    plan.log_caveats()
    loaded = plan.apply(typed)
    # In the scrollback, whatever the terminal does with the form: what was used,
    # and the command that does the same without asking.
    for name, value in loaded.variables.items():
        print(f"  {name:<14s} {loaded.sources[name]:<7s} {value}", file=sys.stderr)
    print(f"  equivalent: {_equivalent(args, loaded.variables)}", file=sys.stderr)
    return loaded


def _equivalent(args: argparse.Namespace, variables: dict[str, str]) -> str:
    """``scut build ...`` with every value as a ``-D``: rerunning it asks nothing."""
    import shlex

    argv = ["scut", "build", str(args.config), *(f"-D{k}={v}" for k, v in variables.items())]
    if args.extend:
        argv += ["--extend", str(args.extend)]
    argv += [
        f for f in ("--allow-new-arms", "--allow-dirty") if getattr(args, f[2:].replace("-", "_"))
    ]
    return shlex.join(argv)


def _build(
    args: argparse.Namespace,
    cfg: Config,
    variables: dict[str, str],
    sources: dict[str, str],
) -> None:
    if args.extend:
        from scut import extend

        if args.allow_dirty:
            raise Refusal(
                "--allow-dirty only applies to a new campaign",
                "an extension runs against the campaign's recorded dependencies, as they are",
            )

        result = extend.extend(
            args.extend,
            cfg,
            variables,
            args.config,
            variable_sources=sources,
            allow_new_arms=args.allow_new_arms,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        logger.success(
            f"added {result['added']} task(s) to {result['tasks_path']} ({result['total']} in all)"
        )
        return
    if args.allow_new_arms:
        raise Refusal("--allow-new-arms only applies with --extend")

    # On a Slurm host the campaign can only ever be submitted, so a missing
    # table is refused now rather than at `submit`, where the fix is a rebuild.
    # Elsewhere (a laptop, local runs) the tables are optional; `submit` on a
    # cluster still checks them, for a campaign built elsewhere.
    if host.has_slurm():
        missing = slurm.missing_keys(cfg.slurm, cfg.resource_limits)
        if missing:
            raise Refusal(
                f"{args.config} has no {', '.join(missing)}, which a campaign "
                f"built on a Slurm machine needs",
                f"add {'them' if len(missing) > 1 else 'it'} to {args.config} "
                f"and run `scut build` again",
            )

    # Before the numbered dir exists: a refused pin leaves nothing behind.
    deps = dependencies.record(cfg.dependencies, allow_dirty=args.allow_dirty)
    experiment_root = Path(cfg.experiment_root)
    experiment_root.mkdir(parents=True, exist_ok=True)
    version_dir = version.next_version_dir(experiment_root)

    task_list, per_instance = tasks_mod.build_tasks(cfg, version_dir / "experiments")
    wrapper = tasks_mod.wrapper_invocation()

    tasks_path = version_dir / "tasks.json"
    tasks_path.write_text(
        json.dumps(
            {
                "source_config": str(args.config),
                "scut_version": __version__,
                "scut_source": _source_commit(),
                "variables": variables,
                # "define" | "stored" | "prompt": a stored value is the one that can go
                # stale without anybody noticing, so the record says which ones were.
                "variable_sources": sources,
                # Only when declared, so a config without any builds the same file as before.
                **({"dependencies": deps} if deps else {}),
                "slurm": cfg.slurm,
                "resource_limits": cfg.resource_limits,
                # Only when declared, as for dependencies.
                **({"postprocess": cfg.postprocess} if cfg.postprocess else {}),
                "factors": cfg.levels(),
                # What each level name of a table factor meant; only when there is one.
                **({"level_tokens": cfg.level_tokens()} if cfg.level_tokens() else {}),
                # Size of one input's block of adjacent tasks.  `submit` keeps array
                # chunks a multiple of this so an input's arms are never split across
                # two job arrays -- which would reintroduce the confound the ordering
                # exists to remove.
                "variants_per_instance": per_instance,
                # As run_dir strings begin with it, so a copy can be re-rooted.
                "campaign_dir": str(version_dir),
                **wrapper,
                "tasks": task_list,
            },
            indent=2,
        )
    )

    version.update_latest_symlink(experiment_root, version_dir)
    from scut import campaigns

    campaigns.record(tasks_path, Path(args.config))
    if args.json:
        print(
            json.dumps(
                {"tasks_path": str(tasks_path), "added": len(task_list), "total": len(task_list)},
                indent=2,
            )
        )
    logger.success(
        f"wrote {len(task_list)} tasks to {tasks_path}  "
        f"(experiment_root/latest -> {version_dir.name})"
    )


def cmd_plan(args: argparse.Namespace) -> int:
    """What would run, without running it.

    A six-thousand-task array is far too large to eyeball, and the failure mode
    is not a crash -- it is a campaign that runs the wrong thing 6 000 times.
    So: the counts, the factor grid, and one **fully resolved** command line.
    """
    path = _default_tasks_path(args.tasks_path)
    data: TasksFile = json.loads(path.read_text())
    task_list = data["tasks"]
    wrapper: WrapperInvocation = {
        "wrapper_python": data["wrapper_python"],
        "wrapper_path": data["wrapper_path"],
    }

    print(f"{path}")
    print(f"  scut            {data.get('scut_version', '?')}")
    if data.get("scut_source"):
        print(f"  scut source     {data['scut_source']}")
    print(f"  tasks           {len(task_list)}")
    print(f"  per input       {data.get('variants_per_instance', '?')} variants")
    inputs = len(task_list) // max(1, data.get("variants_per_instance", 1))
    print(f"  inputs          {inputs}")
    _print_arrays(data)
    if data.get("factors"):
        print(
            "  factors         " + ", ".join(f"{k}({len(v)})" for k, v in data["factors"].items())
        )
        print("                  rightmost varies fastest, so its levels are adjacent")
    print(f"  wrapper         {data['wrapper_python']} {data['wrapper_path']}")
    for i, (name, rec) in enumerate(data.get("dependencies", {}).items()):
        label = "dependencies" if i == 0 else ""
        print(f"  {label:<15s} {name}: {dependencies.summary(rec)}")

    idx = args.index if args.index is not None else 0
    if not 0 <= idx < len(task_list):
        raise ScutError(f"--index {idx} out of range (0..{len(task_list) - 1})")
    t = task_list[idx]
    print(f"\n  task {idx}: {t['id']}")
    print(f"    run_dir   {t['run_dir']}")
    if t.get("factors"):
        print(f"    factors   {t['factors']}")
    print(f"    parser    {t.get('parser') or '(none)'}")
    if t.get("output_envs"):
        print("    env.txt   yes")
    checks = halt.node_checks(data, path)
    print("    argv      " + " ".join(tasks_mod.task_argv(t, wrapper, checks)))
    return 0


def _print_arrays(data: TasksFile) -> None:
    """How ``submit`` would cut the pending tasks into arrays, before the
    cluster's limits and the quota (which only ``submit`` reads) lower it."""
    configured = data["slurm"].get("array_size")
    size = configured if isinstance(configured, int) and configured > 0 else slurm.CHUNK
    per = max(1, int(data.get("variants_per_instance", 1)))
    aligned = (size // per) * per or size  # whole inputs, as submit cuts them
    pending = sum(1 for t in data["tasks"] if t["status"] == "pending")
    source = "[slurm] array_size" if size == configured else "scut's default"
    print(f"  arrays          up to {size} tasks ({source}), cut at whole inputs")
    if pending:
        print(
            f"                  {pending} pending tasks make {-(-pending // aligned)} array(s), "
            f"or more if the cluster's limits or the quota are lower"
        )


_LOCAL_ONLY = ("at", "until", "jobs", "nice", "json")
_AT_ONLY = ("catch_up", "wake", "grace", "no_linger_check", "dry_run")


def _flag(name: str) -> str:
    return "--" + name.replace("_", "-")


def _used(args: argparse.Namespace, names: Iterable[str]) -> list[str]:
    return [n for n in names if getattr(args, n) is not None and getattr(args, n) is not False]


def _check_slurm_options(args: argparse.Namespace) -> None:
    if args.at:
        raise Refusal(
            "--at schedules a *local* run; it needs --local",
            "add --local (Slurm has its own --begin, which scut does not expose)",
        )
    used = _used(args, _LOCAL_ONLY + _AT_ONLY)
    if used:
        raise Refusal(
            f"{', '.join(map(_flag, used))} only apply with --local",
            "omit those flags when submitting to Slurm",
        )


def _check_local_options(args: argparse.Namespace) -> None:
    if not args.at:
        used = _used(args, _AT_ONLY)
        if used:
            raise Refusal(f"{', '.join(map(_flag, used))} only apply with --at")
    if (args.jobs or 1) < 1:
        raise Refusal("--jobs must be at least 1")
    if args.nice is not None and not 1 <= args.nice <= 19:
        raise Refusal(
            "--nice must be in 1..19",
            "omit --nice to keep the current priority; raising priority needs privileges",
        )
    _warn_if_jobs_exceed_cores(args.jobs or 1)
    if args.at and args.postprocess:
        raise Refusal(
            "--postprocess is not supported with --at",
            "a scheduled run takes every pending task, and runs the hook after them when it is due",
        )
    if args.at and args.limit is not None:
        raise Refusal(
            "--limit is not supported with --at",
            "a scheduled run takes every pending task; use --until to bound it by time instead",
        )


def _warn_if_jobs_exceed_cores(jobs: int) -> None:
    """A warning, not a refusal: more tasks than cores is fine when runtimes do
    not matter (instance generation, say), but it silently slows and blurs every
    timing when they do, and nothing else would tell the user."""
    cores = host.physical_cores()
    if cores is not None and jobs > cores:
        logger.warning(
            f"--jobs {jobs} is more than the {cores} physical cores this run may use: "
            f"tasks will share cores, so each runs slower and its time is noisier; "
            f"if runtimes are part of the result, use --jobs {cores} or fewer"
        )


def cmd_submit(args: argparse.Namespace) -> int:
    from scut import alerts

    if not args.local:
        _check_slurm_options(args)
    else:
        _check_local_options(args)
    if alerts.is_muted(_default_tasks_path(args.tasks_path)):
        # Said every time: a mute that is forgotten is a campaign nobody hears about.
        logger.info(
            "this campaign is muted: its alerts are recorded, not pushed, and Slurm sends "
            "no job mail (`scut alerts unmute` to hear about it again)"
        )
    if not args.local:
        return slurm.submit(
            _default_tasks_path(args.tasks_path),
            limit=args.limit,
            rerun_postprocess=args.postprocess,
        )

    tasks_path = _default_tasks_path(args.tasks_path).resolve()
    if args.at:
        return _schedule_local(args, tasks_path)
    return _run_local_now(args, tasks_path)


def _run_local_now(args: argparse.Namespace, tasks_path: Path) -> int:
    """Run now -- or as systemd's ExecStart, which sets --not-after/--schedule-id."""
    until = clock.parse_when(args.until) if args.until else None
    not_after = clock.parse_when(args.not_after) if args.not_after else None
    return local.run_local(
        tasks_path,
        limit=args.limit,
        jobs=args.jobs or 1,
        nice=args.nice,
        until=until,
        not_after=not_after,
        schedule_id=args.schedule_id,
        json_out=args.json,
        rerun_postprocess=args.postprocess,
    )


def _schedule_local(args: argparse.Namespace, tasks_path: Path) -> int:
    from scut import systemd

    jobs = args.jobs or 1
    at = clock.parse_when(args.at)
    # A relative or HH:MM --until counts from the start, not from now.
    until = clock.parse_when(args.until, base=at) if args.until else None
    grace = None if args.catch_up else clock.parse_duration(args.grace or systemd.DEFAULT_GRACE)
    info = systemd.plan(
        tasks_path, at=at, until=until, jobs=jobs, nice=args.nice, grace=grace, wake=args.wake
    )
    if args.dry_run:
        units = info.pop("_units")
        if args.json:
            print(json.dumps({**info, "dry_run": True, "units": units}, indent=2))
        else:
            _print_schedule(info)
            for name in ("service", "timer"):
                print(f"\n# {info['id']}.{name}\n{units[name]}", end="")
        return 0
    info = systemd.install(info, check_linger=not args.no_linger_check)
    info.pop("_units")
    if args.json:
        print(json.dumps(info, indent=2))
    else:
        _print_schedule(info)
    return 0


def _print_schedule(info: dict[str, Any]) -> None:
    print(f"{info['id']}")
    print(f"  runs at     {info['scheduled_for']}")
    if info["not_after"]:
        print(f"  skipped if  not started by {info['not_after']}")
    if info["until"]:
        print(f"  stops at    {info['until']}  (cut-off tasks go back to pending)")
    print(
        f"  tasks       {info['pending_tasks']} pending in {info['tasks_path']}, "
        f"{info['jobs']} at a time"
    )
    print(f"  log         {info['log']}")
    print(f"  cancel      scut schedule cancel {info['id']}")


def cmd_abort(args: argparse.Namespace) -> int:
    from scut import abort

    if not host.has_slurm():
        raise Refusal(
            "scut abort cancels Slurm jobs, and this machine has no Slurm (no `sbatch` on PATH)",
            f"{host.ON_LOGIN_NODE}; a local run is stopped with Ctrl-C, "
            "a scheduled one with `scut schedule cancel ID --stop`",
        )
    result, code = abort.abort(
        _default_tasks_path(args.tasks_path), reason=args.reason or "", dry_run=args.dry_run
    )
    if code:
        return code
    if args.json:
        print(json.dumps(result.to_json(), indent=2))
        return 0
    if result.already_aborted and not result.arrays:
        print(f"already {result.already_aborted.describe()}; nothing to do")
        return 0
    verb = "would cancel" if result.dry_run else "cancelled"
    print(
        f"{verb} {len(result.arrays)} Slurm arrays: {result.cancelled} tasks queued or "
        f"running, {result.never_submitted} not yet submitted; "
        f"{result.finished} finished tasks keep their results"
    )
    if not result.dry_run:
        print("  running tasks get SIGTERM and write their outcome.json; `scut status` shows it")
        print(f"  {abort.REMEDY}")
    return 0


def cmd_schedule_list(args: argparse.Namespace) -> int:
    from scut import systemd

    path = Path(args.tasks_path) if args.tasks_path else None
    found = systemd.list_schedules(path)
    if args.json:
        print(json.dumps({"schedules": found}, indent=2))
        return 0
    if not found:
        print("no scut schedules")
        return 0
    for s in found:
        counts = "  ".join(f"{k}={v}" for k, v in sorted(s["counts"].items()))
        if "nice" in s:
            counts += f"  nice={s['nice']}"
        print(f"{s['state']:<12s} {s['scheduled_for'] or '?':<26s} {s['id']}")
        print(f"{'':12s} {counts}  {s['tasks_path']}")
    return 0


def cmd_schedule_cancel(args: argparse.Namespace) -> int:
    from scut import systemd

    if bool(args.ids) == args.finished:
        raise Refusal("give either schedule IDs or --finished, not both or neither")
    removed = systemd.cancel(args.ids, finished=args.finished, stop=args.stop)
    if args.json:
        print(json.dumps({"cancelled": removed}, indent=2))
    elif not removed:
        print("nothing to cancel")
    return 0


def cmd_agent_help(args: argparse.Namespace) -> int:
    from scut.agents import manual as agent_help

    if args.install_skill:
        path = agent_help.install_skill()
        if args.json:
            print(json.dumps({"installed": str(path), "scut_version": __version__}))
        else:
            print(path)
        return 0
    agent_help.warn_if_skill_stale()
    out: dict[str, Any] = {"scut_version": __version__}
    if args.topic == "brief":
        from scut.agents import briefing

        found = briefing.brief(Path.cwd(), show_all=args.show_all)
        out["briefing"], text = found.to_json(), found.text()
    elif args.topic is not None:
        found_chapter = agent_help.chapter(args.topic)
        out["chapter"], text = found_chapter.id, found_chapter.body
    elif args.show_all:
        text = agent_help.text()
    else:
        out["chapters"] = [
            {"id": c.id, "situation": c.situation, "summary": c.summary, "command": c.command}
            for c in agent_help.chapters()
        ]
        text = agent_help.onboarding()
        if not args.no_brief:
            from scut.agents import briefing

            found = briefing.brief(Path.cwd())
            out["briefing"] = found.to_json()
            text += "\n" + found.text()
    advice = agent_help.harness_advice()
    if args.json:
        out["text"] = text
        if advice:
            out["tell_the_user"] = advice
        print(json.dumps(out))
    else:
        print(text, end="")
        if advice:
            print(f"\n## Tell the user, before anything else\n\n{advice}")
    return 0


def cmd_alerts(args: argparse.Namespace) -> int:
    from scut import alerts

    found = alerts.load_all() if args.show_all else alerts.unacknowledged()
    if args.json:
        print(json.dumps({"alerts": [a.to_json() for a in found]}, indent=2))
        return 0
    if not found:
        print("no alerts" if args.show_all else "no unacknowledged alerts")
    for a in found:
        marks = ("  (muted)" if a.muted else "") + ("  (acked)" if a.acked_at else "")
        print(f"{a.id[:12]}  {a.severity.label:<7s}  {a.at}  {a.subject}{marks}")
    return 0


def cmd_alerts_mute(args: argparse.Namespace) -> int:
    from scut import alerts

    tasks_path = _default_tasks_path(args.tasks_path)
    if not tasks_path.exists():
        raise ScutError(f"{tasks_path} does not exist")
    changed = alerts.mute(tasks_path) if args.mute else alerts.unmute(tasks_path)
    campaign = tasks_path.resolve().parent
    if args.json:
        print(json.dumps({"campaign": str(campaign), "muted": args.mute, "changed": changed}))
    elif args.mute:
        print(f"{campaign} is muted" + ("" if changed else " (it already was)"))
    else:
        print(f"{campaign} is unmuted" + ("" if changed else " (it was not muted)"))
    return 0


def cmd_alerts_ack(args: argparse.Namespace) -> int:
    from scut import alerts

    if bool(args.ids) == args.ack_all:
        raise Refusal("give either alert IDs or --all, not both or neither")
    done = alerts.ack(args.ids, every=args.ack_all)
    if args.json:
        print(json.dumps({"acked": [a.id for a in done]}, indent=2))
    else:
        print(f"acknowledged {len(done)} alert(s)")
    return 0


def cmd_alerts_test(args: argparse.Namespace) -> int:
    from scut.alerts import delivery, settings

    cfg = settings.load()
    if cfg is None or not any(True for _ in settings.channels(cfg)):
        raise Refusal(
            f"no push channels: {settings.config_path()} does not exist or sets up none",
            "write it as the Alerts page of scut's docs (docs/user/alerts.rst) shows; without it, "
            "alerts are only shown by the banner",
        )
    results = delivery.try_all(cfg)
    advice = settings.advice(cfg)
    if args.json:
        print(json.dumps({"channels": results, "advice": advice}, indent=2))
    else:
        for name, result in results.items():
            print(f"{name:<12s} {result}")
        for note in advice:
            print(f"note: {note}")
    return 0 if all(r == "ok" for r in results.values()) else 1


def _ask_slurm(args: argparse.Namespace) -> bool:
    """Ask squeue/sacct only where they are, and not when told not to."""
    return host.has_slurm() and not args.no_slurm


def cmd_alerts_show(args: argparse.Namespace) -> int:
    from scut import alerts

    a = alerts.find(args.id)
    if args.json:
        print(json.dumps({"alert": {**a.to_json(), "means": a.means}}, indent=2))
        return 0
    print(f"{a.id}  {a.severity.label}  {a.kind}")
    print(a.subject)
    print(f"means: {a.means}")
    print(f"noticed {a.at} on {a.host}" + (f", acknowledged {a.acked_at}" if a.acked_at else ""))
    if a.campaign:
        print(f"campaign: {a.campaign.tasks_path}")
    for line in a.detail.lines():
        print(line)
    return 0


def cmd_alerts_kinds(args: argparse.Namespace) -> int:
    from scut import alerts

    rows = [
        {"kind": name, "severity": k.severity.label, "means": k.means}
        for name, k in alerts.CATALOGUE.items()
    ]
    if args.json:
        print(json.dumps({"kinds": rows}, indent=2))
        return 0
    width = max(len(r["kind"]) for r in rows)
    for r in rows:
        print(f"{r['kind']:<{width}s}  {r['severity']:<7s}  {r['means']}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    from scut.snapshot.poller import Poller
    from scut.tui import text

    path = _default_tasks_path(args.tasks_path)
    poller = Poller(path, slurm=_ask_slurm(args))
    if args.watch:
        interval = _interval(args)
        return text.watch(poller, interval, out=sys.stdout, clear=_can_redraw())
    snap = poller.refresh()
    lines = text.summary(snap)[1:] if snap.started else []
    # Tasks Slurm has again, after a halt: their old halted outcome.json must not
    # count them as pending in the recorded totals either.
    in_flight = {v.id for v in snap.tasks if v.state in ("running", "queued")}
    return tasks_mod.status(
        path, json_out=args.json, live=snap.to_json(), live_lines=lines, in_flight=in_flight
    )


def _interval(args: argparse.Namespace) -> float:
    from scut.tui import MIN_INTERVAL

    if args.interval < MIN_INTERVAL:
        logger.warning(
            f"--interval {args.interval} is below the floor of {MIN_INTERVAL}s "
            f"(a tight squeue loop is what cluster admins watch for); using the floor"
        )
        return MIN_INTERVAL
    return float(args.interval)


def _can_redraw() -> bool:
    try:
        return sys.stdout.isatty() and os.environ.get("TERM") != "dumb"
    except (AttributeError, ValueError):
        return False


def cmd_view(args: argparse.Namespace) -> int:
    path = _default_tasks_path(args.tasks_path)
    try:
        from scut.tui.app import run as run_view
    except ImportError as e:
        raise Refusal(
            f"`scut view` needs Textual, which is not installed ({e.name or e})",
            "install the extra: `uv tool install 'scut-cli[tui]'` (or `uv sync --extra tui` "
            "in a checkout); without it, `scut status --watch` shows the same summary as text",
        ) from None
    return run_view(path, slurm=_ask_slurm(args), interval=_interval(args))


def cmd_collect(args: argparse.Namespace) -> int:
    from scut import products

    result = products.collect(
        _default_tasks_path(args.tasks_path),
        into=args.into,
        product=args.product,
        suffix=args.suffix,
        link=args.link,
        replace=args.replace,
    )
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(
        f"{result['product']} -> {result['into']}: {result['collected']} collected, "
        f"{result['skipped']} already there, {len(result['not_produced'])} not produced"
    )
    for tid in result["changed_since_outcome"]:
        print(f"  changed since its outcome was recorded, not collected: {tid}")
    return 0


def cmd_nodes(args: argparse.Namespace) -> int:
    return nodes.collect(
        _default_tasks_path(args.tasks_path),
        output=args.output,
        sacct_file=args.sacct_file,
        sinfo_file=args.sinfo_file,
    )


def cmd_run(args: argparse.Namespace) -> int:
    """Run one command under the wrapper, by hand.  Debugging aid."""
    from scut import wrap

    argv = ["run"]
    if args.parser:
        argv += ["--parser", args.parser]
    if args.redir:
        argv += ["--redir"]
    if args.output_envs:
        argv += ["--output-envs"]
    for product in args.products:
        argv += ["--product", product]
    if args.run_dir:
        argv += ["--run-dir", args.run_dir]
    return wrap.main([*argv, "--", *args.cmd])


def cmd_replay(args: argparse.Namespace) -> int:
    from scut import wrap

    argv = ["replay", "--parser", args.parser]
    argv += ["--root", args.root] if args.root else ["--run-dir", args.run_dir]
    return wrap.main(argv)


def cmd_doctor(args: argparse.Namespace) -> int:
    """No campaign argument: the doctor is about the machine, and is run before
    there is any campaign on it."""
    from scut import doctor

    return doctor.main(json_out=args.json, todo=args.todo)


def _here() -> str:
    """For ``--help`` of a command that only some machines may run."""
    return f"Here: {host.describe()}."


def _marked(help_text: str, *, needs_slurm: bool) -> str:
    """`help_text`, with a note if this machine is the wrong kind for it."""
    note = host.refused_here(needs_slurm=needs_slurm)
    return f"{help_text} [{note}]" if note else help_text


def _add_build_parser(sub: Subcommands) -> None:
    b = sub.add_parser("build", help="config -> a new numbered tasks.json")
    b.add_argument("config", type=Path)
    b.add_argument(
        "-D",
        dest="defines",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="substitute ${KEY} in the config",
    )
    b.add_argument(
        "--no-input", action="store_true", help="never prompt for a missing ${KEY}; fail instead"
    )
    b.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help="show the form for every ${KEY}, stored ones included, even if none is missing "
        "(tui extra; SCUT_NO_TUI=1 for the line prompts)",
    )
    b.add_argument(
        "--forget",
        action="append",
        default=[],
        metavar="KEY",
        help="ignore the stored value of KEY and prompt for it again",
    )
    b.add_argument(
        "--reprompt",
        action="store_true",
        help="ask again for every stored value, offering it as the default",
    )
    b.add_argument(
        "--extend",
        type=Path,
        metavar="TASKS",
        help="append only the new tasks to this campaign instead of making a new one",
    )
    b.add_argument(
        "--allow-new-arms",
        action="store_true",
        help="with --extend: also accept new factor levels or programs "
        "for inputs the campaign already has",
    )
    b.add_argument(
        "--allow-dirty",
        action="store_true",
        help="build against [dependency.*] work trees that differ from their commit; "
        "no commit then reproduces the campaign",
    )
    b.add_argument("--json", action="store_true")
    b.set_defaults(func=cmd_build)


def _add_plan_parser(sub: Subcommands) -> None:
    pl = sub.add_parser("plan", help="what will run, without running it")
    pl.add_argument("tasks_path", nargs="?")
    pl.add_argument("--index", type=int, help="show this task instead of the first")
    pl.set_defaults(func=cmd_plan)


def _add_submit_parser(sub: Subcommands) -> None:
    s = sub.add_parser(
        "submit",
        help="submit pending tasks within quota, or run them here (--local), now or later (--at)"
        + (
            f" [here: Slurm only; for --local, {host.ON_OWN_MACHINE}]"
            if host.has_slurm()
            else f" [here: --local only; to submit to Slurm, {host.ON_LOGIN_NODE}]"
        ),
        description=_here(),
    )
    s.add_argument("tasks_path", nargs="?")
    s.add_argument(
        "--local",
        action="store_true",
        help=_marked("run here instead of submitting to Slurm", needs_slurm=False),
    )
    s.add_argument("--limit", type=int, help="take at most this many tasks")
    s.add_argument(
        "--postprocess",
        action="store_true",
        help="run the [postprocess] hook again, once nothing is pending "
        "(it is run automatically after new work; this is for a hook that failed)",
    )
    loc = s.add_argument_group("local runs", host.refused_here(needs_slurm=False))
    loc.add_argument(
        "--nice",
        type=int,
        metavar="N",
        help="run local tasks at niceness N (1..19), never raising their priority",
    )
    loc.add_argument("--jobs", type=int, metavar="N", help="tasks at once (default 1)")
    loc.add_argument(
        "--until",
        metavar="WHEN",
        help="stop by then; cut-off tasks go back to pending.  Relative to --at when scheduling",
    )
    loc.add_argument(
        "--json", action="store_true", help="print one JSON object on stdout; logs stay on stderr"
    )
    at = s.add_argument_group(
        "scheduling a local run (systemd user timer)", host.refused_here(needs_slurm=False)
    )
    at.add_argument(
        "--at",
        metavar="WHEN",
        help="start then instead of now: +30s/+90m/+2h/+1d, HH:MM (next occurrence), or ISO-8601",
    )
    at.add_argument(
        "--grace",
        metavar="DURATION",
        help=f"skip the run as missed if it cannot start within this of "
        f"--at (default {DEFAULT_GRACE})",
    )
    at.add_argument(
        "--catch-up", action="store_true", help="run however late, instead of skipping a missed run"
    )
    at.add_argument("--wake", action="store_true", help="wake the machine from suspend")
    at.add_argument(
        "--no-linger-check",
        action="store_true",
        help="schedule even though logging out would cancel it",
    )
    at.add_argument(
        "--dry-run", action="store_true", help="print the units and resolved times; change nothing"
    )
    # Set by the systemd unit, not by people.
    s.add_argument("--not-after", help=argparse.SUPPRESS)
    s.add_argument("--schedule-id", help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_submit)


def _add_abort_parser(sub: Subcommands) -> None:
    a = sub.add_parser(
        "abort",
        help=_marked(
            "give up on a campaign: cancel its Slurm jobs, and refuse to submit it again",
            needs_slurm=True,
        ),
        description=_here(),
    )
    a.add_argument("tasks_path", nargs="?")
    a.add_argument("--reason", help="why, recorded in ABORTED.json and shown by `scut status`")
    a.add_argument(
        "--dry-run", action="store_true", help="say what would be cancelled; change nothing"
    )
    a.add_argument("--json", action="store_true", help="print one JSON object on stdout")
    a.set_defaults(func=cmd_abort)


def _add_schedule_parser(sub: Subcommands) -> None:
    sc = sub.add_parser("schedule", help="list or cancel scheduled local runs")
    scs = sc.add_subparsers(dest="schedule_cmd", required=True)
    sl = scs.add_parser("list", help="every scut schedule and its state")
    sl.add_argument("tasks_path", nargs="?", help="only schedules of this tasks.json")
    sl.add_argument("--json", action="store_true")
    sl.set_defaults(func=cmd_schedule_list)
    scc = scs.add_parser("cancel", help="remove schedules (refuses running ones without --stop)")
    scc.add_argument("ids", nargs="*", metavar="ID")
    scc.add_argument(
        "--finished",
        action="store_true",
        help="remove every schedule that is no longer scheduled or running",
    )
    scc.add_argument(
        "--stop",
        action="store_true",
        help="also stop a running one; its in-flight tasks go back to pending",
    )
    scc.add_argument("--json", action="store_true")
    scc.set_defaults(func=cmd_schedule_cancel)


def _add_agent_help_parser(sub: Subcommands) -> None:
    ah = sub.add_parser(
        "agent-help",
        help="operating instructions for an AI agent driving scut",
        description="With no TOPIC: the onboarding page, the index of chapters by "
        "situation, and a briefing on this checkout. TOPIC is a chapter from the index, "
        "or `brief` for the briefing alone.",
    )
    ah.add_argument("topic", nargs="?", metavar="TOPIC", help="a chapter, or `brief`")
    ah.add_argument(
        "--all",
        dest="show_all",
        action="store_true",
        help="every chapter (no TOPIC); with `brief`, every entry",
    )
    ah.add_argument("--no-brief", action="store_true", help="leave the briefing out")
    ah.add_argument("--json", action="store_true")
    ah.add_argument(
        "--install-skill",
        action="store_true",
        help="install a Claude Code skill that points agents here",
    )
    ah.set_defaults(func=cmd_agent_help)


def _add_alerts_parser(sub: Subcommands) -> None:
    al = sub.add_parser("alerts", help="what scut noticed while nobody was watching")
    al.add_argument("--all", dest="show_all", action="store_true", help="acknowledged ones too")
    al.add_argument("--json", action="store_true")
    al.set_defaults(func=cmd_alerts)
    als = al.add_subparsers(dest="alerts_cmd")
    ack = als.add_parser("ack", help="acknowledge alerts, so the banner stops showing them")
    ack.add_argument("ids", nargs="*", metavar="ID", help="an alert id, or a unique prefix")
    ack.add_argument("--all", dest="ack_all", action="store_true", help="every unacknowledged one")
    ack.add_argument("--json", action="store_true")
    ack.set_defaults(func=cmd_alerts_ack)
    test = als.add_parser("test", help="push a test alert to every channel in alerts.toml")
    test.add_argument("--json", action="store_true")
    test.set_defaults(func=cmd_alerts_test)
    show = als.add_parser("show", help="one alert in full, with what its kind means")
    show.add_argument("id", metavar="ID", help="an alert id, or a unique prefix")
    show.add_argument("--json", action="store_true")
    show.set_defaults(func=cmd_alerts_show)
    kinds = als.add_parser("kinds", help="every kind of alert, its severity, what it means")
    kinds.add_argument("--json", action="store_true")
    kinds.set_defaults(func=cmd_alerts_kinds)
    mute = als.add_parser(
        "mute",
        help="push nothing about this campaign, on any channel, until unmuted "
        "(its alerts are still recorded)",
    )
    mute.add_argument("tasks_path", nargs="?")
    mute.add_argument("--json", action="store_true")
    mute.set_defaults(func=cmd_alerts_mute, mute=True)
    unmute = als.add_parser("unmute", help="push this campaign's alerts again, from now on")
    unmute.add_argument("tasks_path", nargs="?")
    unmute.add_argument("--json", action="store_true")
    unmute.set_defaults(func=cmd_alerts_mute, mute=False)


def _live_options(p: argparse.ArgumentParser) -> None:
    """What `status --watch` and `view` share: how often, and whether to ask Slurm."""
    from scut.tui import DEFAULT_INTERVAL, MIN_INTERVAL

    p.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_INTERVAL,
        metavar="SECONDS",
        help=f"between refreshes (default {DEFAULT_INTERVAL}, at least {MIN_INTERVAL})",
    )
    p.add_argument(
        "--no-slurm",
        action="store_true",
        help="do not ask squeue/sacct; show only what the files say",
    )


def _add_status_parser(sub: Subcommands) -> None:
    st = sub.add_parser("status", help="task counts by status, and what is happening now")
    st.add_argument("tasks_path", nargs="?")
    st.add_argument("--json", action="store_true")
    st.add_argument(
        "--watch", action="store_true", help="redraw the summary every --interval, until Ctrl-C"
    )
    _live_options(st)
    st.set_defaults(func=cmd_status)


def _add_view_parser(sub: Subcommands) -> None:
    v = sub.add_parser(
        "view", help="full-screen viewer: the plan, then progress per arm and per task (tui extra)"
    )
    v.add_argument("tasks_path", nargs="?")
    _live_options(v)
    v.set_defaults(func=cmd_view)


def _add_collect_parser(sub: Subcommands) -> None:
    from scut.products import LINK_MODES

    c = sub.add_parser(
        "collect", help="place every produced task's product in one directory, uniquely named"
    )
    c.add_argument("tasks_path", nargs="?")
    c.add_argument("--product", help="which declared product (default: the only one)")
    c.add_argument("--into", type=Path, required=True, metavar="DIR")
    c.add_argument("--suffix", default="", help="appended to each name, e.g. .fzn")
    c.add_argument("--link", choices=LINK_MODES, default="hard")
    c.add_argument(
        "--replace",
        action="store_true",
        help="overwrite a collected file whose content has changed",
    )
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=cmd_collect)


def _add_nodes_parser(sub: Subcommands) -> None:
    n = sub.add_parser(
        "nodes",
        help="join sacct: which node ran each task"
        + (
            ""
            if host.has_slurm()
            else f" [here: --sacct-file only; for sacct, {host.ON_LOGIN_NODE}]"
        ),
        description=_here(),
    )
    n.add_argument("tasks_path", nargs="?")
    n.add_argument("-o", "--output", type=Path, default=None)
    n.add_argument(
        "--sacct-file",
        type=Path,
        default=None,
        help="read sacct output from a file instead of invoking it",
    )
    n.add_argument(
        "--sinfo-file",
        type=Path,
        default=None,
        help="read node features (`sinfo -N -h -o '%%N|%%P|%%l|%%f'`) from a file; "
        "with --sacct-file, the only source of them",
    )
    n.set_defaults(func=cmd_nodes)


def _add_run_parser(sub: Subcommands) -> None:
    r = sub.add_parser(
        "run",
        help=_marked("run one command under the wrapper (debugging)", needs_slurm=False),
        description=_here(),
    )
    r.add_argument("--parser")
    r.add_argument("--redir", action="store_true")
    r.add_argument(
        "--output-envs", action="store_true", help="also dump the environment to env.txt"
    )
    r.add_argument("--run-dir")
    r.add_argument("--product", dest="products", action="append", default=[])
    r.add_argument("cmd", nargs=argparse.REMAINDER)
    r.set_defaults(func=cmd_run)


def _add_replay_parser(sub: Subcommands) -> None:
    rp = sub.add_parser("replay", help="re-parse already-captured output")
    rp.add_argument("--parser", required=True)
    rp.add_argument("--run-dir")
    rp.add_argument("--root")
    rp.set_defaults(func=cmd_replay)


def _add_doctor_parser(sub: Subcommands) -> None:
    d = sub.add_parser(
        "doctor",
        help="what scut infers about this machine (read-only; paste it when asking for help)",
    )
    d.add_argument(
        "--todo", action="store_true", help="only what to do: every finding's remedy, in one list"
    )
    d.add_argument("--json", action="store_true")
    d.set_defaults(func=cmd_doctor)


_SUBCOMMANDS = (
    _add_build_parser,
    _add_plan_parser,
    _add_submit_parser,
    _add_abort_parser,
    _add_schedule_parser,
    _add_agent_help_parser,
    _add_alerts_parser,
    _add_status_parser,
    _add_view_parser,
    _add_collect_parser,
    _add_nodes_parser,
    _add_run_parser,
    _add_replay_parser,
    _add_doctor_parser,
)


def build_argparser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="scut",
        description=("A tool for researchers whose CV shouldn't read 'expert in sbatch flags.'"),
        epilog=textwrap.fill(_here(), width=78)
        + "\n\nAI agents operating scut: run `scut agent-help` first.",
        # Keeps the epilog's paragraphs; argument help is wrapped as usual.
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("-V", "--version", action="version", version=f"scut {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    for add_subcommand in _SUBCOMMANDS:
        add_subcommand(sub)
    return p


def _check_host(args: argparse.Namespace) -> None:
    """One way of running tasks per machine; see `scut.host`.

    By handler, not by ``args.cmd``: ``scut run``'s own ``cmd`` overwrites it.
    """
    if args.func is cmd_submit and args.local:
        host.require_no_slurm("`scut submit --local`")
    elif args.func is cmd_submit:
        host.require_slurm("`scut submit`", local_alternative="use `scut submit --local`")
    elif args.func is cmd_run:
        host.require_no_slurm("`scut run`")
    elif args.func is cmd_nodes and not args.sacct_file:
        host.require_slurm("`scut nodes`", local_alternative="pass `--sacct-file`")


_ALERTS_VERBS = (cmd_alerts, cmd_alerts_ack, cmd_alerts_show, cmd_alerts_kinds, cmd_alerts_test)


def _banner(args: argparse.Namespace) -> None:
    """Unacknowledged alerts, on stderr so ``--json`` output stays one object.

    Not for ``scut alerts`` (it is the full list), nor for a run systemd
    started: nobody reads its log as it happens, and showing an ``info`` alert
    there would acknowledge it unseen.  ``--help`` exits before it is reached.
    """
    if args.func in _ALERTS_VERBS or getattr(args, "schedule_id", None):
        return
    from scut import alerts

    try:
        lines = alerts.banner()
    except Exception as e:  # the banner must never fail the command it follows
        logger.warning(f"could not check for alerts: {e!r}")
        return
    for line in lines:
        print(line, file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    args = build_argparser().parse_args(argv)
    _setup_logging(args.verbose)
    logger.debug(host.describe())
    try:
        _check_host(args)  # before anything else, so the refusal is the first word
        code: int = args.func(args)
        return code
    except Refusal as r:
        if getattr(args, "json", False):
            print(json.dumps({"error": r.message, "remedy": r.remedy}, indent=2))
        else:
            logger.error(r.message + (f"\n  -> {r.remedy}" if r.remedy else ""))
        return 1
    except ScutError as e:
        logger.error(str(e))
        return 1
    finally:
        # After the command, so the alerts it just emitted are shown.
        _banner(args)
