# Records "Your first local campaign" (docs/local.rst), config and commands as
# written there, with VHS (https://github.com/charmbracelet/vhs).  From the
# repository root, on a Linux machine without Slurm, with scut installed:
#
#   vhs docs/_static/first-campaign.tape

Output docs/_static/first-campaign.gif
Output docs/_static/first-campaign.mp4

Require scut
Require python3

Set Width 1920
Set Height 1080
Set FontFamily "Iosevka Term"

# A throwaway directory, and scut's own config and state inside it: the recording
# shows none of your alerts and adds nothing to your list of campaigns.
Hide
Type `cd "$(mktemp -d)"` Enter
Type `export XDG_CONFIG_HOME="$PWD/.config" XDG_STATE_HOME="$PWD/.state"` Enter
Type "clear" Enter
Sleep 1s
Show

Type "mkdir first-campaign && cd first-campaign" Enter
Sleep 1s

# --clean: stock Vim with syntax highlighting, so no plugin of yours (auto-pairs,
# auto-indent) changes what the typing produces.
Type "vim --clean sweep.toml" Enter
Sleep 1s
Type "i"
Type 'experiment_root = "${here}/experiments"' Enter
Enter
Type "[input.example]" Enter
Type 'arguments = ["config", "path|${here}/*.toml"]' Enter
Enter
Type "[factors]" Enter
Type "seed = [1, 2]" Enter
Enter
Type "[program.example]" Enter
Type `command = ["python3", "-c", "import sys; print('seed:', sys.argv[1])", "${seed}"]`
Sleep 3s
Escape
Sleep 500ms
Type ":wq" Enter
Sleep 1s

Type "scut doctor" Enter
Wait@60s
Sleep 5s

Type 'scut build sweep.toml -Dhere="$PWD"' Enter
Wait@60s
Sleep 3s

Type "scut plan" Enter
Wait@60s
Sleep 10s

Type "scut submit --local --jobs 1" Enter
Wait@60s
Sleep 4s

Type "scut status" Enter
Wait@60s
Sleep 5s
