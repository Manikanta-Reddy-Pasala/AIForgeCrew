// Actions — "what needs you" across Jira / Confluence / Email.
// Backend contract: aiforge_core/actions/README.md.
import { useCallback, useEffect, useMemo, useState } from 'react';
import { useLocation, useNavigate, Link } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { toast } from 'sonner';
import { actionsApi, type ActionItem, type ActionStatus, type ItemQuery } from '../api/actions';
import { Icon } from '../icons';
import { ItemRow, SrcIcon, type SnoozeChoice } from './Actions.Item';
import { DetailPanel } from './Actions.Detail';
import { SettingsDrawer } from './Actions.Settings';
import { MailTopicsView } from './Actions.Topics';
import { MailSortModal, type MailSortView } from './Actions.MailSort';
import {
  TAB_ORDER, TAB_SOURCE, TAB_SECTIONS, TAB_LABEL, tabFromHash, waitingSection,
  srcMeta, ago, inFrom, startOfToday, snoozeUntil, chatTaskText, type TabKey,
} from './Actions.helpers';
import './Actions.css';

const KNOWN_SOURCES = ['confluence', 'jira', 'email'];
const SETTINGS_LINK = '/?tab=integrations';

function useDebounced<T>(v: T, ms: number): T {
  const [d, setD] = useState(v);
  useEffect(() => { const t = setTimeout(() => setD(v), ms); return () => clearTimeout(t); }, [v, ms]);
  return d;
}

type Group = { key: string; title: string; items: ActionItem[]; source?: string; section?: string; urgent?: boolean; hint?: string };

function SourceChips({ status }: Readonly<{ status?: ActionStatus }>) {
  const problems = KNOWN_SOURCES.flatMap(name => {
    const st = status?.sources?.[name];
    if (st && !st.configured && st.not_configured_reason?.startsWith('only SMTP'))
      return [{ name, err: false, text: st.not_configured_reason }];
    if (!st || !st.configured || !st.enabled) return [];
    if (st.last_error) return [{ name, err: true, text: st.last_error }];
    if (st.identity_warning) return [{ name, err: false, text: st.identity_warning }];
    return [];
  });
  return (
    <>
    <div className="act-sources">
      {KNOWN_SOURCES.map(name => {
        const st = status?.sources?.[name];
        const m = srcMeta(name);
        if (!st || !st.configured) {
          return (
            <span key={name} className="act-src-chip off" title={st?.not_configured_reason || ''}>
              <SrcIcon source={name} />{m.label}<span className="st">{st?.not_configured_reason?.startsWith('only SMTP') ? 'send only' : 'not configured'}</span>
              <Link to={SETTINGS_LINK} className="xs">Connect →</Link>
            </span>
          );
        }
        const err = !!st.last_error;
        const warn = !err && !!st.identity_warning;
        const disabled = !st.enabled;
        const state = disabled ? 'paused' : err ? 'error' : st.connected ? (warn ? '✓ connected · check who am I' : '✓ connected') : 'not scanned yet';
        const tip = err ? `Last scan failed: ${st.last_error}`
          : warn ? st.identity_warning
          : st.last_ok_at ? `Last ok ${ago(st.last_ok_at)}` : '';
        return (
          <span key={name} className={`act-src-chip${err ? ' err' : ''}${disabled ? ' off' : ''}`} title={tip}>
            <SrcIcon source={name} />{m.label}
            {st.scope && <span className="muted xs">{st.scope}</span>}
            <span className={`st${err ? ' err' : !st.connected || disabled || warn ? ' idle' : ''}`}>{state}</span>
            {err && <Link to={SETTINGS_LINK} className="xs">Fix →</Link>}
          </span>
        );
      })}
    </div>
    {problems.length > 0 && (
      <div className="act-src-problems">
        {problems.map(p => (
          <div key={p.name} className={`act-src-problem${p.err ? ' err' : ''}`}>
            <b>{srcMeta(p.name).label}:</b> {p.err ? 'last scan failed — ' : ''}{p.text}
          </div>
        ))}
      </div>
    )}
    </>
  );
}

