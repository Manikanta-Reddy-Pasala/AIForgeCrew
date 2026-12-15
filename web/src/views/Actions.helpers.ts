import type { ActionItem, ActionDetail } from '../api/actions';

export type TabKey = 'waiting' | 'jira' | 'conf' | 'mail' | 'all';
export const TAB_ORDER: TabKey[] = ['waiting', 'jira', 'conf', 'mail', 'all'];

/** URL hash ↔ API source name. */
export const TAB_SOURCE: Record<TabKey, string | undefined> = {
  waiting: undefined, jira: 'jira', conf: 'confluence', mail: 'email', all: undefined,
};

export const SRC_META: Record<string, { letter: string; cls: string; label: string; open: string }> = {
  jira:       { letter: 'J', cls: 'jira', label: 'Jira',       open: 'Open in Jira' },
  confluence: { letter: 'C', cls: 'conf', label: 'Confluence', open: 'Open in Confluence' },
  email:      { letter: '@', cls: 'mail', label: 'Email',      open: 'Open mail' },
  teams:      { letter: 'T', cls: 'teams', label: 'Teams',     open: 'Open in Teams' },
};
export const srcMeta = (s: string) =>
  SRC_META[s] || { letter: (s || '?')[0].toUpperCase(), cls: 'other', label: s, open: 'Open' };

export const TAB_SECTIONS: Record<TabKey, string[]> = {
  waiting: ['Mentions', 'Direct to you'],
  jira: ['Assigned to you', 'Status changes', 'New comments'],
  conf: ['New pages', 'Updated pages', 'Comments on your pages'],
  mail: ['Needs reply', 'Important updates'],
  all: [],
};

export const TAB_LABEL: Record<TabKey, string> = {
  waiting: 'Waiting on you', jira: 'Jira', conf: 'Confluence', mail: 'Email', all: 'All',
};

export function tabFromHash(hash: string): TabKey {
  const t = hash.replace(/^#/, '') as TabKey;
  return TAB_ORDER.includes(t) ? t : 'waiting';
}

/** Mirrors model.waiting_section on the server. */
export function waitingSection(it: ActionItem): string {
  return it.kind === 'mention' || it.detail?.mentioned ? 'Mentions' : 'Direct to you';
}

export function isMention(it: ActionItem): boolean {
  return it.kind === 'mention' || !!it.detail?.mentioned;
}

/** "2 d 4 h", "6 h", "12 min" */
export function fmtDuration(sec: number): string {
  const s = Math.max(0, Math.floor(sec));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d > 0) return h ? `${d} d ${h} h` : `${d} d`;
  if (h > 0) return `${h} h`;
  if (m > 0) return `${m} min`;
  return 'just now';
}

export function waitSeconds(it: ActionItem, now = Date.now() / 1000): number | null {
  if (!it.needs_reply) return null;
  if (typeof it.waiting_s === 'number') return it.waiting_s;
  if (it.waiting_since) return now - it.waiting_since;
  return null;
}

export function ago(ts?: number | null, now = Date.now() / 1000): string {
  if (!ts) return 'never';
  const d = now - ts;
  if (d < 45) return 'just now';
  return `${fmtDuration(d)} ago`;
}

export function inFrom(ts?: number | null, now = Date.now() / 1000): string {
  if (!ts) return '';
  const d = ts - now;
  if (d <= 30) return 'due now';
  return fmtDuration(d);
}

/** "Today 09:20", "Sun 18:05", "12 Dec" */
export function whenLabel(ts?: number | string | null): string {
  if (ts === undefined || ts === null || ts === '') return '';
  const ms = typeof ts === 'number' ? ts * 1000 : Date.parse(ts);
  if (!Number.isFinite(ms)) return String(ts);
  const d = new Date(ms);
  const now = new Date();
  const hm = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });
  if (d.toDateString() === now.toDateString()) return `Today ${hm}`;
  const days = (now.getTime() - ms) / 86400000;
  if (days < 6.5 && days > 0) return `${d.toLocaleDateString([], { weekday: 'short' })} ${hm}`;
  return d.toLocaleDateString([], { day: 'numeric', month: 'short' });
}

export function startOfToday(): number {
  const d = new Date();
  d.setHours(0, 0, 0, 0);
  return d.getTime() / 1000;
}

const AV_COLORS = ['#d9480f', '#2b8a3e', '#1971c2', '#862e9c', '#c2255c', '#0b7285',
                   '#e67700', '#5f3dc4', '#364fc7', '#a61e4d', '#087f5b', '#5c940d'];
export function avatarColor(name: string): string {
  let h = 0;
  for (const c of name || '?') h = (h * 31 + c.charCodeAt(0)) >>> 0;
  return AV_COLORS[h % AV_COLORS.length];
}
export function initialsOf(name: string): string {
  const parts = (name || '').replace(/[._]/g, ' ').split(/\s+/).filter(Boolean);
  return parts.length ? parts.slice(0, 2).map(p => p[0]).join('').toUpperCase() : '?';
}

