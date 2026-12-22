// Integration setup cards (Confluence / Jira / GitLab) + a panel that groups
// them. Extracted from Home so they can live in an Integrations section below
// the Chat composer — closest to where the chat tools they enable are used.
import { useEffect, useState } from 'react';
import { toast } from 'sonner';
import { integrationsApi } from '../api';
import { TriggersCard } from './TriggersCard';
import { IntegrationLog } from './IntegrationLog';
import { TlsNoVerifyToggle, TlsOffBadge } from './TlsToggle';
import { SessionCookieField } from './SessionCookieField';

const inputStyle = { width: '100%', maxWidth: 460, padding: '6px 8px', fontSize: 13 };

// Placeholder for the token/password field — masked hint when a secret is
// already stored, otherwise a per-auth-mode prompt.
function tokenPlaceholder(hasToken: boolean, authMode: 'pat' | 'basic'): string {
  if (hasToken) return '•••••• (leave blank to keep)';
  if (authMode === 'pat') return 'paste PAT';
  return 'password';
}

// ── Confluence integration card ──────────────────────────────────────────────
export function ConfluenceCard() {
  const [baseUrl, setBaseUrl] = useState('');
  const [token, setToken] = useState('');
  const [user, setUser] = useState('');
  const [authMode, setAuthMode] = useState<'pat' | 'basic'>('pat');
  const [insecure, setInsecure] = useState(false);
  const [noVerify, setNoVerify] = useState(false);
  const [hasToken, setHasToken] = useState(false);
  const [envManaged, setEnvManaged] = useState(false);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    integrationsApi.getConfluence().then(c => {
      setBaseUrl(c.base_url || '');
      setUser(c.user || '');
      setAuthMode(c.user ? 'basic' : 'pat');   // a stored user ⇒ basic was used
      setInsecure(!!c.insecure_tls);
      setNoVerify(!!c.tls_no_verify);
      setHasToken(!!c.has_token);
      setEnvManaged(!!c.env_managed);
    }).catch(() => { /* endpoint may be absent on old API */ });
  }, []);

  async function save() {
    setBusy(true);
    try {
      // PAT/Bearer ⇒ ALWAYS clear the user (a non-empty user forces Basic
      // auth on the server, which a PAT can't satisfy → 401).
      const c = await integrationsApi.setConfluence({
        base_url: baseUrl.trim(),
        user: authMode === 'basic' ? user.trim() : '',
        insecure_tls: insecure,
        tls_no_verify: noVerify,
        ...(token.trim() ? { token: token.trim() } : {}),
      });
      setHasToken(!!c.has_token);
      setToken('');
      toast.success('Confluence settings saved');
    } catch (e: any) {
      toast.error(`Save failed: ${e.message}`);
    } finally { setBusy(false); }
  }

  async function test() {
    setBusy(true);
    try {
      const r = await integrationsApi.testConfluence();
      if (r.ok) toast.success(`Connected to ${r.base_url || 'Confluence'} (${r.auth} auth)`);
      else {
        let extra = '';
        if (r.denied_reason) extra = ` [${r.denied_reason}]`;
        else if (r.detail) extra = ` — ${r.detail}`;
        toast.error(`${r.error || 'Test failed'} (${r.auth} auth)${extra}${r.hint ? ' — ' + r.hint : ''}${r.token_used ? ` (token sent ends ${r.token_used})` : ''}`, { duration: 20000 });
      }
    } catch (e: any) {
      toast.error(`Test failed: ${e.message}`);
    } finally { setBusy(false); }
  }

  return (
    <div style={{ marginTop: 6 }}>
      <div className="small muted" style={{ marginBottom: 8 }}>
        <strong>Confluence</strong><TlsOffBadge on={noVerify} /> (Server / Data Center) — chat tools to search, read,
        create &amp; update pages. Writes go through the chat approval gate.
        {envManaged && <span style={{ color: 'var(--warn, #f59e0b)' }}> · currently set via env (overrides this form)</span>}
      </div>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8, maxWidth: 460 }}>
        <label className="small">Base URL{' '}
          <input style={inputStyle} placeholder="https://confluence.yourco.internal"
                 value={baseUrl} onChange={e => setBaseUrl(e.target.value)} />
        </label>
        <label className="small">Auth{' '}
          <select style={inputStyle} value={authMode}
                  onChange={e => setAuthMode(e.target.value as 'pat' | 'basic')}>
            <option value="pat">Personal Access Token (Bearer) — recommended</option>
            <option value="basic">Username + Password (Basic)</option>
          </select>
        </label>
        <label className="small">{authMode === 'pat' ? 'Personal Access Token' : 'Password'}
          <input style={inputStyle} type="password"
                 placeholder={tokenPlaceholder(hasToken, authMode)}
                 value={token} onChange={e => setToken(e.target.value)} />
        </label>
        {authMode === 'basic' && (
          <label className="small">Username{' '}
            <input style={inputStyle} placeholder="you@company.com"
                   value={user} onChange={e => setUser(e.target.value)} />
          </label>
        )}
        <SessionCookieField name='confluence' />
        <TlsNoVerifyToggle checked={noVerify} onChange={setNoVerify} />
        <div className="row" style={{ gap: 8 }}>
          <button type="button" onClick={save} disabled={busy || !baseUrl.trim()}>Save</button>
          <button type="button" className="ghost" onClick={test} disabled={busy}>Test connection</button>
        </div>
        <div className="xs muted">
          Create a token in Confluence: avatar → Settings → Personal Access Tokens → Create token.
        </div>
      </div>
    </div>
  );
}

