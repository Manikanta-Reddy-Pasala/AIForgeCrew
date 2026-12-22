# Actions inbox — backend core

Scans the configured Jira / Confluence / Email on a schedule and keeps one
list of "things that need you", with the user's own state (seen / done /
snoozed) kept across rescans.

```
periodic loop (every 60 s) ─► scanner.tick ─► due? (interval_s, default 900)
                                   │
                    scan_all ── lock (never two passes at once)
                       │ for each registered source: enabled? configured?
                       │   identity() (cached 6 h) → src.me
                       │   scan(since = last_ok - 120 s | now - lookback_days, cursor)
                       ▼
                  store.upsert (actions.db)  → prune(retention_days)
```

| Module | What |
|---|---|
| `model.py` | `ActionItem`, sections per tab, stable ids `"{source}:{native_id}:{kind}"` |
| `store.py` | SQLite `$AIFORGE_CONFIG_DIR/actions.db` (`AIFORGE_ACTIONS_DB_PATH` overrides): items + per-source cursor/last scan/error/identity |
| `settings.py` | `$AIFORGE_CONFIG_DIR/actions_settings.json`, GET/PUT merge |
| `unanswered.py` | `needs_reply(thread, identity)` — the one "waiting on you" rule |
| `scanner.py` | `scan_all`, `scan_one`, `tick`, `status`, periodic registration |
| `sources/` | one module per system: `jira.py`, `confluence.py`, `email.py` |
| `mail_topics.py` | recent mail grouped by topic with summaries (`GET/POST /api/actions/mail-topics?window=today\|7d`) |
| `mail_sort.py` | sort Jira / Confluence / Teams notification mail into IMAP folders (preview / apply / undo / auto) |

## Adding a source (Confluence, Email)

1. Create `aiforge_core/actions/sources/<name>.py`:

```python
from aiforge_core.actions.model import ActionItem, item_id, person
from aiforge_core.actions.sources import Source, register
from aiforge_core.actions.unanswered import Me, needs_reply

@register
class ConfluenceSource(Source):
    name = "confluence"                 # one of model.SOURCES
    label = "Confluence"
    default_settings = {"enabled": True, "spaces": []}   # lists are cleaned/merged

    def configured(self) -> bool: ...   # cheap, never raises
    def identity(self) -> dict:         # {"ok", "ids", "names", "emails", "display"}
        ...
    def scope(self) -> str:             # status card text, e.g. "ENG, PLAT"
        return ", ".join(self.cfg.get("spaces") or [])
    def scan(self, since: float, cursor):
        # self.cfg = this source's settings, self.common = global settings,
        # self.me = cached identity. Return (items, new_cursor). Raise on failure.
        ...
```

2. Add `"<name>"` to `BUILTIN` in `sources/__init__.py`.

That is all: settings, status, counts, scan and the API pick it up by name.

Rules for `scan`:
- Item ids must be stable across scans: `item_id(source, native_id, kind)`.
  Re-emitting an item is expected (overlap window) — the store keeps user state.
- If the event behind an id is newer (`occurred_at` moved forward), an item the
  user marked seen/done comes back as `new`. Snoozed items stay snoozed.
- `needs_reply` always follows the latest scan; re-emit an item with
  `needs_reply=False` once the user answered and it leaves "Waiting on you".
- Use `unanswered.needs_reply(thread, self.me)`; a thread message is
  `{"author", "at", "text", "mentions"?, "reply_to"?, "to"?, "direct"?}`.
  Set `detail["mentioned"] = True` on items whose wait is a mention
  (they land in the "Mentions" sub-section of "Waiting on you").
- `section` must be one of `model.SECTIONS[source]`.
- Tests: `tests/python/actions/` — use a fake client, never a real server.

## Item kinds and sections

