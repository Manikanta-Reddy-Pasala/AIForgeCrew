import { useEffect, useRef, useState } from 'react';
import type { ActionItem } from '../api/actions';
import { Icon } from '../icons';
import {
  srcMeta, avatarColor, initialsOf, fmtDuration, waitSeconds, whenLabel,
  kindChip, isMention, statusTone, normChanges, versionLabel, statsLabel,
} from './Actions.helpers';

export function SrcIcon({ source, small }: Readonly<{ source: string; small?: boolean }>) {
  const m = srcMeta(source);
  return <span className={`act-srcicon ${m.cls}${small ? ' sm' : ''}`} title={m.label}>{m.letter}</span>;
}

export function Avatar({ name, initials }: Readonly<{ name?: string; initials?: string }>) {
  const n = name || '?';
  return (
    <span className="act-av" style={{ background: avatarColor(n) }} title={n}>
      {initials || initialsOf(n)}
    </span>
  );
}

export function PriorityDot({ p }: Readonly<{ p?: string | null }>) {
  if (!p) return null;
  const tone = p === 'high' ? 'high' : p === 'medium' ? 'medium' : 'low';
  return <span className={`act-prio ${tone}`} title={`AI priority: ${p}`} />;
}

export type SnoozeChoice = '1h' | 'tomorrow' | 'week';

export function SnoozeMenu({ onPick, label }: Readonly<{ onPick: (c: SnoozeChoice) => void; label?: string }>) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLSpanElement>(null);
  useEffect(() => {
    if (!open) return;
    const close = (e: MouseEvent) => { if (!ref.current?.contains(e.target as Node)) setOpen(false); };
    document.addEventListener('mousedown', close);
    return () => document.removeEventListener('mousedown', close);
  }, [open]);
  const pick = (c: SnoozeChoice) => (e: React.MouseEvent) => { e.stopPropagation(); setOpen(false); onPick(c); };
  return (
    <span className="act-menu-wrap" ref={ref}>
      <button type="button" className="ghost sm" title="Snooze"
              onClick={e => { e.stopPropagation(); setOpen(o => !o); }}>
        <Icon.Clock size={12} />{label ? ` ${label}` : ''}
      </button>
      {open && (
        <div className="act-menu" role="menu">
          <button type="button" role="menuitem" onClick={pick('1h')}>1 hour</button>
          <button type="button" role="menuitem" onClick={pick('tomorrow')}>Tomorrow 09:00</button>
          <button type="button" role="menuitem" onClick={pick('week')}>Next week</button>
        </div>
      )}
    </span>
  );
}

type RowProps = Readonly<{
  it: ActionItem;
  selected: boolean;
  inWaitingTab: boolean;
  onSelect: () => void;
  onDone: () => void;
  onSnooze: (c: SnoozeChoice) => void;
  onTask: () => void;
}>;

