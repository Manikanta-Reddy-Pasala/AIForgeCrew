# Project routing

The ticket runner works on a ticket inside a git worktree of ONE repository: a
directory under the worktree root (`AIFORGE_WORKTREE_ROOT`, default
`~/codeRepo`, or the base folder set in Settings). It finds that directory from
`ticket.project`. Tickets created without a project (from a form, chat, an
integration) used to block with `no target repo for project=None`.

A **routing file** lets the deployment pick the project from the ticket's own
words. The file is deployment data: AIForge ships no routes.

## Turning it on

| Setting | Meaning |
|---|---|
| `AIFORGE_PROJECT_ROUTES=/path/to/routes.yaml` | use this file (YAML, or JSON when it ends in `.json`) |
| `AIFORGE_PROJECT_ROUTES=off` | routing off (`0`, `false`, `none` work too) |
| unset | use `<AIFORGE_CONFIG_DIR>/project_routes.yaml` (`.yml`, `.json`) if it exists, else routing is off |

The variable must be set in the environment of the ticket runner process. The
file is re-read when it changes; no restart is needed for edits.

## Format

```yaml
default_project: web-app      # optional: used when nothing matches, or on a tie
default_also: [billing-api]   # optional: related repos when the default is used
min_score: 1                  # optional: a lower score counts as no match
rules:
  - project: web-app          # one directory name under the worktree root
    also: [billing-api]       # optional: related repos (see below)
    match:
      keywords: [dashboard, "report builder", checkout page]
      prefixes: ["[web]", "UI:"]   # optional
  - project: billing-api
    match:
      keywords: [invoice, refund, ledger]
```

## How a project is picked

Only for a ticket with no `project` whose root ticket has none either (a child
ticket always runs in its root's repository).

1. Each rule is scored on the ticket title and body. A keyword found in the
   title scores 3, in the body 1 (both can count). Matching is case-insensitive
   and on word boundaries (`dashboard` does not match `dashboards`); spaces in a
   keyword match any whitespace. A title that starts with one of the rule's
   `prefixes` scores 100.
2. Rules whose project is not a directory under the worktree root are ignored.
3. The highest score wins. A tie between two different projects, or no score
   reaching `min_score`, falls to `default_project`.
4. The default is a fallback only: when the ticket text names a repository
   directory itself, the existing resolver's choice is kept.
5. Nothing matched and no usable default: the ticket blocks as before, and the
   error now points at `AIFORGE_PROJECT_ROUTES`.

The choice is written to the ticket: `project` is set, `metadata.project_route`
holds `{project, also, matched, score, reason, source: "routes"}`, and a
`project_routed` event says why.

## Related repositories (`also`)

A run edits one repository. `also` lists repositories that often need a matching
change; the ones that exist under the worktree root are recorded in
`metadata.project_route.also` and named in the seed prompt the planner and doer
read, so the summary can call out follow-up work in them.

## Validation

A file that cannot be read or parsed, or has the wrong shape (no `rules` list,
a bad `default_project` or `default_also`, a non-positive `min_score`, nothing usable), logs a
warning and turns routing off; it never stops the runner. A single bad rule (a
project that is not a plain directory name, no keywords or prefixes) is skipped
with a warning and the other rules still apply.