| source | kind | section |
|---|---|---|
| jira | `assigned` | Assigned to you |
| jira | `status_change` | Status changes |
| jira | `comment`, `mention` | New comments |
| confluence | `new_page` | New pages |
| confluence | `updated_page` | Updated pages |
| confluence | `page_comment`, `mention` | Comments on your pages |
| email | `needs_reply` | Needs reply |
| email | `important` | Important updates |

"Waiting on you" = `needs_reply=true` (any source), oldest wait first; its
sub-section is `Mentions` (kind `mention` or `detail.mentioned`) else
`Direct to you` (`model.waiting_section`).

## API contract (all under the normal API token)

Item ids contain `:` and `#` — URL-encode them (`encodeURIComponent`) in paths.

### `GET /api/actions/items`

Query: `source`, `section`, `kind`, `since` (epoch s, on `occurred_at`),
`include_done` (bool, default false — also includes active snoozes),
`q` (search title/snippet/container/author/summary), `needs_reply` (bool),
`order` (`newest` default | `oldest`; `needs_reply=true` defaults to oldest
wait first), `limit` (≤1000, default 200), `offset`.

```json
{"total": 12,
 "items": [{
   "id": "jira:AF-512#10042:mention",
   "source": "jira", "kind": "mention", "section": "New comments",
   "title": "AF-512 · Standalone DC should reduce stock",
   "url": "https://jira.example/browse/AF-512",
   "author": {"name": "Arjun Mehta", "initials": "AM"},
   "container": "AF",
   "occurred_at": 1765800300.0,
   "needs_reply": true, "waiting_since": 1765800300.0, "waiting_s": 120540.0,
   "snippet": "@Mani K the migration touches productTxn — backfill?",
   "detail": {"issue_key": "AF-512", "status": "In Review",
              "where": "AF · In Review", "relation": "assigned to you",
              "priority": "High", "due": "", "type": "Task",
              "comment_id": "10042", "mentioned": true,
              "thread": [{"who": "Arjun Mehta", "at": 1765800300.0,
                          "text": "…", "mine": false, "target": true}]},
   "ai_summary": null,
   "state": "new", "snoozed_until": null,
   "first_seen": 1765800400.0, "updated_at": 1765800400.0}]}
```

`detail` keys by kind (all optional — render what is there):
- jira all: `issue_key, status, where, relation, priority, due, type`
- `status_change`: `status_from, status_to`
- `comment` / `mention`: `comment_id, thread[], mentioned`
- confluence `updated_page`: `version_from, version_to, diff_url, changes[]`
  (`[["add"|"edit"|"del", "text"], …]`)
- any: `related[]` (`{"source","key","title","state"}`)

### `GET /api/actions/items/{id}` → one item (404 if unknown)

### `GET /api/actions/counts`

Open items only (not done, not in an active snooze); `unread` = state `new`.
```json
{"waiting": {"total": 5, "unread": 4},
 "all_today": {"total": 7, "unread": 5},
 "all": {"total": 15, "unread": 9},
 "jira": {"total": 5, "unread": 3},
 "confluence": {"total": 0, "unread": 0},
 "email": {"total": 0, "unread": 0},
 "sections": {"jira": {"Assigned to you": 2, "Status changes": 2, "New comments": 1},
              "confluence": {}, "email": {},
              "waiting": {"Mentions": 3, "Direct to you": 2}}}
```

### `GET /api/actions/status`
```json
{"sources": {"jira": {"label": "Jira", "configured": true, "enabled": true,
                      "connected": true, "scope": "AF, OPS",
                      "last_scan_at": 1765800400.0, "last_ok_at": 1765800400.0,
                      "last_error": "", "last_count": 9,
                      "identity": {"display": "Mani K", "ids": ["…"], "emails": ["…"]}}},
 "last_scan_at": 1765800400.0, "next_scan_at": 1765801300.0,
 "interval_s": 900, "interval_env_managed": false, "scanning": false}
```
`connected` = configured and the last scan succeeded. `next_scan_at` is null
when automatic scans are off. A source not registered yet (e.g. email before
its agent lands) is simply absent — show it as "not configured".

