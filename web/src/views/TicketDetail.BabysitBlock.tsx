// PR babysitter state (runtime/pr_babysit) — read from ticket.metadata.babysit,
// the same record GET /api/tickets/{id}/babysit returns.

type BabysitAction = { kind?: string; detail?: string; at?: string };

export type Babysit = {
  status?: string;
  pr_url?: string;
  forge?: string;
  attempts?: number;
  max_attempts?: number;
  ci?: string;
  approved?: boolean;
  conflict?: boolean | null;
  reason?: string;
  last_action?: BabysitAction;
  history?: BabysitAction[];
};

const STATUS_CHIP: Record<string, string> = {
  watching: 'active',
  fixing: 'active',
  ready: 'ok',
  merged: 'ok',
  closed: '',
  gave_up: 'err',
  stopped: '',
};

export function BabysitBlock({ b }: Readonly<{ b: Babysit }>) {
  const status = b.status || 'watching';
  const recent = (b.history || []).slice(-5).reverse();
  return (
    <div className="card">
      <div className="card-header">
        <h2>PR babysit</h2>
      </div>
      <div className="stack" style={{ gap: 6 }}>
        <div className="row" style={{ gap: 6, flexWrap: 'wrap' }}>
          <span className={`chip sm ${STATUS_CHIP[status] || ''}`}>{status.replace('_', ' ')}</span>
          <span className="chip sm">attempts {b.attempts ?? 0}/{b.max_attempts ?? '?'}</span>
          {b.ci && <span className="chip sm">CI {b.ci}</span>}
          {b.approved && <span className="chip sm">approved</span>}
          {b.conflict && <span className="chip sm">conflict</span>}
        </div>
        {b.pr_url && (
          <div className="small">
            <a href={b.pr_url} target="_blank" rel="noreferrer">{b.pr_url}</a>
          </div>
        )}
        {b.reason && <div className="small">Gave up: {b.reason}</div>}
        {b.last_action?.detail && (
          <div className="small muted">Last: {b.last_action.detail}</div>
        )}
        {recent.length > 1 && (
          <details>
            <summary className="small">History ({recent.length})</summary>
            <ul className="small" style={{ marginTop: 4 }}>
              {recent.map((a) => (
                <li key={`${a.at}-${a.kind}`}>
                  <span className="muted">{(a.at || '').slice(0, 16).replace('T', ' ')}</span> {a.detail}
                </li>
              ))}
            </ul>
          </details>
        )}
      </div>
    </div>
  );
}
