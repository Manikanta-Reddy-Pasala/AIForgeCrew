// Actions inbox — "things that need you" from Jira / Confluence / Email.
// Contract: aiforge_core/actions/README.md. Every field below `detail` is
// optional: sources fill what they have, the UI renders what is there.
import { j } from './core';

export type ActionSource = 'jira' | 'confluence' | 'email';
export type ActionState = 'new' | 'seen' | 'done' | 'snoozed';

export interface ActionPerson { name?: string; initials?: string }

export interface ActionThreadMsg {
  who?: string;
  author?: string;
  at?: number | string;
  text?: string;
  mine?: boolean;
  target?: boolean;
  ctx?: boolean;
}

export interface ActionRelated { source?: string; key?: string; title?: string; state?: string; url?: string }

export interface ActionDetail {
  issue_key?: string;
  status?: string;
  where?: string;
  relation?: string;
  priority?: string;
  due?: string;
  type?: string;
  status_from?: string;
  status_to?: string;
  comment_id?: string;
  mentioned?: boolean;
  thread?: ActionThreadMsg[];
  version_from?: number | string;
  version_to?: number | string;
  diff_url?: string;
  /** [["add"|"edit"|"del", text]] per README; {op, text} is accepted too. */
  changes?: Array<[string, string] | { op?: string; text?: string }>;
  related?: ActionRelated[];
  /** confluence updated_page: counts behind the "+3 sections, +12 / -4 lines" line */
  stats?: { sections_added?: number; sections_removed?: number; tables_changed?: number;
            lines_added?: number; lines_removed?: number; [k: string]: unknown };
  /** diff excerpt: [["a"|"d", text]] (or {op, text}) */
  difflines?: Array<[string, string] | { op?: string; text?: string }>;
  /** confluence inline comment: the page text the comment is on */
  highlight?: string;
  flagged?: boolean;
  important?: boolean;
  [k: string]: unknown;
}

export interface ActionAiOption { label: string; detail?: string }
export interface ActionAiSuggested { label: string; kind?: string }
export interface ActionAiContext { title?: string; url?: string; source?: string }

/** AI enrichment (null until the item is enriched). */
export interface ActionAi {
  summary?: string | null;
  ask?: string | null;
  /** Worth knowing even when nothing is asked. */
  note?: string | null;
  reply_expected?: boolean;
  due?: string | null;
  priority?: 'high' | 'medium' | 'low' | string | null;
  why?: string | null;
  key_points?: string[];
  decision_needed?: string | null;
  options?: ActionAiOption[];
  suggested_actions?: ActionAiSuggested[];
  draft_reply?: string | null;
  context?: ActionAiContext[];
  enriched_at?: number | null;
}

export interface ActionItem {
  id: string;
  ai?: ActionAi | null;
  source: ActionSource | string;
  kind: string;
  section?: string;
  title: string;
  url?: string;
  author?: ActionPerson;
  container?: string;
  occurred_at?: number;
  needs_reply?: boolean;
  waiting_since?: number | null;
  waiting_s?: number | null;
  snippet?: string;
  detail?: ActionDetail;
  ai_summary?: string | null;
  state: ActionState;
  snoozed_until?: number | null;
  first_seen?: number;
  updated_at?: number;
}

export interface ActionList { total: number; items: ActionItem[] }

export interface CountPair { total: number; unread: number }
export interface ActionCounts {
  waiting: CountPair;
  all_today: CountPair;
  all: CountPair;
  jira?: CountPair;
  confluence?: CountPair;
  email?: CountPair;
  sections?: Record<string, Record<string, number>>;
}

export interface ActionSourceStatus {
  label?: string;
  configured: boolean;
  enabled: boolean;
  connected: boolean;
  scope?: string;
  last_scan_at?: number | null;
  last_ok_at?: number | null;
  last_error?: string;
  last_count?: number;
  /** Account lookup failed; scanning goes on with a fallback identity. */
  identity_warning?: string;
  /** Why a source counts as not configured (e.g. email: SMTP only, no IMAP). */
  not_configured_reason?: string;
  identity?: { display?: string; ids?: string[]; emails?: string[] } | null;
}

export interface ActionStatus {
  sources: Record<string, ActionSourceStatus>;
  last_scan_at?: number | null;
  next_scan_at?: number | null;
  interval_s?: number;
  interval_env_managed?: boolean;
  scanning: boolean;
}