### `POST /api/actions/scan[?source=jira][&wait=true]`
- default: starts in the background → `{"ok": true, "started": true}`;
  already running → `{"ok": false, "busy": true, "error": "…"}`. Poll
  `/status` (`scanning`) then refetch.
- `wait=true` → the pass result:
```json
{"ok": true, "pruned": 0, "scanned_at": 1765800400.0,
 "results": [{"source": "jira", "ok": true, "count": 9,
              "inserted": 3, "updated": 6, "resurfaced": 0},
             {"source": "email", "ok": true, "skipped": "not_configured"}]}
```
Unknown source → 404.

### `POST /api/actions/items/{id}/state`
Body `{"action": "seen"|"done"|"snooze"|"undo", "until": <epoch s, snooze only>}`
→ `{"ok": true, "item": {…}}`. `undo` restores the state before the last
change (never back into a snooze). 400 bad action / snooze without a future
`until`; 404 unknown id.

### `POST /api/actions/mark-seen`
Body `{"source"?: "jira", "section"?: "Status changes", "needs_reply"?: true}`
→ `{"ok": true, "updated": 4}` (every matching `new` item → `seen`).

### `GET /api/actions/settings` / `PUT /api/actions/settings`
PUT merges (per source too) and returns the same shape as GET:
```json
{"interval_s": 900, "only_involving_me": true, "lookback_days": 7,
 "retention_days": 30, "ai_summary": true, "flag_important_mail": true,
 "notify_waiting_h": 24, "skip_bots": true,
 "sources": {"jira": {"enabled": true, "projects": ["AF", "OPS"]}},
 "effective_interval_s": 900, "interval_env_managed": false}
```
`interval_s`: 0 = only on "Scan now"; otherwise clamped to 60 s … 24 h.
`AIFORGE_ACTIONS_SCAN_S` overrides it (`interval_env_managed: true`).
List values accept an array, or a comma-separated string for keys the source declares as lists in `default_settings`.

## Email source

`sources/email.py` (`name = "email"`), IMAP only, through the same mailbox
config as the `email_read` tool (env wins, else Settings → Integrations →
Email; SSL/plain, verified TLS, egress policy, 30 s socket timeout).

- **identity**: IMAP user, SMTP From, SMTP user + `aliases` (addresses only).
- **scan**: per watched folder `select` read-only, `UID SEARCH [UID last+1:*]
  SINCE <date>`, `UID FETCH BODY.PEEK[]<0.65536>` (never marks read). Cursor
  `{"folders": {name: {"uidvalidity", "last_uid"}}, "sent": {...}, "threads": {...}}`;
  a UIDVALIDITY change re-reads the folder from `since`. The Sent folder
  (`sent_folder`, else SPECIAL-USE `\Sent`, else "Sent" / "Sent Items" /
  "[Gmail]/Sent Mail" …) is read headers-only to find my replies.
- **threads**: root Message-ID (References[0], else In-Reply-To, else own id;
  a "Re:" without either joins by normalised subject). `threads` in the cursor
  is a memo (≤300 threads × 8 messages, pruned at `retention_days`) so a
  reply sent later, or a new message in an old thread, re-emits the item.
- **needs_reply** ("Needs reply"): `unanswered.needs_reply` where an incoming
  message is "to me" only if I am in To, and it has no List-Id /
  List-Unsubscribe, Precedence bulk/list/junk, Auto-Submitted, or no-reply
  sender. A thread that waited stays a `needs_reply` item (re-emitted with
  `needs_reply=false` once answered).
- **important** ("Important updates"), with `flag_important_mail` on and the
  thread never waiting on me: VIP sender/domain, subject keyword (word match),
  or me in Cc (not To) with ≤ `small_thread_max` recipients. `ai_classify(item)`
  is the (no-op) hook for an AI pass.
