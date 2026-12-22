import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { toast } from 'sonner';
import { actionsApi, type ActionItem, type ActionAiSuggested } from '../api/actions';
import { Icon } from '../icons';
import { backdrop } from '../a11y';
import { SrcIcon, Avatar, PriorityDot, SnoozeMenu, type SnoozeChoice } from './Actions.Item';
import {
  srcMeta, fmtDuration, waitSeconds, whenLabel, isMention, normChanges, versionLabel,
  OP_LABEL, statusTone, copyToClipboard, normDiffLines, statsLabel,
} from './Actions.helpers';

type Props = Readonly<{
  it: ActionItem;
  onClose: () => void;
  onDone: () => void;
  onSnooze: (c: SnoozeChoice) => void;
  onTask: () => void;
  onItemUpdated: (it: ActionItem) => void;
  /** a 404 from /enrich or /draft: hide what needs that endpoint */
  aiMissing: boolean;
  setAiMissing: (v: boolean) => void;
}>;

/** The server has no such endpoint. */
const is404 = (e: unknown) => {
  const m = String((e as Error)?.message || '');
  return /^404\b/.test(m) && !m.includes('no such item');      // that item is gone, the endpoint is not
};

export function DetailPanel({ it, onClose, onDone, onSnooze, onTask, onItemUpdated, aiMissing, setAiMissing }: Props) {
  const d = it.detail || {};
  const ai = it.ai || null;
  const meta = srcMeta(it.source);
  const wait = waitSeconds(it);
  const changes = normChanges(d);
  const ver = versionLabel(d);
  const difflines = normDiffLines(d);
  const stats = statsLabel(d);
  const thread = Array.isArray(d.thread) ? d.thread : [];
  const related = Array.isArray(d.related) ? d.related : [];
  const replyable = !!(it.source === 'email' || it.needs_reply || ai?.reply_expected || it.kind === 'mention'
    || it.kind === 'comment' || it.kind === 'page_comment' || it.kind === 'needs_reply');

  const [draft, setDraft] = useState<string>(ai?.draft_reply || '');
  const [instr, setInstr] = useState('');
  const [drafting, setDrafting] = useState<string | null>(null);
  const [enriching, setEnriching] = useState(false);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [sending, setSending] = useState(false);
  const [saving, setSaving] = useState(false);
  // Email reply-all: the sender is To, everyone else on the message is Cc.
  const [rcpt, setRcpt] = useState<{ to: string[]; cc: string[] } | null>(null);
  const [ccOn, setCcOn] = useState<string[]>([]);
  const [replyAll, setReplyAll] = useState(true);
  const replyRef = useRef<HTMLTextAreaElement>(null);
  const bodyRef = useRef<HTMLDivElement>(null);

  // New item → reset the reply box to its AI draft.
  useEffect(() => {
    setDraft(it.ai?.draft_reply || '');
    setInstr('');
    bodyRef.current?.scrollTo({ top: 0 });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [it.id]);
  useEffect(() => {
    setRcpt(null); setCcOn([]); setReplyAll(true);
    if (it.source !== 'email' || !replyable) return;
    let live = true;
    actionsApi.recipients(it.id)
      .then(r => { if (live) { setRcpt(r); setCcOn(r.cc); } })
      .catch(() => { /* older server: plain reply to the sender */ });
    return () => { live = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [it.id]);
  const ccSend = rcpt ? (replyAll ? ccOn : []) : undefined;
  // Draft arrives later (enrich finished) and the user has not typed yet.
  useEffect(() => {
    if (it.ai?.draft_reply) setDraft(cur => cur || it.ai?.draft_reply || '');
  }, [it.ai?.draft_reply]);

  const focusReply = () => {
    replyRef.current?.scrollIntoView({ behavior: 'smooth', block: 'center' });
    setTimeout(() => replyRef.current?.focus(), 250);
  };

  async function enrich() {
    setEnriching(true);
    try {
      const fresh = await actionsApi.enrich(it.id, true);
      onItemUpdated(fresh);
      if (fresh.ai?.draft_reply && !draft) setDraft(fresh.ai.draft_reply);
      toast.success('AI view refreshed');
    } catch (e) {
      if (is404(e)) { setAiMissing(true); toast.info('AI enrichment is not available on this server yet'); }
      else toast.error(`Refresh AI failed: ${(e as Error).message}`);
    } finally { setEnriching(false); }
  }

  async function redraft(tone: 'default' | 'shorter' | 'formal', instructions?: string) {
    setDrafting(instructions ? 'instr' : tone);
    try {
      const r = await actionsApi.draft(it.id, tone, instructions);
      if (r?.draft) setDraft(r.draft);
      if (instructions) setInstr('');
    } catch (e) {
      if (is404(e)) { setAiMissing(true); toast.info('AI drafting is not available on this server yet'); }
      else toast.error(`Draft failed: ${(e as Error).message}`);
    } finally { setDrafting(null); }
  }

  async function send() {
    setSending(true);
    try {
      const r = await actionsApi.reply(it.id, draft.trim(), ccSend ? { cc: ccSend } : {});
      if (!r.ok) { toast.error(`Not sent: ${r.error || 'unknown error'}`, { description: r.hint, duration: 15000 }); return; }
      setConfirmOpen(false);
      toast.success(
        <span>{it.source === 'email' ? `Email sent to ${[...(r.to || []), ...(r.cc || [])].join(', ')}.${r.saved_to ? ` Copy in ${r.saved_to}.` : ''}` : `Reply posted to ${meta.label}.`}{' '}
          {r.url && <a href={r.url} target="_blank" rel="noreferrer">Open it</a>}</span>,
      );
      if (r.not_saved) toast.info(r.not_saved, { duration: 15000 });
      setDraft('');
      onDone();
    } catch (e) {
      toast.error(`Send failed: ${(e as Error).message}`);
    } finally { setSending(false); }
  }

  async function saveDraft() {
    setSaving(true);
    try {
      const r = await actionsApi.saveDraft(it.id, draft.trim(), ccSend);
      if (r.ok) toast.success(`Saved in ${r.saved_to}. Nothing was sent.`);
      else toast.error(r.error || 'Draft not saved', { description: r.hint, duration: 15000 });
    } catch (e) { toast.error(`Draft not saved: ${(e as Error).message}`); } finally { setSaving(false); }
  }

  function runSuggested(s: ActionAiSuggested) {
    switch ((s.kind || '').toLowerCase()) {
      case 'reply': return focusReply();
      case 'open': if (it.url) window.open(it.url, '_blank', 'noopener'); return;
      case 'done': return onDone();
      case 'snooze': return onSnooze('tomorrow');
      case 'create_task': return onTask();
      case 'approve': case 'assign':
        if (replyable) { setDraft(d0 => d0 || `${s.label}.`); return focusReply(); }
        if (it.url) window.open(it.url, '_blank', 'noopener');
        return;
      default: if (it.url) window.open(it.url, '_blank', 'noopener');
    }
  }

  const where = d.where || it.container || '';
  const showDecision = !!ai && !aiMissing;
  const who = it.author?.name ? ` to ${it.author.name}` : '';
  const sendTarget = it.source === 'email' ? `Email reply${who} (same thread)`
    : it.source === 'jira' ? `Jira comment on ${d.issue_key || it.title}`
    : `Confluence comment reply${who} · ${where || it.title}`;

  return (
    <aside className="act-detail" aria-label="Item detail">
      <div className="act-d-head">
        <SrcIcon source={it.source} />
        <div style={{ flex: 1, minWidth: 0 }}>
          <h2>{it.title}</h2>
          {where && <div className="xs muted" style={{ marginTop: 3 }}>{where}</div>}
          <div className="row tight" style={{ marginTop: 6 }}>
            {wait !== null && <span className="chip act-chip err">waiting {fmtDuration(wait)}</span>}
            {isMention(it) && <span className="chip act-chip warn">@you</span>}
            {d.priority && <span className="chip act-chip">{d.priority}</span>}
            {d.relation && <span className="chip act-chip info">{d.relation}</span>}
            <span className="chip act-chip">{meta.label}</span>
          </div>
        </div>
        <button type="button" className="ghost sm" onClick={onClose} title="Close" aria-label="Close"><Icon.X size={12} /></button>
      </div>

      <div className="act-d-body" ref={bodyRef}>
        {/* ── Decision ────────────────────────────── */}
        {showDecision && (
          <div className="act-decision">
            <div className="act-dec-hd">
              <span>✦ Decision</span>
              <PriorityDot p={ai?.priority} />
              {ai?.priority && <span className="xs muted" style={{ textTransform: 'none', letterSpacing: 0, fontWeight: 500 }}>{ai.priority} priority</span>}
              <span className="act-spacer" />
              <button type="button" className="ghost sm" onClick={enrich} disabled={enriching} title="Ask AI to read it again">
                {enriching ? <span className="act-spin" /> : <Icon.Refresh size={11} />} Refresh AI
              </button>
            </div>
            {ai?.summary && <p className="act-dec-sum">{ai.summary}</p>}
            {(ai?.ask || ai?.due || ai?.why) && (
              <div className="act-expect">
                <div className="act-h4">What's expected from you</div>
                {ai?.ask && <div className="act-expect-ask">{ai.ask}</div>}
                <div className="row tight" style={{ marginTop: 4 }}>
                  {ai?.due && <span className="chip act-chip warn">due {ai.due}</span>}
                  {ai?.reply_expected && <span className="chip act-chip err">reply expected</span>}
                </div>
                {ai?.why && <div className="xs muted" style={{ marginTop: 4 }}>Why it matters: {ai.why}</div>}
              </div>
            )}
            {ai?.note && (
              <div>
                <div className="act-h4">To note</div>
                <div>{ai.note}</div>
              </div>
            )}
            {!!ai?.key_points?.length && (
              <div>
                <div className="act-h4">Key points</div>
                <ul className="act-points">{ai.key_points.map((p, i) => <li key={i}>{p}</li>)}</ul>
              </div>
            )}
            {ai?.decision_needed && (
              <div>
                <div className="act-h4">Decision needed</div>
                <div className="act-expect-ask">{ai.decision_needed}</div>
                {!!ai.options?.length && (
                  <div className="act-options">
                    {ai.options.map((o, i) => (
                      <button type="button" key={i} className="ghost act-option" title="Use this in the reply draft"
                              onClick={() => {
                                setDraft(cur => {
                                  const line = o.detail ? `${o.label}: ${o.detail}` : o.label;
                                  return cur ? `${line}\n\n${cur}` : line;
                                });
                                focusReply();
                              }}>
                        <b>{o.label}</b>{o.detail && <span className="xs muted">{o.detail}</span>}
                      </button>
                    ))}
                  </div>
                )}
              </div>
            )}
            {!!ai?.suggested_actions?.length && (
              <div className="row tight">
                {ai.suggested_actions.map((s, i) => (
                  <button type="button" key={i} className={i === 0 ? 'sm' : 'ghost sm'} onClick={() => runSuggested(s)}>{s.label}</button>
                ))}
              </div>
            )}
            {!!ai?.context?.length && (
              <div>
                <div className="act-h4">Context</div>
                {ai.context.map((c, i) => (
                  <div className="act-rel" key={i}>
                    {c.source && <SrcIcon source={c.source} small />}
                    {c.url
                      ? <a href={c.url} target="_blank" rel="noreferrer" style={{ flex: 1 }}>{c.title || c.url}</a>
                      : <span style={{ flex: 1 }}>{c.title}</span>}
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
        {!showDecision && !aiMissing && (
          <div className="row tight">
            <button type="button" className="ghost sm" onClick={enrich} disabled={enriching}>
              {enriching ? <><span className="act-spin" /> Reading with AI…</> : <>✦ Explain with AI</>}
            </button>
            {enriching && <span className="xs muted">can take 10-30 s</span>}
          </div>
        )}

        {/* Jira status change */}
        {(d.status_from || d.status_to) && (
          <div>
            <div className="act-h4">Status</div>
            <div className="row tight">
              <span className="chip act-chip">{d.status_from || '?'}</span>→
              <span className={`chip act-chip ${statusTone(d.status_to)}`}>{d.status_to || '?'}</span>
            </div>
          </div>
        )}

        {/* Inline comment: the page text it is on */}
        {d.highlight && (
          <div>
            <div className="act-h4">On the text</div>
            <blockquote className="act-quote">{d.highlight}</blockquote>
          </div>
        )}

        {/* Thread */}
        {thread.length > 0 ? (
          <div>
            <div className="act-h4">Thread</div>
            <div className="act-thread">
              {thread.map((m, i) => {
                const who = m.who || m.author || '?';
                return (
                  <div key={i} className={`act-msg${m.target ? ' target' : ''}${m.mine ? ' mine' : ''}${m.ctx ? ' ctx' : ''}`}>
                    <div className="act-who">
                      <Avatar name={who} /><b>{m.mine ? `${who} (you)` : who}</b><span>{whenLabel(m.at)}</span>
                      {m.target && <span className="chip act-chip warn" style={{ marginLeft: 'auto' }}>asks you</span>}
                    </div>
                    <div className="act-msg-text">{m.text}</div>
                  </div>
                );
              })}
            </div>
          </div>
        ) : it.snippet ? (
          <div>
            <div className="act-h4">{it.source === 'email' ? 'Message' : 'Excerpt'}</div>
            <div className="act-msg"><div className="act-who">
              {it.author?.name && <><Avatar name={it.author.name} /><b>{it.author.name}</b></>}
              <span>{whenLabel(it.occurred_at)}</span></div>
              <div className="act-msg-text">{it.snippet}</div></div>
          </div>
        ) : null}

        {/* Legacy one-line summary when the full AI block is absent */}
        {!showDecision && it.ai_summary && (
          <div className="act-aibox"><div className="hd">✦ AI summary</div>{it.ai_summary}</div>
        )}

        {/* What changed */}
        {(changes.length > 0 || d.diff_url || stats) && (
          <div>
            <div className="act-h4 act-h4-row">
              <span>What changed{ver ? ` · ${ver}` : ''}</span>
              <span className="act-spacer" />
              {d.diff_url && <a href={d.diff_url} target="_blank" rel="noreferrer">Full diff{ver ? ` ${ver}` : ''} →</a>}
            </div>
            {changes.length > 0 && (
              <ul className="act-chg">
                {changes.map((c, i) => (
                  <li key={i}><span className={`act-tg ${c.op}`}>{OP_LABEL[c.op]}</span>{c.text}</li>
                ))}
              </ul>
            )}
            {stats && (
              <div className="act-diff" style={{ marginTop: 6 }}>
                {[...stats.add, ...stats.del, ...stats.other].join(', ')}
              </div>
            )}
          </div>
        )}
        {difflines.length > 0 && (
          <div>
            <div className="act-h4">Diff excerpt</div>
            <div className="act-difflines">
              {difflines.map((l, i) => <span key={i} className={l.op}>{l.op === 'a' ? '+ ' : l.op === 'd' ? '− ' : '  '}{l.text}</span>)}
            </div>
          </div>
        )}

        {/* Reply */}
        {replyable && (
          <div>
            <div className="act-h4 act-h4-row">
              <span>{it.source === 'email' && draft ? 'Draft reply' : 'Reply'}</span>
              <span className="act-spacer" />
              {!aiMissing && (
                <span className="row tight" style={{ textTransform: 'none', letterSpacing: 0 }}>
                  <button type="button" className="ghost sm" disabled={!!drafting} onClick={() => redraft('shorter')}>
                    {drafting === 'shorter' ? <span className="act-spin" /> : null}Shorter</button>
                  <button type="button" className="ghost sm" disabled={!!drafting} onClick={() => redraft('formal')}>
                    {drafting === 'formal' ? <span className="act-spin" /> : null}More formal</button>
                  <button type="button" className="ghost sm" disabled={!!drafting} onClick={() => redraft('default')}>
                    {drafting === 'default' ? <span className="act-spin" /> : <Icon.Refresh size={11} />}{draft ? 'Redo' : 'Draft with AI'}</button>
                </span>
              )}
            </div>
            <textarea ref={replyRef} className="act-reply" value={draft} onChange={e => setDraft(e.target.value)}
                      placeholder={aiMissing ? 'Write your reply…' : 'Write your reply, or let AI draft one…'} />
            {!aiMissing && (
              <form className="act-instr" onSubmit={e => { e.preventDefault(); if (instr.trim()) redraft('default', instr.trim()); }}>
                <input value={instr} onChange={e => setInstr(e.target.value)} placeholder="Tell AI what to say (e.g. yes, cap is 3; fix diagram today)" />
                <button type="submit" className="ghost sm" disabled={!instr.trim() || !!drafting}>
                  {drafting === 'instr' ? <span className="act-spin" /> : '✦'} Draft</button>
              </form>
            )}
            {rcpt && (
              <div className="act-rcpt xs">
                <div><span className="muted">To:</span> {rcpt.to.join(', ') || '—'}</div>
                {rcpt.cc.length > 0 && (
                  <div className="row tight" style={{ flexWrap: 'wrap', alignItems: 'center' }}>
                    <label className="row tight" style={{ alignItems: 'center', whiteSpace: 'nowrap', gap: 4 }}>
                      <input type="checkbox" style={{ width: 'auto', margin: 0 }} checked={replyAll} onChange={e => setReplyAll(e.target.checked)} />
                      Reply all · Cc:
                    </label>
                    {rcpt.cc.map(a => {
                      const on = ccOn.includes(a);
                      return (
                        <button type="button" key={a} disabled={!replyAll}
                                className={`chip act-chip${on && replyAll ? '' : ' off'}`}
                                title={on ? 'Click to leave out' : 'Click to copy again'}
                                onClick={() => setCcOn(cur => (on ? cur.filter(x => x !== a) : [...cur, a]))}>
                          {a} {on ? '×' : '+'}
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>
            )}
            <div className="xs muted" style={{ margin: '4px 0 8px' }}>Nothing is sent until you confirm.</div>
            <div className="row tight">
              <button type="button" disabled={!draft.trim()} onClick={() => setConfirmOpen(true)}>
                <Icon.Send size={12} /> {it.source === 'email' ? 'Send email' : `Send to ${meta.label}`}
              </button>
              {it.source === 'email' && (
                <button type="button" className="ghost" disabled={!draft.trim() || saving} onClick={saveDraft}
                        title="Save this reply in the Drafts folder of your mailbox">
                  {saving ? <span className="act-spin" /> : null}Save to Drafts
                </button>
              )}
              <button type="button" className="ghost" disabled={!draft.trim()}
                      onClick={async () => { toast[(await copyToClipboard(draft)) ? 'success' : 'error']('Copied reply'); }}>
                Copy
              </button>
              {it.url && <a className="act-btnlink lg" href={it.url} target="_blank" rel="noreferrer">{meta.open} <Icon.External size={12} /></a>}
            </div>
          </div>
        )}
        {!replyable && it.url && (
          <div className="row tight">
            <a className="act-btnlink lg primary" href={it.url} target="_blank" rel="noreferrer">{meta.open} <Icon.External size={12} /></a>
            <button type="button" className="ghost" onClick={onTask}>↪ Make a chat task</button>
          </div>
        )}

        <div className="row tight act-d-foot">
          {it.state !== 'done' && <button type="button" className="ghost sm" onClick={onDone}><Icon.Check size={12} /> Mark done</button>}
          {it.state !== 'done' && <SnoozeMenu onPick={onSnooze} label="Snooze ▾" />}
          <button type="button" className="ghost sm" onClick={onTask}>↪ Make a chat task</button>
        </div>

        {related.length > 0 && (
          <div>
            <div className="act-h4">Related</div>
            {related.map((r, i) => (
              <div className="act-rel" key={i}>
                {r.source && <SrcIcon source={r.source} small />}
                {r.key && <span className="k">{r.key}</span>}
                {r.url ? <a href={r.url} target="_blank" rel="noreferrer" style={{ flex: 1 }}>{r.title}</a>
                       : <span style={{ flex: 1 }}>{r.title}</span>}
                {r.state && <span className="xs muted">{r.state}</span>}
              </div>
            ))}
          </div>
        )}
      </div>

      {confirmOpen && createPortal(
        <div className="act-scrim center" {...backdrop(() => !sending && setConfirmOpen(false))}>
          <div className="act-confirm" role="dialog" aria-modal="true" aria-label="Confirm send">
            <h3>Send this reply?</h3>
            <div className="xs muted">To: <b style={{ color: 'var(--fg-0)' }}>{rcpt?.to.length ? `${rcpt.to.join(', ')} (same thread)` : sendTarget}</b></div>
            {ccSend && ccSend.length > 0 && (
              <div className="xs muted">Cc: <b style={{ color: 'var(--fg-0)' }}>{ccSend.join(', ')}</b></div>
            )}
            {it.url && <div className="xs muted" style={{ wordBreak: 'break-all' }}>{it.url}</div>}
            <pre className="act-confirm-text">{draft.trim()}</pre>
            <div className="row tight" style={{ justifyContent: 'flex-end' }}>
              <button type="button" className="ghost" disabled={sending} onClick={() => setConfirmOpen(false)}>Cancel</button>
              <button type="button" disabled={sending} onClick={send}>
                {sending ? <span className="act-spin" /> : <Icon.Send size={12} />} Send now
              </button>
            </div>
          </div>
        </div>,
        document.body,
      )}
    </aside>
  );
}
