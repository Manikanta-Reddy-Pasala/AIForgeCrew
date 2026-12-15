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
        Redirected to a sign-in page? Use a browser session cookie
      </button>
    );
  }
  return (
    <div className="small" style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
      <span>Browser session cookie {has && <span className="xs muted">(saved: {names.join(', ') || 'yes'})</span>}</span>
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