- **detail**: `folder, where, thread_id, message_count, from, to, cc,
  message_id, thread[] ({who, from, at, text, mine, message_id, target?})`;
  needs_reply adds `reply {to, subject, in_reply_to, references[]}`, important
  adds `reason, list_id`. Reply in thread: `email_send` with
  `in_reply_to=reply.in_reply_to, references=reply.references`.
- **settings** (`sources.email`): `folders` ["INBOX"], `sent_folder` "",
  `aliases` [], `vip_senders` [], `keywords` [security, deadline, approval,
  invoice, outage, action required], `max_messages` 300 (newest per folder per
  scan), `small_thread_max` 5.
- **bounds**: one unreadable message is skipped; a 150 s scan deadline stops
  early and the UID cursor resumes from the last message read.

## Mail sorting (`mail_sort.py`)

One click (Actions → Email → "Sort Jira, Confluence & Teams mail") moves
notification mail out of the Inbox into its own IMAP folder. Same mailbox
config / TLS (`email` scope) / egress as the Email source.

**Detection** (`classify(msg, Ctx)`, headers only — `BODY.PEEK[HEADER]`, never
marks read). Conservative: mail from a person stays, even when it mentions a
Jira key, "Confluence" or "Teams".

| target | moved when |
|---|---|
| jira | `X-JIRA-FingerPrint`; Message-ID `<JIRA.…>`; sender `jira@` / `jira-…@` on `*.atlassian.net`, an `X-Atlassian-*` mail, the configured Jira host's domain, or an automated sender; display "… (Jira)" from such a sender; an automated mail In-Reply-To a `<JIRA.…>` id; List-Id with "jira" from an Atlassian sender |
| confluence | Message-ID `<confluence.…>` or `…JavaMail.confluence@…`; sender `confluence@…` (same sender rules); display "… (Confluence)" |
| teams | sender on `teams.microsoft.com` / `teams.mail.microsoft`; display "Microsoft Teams" / "<Person> in Microsoft Teams" from a Microsoft domain or an automated sender; an `X-MS-*` / `X-Microsoft-*` header mentioning Teams, or a notification subject ("… sent you a message", "You have N new messages in …", "New activity in Teams", "… mentioned you in …", "missed messages"), each only with an automated Microsoft sender |
| any | `mail_sort.extra_rules.<target>`: `senders` (exact), `domains` (or subdomain), `subject_prefixes` — the user's own rules, checked first |
| any folder | `mail_sort.keyword_rules`: `[{keywords, folder, source}]`, first match wins, ahead of the folders above. Any keyword in the subject or sender (whole words, any case; `invoice*` = any ending). `source`: `any`, or only `jira` / `confluence` / `teams` notification mail. `folder`: an existing one or created; a trash name = the mailbox's own trash. Target id `kw:<folder>` in preview / apply / runs |

An Atlassian sender (`*.atlassian.net`, `X-Atlassian-*`, configured host
domain) whose product the headers do not say → the first 2 KB of the body
(`BODY.PEEK[TEXT]<0.2048>`) is checked for a link to the configured Jira /
Confluence host (`/browse/…` = Jira, `/wiki/…`, `/display/…` = Confluence).

**Moves**: target folders are created when missing (names from settings; the
server's LIST delimiter, the personal NAMESPACE prefix such as `INBOX.`, and an
optional `parent`; an existing folder matching case-insensitively is reused).
Mode per server capability (read after login):
`move` = `UID MOVE`; `copy+expunge` (UIDPLUS) = `UID COPY` + `+FLAGS.SILENT (\Deleted)`
+ `UID EXPUNGE <exactly those UIDs>` (a failed expunge un-flags them); `copy-only`
(neither) = `UID COPY`, originals left in place and reported. Never a bare
`EXPUNGE`; messages already flagged `\Deleted` are skipped. Batches of 200,
one failed batch is reported and the rest continue; at most `max_per_run`
moves per run (`more: true` when some were left); ≤ 20 000 newest headers
examined per folder. Never sorted out of: Sent (SPECIAL-USE `\Sent`, the
`sent_folder` setting, common names), Drafts / Trash / Junk, the target folders.