// ── Jira integration card ────────────────────────────────────────────────────
export function JiraCard() {
  const [baseUrl, setBaseUrl] = useState('');
  const [token, setToken] = useState('');
  const [user, setUser] = useState('');
  const [authMode, setAuthMode] = useState<'pat' | 'basic'>('pat');
  const [insecure, setInsecure] = useState(false);
  const [noVerify, setNoVerify] = useState(false);
  const [hasToken, setHasToken] = useState(false);
  const [envManaged, setEnvManaged] = useState(false);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    integrationsApi.getJira().then(c => {
      setBaseUrl(c.base_url || '');
      setUser(c.user || '');
      setAuthMode(c.user ? 'basic' : 'pat');   // a stored user ⇒ basic was used
      setInsecure(!!c.insecure_tls);
      setNoVerify(!!c.tls_no_verify);
      setHasToken(!!c.has_token);
      setEnvManaged(!!c.env_managed);
    }).catch(() => { /* endpoint may be absent on old API */ });
  }, []);

  async function save() {
    setBusy(true);
    try {
      // PAT/Bearer ⇒ ALWAYS clear the user (a non-empty user forces Basic
      // auth on the server, which a PAT can't satisfy → 401).
      const c = await integrationsApi.setJira({
        base_url: baseUrl.trim(),
        user: authMode === 'basic' ? user.trim() : '',
        insecure_tls: insecure,
        tls_no_verify: noVerify,
        ...(token.trim() ? { token: token.trim() } : {}),
      });
      setHasToken(!!c.has_token);
      setToken('');
      toast.success('Jira settings saved');
    } catch (e: any) {
      toast.error(`Save failed: ${e.message}`);
    } finally { setBusy(false); }
  }

  async function test() {
    setBusy(true);
    try {
      const r = await integrationsApi.testJira();
      if (r.ok) toast.success(`Connected to ${r.base_url || 'Jira'} as ${r.user || '?'} (${r.auth} auth)`);
      else {
        let extra = '';
        if (r.denied_reason) extra = ` [${r.denied_reason}]`;
        else if (r.detail) extra = ` — ${r.detail}`;
        toast.error(`${r.error || 'Test failed'} (${r.auth} auth)${extra}${r.hint ? ' — ' + r.hint : ''}${r.token_used ? ` (token sent ends ${r.token_used})` : ''}`, { duration: 20000 });
      }
    } catch (e: any) {
      toast.error(`Test failed: ${e.message}`);
    } finally { setBusy(false); }
  }

  return (
    <div style={{ marginTop: 6 }}>
      <div className="small muted" style={{ marginBottom: 8 }}>
        <strong>Jira</strong><TlsOffBadge on={noVerify} /> (Server / Data Center) — chat tools to search, read,
        create, update &amp; comment on issues. Writes go through the chat approval gate.
        {envManaged && <span style={{ color: 'var(--warn, #f59e0b)' }}> · currently set via env (overrides this form)</span>}
      </div>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8, maxWidth: 460 }}>
        <label className="small">Base URL{' '}
          <input style={inputStyle} placeholder="https://jira.yourco.internal"
                 value={baseUrl} onChange={e => setBaseUrl(e.target.value)} />
        </label>
        <label className="small">Auth{' '}
          <select style={inputStyle} value={authMode}
                  onChange={e => setAuthMode(e.target.value as 'pat' | 'basic')}>
            <option value="pat">Personal Access Token (Bearer) — recommended</option>
            <option value="basic">Username + Password (Basic)</option>
          </select>
        </label>
        <label className="small">{authMode === 'pat' ? 'Personal Access Token' : 'Password'}
          <input style={inputStyle} type="password"
                 placeholder={tokenPlaceholder(hasToken, authMode)}
                 value={token} onChange={e => setToken(e.target.value)} />
        </label>
        {authMode === 'basic' && (
          <label className="small">Username{' '}
            <input style={inputStyle} placeholder="you@company.com"
                   value={user} onChange={e => setUser(e.target.value)} />
          </label>
        )}
        <SessionCookieField name='jira' />
        <TlsNoVerifyToggle checked={noVerify} onChange={setNoVerify} />
        <div className="row" style={{ gap: 8 }}>
          <button type="button" onClick={save} disabled={busy || !baseUrl.trim()}>Save</button>
          <button type="button" className="ghost" onClick={test} disabled={busy}>Test connection</button>
        </div>
        <div className="xs muted">
          Create a token in Jira: avatar → Profile → Personal Access Tokens → Create token.
        </div>
      </div>
    </div>
  );
}

