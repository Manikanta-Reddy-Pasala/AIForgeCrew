import { useEffect, useState } from 'react';
import { toast } from 'sonner';
import { actionsApi, MAIL_SORT_TARGETS, type ActionSettings, type ActionStatus, type MailKeywordRule, type MailSortSettings } from '../api/actions';
import { Icon } from '../icons';
import { backdrop } from '../a11y';
import { SrcIcon } from './Actions.Item';
import { srcMeta } from './Actions.helpers';

const LIST_LABEL: Record<string, { label: string; add: string; hint: string }> = {
  projects: { label: 'projects', add: 'add project', hint: 'Assigned to you, reported by you, watched by you, or mentioning you.' },
  spaces:   { label: 'spaces to watch', add: 'add space', hint: 'New pages, page edits, and comments on pages you wrote or watch.' },
  folders:  { label: 'folders', add: 'add folder', hint: 'The Sent folder is read to know which threads you already answered.' },
};

const INTERVALS: [number, string][] = [
  [300, '5 minutes'], [900, '15 minutes'], [1800, '30 minutes'], [3600, '1 hour'], [0, 'Only when I click Scan now'],
];

function Switch({ on, onChange, label }: Readonly<{ on: boolean; onChange: (v: boolean) => void; label: string }>) {
  return (
    <button type="button" role="switch" aria-checked={on} aria-label={label}
            className={`act-sw${on ? ' on' : ''}`} onClick={() => onChange(!on)} />
  );
}

function ChipsInput({ values, onChange, placeholder }: Readonly<{ values: string[]; onChange: (v: string[]) => void; placeholder: string }>) {
  const [text, setText] = useState('');
  const add = () => {
    const parts = text.split(',').map(s => s.trim()).filter(Boolean);
    if (parts.length) onChange([...values, ...parts.filter(p => !values.includes(p))]);
    setText('');
  };
  return (
    <div className="act-tags">
      {values.map(v => (
        <span className="act-tag" key={v}>{v}
          <button type="button" aria-label={`Remove ${v}`} onClick={() => onChange(values.filter(x => x !== v))}>✕</button>
        </span>
      ))}
      <input value={text} placeholder={`+ ${placeholder}`} onChange={e => setText(e.target.value)}
             onBlur={add}
             onKeyDown={e => {
               if (e.key === 'Enter' || e.key === ',') { e.preventDefault(); add(); }
               else if (e.key === 'Backspace' && !text && values.length) onChange(values.slice(0, -1));
             }} />
    </div>
  );
}

function KeywordRules({ rules, onChange }: Readonly<{ rules: MailKeywordRule[]; onChange: (r: MailKeywordRule[]) => void }>) {
  const edit = (i: number, patch: Partial<MailKeywordRule>) => onChange(rules.map((r, n) => (n === i ? { ...r, ...patch } : r)));
  return (
    <div className="act-kw">
      {rules.map((r, i) => (
        <div className="act-kw-rule" key={i}>
          <ChipsInput values={r.keywords} placeholder="keyword" onChange={keywords => edit(i, { keywords })} />
          <div className="act-kw-row">
            <select value={r.source} aria-label={`Rule ${i + 1}: which mail`}
                    onChange={e => edit(i, { source: e.target.value as MailKeywordRule['source'] })}>
              <option value="any">in any mail</option>
              {MAIL_SORT_TARGETS.map(t => <option key={t} value={t}>in {srcMeta(t).label} mail</option>)}
            </select>
            <span className="muted">→</span>
            <input value={r.folder} placeholder="folder name" aria-label={`Rule ${i + 1}: folder`}
                   onChange={e => edit(i, { folder: e.target.value })} />
            <button type="button" className="ghost sm" aria-label={`Remove rule ${i + 1}`}
                    onClick={() => onChange(rules.filter((_, n) => n !== i))}><Icon.X size={12} /></button>
          </div>
        </div>
      ))}
      <button type="button" className="ghost sm" style={{ alignSelf: 'flex-start' }}
              onClick={() => onChange([...rules, { keywords: [], folder: '', source: 'any' }])}>+ Add keyword rule</button>
    </div>
  );
}

