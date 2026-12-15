/**
 * Settings → Network: "Don't verify TLS certificates".
 *
 * The explicit, opt-in escape hatch for an estate behind a TLS-intercepting
 * appliance whose CA cannot be installed. Shown right under the CA bundle,
 * because adding the CA is the better fix and the operator should see both.
 * Takes effect on the next connection — no restart.
 */
import { useEffect, useState } from 'react';
import { api } from '../api/client';
import type { TlsStatus } from '../api/client';
import { TlsOffBadge } from '../components/TlsToggle';

const SCOPES: { key: string; label: string }[] = [
  { key: 'llm', label: 'Model endpoints (chat, streaming, embeddings, rerank, /v1/models)' },
  { key: 'web', label: 'Web fetch' },
  { key: 'mcp', label: 'MCP servers' },
  { key: 'memory', label: 'Memory service / sync' },
  { key: 'github', label: 'GitHub (triggers, resolver)' },
];

const INTEGRATION_LABEL: Record<string, string> = {
  email: 'Email', jira: 'Jira', confluence: 'Confluence', gitlab: 'GitLab',
  sonar: 'SonarQube', blackduck: 'Black Duck',
};

export default function TlsCard() {
  const [st, setSt] = useState<TlsStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');

  useEffect(() => { api.tls().then(setSt).catch(() => setSt(null)); }, []);

  const save = async (body: { insecure_all?: boolean; scopes?: Record<string, boolean> }) => {
    setBusy(true); setErr('');
    try { setSt(await api.setTls(body)); }
    catch (e: any) { setErr(String(e?.message || e)); }
    finally { setBusy(false); }
  };

  if (!st) return null;
  const allOff = st.insecure_all || st.env_insecure_all;
  const intOff = Object.entries(st.integrations || {}).filter(([, v]) => v).map(([k]) => INTEGRATION_LABEL[k] || k);

  return (
    <div style={{ marginTop: 14, paddingTop: 10, borderTop: '1px solid var(--border, #2a2a2a)' }}>
      <h3 style={{ marginBottom: 4 }}>Don&apos;t verify TLS certificates
        <TlsOffBadge on={allOff || intOff.length > 0 || Object.values(st.scopes || {}).some(Boolean)} />
      </h3>
      <div style={{ fontSize: 12, opacity: 0.75, marginBottom: 8 }}>
        Last resort when your network re-signs HTTPS with a CA you cannot add above.
        With verification off, anyone on the network path can read or change the traffic,
        including passwords and tokens. Adding the CA above is always the better fix.
      </div>
      <label className="row small" style={{ gap: 6, alignItems: 'center' }}>
        <input type="checkbox" style={{ width: 'auto', margin: 0 }} disabled={busy || st.env_insecure_all} checked={allOff}
               onChange={e => save({ insecure_all: e.target.checked })} />{' '}
        <strong>Don&apos;t verify TLS certificates (all connections)</strong>
      </label>
      {st.env_insecure_all && (
        <div className="xs" style={{ color: 'var(--warn, #f59e0b)' }}>
          Set by AIFORGE_TLS_INSECURE in the environment — change it there.
        </div>
      )}
      {allOff && (
        <div className="xs" style={{ color: 'var(--warn, #f59e0b)', marginTop: 4 }}>
          Verification is OFF for every outbound connection: models, integrations, email, web, MCP.
        </div>
      )}
      <div className="small" style={{ marginTop: 10, fontWeight: 600 }}>Or only for:</div>
      {SCOPES.map(s => (
        <label key={s.key} className="row small" style={{ gap: 6, alignItems: 'center' }}>
          <input type="checkbox" style={{ width: 'auto', margin: 0 }} disabled={busy || allOff} checked={allOff || !!st.scopes?.[s.key]}
                 onChange={e => save({ scopes: { [s.key]: e.target.checked } })} />{' '}
          {s.label}
        </label>
      ))}
      <div className="xs muted" style={{ marginTop: 6 }}>
        Email, Jira, Confluence, GitLab, SonarQube and Black Duck each have their own
        checkbox on their card under Integrations.
        {intOff.length > 0 && <> Currently off for: <strong>{intOff.join(', ')}</strong>.</>}
      </div>
      {err && <div style={{ color: 'var(--danger, #b00)', fontSize: 12, marginTop: 6 }}>{err}</div>}
    </div>
  );
}
