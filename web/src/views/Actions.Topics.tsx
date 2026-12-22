// Actions → Email → "By topic": recent mail grouped by the AI model, with a
// summary per topic. Made in the background; kept until the mail changes.
import { useEffect, useRef } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { toast } from 'sonner';
import { actionsApi, type MailTopicWindow } from '../api/actions';
import { Icon } from '../icons';
import { ago, whenLabel } from './Actions.helpers';

type Props = Readonly<{ window: MailTopicWindow; selId: string | null; onOpen: (itemId: string) => void }>;

export function MailTopicsView({ window: win, selId, onOpen }: Props) {
  const qc = useQueryClient();
  const key = ['actions', 'mail-topics', win];
  const tq = useQuery({
    queryKey: key, queryFn: () => actionsApi.mailTopics(win),
    refetchInterval: x => (x.state.data?.running ? 3_000 : 60_000),
  });
  const d = tq.data;

  async function start() {
    try {
      await actionsApi.mailTopicsStart(win);
      qc.invalidateQueries({ queryKey: key });
    } catch (e) { toast.error(`Could not group the mail: ${(e as Error).message}`); }
  }

  // Opening the view with nothing up to date starts it once per window.
  const asked = useRef('');
  useEffect(() => {
    if (!d || d.running || !d.stale || !d.model || !d.mails || asked.current === win) return;
    asked.current = win;
    start();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [d, win]);

  if (tq.isError) return <div className="act-section"><div className="act-emptytxt" style={{ color: 'var(--err)' }}>Could not load topics: {(tq.error as Error).message}</div></div>;
  if (!d) return <div className="act-section"><div className="skeleton" style={{ height: 160, margin: 12 }} /></div>;

  return (
    <>
      <div className="row tight act-tp-bar">
        <span className="xs muted">
          {d.running ? <><span className="act-spin" /> Grouping {d.mails} email threads by topic. This can take a few minutes on a local model.</>
            : !d.model ? 'No AI model configured (Settings → Models).'
            : !d.mails ? 'No mail in this period. Scan now to read new mail.'
            : d.at ? `Updated ${ago(d.at)}${d.stale ? ' · new mail since' : ''}` : 'Not grouped yet.'}
        </span>
        <span className="act-spacer" />
        <button type="button" className="ghost sm" onClick={start} disabled={d.running || !d.model || !d.mails}>
          <Icon.Refresh size={11} /> Refresh topics
        </button>
      </div>
      {d.error && !d.running && <div className="act-ms-err">Some mail could not be grouped: {d.error}</div>}
      {d.topics.map(t => (
        <div className="act-section" key={t.topic}>
          <div className="act-sec-head">
            <h3>{t.topic}</h3>
            <span className="act-count">{t.mails.length}</span>
          </div>
          <div className="act-tp">
            {t.summary && <div><span className="act-tp-ai">✦ AI</span> {t.summary}</div>}
            {t.action && <div><b>To do:</b> {t.action}</div>}
            {t.note && <div><b>To note:</b> {t.note}</div>}
            <ul>
              {t.mails.map((m, i) => (
                <li key={i}>
                  {m.item_id
                    ? <button type="button" className={`act-linkbtn${selId === m.item_id ? ' on' : ''}`} onClick={() => onOpen(m.item_id!)}>{m.subject}</button>
                    : <span>{m.subject}</span>}
                  <span className="muted"> · {m.from} · {whenLabel(m.at)}{m.count > 1 ? ` · ${m.count} messages` : ''}</span>
                  {m.waiting && <span className="chip act-chip err">needs reply</span>}
                  {m.tagged && <span className="chip act-chip warn">tagged you</span>}
                </li>
              ))}
            </ul>
          </div>
        </div>
      ))}
    </>
  );
}