export type ChangeOp = 'add' | 'edit' | 'del';
export function normChanges(d?: ActionDetail): { op: ChangeOp; text: string }[] {
  const raw = d?.changes;
  if (!Array.isArray(raw)) return [];
  return raw.map(c => {
    const op = Array.isArray(c) ? c[0] : c?.op;
    const text = Array.isArray(c) ? c[1] : c?.text;
    const o = String(op || '').toLowerCase();
    const norm: ChangeOp = o.startsWith('add') || o === 'ins' ? 'add'
      : o.startsWith('del') || o.startsWith('rem') ? 'del' : 'edit';
    return { op: norm, text: String(text ?? '') };
  }).filter(c => c.text);
}
export const OP_LABEL: Record<ChangeOp, string> = { add: 'ADDED', edit: 'EDITED', del: 'REMOVED' };

export function versionLabel(d?: ActionDetail): string {
  if (!d) return '';
  const f = d.version_from, t = d.version_to;
  if (f === undefined && t === undefined) return '';
  const v = (x: unknown) => (x === undefined || x === null || x === '' ? '?' : /^v/i.test(String(x)) ? String(x) : `v${x}`);
  return `${v(f)} → ${v(t)}`;
}

/** Chip tone for a Jira status name. */
export function statusTone(s?: string): string {
  const t = (s || '').toLowerCase();
  if (/done|closed|resolved|complete/.test(t)) return 'ok';
  if (/block|reject|fail|cancel/.test(t)) return 'err';
  if (/review|progress|qa|test/.test(t)) return 'info';
  return '';
}

/** Short kind chip shown on rows outside the Waiting tab. */
export function kindChip(it: ActionItem): { text: string; tone: string } | null {
  switch (it.kind) {
    case 'assigned': return { text: 'assigned', tone: 'info' };
    case 'status_change': return { text: 'status', tone: '' };
    case 'comment': case 'page_comment': return { text: 'comment', tone: 'warn' };
    case 'mention': return null;   // shown as @you
    case 'new_page': return { text: 'new', tone: 'ok' };
    case 'updated_page': return { text: 'updated', tone: '' };
    case 'needs_reply': return { text: 'needs reply', tone: 'err' };
    case 'important': return { text: 'important', tone: 'warn' };
    default: return it.kind ? { text: it.kind.replace(/_/g, ' '), tone: '' } : null;
  }
}

/** The text handed to a new chat for "Make a chat task". */
export function chatTaskText(it: ActionItem): string {
  const lines = [`Help me with this ${srcMeta(it.source).label} item: ${it.title}`];
  if (it.url) lines.push(it.url);
  const body = it.ai_summary || it.snippet;
  if (body) lines.push('', body);
  return lines.join('\n');
}

export function snoozeUntil(choice: '1h' | 'tomorrow' | 'week'): number {
  const now = new Date();
  if (choice === '1h') return now.getTime() / 1000 + 3600;
  const d = new Date(now);
  d.setHours(9, 0, 0, 0);
  if (choice === 'tomorrow') d.setDate(d.getDate() + 1);
  else d.setDate(d.getDate() + ((8 - d.getDay()) % 7 || 7));   // next Monday 09:00
  return d.getTime() / 1000;
}

export async function copyToClipboard(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand('copy');
      ta.remove();
      return ok;
    } catch {
      return false;
    }
  }
}

/** "+3 sections, 1 table changed, +12 / -4 lines" (mirrors confluence.diff_summary). */
export function statsLabel(d?: ActionDetail): { add: string[]; del: string[]; other: string[] } | null {
  const st = d?.stats;
  if (!st || typeof st !== 'object') return null;
  const n = (k: string) => Number((st as Record<string, unknown>)[k] || 0);
  const pl = (x: number, w: string) => `${x} ${w}${x > 1 ? 's' : ''}`;
  const add: string[] = [], del: string[] = [], other: string[] = [];
  if (n('sections_added')) add.push(`+${pl(n('sections_added'), 'section')}`);
  if (n('lines_added')) add.push(`+${n('lines_added')} lines`);
  if (n('sections_removed')) del.push(`-${pl(n('sections_removed'), 'section')}`);
  if (n('lines_removed')) del.push(`-${n('lines_removed')} lines`);
  if (n('tables_changed')) other.push(`${pl(n('tables_changed'), 'table')} changed`);
  return add.length || del.length || other.length ? { add, del, other } : null;
}

/** Diff excerpt lines: [["a"|"d", text]] or {op, text}. */
export function normDiffLines(d?: ActionDetail): { op: 'a' | 'd' | 'c'; text: string }[] {
  const raw = d?.difflines;
  if (!Array.isArray(raw)) return [];
  return raw.map(l => {
    const op = String((Array.isArray(l) ? l[0] : l?.op) || '').toLowerCase();
    const text = String((Array.isArray(l) ? l[1] : l?.text) ?? '');
    const o: 'a' | 'd' | 'c' = op.startsWith('a') || op === '+' ? 'a' : op.startsWith('d') || op.startsWith('r') || op === '-' ? 'd' : 'c';
    return { op: o, text };
  }).filter(l => l.text);
}