export interface ActionSettings {
  interval_s: number;
  only_involving_me: boolean;
  lookback_days?: number;
  retention_days?: number;
  ai_summary?: boolean;
  flag_important_mail?: boolean;
  notify_waiting_h?: number;
  skip_bots?: boolean;
  ai_enrich?: boolean;
  /** AI drafts may say yes to a deadline the item itself asks for. */
  draft_accept_deadlines?: boolean;
  /** Extra names / e-mails that mean "me" (used when a lookup fails). */
  my_handles?: string[];
  sources: Record<string, Record<string, unknown> & { enabled?: boolean }>;
  mail_sort?: MailSortSettings;
  effective_interval_s?: number;
  interval_env_managed?: boolean;
}

// ── Mail sorting (Jira / Confluence / Teams notification mail → folders) ──
export type MailSortTarget = 'jira' | 'confluence' | 'teams';
export const MAIL_SORT_TARGETS: MailSortTarget[] = ['jira', 'confluence', 'teams'];

/** A product folder, or "kw:<folder>" of a keyword rule. */
export type MailSortKey = string;

export interface MailKeywordRule {
  keywords: string[];
  folder: string;
  /** Only this kind of notification mail; "any" = all mail. */
  source: 'any' | MailSortTarget;
}

export interface MailSortSettings {
  enabled_targets: MailSortTarget[];
  folder_names: Record<MailSortTarget, string>;
  parent: string;
  extra_rules?: Record<string, { senders?: string[]; domains?: string[]; subject_prefixes?: string[] }>;
  keyword_rules?: MailKeywordRule[];
  auto_sort_mail: boolean;
  max_per_run: number;
}

export interface MailSortTargetPreview {
  folder: string;
  label?: string;
  count: number;
  exists?: boolean;
  enabled?: boolean;
  samples: { subject: string; folder?: string; reason?: string }[];
}

export interface MailSortPreview {
  ok: boolean;
  error?: string;
  hint?: string;
  targets: Record<MailSortKey, MailSortTargetPreview>;
  scanned: number;
  total?: number;
  max_per_run?: number;
  capabilities: { move: boolean; uidplus: boolean };
  mode?: 'move' | 'copy+expunge' | 'copy-only';
  errors?: string[];
}

export interface MailSortApply {
  ok: boolean;
  error?: string;
  hint?: string;
  run_id?: string | null;
  moved?: Record<MailSortKey, number>;
  errors?: string[];
  mode?: 'move' | 'copy+expunge' | 'copy-only';
  note?: string;
  more?: boolean;
  target_folders?: Record<MailSortKey, string>;
}

export interface MailSortRun {
  run_id: string;
  at: number;
  mode?: string;
  reason?: string;
  moved?: Record<MailSortKey, number>;
  count: number;
  undone?: boolean;
  undone_at?: number | null;
  restored?: number | null;
  errors?: string[];
  folders?: string[];
  samples?: string[];
}

export interface MailSortUndo {
  ok: boolean;
  error?: string;
  hint?: string;
  restored?: number;
  missing?: number;
  errors?: string[];
}

export interface MailTopicMail {
  subject: string; from: string; at: number; count: number;
  item_id?: string | null; waiting?: boolean; tagged?: boolean;
}
export interface MailTopic { topic: string; summary: string; action?: string | null; note?: string | null; mails: MailTopicMail[] }
export type MailTopicWindow = 'today' | '7d';
export interface MailTopics {
  running: boolean; topics: MailTopic[]; at?: number | null; error: string;
  mails: number; stale: boolean; model: boolean;
}

export interface ItemQuery {
  source?: string;
  section?: string;
  since?: number;
  include_done?: boolean;
  q?: string;
  needs_reply?: boolean;
  limit?: number;
}

function qs(p: Record<string, unknown>): string {
  const u = new URLSearchParams();
  for (const [k, v] of Object.entries(p)) {
    if (v === undefined || v === null || v === '') continue;
    u.set(k, String(v));
  }
  const s = u.toString();
  return s ? `?${s}` : '';
}

const enc = encodeURIComponent;
const JSON_HDR = { 'Content-Type': 'application/json' };