export function ItemRow({ it, selected, inWaitingTab, onSelect, onDone, onSnooze, onTask }: RowProps) {
  const d = it.detail || {};
  const ai = it.ai || null;
  const wait = waitSeconds(it);
  const kc = inWaitingTab ? null : kindChip(it);
  const where = d.where || it.container || '';
  const changes = normChanges(d);
  const stats = statsLabel(d);
  const ver = versionLabel(d);
  const adds = changes.filter(c => c.op === 'add').length;
  const dels = changes.filter(c => c.op === 'del').length;
  const edits = changes.filter(c => c.op === 'edit').length;
  const done = it.state === 'done';
  const snoozed = it.state === 'snoozed';
  const flagged = it.kind === 'important' || !!d.flagged || !!d.important;

  return (
    <div
      className={`act-item${it.state === 'new' ? ' unread' : ''}${selected ? ' sel' : ''}${done || snoozed ? ' dim' : ''}`}
      onClick={onSelect}
      onKeyDown={e => { if (e.key === 'Enter') onSelect(); }}
      role="button"
      tabIndex={0}
    >
      <SrcIcon source={it.source} />
      <div className="act-item-main">
        <div className="act-ttl">
          <PriorityDot p={ai?.priority} />
          {flagged && <span className="act-flag" title="Flagged as important">⚑</span>}
          {it.title}
        </div>
        <div className="act-meta">
          {it.author?.name && <><Avatar name={it.author.name} initials={it.author.initials} /><span>{it.author.name}</span></>}
          {where && <><span>·</span><span className="act-where">{where}</span></>}
          {wait !== null && it.occurred_at ? <><span>·</span><span>{whenLabel(it.occurred_at)}</span></> : null}
          {kc && <span className={`chip act-chip ${kc.tone}`}>{kc.text}</span>}
          {isMention(it) && <span className="chip act-chip warn">tagged you</span>}
          {ai?.reply_expected && !inWaitingTab && it.kind !== 'needs_reply' && <span className="chip act-chip err">reply expected</span>}
          {ai?.due && <span className="chip act-chip warn" title="Due">due {ai.due}</span>}
          {done && <span className="chip act-chip ok">done</span>}
          {snoozed && <span className="chip act-chip">snoozed{it.snoozed_until ? ` until ${whenLabel(it.snoozed_until)}` : ''}</span>}
        </div>
        {ai?.ask && <div className="act-ask" title={ai.ask}><b>You're asked:</b> {ai.ask}</div>}
        {ai?.note && <div className="act-ask" title={ai.note}><b>To note:</b> {ai.note}</div>}
        {!ai?.ask && !ai?.note && !(it.source === 'email' && ai?.summary) && it.snippet && <div className="act-snip">{it.snippet}</div>}
        {(d.status_from || d.status_to) && (
          <div className="act-meta">
            <span className="chip act-chip">{d.status_from || '?'}</span>→
            <span className={`chip act-chip ${statusTone(d.status_to)}`}>{d.status_to || '?'}</span>
          </div>
        )}
        {(changes.length > 0 || ver || stats) && (
          <div className="act-meta">
            {stats ? (
              <span className="act-diff">
                {stats.add.length > 0 && <span className="a">{stats.add.join(', ')}</span>}
                {stats.add.length > 0 && (stats.del.length > 0 || stats.other.length > 0) && ', '}
                {stats.del.length > 0 && <span className="d">{stats.del.join(', ')}</span>}
                {stats.del.length > 0 && stats.other.length > 0 && ', '}
                {stats.other.join(', ')}
              </span>
            ) : changes.length > 0 && (
              <span className="act-diff">
                {adds > 0 && <span className="a">+{adds} added</span>}
                {edits > 0 && <span> ~{edits} edited</span>}
                {dels > 0 && <span className="d"> −{dels} removed</span>}
              </span>
            )}
            {ver && <span className="chip act-chip mono">{ver}</span>}
            {d.diff_url && <a href={d.diff_url} target="_blank" rel="noreferrer" onClick={e => e.stopPropagation()}>diff</a>}
          </div>
        )}
        {(ai?.summary || it.ai_summary) && (!ai?.ask || it.source === 'email') && (
          <div className="act-ai"><b>✦ AI</b> {ai?.summary || it.ai_summary}</div>
        )}
      </div>
      <div className="act-right">
        {wait !== null
          ? <span className={`act-wait${wait > 86400 ? ' long' : ''}`}>waiting {fmtDuration(wait)}</span>
          : <span className="xs muted">{whenLabel(it.occurred_at)}</span>}
        <div className="act-acts" onClick={e => e.stopPropagation()} onKeyDown={e => e.stopPropagation()} role="presentation">
          {!it.url && (it.needs_reply || it.source === 'email') && it.state !== 'done' && (
            <button type="button" className="sm" title="Reply" onClick={onSelect}>Reply</button>
          )}
          {it.url && (
            <a className="act-btnlink" href={it.url} target="_blank" rel="noreferrer" title="Open in new tab">
              <Icon.External size={12} />
            </a>
          )}
          {!done && <button type="button" className="ghost sm" title="Mark done" onClick={onDone}><Icon.Check size={12} /></button>}
          {!done && <SnoozeMenu onPick={onSnooze} />}
          <button type="button" className="ghost sm" title="Make a chat task" onClick={onTask}>↪ Task</button>
        </div>
      </div>
    </div>
  );
}
