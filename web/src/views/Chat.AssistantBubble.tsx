import { EvidenceCard } from './Chat.TaskEvidence';
import { useState } from 'react';
import { toast } from 'sonner';
import { MdLite, copyText as mdCopyText } from '../mdlite';
import { AgentStep, SubtaskItem, CapturedItem } from './Chat.types';
import { fmtElapsed } from './Chat.helpers';
import { SubtaskList } from './Chat.SubtaskList';
import { CapturedPill } from './Chat.CapturedPill';
import { AgentStepRow } from './Chat.AgentSteps';
import { Screenshots, captureIds } from './Chat.Screenshots';
import { similarText } from './Chat.reduce';

// ── AssistantBubble — renders steps + final text ──────────────────────────────

// A stable per-step key: prefer the tool's call_id, else derive from the step's
// discriminating content. Steps are append-only within a turn, so these
// composites are unique in practice — and unlike the array index they survive a
// step flipping pending→done or the list being filtered (S6479).
function stepKey(s: AgentStep): string {
  switch (s.kind) {
    case 'tool': {
      const detail = s.call_id ?? `${s.name}:${JSON.stringify(s.args)}`;
      return `tool:${detail}`;
    }
    case 'thought': return `thought:${s.role ?? ''}:${s.text}`;
    case 'error': return `error:${s.text}`;
    case 'message': return `message:${s.role ?? ''}:${s.text}`;
    case 'changes': return `changes:${s.files.map(f => f.path).join(',')}`;
  }
}

// Content keys, made unique: the same "Let me check the file." can precede
// two tool calls, and React needs one key per row.
function uniqueKeys(steps: AgentStep[]): string[] {
  const seen = new Map<string, number>();
  return steps.map(s => {
    const base = stepKey(s);
    const n = seen.get(base) ?? 0;
    seen.set(base, n + 1);
    return n ? `${base}#${n}` : base;
  });
}

type ReplyStep = Extract<AgentStep, { kind: 'message' }>;
function isReply(s: AgentStep): s is ReplyStep {
  return s.kind === 'message' && s.role === 'reply';
}

type SteerStep = Extract<AgentStep, { kind: 'thought' }>;
function isSteer(s: AgentStep): s is SteerStep {
  return s.kind === 'thought' && s.role === 'steer';
}

// A question the agent asked mid-run: the run waits a while for an answer,
// then decides itself and goes on. It sits in the timeline where it was asked,
// so the steps after it show below it, not above a "final" answer.
// Not a type guard: it shares ReplyStep with isReply, and a guard would
// narrow the reply branch after it to `never`.
function isQuestion(s: AgentStep): boolean {
  return s.kind === 'message' && s.role === 'question';
}

// Shown whether the steps are open or not: the user's own mid-run messages,
// the answers to them, and the agent's own questions.
const keepsShown = (s: AgentStep) => isReply(s) || isSteer(s) || isQuestion(s);

// A message the user sent while the run worked: on the right, as theirs,
// where it landed in the run — not a row in the steps that folds away.
const ROUTED_NOTE: Record<string, string> = {
  task: ' · runs as a side task', status: ' · answered below',
};

function SteerBubble({ step }: Readonly<{ step: SteerStep }>) {
  let note = step.sent ? ' · the agent reads it at its next step' : ' · read by the agent';
  if (step.routed) note = ROUTED_NOTE[step.routed] ?? '';
  return (
    <div className="steer-row">
      <div className="steer-bubble">
        <div className="xs muted" style={{ marginBottom: 2 }}>
          You · sent while it worked{note}
        </div>
        <span style={{ whiteSpace: 'pre-wrap' }}>{step.text}</span>
      </div>
    </div>
  );
}