// ── GitLab integration card ──────────────────────────────────────────────────
export function GitlabCard() {
  const [baseUrl, setBaseUrl] = useState('');
  const [token, setToken] = useState('');
  const [project, setProject] = useState('');
  const [oauth, setOauth] = useState(false);
  const [insecure, setInsecure] = useState(false);
  const [noVerify, setNoVerify] = useState(false);
  const [hasToken, setHasToken] = useState(false);
  const [envManaged, setEnvManaged] = useState(false);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    integrationsApi.getGitlab().then(c => {
      setBaseUrl(c.base_url || '');
      setProject(c.project || '');
      setOauth(!!c.oauth);
      setInsecure(!!c.insecure_tls);
      setNoVerify(!!c.tls_no_verify);
      setHasToken(!!c.has_token);
      setEnvManaged(!!c.env_managed);
    }).catch(() => { /* endpoint may be absent on old API */ });
  }, []);

  async function save() {
    setBusy(true);
    try {
      const c = await integrationsApi.setGitlab({
        base_url: baseUrl.trim(),
        project: project.trim(),
        oauth,
        insecure_tls: insecure,
        tls_no_verify: noVerify,
        ...(token.trim() ? { token: token.trim() } : {}),
      });
      setHasToken(!!c.has_token);
      setToken('');
      toast.success('GitLab settings saved');
    } catch (e: any) {
      toast.error(`Save failed: ${e.message}`);
    } finally { setBusy(false); }
  }

  async function test() {
    setBusy(true);
    try {
      const r = await integrationsApi.testGitlab();
      if (r.ok) toast.success(`Connected to ${r.base_url || 'GitLab'} as ${r.user || '?'} (${r.auth} auth)`);
      else {
        const extra = r.detail ? ` — ${r.detail}` : '';
        toast.error(`${r.error || 'Test failed'} (${r.auth} auth)${extra}${r.hint ? ' — ' + r.hint : ''}${r.token_used ? ` (token sent ends ${r.token_used})` : ''}`, { duration: 20000 });
      }
    } catch (e: any) {
      toast.error(`Test failed: ${e.message}`);
    } finally { setBusy(false); }
  }

  return (
    <div style={{ marginTop: 6 }}>
      <div className="small muted" style={{ marginBottom: 8 }}>
        <strong>GitLab</strong><TlsOffBadge on={noVerify} /> (self-managed / SaaS) — chat tools to search, read,
        create, update &amp; comment on issues. Writes go through the chat approval gate.
        {envManaged && <span style={{ color: 'var(--warn, #f59e0b)' }}> · currently set via env (overrides this form)</span>}
      </div>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8, maxWidth: 460 }}>
        <label className="small">Base URL{' '}
          <input style={inputStyle} placeholder="https://gitlab.yourco.internal"
                 value={baseUrl} onChange={e => setBaseUrl(e.target.value)} />
        </label>
        <label className="small">Default project <span className="muted">(optional)</span>
          <input style={inputStyle} placeholder="group/subgroup/project  (or numeric id)"
                 value={project} onChange={e => setProject(e.target.value)} />
        </label>
        <label className="small">Access Token{' '}
          <input style={inputStyle} type="password"
                 placeholder={hasToken ? '•••••• (leave blank to keep)' : 'paste PAT / project / group token'}
                 value={token} onChange={e => setToken(e.target.value)} />
        </label>
        <label className="row small" style={{ gap: 6, alignItems: 'center' }}>
          <input type="checkbox" checked={oauth} onChange={e => setOauth(e.target.checked)} />{' '}
          Token is OAuth (send as Bearer instead of PRIVATE-TOKEN)
        </label>
        <SessionCookieField name='gitlab' />
        <TlsNoVerifyToggle checked={noVerify} onChange={setNoVerify} />
        <div className="row" style={{ gap: 8 }}>
          <button type="button" onClick={save} disabled={busy || !baseUrl.trim()}>Save</button>
          <button type="button" className="ghost" onClick={test} disabled={busy}>Test connection</button>
        </div>
        <div className="xs muted">
          Create a token in GitLab: avatar → Edit profile → Access Tokens (needs <code>read_api</code>, plus <code>api</code> for writes).
        </div>
      </div>
    </div>
  );
}

