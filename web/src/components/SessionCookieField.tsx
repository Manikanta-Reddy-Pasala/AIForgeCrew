// "Browser session cookie" for an integration whose server sits behind a
// sign-in gateway: the gateway redirects token-only API calls to its login
// page, while a logged-in browser gets through. Pasting the browser's Cookie
// value lets AIForge send the same session. The value is write-only.
import { useEffect, useState } from 'react';
import { toast } from 'sonner';
import { integrationsApi } from '../api';

type Name = 'jira' | 'confluence' | 'gitlab' | 'sonar' | 'blackduck';

export function SessionCookieField({ name }: Readonly<{ name: Name }>) {
  const [open, setOpen] = useState(false);
  const [has, setHas] = useState(false);
  const [names, setNames] = useState<string[]>([]);
  const [value, setValue] = useState('');
  const [busy, setBusy] = useState(false);
  const [gw, setGw] = useState<{ has_login: boolean; user: string; last_login_at: number }>({ has_login: false, user: '', last_login_at: 0 });
  const [gwUser, setGwUser] = useState('');
  const [gwPass, setGwPass] = useState('');

  useEffect(() => {
    integrationsApi.getGatewayLogin(name)
      .then(r => { setGw(r); setGwUser(r.user || ''); if (r.has_login) setOpen(true); })
      .catch(() => {});
  }, [name]);

  const signIn = async () => {
    setBusy(true);
    try {
      const r = await integrationsApi.gatewaySignIn(name, gwUser.trim(), gwPass);
      setGw({ has_login: r.has_login, user: r.user, last_login_at: r.last_login_at });
      if (r.ok) {
        setGwPass('');
        const c = await integrationsApi.getSessionCookie(name);
        setHas(c.has_cookie); setNames(c.cookie_names || []);
        toast.success('Signed in — AIForge keeps this session and signs in again when it expires. Press Test connection.');
      } else {
        toast.error(r.error || 'Sign-in failed', { duration: 16000 });
      }
    } catch (e: any) {
      toast.error(e?.message || 'Sign-in failed');
    } finally { setBusy(false); }
  };

  const forget = async () => {
    setBusy(true);
    try {
      const r = await integrationsApi.gatewayForget(name);
      setGw(r); setGwPass(''); setHas(false); setNames([]);
      toast.success('Sign-in and session removed');
    } finally { setBusy(false); }
  };

  useEffect(() => {
    integrationsApi.getSessionCookie(name)
      .then(r => { setHas(r.has_cookie); setNames(r.cookie_names || []); if (r.has_cookie) setOpen(true); })
      .catch(() => {});
  }, [name]);

  const save = async (v: string) => {
    setBusy(true);
    try {
      const r = await integrationsApi.setSessionCookie(name, v);
      setHas(r.has_cookie); setNames(r.cookie_names || []); setValue('');
      toast.success(r.has_cookie ? 'Session cookie saved — press Test connection' : 'Session cookie removed');
    } catch (e: any) {
      toast.error(e?.message || 'Could not save the cookie');
    } finally { setBusy(false); }
  };

  if (!open) {
    return (
      <button type="button" className="ghost xs" style={{ alignSelf: 'flex-start' }}
              onClick={() => setOpen(true)}>
        Redirected to a sign-in page? Sign in here
      </button>
    );
  }
  return (
    <div className="small" style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
      <span>Sign in through the sign-in page{' '}
        {gw.has_login && <span className="xs muted">(signed in as {gw.user}{gw.last_login_at ? `, last ${new Date(gw.last_login_at * 1000).toLocaleString()}` : ''} — renews by itself)</span>}
      </span>
      <div className="row" style={{ gap: 6, flexWrap: 'wrap' }}>
        <input style={{ width: 200, padding: '6px 8px', fontSize: 13 }} placeholder="username"
               autoComplete="off" value={gwUser} onChange={e => setGwUser(e.target.value)} />
        <input style={{ width: 200, padding: '6px 8px', fontSize: 13 }} type="password"
               autoComplete="new-password"
               placeholder={gw.has_login ? '•••••• (leave blank to keep)' : 'password'}
               value={gwPass} onChange={e => setGwPass(e.target.value)} />
        <button type="button" disabled={busy || !gwUser.trim() || (!gwPass && !gw.has_login)} onClick={signIn}>Sign in</button>
        {gw.has_login && <button type="button" className="ghost" disabled={busy} onClick={forget}>Forget</button>}
      </div>
      <div className="xs muted">
        The same username and password you type on that sign-in page. AIForge fills the page itself,
        keeps the session for this server only, and signs in again when it expires. Not for sign-ins that need a one-time code.
      </div>
      <span style={{ marginTop: 6 }}>Or paste a browser session cookie {has && <span className="xs muted">(saved: {names.join(', ') || 'yes'})</span>}</span>
      <textarea rows={2} style={{ width: '100%', maxWidth: 460, fontSize: 12 }}
                placeholder={has ? '•••••• (paste a fresh one to replace)' : 'name=value; name2=value2'}
                value={value} onChange={e => setValue(e.target.value)} />
      <div className="row" style={{ gap: 8 }}>
        <button type="button" className="ghost" disabled={busy || !value.trim()} onClick={() => save(value)}>Save cookie</button>
        {has && <button type="button" className="ghost" disabled={busy} onClick={() => save('')}>Remove</button>}
      </div>
      <div className="xs muted">
        Only needed when the server's sign-in page blocks the token. In the browser where the server works:
        F12 → Network → reload → click the first request → Request Headers → copy the value of
        <code> Cookie</code>. It is sent only to this server and expires when that login does; paste a fresh one then.
      </div>
    </div>
  );
}
