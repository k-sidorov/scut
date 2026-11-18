---
id: refusals
order: 5
group: happened
situation: a command refused (exit 1, "remedy")
summary: what a refusal means, and the ones only the user can resolve
---
# Refusals

A refusal exits 1, and with `--json` prints `{"error": ..., "remedy": ...}`. Act on
`remedy`; do not try to work around the refusal. Some only the user can resolve:

- **Lingering off.** User timers stop at logout, so scut refuses to schedule.
  Relay the remedy (`sudo loginctl enable-linger $USER`) to the user. Do not run
  sudo yourself. Pass `--no-linger-check` only if the user confirms the session will
  stay logged in.
- **The systemd user manager is not reachable.** You are probably not in a login
  session on that machine. Tell the user.
