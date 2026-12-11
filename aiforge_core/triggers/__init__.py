"""Assign-to-agent triggers: work starts from the team's own tracker.

Someone, in Jira (Cloud or Server/DC), GitLab or GitHub,

* assigns an issue to the AIForge bot user, or
* adds the configured label (default ``aiforge``), or
* writes ``@aiforge <instruction>`` in a comment,

and an internal ticket is created (or updated — never duplicated) that links
back to the issue. The runner then works it like any other ticket, and the
issue hears about it: a comment when work starts, when a PR/MR opens, when
the run is blocked or needs an answer, and when it is done. A human reply to a
clarification question is folded back into the ticket and the ticket resumes.

Modules:

* :mod:`.config`    — per-source settings (Settings → Triggers), global switch
* :mod:`.state`     — poll cursors + the linked-ticket index, persisted
* :mod:`.model`     — the tracker-neutral issue / comment shapes
* :mod:`.detect`    — which of the three triggers an issue carries
* :mod:`.sources`   — one adapter per tracker (HTTP only through ``.http``)
* :mod:`.intake`    — issue → ticket upsert
* :mod:`.writeback` — ticket progress → issue comments (+ optional Jira
  transitions), clarification replies → ticket
* :mod:`.service`   — the poll pass, the webhook entry point, test-connection
* :mod:`.webhook`   — signature / shared-secret checks + payload parsing

Off unless enabled per source in Settings; ``AIFORGE_TRIGGERS=0`` turns the
whole feature off regardless.
"""
