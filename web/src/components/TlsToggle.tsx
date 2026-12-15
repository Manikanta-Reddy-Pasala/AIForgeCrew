// "Don't verify TLS certificate" — the explicit, opt-in switch from net.tls.
// One checkbox per integration card, plus a small amber badge shown next to
// the integration's name while verification is off.

export function TlsOffBadge({ on, title }: Readonly<{ on: boolean; title?: string }>) {
  if (!on) return null;
  return (
    <span className="xs" title={title || 'TLS certificate verification is OFF for this connection'}
          style={{ marginLeft: 6, padding: '1px 6px', borderRadius: 8,
                   background: 'rgba(245, 158, 11, 0.15)', color: 'var(--warn, #f59e0b)',
                   border: '1px solid rgba(245, 158, 11, 0.5)', whiteSpace: 'nowrap' }}>
      TLS verify off
    </span>
  );
}

export function TlsNoVerifyToggle({ checked, onChange, label = "Don't verify TLS certificate (insecure)" }:
  Readonly<{ checked: boolean; onChange: (v: boolean) => void; label?: string }>) {
  return (
    <div>
      <label className="row small" style={{ gap: 6, alignItems: 'center' }}>
        <input type="checkbox" checked={checked} onChange={e => onChange(e.target.checked)} />{' '}
        {label}
      </label>
      <div className="xs" style={{ color: checked ? 'var(--warn, #f59e0b)' : undefined, opacity: checked ? 1 : 0.7 }}>
        Accepts any certificate — use only for an internal / intercepting CA you cannot install.
        Better: add the company CA in Settings → Network → CA bundle.
      </div>
    </div>
  );
}
