// Assign-to-agent triggers: start work from Jira / GitLab / GitHub when an
// issue is assigned to the bot, gets the label, or a comment says @aiforge.
// One compact block per source, in the same style as the integration cards.
import { useEffect, useState } from 'react';
import { toast } from 'sonner';
import { triggersApi, type TriggerCfg, type TriggerSource, type TriggersState } from '../api';

const inputStyle = { width: '100%', maxWidth: 460, padding: '6px 8px', fontSize: 13 };

const NAMES: Record<TriggerSource, string> = { jira: 'Jira', gitlab: 'GitLab', github: 'GitHub' };
const PROJECT_HINT: Record<TriggerSource, string> = {
  jira: 'ENG, OPS (project keys)',
  gitlab: 'group/project, group/other',
  github: 'owner/repo, owner/other',
};

function lastPollText(cfg: TriggerCfg): string {
  const st = cfg.status;
  if (!st?.last_poll) return 'not polled yet';
  const when = new Date(st.last_poll * 1000).toLocaleTimeString();
  const r = st.last_result || {};
  const base = `last poll ${when}: ${r.scanned ?? 0} seen, ${r.created ?? 0} new, ${r.posted ?? 0} comments`;
  return st.last_error ? `${base} — error: ${st.last_error}` : base;
}

