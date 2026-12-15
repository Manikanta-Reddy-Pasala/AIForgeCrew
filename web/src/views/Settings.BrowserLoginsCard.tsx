/**
 * Settings → Network: keep the browse tool logged in between runs.
 *
 * Off by default. When on, the cookies a run's browser ends with are kept
 * (in the 0700 security folder) and loaded into the next run, optionally only
 * for named sites. "Forget saved logins" deletes them; turning it off does too.
 */
import { useEffect, useState } from 'react';
import { api } from '../api/client';
import type { BrowserLoginsStatus } from '../api/client';

export default function BrowserLoginsCard() {
  const [st, setSt] = useState<BrowserLoginsStatus | null>(null);
  const [sites, setSites] = useState('');
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState('');

  useEffect(() => {
    api.browserLogins().then(s => { setSt(s); setSites(s.sites.join(', ')); }).catch(() => setSt(null));
  }, []);

  const run = async (fn: () => Promise<BrowserLoginsStatus & { forgotten?: number }>, done = '') => {
    setBusy(true); setMsg('');
    try {
      const s = await fn();
      setSt(s); setSites(s.sites.join(', '));
      if (done) setMsg(done.replace('{n}', String(s.forgotten ?? 0)));
    } catch (e: any) { setMsg(String(e?.message || e)); }
    finally { setBusy(false); }
  };

  if (!st) return null;
  const list = sites.split(',').map(x => x.trim()).filter(Boolean);
  const dirty = list.join(',') !== st.sites.join(',');

  return (
    <div style={{ marginTop: 14, paddingTop: 10, borderTop: '1px solid var(--border, #2a2a2a)' }}>
      <h3 style={{ marginBottom: 4 }}>Browser: stay logged in between runs</h3>
      <div style={{ fontSize: 12, opacity: 0.75, marginBottom: 8 }}>
        When on, sites you or the agent log into with the browser tool stay logged in for later runs.
        Anything that drives the browser can then act as you on those sites until the session expires,
        so limit it to the sites you need.
      </div>
      <label className="row small" style={{ gap: 6, alignItems: 'center' }}>
        <input type="checkbox" style={{ width: 'auto', margin: 0 }} disabled={busy || st.env_managed} checked={st.enabled}
               onChange={e => run(() => api.setBrowserLogins({ keep_logins: e.target.checked }))} />{' '}
        <strong>Keep browser logins</strong>
      </label>
      {st.env_managed && (
        <div className="xs" style={{ color: 'var(--warn, #f59e0b)' }}>
          Set by AIFORGE_BROWSER_KEEP_LOGINS in the environment — change it there.
        </div>
      )}
      <div className="small" style={{ marginTop: 8 }}>Only these sites (empty = every site):</div>
      <div className="row tight" style={{ gap: 6, alignItems: 'center' }}>
        <input style={{ flex: 1 }} value={sites} disabled={busy || !st.enabled}
               placeholder="e.g. jira.corp.com, portal.vendor.io"
               onChange={e => setSites(e.target.value)} />
        <button type="button" className="ghost sm" disabled={busy || !dirty}
                onClick={() => run(() => api.setBrowserLogins({ sites: list }), 'Saved')}>Save</button>
      </div>
      <div className="row tight" style={{ gap: 8, alignItems: 'center', marginTop: 8 }}>
        <span className="xs muted">
          {st.saved_sites.length
            ? `Logged in now: ${st.saved_sites.slice(0, 6).join(', ')}${st.saved_sites.length > 6 ? ` +${st.saved_sites.length - 6}` : ''}`
            : 'No saved logins.'}
        </span>
        <button type="button" className="ghost sm" disabled={busy || !st.saved_sites.length}
                onClick={() => run(() => api.forgetBrowserLogins(), 'Forgot {n} site(s)')}>
          Forget saved logins
        </button>
      </div>
      {msg && <div className="xs muted" style={{ marginTop: 4 }}>{msg}</div>}
    </div>
  );
}