**Log** `$AIFORGE_CONFIG_DIR/mail_sort_runs.json` (last 50 runs):
`{run_id, at, reason: user|auto, mode, moves: [{from_folder, to_folder, target,
message_id, subject, uid, new_uid}], moved, errors, undone}` — `new_uid` from
`COPYUID` when the server sends it.

**Undo**: per logged move, `UID SEARCH HEADER Message-ID` in the target folder,
then moved back the same way; the run is marked undone. A `copy-only` run cannot
be undone (removing the copies would need a full EXPUNGE).

**Auto-sort**: `mail_sort.auto_sort_mail` (default off). The Email scan
classifies every new message it reads; notification mail never becomes an
Actions item (it is not "needs reply"), and with auto-sort on it is moved after
the scan over the same connection (only the newly scanned UIDs; never Sent).
Mail a keyword rule moves still becomes an Actions item unless it is notification
mail. A mail already moved once (run log) that is back in its folder is left there.

**Safety**: writes run inside `egress.mailbox_write(reason)` — own-mailbox
writes with no recipients are allowed for the user's confirmed click
(`confirm: true`) or the owner's auto-sort setting, even unattended; an
`email_send` inside the block is still judged by the normal rule.
`AIFORGE_EGRESS_OFF` / `AIFORGE_EMAIL_DISABLE` / the host allowlist still win.

**Settings** (`PUT /api/actions/settings` merges per key):
```json
"mail_sort": {"enabled_targets": ["jira", "confluence", "teams"],
              "folder_names": {"jira": "Jira", "confluence": "Confluence", "teams": "Teams"},
              "parent": "",
              "extra_rules": {"jira": {"senders": [], "domains": [], "subject_prefixes": []}, "…": {}},
              "keyword_rules": [{"keywords": ["invoice*"], "folder": "Finance", "source": "any"}],
              "auto_sort_mail": false, "max_per_run": 5000}
```

### `POST /api/actions/mail-sort/preview`
Body `{"folders"?: ["INBOX"], "since_days"?: 30, "folder_names"?: {...}}` — read-only (`EXAMINE`).
```json
{"ok": true, "scanned": 20, "total": 14, "max_per_run": 5000, "mode": "move",
 "capabilities": {"move": true, "uidplus": true}, "errors": [],
 "targets": {"jira": {"folder": "Jira", "exists": false, "count": 5, "enabled": true,
                      "samples": [{"subject": "[JIRA] (AF-512) …", "folder": "INBOX",
                                   "reason": "X-JIRA-FingerPrint header"}]},
             "confluence": {…}, "teams": {…}}}
```
### `POST /api/actions/mail-sort/apply`
Body `{"confirm": true, "folders"?, "since_days"?, "targets"?: ["jira"], "folder_names"?}`;
without `confirm` → `{"ok": false, "error": "confirm_required"}`, nothing touched.
→ `{"ok", "run_id", "moved": {"jira": 5, "confluence": 5, "teams": 4},
"errors": [], "mode": "move|copy+expunge|copy-only", "target_folders", "more", "note"?}`.
### `GET /api/actions/mail-sort/runs` → `{"runs": [{run_id, at, mode, reason, moved, count, undone, samples[], errors[]}]}`
### `POST /api/actions/mail-sort/runs/{run_id}/undo`
Body `{"confirm": true}` → `{"ok", "restored", "missing", "missing_samples", "errors"}`;
404 unknown run; `already_undone`, `copy_only_run` errors.

Refusals (all endpoints): `email_disabled`, `email_not_configured`,
`email_egress_disabled`, `host_not_allowed`, `imap_failed` (+ `hint`).