// ── Scan servers: SonarQube and Black Duck ───────────────────────────────────
const SCAN_TEXT = {
  sonar: {
    name: 'SonarQube',
    about: 'the agent reads a scan\u2019s quality gate, issues and hotspots. A pipeline check picks the Sonar job up by itself. Read-only.',
    placeholder: 'https://sonar.yourco.internal',
    tokenHelp: 'Create a token in SonarQube: avatar → My Account → Security → Generate Tokens (a user token; the user needs Browse on the projects).',
  },
  blackduck: {
    name: 'Black Duck',
    about: 'the agent reads a scan\u2019s policy violations and vulnerabilities. A pipeline check picks the Black Duck job up by itself. Read-only.',
    placeholder: 'https://blackduck.yourco.internal',
    tokenHelp: 'Create a token in Black Duck: user menu → My Access Tokens → Create Token (read access is enough).',
  },
} as const;

function ScanCard({ kind }: Readonly<{ kind: 'sonar' | 'blackduck' }>) {
  const text = SCAN_TEXT[kind];
  const [baseUrl, setBaseUrl] = useState('');
  const [token, setToken] = useState('');
  const [hasToken, setHasToken] = useState(false);
  const [noVerify, setNoVerify] = useState(false);
  const [envManaged, setEnvManaged] = useState(false);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    integrationsApi.getScan(kind).then(c => {
      setBaseUrl(c.base_url || '');
      setNoVerify(!!c.tls_no_verify);
      setHasToken(!!c.has_token);
      setEnvManaged(!!c.env_managed);
    }).catch(() => { /* endpoint may be absent on old API */ });
  }, [kind]);

  async function save() {
    setBusy(true);
    try {
      const c = await integrationsApi.setScan(kind, {
        base_url: baseUrl.trim(),
        tls_no_verify: noVerify,
        ...(token.trim() ? { token: token.trim() } : {}),
      });
      setHasToken(!!c.has_token);
      setToken('');
      toast.success(`${text.name} settings saved`);
    } catch (e: any) {
      toast.error(`Save failed: ${e.message}`);
    } finally { setBusy(false); }
  }

  async function test() {
    setBusy(true);
    try {
      const r = await integrationsApi.testScan(kind);
      if (r.ok) {
        const who = r.user ? ` as ${r.user}` : '';
        const version = r.version ? ` (version ${r.version})` : '';
        toast.success(`Connected to ${r.base_url || text.name}${who}${version}`);
      } else {
        const extra = r.detail ? ` — ${r.detail}` : '';
        toast.error(`${r.error || 'Test failed'}${extra}${r.hint ? ' — ' + r.hint : ''}${r.token_used ? ` (token sent ends ${r.token_used})` : ''}`, { duration: 20000 });
      }
    } catch (e: any) {
      toast.error(`Test failed: ${e.message}`);
    } finally { setBusy(false); }
  }

  return (
    <div style={{ marginTop: 6 }}>
      <div className="small muted" style={{ marginBottom: 8 }}>
        <strong>{text.name}</strong><TlsOffBadge on={noVerify} /> — {text.about}
        {envManaged && <span style={{ color: 'var(--warn, #f59e0b)' }}> · currently set via env (overrides this form)</span>}
      </div>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8, maxWidth: 460 }}>
        <label className="small">Base URL{' '}
          <input style={inputStyle} placeholder={text.placeholder}
                 value={baseUrl} onChange={e => setBaseUrl(e.target.value)} />
        </label>
        <label className="small">Access Token{' '}
          <input style={inputStyle} type="password"
                 placeholder={hasToken ? '•••••• (leave blank to keep)' : 'paste a token'}
                 value={token} onChange={e => setToken(e.target.value)} />
        </label>
        <SessionCookieField name={kind} />
        <TlsNoVerifyToggle checked={noVerify} onChange={setNoVerify} />
        <div className="row" style={{ gap: 8 }}>
          <button type="button" onClick={save} disabled={busy || !baseUrl.trim()}>Save</button>
          <button type="button" className="ghost" onClick={test} disabled={busy}>Test connection</button>
        </div>
        <div className="xs muted">{text.tokenHelp}</div>
      </div>
    </div>
  );
}