function SourceBlock({ source, initial, github, webhookPath }: Readonly<{
  source: TriggerSource; initial: TriggerCfg;
  github: TriggersState['github']; webhookPath: string;
}>) {
  const [cfg, setCfg] = useState<TriggerCfg>(initial);
  const [projects, setProjects] = useState(initial.projects.join(', '));
  const [secret, setSecret] = useState('');
  const [ghToken, setGhToken] = useState('');
  const [busy, setBusy] = useState(false);
  const set = <K extends keyof TriggerCfg>(k: K, v: TriggerCfg[K]) => setCfg(c => ({ ...c, [k]: v }));

  async function save() {
    setBusy(true);
    try {
      const saved = await triggersApi.set(source, {
        enabled: cfg.enabled, label: cfg.label.trim(), keyword: cfg.keyword.trim(),
        bot_user: cfg.bot_user.trim(),
        projects: projects.split(',').map(p => p.trim()).filter(Boolean),
        writeback: cfg.writeback,
        transitions: cfg.transitions,
        ...(secret.trim() ? { webhook_secret: secret.trim() } : {}),
        ...(ghToken.trim() ? { github_token: ghToken.trim() } : {}),
      });
      setCfg(saved);
      setProjects(saved.projects.join(', '));
      setSecret(''); setGhToken('');
      toast.success(`${NAMES[source]} triggers saved`);
    } catch (e: any) {
      toast.error(`Save failed: ${e.message}`);
    } finally { setBusy(false); }
  }

  async function test() {
    setBusy(true);
    try {
      const r = await triggersApi.test(source);
      const proj = (r.projects || []).map(p => `${p.project} ${p.ok ? 'ok' : 'FAILED'}`).join(', ');
      if (r.ok) toast.success(`${NAMES[source]}: connected as ${r.user || '?'}${proj ? ` — ${proj}` : ''}`);
      else toast.error(`${NAMES[source]}: ${r.error || 'test failed'}${r.hint ? ' — ' + r.hint : ''}${proj ? ` (${proj})` : ''}`, { duration: 14000 });
    } catch (e: any) {
      toast.error(`Test failed: ${e.message}`);
    } finally { setBusy(false); }
  }

  async function pollNow() {
    setBusy(true);
    try {
      const r = await triggersApi.poll(source);
      if (r.skipped) toast.message(`${NAMES[source]}: ${r.skipped}`);
      else if (r.ok) toast.success(`${NAMES[source]}: ${r.scanned ?? 0} issues seen, ${r.created ?? 0} tickets created`);
      else toast.error(`${NAMES[source]}: ${r.error || 'poll failed'}`);
    } catch (e: any) {
      toast.error(`Poll failed: ${e.message}`);
    } finally { setBusy(false); }
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 8, maxWidth: 460 }}>
      <label className="row small" style={{ gap: 6, alignItems: 'center', fontWeight: 600 }}>
        <input type="checkbox" checked={cfg.enabled} onChange={e => set('enabled', e.target.checked)} />{' '}
        {NAMES[source]}
      </label>
      {cfg.enabled && (
        <>
          <label className="small">Projects to watch{' '}
            <input style={inputStyle} placeholder={PROJECT_HINT[source]}
                   value={projects} onChange={e => setProjects(e.target.value)} />
          </label>
          <div className="row" style={{ gap: 8 }}>
            <label className="small" style={{ flex: 1 }}>Label{' '}
              <input style={inputStyle} value={cfg.label} onChange={e => set('label', e.target.value)} />
            </label>
            <label className="small" style={{ flex: 1 }}>Mention keyword{' '}
              <input style={inputStyle} value={cfg.keyword} onChange={e => set('keyword', e.target.value)} />
            </label>
          </div>
          <label className="small">Bot user <span className="muted">(blank = the account of the token)</span>
            <input style={inputStyle} value={cfg.bot_user} onChange={e => set('bot_user', e.target.value)} />
          </label>
          {source === 'github' && !github.env_managed && (
            <label className="small">GitHub token <span className="muted">(or set GITHUB_TOKEN)</span>
              <input style={inputStyle} type="password"
                     placeholder={github.has_token ? '•••••• (leave blank to keep)' : 'paste token'}
                     value={ghToken} onChange={e => setGhToken(e.target.value)} />
            </label>
          )}
          <label className="small">Webhook secret <span className="muted">(optional — POST {webhookPath})</span>
            <input style={inputStyle} type="password"
                   placeholder={cfg.has_webhook_secret ? '•••••• (leave blank to keep)' : 'polling only'}
                   value={secret} onChange={e => setSecret(e.target.value)} />
          </label>
          <label className="row small" style={{ gap: 6, alignItems: 'center' }}>
            <input type="checkbox" checked={cfg.writeback} onChange={e => set('writeback', e.target.checked)} />{' '}
            Comment on the issue (started, PR, questions, done)
          </label>
          {source === 'jira' && (
            <label className="row small" style={{ gap: 6, alignItems: 'center' }}>
              <input type="checkbox" checked={cfg.transitions.enabled}
                     onChange={e => set('transitions', { ...cfg.transitions, enabled: e.target.checked })} />{' '}
              Move the Jira issue too
            </label>
          )}
          {source === 'jira' && cfg.transitions.enabled && (
            <div className="row" style={{ gap: 8, flexWrap: 'wrap' }}>
              {(['started', 'pr', 'blocked', 'done'] as const).map(k => (
                <label key={k} className="small" style={{ flex: '1 1 100px' }}>{k}{' '}
                  <input style={inputStyle} placeholder="status / transition"
                         value={cfg.transitions[k]}
                         onChange={e => set('transitions', { ...cfg.transitions, [k]: e.target.value })} />
                </label>
              ))}
            </div>
          )}
          <div className="xs muted">{lastPollText(cfg)}</div>
        </>
      )}
      <div className="row" style={{ gap: 8 }}>
        <button type="button" onClick={save} disabled={busy}>Save</button>
        <button type="button" className="ghost" onClick={test} disabled={busy}>Test connection</button>
        {cfg.enabled && <button type="button" className="ghost" onClick={pollNow} disabled={busy}>Poll now</button>}
      </div>
    </div>
  );
}

export function TriggersCard() {
  const [st, setSt] = useState<TriggersState | null>(null);
  useEffect(() => {
    triggersApi.get().then(setSt).catch(() => { /* endpoint may be absent on old API */ });
  }, []);
  if (!st) return null;
  return (
    <div style={{ marginTop: 6 }}>
      <div className="small muted" style={{ marginBottom: 8 }}>
        <strong>Triggers</strong> — start work when an issue is assigned to the bot user, gets the
        label, or a comment says the keyword (e.g. <code>@aiforge fix the login timeout</code>).
        Uses the Jira / GitLab credentials above.
        {!st.enabled && <span style={{ color: 'var(--warn, #f59e0b)' }}> · switched off on this install (AIFORGE_TRIGGERS=0)</span>}
      </div>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
        {(['jira', 'gitlab', 'github'] as const).map(s => (
          <SourceBlock key={s} source={s} initial={st.sources[s]} github={st.github}
                       webhookPath={st.webhook_paths[s]} />
        ))}
      </div>
    </div>
  );
}
