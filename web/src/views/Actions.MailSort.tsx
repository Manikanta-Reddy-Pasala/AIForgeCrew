// Actions → Email: one-click sorting of Jira / Confluence / Teams notification
// mail into their own IMAP folders. Contract: aiforge_core/actions/README.md
// ("Mail sorting"). Preview is read-only; "Move N emails" is the user's confirm.
import { useCallback, useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { toast } from 'sonner';
import {
  actionsApi, MAIL_SORT_TARGETS, type MailSortPreview, type MailSortRun, type MailSortTarget,
} from '../api/actions';
import { Icon } from '../icons';
import { backdrop } from '../a11y';
import { SrcIcon } from './Actions.Item';
import { ago } from './Actions.helpers';

const LABEL: Record<MailSortTarget, string> = { jira: 'Jira', confluence: 'Confluence', teams: 'Teams' };
const MODE_NOTE: Record<string, string> = {
  move: 'Your mail server moves them directly.',
  'copy+expunge': 'Copied, then exactly these originals are removed from the Inbox.',
  'copy-only': 'This server cannot move mail: emails are COPIED to the folders and the originals stay in the Inbox.',
};

export type MailSortView = 'preview' | 'history';

const isRule = (t: string) => t.startsWith('kw:');
const labelOf = (t: string) => LABEL[t as MailSortTarget] || (t === 'trash' ? 'Trash' : t.replace(/^kw:/, ''));

function movedText(moved?: Record<string, number>): string {
  return Object.entries(moved || {}).filter(([, n]) => n > 0).map(([t, n]) => `${labelOf(t)} ${n}`).join(', ');
}

function total(moved?: Record<string, number>): number {
  return Object.values(moved || {}).reduce((n, x) => n + x, 0);
}

export async function undoRun(runId: string, onDone?: () => void) {
  try {
    const r = await actionsApi.mailSortUndo(runId);
    if (!r.ok && !r.restored) { toast.error(`Undo failed: ${r.hint || r.error || 'unknown error'}`); return; }
    const miss = r.missing ? ` · ${r.missing} not found (moved or deleted since)` : '';
    toast.success(`Moved ${r.restored ?? 0} emails back${miss}`);
    onDone?.();
  } catch (e) { toast.error(`Undo failed: ${(e as Error).message}`); }
}

type Props = Readonly<{
  open: boolean;
  view: MailSortView;
  onView: (v: MailSortView) => void;
  onClose: () => void;
  onMoved: () => void;
  onRules: () => void;
}>;

export function MailSortModal({ open, view, onView, onClose, onMoved, onRules }: Props) {
  const [pv, setPv] = useState<MailSortPreview | null>(null);
  const [err, setErr] = useState('');
  const [loading, setLoading] = useState(false);
  const [names, setNames] = useState<Record<string, string>>({ jira: 'Jira', confluence: 'Confluence', teams: 'Teams' });
  const [savedNames, setSavedNames] = useState<Record<MailSortTarget, string> | null>(null);
  const [on, setOn] = useState<Record<string, boolean>>({ jira: true, confluence: true, teams: true });
  const [moving, setMoving] = useState(false);
  const [runs, setRuns] = useState<MailSortRun[] | null>(null);

  const load = useCallback(async () => {
    setLoading(true); setErr(''); setPv(null);
    try {
      const s = await actionsApi.settings().catch(() => null);
      const ms = s?.mail_sort;
      if (ms) {
        setNames(ms.folder_names); setSavedNames(ms.folder_names);
        setOn({ jira: ms.enabled_targets.includes('jira'), confluence: ms.enabled_targets.includes('confluence'),
                teams: ms.enabled_targets.includes('teams') });
      }
      const r = await actionsApi.mailSortPreview({});
      if (!r.ok) { setErr(r.hint || r.error || 'Preview failed'); return; }
      setPv(r);
      setOn(o => ({ ...o, ...Object.fromEntries(Object.keys(r.targets).filter(isRule).map(t => [t, true])) }));
      setNames(n => {
        const out = { ...n };
        for (const t of Object.keys(r.targets)) if (r.targets[t]?.folder) out[t] = r.targets[t].folder;
        return out;
      });
    } catch (e) { setErr((e as Error).message); } finally { setLoading(false); }
  }, []);

  const loadRuns = useCallback(async () => {
    try { setRuns((await actionsApi.mailSortRuns()).runs); } catch (e) { setErr((e as Error).message); }
  }, []);

  useEffect(() => {
    if (!open) return;
    if (view === 'preview') load(); else loadRuns();
  }, [open, view, load, loadRuns]);

  useEffect(() => {
    if (!open) return;
    const k = (e: KeyboardEvent) => { if (e.key === 'Escape' && !moving) onClose(); };
    window.addEventListener('keydown', k);
    return () => window.removeEventListener('keydown', k);
  }, [open, onClose, moving]);

  if (!open) return null;

  const keys = pv ? [...Object.keys(pv.targets).filter(isRule), ...MAIL_SORT_TARGETS] : [];
  const count = pv ? keys.reduce((n, t) => n + (on[t] ? pv.targets[t]?.count ?? 0 : 0), 0) : 0;
  const capped = pv?.max_per_run && count > pv.max_per_run ? pv.max_per_run : count;

  async function move() {
    if (!pv || !count) return;
    setMoving(true);
    try {
      const targets = keys.filter(t => on[t] && (pv.targets[t]?.count ?? 0) > 0);
      // Only names the user edited are sent: the preview's names are already
      // the server's full folder names (parent / namespace applied).
      const folder_names: Partial<Record<MailSortTarget, string>> = {};
      for (const t of MAIL_SORT_TARGETS.filter(x => targets.includes(x))) {
        const v = names[t].trim();
        if (v && v !== pv.targets[t]?.folder) folder_names[t] = v;
      }
      const r = await actionsApi.mailSortApply({ targets, folder_names });
      if (!r.ok && !total(r.moved)) { toast.error(`Sorting failed: ${r.hint || r.error || r.errors?.join('; ') || 'unknown error'}`); return; }
      if (Object.keys(folder_names).length) {   // remember edited names (also for auto-sort)
        actionsApi.saveSettings({ mail_sort: { folder_names: { ...(savedNames || {}), ...folder_names } as Record<MailSortTarget, string> } }).catch(() => null);
      }
      const n = total(r.moved);
      const runId = r.run_id;
      toast.success(`Moved ${n} email${n === 1 ? '' : 's'} (${movedText(r.moved)})`, {
        description: (
          <span>
            {r.note ? `${r.note}. ` : ''}{r.errors?.length ? `${r.errors.length} problem(s) — see History. ` : ''}
            <button type="button" className="act-linkbtn" onClick={() => onView('history')}>History</button>
          </span>
        ),
        action: runId && r.mode !== 'copy-only' ? { label: 'Undo', onClick: () => undoRun(runId, onMoved) } : undefined,
        duration: 12000,
      });
      onMoved();
      onClose();
    } catch (e) { toast.error(`Sorting failed: ${(e as Error).message}`); } finally { setMoving(false); }
  }

  return createPortal(
    <div className="act-scrim center" {...backdrop(() => !moving && onClose())}>
      <div className="act-confirm act-ms" role="dialog" aria-modal="true" aria-label="Sort notification mail">
        <div className="row tight" style={{ alignItems: 'center' }}>
          <h3 style={{ margin: 0 }}>Sort mail into folders</h3>
          <span className="act-spacer" />
          <div className="act-seg">
            <button type="button" className={view === 'preview' ? 'on' : ''} onClick={() => onView('preview')}>Sort</button>
            <button type="button" className={view === 'history' ? 'on' : ''} onClick={() => onView('history')}>History</button>
          </div>
          <button type="button" className="ghost sm" onClick={onClose} aria-label="Close" disabled={moving}><Icon.X size={12} /></button>
        </div>

        {err && <div className="act-ms-err">{err}</div>}

        {view === 'preview' ? (
          <>
            <div className="xs muted">
              Notification emails in your Inbox go to their own folder. Only the headers are read; nothing is marked read.
              Mail from people stays where it is, unless one of your keyword rules matches it.{' '}
              <button type="button" className="act-linkbtn" onClick={onRules}>Keyword rules</button>
            </div>
            {loading && <div className="skeleton" style={{ height: 180 }} />}
            {pv && (
              <div className="act-ms-list">
                {keys.map(t => {
                  const p = pv.targets[t];
                  const n = p?.count ?? 0;
                  return (
                    <div key={t} className={`act-ms-target${on[t] && n ? '' : ' off'}`}>
                      <div className="act-ms-head">
                        <label className="act-check">
                          <input type="checkbox" checked={on[t] && n > 0} disabled={!n}
                                 onChange={e => setOn(o => ({ ...o, [t]: e.target.checked }))} />
                          {isRule(t) ? <Icon.Folder size={12} /> : <SrcIcon source={t} small />} <b>{labelOf(t)}</b>
                        </label>
                        <span className="act-count">{n}</span>
                        <span className="act-spacer" />
                        <span className="xs muted">to folder</span>
                        <input className="act-ms-folder" value={names[t] ?? p?.folder ?? ''} aria-label={`${labelOf(t)} folder name`} readOnly={isRule(t)}
                               onChange={e => setNames(x => ({ ...x, [t]: e.target.value }))} />
                        {p && !p.exists && names[t] === p.folder && n > 0 && <span className="act-ms-new">new</span>}
                      </div>
                      {n > 0 ? (
                        <ul className="act-ms-samples">
                          {p.samples.map((s, i) => <li key={i} title={s.reason}>{s.subject}</li>)}
                          {n > p.samples.length && <li className="muted">+ {n - p.samples.length} more</li>}
                        </ul>
                      ) : <div className="xs muted" style={{ padding: '2px 0 0 26px' }}>Nothing to move.</div>}
                    </div>
                  );
                })}
              </div>
            )}
            {pv && (
              <div className="xs muted">
                Scanned {pv.scanned} emails · {MODE_NOTE[pv.mode || 'move']}
                {capped < count ? ` At most ${capped} per run — run it again for the rest.` : ''}
                {pv.errors?.length ? <div style={{ color: 'var(--warn, var(--err))' }}>{pv.errors.join(' · ')}</div> : null}
              </div>
            )}
            <div className="row tight" style={{ justifyContent: 'flex-end' }}>
              <button type="button" className="ghost" disabled={moving} onClick={onClose}>Cancel</button>
              <button type="button" disabled={!count || moving || loading} onClick={move}>
                {moving ? <span className="act-spin light" /> : <Icon.Folder size={12} />} Move {capped} email{capped === 1 ? '' : 's'}
              </button>
            </div>
          </>
        ) : (
          <div className="act-ms-list">
            {runs === null && <div className="skeleton" style={{ height: 120 }} />}
            {runs?.length === 0 && <div className="xs muted">Nothing sorted yet.</div>}
            {runs?.map(r => (
              <div key={r.run_id} className="act-ms-run">
                <div className="row tight">
                  <b>{r.count} email{r.count === 1 ? '' : 's'}</b>
                  <span className="xs muted">{movedText(r.moved)}</span>
                  <span className="act-spacer" />
                  <span className="xs muted">{r.reason === 'auto' ? 'automatic' : 'by you'} · {ago(r.at)}</span>
                  {r.undone ? <span className="chip act-chip">undone</span>
                    : r.mode === 'copy-only' ? <span className="chip act-chip" title="copies only — originals never moved">copied</span>
                    : <button type="button" className="ghost sm" onClick={() => undoRun(r.run_id, () => { loadRuns(); onMoved(); })}>Undo</button>}
                </div>
                {r.samples?.length ? <div className="xs muted act-ms-runs">{r.samples.join(' · ')}</div> : null}
                {r.errors?.length ? <div className="xs" style={{ color: 'var(--err)' }}>{r.errors.join(' · ')}</div> : null}
              </div>
            ))}
          </div>
        )}
      </div>
    </div>,
    document.body,
  );
}