## AI enrichment + reply (`enrich.py`, `reply.py`)

Per item, an AI read of the thread: summary, what is asked of you, priority,
the decision + options, suggested actions, a draft reply and related items —
so the page can be acted on without opening Jira / Confluence / mail.

```
scan pass ends ─► enrich.kick() (background thread, one at a time, never blocks the scan)
                    └ enrich_pending: open items with needs_reply OR kind important/assigned,
                      newest first, content hash changed since last enrich,
                      max AIFORGE_ACTIONS_ENRICH_MAX (default 20) model calls per pass;
                      a failure → item.ai_error (same content retried after 1 h)
```

- Off when setting `ai_enrich` is false or no model is configured. Model =
  role `summarizer` (else the `chat` / `doer` row; `AIFORGE_ACTIONS_ENRICH_ROLE`
  overrides) through `llm.client.complete` (same routing / failover).
- The model's JSON is clamped to the shape below; `context` is built by code
  from Jira keys / URLs found in the item text, matched against stored items
  (an unmatched key gets no link; the model cannot add URLs).
- Store columns `ai`, `ai_hash`, `ai_error`, `ai_error_hash`, `ai_at` are added
  to an existing `actions.db` on first open. `ai_summary` mirrors `ai.summary`.

Every item now carries `"ai"` (null until enriched) and `"ai_error"` (null or text):

```json
"ai": {"summary": "2-4 sentences", "ask": "one line | null", "note": "worth knowing, one line | null", "reply_expected": true,
       "due": "Thursday | null", "priority": "high|medium|low", "why": "one line",
       "key_points": ["≤5"], "decision_needed": "… | null",
       "options": [{"label": "…", "detail": "…"}],          // ≤4, only with a decision
       "suggested_actions": [{"label": "Reply", "kind": "reply|open|create_task|approve|assign|snooze|done"}],
       "draft_reply": "… | null", "context": [{"title": "…", "url": "…", "source": "jira"}],
       "enriched_at": 1765800400.0}
```

### `POST /api/actions/items/{id}/enrich[?force=1]`
Synchronous; returns the full item. Unchanged content with an existing `ai`
is returned as-is unless `force`. A model failure → 200 with `ai_error` set.
404 unknown id; 409 no model configured.

### `POST /api/actions/items/{id}/draft`
Body `{"tone": "default"|"shorter"|"formal", "instructions"?: "…"}` →
`{"draft": "plain text, no sign-off/name"}`. 400 bad tone, 409 no model,
502 model failed (or nothing grounded was left).

Grounding (drafts here and `ai.draft_reply`): the prompts forbid any
commitment, date, time, number or name not in the item / instructions, and
`ground_draft` checks the result — a date/time phrase or number not found in
the item text + instructions → one regeneration with a stricter note, then
the offending sentences are dropped.

### `POST /api/actions/items/{id}/reply`
Body `{"text": "…", "confirm": true, "to"?: ["…"]}` (`to`: email only, narrows
the recipients; each must be a thread participant). Without `confirm: true` →
`{"ok": false, "error": "confirm_required"}` and nothing is sent.
→ `{"ok": true, "url": "…|null", "item": {…}}` (item marked `done`,
`detail.replied = {at, url}`, kept across rescans) or
`{"ok": false, "error", "hint"?}` (item unchanged).

| source | posts | needs in `detail` |
|---|---|---|
| jira | comment on the issue (`jira_comment`) | `issue_key` (else from the id) |
| confluence | reply under `comment_id` for `page_comment` / `mention`, else a page comment | `page_id`, `comment_id` |
| email | `email_send` in the thread (`in_reply_to` / `references`); plain send with `Re: subject` when the installed `email_send` has no thread args | `reply {to, subject, in_reply_to, references}` (else `from`, `message_id`) |