export function SonarCard() { return <ScanCard kind="sonar" />; }
export function BlackduckCard() { return <ScanCard kind="blackduck" />; }

// ── Email (SMTP / IMAP) integration card ─────────────────────────────────────
export function EmailCard() {
  const [smtpHost, setSmtpHost] = useState('');
  const [smtpPort, setSmtpPort] = useState(587);
  const [smtpUser, setSmtpUser] = useState('');
  const [smtpPassword, setSmtpPassword] = useState('');
  const [smtpFrom, setSmtpFrom] = useState('');
  const [smtpStarttls, setSmtpStarttls] = useState(true);
  const [smtpPlain, setSmtpPlain] = useState(false);
  const [imapHost, setImapHost] = useState('');
  const [imapPort, setImapPort] = useState(993);
  const [imapUser, setImapUser] = useState('');
  const [imapPassword, setImapPassword] = useState('');
  const [imapSsl, setImapSsl] = useState(true);
  const [hasImapPw, setHasImapPw] = useState(false);
  const [noVerify, setNoVerify] = useState(false);
  const [hasSmtpPw, setHasSmtpPw] = useState(false);
  const [envManaged, setEnvManaged] = useState(false);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    integrationsApi.getEmail().then(c => {
      setSmtpHost(c.smtp_host || '');
      setSmtpPort(c.smtp_port || 587);
      setSmtpUser(c.smtp_user || '');
      setSmtpFrom(c.smtp_from || '');
      setSmtpStarttls(c.smtp_starttls !== false);
      setSmtpPlain(!!c.smtp_plain);
      setImapHost(c.imap_host || '');
      setImapUser(c.imap_user || '');
      // Without a host the stored port / SSL are leftovers: keep 993 + SSL.
      if (c.imap_host) {
        setImapPort(c.imap_port || 993);
        setImapSsl(c.imap_ssl !== false);
      }
      setHasImapPw(!!c.has_imap_password);
      setNoVerify(!!c.tls_no_verify);
      setHasSmtpPw(!!c.has_smtp_password);
      setEnvManaged(!!c.env_managed);
    }).catch(() => { /* endpoint may be absent on old API */ });
  }, []);

  async function save() {
    setBusy(true);
    try {
      const c = await integrationsApi.setEmail({
        smtp_host: smtpHost.trim(), smtp_port: smtpPort,
        smtp_user: smtpUser.trim(), smtp_from: smtpFrom.trim(),
        smtp_starttls: smtpStarttls, smtp_plain: smtpPlain,
        imap_host: imapHost.trim(), imap_port: imapPort,
        imap_user: imapUser.trim(), imap_ssl: imapSsl,
        tls_no_verify: noVerify,
        ...(imapUser.trim() && imapPassword.trim() ? { imap_password: imapPassword.trim() } : {}),
        ...(smtpPassword.trim() ? { smtp_password: smtpPassword.trim() } : {}),
      });
      setHasSmtpPw(!!c.has_smtp_password);
      setHasImapPw(!!c.has_imap_password);
      setSmtpPassword(''); setImapPassword('');
      toast.success('Email settings saved');
    } catch (e: any) {
      toast.error(`Save failed: ${e.message}`);
    } finally { setBusy(false); }
  }

  async function test() {
    setBusy(true);
    try {
      const r = await integrationsApi.testEmail();
      if (r.ok) {
        const parts = [
          r.smtp?.ok ? `SMTP ${r.smtp.host || ''} ✓` : null,
          r.imap?.ok ? `IMAP ${r.imap.host || ''} ✓` : null,
        ].filter(Boolean);
        toast.success(`Connected — ${parts.join(' · ') || 'ok'}`);
        if (r.warning) toast.warning(r.warning, { duration: 14000 });
      } else {
        toast.error(`${r.error || 'Test failed'}${r.hint ? ' — ' + r.hint : ''}`, { duration: 14000 });
      }
    } catch (e: any) {
      toast.error(`Test failed: ${e.message}`);
    } finally { setBusy(false); }
  }

  return (
    <div style={{ marginTop: 6 }}>
      <div className="small muted" style={{ marginBottom: 8 }}>
        <strong>Email</strong><TlsOffBadge on={noVerify} /> (SMTP / IMAP) — chat &amp; agent tools to send
        and read mail on your own provider. Sends go through the chat approval gate.
        {envManaged && <span style={{ color: 'var(--warn, #f59e0b)' }}> · currently set via env (overrides this form)</span>}
      </div>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8, maxWidth: 460 }}>
        <div className="small" style={{ fontWeight: 600, marginTop: 2 }}>Send (SMTP)</div>
        <label className="small">Host{' '}
          <input style={inputStyle} placeholder="smtp.yourco.com"
                 value={smtpHost} onChange={e => setSmtpHost(e.target.value)} />
        </label>
        <label className="small">Port{' '}
          <input style={inputStyle} type="number"
                 value={smtpPort} onChange={e => setSmtpPort(Number(e.target.value) || 0)} />
        </label>
        <label className="small">Username{' '}
          <input style={inputStyle} placeholder="bot@yourco.com"
                 value={smtpUser} onChange={e => setSmtpUser(e.target.value)} />
        </label>
        <label className="small">Password / app token{' '}
          <input style={inputStyle} type="password"
                 placeholder={hasSmtpPw ? '•••••• (leave blank to keep)' : 'paste password / app token'}
                 value={smtpPassword} onChange={e => setSmtpPassword(e.target.value)} />
        </label>
        <label className="small">From address <span className="muted">(optional, defaults to username)</span>
          <input style={inputStyle} placeholder="bot@yourco.com"
                 value={smtpFrom} onChange={e => setSmtpFrom(e.target.value)} />
        </label>
        <label className="row small" style={{ gap: 6, alignItems: 'center' }}>
          <input type="checkbox" checked={smtpStarttls && !smtpPlain} disabled={smtpPlain}
                 onChange={e => setSmtpStarttls(e.target.checked)} />{' '}
          STARTTLS (port 587) — uncheck for implicit SSL (port 465)
        </label>
        <label className="row small" style={{ gap: 6, alignItems: 'center' }}>
          <input type="checkbox" checked={smtpPlain} onChange={e => setSmtpPlain(e.target.checked)} />{' '}
          No encryption — internal relay without login (port 25)
        </label>
        {smtpPlain && (
          <div className="xs" style={{ color: 'var(--warn, #f59e0b)' }}>
            Mail crosses your network readable. Clear the username and fill in the From address.
          </div>
        )}

        <div className="small" style={{ fontWeight: 600, marginTop: 6 }}>
          Read (IMAP) <span className="muted" style={{ fontWeight: 400 }}>— optional; fills the Actions inbox</span>
        </div>
        <label className="small">IMAP host <span className="muted">(leave blank to only send)</span>
          <input style={inputStyle} placeholder="mail.yourco.com"
                 value={imapHost} onChange={e => setImapHost(e.target.value)} />
        </label>
        {imapHost.trim() && (<>
          <label className="small">IMAP port{' '}
            <input style={inputStyle} type="number"
                   value={imapPort} onChange={e => setImapPort(Number(e.target.value) || 0)} />
          </label>
          <label className="small">IMAP username <span className="muted">(leave blank to use the SMTP login)</span>
            <input style={inputStyle}
                   value={imapUser} onChange={e => setImapUser(e.target.value)} />
          </label>
          {imapUser.trim() && (
            <label className="small">IMAP password{' '}
              <input style={inputStyle} type="password"
                     placeholder={hasImapPw ? '•••••• (leave blank to keep)' : 'paste password / app token'}
                     value={imapPassword} onChange={e => setImapPassword(e.target.value)} />
            </label>
          )}
          <label className="row small" style={{ gap: 6, alignItems: 'center' }}>
            <input type="checkbox" checked={imapSsl} onChange={e => setImapSsl(e.target.checked)} />{' '}
            IMAP over SSL (port 993)
          </label>
        </>)}

        <TlsNoVerifyToggle checked={noVerify} onChange={setNoVerify}
          label="Don't verify TLS certificate (insecure)" />

        <div className="row" style={{ gap: 8 }}>
          <button type="button" onClick={save} disabled={busy || (!smtpHost.trim() && !imapHost.trim())}>Save</button>
          <button type="button" className="ghost" onClick={test} disabled={busy}>Test connection</button>
        </div>
        <div className="xs muted">
          For Gmail/Outlook use an app password.
        </div>
      </div>
    </div>
  );
}