export default function Actions() {
  const loc = useLocation();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const tab = tabFromHash(loc.hash);

  const [sub, setSub] = useState('all');
  const [time, setTime] = useState<'today' | '7d'>('7d');
  const [showDone, setShowDone] = useState(false);
  const [qText, setQText] = useState('');
  const q = useDebounced(qText.trim(), 300);
  const [selId, setSelId] = useState<string | null>(null);
  const [selOverride, setSelOverride] = useState<ActionItem | null>(null);
  const [drawer, setDrawer] = useState(false);
  const [scanPoll, setScanPoll] = useState(false);
  const [aiMissing, setAiMissing] = useState(false);
  const [sortView, setSortView] = useState<MailSortView | null>(null);
  const [byTopic, setByTopic] = useState(false);
  const [, setTick] = useState(0);

  // Tab change → reset the per-tab filters ("All" defaults to today).
  useEffect(() => {
    setSub('all');
    setSelId(null);
    setTime(tab === 'all' ? 'today' : '7d');
  }, [tab]);

  // Re-render "4 min ago" labels.
  useEffect(() => { const t = setInterval(() => setTick(x => x + 1), 30_000); return () => clearInterval(t); }, []);

  const counts = useQuery({ queryKey: ['actions', 'counts'], queryFn: actionsApi.counts, refetchInterval: 60_000 });
  const status = useQuery({
    queryKey: ['actions', 'status'], queryFn: actionsApi.status,
    refetchInterval: scanPoll ? 2_000 : 30_000,
  });

  const query: ItemQuery = useMemo(() => {
    const src = TAB_SOURCE[tab];
    const out: ItemQuery = { limit: 500, include_done: showDone || undefined, q: q || undefined };
    out.since = time === 'today' ? startOfToday() : Date.now() / 1000 - 7 * 86400;
    if (tab === 'waiting') out.needs_reply = true;
    if (src) out.source = src;
    if (src && sub !== 'all') out.section = sub;
    return out;
  }, [tab, sub, time, showDone, q]);

  const items = useQuery({
    queryKey: ['actions', 'items', query],
    queryFn: () => actionsApi.items(query),
    refetchInterval: 60_000,
    placeholderData: prev => prev,
  });

  const refreshAll = useCallback(() => {
    qc.invalidateQueries({ queryKey: ['actions'] });
  }, [qc]);

  // Scan now → poll /status until not scanning → refetch.
  useEffect(() => {
    if (!scanPoll || !status.data) return;
    if (!status.data.scanning) {
      setScanPoll(false);
      refreshAll();
      const errs = Object.entries(status.data.sources).filter(([, s]) => s.enabled && s.configured && s.last_error);
      if (errs.length) toast.error(`Scan finished with errors: ${errs.map(([k]) => srcMeta(k).label).join(', ')}`);
      else toast.success('Scan finished');
    }
  }, [scanPoll, status.data, refreshAll]);

  async function scanNow() {
    try {
      const r = await actionsApi.scan();
      if (!r.ok && !r.busy) { toast.error(r.error || 'Scan did not start'); return; }
      setScanPoll(true);
      qc.invalidateQueries({ queryKey: ['actions', 'status'] });
    } catch (e) { toast.error(`Scan failed: ${(e as Error).message}`); }
  }

  const topics = tab === 'mail' && byTopic;
  const list = items.data?.items || [];
  const visible = tab === 'waiting' && sub !== 'all' ? list.filter(i => waitingSection(i) === sub) : list;

  const groups: Group[] = useMemo(() => {
    if (tab === 'waiting') {
      return visible.length ? [{ key: 'waiting', title: 'Waiting on you', items: visible, urgent: true,
        hint: 'Asked you, no reply from you yet — oldest first' }] : [];
    }
    if (tab === 'all') {
      const g: Group[] = [];
      const waiting = visible.filter(i => i.needs_reply);
      if (waiting.length) g.push({ key: 'waiting', title: 'Waiting on you', items: waiting, urgent: true });
      for (const src of ['jira', 'confluence', 'email']) {
        const its = visible.filter(i => !i.needs_reply && i.source === src);
        if (its.length) g.push({ key: src, title: srcMeta(src).label, items: its, source: src });
      }
      const other = visible.filter(i => !i.needs_reply && !KNOWN_SOURCES.includes(i.source));
      if (other.length) g.push({ key: 'other', title: 'Other', items: other });
      return g;
    }
    const src = TAB_SOURCE[tab]!;
    const secs = [...TAB_SECTIONS[tab]];
    for (const i of visible) if (i.section && !secs.includes(i.section)) secs.push(i.section);
    const g: Group[] = secs.map(sec => ({ key: sec, title: sec, items: visible.filter(i => i.section === sec), source: src, section: sec }))
      .filter(x => x.items.length);
    const none = visible.filter(i => !i.section);
    if (none.length) g.push({ key: '_', title: 'Other', items: none, source: src });
    return g;
  }, [tab, visible]);

  const selFromList = selId ? list.find(i => i.id === selId) : undefined;
  const sel = selOverride && selOverride.id === selId ? { ...selFromList, ...selOverride } as ActionItem : selFromList;

  // Selected item not in the current list (e.g. done + hidden) → fetch it once.
  useEffect(() => {
    if (!selId || selFromList || (selOverride && selOverride.id === selId)) return;
    actionsApi.item(selId).then(setSelOverride).catch(() => setSelId(null));
  }, [selId, selFromList, selOverride]);

  async function select(it: ActionItem) {
    if (selId === it.id) { setSelId(null); return; }
    setSelId(it.id);
    setSelOverride(null);
    if (it.state === 'new') {
      try { await actionsApi.setState(it.id, 'seen'); refreshAll(); } catch { /* best effort */ }
    }
  }

  async function markDone(it: ActionItem) {
    try {
      await actionsApi.setState(it.id, 'done');
      if (selId === it.id) setSelId(null);
      refreshAll();
      toast.success(`Done: ${it.title}`, {
        action: { label: 'Undo', onClick: async () => {
          try { await actionsApi.setState(it.id, 'undo'); refreshAll(); } catch (e) { toast.error(`Undo failed: ${(e as Error).message}`); }
        } },
        duration: 8000,
      });
    } catch (e) { toast.error(`Could not mark done: ${(e as Error).message}`); }
  }

  async function snooze(it: ActionItem, c: SnoozeChoice) {
    try {
      const until = snoozeUntil(c);
      await actionsApi.setState(it.id, 'snooze', until);
      if (selId === it.id) setSelId(null);
      refreshAll();
      const label = c === '1h' ? '1 hour' : c === 'tomorrow' ? 'tomorrow 09:00' : 'next Monday';
      toast.success(`Snoozed until ${label}`, {
        action: { label: 'Undo', onClick: async () => { await actionsApi.setState(it.id, 'undo').catch(() => null); refreshAll(); } },
      });
    } catch (e) { toast.error(`Could not snooze: ${(e as Error).message}`); }
  }

  function chatTask(it: ActionItem) {
    navigate(`/chat?prefill=${encodeURIComponent(chatTaskText(it))}`);
  }

  async function markAllSeen(g: Group) {
    try {
      const body = g.urgent ? { needs_reply: true } : { source: g.source, section: g.section };
      const r = await actionsApi.markSeen(body);
      refreshAll();
      toast.success(r.updated ? `Marked ${r.updated} seen` : 'Nothing new here');
    } catch (e) { toast.error(`Mark seen failed: ${(e as Error).message}`); }
  }

  const st = status.data;
  const anyConfigured = st ? Object.values(st.sources).some(s => s.configured) : true;
  const c = counts.data;
  const tabCount = (t: TabKey): { n: number | string; urgent?: boolean } => {
    if (!c) return { n: '' };
    if (t === 'waiting') return { n: c.waiting?.total ?? 0, urgent: (c.waiting?.total ?? 0) > 0 };
    if (t === 'all') return { n: c.all_today?.total ? `${c.all_today.total} today` : 'today' };
    const src = TAB_SOURCE[t]!;
    return { n: (c as unknown as Record<string, { total: number }>)[src]?.total ?? 0 };
  };
  const subs = TAB_SECTIONS[tab];
  const sectionCounts = tab === 'waiting' ? c?.sections?.waiting : c?.sections?.[TAB_SOURCE[tab] || ''];
  const scanning = scanPoll || !!st?.scanning;

  return (
    <div className="act-page">
      <div className="page-header" style={{ marginBottom: 14 }}>
        <div>
          <h1>Actions</h1>
          <div className="subtitle">What needs you across Confluence, Jira and Email. Only items that involve you.</div>
        </div>
        <div className="act-scanline">
          <span>
            Last scanned <b>{ago(st?.last_scan_at)}</b>
            {st?.next_scan_at ? <> · next in {inFrom(st.next_scan_at)}</> : st ? <> · automatic scans off</> : null}
          </span>
          <button type="button" className="ghost sm" onClick={() => setDrawer(true)}><Icon.Settings size={12} /> Scan settings</button>
          <button type="button" className="sm" onClick={scanNow} disabled={scanning || !anyConfigured}>
            {scanning ? <><span className="act-spin light" /> Scanning…</> : <><Icon.Refresh size={12} /> Scan now</>}
          </button>
        </div>
      </div>

      <SourceChips status={st} />

      {st && !anyConfigured ? (
        <div className="card act-connect">
          <div className="empty-icon act-empty-icon"><Icon.Inbox size={20} /></div>
          <h3>Connect a source to start</h3>
          <p className="muted">Connect Jira / Confluence / Email in Settings → Integrations. Actions then scans them and lists what is waiting on you.</p>
          <Link to={SETTINGS_LINK}><button type="button">Open Settings → Integrations</button></Link>
        </div>
      ) : (
        <>
          <nav className="act-tabs" role="tablist">
            {TAB_ORDER.map(t => {
              const tc = tabCount(t);
              const src = TAB_SOURCE[t];
              return (
                <button type="button" key={t} role="tab" aria-selected={tab === t} className={tab === t ? 'on' : ''}
                        onClick={() => navigate({ hash: t }, { replace: false })}>
                  {t === 'waiting' && <span className="act-tdot" />}
                  {src && t !== 'all' && <SrcIcon source={src} small />}
                  {TAB_LABEL[t]}
                  {tc.n !== '' && <span className={`act-tc${tc.urgent ? ' urgent' : ''}`}>{tc.n}</span>}
                </button>
              );
            })}
          </nav>

          <div className="act-filters">
            {tab === 'mail' && <>
              <span className="act-flabel">View</span>
              <div className="act-seg">
                <button type="button" className={byTopic ? '' : 'on'} onClick={() => setByTopic(false)}>List</button>
                <button type="button" className={byTopic ? 'on' : ''} onClick={() => setByTopic(true)}>By topic</button>
              </div>
            </>}
            {subs.length > 0 && !topics && <>
              <span className="act-flabel">Show</span>
              <div className="act-seg">
                {['all', ...subs].map(v => (
                  <button type="button" key={v} className={sub === v ? 'on' : ''} onClick={() => setSub(v)}>
                    {v === 'all' ? 'All' : v}
                    {v !== 'all' && sectionCounts?.[v] ? <span className="act-segn">{sectionCounts[v]}</span> : null}
                  </button>
                ))}
              </div>
            </>}
            <span className="act-flabel">Time</span>
            <div className="act-seg">
              <button type="button" className={time === 'today' ? 'on' : ''} onClick={() => setTime('today')}>Today</button>
              <button type="button" className={time === '7d' ? 'on' : ''} onClick={() => setTime('7d')}>7 days</button>
            </div>
            {!topics && <label className="act-check"><input type="checkbox" checked={showDone} onChange={e => setShowDone(e.target.checked)} /> Show done</label>}
            {tab === 'mail' && st?.sources?.email?.configured && (
              <button type="button" className="ghost sm act-ms-btn" onClick={() => setSortView('preview')}
                      title="Move Jira, Confluence, Teams and keyword-rule emails into their own folders">
                <Icon.Folder size={12} /> Sort mail into folders
              </button>
            )}
            {!topics && <div className="act-search">
              <Icon.Search size={14} />
              <input value={qText} onChange={e => setQText(e.target.value)} placeholder="Search title, person, key…" />
              {qText && <button type="button" className="icon" aria-label="Clear search" onClick={() => setQText('')}><Icon.X size={12} /></button>}
            </div>}
          </div>

          <div className={`act-work${sel ? '' : ' nodetail'}`}>
            <div>
              {topics && <MailTopicsView window={time} selId={selId} onOpen={id => { setSelOverride(null); setSelId(cur => (cur === id ? null : id)); }} />}
              {!topics && items.isLoading && <div className="act-section"><div className="skeleton" style={{ height: 160, margin: 12 }} /></div>}
              {!topics && items.isError && (
                <div className="act-section"><div className="act-emptytxt" style={{ color: 'var(--err)' }}>
                  Could not load actions: {(items.error as Error).message}</div></div>
              )}
              {!topics && !items.isLoading && !items.isError && groups.length === 0 && (
                <div className="act-section">
                  <div className="empty">
                    <div className="empty-icon"><Icon.Check size={18} /></div>
                    {tab === 'waiting' && !q
                      ? <><b style={{ color: 'var(--fg-0)' }}>Nothing is waiting on you.</b><span>Nobody asked you anything you have not answered. Nice.</span></>
                      : <span>Nothing here{q ? ` for “${q}”` : ''}. You are all caught up.</span>}
                  </div>
                </div>
              )}
              {!topics && groups.map(g => (
                <div className="act-section" key={g.key}>
                  <div className={`act-sec-head${g.urgent ? ' urgent' : ''}`}>
                    {g.urgent ? <span style={{ color: 'var(--err)' }}>●</span> : g.source ? <SrcIcon source={g.source} small /> : null}
                    <h3>{g.title}</h3>
                    <span className="act-count">{g.items.length}</span>
                    {g.hint && <span className="xs muted">{g.hint}</span>}
                    <span className="act-spacer" />
                    {g.items.some(i => i.state === 'new') && (
                      <button type="button" className="ghost sm" onClick={() => markAllSeen(g)}>Mark all seen</button>
                    )}
                  </div>
                  {g.items.map(it => (
                    <ItemRow key={it.id} it={it} selected={selId === it.id} inWaitingTab={!!g.urgent}
                             onSelect={() => select(it)} onDone={() => markDone(it)}
                             onSnooze={ch => snooze(it, ch)} onTask={() => chatTask(it)} />
                  ))}
                </div>
              ))}
            </div>
            {sel && (
              <DetailPanel it={sel} onClose={() => setSelId(null)} onDone={() => markDone(sel)}
                           onSnooze={ch => snooze(sel, ch)} onTask={() => chatTask(sel)}
                           onItemUpdated={fresh => { setSelOverride(fresh); qc.invalidateQueries({ queryKey: ['actions', 'items'] }); }}
                           aiMissing={aiMissing} setAiMissing={setAiMissing} />
            )}
          </div>
        </>
      )}

      <MailSortModal open={sortView !== null} view={sortView || 'preview'} onView={setSortView}
                     onClose={() => setSortView(null)} onMoved={refreshAll}
                     onRules={() => { setSortView(null); setDrawer(true); }} />
      <SettingsDrawer open={drawer} onClose={() => setDrawer(false)} status={st} onSaved={refreshAll} />
    </div>
  );
}