Jira / Confluence writes run inside `egress.system_write` (the user confirmed
the text); the host must still be a configured writable integration host.
Email goes out inside `egress.confirmed_email_send`: the user's confirm makes
that ONE send attended, and only when every recipient is a thread participant
(`detail.reply.to`, else the sender). Another recipient →
`{"ok": false, "error": "recipient_not_in_thread"}` (and the egress check
refuses it too). An agent's own `email_send` with nobody attached is still
`unattended_write_refused`.

## Confluence source

`sources/confluence.py` (`name = "confluence"`, settings `{"enabled", "spaces": []}`;
empty `spaces` = every space the token can see, capped). Uses the Confluence
integration config (`CONFLUENCE_BASE_URL` / token, Server/DC or Cloud) through
`runtime/tools/confluence/_activity.py` (`confluence.activity`): a Cloud site
URL without `/wiki` gets it added, so `/rest/api/…` → `/wiki/rest/api/…`.

- `identity()`: `GET /rest/api/user/current` → ids = accountId (Cloud) /
  userKey + username (Server) + email + displayName. Anonymous → `ok: false`.
- Windows are relative CQL (`now("-Nm")`), never absolute dates.
- Pages: `type = page AND lastmodified >= …` + `space in (…)`; with
  `only_involving_me` → `(space in (…) OR creator/contributor/watcher/mention = currentUser())`.
  - `new_page` (created in window, not by me, not a bot): `detail` =
    `page_id, space, space_name, where ("ENG · parent title"), relation, version, created`.
  - `updated_page` (edited in window by someone else, version > 1):
    `version_from` (version seen at the last scan, else to-1), `version_to`,
    `diff_url` (`/pages/diffpagesbyversion.action?pageId=…&selectedPageVersions=a&selectedPageVersions=b`),
    `editor`, `edit_message`, `changes` (`[["add"|"edit"|"del", text]…]`, ≤15:
    sections added/removed, edited sections, table row changes "a → b"),
    `stats` (`sections_added/removed/edited, tables_changed, lines_added/removed`),
    `difflines` (`[["a"|"d", line]…]`, ≤12, headings as `## X`), `thread`
    (one "Edited the page …" entry), `diff_error` if a version read failed.
    Snippet `v14 → v17 · +2 sections, 1 table changed, +6 / -2 lines · Edit note: "…"`.
    ≤10 diffs per scan (2 storage reads each, ≤120k chars, ≤4000 lines).
- Comments: two CQL reads — `type = comment AND created >= … AND (mention OR creator = currentUser())`,
  then recent comments (space-scoped only when `only_involving_me` is off).
  Their pages (≤25 per scan; mention/mine first) get ALL comments read once
  (`/child/comment?depth=all&location=footer&location=inline`, expand body,
  history, version, ancestors, inline properties) and rebuilt into threads
  (root + replies by `ancestors`).
  - `mention`: comment mentioning me (`<ri:user ri:account-id|ri:userkey|ri:username>`
    or `@Name`), up to `retention_days` old (re-emitted when the page gets a new
    comment, e.g. my answer) — `detail.mentioned = true`.
  - `page_comment`: new comment by someone else on a page I created / contributed
    to (CQL `id in (…) AND (creator OR contributor = currentUser())`), or a reply
    to my comment (`relation: "reply to you"`, waits as "Direct to you").
  - Both: section "Comments on your pages", id `confluence:{pageId}#{commentId}:{kind}`,
    `needs_reply` from `unanswered.needs_reply(thread from this comment)`;
    `detail` = `page_id, page_title, space, where, relation, comment_id,
    inline, highlight (inline selection), thread[]`.
- Cursor: `{"t": last scan, "versions": {pageId: [from, to]}}` (≤2000 pages).
- Bots (`accountType: app`, names ending "bot", "Confluence Automation") skipped when `skip_bots`.
- Tool change: `confluence_comments({"id", "detail": true})` adds `author,
  author_id, created, parent_id, location, highlight` (default output unchanged).