function ReplyCard({ step, quoted }: Readonly<{ step: ReplyStep; quoted?: boolean }>) {
  return (
    <div style={{ margin: '2px 2px', padding: '8px 12px', borderLeft: '3px solid var(--accent, #2563eb)',
                  background: 'var(--bg-1)', borderRadius: 6 }}>
      {step.to && !quoted && <div className="xs muted" style={{ marginBottom: 4 }}>You said: {step.to}</div>}
      <MdLite text={step.text} />
    </div>
  );
}

function QuestionCard({ step }: Readonly<{ step: ReplyStep }>) {
  return (
    <div style={{ margin: '2px 2px', padding: '8px 12px', borderLeft: '3px solid var(--warn, #d97706)',
                  background: 'var(--bg-1)', borderRadius: 6 }}>
      <div className="xs muted" style={{ marginBottom: 4 }}>
        Agent asked you · it waits a little for your answer, then picks itself and goes on
      </div>
      <MdLite text={step.text} />
    </div>
  );
}

// `prev`: the row before. A reply right under the bubble of the message it
// answers does not quote that message again.
function TimelineRow({ step, prev }: Readonly<{ step: AgentStep; prev?: AgentStep }>) {
  if (isSteer(step)) return <SteerBubble step={step} />;
  if (isQuestion(step)) return <QuestionCard step={step as ReplyStep} />;
  if (isReply(step)) {
    return <ReplyCard step={step} quoted={!!prev && isSteer(prev) && !!step.to && similarText(prev.text, step.to)} />;
  }
  return <AgentStepRow step={step} />;
}

function fmtQuiet(seconds: number): string {
  return seconds < 90 ? `${seconds}s` : `${Math.floor(seconds / 60)}m`;
}