export const actionsApi = {
  items: (q: ItemQuery) => j<ActionList>(`/actions/items${qs({ ...q })}`),
  item: (id: string) => j<ActionItem>(`/actions/items/${enc(id)}`),
  counts: () => j<ActionCounts>('/actions/counts'),
  status: () => j<ActionStatus>('/actions/status'),
  scan: (source?: string) =>
    j<{ ok: boolean; started?: boolean; busy?: boolean; error?: string }>(
      `/actions/scan${qs({ source })}`, { method: 'POST' }),
  setState: (id: string, action: 'seen' | 'done' | 'snooze' | 'undo', until?: number) =>
    j<{ ok: boolean; item: ActionItem }>(`/actions/items/${enc(id)}/state`, {
      method: 'POST', headers: JSON_HDR,
      body: JSON.stringify(until ? { action, until } : { action }),
    }),
  markSeen: (body: { source?: string; section?: string; needs_reply?: boolean }) =>
    j<{ ok: boolean; updated: number }>('/actions/mark-seen', {
      method: 'POST', headers: JSON_HDR, body: JSON.stringify(body),
    }),
  enrich: (id: string, force = true) =>
    j<ActionItem>(`/actions/items/${enc(id)}/enrich${force ? '?force=1' : ''}`, { method: 'POST' }),
  draft: (id: string, tone: 'default' | 'shorter' | 'formal' = 'default', instructions?: string) =>
    j<{ draft: string }>(`/actions/items/${enc(id)}/draft`, {
      method: 'POST', headers: JSON_HDR,
      body: JSON.stringify(instructions ? { tone, instructions } : { tone }),
    }),
  /** Posts the reply in the source. Call ONLY after the user confirmed. */
  reply: (id: string, text: string, opts: { cc?: string[] } = {}) =>
    j<{ ok: boolean; url?: string; error?: string; hint?: string; to?: string[]; cc?: string[]; saved_to?: string; not_saved?: string }>(`/actions/items/${enc(id)}/reply`, {
      method: 'POST', headers: JSON_HDR,
      body: JSON.stringify(opts.cc ? { text, cc: opts.cc, confirm: true } : { text, confirm: true }),
    }),
  /** Email only: the reply into the mailbox's Drafts folder. Sends nothing. */
  saveDraft: (id: string, text: string, cc?: string[]) =>
    j<{ ok: boolean; error?: string; hint?: string; saved_to?: string }>(`/actions/items/${enc(id)}/save-draft`, {
      method: 'POST', headers: JSON_HDR, body: JSON.stringify(cc ? { text, cc } : { text }),
    }),
  /** Email only: who a reply goes to (sender) and who is copied (reply-all). */
  recipients: (id: string) =>
    j<{ to: string[]; cc: string[] }>(`/actions/items/${enc(id)}/recipients`),
  mailTopics: (w: MailTopicWindow) => j<MailTopics>(`/actions/mail-topics?window=${w}`),
  mailTopicsStart: (w: MailTopicWindow) => j<{ started: boolean }>(`/actions/mail-topics?window=${w}`, { method: 'POST' }),
  mailSortPreview: (body: { folders?: string[]; since_days?: number; folder_names?: Partial<Record<MailSortTarget, string>> } = {}) =>
    j<MailSortPreview>('/actions/mail-sort/preview', {
      method: 'POST', headers: JSON_HDR, body: JSON.stringify(body),
    }),
  /** Moves mail. Call ONLY from the user's click on "Move N emails". */
  mailSortApply: (body: { targets?: MailSortKey[]; folder_names?: Partial<Record<MailSortTarget, string>>;
                          folders?: string[]; since_days?: number }) =>
    j<MailSortApply>('/actions/mail-sort/apply', {
      method: 'POST', headers: JSON_HDR, body: JSON.stringify({ ...body, confirm: true }),
    }),
  mailSortRuns: () => j<{ runs: MailSortRun[] }>('/actions/mail-sort/runs'),
  mailSortUndo: (runId: string) =>
    j<MailSortUndo>(`/actions/mail-sort/runs/${enc(runId)}/undo`, {
      method: 'POST', headers: JSON_HDR, body: JSON.stringify({ confirm: true }),
    }),
  settings: () => j<ActionSettings>('/actions/settings'),
  saveSettings: (body: Partial<Omit<ActionSettings, 'mail_sort'>> & { mail_sort?: Partial<MailSortSettings> }) =>
    j<ActionSettings>('/actions/settings', {
      method: 'PUT', headers: JSON_HDR, body: JSON.stringify(body),
    }),
};
