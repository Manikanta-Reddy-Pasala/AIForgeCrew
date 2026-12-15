/**
 * Connection log: every Jira / Confluence / GitLab / SonarQube / Black Duck
 * request AIForge made — URL, status, time, auth KIND (never the token),
 * proxy, TLS mode, and on failure the server's first words. Read from
 * GET /api/integrations/log (file: $AIFORGE_CONFIG_DIR/logs/integrations.log).
 */
import { useCallback, useEffect, useState } from 'react';
import { j } from '../api/core';

type Entry = {
  at: string; integration: string; method: string; url: string; auth: string;
  proxy: string; tls: string; status: number | null; ms: number; ok: boolean;
  redirected_to?: string; error?: string; body?: string; denied?: string;
};

export function IntegrationLog({ integration = '' }: Readonly<{ integration?: string }>) {
  const [rows, setRows] = useState<Entry[] | null>(null);
  const [path, setPath] = useState('');
  const [onlyErr, setOnlyErr] = useState(false);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    setBusy(true);
    try {
      const q = new URLSearchParams({ limit: '100', ...(integration ? { integration } : {}) });
      const r = await j<{ entries: Entry[]; path: string }>(`/integrations/log?${q}`);
      setRows(r.entries); setPath(r.path);
    } catch { setRows([]); }
    finally { setBusy(false); }
  }, [integration]);

  useEffect(() => { load(); }, [load]);

  async function clear() {
    await j('/integrations/log', { method: 'DELETE' }).catch(() => undefined);
    load();
  }

  const shown = (rows || []).filter(r => !onlyErr || !r.ok);
  return (
    <div style={{ marginTop: 14, paddingTop: 10, borderTop: '1px solid var(--border, #2a2a2a)' }}>
      <div className="row" style={{ gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
        <strong className="small">Connection log{integration ? ` · ${integration}` : ''}</strong>
        <label className="row xs" style={{ gap: 4, alignItems: 'center' }}>
          <input type="checkbox" style={{ width: 'auto', margin: 0 }} checked={onlyErr}
                 onChange={e => setOnlyErr(e.target.checked)} /> failures only
        </label>
        <button type="button" className="ghost sm" disabled={busy} onClick={load}>Refresh</button>
        <button type="button" className="ghost sm" disabled={busy || !rows?.length} onClick={clear}>Clear</button>
        {path && <span className="xs muted" title={path}>file: {path}</span>}
      </div>
      {rows && shown.length === 0 && (
        <div className="xs muted" style={{ marginTop: 6 }}>
          No requests logged yet — press “Test connection”, then Refresh.
        </div>
      )}
      {shown.length > 0 && (
        <div style={{ maxHeight: 320, overflow: 'auto', marginTop: 6 }}>
          <table className="xs" style={{ width: '100%', borderCollapse: 'collapse' }}>
            <thead>
              <tr style={{ textAlign: 'left' }}>
                <th>Time</th><th>Service</th><th>Request</th><th>Result</th><th>ms</th><th>Auth · proxy · TLS</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((r, i) => (
                <tr key={i} style={{ verticalAlign: 'top', borderTop: '1px solid var(--border, #2a2a2a)' }}>
                  <td style={{ whiteSpace: 'nowrap' }}>{r.at.slice(11)}</td>
                  <td>{r.integration}</td>
                  <td style={{ wordBreak: 'break-all' }}>
                    {r.method} {r.url}
                    {r.redirected_to && <div className="muted">→ redirected to {r.redirected_to}</div>}
                  </td>
                  <td style={{ color: r.ok ? 'var(--ok, #16a34a)' : 'var(--danger, #dc2626)' }}>
                    {r.status ?? '—'} {r.ok ? 'ok' : ''}
                    {r.error && <div style={{ wordBreak: 'break-word' }}>{r.error}</div>}
                    {r.denied && <div className="muted">{r.denied}</div>}
                    {r.body && <div className="muted" style={{ wordBreak: 'break-word' }}>server said: {r.body}</div>}
                  </td>
                  <td>{r.ms}</td>
                  <td className="muted">{r.auth} · {r.proxy === 'none' ? 'no proxy' : `proxy ${r.proxy}`} · {r.tls}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