export function AssistantBubble({
  text,
  draft,
  steps,
  streaming,
  elapsedSec,
  quiet,
  status,
  subtasks,
  evidenceItems,
  captured,
  onRegenerate,
  stopped,
  onRerunFresh,
  mode,
  stopNote,
  usage,
  stageNames,
}: Readonly<{
  text: string;
  /** muted tail of what the model is writing that is not the answer yet */
  draft?: string;
  steps: AgentStep[];
  streaming: boolean;
  elapsedSec?: number;
  /** the run has been silent this long, doing `phase` (from the heartbeat) */
  quiet?: { seconds: number; phase: string; lost?: boolean };
  /** the reply to a status question asked while the run goes on */
  status?: { question: string; text: string };
  subtasks?: SubtaskItem[];
  /** the turn's tasks; those that closed with evidence show it under the answer */
  evidenceItems?: SubtaskItem[];
  captured?: CapturedItem[];
  onRegenerate?: () => void;
  /** the turn ended on a stop — offer Resume instead of Regenerate */
  stopped?: boolean;
  /** discard the partial work and run the request again from nothing */
  onRerunFresh?: () => void;
  /** the mode the turn ran in */
  mode?: 'simple' | 'plan' | 'team';
  /** why the turn stopped, in words (see turnInfo.stopReason) */
  stopNote?: string;
  /** the turn's request / token line (see turnInfo.usageLine) */
  usage?: string;
  /** the team agents that worked, in order (see turnInfo.stages) */
  stageNames?: string[];
}>) {
  // Agent steps collapse by default once the turn is done (keeps the chat
  // clean — the plan/subtasks + final answer are what matter); auto-expanded
  // while streaming so the live flow is visible.
  const [showSteps, setShowSteps] = useState(streaming);
  // The Changes diff is the DELIVERABLE — pull it OUT of the collapsible steps so
  // it's always visible (thoughts/tools stay collapsed once the turn is done).
  const changeSteps = steps.filter(s => s.kind === 'changes');
  // A model thought that IS the answer below (a draft a gate set aside and the
  // model then resent) would show the reply twice.
  // The reply to a message the user sent while the run was going is an answer,
  // not a step: inside the steps list it folded away when the turn ended. It
  // keeps its place in the timeline though — collected under the steps, three
  // replies piled up at the bottom while the work they interrupted ran on above.
  const timeline = steps.filter(s => s.kind !== 'changes'
    && !(s.kind === 'thought' && !s.role && text && similarText(s.text, text))
    // The request / token line is in the footer.
    && !(usage && s.kind === 'thought' && /^\s*⚡\s*\d+ LLM request/.test(s.text)));
  // The agent at work now: the role of the newest step that is a stage.
  const activeStage = streaming && stageNames && stageNames.length
    ? [...steps].reverse().map(s => String((s as { role?: string }).role ?? '').trim().toLowerCase())
        .find(r => !!r && stageNames.includes(r))
    : undefined;
  const stepCount = timeline.filter(s => !keepsShown(s)).length;
  const shown = showSteps ? timeline : timeline.filter(keepsShown);
  const keys = uniqueKeys(shown);
  return (
    <div>
      {captured?.map(c => <CapturedPill key={c.id} item={c} />)}
      {stageNames && stageNames.length > 0 && (
        <div className="xs" title="The team agents that worked on this, in order"
             style={{ display: 'flex', flexWrap: 'wrap', gap: 4, alignItems: 'center',
                      margin: '0 2px 6px', color: 'var(--fg-3)' }}>
          {stageNames.map((r, i) => {
            const live = r === activeStage;
            return (
              <span key={r} style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                {i > 0 && <span aria-hidden>→</span>}
                <span style={{ color: live ? 'var(--accent, #2563eb)' : 'var(--fg-2, var(--fg-1))',
                               fontWeight: live ? 600 : 400 }}>
                  {live ? '● ' : '✓ '}{r}{live ? ' (working)' : ''}
                </span>
              </span>
            );
          })}
        </div>
      )}
      {subtasks && subtasks.length > 0 && <SubtaskList items={subtasks} />}
      {stepCount > 0 && (
        <button type="button"
          onClick={() => setShowSteps(v => !v)}
          style={{
            background: 'transparent', border: '1px solid var(--border-1)',
            borderRadius: 4, padding: '2px 8px', fontSize: 'var(--fs-xs)',
            color: 'var(--fg-3)', cursor: 'pointer', marginBottom: shown.length > 0 ? 6 : (text ? 8 : 0),
          }}
        >
          {showSteps ? '▾' : '▸'} {stepCount} agent step{stepCount === 1 ? '' : 's'}
        </button>
      )}
      {shown.length > 0 && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 4, marginBottom: text ? 8 : 0 }}>
          {shown.map((s, i) => <TimelineRow key={keys[i]} step={s} prev={i > 0 ? shown[i - 1] : undefined} />)}
        </div>
      )}
      {text && (
        <div className="bubble-body">
          <MdLite text={text} />
        </div>
      )}
      {/* Evidence for every task this turn finished — shown, not asked for. */}
      {!streaming && evidenceItems && evidenceItems.some(s => s.evidence) && <EvidenceCard items={evidenceItems} />}
      {/* Screenshots the tools took — shown, not folded into the steps. */}
      <Screenshots ids={captureIds(steps)} />
      {/* Changes diff — always visible (the deliverable), below the answer. */}
      {changeSteps.length > 0 && (
        <div style={{ marginTop: text ? 8 : 0, display: 'flex', flexDirection: 'column', gap: 8 }}>
          {changeSteps.map((s) => <AgentStepRow key={`chg-${stepKey(s)}`} step={s} />)}
        </div>
      )}
      {status && (
        <div style={{ margin: '6px 2px', padding: '8px 12px', borderLeft: '3px solid var(--accent, #2563eb)',
                      background: 'var(--bg-1)', borderRadius: 6 }}>
          <div className="xs muted" style={{ marginBottom: 4 }}>You asked: {status.question}</div>
          <MdLite text={status.text} />
        </div>
      )}
      {streaming && quiet && (
        <div className="xs" title="The run has not produced anything for this long"
             style={{ margin: '2px 2px 4px', color: quiet.lost || quiet.seconds >= 60 ? 'var(--warn)' : 'var(--fg-3)' }}>
          {quiet.lost
            ? `No signal from the server for ${fmtQuiet(quiet.seconds)} — checking whether the run is still alive…`
            : `⏳ ${quiet.phase || 'Working'} · no output for ${fmtQuiet(quiet.seconds)}`}
        </div>
      )}
      {streaming && !text && draft && (
        <div className="xs muted" title="What the model is writing right now"
             style={{ fontFamily: 'var(--font-mono)', whiteSpace: 'pre-wrap', wordBreak: 'break-word',
                      opacity: 0.75, maxHeight: '4.5em', overflow: 'hidden', margin: '2px 2px 4px' }}>
          {draft.replace(/\s+/g, ' ').trim()}
        </div>
      )}
      {streaming && !text && steps.length === 0 && (
        <div className="bubble-body" style={{ padding: 0, background: 'transparent', border: 0 }}>
          <div className="typing"><span /><span /><span /></div>
        </div>
      )}
      {streaming && (steps.length > 0 || text) && (
        <div style={{ marginTop: 4, padding: '0 2px' }}>
          <div className="typing" style={{ padding: '4px 0' }}><span /><span /><span /></div>
        </div>
      )}
      {!streaming && stopNote && (
        <div className="xs" style={{ margin: '6px 2px 0', color: 'var(--warn)' }}>{stopNote}</div>
      )}
      {(elapsedSec !== undefined || (!streaming && (text || onRegenerate))) && (
      <div style={{
        marginTop: 6, fontSize: 'var(--fs-xs)', color: 'var(--fg-3)',
        display: 'flex', alignItems: 'center', gap: 8,
        fontVariantNumeric: 'tabular-nums',
      }}>
        {!streaming && (mode === 'team' || mode === 'plan') && (
          <span className="muted xs" title="The mode this turn ran in"
                style={{ border: '1px solid var(--border-1)', borderRadius: 4, padding: '0 5px' }}>
            {mode === 'team' ? 'Team' : 'Plan'}
          </span>
        )}
        {elapsedSec !== undefined && (streaming
          ? <span>⏱ {fmtElapsed(elapsedSec)}</span>
          : <span className="muted xs">· {fmtElapsed(elapsedSec)}</span>)}
        {!streaming && usage && (
          <span className="muted xs" title="What this turn asked of the model">· {usage}</span>
        )}
        {/* M2: copy the assistant's answer */}
        {!streaming && text && (
          <button type="button" className="ghost xs" title="Copy the full answer"
                  style={{ padding: '0 4px', cursor: 'pointer' }}
                  onClick={() => mdCopyText(text).then(
                    () => toast.success('Copied'), () => toast.error('Copy failed'))}>
            ⧉ Copy
          </button>
        )}
        {!streaming && onRegenerate && (
          // A turn that was STOPPED (runaway cap, deadline, Stop button) is not
          // re-run, it is CONTINUED: the server carries over what already
          // landed and asks only for the remainder. Say which one this is, or
          // the user cannot tell the retry from a repeat.
          <button type="button" className="ghost xs"
                  title={stopped
                    ? 'Continue the stopped run — keeps the work that already landed and finishes what is pending'
                    : 'Re-run the previous request'}
                  style={{ padding: '0 4px', cursor: 'pointer' }}
                  onClick={onRegenerate}>
            {stopped ? '▸ Resume' : '↻ Regenerate'}
          </button>
        )}
        {!streaming && onRerunFresh && (
          <button type="button" className="ghost xs"
                  title="Ignore what the stopped run produced and start this request over"
                  style={{ padding: '0 4px', cursor: 'pointer' }}
                  onClick={onRerunFresh}>
            ↻ Start over
          </button>
        )}
      </div>
      )}
    </div>
  );
}