// ── Grouped panel: all integration cards, divider-separated ───────────────────
// Collapsible. `defaultOpen` expands it (Settings page); collapsed elsewhere.
export function IntegrationsPanel({ defaultOpen = false }: Readonly<{ defaultOpen?: boolean }>) {
  const [open, setOpen] = useState(defaultOpen);
  const divider = <div style={{ height: 1, background: 'var(--border, #2a2a2a)', margin: '16px 0' }} />;
  return (
    <div className="card" style={{ marginTop: 12 }}>
      <button type="button"
        className="ghost"
        onClick={() => setOpen(o => !o)}
        style={{ display: 'flex', alignItems: 'center', gap: 8, width: '100%',
                 justifyContent: 'space-between', background: 'none', border: 'none',
                 padding: 0, cursor: 'pointer' }}
        title="Connect Jira / Confluence / GitLab / SonarQube / Black Duck / Email so the chat agent can use them"
      >
        <h2 style={{ fontSize: 14, margin: 0 }}>Integrations</h2>
        <span className="small muted">{open ? '▾ hide' : '▸ Jira · Confluence · GitLab · Sonar · Black Duck · Email · Triggers'}</span>
      </button>
      {open && (
        <div style={{ marginTop: 8 }}>
          <ConfluenceCard />
          {divider}
          <JiraCard />
          {divider}
          <GitlabCard />
          {divider}
          <SonarCard />
          {divider}
          <BlackduckCard />
          {divider}
          <EmailCard />
          {divider}
          <TriggersCard />
          {divider}
          <IntegrationLog />
        </div>
      )}
    </div>
  );
}
