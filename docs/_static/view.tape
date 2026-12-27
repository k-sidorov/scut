# Records view.gif and view.mp4, shown in the README and docs/view.rst, with VHS
# (https://github.com/charmbracelet/vhs).  From the repository root:
#
#   vhs docs/_static/view.tape
#
# It logs in to DelftBlue and reads a real campaign, so it needs that account.
# It also writes an archive of the filtered tasks to /scratch/$USER there.

Output docs/_static/view.gif
Output docs/_static/view.mp4

Set Width 1920
Set Height 1080
Set FontFamily "Iosevka Term"

# Hide ... Show: the commands in between run, but are not recorded.  Each Wait
# blocks until its text is on screen, so no key is typed before the TUI is ready.

Type "ssh login.delftblue.tudelft.nl" Enter
Hide
Wait+Line@60s /[$] *$/
# Keep the login banner (IP address, last login, quota) out of the recording.
Type "clear" Enter
Sleep 1s
Show
Sleep 1s

Type "cd ~/scut && uv run scut view /scratch/ksidorov/scut-experiments/cp26-corrigendum/scheduling/experiments/latest/tasks.json" Enter
Sleep 1s
Hide
# "refreshed HH:MM:SS" replaces "reading…" once the campaign is fully read.
Wait+Screen@480s /refreshed/
Show
Sleep 4s

Type "/" Type "solver=*-lb" Enter Sleep 5s

Type "/" Type "solver=*-lb state=failed|killed" Enter Sleep 5s

# One of those tasks up close, then back to the filtered table.
Enter
Hide
# "copy command" is in the footer of the task's screen only.
Wait+Screen@120s /copy command/
Show
Sleep 4s
PageDown Sleep 3s
PageDown Sleep 3s
PageUp Sleep 1s
PageUp Sleep 2s
# Closes the task; the filter stays, so `z` still archives only what is shown.
Escape Sleep 2s

Type "z"
Hide
Wait+Screen@120s /Archive the/
Show
Sleep 2s
Enter

# Timelapse of the progress bar: each line records 0.1 s out of every 1.1 s.
# 40 lines cover about 44 s of archiving in 4 s of video.
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms
Hide Sleep 1s Show Sleep 100ms

# If it is still running, skip to the end.
Hide
Wait+Screen@300s /wrote /
Show
Sleep 4s
# Closes the finished dialog.
Escape Sleep 1s

Type "q" Sleep 1s
