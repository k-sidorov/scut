# Records the build form (docs/variables.rst), with VHS
# (https://github.com/charmbracelet/vhs).  From the repository root, on a Linux
# machine without Slurm, with git, Vim and scut[tui] installed:
#
#   vhs docs/_static/build-form.tape
#
# The story: the form is first pointed at a checkout that is past the expected
# tag and has an uncommitted edit, says so, and is then pointed at a clean one.

Output docs/_static/build-form.gif
Output docs/_static/build-form.mp4

Require scut
Require git
Require vim

Set Width 1920
Set Height 1080
Set FontFamily "Iosevka Term"

# A throwaway directory with 40 instances and two checkouts of a toy solver:
# "solver" at its tag v1.0, "solver-dev" one commit past it and edited since.
# scut's and git's own settings are kept out of the recording.
Hide
Type 'cd "$(mktemp -d)"' Enter
Type 'export XDG_CONFIG_HOME="$PWD/.config" XDG_STATE_HOME="$PWD/.state" GIT_CONFIG_GLOBAL=/dev/null' Enter
Type "export GIT_AUTHOR_NAME=demo GIT_AUTHOR_EMAIL=demo@example.org" Enter
Type "export GIT_COMMITTER_NAME=demo GIT_COMMITTER_EMAIL=demo@example.org" Enter
Type "mkdir instances && touch instances/case{01..40}.cnf" Enter
Type "git init -q -b main solver" Enter
Type "printf '#!/usr/bin/env python3\nprint(1)\n' > solver/solve.py && chmod +x solver/solve.py" Enter
Type 'git -C solver add solve.py && git -C solver commit -qm "Add the solver" && git -C solver tag v1.0' Enter
Type 'cp -r solver solver-dev && echo "# luby" >> solver-dev/solve.py' Enter
Type 'git -C solver-dev commit -qam "Try another restart policy" && echo "# debug" >> solver-dev/solve.py' Enter
Type "clear" Enter
Sleep 2s
Show

Type "ls" Enter
Sleep 2s

Type "vim --clean sweep.toml" Enter
Sleep 1s
Type "i"
Type 'experiment_root = "${here}/experiments"' Enter
Enter
Type "[input.cases]" Enter
Type 'arguments = ["instance", "path|${data}/*.cnf"]' Enter
Enter
Type "[factors]" Enter
Type "seed = [1, 2, 3]" Enter
Type 'restarts = ["luby", "geometric"]' Enter
Enter
Type "[program.solver]" Enter
Type 'command = ["${solver}/solve.py", "--seed=${seed}", "--restarts=${restarts}"]' Enter
Enter
Type "[dependency.solver]" Enter
Type 'git = "${solver}"' Enter
Type 'expect = "${version}"'
Sleep 3s
Escape
Sleep 500ms
Type ":wq" Enter
Sleep 1s

Hide
Type "clear" Enter
Sleep 500ms
Show
Type 'scut build sweep.toml -Dhere="$PWD"' Enter
Wait+Screen@60s /Esc: abort/
Sleep 3s

# ${data}: Tab completes it, and the instances are counted.
Type "ins" Tab
Sleep 1s
Enter
Sleep 2s

# ${solver}: Tab lists both checkouts; two more Tabs step on to solver-dev.
Type "sol" Tab
Sleep 2s
Tab
Sleep 1s
Tab
Sleep 1s
Enter
Sleep 1s
Enter

# ${version}: not Enter, which on the last field builds.
Type "v1.0"
Sleep 6s

# Back to ${solver}: the value is selected, so typing replaces it.
Shift+Tab
Sleep 1s
Type "solver"
Sleep 5s
Enter
Sleep 1s
Enter

Wait@60s
Sleep 8s