/** Why a rule cannot be saved (the server drops these), or ''. */
function ruleProblem(rules: MailKeywordRule[]): string {
  for (const [i, r] of rules.entries()) {
    const f = r.folder.trim();
    if (!r.keywords.length) return `Keyword rule ${i + 1} has no keyword`;
    const short = r.keywords.find(k => k.replace(/[^\p{L}\p{N}]/gu, '').length < 2);
    if (short) return `Keyword "${short}" is too short (2 letters or more)`;
    if (!f) return `Keyword rule ${i + 1} has no folder`;
    if (f.toUpperCase() === 'INBOX' || /[*%"]/.test(f)) return `"${f}" cannot be used as a folder`;
  }
  return '';
}

type Props = Readonly<{ open: boolean; onClose: () => void; status?: ActionStatus; onSaved: () => void }>;

export function SettingsDrawer({ open, onClose, status, onSaved }: Props) {
  const [s, setS] = useState<ActionSettings | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (!open) return;
    actionsApi.settings().then(setS).catch(e => toast.error(`Could not load scan settings: ${e.message}`));
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const k = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', k);
    return () => window.removeEventListener('keydown', k);
  }, [open, onClose]);

  const set = <K extends keyof ActionSettings>(k: K, v: ActionSettings[K]) => setS(p => (p ? { ...p, [k]: v } : p));
  const setSrc = (src: string, key: string, v: unknown) =>
    setS(p => (p ? { ...p, sources: { ...p.sources, [src]: { ...(p.sources[src] || {}), [key]: v } } } : p));

  const setSort = (patch: Partial<MailSortSettings>) =>
    setS(p => (p && p.mail_sort ? { ...p, mail_sort: { ...p.mail_sort, ...patch } } : p));

  async function save() {
    if (!s) return;
    const problem = ruleProblem(s.mail_sort?.keyword_rules || []);
    if (problem) { toast.error(problem); return; }
    setSaving(true);
    try {
      const body: Parameters<typeof actionsApi.saveSettings>[0] = {
        interval_s: s.interval_s, only_involving_me: s.only_involving_me,
        ai_summary: s.ai_summary, flag_important_mail: s.flag_important_mail,
        notify_waiting_h: s.notify_waiting_h, skip_bots: s.skip_bots, sources: s.sources,
        my_handles: s.my_handles || [],
      };
      if (s.ai_enrich !== undefined) body.ai_enrich = s.ai_enrich;
      if (s.draft_accept_deadlines !== undefined) body.draft_accept_deadlines = s.draft_accept_deadlines;
      if (s.mail_sort) body.mail_sort = { folder_names: s.mail_sort.folder_names, auto_sort_mail: s.mail_sort.auto_sort_mail,
        keyword_rules: s.mail_sort.keyword_rules || [] };
      const fresh = await actionsApi.saveSettings(body);
      setS(fresh);
      toast.success('Scan settings saved');
      onSaved();
      onClose();
    } catch (e) {
      toast.error(`Save failed: ${(e as Error).message}`);
    } finally { setSaving(false); }
  }

  if (!open) return null;
  const order = ['confluence', 'jira', 'email'];
  const srcNames = s ? [...order.filter(n => n in s.sources), ...Object.keys(s.sources).filter(n => !order.includes(n))] : [];
  const intervalKnown = s && INTERVALS.some(([v]) => v === s.interval_s);

  return (
    <>
      <div className="act-scrim" {...backdrop(onClose)} />
      <aside className="act-drawer" aria-label="Scan settings">
        <div className="act-dr-head">
          <h3>Scan settings</h3>
          <span className="act-spacer" />
          <button type="button" className="ghost sm" onClick={onClose} aria-label="Close"><Icon.X size={12} /></button>
        </div>
        {!s ? (
          <div className="act-dr-body"><div className="skeleton" style={{ height: 200 }} /></div>
        ) : (
          <div className="act-dr-body">
            {srcNames.map(src => {
              const cfg = s.sources[src] || {};
              const m = srcMeta(src);
              const st = status?.sources?.[src];
              const lists = Object.entries(cfg).filter(([, v]) => Array.isArray(v));
              return (
                <div className="act-field" key={src}>
                  <div className="act-toggle" style={{ borderBottom: 'none', paddingTop: 0 }}>
                    <span className="row tight"><SrcIcon source={src} small /><b>{m.label}</b>
                      {st && !st.configured && <span className="xs muted">not configured</span>}</span>
                    <Switch on={cfg.enabled !== false} label={`Scan ${m.label}`} onChange={v => setSrc(src, 'enabled', v)} />
                  </div>
                  {lists.map(([key, v]) => {
                    const lab = LIST_LABEL[key] || { label: key.replace(/_/g, ' '), add: `add ${key.replace(/s$/, '')}`, hint: '' };
                    return (
                      <div key={key} style={{ marginTop: 6 }}>
                        <label className="act-label">{m.label} {lab.label}</label>
                        <ChipsInput values={(v as unknown[]).map(String)} placeholder={lab.add}
                                    onChange={nv => setSrc(src, key, nv)} />
                        {lab.hint && <div className="act-hint">{lab.hint}</div>}
                      </div>
                    );
                  })}
                  {src === 'email' && s.mail_sort && (
                    <div style={{ marginTop: 10 }} className="act-ms-settings">
                      <label className="act-label">Mail sorting</label>
                      <div className="act-ms-names">
                        {MAIL_SORT_TARGETS.map(t => (
                          <span key={t} style={{ display: 'contents' }}>
                            <span className="row tight"><SrcIcon source={t} small />{srcMeta(t).label}</span>
                            <input value={s.mail_sort!.folder_names[t] || ''} aria-label={`${srcMeta(t).label} folder`}
                                   onChange={e => setSort({ folder_names: { ...s.mail_sort!.folder_names, [t]: e.target.value } })} />
                          </span>
                        ))}
                      </div>
                      <div className="act-hint">Folder for each kind of notification mail (created when first needed).</div>
                      <label className="act-label" style={{ marginTop: 10 }}>Keyword rules</label>
                      <KeywordRules rules={s.mail_sort.keyword_rules || []}
                                    onChange={r => setSort({
                                      keyword_rules: r,
                                      // The first rule is meant to run by itself: turn the switch below on.
                                      ...(!s.mail_sort!.keyword_rules?.length && r.length ? { auto_sort_mail: true } : {}),
                                    })} />
                      <div className="act-hint">Any of the keywords in the subject or sender moves the mail. Whole words;
                        invoice* also finds invoices. The first matching rule wins, ahead of the folders above.</div>
                      <div className="act-toggle">
                        <span>Move mail automatically on each scan<br />
                          <span className="muted xs">New Jira, Confluence and Teams notifications, and mail matching a keyword rule, are moved after every scan. Never touches Sent.</span></span>
                        <Switch on={!!s.mail_sort.auto_sort_mail} label="Keep sorting automatically"
                                onChange={v => setSort({ auto_sort_mail: v })} />
                      </div>
                    </div>
                  )}
                </div>
              );
            })}

            <div className="act-field">
              <label className="act-label" htmlFor="act-interval">Scan every</label>
              <select id="act-interval" value={s.interval_s} disabled={!!s.interval_env_managed}
                      onChange={e => set('interval_s', Number(e.target.value))}>
                {!intervalKnown && <option value={s.interval_s}>{Math.round(s.interval_s / 60)} minutes</option>}
                {INTERVALS.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
              </select>
              {s.interval_env_managed && <div className="act-hint">Set by AIFORGE_ACTIONS_SCAN_S on the server.</div>}
            </div>

            <div>
              <div className="act-toggle"><span>Only items that involve me<br /><span className="muted xs">mentions, assigned, my pages/issues, mail to me</span></span>
                <Switch on={!!s.only_involving_me} label="Only items that involve me" onChange={v => set('only_involving_me', v)} /></div>
              <div className="act-toggle"><span>AI summary for new / updated pages</span>
                <Switch on={!!s.ai_summary} label="AI summary" onChange={v => set('ai_summary', v)} /></div>
              <div className="act-toggle"><span>AI reads waiting and important items<br /><span className="muted xs">fills the Decision box and a reply draft</span></span>
                <Switch on={s.ai_enrich !== false} label="AI enrich" onChange={v => set('ai_enrich', v)} /></div>
              <div className="act-toggle"><span>AI flags important mail (not to me directly)</span>
                <Switch on={!!s.flag_important_mail} label="Flag important mail" onChange={v => set('flag_important_mail', v)} /></div>
              <div className="act-toggle"><span>Notify me when something waits &gt; 24 h</span>
                <Switch on={(s.notify_waiting_h ?? 0) > 0} label="Notify on long waits" onChange={v => set('notify_waiting_h', v ? 24 : 0)} /></div>
              <div className="act-toggle"><span>AI drafts may agree to deadlines the item asks for</span>
                <Switch on={s.draft_accept_deadlines !== false} label="Drafts may agree to asked deadlines"
                        onChange={v => set('draft_accept_deadlines', v)} /></div>
              <div className="act-toggle"><span>Skip bots and automated mail</span>
                <Switch on={!!s.skip_bots} label="Skip bots" onChange={v => set('skip_bots', v)} /></div>
            </div>

            <div className="act-field">
              <label className="act-label">Who am I</label>
              {status && (
                <div className="row tight">
                  {Object.entries(status.sources).filter(([, x]) => x.configured).map(([k, x]) => (
                    <span className={`chip act-chip${x.identity_warning || !x.identity ? ' warn' : ''}`} key={k}
                          title={x.identity_warning || ''}>
                      {srcMeta(k).label}: {x.identity
                        ? (x.identity.display || x.identity.emails?.[0] || x.identity.ids?.[0])
                        : 'not found yet'}
                      {x.identity_warning ? ' ⚠' : ''}
                    </span>
                  ))}
                </div>
              )}
              <ChipsInput values={s.my_handles || []} onChange={v => set('my_handles', v)}
                          placeholder="add your name, username or e-mail" />
              <div className="act-hint">Read from each connection and used to find mentions of you and replies you owe.
                When a server will not say who you are, these names are used instead.</div>
              {status && Object.entries(status.sources).filter(([, x]) => x.identity_warning).map(([k, x]) => (
                <div className="act-hint warn" key={k}>⚠ {srcMeta(k).label}: {x.identity_warning}</div>
              ))}
            </div>
          </div>
        )}
        <div className="act-dr-foot">
          <button type="button" className="ghost" onClick={onClose}>Cancel</button>
          <button type="button" onClick={save} disabled={!s || saving}>{saving ? 'Saving…' : 'Save'}</button>
        </div>
      </aside>
    </>
  );
}
