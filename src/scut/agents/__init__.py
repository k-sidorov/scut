"""What scut tells an AI agent that operates it: documentation, in two forms.

* `scut.agents.manual`: ``scut agent-help``, the operating manual, as an
  onboarding page and chapters, and the Claude Code skill that points to them.
  Static: it ships with scut, and its hash says when an installed skill is stale.
* `scut.agents.briefing`: the end of that page, computed on the spot from the
  checkout it runs in: its configs, the campaigns built from them, and what
  needs attention.

Neither changes anything.  What they read (configs, `scut.campaigns`, the alert
store) belongs to the rest of scut and serves people as much as agents; only
the presentation for an agent lives here.
"""
