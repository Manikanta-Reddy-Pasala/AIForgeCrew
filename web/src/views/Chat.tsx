import { useEffect, useRef, useState, useMemo } from 'react';
import { NavLink, useSearchParams } from 'react-router-dom';
import { toast } from 'sonner';
import { api, chatApi, chatSessionMessageURL, chatSessionAttachURL, chatSessionStop, chatSideMessage, chatSideTasks, SideTask, ChatWorktree, chatKillAll, chatMediaUpload, chatMediaList, chatMediaDescribe, chatMediaDelete, ChatMedia, chatSessionSpec, rules as fetchRules, ruleFlags, CapturedRule, GateFlags, ChatSession, ChatMsg, ChatModelEntry } from '../api';
import { Icon } from '../icons';
import { MdLite, copyText as mdCopyText } from '../mdlite';
import { ErrorBoundary } from '../ErrorBoundary';
import { AgentStep, SubtaskItem, RuleState, RuleStateCtx, LiveTurn, ChatMode, BuilderKind, PendingApproval } from './Chat.types';
import { menuBtn, menuItem, LS_SESSION_KEY, LS_MODE_KEY, BUILDER_KINDS, BUILDER_LABELS, LS_BUILDER_KEY, relTime, dateTimeLabel, toAgentStep, msgAwaiting, getDismissedPlans, addDismissedPlan, getDismissedRecipes, addDismissedRecipe, isStoppedTurn, fmtTokens, pickDockSubtasks } from './Chat.helpers';
import { pickChatModel } from '../chatModelPick';
import { SubtaskList } from './Chat.SubtaskList';
import { SideTasks } from './Chat.SideTasks';
import { RunOverview } from './Chat.RunOverview';
import { ProcessDock } from './Chat.ProcessDock';
import { evidenceItemsOf } from './Chat.TaskEvidence';
import SuggestionChip from './Chat.SuggestionChip';
import RecipeOfferCard, { type RecipeOffer } from './Chat.RecipeOfferCard';
import ScopeNetCard, { type ScopeNet } from './Chat.ScopeNetCard';
import type { Suggestion } from '../api/chat';
import type { SessionModel } from '../api/client';
import { ModeBadge } from './Chat.ModeBadge';
import { CtxReload } from './Chat.CtxReload';
import { AutoApprovalsPanel } from './Chat.AutoApprovalsPanel';
import { MediaStrip } from './Chat.MediaStrip';
import { AssistantBubble } from './Chat.AssistantBubble';
import { VoiceButton } from './Chat.VoiceButton';
import { DraftPreview, previewInChatFirst, isAffirmative, isNegative } from './Chat.DraftPreview';
import { applySpokenCorrection, planSpokenInsert, type SpokenAnchor } from '../voicePhrase';
import { reduceTurn } from './Chat.reduce';
import { followAfterScroll } from '../chatFollow';
import { planFacts, stages, stopReason, usageLine } from '../turnInfo';
import { clickable, backdrop } from '../a11y';
import { atEdge, freshCursor, rememberInput, step as historyStep } from './Chat.history';

// Module-level builder-launch guard: epoch-ms of the last ?builder= launch.
// Lives OUTSIDE the component so a lazy-route/Suspense REMOUNT can't reset it
// (a useRef guard did, and one click created 2-3 chats).
let builderLaunchAtMs = 0;
let prefillLaunchAtMs = 0;   // same guard for ?prefill= (Actions → chat task)

// Trailing " · N msgs" label for a session, or '' when the count is absent/zero.
function msgCountLabel(count?: number | null): string {
  if (count == null || count <= 0) return '';
  const plural = count === 1 ? '' : 's';
  return ` · ${count} msg${plural}`;
}

// Compact display of a session's working directory — truncated from the left
// when long so the meaningful tail stays visible.
function cwdLabel(cwd?: string | null): string {
  if (!cwd) return 'default workspace';
  return cwd.length > 48 ? '…' + cwd.slice(-46) : cwd;
}

// ── SSE turn reducers (pure) ─────────────────────────────────────────────────
// The stream pump applies one event at a time to the live turn. These are the
// pure state transforms it uses — kept at module level so each stays a small,
// independently-testable unit (and off the pump's cognitive-complexity budget).

// Split a `\n\n`-delimited SSE block into its data lines and apply each.
function dispatchSSEBlock(block: string, applyEvent: (line: string) => void) {
  for (const line of block.split('\n')) {
    if (line.startsWith('data: ')) applyEvent(line);
  }
}

// Append a system-role thought step (used by the expired/auto-approved pills).
function appendSystemThought(prev: LiveTurn, text: string): LiveTurn {
  return { ...prev, steps: [...prev.steps,
    { kind: 'thought' as const, role: 'system', text }] };
}

// Apply `fn` to the live turn only when one exists — the `prev ? … : prev`
// guard, factored out so callers stay branch-free.
function guardedUpdate(
  setLiveTurn: React.Dispatch<React.SetStateAction<LiveTurn | null>>,
  fn: (prev: LiveTurn) => LiveTurn,
) {
  setLiveTurn(prev => prev ? fn(prev) : prev);
}

// M5 audit-pill text for a captured-flag auto-approved action.
function autoApprovedText(evt: any): string {
  return `⚡ auto-approved ${evt.name} (flag: ${evt.flag}${evt.scope ? ' · ' + evt.scope : ''})`;
}

// Append a captured rule/memory/feedback pill to the live turn.
function appendCaptured(prev: LiveTurn, evt: any): LiveTurn {
  return {
    ...prev,
    captured: [...(prev.captured || []), {
      id: evt.id, category: evt.category, scope: evt.scope,
      text: evt.text || '', repo: evt.repo,
      gate_intent: evt.gate_intent,
    }],
  };
}

// Where the model window in the context meter came from (model_registry.
// context_window_source). "server" is the size the model was LOADED with —
// LM Studio loads at a smaller context than the model's maximum unless told.
const WINDOW_SOURCE_LABEL: Record<string, string> = {
  model: 'model setting', setting: 'global setting', server: 'model server', default: 'default',
};
const WINDOW_SOURCE_HINT: Record<string, string> = {
  model: 'Window set on this model in Models.',
  setting: 'Window set globally (context_window setting).',
  server: 'Window reported by the model server: the context length the model is loaded with, not its maximum. Reload it with a larger context to raise it.',
  default: 'Window unknown — using the 128k default. Set it on the model in Models.',
};

// M3 context-window usage — MERGE, never replace: the end-of-turn event carries
// only settled request counts, and overwriting would blank the context meter.
function mergeUsage(prev: LiveTurn, evt: any): LiveTurn {
  return { ...prev, usage: {
    // budget 0 marks "no context reading yet" — the context bar is guarded on
    // it, so a count-only event cannot render an empty "0k / 0k (0%)" meter.
    ...(prev.usage || { pct: 0, chars: 0, budget: 0 }),
    ...(evt.pct !== undefined ? {
      pct: evt.pct, chars: evt.context_chars, budget: evt.budget_chars,
      tokens: evt.context_tokens, windowTokens: evt.window_tokens,
      compactAtTokens: evt.compact_at_tokens, compactPct: evt.compact_pct,
      windowSource: evt.window_source, stage: evt.stage,
    } : {}),
    ...(evt.llm_turn !== undefined ? {
      llmTurn: evt.llm_turn, llmSession: evt.llm_session,
      llmPerMin: evt.llm_per_min,
      // `?? 0`, not the raw value: an API that predates these fields would
      // otherwise leave the previous event's failure count standing.
      llmTurnFailed: evt.llm_turn_failed ?? 0,
      llmFailedPerMin: evt.llm_failed_per_min ?? 0,
      llmTurnTokensOut: evt.llm_turn_tokens_out ?? 0,
    } : {}),
  } };
}


// The POST body for a send — mode/keep-going/resume/builder/edit flags folded in.
function buildSendPayload(
  q: string, runMode: ChatMode, builder: unknown, editFrom: number | null,
  opts: { resume?: boolean; singleAgent?: boolean } | undefined,
  reviewEdits: boolean, keepGoing: boolean, contextMode: ContextMode = 'one',
): Record<string, unknown> {
  return {
    content: q, mode: builder ? 'simple' : runMode, review_edits: reviewEdits,
    context: contextMode,
    // Keep going (big tasks): the turn starts over with a handoff instead of
    // stopping when stuck or out of budget. Single-agent modes only.
    ...(runMode !== 'team' && keepGoing ? { persist: true } : {}),
    // Resume a stopped turn rather than redo it. The server also infers this
    // when the same words are re-sent; the flag covers a rephrase.
    ...(opts?.resume ? { resume: true } : {}),
    ...(opts?.singleAgent ? { single_agent: true } : {}),
    ...(builder ? { builder } : {}),
    ...(editFrom != null ? { edit_from_message_id: editFrom } : {}),
  };
}

// An approved plan is carried out as a simple single-agent turn. Retry and
// "rerun fresh" resend the last user text with the current mode toggle, which
// is still Plan, so without this they re-plan instead of continuing the work.
const SINGLE_AGENT_TURN = 'aiforge.singleAgentTurn.';

function rememberSingleAgentTurn(sessionId: number, on: boolean) {
  try {
    const key = SINGLE_AGENT_TURN + sessionId;
    if (on) localStorage.setItem(key, '1');
    else localStorage.removeItem(key);
  } catch { /* private mode */ }
}

function lastTurnWasApprovedPlan(sessionId: number | null): boolean {
  if (sessionId == null) return false;
  try { return localStorage.getItem(SINGLE_AGENT_TURN + sessionId) === '1'; }
  catch { return false; }
}

// Throw a descriptive error for a non-ok send POST (detail from JSON, then text).
async function raiseForStatus(res: Response): Promise<void> {
  if (res.ok) return;
  let detail = '';
  try { const b = await res.json(); detail = b?.detail || b?.error || ''; } catch { /* ignore */ }
  try { if (!detail) detail = await res.text(); } catch { /* ignore */ }
  throw new Error(`${res.status} ${res.statusText}${detail ? ' — ' + detail : ''}`);
}

const LS_OVERVIEW_KEY = 'aiforge.chat.overview';

// Its OWN boundary fallback for the Tasks dock — a bad field from one of the six
// producer payloads should degrade to a panel, not take the whole chat view down.
const tasksPanelFallback = (e: Error, reset: () => void) => (
  <div className="small muted" style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
    <span>Tasks panel failed to render ({String(e.message).slice(0, 80)})</span>
    <button type="button" className="ghost xs" onClick={reset}>retry</button>
  </div>
);

// ── Topbar controls (extracted from Chat's return so each stays a small unit) ─

// Simple | Plan | Team mode toggle.
function ModeToggle({ chatMode, setChatMode, busy }: Readonly<{
  chatMode: ChatMode; setChatMode: React.Dispatch<React.SetStateAction<ChatMode>>; busy: boolean;
}>) {
  return (
    <div className="chat-mode-toggle" title="Simple: single agent · Plan: read-only design first · Team: one lean path (verify+refine on hard)">
      <button type="button"
        className={chatMode === 'simple' ? 'active' : ''}
        onClick={() => setChatMode('simple')}
        disabled={busy}
      >
        Simple
      </button>
      <button type="button"
        className={chatMode === 'plan' ? 'active' : ''}
        onClick={() => setChatMode('plan')}
        disabled={busy}
        title="Design/plan mode: read-only inspect, short structured plan, then Approve & Execute"
      >
        Plan
      </button>
      <button type="button"
        className={chatMode === 'team' ? 'active' : ''}
        onClick={() => setChatMode('team')}
        disabled={busy}
        title="Team: triage → planner → verifier → doer → refiner → feedback → validator → learner"
      >
        Team
      </button>
    </div>
  );
}

// Keep going: for big tasks — the agent keeps working on the goal instead of
// stopping when it gets stuck or runs out of budget (fresh start with a
// handoff, bounded). Hidden in Team (its own pipeline).
function KeepGoingToggle({ chatMode, keepGoing, setKeepGoing, busy }: Readonly<{
  chatMode: ChatMode; keepGoing: boolean; setKeepGoing: React.Dispatch<React.SetStateAction<boolean>>; busy: boolean;
}>) {
  if (chatMode === 'team') return null;
  return (
    <button
      type="button"
      onClick={() => setKeepGoing(v => !v)}
      disabled={busy}
      aria-pressed={keepGoing}
      title={keepGoing
        ? 'Keep going ON (big tasks) — when the agent gets stuck or runs out of its step/time budget it starts over from a fresh context with a handoff of what is known and what failed, and keeps working on the goal (up to 8 fresh starts or 4 hours). Click to turn OFF.'
        : 'Keep going OFF — the agent stops and reports when it gets stuck or runs out of budget. Turn ON for big tasks that should keep going until solved.'}
      style={{
        display: 'flex', alignItems: 'center', gap: 5, fontSize: 'var(--fs-xs)',
        padding: '2px 8px', borderRadius: 999, cursor: 'pointer',
        border: `1px solid ${keepGoing ? 'var(--accent,#2f81f7)' : 'var(--border-1)'}`,
        background: keepGoing ? 'rgba(47,129,247,0.10)' : 'transparent',
        color: keepGoing ? 'var(--accent,#2f81f7)' : 'var(--fg-2)',
      }}
    >
      {keepGoing ? '🔁' : '⏹'} Keep going {keepGoing ? 'on' : 'off'}
    </button>
  );
}

type ContextMode = 'one' | 'split';

// Temporary chat: nothing of it is kept, and leaving it deletes it. Off a
// normal chat it starts a new temporary one; on a temporary chat it is the
// badge that says so, with End.
function TemporaryToggle({ temporary, busy, onStart, onEnd }: Readonly<{
  temporary: boolean; busy: boolean; onStart: () => void; onEnd: () => void;
}>) {
  const pill = {
    display: 'flex', alignItems: 'center', gap: 5, fontSize: 'var(--fs-xs)',
    padding: '2px 8px', borderRadius: 999, cursor: 'pointer',
    border: '1px solid var(--border-1)', background: 'transparent', color: 'var(--fg-2)',
  } as const;
  if (temporary) {
    return (
      <span style={{ ...pill, cursor: 'default', borderStyle: 'dashed', color: 'var(--fg-1)' }}
        title="Temporary chat: nothing is learned, captured, traced or kept. It only reads (no file changes). Leaving it, closing the page or End deletes it.">
        🕶 Temporary — nothing is saved
        <button type="button" onClick={onEnd} disabled={busy}
          style={{ ...pill, padding: '0 6px', marginLeft: 4 }}
          aria-label="End and delete this temporary chat">End</button>
      </span>
    );
  }
  return (
    <button type="button" style={pill} onClick={onStart} disabled={busy}
      aria-label="Start a temporary chat"
      title="Start a temporary chat: ask and get answers; nothing is learned, captured, traced or kept, and it is deleted when you leave it.">
      🕶 Temporary
    </button>
  );
}

// One context | Split: how a Simple chat holds its context. A pill like Keep going,
// so the header row does not grow. Hidden in Plan (one read-only agent) and
// Team (its own pipeline).
function ContextToggle({ chatMode, contextMode, setContextMode, busy, onCompact, compacting }: Readonly<{
  chatMode: ChatMode; contextMode: ContextMode;
  setContextMode: (m: ContextMode) => void; busy: boolean;
  onCompact?: () => void; compacting?: boolean;
}>) {
  if (chatMode !== 'simple') return null;
  const one = contextMode === 'one';
  const pill = {
    display: 'flex', alignItems: 'center', gap: 5, fontSize: 'var(--fs-xs)',
    padding: '2px 8px', borderRadius: 999, cursor: 'pointer',
    border: '1px solid var(--border-1)', background: 'transparent', color: 'var(--fg-2)',
  } as const;
  return (
    <>
      <button type="button" style={pill} disabled={busy} aria-pressed={!one}
        onClick={() => setContextMode(one ? 'split' : 'one')}
        title={one
          ? 'One context — one agent does the whole request, keeps what it read and ran across your messages, and shrinks the history only when the window is nearly full. Click for Split.'
          : 'Split — a big multi-file request is broken into subtasks, each in a fresh context; subtasks do not see each other\'s work. Click for One context.'}>
        {one ? '🧠 One context' : '✂ Split'}
      </button>
      {onCompact && (
        // Usable while a turn runs: that is when the window fills up.
        <button type="button" style={pill} onClick={onCompact} disabled={compacting}
          aria-label="Compact the context now"
          title="Compact the context now: keep the goal, the task list, a summary of what was done and the newest steps; drop old file reads and command output. While a task runs it compacts at the next step and the task goes on by itself; when the last task was stopped, it compacts and then continues that task.">
          {compacting ? '⏳ Compacting…' : '🗜 Compact'}
        </button>
      )}
    </>
  );
}

// Per-chat approval toggle — pause for Approve/Reject in this chat's mode.
function ApprovalsToggle({ approvalsOn, toggleApprovals, modeApprovalKey, chatMode }: Readonly<{
  approvalsOn: boolean; toggleApprovals: () => void;
  modeApprovalKey: (m: ChatMode) => 'chat' | 'plan' | 'pipeline'; chatMode: ChatMode;
}>) {
  return (
    <button
      type="button"
      onClick={toggleApprovals}
      title={approvalsOn
        ? `Approvals ON in this chat (${modeApprovalKey(chatMode)}) — pauses for Approve/Reject on risky/file-changing tools. Click to turn OFF.`
        : `Approvals OFF in this chat (${modeApprovalKey(chatMode)}) — runs uninterrupted (hard-denied actions + destructive deletes still confirm). Click to turn ON.`}
      style={{
        display: 'flex', alignItems: 'center', gap: 5, fontSize: 'var(--fs-xs)',
        padding: '2px 8px', borderRadius: 999, cursor: 'pointer',
        border: `1px solid ${approvalsOn ? 'var(--ok,#22c55e)' : 'var(--border-1)'}`,
        background: approvalsOn ? 'rgba(34,197,94,0.10)' : 'transparent',
        color: approvalsOn ? 'var(--ok,#22c55e)' : 'var(--fg-2)',
      }}
    >
      {approvalsOn ? '🛡' : '⚡'} Approvals {approvalsOn ? 'on' : 'off'}
    </button>
  );
}

// Model selector — less relevant in team mode, so hidden there.
// The value of the "use the default model" entry: no model id contains it.
const MODEL_DEFAULT = '\u001edefault';

function ModelSelect({ busy, modelActive, selectedModel, selectedUrl, onPick, own,
                       onDefault, modelOptions }: Readonly<{
  busy: boolean; modelActive: boolean; selectedModel: string; selectedUrl: string;
  onPick: (model: string, baseUrl: string) => void; own: boolean;
  onDefault: () => void; modelOptions: ChatModelEntry[];
}>) {
  return (
    <label style={{ display: 'flex', alignItems: 'center', gap: 4, fontSize: 'var(--fs-xs)', color: 'var(--fg-2)' }}>
      <span
        title={modelActive ? 'Model is loaded and active' : 'Model is not currently loaded'}
        style={{
          display: 'inline-block',
          width: 8,
          height: 8,
          borderRadius: '50%',
          background: modelActive ? 'var(--ok, #22c55e)' : 'var(--warn, #f59e0b)',
          flexShrink: 0,
        }}
      />{' '}
      Model{' '}
      <select
        className="chat-model-select"
        value={modelOptionKey(
          (selectedUrl && modelOptions.find(o => o.id === selectedModel
                                             && sameUrl(o.base_url, selectedUrl)))
          || modelOptions.find(o => o.id === selectedModel) || { id: selectedModel })}
        onChange={async e => {
          // The value carries the ENDPOINT as well as the id: two registered
          // copies of one model differ only by base_url, and an id-only value
          // made them indistinguishable in the DOM as well as on the wire.
          if (e.target.value === MODEL_DEFAULT) { onDefault(); return; }
          const [newModel, pickedUrl] = e.target.value.split(MODEL_KEY_SEP);
          onPick(newModel, pickedUrl || '');
        }}
        // Not locked while a turn runs: a pick mid-run aborts the request
        // waiting on the old model and retries that step on the new one.
        disabled={modelOptions.length === 0}
        title={busy
          ? 'Model for this chat — changing it now retries the current step on the new model'
          : 'Model for this chat (other chats keep theirs)'}
      >
        {modelOptions.length === 0 ? (
          <option value="" disabled>
            no active models — load one in LM Studio / configure on Home
          </option>
        ) : (
          <>
            {modelOptions.map(opt => (
              <option key={modelOptionKey(opt)} value={modelOptionKey(opt)}>
                {modelOptionLabel(opt, modelOptions)}
              </option>
            ))}
            {own && <option value={MODEL_DEFAULT}>↺ Use the default model</option>}
          </>
        )}
      </select>
    </label>
  );
}

// A model entry is identified by (id, endpoint), not by id alone: the same
// model can be registered against two servers, and those are two different
// things to pick. The separator is a control character so no URL can contain it.
const MODEL_KEY_SEP = '\u001f';

function sameUrl(a?: string, b?: string): boolean {
  const n = (u?: string) => (u || '').trim().replace(/\/+$/, '').replace(/\/v1$/i, '').toLowerCase();
  return n(a) === n(b);
}

function modelOptionKey(opt: { id: string; base_url?: string }): string {
  return `${opt.id}${MODEL_KEY_SEP}${opt.base_url || ''}`;
}

// Only show the endpoint when it actually disambiguates — labelling every
// model with a URL is noise on the common single-server setup.
function modelOptionLabel(opt: ChatModelEntry, all: ChatModelEntry[]): string {
  const dupe = all.filter(o => o.id === opt.id).length > 1;
  if (!dupe || !opt.base_url) return opt.label;
  let host = opt.base_url;
  try { host = new URL(opt.base_url).host; } catch { /* keep the raw string */ }
  return `${opt.label} · ${host}`;
}

// Orchestrator model (enhancer + planner) — shown in team mode where they run.
function OrchSelect({ chatMode, orchOptions, orchModel, setOrchModel, chatProvider, busy }: Readonly<{
  chatMode: ChatMode; orchOptions: { id: string; label: string }[]; orchModel: string;
  setOrchModel: React.Dispatch<React.SetStateAction<string>>; chatProvider: string; busy: boolean;
}>) {
  if (!(chatMode === 'team' && orchOptions.length > 0)) return null;
  return (
    <label style={{ display: 'flex', alignItems: 'center', gap: 4, fontSize: 'var(--fs-xs)', color: 'var(--fg-2)' }}
           title="Model for Team planning stages (planner and related Team roles)">
      Orchestrator{' '}
      <select
        className="chat-model-select"
        value={orchModel}
        disabled={busy}
        onChange={async e => {
          const m = e.target.value;
          setOrchModel(m);
          try {
            await chatApi.setOrchestratorModel(m, chatProvider || undefined);
            toast.success('Orchestrator model updated (enhancer + planner)');
          } catch (err: any) { toast.error(err.message); }
        }}
      >
        {orchOptions.map(o => <option key={o.id} value={o.id}>{o.label}</option>)}
      </select>
      <CtxReload model={orchModel} />
    </label>
  );
}

// Secondary actions tucked into an overflow (⋯) menu.
function OverflowMenu({ menuRef, menuOpen, setMenuOpen, chatMode, selectedModel, setModelActive,
                        fullPipeline, toggleFullPipeline, busy, compactionDisabled, toggleCompaction,
                        activeSession, openCheckpoints, killAll, deleteSession, onFresh }: Readonly<{
  menuRef: React.RefObject<HTMLDivElement>; menuOpen: boolean;
  setMenuOpen: React.Dispatch<React.SetStateAction<boolean>>; chatMode: ChatMode;
  selectedModel: string; setModelActive: React.Dispatch<React.SetStateAction<boolean>>;
  fullPipeline: boolean; toggleFullPipeline: (next: boolean) => void; busy: boolean;
  compactionDisabled: boolean; toggleCompaction: (next: boolean) => void;
  activeSession: ChatSession | null; openCheckpoints: () => void; killAll: () => void;
  deleteSession: (id: number) => void; onFresh?: () => void;
}>) {
  return (
    <div ref={menuRef} style={{ position: 'relative' }}>
      <button type="button" className="ghost sm" onClick={() => setMenuOpen(o => !o)}
              title="More" aria-label="More actions"
              style={{ fontSize: 18, lineHeight: 1, padding: '2px 8px' }}>⋯</button>
      {menuOpen && (
        <div role="menu" style={{
          position: 'absolute', right: 0, top: '110%', zIndex: 40, minWidth: 210,
          background: 'var(--bg-0)', border: '1px solid var(--border-1)',
          borderRadius: 8, padding: 6, boxShadow: '0 8px 24px rgba(0,0,0,0.18)',
          display: 'flex', flexDirection: 'column', gap: 2,
        }}>
          {chatMode !== 'team' && selectedModel && (
            <div className="chat-menu-item" style={{ ...menuItem, justifyContent: 'space-between' }}
                 title="Reload this model at a chosen context window (K tokens)">
              <span>Reload model @ ctx</span>
              <CtxReload model={selectedModel} onLoaded={() => setModelActive(true)} />
            </div>
          )}
          {chatMode === 'team' && (
            <label className="chat-menu-item" title="Run every agent instead of letting triage fast-path trivial requests."
                   style={menuItem}>
              <input type="checkbox" checked={fullPipeline}
                     onChange={e => toggleFullPipeline(e.target.checked)} disabled={busy} />{' '}
              Debug: old full pipeline
            </label>
          )}
          <label className="chat-menu-item" title="Turn off the daily memory-compaction pass (recompact + dedupe + evening fold). Takes effect on next restart."
                 style={menuItem}>
            <input type="checkbox" checked={compactionDisabled}
                   onChange={e => toggleCompaction(e.target.checked)} disabled={busy} />{' '}
            Disable memory compaction
          </label>
          {onFresh && (
            <button type="button" style={menuBtn} disabled={busy}
              title="Start the next message from a fresh context: earlier answers stay in the chat, but what the agent read and ran is not carried over."
              onClick={() => { setMenuOpen(false); onFresh(); }}>
              ⟲ Start the next message fresh
            </button>
          )}
          {activeSession && (
            <button type="button" style={menuBtn} onClick={() => { setMenuOpen(false); openCheckpoints(); }}>
              ↶ Checkpoints
            </button>
          )}
          <button type="button" style={menuBtn} onClick={() => { setMenuOpen(false); killAll(); }}
                  title="Force-stop every run + release the team lock">
            ⚠ Reset stuck runs
          </button>
          {activeSession && (
            <>
              <div style={{ height: 1, background: 'var(--border-1)', margin: '4px 0' }} />
              <button type="button" style={{ ...menuBtn, color: 'var(--err)' }}
                      onClick={() => { setMenuOpen(false); deleteSession(activeSession.id); }}>
                🗑 Delete conversation
              </button>
            </>
          )}
        </div>
      )}
    </div>
  );
}

// Workspace checkpoints panel (#3) — a modal listing pre-turn git snapshots.
type Checkpoint = { sha: string; label: string; when: string };
function CheckpointsModal({ checkpoints, setCheckpoints, restoreCheckpoint }: Readonly<{
  checkpoints: Checkpoint[] | null;
  setCheckpoints: React.Dispatch<React.SetStateAction<Checkpoint[] | null>>;
  restoreCheckpoint: (sha: string, deleteOrphans?: boolean) => void;
}>) {
  if (checkpoints === null) return null;
  return (
    <div
      {...backdrop(() => setCheckpoints(null))} aria-label="Close"
      style={{
        position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.35)',
        display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 50,
      }}
    >
      <dialog open className="dialog-reset" aria-modal="true" aria-label="Workspace checkpoints"
           style={{
        width: 'min(560px, 92vw)', maxHeight: '70vh', overflow: 'auto',
        background: 'var(--bg-0)', border: '1px solid var(--border-1)',
        borderRadius: 10, padding: 16,
      }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10 }}>
          <strong>Workspace checkpoints</strong>
          <button type="button" className="ghost sm" onClick={() => setCheckpoints(null)}><Icon.X size={12} /></button>
        </div>
        {checkpoints.length === 0 ? (
          <div className="muted xs">No checkpoints yet. A snapshot is taken automatically before each turn (in a git repo).</div>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
            {checkpoints.map(c => (
              <div key={c.sha} style={{
                display: 'flex', justifyContent: 'space-between', alignItems: 'center',
                gap: 8, padding: 8, border: '1px solid var(--border-0)', borderRadius: 6,
              }}>
                <div style={{ minWidth: 0 }}>
                  <div style={{ fontSize: 13, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{c.label}</div>
                  <div className="muted xs" style={{ fontFamily: 'var(--font-mono)' }}>{c.when} · {c.sha.slice(0, 8)}</div>
                </div>
                <div style={{ display: 'flex', gap: 6, flexShrink: 0 }}>
                  <button type="button" className="ghost sm" onClick={() => restoreCheckpoint(c.sha)} title="Revert tracked files to this snapshot; keep files created after it">↶ Restore</button>
                  <button type="button" className="ghost sm danger" onClick={() => restoreCheckpoint(c.sha, true)} title="Full restore: make the tree exactly match this snapshot — deletes files created after it">⤓ Full</button>
                </div>
              </div>
            ))}
          </div>
        )}
      </dialog>
    </div>
  );
}

// ── Chat component ─────────────────────────────────────────────────────────────

// M2: copy with uniform feedback. Uses mdlite.copyText, which falls back to a
// hidden-textarea execCommand when the clipboard API is unavailable (plain
// HTTP on a LAN IP) — so Copy works everywhere, not only over HTTPS.
function copyText(t: string) {
  mdCopyText(t).then(() => toast.success('Copied'),
                     () => toast.error('Copy failed'));
}

/** A chat opened from the Projects page: its sessions are the ones on this
 *  folder, and a new chat starts there. */
export interface ChatProject { name: string; path: string; noRepo?: boolean }

// How tall the message box grows while typing before it scrolls instead.
const COMPOSER_MAX_LINES = 15;

// A heartbeat reporting at least this much silence is shown as a status line.
const QUIET_SHOW_S = 15;
// No bytes at all (not even a heartbeat, which comes every 10 s) for this long
// means the stream is dead.
const LOST_SIGNAL_S = 40;

// The chat list's one-line status: an icon per state.
const GLANCE_ICON: Record<string, string> = {
  running: '●', waiting: '?', background: '⟳', stopped: '■', done: '✓', partial: '!', failed: '✕',
};

export default function Chat({ project }: { project?: ChatProject } = {}) {
  // Each project remembers its own last-open chat.
  const lsSessionKey = project ? `${LS_SESSION_KEY}:${project.name}` : LS_SESSION_KEY;
  // Sessions list
  const [sessions, setSessions] = useState<ChatSession[]>([]);
  // For handlers that run outside a render (leaving a temporary chat).
  const sessionsRef = useRef<ChatSession[]>([]);
  useEffect(() => { sessionsRef.current = sessions; }, [sessions]);
  // A temporary chat open when the page closes is deleted then (going to
  // another page of the app keeps it open); the server also sweeps any it
  // missed.
  useEffect(() => {
    const drop = () => {
      const id = activeIdRef.current;
      const s = id === null ? undefined : sessionsRef.current.find(x => x.id === id);
      // a side task is part of its chat: the chat goes, and its tasks with it
      if (id !== null && s?.temporary) chatApi.temporaryDiscard(s.parent_id ?? id);
    };
    window.addEventListener('pagehide', drop);
    return () => { window.removeEventListener('pagehide', drop); };
  }, []);
  const [sessionsLoading, setSessionsLoading] = useState(true);
  // Active session
  const [activeId, setActiveId] = useState<number | null>(() => {
    try {
      const v = localStorage.getItem(lsSessionKey);
      return v ? Number(v) : null;
    } catch { return null; }
  });
  // Always-current mirror of activeId so async re-attach handlers can tell
  // whether the user has since switched sessions (closures capture a stale
  // activeId; the ref doesn't). Guards a late attach from clobbering the
  // session the user moved to.
  const activeIdRef = useRef<number | null>(activeId);
  useEffect(() => { activeIdRef.current = activeId; }, [activeId]);
  const [messages, setMessages] = useState<ChatMsg[]>([]);
  const [msgsLoading, setMsgsLoading] = useState(false);

  // Attached images for this session (+ whether the model can see them).
  const [media, setMedia] = useState<ChatMedia[]>([]);
  const [mediaVision, setMediaVision] = useState(false);
  const [uploadingMedia, setUploadingMedia] = useState(false);
  const [uploadingName, setUploadingName] = useState('');
  const mediaInputRef = useRef<HTMLInputElement | null>(null);

  async function loadMedia(id: number) {
    try {
      const r = await chatMediaList(id);
      setMedia(r.media); setMediaVision(r.vision);
    } catch { /* best-effort */ }
  }
  async function uploadMedia(files: FileList | File[] | null) {
    const list = files ? Array.from(files) : [];
    if (!list.length) return;
    // Pre-flight size guard (server cap is 50MB) — fail fast with a clear
    // message instead of spinning on a doomed multi-MB POST.
    const MAX = 50 * 1024 * 1024;
    const tooBig = list.find(f => f.size > MAX);
    if (tooBig) { toast.error(`${tooBig.name} is too large (max 50 MB)`); return; }
    // Attach works even on a brand-new chat: create the session first so the
    // file has somewhere to live (mirrors send()).
    let sid = activeId;
    if (sid === null) { sid = await createSession(); if (sid === null) return; }
    setUploadingMedia(true);
    try {
      for (let i = 0; i < list.length; i++) {
        const f = list[i];
        // Show WHICH file + progress so a slow big-doc upload (PDF/Word ->
        // extract + OCR + summary happens server-side before the POST returns)
        // is visibly in-flight, not a silent hang.
        setUploadingName(list.length === 1 ? f.name : `${f.name} (${i + 1}/${list.length})`);
        await chatMediaUpload(sid, f);
      }
      await loadMedia(sid);
      toast.success(list.length === 1
        ? `Attached: ${list[0].name}`
        : `${list.length} files attached`);
    } catch (e: any) {
      toast.error(`Upload failed: ${e.message}`);
    } finally { setUploadingMedia(false); setUploadingName(''); }
  }

  // Paste an image straight into the composer (Cmd/Ctrl+V). Clipboard images
  // arrive with a generic/blank name, so give each a real, distinct filename
  // (pasted-<timestamp>.<ext>) — shown in the attachment strip.
  function onPasteMedia(e: React.ClipboardEvent) {
    const items = e.clipboardData?.items;
    if (!items) return;
    const imgs: File[] = [];
    let pi = 0;
    for (const it of Array.from(items)) {
      if (it.kind === 'file' && it.type.startsWith('image/')) {
        const f = it.getAsFile();
        if (!f) continue;
        const hasName = f.name && f.name.toLowerCase() !== 'image.png';
        if (hasName) { imgs.push(f); continue; }
        const ext = (f.type.split('/')[1] || 'png').replace('jpeg', 'jpg');
        // Date.now() (ms) + a per-paste index so multiple images in one paste —
        // or two pastes within the same second — don't collide on one filename.
        imgs.push(new File([f], `pasted-${Date.now()}-${pi++}.${ext}`, { type: f.type }));
      }
    }
    if (imgs.length) { e.preventDefault(); uploadMedia(imgs); }
  }

  // Live turn (the assistant response being streamed right now)
  const [liveTurn, setLiveTurn] = useState<LiveTurn | null>(null);

  // Captured-rule server truth (so pills survive reload) + active gate flags.
  const [ruleById, setRuleById] = useState<Record<string, CapturedRule>>({});
  const [ruleLoaded, setRuleLoaded] = useState(false);
  const [gateFlags, setGateFlags] = useState<GateFlags | null>(null);
  function refreshRules() {
    fetchRules(activeId != null ? { session_id: activeId } : undefined)
      .then(r => {
        const m: Record<string, CapturedRule> = {};
        (r.items || []).forEach(it => { m[it.id] = it; });
        setRuleById(m);
        setRuleLoaded(true);
      })
      .catch(() => setRuleLoaded(true));
    ruleFlags().then(setGateFlags).catch(() => {});
  }
  useEffect(() => { refreshRules(); /* eslint-disable-next-line react-hooks/exhaustive-deps */ }, [activeId]);
  // Memoised so the Context value is a stable reference across renders (a fresh
  // object each render re-renders every consumer). Sonar ts:S6481.
  const ruleState: RuleState = useMemo(() => ({
    byId: ruleById, loaded: ruleLoaded, sessionId: activeId,
    flags: gateFlags, refresh: refreshRules,
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }), [ruleById, ruleLoaded, activeId, gateFlags]);

  // Composer
  const [input, setInput] = useState('');
  const [busy, setBusy] = useState(false);
  // A watch / scheduled run of this chat is working though no turn runs
  // (reported by the progress panel, which polls it).
  const [bgActive, setBgActive] = useState(false);
  useEffect(() => { setBgActive(false); }, [activeId]);
  // Mirror busy into a ref so callbacks that run as .then() continuations (e.g.
  // attachToRun after selectSession) see the CURRENT value, not the stale one
  // captured at the render where the continuation was created.
  const busyRef = useRef(false);
  useEffect(() => { busyRef.current = busy; }, [busy]);
  // Guards the Steer POST against double-fire (FE6).
  const [steering, setSteering] = useState(false);
  // The Run overview panel on the right (now, progress, agent changes); open
  // unless the user closed it, remembered per browser.
  const [overviewOpen, setOverviewOpen] = useState<boolean>(() => {
    // First visit: open where it fits beside the chat (it floats over it on
    // a narrow screen).
    // On a narrow screen it would cover the chat's controls: it opens only
    // when asked for.
    if (typeof window !== 'undefined' && window.innerWidth <= 1280) return false;
    try {
      const v = localStorage.getItem(LS_OVERVIEW_KEY);
      if (v !== null) return v !== '0';
    } catch { /* private mode */ }
    return true;
  });
  function showOverview(on: boolean) {
    setOverviewOpen(on);
    try { localStorage.setItem(LS_OVERVIEW_KEY, on ? '1' : '0'); } catch { /* private mode */ }
  }
  const [dismissedDock, setDismissedDock] = useState('');
  // Mode the CURRENTLY-running turn was launched with (not the live selector,
  // which the user can flip mid-run). All modes are steerable now — used
  // only to word the composer placeholder differently for team.
  const [activeRunMode, setActiveRunMode] = useState<ChatMode>('simple');

  // Force-full-pipeline toggle (team mode): disable the triage 'trivial'
  // fast-path so every agent runs. Persisted server-side.
  const [fullPipeline, setFullPipeline] = useState(false);
  useEffect(() => {
    api.getForceFullPipeline().then(r => setFullPipeline(!!r.enabled)).catch(() => {});
  }, []);
  async function toggleFullPipeline(next: boolean) {
    setFullPipeline(next);
    try { await api.setForceFullPipeline(next); }
    catch { setFullPipeline(!next); }   // revert on failure
  }

  // Compaction toggle: turn ALL memory compaction LLM folds off (the daily
  // pass, the boot fold and the sync-loop OKF fold — one switch). Persisted
  // server-side (runtime.env). ENABLED BY DEFAULT now — the rate limiter caps
  // compaction at compaction_rpm (default: what chat leaves) — so seed the checkbox UNCHECKED to
  // match the real default (unset ⇒ enabled) before the GET resolves.
  const [compactionDisabled, setCompactionDisabled] = useState(false);
  useEffect(() => {
    api.getCompaction().then(r => setCompactionDisabled(!!r.disabled)).catch(() => {});
  }, []);
  async function toggleCompaction(next: boolean) {
    setCompactionDisabled(next);
    try { await api.setCompaction(next); }
    catch { setCompactionDisabled(!next); }   // revert on failure
  }

  // Rename state: { id, value }
  const [renaming, setRenaming] = useState<{ id: number; value: string } | null>(null);

  // Chat mode: 'simple' (single agent) | 'team' (full ADK pipeline)
  const [chatMode, setChatMode] = useState<ChatMode>(() => {
    try {
      const v = localStorage.getItem(LS_MODE_KEY);
      return (v === 'team' || v === 'plan' ? v : 'simple') as ChatMode;
    } catch { return 'simple'; }
  });

  // Approval toggle for THIS chat. Settings → Approvals holds the per-mode
  // defaults; flipping it here changes only the open chat. ON = pauses for
  // Approve/Reject on risky/file-changing tools; OFF = runs uninterrupted
  // (hard DENY + destructive-delete still confirm).
  const [approvalFlags, setApprovalFlags] =
    useState<{ chat: boolean; plan: boolean; pipeline: boolean }>(
      { chat: true, plan: true, pipeline: true });
  // Bumped by every toggle: a load that started before it must not undo it.
  const approvalSeq = useRef(0);
  // The chat the toggle itself just created: its flags come from its PUT, a
  // GET racing that PUT could answer with the defaults.
  const approvalNewChat = useRef<number | null>(null);
  const approvalCreating = useRef(false);
  useEffect(() => {
    const sid = activeId;
    if (sid !== null && sid === approvalNewChat.current) { approvalNewChat.current = null; return; }
    approvalNewChat.current = null;
    setApprovalFlags({ chat: true, plan: true, pipeline: true });   // not the last chat's
    const seq = approvalSeq.current;
    const load = sid === null ? chatApi.approvalSettings() : chatApi.sessionApprovals(sid);
    load.then(f => {
      if (activeIdRef.current === sid && approvalSeq.current === seq) setApprovalFlags(f);
    }).catch(() => { toast.error('Could not load this chat\'s approvals'); });
  }, [activeId]);
  const modeApprovalKey = (m: ChatMode): 'chat' | 'plan' | 'pipeline' => {
    if (m === 'team') return 'pipeline';
    if (m === 'plan') return 'plan';
    return 'chat';
  };
  const approvalsOn = approvalFlags[modeApprovalKey(chatMode)];
  async function toggleApprovals() {
    const key = modeApprovalKey(chatMode);
    const next = !approvalFlags[key];
    // A brand-new chat has no session yet: create it so the choice is its own.
    let sid = activeId;
    if (sid === null) {
      if (approvalCreating.current) return;      // a double click: one chat only
      approvalCreating.current = true;
      try { sid = await createSession(); } finally { approvalCreating.current = false; }
      if (sid === null) return;
      approvalNewChat.current = sid;
    }
    approvalSeq.current += 1;
    setApprovalFlags(f => ({ ...f, [key]: next }));   // optimistic
    try {
      const flags = await chatApi.setSessionApproval(sid, key, next);
      if (activeIdRef.current === sid) setApprovalFlags(flags);
      toast.success(`Approvals ${next ? 'on' : 'off'} for this chat`);
    } catch (e: any) {
      if (activeIdRef.current === sid) setApprovalFlags(f => ({ ...f, [key]: !next }));
      toast.error(e?.message || 'Failed to update approvals');
    }
  }

  // The model is per chat: picking one in this chat leaves the others alone.
  // A chat with no pick of its own runs on the global model (Home/Settings).
  const [globalModel, setGlobalModel] = useState<string>('');
  const [modelOwn, setModelOwn] = useState(false);
  const modelSeq = useRef(0);
  const modelNewChat = useRef<number | null>(null);
  const modelCreating = useRef(false);
  useEffect(() => {
    const sid = activeId;
    if (sid !== null && sid === modelNewChat.current) { modelNewChat.current = null; return; }
    modelNewChat.current = null;
    const seq = ++modelSeq.current;
    // Not the last chat's model while this one loads.
    if (globalModel) setSelectedModel(globalModel);
    setSelectedUrl('');
    setModelActive(true);
    setModelOwn(false);
    if (sid === null) return;
    chatApi.sessionModel(sid).then(m => {
      if (activeIdRef.current !== sid || modelSeq.current !== seq || !m.model) return;
      showSessionModel(m);
    }).catch(() => { toast.error('Could not load this chat\'s model'); });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeId]);
  function showSessionModel(m: SessionModel) {
    const model = m.model || '';
    if (!model) return;
    setModelOptions(opts => opts.some(o => o.id === model
                                      && (!m.base_url || sameUrl(o.base_url, m.base_url))) ? opts
      : [{ id: model, label: model, active: false, base_url: m.base_url } as ChatModelEntry, ...opts]);
    setSelectedModel(model);
    setSelectedUrl(m.own ? m.base_url : '');
    setModelActive(m.active);
    setModelOwn(m.own);
  }
  async function useDefaultModel() {
    const sid = activeId;
    if (sid === null) return;
    const seq = ++modelSeq.current;
    try {
      const m = await chatApi.clearSessionModel(sid);
      if (activeIdRef.current === sid && modelSeq.current === seq) showSessionModel(m);
      toast.success('This chat uses the default model again');
    } catch (err: any) {
      toast.error(`Failed to reset the model: ${err.message}`);
    }
  }
  async function pickModel(model: string, baseUrl: string) {
    let sid = activeId;
    if (sid === null) {
      // A brand-new chat has no session yet: create it so the pick is its own.
      if (modelCreating.current) return;
      modelCreating.current = true;
      try { sid = await createSession(); } finally { modelCreating.current = false; }
      if (sid === null) return;
      modelNewChat.current = sid;
    }
    const seq = ++modelSeq.current;
    const before = selectedModel;
    setSelectedModel(model);
    setSelectedUrl(baseUrl);
    try {
      const res = await chatApi.setSessionModel(sid, model, chatProvider || undefined,
                                                baseUrl || undefined);
      if (activeIdRef.current !== sid || modelSeq.current !== seq) return;
      showSessionModel(res);
      if (res.warning) {
        toast.warning(res.warning);
      } else if (res.switch === 'retrying') {
        toast.success(`Switched to ${model} — retrying the step`);
      } else if (res.switch === 'next_step') {
        toast.success(`Switched to ${model} — the next step uses it`);
      } else if (res.active) {
        toast.success('Model set for this chat');
      } else {
        const label = modelOptions.find(o => o.id === model)?.label || model;
        toast.warning(`${label} is not loaded — it may fail or take time to load`);
      }
    } catch (err: any) {
      if (activeIdRef.current === sid && modelSeq.current === seq) setSelectedModel(before);
      toast.error(`Failed to set model: ${err.message}`);
    }
  }

  // Per-session builder flow (job/skill/workflow/rule). When set for the active
  // session, every message that session sends carries `builder` so the backend
  // runs the interview charter instead of the enhancer/team pipeline.
  const [searchParams, setSearchParams] = useSearchParams();
  const [builderBySession, setBuilderBySession] = useState<Record<number, BuilderKind>>(() => {
    try { return JSON.parse(localStorage.getItem(LS_BUILDER_KEY) || '{}'); } catch { return {}; }
  });
  useEffect(() => {
    try { localStorage.setItem(LS_BUILDER_KEY, JSON.stringify(builderBySession)); } catch { /* ignore */ }
  }, [builderBySession]);
  function clearBuilderForSession(id: number) {
    setBuilderBySession(prev => {
      if (!(id in prev)) return prev;
      const n = { ...prev }; delete n[id]; return n;
    });
  }
  function setBuilderForSession(id: number, kind: BuilderKind) {
    setBuilderBySession(prev => ({ ...prev, [id]: kind }));
  }

  // Launch a builder from a `?builder=<kind>` query param: create a fresh session
  // in that builder mode. TWO defenses against double-creates (one click used
  // to open 2-3 chats — reproduced live):
  //   1. Clear the param FIRST, synchronously — the old code cleared it only
  //      AFTER the async create, so a Chat REMOUNT in that window (lazy route +
  //      Suspense swap) saw the param still set with a fresh useRef and created
  //      ANOTHER session.
  //   2. A MODULE-level, time-boxed guard (below, outside the component) that
  //      survives remounts — a useRef dies with each instance. Time-boxed so a
  //      genuine later "New workflow via chat" click still opens a fresh chat.
  useEffect(() => {
    const b = searchParams.get('builder');
    if (!b) return;
    if (!BUILDER_KINDS.includes(b as BuilderKind)) {
      setSearchParams({}, { replace: true });
      return;
    }
    const now = Date.now();
    if (now - builderLaunchAtMs < 3000) return;  // remount/double-fire dedupe
    builderLaunchAtMs = now;
    setSearchParams({}, { replace: true });      // clear BEFORE the async create
    (async () => {
      const id = await createSession();
      if (id !== null) setBuilderForSession(id, b as BuilderKind);
      setTimeout(() => textareaRef.current?.focus(), 50);
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchParams]);

  // `?prefill=<text>` (Actions → "Make a chat task"): open a FRESH chat with
  // the text in the input box. Nothing is sent; same remount guard as builder.
  useEffect(() => {
    const text = searchParams.get('prefill');
    if (!text) return;
    const now = Date.now();
    if (now - prefillLaunchAtMs < 3000) return;
    prefillLaunchAtMs = now;
    setSearchParams({}, { replace: true });
    (async () => {
      const id = await createSession();
      if (id === null) return;
      setInput(text);
      setTimeout(() => textareaRef.current?.focus(), 50);
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchParams]);

  // Pre-apply "Review edits" gate: OFF by default — file writes/patches
  // auto-apply with no per-edit Approve/Reject prompt. Operators who want the
  // gate back can force it server-side with AIFORGE_CHAT_REVIEW_EDITS=1.
  // (Team/parallel runs never hold edits regardless.)
  const reviewEdits = false;
  // Keep going (big tasks): persisted like the mode itself.
  const [keepGoing, setKeepGoing] = useState<boolean>(() => {
    try { return localStorage.getItem('aiforge.chat.keepgoing') === '1'; } catch { return false; }
  });
  useEffect(() => {
    try { localStorage.setItem('aiforge.chat.keepgoing', keepGoing ? '1' : '0'); } catch { /* ignore */ }
  }, [keepGoing]);
  // One context (default) or Split — kept like Keep going, across chats.
  const [contextMode, setContextMode] = useState<ContextMode>(() => {
    try { return localStorage.getItem('aiforge.chat.context') === 'split' ? 'split' : 'one'; } catch { return 'one'; }
  });
  useEffect(() => {
    try { localStorage.setItem('aiforge.chat.context', contextMode); } catch { /* ignore */ }
  }, [contextMode]);
  // Cave mode (lean context) is now AUTO-enabled for small model windows
  // (≤48K) server-side, so the per-chat toggle was removed — it's the
  // default for local models. Advanced operators can still force it on/off
  // from the Settings LLM card.

  // Pending approval gate (#1) + checkpoints panel (#3).
  const [pendingApproval, setPendingApproval] = useState<PendingApproval | null>(null);
  // The draft the user already said yes to. A reconnect replays the whole run's
  // events (an earlier tool event clears the card first), so the stage cannot
  // be carried on the card itself.
  const confirmedDraft = useRef<{ sid: number; id: number } | null>(null);
  // Optional guidance the user types on the approval card — on reject it steers
  // the agent ("use single-star bold") so it adjusts + continues, no separate
  // follow-up message needed.
  const [approvalNote, setApprovalNote] = useState('');
  // Plan→approve→execute (Gap B): set when a plan-mode run emits a plan_ready
  // event carrying the approved spec the user can one-click execute as a team run.
  const [planReady, setPlanReady] = useState<{ spec: string; plan?: string; msgId?: number } | null>(null);
  // The predicted next step for the turn that just ended. Cleared when a new
  // send starts: a stale suggestion under a new question is worse than none.
  const [suggestion, setSuggestion] = useState<Suggestion | null>(null);
  // True while the CURRENT turn was started by a suggestion rather than by the
  // user. Its own suggestion is then downgraded to an offer, so an auto-action
  // can never chain into another one — one hop from a human, never a loop.
  const fromSuggestion = useRef(false);
  // Set by the chip just before it sends, read once by send(). A ref rather
  // than state: send() must observe it in the same tick, and a state update
  // would not have landed yet.
  const sentFromSuggestion = useRef(false);
  // Recipe offers and the scope net for the turn that just ended — same slot
  // and lifetime as `suggestion`: set by the events after `done`, cleared the
  // moment a new send starts. Keyed to the session the events came from so a
  // card never acts on another chat.
  const [recipeOffers, setRecipeOffers] = useState<{ sessionId: number; offers: RecipeOffer[] } | null>(null);
  const [scopeNet, setScopeNet] = useState<{ sessionId: number; net: ScopeNet } | null>(null);
  const [checkpoints, setCheckpoints] = useState<Array<{ sha: string; label: string; when: string }> | null>(null);
  // Edit-and-resend: the user-message id whose turn we're replacing (history is
  // truncated there + workspace restored to that turn's checkpoint on send).
  const [editingFrom, setEditingFrom] = useState<number | null>(null);

  // Model selector
  const [modelOptions, setModelOptions] = useState<ChatModelEntry[]>([]);
  const [chatProvider, setChatProvider] = useState<string>('');
  const [selectedModel, setSelectedModel] = useState<string>('');
  // WHICH copy of the model (its endpoint): one id can be on two servers.
  const [selectedUrl, setSelectedUrl] = useState<string>('');
  const [modelActive, setModelActive] = useState<boolean>(true);
  // Orchestrator model (enhancer + planner — the layer-1 splitter agents)
  const [orchModel, setOrchModel] = useState<string>('');
  const [orchOptions, setOrchOptions] = useState<{ id: string; label: string }[]>([]);

  // Elapsed timer for the live streaming turn
  const [elapsedSec, setElapsedSec] = useState(0);
  const timerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const sendStartRef = useRef<number>(0);

  const logRef = useRef<HTMLDivElement | null>(null);
  // Whether the log follows new text to the end. The reader owns the scroll:
  // moving up lets go, coming back down to the end follows again.
  const followRef = useRef<{ stick: boolean; top: number; el: HTMLDivElement | null; sid: number | null }>(
    { stick: true, top: 0, el: null, sid: null });
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  // ↑ / ↓ in the message box: what you typed before (Chat.history).
  const historyCursor = useRef(freshCursor());
  // The message box grows with what is typed, up to COMPOSER_MAX_LINES; past
  // that it scrolls. Empty, it goes back to its resting height.
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = '';
    if (!input) { el.style.overflowY = ''; return; }
    const cs = getComputedStyle(el);
    const line = parseFloat(cs.lineHeight) || parseFloat(cs.fontSize) * 1.6;
    const frame = parseFloat(cs.paddingTop) + parseFloat(cs.paddingBottom)
      + parseFloat(cs.borderTopWidth) + parseFloat(cs.borderBottomWidth);
    // Never taller than the stylesheet allows (50vh): past that the box is
    // clamped, and it has to scroll rather than clip.
    const cssMax = parseFloat(cs.maxHeight);
    const max = Math.min(line * COMPOSER_MAX_LINES + frame,
                         cssMax > 0 ? cssMax : Infinity);
    const want = el.scrollHeight + parseFloat(cs.borderTopWidth) + parseFloat(cs.borderBottomWidth);
    el.style.height = `${Math.min(want, max)}px`;
    el.style.overflowY = want > max ? 'auto' : 'hidden';
  }, [input, busy, activeId]);
  const renameInputRef = useRef<HTMLInputElement | null>(null);
  // Header overflow menu (secondary session actions).
  const [menuOpen, setMenuOpen] = useState(false);
  const menuRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!menuOpen) return;
    const onDoc = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) setMenuOpen(false);
    };
    document.addEventListener('mousedown', onDoc);
    return () => document.removeEventListener('mousedown', onDoc);
  }, [menuOpen]);
  // Aborts the in-flight chat stream (Stop button + cleanup on
  // unmount / session switch so a half-streamed turn doesn't leak).
  const abortRef = useRef<AbortController | null>(null);
  // Bounded auto-reconnect: a long run's SSE can drop client-side (browser tab
  // throttle, a proxy idle cap) even though the run keeps going server-side and
  // is fully replayable via /attach. On such a drop we re-attach instead of
  // showing "network error"; this caps the retries so a genuinely dead run
  // still surfaces the error rather than looping.
  const reconnectRef = useRef<number>(0);

  function stopRun() {
    // Tell the server to halt the run (agents + sub-agents + subprocesses)
    // FIRST, then drop the client stream.
    if (activeId !== null) chatSessionStop(activeId);
    abortRef.current?.abort();
    abortRef.current = null;
    if (timerRef.current !== null) { clearInterval(timerRef.current); timerRef.current = null; }
    setBusy(false);
    setPendingApproval(null);   // don't leave a resolvable card on a killed run
    // Optimistically mark any still-running/pending subtasks as failed so the
    // panel doesn't show perpetually-running rows before the reload settles.
    const TERMINAL = new Set(['done', 'failed', 'skipped', 'won']);
    setLiveTurn(prev => prev ? {
      ...prev,
      streaming: false,
      subtasks: prev.subtasks?.map(s =>
        TERMINAL.has(s.status) ? s : { ...s, status: 'failed' }),
    } : null);
    toast('Stopping run…');
    // The run keeps unwinding server-side (cancellation is cooperative — the
    // current LLM call must return first), and the producer persists in its
    // finally. Re-attach instead of a guessed 800ms reload: the attach tails
    // the run to its real `done` then reconciles to the persisted turn, so the
    // stopped partial is never wiped by reloading before persistence lands.
    if (activeId !== null) {
      const sid = activeId;
      setTimeout(() => attachToRun(sid), 150);
    }
  }

  // ── Kill all (force reset) ────────────────────────────────────────────────
  // Escape hatch for a wedged run: cancels every run server-side, clears the
  // gates, and force-releases the team run lock — so a new chat never sits on
  // "waiting for another team run to finish". Also clears local run state.
  async function killAll() {
    abortRef.current?.abort();
    abortRef.current = null;
    if (timerRef.current !== null) { clearInterval(timerRef.current); timerRef.current = null; }
    setBusy(false);
    setLiveTurn(prev => prev ? { ...prev, streaming: false } : null);
    setPendingApproval(null);
    try {
      const r = await chatKillAll();
      toast.success(`Reset — ${r.count} run${r.count === 1 ? '' : 's'} stopped${r.team_lock_released ? ', team lock released' : ''}`);
    } catch (e: any) {
      toast.error(`Reset failed: ${e.message}`);
    }
    if (activeId !== null) setTimeout(() => loadSession(activeId), 600);
  }

  // ── Approval gate (#1) ──────────────────────────────────────────────────────
  async function resolveApproval(decision: 'approve' | 'reject', typed?: string) {
    const p = pendingApproval;
    const note = (typed ?? approvalNote).trim();
    setPendingApproval(null);   // optimistic — run resumes server-side
    setApprovalNote('');
    if (!p || activeId === null) return;
    if (p.sessionId !== activeId) return;   // stale card from another session
    try {
      const r = await chatApi.approve(p.sessionId, decision, p.id, note || undefined);
      // The server no longer held this approval (timed out, replaced). A typed
      // change is the user's whole reply — give it back rather than drop it.
      if (r && r.resolved === false && typed) {
        if (activeIdRef.current === p.sessionId && !inputMirror.current.trim()) putComposer(typed);
        toast.error('That approval had already closed — your text is back in the box.');
      }
    } catch (e: any) {
      if (typed && activeIdRef.current === p.sessionId && !inputMirror.current.trim()) putComposer(typed);
      toast.error(`Approval failed: ${e.message}`);
    }
  }

  // A Jira/Confluence draft shown in the chat: "yes" opens the pop-up for the
  // final Approve; anything else goes back to the agent as the change to make.
  const draftInChat = pendingApproval?.stage === 'chat';
  function answerDraft(text: string) {
    if (isAffirmative(text)) {
      if (pendingApproval) confirmedDraft.current = { sid: pendingApproval.sessionId, id: pendingApproval.id };
      setPendingApproval(p => (p ? { ...p, stage: 'confirm' } : p));
    } else if (isNegative(text)) {
      resolveApproval('reject', '');
    } else {
      resolveApproval('reject', text);
    }
  }
  function replyToDraft() {
    const text = input.trim();
    if (!text) return;
    rememberInput(text);
    historyCursor.current = freshCursor();
    putComposer('');
    answerDraft(text);
  }

  // ── Checkpoints (#3) ────────────────────────────────────────────────────────
  async function openCheckpoints() {
    if (activeId === null) return;
    try {
      const res = await chatApi.checkpoints(activeId);
      setCheckpoints(res.checkpoints || []);
    } catch (e: any) {
      toast.error(`Couldn't load checkpoints: ${e.message}`);
    }
  }

  async function restoreCheckpoint(sha: string, deleteOrphans = false) {
    if (activeId === null) return;
    const msg = deleteOrphans
      ? 'FULL restore to this checkpoint? The tree is made to EXACTLY match the snapshot — files created after it are DELETED. This cannot be undone.'
      : 'Restore the workspace to this checkpoint? Tracked files revert to the snapshot; files created after it are left in place.';
    if (!window.confirm(msg)) return;
    try {
      const res = await chatApi.checkpointRestore(activeId, sha, { delete_orphans: deleteOrphans });
      if (res.ok) {
        const nLeft = res.left_in_place?.length || 0;
        const nDel = res.deleted?.length || 0;
        toast.success('Restored'
          + (nDel ? ` (${nDel} newer file(s) deleted)` : '')
          + (nLeft ? ` (${nLeft} newer file(s) left in place)` : ''));
        setCheckpoints(null);
      } else {
        toast.error(`Restore failed: ${res.error || 'unknown'}`);
      }
    } catch (e: any) {
      toast.error(`Restore failed: ${e.message}`);
    }
  }

  // ── Load sessions list ─────────────────────────────────────────────────────

  async function loadSessions(silent = false) {
    if (!silent) setSessionsLoading(true);
    try {
      const list = await chatApi.sessions(project?.path || undefined, !!project?.noRepo);
      setSessions(list);
      // Defensive prune: drop builder mappings whose session no longer exists,
      // so an orphaned entry can't later collide with a recycled id and open a
      // normal chat in builder mode.
      const _alive = new Set(list.map((s: ChatSession) => s.id));
      setBuilderBySession(prev => {
        const kept: Record<number, BuilderKind> = {};
        let changed = false;
        for (const [k, v] of Object.entries(prev)) {
          if (_alive.has(Number(k))) kept[Number(k)] = v; else changed = true;
        }
        return changed ? kept : prev;
      });
    } catch (e: any) {
      if (!silent) toast.error(`Failed to load sessions: ${e.message}`);
    } finally {
      if (!silent) setSessionsLoading(false);
    }
  }

  // ── Load a specific session's messages ────────────────────────────────────

  async function loadSession(id: number) {
    setMsgsLoading(true);
    setMessages([]);
    setLiveTurn(null);
    setMedia([]);               // reset attachments while the session loads
    setPendingApproval(null);   // don't carry a card across sessions/loads
    setPlanReady(null);         // don't let session A's plan execute in session B
    // Another session's recipe offers / scope net never show here. The same
    // session's are kept: the reload right after a turn (finishSend) would
    // otherwise drop the scope net that arrived after `done`, and the scope
    // net is not rehydrated from the stored steps.
    setRecipeOffers(prev => (prev && prev.sessionId === id ? prev : null));
    setScopeNet(prev => (prev && prev.sessionId === id ? prev : null));
    setCheckpoints(null);
    loadMedia(id);              // pull this session's attached images
    try {
      const res = await chatApi.sessionGet(id);
      // Map the server-persisted per-turn duration → elapsedSec so EVERY turn
      // (simple/plan/team) shows its time-taken after reload, not just live.
      setMessages((res.messages || []).map((m: any) =>
        m.duration_s != null && m.elapsedSec === undefined
          ? { ...m, elapsedSec: Math.max(0, Math.round(m.duration_s)) } : m));
      // M4 — rehydrate the "Approve & Execute" button if the LAST assistant
      // turn ended with an un-acted plan_ready step (persisted server-side but
      // dropped by toAgentStep). Only the last turn — older plans are stale.
      try {
        const msgs = res.messages || [];
        const lastAssistant = [...msgs].reverse().find((m: any) => m.role === 'assistant');
        const isLastTurn = msgs.length > 0 && msgs.at(-1) === lastAssistant;
        if (lastAssistant && isLastTurn) {
          const pr = (lastAssistant.steps || []).find((s: any) => s?.type === 'plan_ready');
          // FE3: skip rehydration if the user already dismissed THIS plan.
          if (pr && !getDismissedPlans(id).has(lastAssistant.id)) {
            setPlanReady({ spec: pr.spec || '', plan: pr.plan || '', msgId: lastAssistant.id });
          }
          // Recipe offers persist as `recipe_offer` steps (dropped by
          // toAgentStep: not an agent step). Rebuilt for the LAST turn only,
          // minus the verbs answered in this session; Save / Not this then
          // dismiss as they do live. The scope net is NOT rehydrated: its
          // revert is pinned to the turn's start, and the tree has moved on.
          const answered = getDismissedRecipes(id);
          const offers: RecipeOffer[] = [];
          for (const s of (lastAssistant.steps || [])) {
            if (s?.type !== 'recipe_offer') continue;
            const verb = String(s.verb || '').trim();
            const cmd = String(s.cmd || '').trim();
            if (!verb || !cmd || answered.has(verb)) continue;
            const offer = { verb, cmd, cwd: String(s.cwd || '.') };
            const at = offers.findIndex(o => o.verb === verb);
            if (at >= 0) offers[at] = offer; else offers.push(offer);
          }
          if (offers.length) setRecipeOffers({ sessionId: id, offers });
        }
      } catch { /* best-effort rehydrate — ignore */ }
    } catch (e: any) {
      toast.error(`Failed to load session: ${e.message}`);
      // Session may have been deleted; clear active
      setActiveId(null);
      try { localStorage.removeItem(lsSessionKey); } catch { /* ignore */ }
    } finally {
      setMsgsLoading(false);
    }
  }

  // ── On mount: load sessions + models; if active ID persisted, load it too ──

  useEffect(() => {
    // Fetch available chat model options (non-blocking; failures are silent)
    chatApi.chatModels().then(async resp => {
      setChatProvider(resp.provider || '');
      const models = resp.models || [];
      // Keep an entry an open chat added for its own pick (another server's
      // model is not in this list): its <select> value must stay an option.
      setModelOptions(prev => [
        ...prev.filter(p => !models.some((m: ChatModelEntry) => m.id === p.id)), ...models]);

      // The model you picked stays picked until you change it. This used to
      // switch to the first model in the list — and SAVE that — whenever the
      // chosen one was not reported as loaded at the moment the page opened
      // (not loaded yet, a slow or unreachable model server, a model on a
      // second endpoint). Every visit could silently undo the choice. Now the
      // saved choice is kept and the dot beside the picker shows its state.
      const saved = resp.current || '';
      if (saved && !models.some((m: ChatModelEntry) => m.id === saved)) {
        // Keep it selectable even when the server did not list it this time.
        setModelOptions(prev => prev.some(o => o.id === saved) ? prev
          : [{ id: saved, label: saved, active: false } as ChatModelEntry, ...prev]);
      }
      setGlobalModel(saved);
      // An open chat shows its own model (loaded per chat, below).
      if (activeIdRef.current === null) {
        setSelectedModel(prev => pickChatModel(saved, models, prev));
        setModelActive(saved ? (resp.current_active ?? true) : (models[0]?.active ?? true));
      }
    }).catch(() => { /* backend may not have the endpoint yet — ignore */ });

    chatApi.orchestratorModel().then(r => {
      setOrchModel(r.model || '');
      setOrchOptions(r.models || []);
    }).catch(() => { /* endpoint optional — ignore */ });

    loadSessions().then(() => {
      // sessions loaded; if there's an activeId, load it — then re-attach to
      // any run still in flight server-side (navigated away mid-run + back).
      if (activeId !== null) {
        loadSession(activeId).then(() => attachToRun(activeId));
      }
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Persist active session id
  useEffect(() => {
    try {
      if (activeId !== null) {
        localStorage.setItem(lsSessionKey, String(activeId));
      } else {
        localStorage.removeItem(lsSessionKey);
      }
    } catch { /* ignore */ }
  }, [activeId]);

  // Persist chat mode
  useEffect(() => {
    try { localStorage.setItem(LS_MODE_KEY, chatMode); } catch { /* ignore */ }
  }, [chatMode]);

  // Follow new messages / live turn updates to the end — only while the
  // reader has not scrolled up.
  function noteLogPosition(el: HTMLDivElement) {
    const f = followRef.current;
    f.stick = followAfterScroll(f.stick, f.el === el ? f.top : null,
                                el.scrollTop, el.scrollHeight, el.clientHeight);
    f.el = el;
    f.top = el.scrollTop;
  }

  useEffect(() => {
    const f = followRef.current;
    if (f.sid !== activeId) { f.sid = activeId; f.stick = true; }   // another chat opens at its end
    const el = logRef.current;
    if (!el) { f.el = null; return; }   // loading: what comes back counts as rebuilt
    if (f.el !== el) {
      // The log was rebuilt (it reloads when a turn ends): put a reader who
      // had scrolled up back where they were.
      if (!f.stick) el.scrollTop = f.top;
      f.el = el;
      f.top = el.scrollTop;
    } else {
      // A move the reader made since the last scroll event still counts.
      noteLogPosition(el);
    }
    // A jump, not a glide: while a glide runs the browser drops the reader's
    // own scrolling, and text that streams in would restart it without end.
    if (f.stick) { el.scrollTop = el.scrollHeight; f.top = el.scrollTop; }
  }, [messages, liveTurn, msgsLoading, activeId]);

  function onLogScroll(e: React.UIEvent<HTMLDivElement>) {
    if (e.target !== e.currentTarget) return;   // a scrolling block inside the log
    // Left over from before the log was rebuilt: the effect has not placed it yet.
    if (followRef.current.el !== e.currentTarget) return;
    noteLogPosition(e.currentTarget);
  }

  // Focus rename input when rename starts
  useEffect(() => {
    if (renaming) {
      setTimeout(() => renameInputRef.current?.focus(), 30);
    }
  }, [renaming]);

  // Cleanup timer interval on unmount to prevent leaks
  useEffect(() => {
    return () => {
      if (timerRef.current !== null) {
        clearInterval(timerRef.current);
        timerRef.current = null;
      }
    };
  }, []);

  // Abort the in-flight stream when leaving the Chat view (navigate away).
  useEffect(() => () => { abortRef.current?.abort(); }, []);

  // ── Select a session ──────────────────────────────────────────────────────

  // A temporary chat is deleted the moment it is left: switching to another
  // chat, starting a new one, End, or closing the page. Its side tasks are part
  // of it: moving between the chat and its tasks is not leaving it.
  // The temporary chat that leaving ``id`` for ``going`` ends, or null.
  function temporaryLeft(id: number | null, going?: number | null): number | null {
    if (id === null) return null;
    const s = sessionsRef.current.find(x => x.id === id);
    if (!s?.temporary) return null;
    const root = s.parent_id ?? id;
    if (going != null && (going === root
        || sessionsRef.current.find(x => x.id === going)?.parent_id === root)) return null;
    return root;
  }

  function confirmLeaveTemporary(): boolean {
    return window.confirm('Leave this temporary chat? It will be deleted — nothing of it is kept.');
  }

  function discardTemporary(root: number) {
    chatSessionStop(root);
    for (const k of sessionsRef.current) if (k.parent_id === root) chatSessionStop(k.id);
    chatApi.temporaryDiscard(root);           // its side tasks go with it
    setSessions(prev => prev.filter(x => x.id !== root && x.parent_id !== root));
  }

  // False when the user chose to stay.
  function leaveTemporary(id: number | null, going?: number | null, ask = false): boolean {
    const root = temporaryLeft(id, going);
    if (root === null) return true;
    if (ask && !confirmLeaveTemporary()) return false;
    discardTemporary(root);
    return true;
  }

  function endTemporary(id: number) {
    abortRef.current?.abort();
    abortRef.current = null;
    leaveTemporary(id);
    setActiveId(null);
    activeIdRef.current = null;
    setMessages([]);
    setLiveTurn(null);
    setBusy(false);
    toast.success('Temporary chat ended — nothing of it was kept.');
  }

  function selectSession(id: number) {
    if (id === activeId) return;
    if (!leaveTemporary(activeIdRef.current, id, true)) return;
    abortRef.current?.abort();   // drop any in-flight stream on the old session
    abortRef.current = null;
    if (timerRef.current) { clearInterval(timerRef.current); timerRef.current = null; }
    setActiveId(id);
    activeIdRef.current = id;     // sync immediately so attachToRun's guard is right
    setLiveTurn(null);
    setBusy(false);
    // Load history, then re-attach to any run still in flight for this session
    // so switching back to it resumes the live progress instead of losing it.
    loadSession(id).then(() => attachToRun(id));
  }

  // ── Create a new session ──────────────────────────────────────────────────

  async function createSession(cwd?: string, temporary = false): Promise<number | null> {
    try {
      // Asked first, deleted only once the new chat exists (a failed create
      // leaves the user where they were).
      const left = temporaryLeft(activeIdRef.current);
      if (left !== null && !confirmLeaveTemporary()) return null;
      const where = cwd ?? (project?.path || undefined);
      const session = await chatApi.sessionCreate({ ...(where ? { cwd: where } : {}),
                                                    ...(temporary ? { temporary: true } : {}) });
      if (left !== null) discardTemporary(left);
      setSessions(prev => [session, ...prev]);
      abortRef.current?.abort();   // drop any stream still tied to the old session
      abortRef.current = null;
      setActiveId(session.id);
      activeIdRef.current = session.id;
      setMessages([]);
      setLiveTurn(null);
      setMedia([]);                // fresh chat → no attachments yet
      setBusy(false);              // a fresh chat is never mid-run
      setPendingApproval(null);
      return session.id;
    } catch (e: any) {
      toast.error(`Failed to create session: ${e.message}`);
      return null;
    }
  }

  // Other chats with a run going: keep their dots current, and say so when one
  // of them works in the SAME folder as this chat (two agents editing one tree).
  const otherRunning = sessions.filter(s => s.running && s.id !== activeId && !s.parent_id);
  // A chat busy only in the background (a watch, a scheduled run) keeps the
  // list polled too, so its dot goes out when that work ends.
  const otherBusy = otherRunning.length
    + sessions.filter(s => !s.running && s.background && s.id !== activeId && !s.parent_id).length;
  useEffect(() => {
    if (otherBusy === 0) return;
    const h = setInterval(() => loadSessions(true), 4000);
    return () => clearInterval(h);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [otherBusy]);
  const sameFolderRunning = (() => {
    const mine = (sessions.find(s => s.id === activeId)?.cwd || '').replace(/\/+$/, '');
    if (!mine) return 0;
    return otherRunning.filter(s => (s.cwd || '').replace(/\/+$/, '') === mine).length;
  })();

  // A message typed just as the run ended: sent when the chat is idle again.
  const queuedSendRef = useRef<string>('');
  useEffect(() => {
    if (busy || !queuedSendRef.current) return;
    const q = queuedSendRef.current;
    queuedSendRef.current = '';
    send(q);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [busy]);

  // ── A command the last answer left running ────────────────────────────────
  // When it finishes its result is posted to the chat, and the server may
  // start a turn by itself (the agent carries on). Nobody sent anything from
  // this page, so while the last answer says a command is still running the
  // page looks for both: a run to attach to, and the post to show. It stops a
  // little after the command is gone, and after an hour at most.
  const lastText = messages.length ? String(messages[messages.length - 1].content || '') : '';
  const leftRunning = !busy && activeId !== null
    && lastText.includes('Still running in the background');
  useEffect(() => {
    if (!leftRunning) return;
    const sid = activeIdRef.current;
    const until = Date.now() + 60 * 60 * 1000;
    let asking = false;
    let goneFor = 0;                  // polls since the command was last seen
    const h = setInterval(async () => {
      if (Date.now() > until) { clearInterval(h); return; }
      if (asking || sid === null || activeIdRef.current !== sid || busyRef.current) return;
      asking = true;
      try {
        const st = await chatSideTasks(sid);
        if (activeIdRef.current !== sid || busyRef.current) return;
        if (st.running) {
          clearInterval(h);
          loadSession(sid).then(() => {
            if (activeIdRef.current === sid && !busyRef.current) attachToRun(sid);
          });
          return;
        }
        if ((st.bg_running ?? 1) > 0) { goneFor = 0; return; }
        goneFor += 1;
        // Gone and no run after a few looks: show what was posted, and stop.
        if (goneFor >= 4) { clearInterval(h); loadSession(sid); }
      } catch { /* a failed poll: try again at the next one */ }
      finally { asking = false; }
    }, 5000);
    return () => clearInterval(h);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [leftRunning, activeId]);

  // ── Lost-signal check ─────────────────────────────────────────────────────
  // The server sends a heartbeat every 10 s even when the run is silent. If
  // NOTHING arrives for LOST_SIGNAL_S the stream itself is dead (proxy drop,
  // server restart) and the timer would count over nothing. Ask the server:
  // a run that is gone is closed here; one that is alive is re-attached.
  const lastSignalRef = useRef<number>(Date.now());
  useEffect(() => {
    if (!busy) return;
    lastSignalRef.current = Date.now();
    // A tab in the background, a locked screen or a sleeping laptop throttles
    // or freezes this page: no timer runs and no stream chunk is read, so on
    // wake-up the last signal looks minutes old while the run went on fine on
    // the server. Silence measured across such a pause is not silence of the
    // stream — start the window again and let the buffered events arrive.
    let lastTick = Date.now();
    const freshWindow = () => { lastSignalRef.current = Date.now(); lastTick = Date.now(); };
    const onVisible = () => { if (document.visibilityState === 'visible') freshWindow(); };
    document.addEventListener('visibilitychange', onVisible);
    document.addEventListener('resume', freshWindow);
    window.addEventListener('online', freshWindow);
    window.addEventListener('pageshow', freshWindow);
    const h = setInterval(async () => {
      const now = Date.now();
      const paused = now - lastTick > 15000;        // the tick ran ≥3× late
      lastTick = now;
      if (paused || document.visibilityState === 'hidden') {
        // Hidden: the server keeps running the turn either way; nothing to
        // decide until the page is looked at again.
        if (paused) lastSignalRef.current = now;
        return;
      }
      const sid = activeIdRef.current;
      const silent = (now - lastSignalRef.current) / 1000;
      if (sid === null || silent < LOST_SIGNAL_S) return;
      lastSignalRef.current = now;                  // one check per window
      try {
        const st = await chatSideTasks(sid);
        if (activeIdRef.current !== sid) return;
        abortRef.current?.abort();
        abortRef.current = null;
        if (timerRef.current) { clearInterval(timerRef.current); timerRef.current = null; }
        setBusy(false);
        busyRef.current = false;
        if (st.running) {
          attachToRun(sid);                         // alive: pick the stream back up
        } else {
          setLiveTurn(null);
          await loadSession(sid);
          toast('That run had already ended — the chat was reloaded.');
        }
      } catch {
        // The server did not answer either: only now is it "no signal".
        // Try again next window.
        setLiveTurn(prev => prev ? { ...prev, quiet: { seconds: Math.round(silent), phase: '', lost: true } } : prev);
      }
    }, 5000);
    return () => {
      clearInterval(h);
      document.removeEventListener('visibilitychange', onVisible);
      document.removeEventListener('resume', freshWindow);
      window.removeEventListener('online', freshWindow);
      window.removeEventListener('pageshow', freshWindow);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [busy]);

  // ── Side tasks: other agent runs beside this chat ─────────────────────────
  const [sideTasks, setSideTasks] = useState<SideTask[]>([]);
  const [sideLimit, setSideLimit] = useState(1);
  const postedRef = useRef<Set<number>>(new Set());
  // The chat a family of tasks hangs off: the parent when a task is open.
  const familyId = (() => {
    if (activeId === null) return null;
    const cur = sessions.find(s => s.id === activeId);
    return cur?.parent_id ?? activeId;
  })();
  const familyIdRef = useRef<number | null>(familyId);
  useEffect(() => { familyIdRef.current = familyId; }, [familyId]);

  // This chat's own git worktree: its branch, and merging it back.
  const [worktree, setWorktree] = useState<ChatWorktree | null>(null);
  const [merging, setMerging] = useState(false);
  function loadWorktree() {
    const fid = familyIdRef.current;
    if (fid === null) { setWorktree(null); return; }
    chatApi.worktree(fid).then(w => { if (familyIdRef.current === fid) setWorktree(w); })
      .catch(() => { /* older server: no worktree chip */ });
  }
  useEffect(() => { loadWorktree(); /* eslint-disable-next-line react-hooks/exhaustive-deps */ }, [familyId]);
  // A turn just ended: its edits were committed to the branch.
  useEffect(() => { if (!busy) loadWorktree(); /* eslint-disable-next-line react-hooks/exhaustive-deps */ }, [busy]);
  async function mergeWorktree() {
    const fid = familyIdRef.current;
    if (fid === null || merging) return;
    setMerging(true);
    try {
      const r = await chatApi.worktreeMerge(fid);
      if (r.ok) toast.success(r.message); else toast.warning(r.message);
      loadWorktree();
    } catch (e: any) {
      toast.error(`Merge failed: ${e.message}`);
    } finally { setMerging(false); }
  }


  async function loadSideTasks() {
    const fid = familyIdRef.current;
    if (fid === null) { setSideTasks([]); return; }
    try {
      const r = await chatSideTasks(fid);
      if (familyIdRef.current !== fid) return;
      setSideTasks(r.tasks);
      setSideLimit(r.limit);
      // A task's answer was just added to the main chat: show it.
      const newlyPosted = r.tasks.filter(t => t.posted && (t.state === 'done' || t.state === 'stopped')
        && !postedRef.current.has(t.id));
      r.tasks.forEach(t => { if (t.posted) postedRef.current.add(t.id); });
      if (newlyPosted.length && activeIdRef.current === fid && !busyRef.current) {
        loadSession(fid);
      }
    } catch { /* the strip is a view; a failed poll just keeps the last one */ }
  }

  useEffect(() => {
    postedRef.current = new Set();
    setSideTasks([]);
    if (familyId === null) return;
    // Seed "already posted" so opening a chat does not reload for old results.
    chatSideTasks(familyId).then(r => {
      r.tasks.forEach(t => { if (t.posted) postedRef.current.add(t.id); });
      if (familyIdRef.current === familyId) { setSideTasks(r.tasks); setSideLimit(r.limit); }
    }).catch(() => { /* ignore */ });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [familyId]);

  const sideActive = sideTasks.some(t => t.state === 'queued' || t.state === 'running'
    || !t.posted);
  useEffect(() => {
    if (!sideActive) return;
    const h = setInterval(loadSideTasks, 3000);
    return () => clearInterval(h);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sideActive, familyId]);
  // A turn just ended: queued tasks may have started, results may have landed.
  useEffect(() => {
    if (!busy && sideTasks.length) loadSideTasks();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [busy]);

  async function removeSideTask(id: number) {
    try {
      await chatApi.sessionDelete(id);
      if (activeIdRef.current === id && familyIdRef.current !== null) selectSession(familyIdRef.current);
      setSessions(prev => prev.filter(x => x.id !== id));
      loadSideTasks();
    } catch (e: any) { toast.error(`Could not remove the task: ${e.message}`); }
  }

  async function toggleLearn(sess: ChatSession) {
    try {
      const updated = await chatApi.sessionLearn(sess.id, sess.learn === false);
      setSessions(prev => prev.map(x => x.id === sess.id ? { ...x, learn: updated.learn } : x));
    } catch (e: any) {
      toast.error(`Could not change learning: ${e.message}`);
    }
  }

  async function handleNewChat() {
    await createSession();
    setTimeout(() => textareaRef.current?.focus(), 50);
  }

  // ── Delete a session ──────────────────────────────────────────────────────

  async function deleteSession(id: number) {
    if (!window.confirm('Delete this conversation?')) return;
    // Stop any run still in flight for this session before deleting it —
    // otherwise the background producer keeps running and persists against a
    // deleted session id. Stop server-side + drop our stream if it's active.
    chatSessionStop(id);
    if (activeId === id) { abortRef.current?.abort(); abortRef.current = null; }
    try {
      await chatApi.sessionDelete(id);
      setSessions(prev => prev.filter(s => s.id !== id));
      // Drop any builder mapping for this id — else a future reset recycles the
      // id and a fresh NORMAL chat would inherit this builder mode (job/rule/…).
      setBuilderBySession(prev => {
        if (!(id in prev)) return prev;
        const n = { ...prev }; delete n[id]; return n;
      });
      if (activeId === id) {
        setActiveId(null);
        activeIdRef.current = null;
        setMessages([]);
        setLiveTurn(null);
        setBusy(false);
      }
    } catch (e: any) {
      toast.error(`Delete failed: ${e.message}`);
    }
  }

  // ── Rename a session ──────────────────────────────────────────────────────

  function startRename(session: ChatSession, e: React.MouseEvent) {
    e.stopPropagation();
    setRenaming({ id: session.id, value: session.title });
  }

  async function commitRename() {
    if (!renaming) return;
    const trimmed = renaming.value.trim();
    setRenaming(null);
    if (!trimmed) return;
    // Find current title to check if changed
    const current = sessions.find(s => s.id === renaming.id);
    if (current?.title === trimmed) return;
    try {
      const updated = await chatApi.sessionRename(renaming.id, trimmed);
      setSessions(prev => prev.map(s => s.id === renaming.id ? { ...s, title: updated.title } : s));
    } catch (e: any) {
      toast.error(`Rename failed: ${e.message}`);
    }
  }

  // Schedule a textarea refocus on the next tick. Named helper so the SSE
  // reducer callback isn't a deeply-nested inline function.
  const refocusSoon = () => setTimeout(() => textareaRef.current?.focus(), 30);

  function onRenameKey(e: React.KeyboardEvent<HTMLInputElement>) {
    if (e.key === 'Enter') { e.preventDefault(); commitRename(); }
    if (e.key === 'Escape') { setRenaming(null); }
  }

  // Re-attach handshake (first event from /attach): if a run is live, bring
  // the view back into the streaming state — busy spinner, a live turn for
  // the replayed events to populate, and the elapsed timer seeded from the
  // run's TRUE start so the duration is continuous (not reset).
  function handleAttached(evt: any) {
    if (!evt.running) return;
    setBusy(true);
    // The replay re-streams the in-flight call from its reset: a partial left
    // from before the drop would otherwise be kept as a stray step.
    setLiveTurn(prev => prev
      ? { ...prev, streamText: '', draft: '' }
      : { role: 'assistant', text: '', steps: [], streaming: true });
    sendStartRef.current = evt.started_at ? evt.started_at * 1000 : Date.now();
    setElapsedSec(Math.max(0, Math.floor((Date.now() - sendStartRef.current) / 1000)));
    if (timerRef.current !== null) clearInterval(timerRef.current);
    timerRef.current = setInterval(() => {
      setElapsedSec(Math.floor((Date.now() - sendStartRef.current) / 1000));
    }, 1000);
  }

  // Inline "pill" events that only mutate the live turn (expired gate,
  // auto-approved audit, usage meter, captured rule/memory). Returns whether
  // the event was one of these (so applyEvent can stop).
  function handlePillEvent(evt: any): boolean {
    if (evt.type === 'approval_expired') {   // M4: gate timed out while away
      setPendingApproval(null);
      guardedUpdate(setLiveTurn, prev => appendSystemThought(prev,
        `⏲ approval for ${evt.name} expired — action was not run`));
      return true;
    }
    if (evt.type === 'auto_approved') {       // M5: captured-flag auto-approve
      guardedUpdate(setLiveTurn, prev => appendSystemThought(prev, autoApprovedText(evt)));
      return true;
    }
    if (evt.type === 'usage') {               // M3: context-window usage
      guardedUpdate(setLiveTurn, prev => mergeUsage(prev, evt));
      return true;
    }
    if (evt.type === 'captured') {            // deterministic capture pass pill
      guardedUpdate(setLiveTurn, prev => appendCaptured(prev, evt));
      return true;
    }
    return false;
  }

  // ── SSE stream pump (shared by send + reattach) ───────────────────────────
  // Reads the SSE body to completion, applying each event to the live turn.
  // Used both by a fresh `send` and by `attachToRun` (resume after navigating
  // away and back) — so a re-attached run renders identically to a live one.
  async function pumpStream(res: Response, sessionId: number): Promise<void> {
    const reader = res.body!.getReader();
    const decoder = new TextDecoder('utf-8');
    let buffer = '';

    function applyEvent(raw: string) {
      const line = raw.startsWith('data: ') ? raw.slice(6) : raw;
      if (!line.trim()) return;
      let evt: any;
      try { evt = JSON.parse(line); } catch { return; }

      lastSignalRef.current = Date.now();
      // Heartbeat — keeps the SSE connection warm on a slow model. It also
      // carries how long the run has been quiet and what it is doing, so a
      // silent stretch reads as "waiting for the model · 40s", not a bare timer.
      if (evt.type === 'ping') {
        const seconds = Number(evt.quiet_s) || 0;
        if (seconds >= QUIET_SHOW_S) {
          setLiveTurn(prev => prev ? { ...prev, quiet: { seconds, phase: String(evt.phase || '') } } : prev);
        }
        return;
      }
      setLiveTurn(prev => (prev && prev.quiet) ? { ...prev, quiet: undefined } : prev);
      if (evt.type === 'attached') { handleAttached(evt); return; }

      // Approval gate (#1): the run is blocked server-side; surface the action
      // + diff so the user can Approve/Reject. Cleared when the next
      // tool/message event arrives (the run resumed).
      if (evt.type === 'approval') {
        const said = confirmedDraft.current;
        const stage = !previewInChatFirst(evt.name, evt.preview)
          || (said?.sid === sessionId && said.id === evt.id) ? 'confirm' : 'chat';
        setPendingApproval({ id: evt.id, sessionId, name: evt.name, args: evt.args || {}, reason: evt.reason, preview: evt.preview,
                             stage });
        return;
      }
      // A note said beside the run (supplementary) does not mean it resumed.
      // A draft being read in the chat can sit open for minutes while other
      // subtasks of the run keep streaming: only its own tool call, or the run
      // ending, closes it.
      if (evt.type === 'tool' || (evt.type === 'message' && !evt.supplementary)) {
        setPendingApproval(prev => (prev?.stage === 'chat' && !(evt.type === 'tool' && evt.name === prev.name)
          ? prev : null));
      }
      if (evt.type === 'done' || evt.type === 'stopped') {
        setPendingApproval(prev => (prev?.stage === 'chat' ? null : prev));
      }

      // The predicted next step, emitted after the reply it follows. Held in
      // its own slot rather than folded into the message: it is about the turn
      // that just ended, and it is cleared the moment a new one starts.
      if (evt.type === 'suggestion') {
        // A turn the user did not start never auto-acts: one hop from a human,
        // never a loop of the assistant answering itself.
        const chained = fromSuggestion.current;
        setSuggestion({
          id: evt.id, action: evt.action, tool: evt.tool || '',
          confidence: evt.confidence, rationale: evt.rationale || '',
          verdict: chained ? 'OFFER' : evt.verdict,
        });
        return;
      }

      // A command family the project has no recipe for yet — offered after
      // the reply, zero or more per turn. Same verb twice keeps the latest.
      if (evt.type === 'recipe_offer') {
        const verb = String(evt.verb || '').trim();
        const cmd = String(evt.cmd || '').trim();
        if (!verb || !cmd) return;
        const offer: RecipeOffer = { verb, cmd, cwd: String(evt.cwd || '.') };
        setRecipeOffers(prev => {
          const kept = (prev && prev.sessionId === sessionId) ? prev.offers.filter(o => o.verb !== verb) : [];
          return { sessionId, offers: [...kept, offer] };
        });
        return;
      }

      // Files the agent changed that no requested item claimed — at most one
      // per turn; an empty net is no net.
      if (evt.type === 'scope_net') {
        const paths = Array.isArray(evt.paths) ? evt.paths.map(String).filter(Boolean) : [];
        if (!paths.length) { setScopeNet(null); return; }
        setScopeNet({ sessionId, net: { paths, head0: typeof evt.head0 === 'string' && evt.head0 ? evt.head0 : null } });
        return;
      }

      // Plan ready (Gap B): a plan-mode run produced an approvable spec.
      if (evt.type === 'plan_ready') {
        setPlanReady({ spec: evt.spec || '', plan: evt.plan || '' });
        return;
      }

      // Builder finalized (job/skill/workflow/rule created): drop this session's
      // builder mode so the NEXT message is a normal chat, not another interview.
      if (evt.type === 'builder_done') {
        if (activeIdRef.current !== null) clearBuilderForSession(activeIdRef.current);
        return;
      }

      if (handlePillEvent(evt)) return;

      setLiveTurn(prev => reduceTurn(prev, evt, refocusSoon));
    }

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split('\n\n');
      buffer = parts.pop() ?? '';
      for (const part of parts) {
        if (part.trim()) dispatchSSEBlock(part, applyEvent);
      }
    }

    // Flush remaining buffer
    if (buffer.trim()) dispatchSSEBlock(buffer, applyEvent);
  }

  // ── Re-attach to a run still in flight on the server ──────────────────────
  // When the user navigates away from Chat and returns (or reloads), the run
  // keeps executing server-side (it's on a background thread now). This probes
  // for a live run and, if found, resumes streaming its progress so nothing is
  // lost. No-op when nothing is in flight.
  async function attachToRun(sessionId: number) {
    if (busyRef.current) return;   // our own send is already streaming this session
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    try {
      const res = await fetch(chatSessionAttachURL(sessionId), { signal: ctrl.signal });
      if (!res.ok || !res.body) return;
      await pumpStream(res, sessionId);
      // If a run was live, the pump set busy/liveTurn via the `attached`
      // handler. Reconcile to the now-persisted turn (mirrors send()'s tail).
      // Only when WE are still the active stream (a send() that superseded this
      // attach owns abortRef now) AND still on this session — otherwise we'd
      // stomp the newer run or a switched-to session.
      if (abortRef.current === ctrl && activeIdRef.current === sessionId) {
        reconnectRef.current = 0;   // resumed + reconciled — reset the budget
        if (timerRef.current !== null) { clearInterval(timerRef.current); timerRef.current = null; }
        await loadSession(sessionId);
        setLiveTurn(null);
        loadSessions(true);
      }
    } catch (e: any) {
      // Abort (navigated away / session switch / superseded by send) is
      // expected — not an error. A mid-stream drop of a run that's still live
      // server-side is retried (bounded) so a flaky connection resumes rather
      // than leaving a spinner that never resolves.
      if (e?.name !== 'AbortError' && abortRef.current === ctrl
          && activeIdRef.current === sessionId && reconnectRef.current < 3) {
        reconnectRef.current += 1;
        setTimeout(() => { if (activeIdRef.current === sessionId) attachToRun(sessionId); }, 900);
      }
    } finally {
      // Only clear shared state if this attach is still the active stream — a
      // send() that took over must not have its busy/abortRef cleared by us.
      if (abortRef.current === ctrl) {
        abortRef.current = null;
        if (activeIdRef.current === sessionId) setBusy(false);
      }
    }
  }

  // ── SSE streaming send ────────────────────────────────────────────────────

  async function send(overrideContent?: string, overrideMode?: ChatMode,
                      opts?: { resume?: boolean; singleAgent?: boolean }) {
    const q = (overrideContent ?? input).trim();
    if (!q || busy) return;
    followRef.current.stick = true;   // your own message is shown where it lands
    // A suggestion is about the turn that just ended. Leaving it under a new
    // question is worse than showing none at all.
    setSuggestion(null);
    // ... and so are the recipe offers and the scope net: they are about the
    // files and commands of the turn that just ended, not the one starting.
    setRecipeOffers(null);
    setScopeNet(null);
    // Only a send the chip made counts as chained; a send the user typed does
    // not, so typing after an auto-action restores normal behaviour.
    fromSuggestion.current = sentFromSuggestion.current;
    sentFromSuggestion.current = false;
    // Abort any in-flight attach probe on this session first — an unresolved
    // attach (kicked off by mount/selectSession) would otherwise keep its fetch
    // alive and, on resolve, run its finally (setBusy(false) + loadSession +
    // clear liveTurn) and stomp this fresh send mid-stream.
    abortRef.current?.abort();
    abortRef.current = null;
    // A fresh run supersedes any pending plan-approval (Gap B).
    setPlanReady(null);
    // ... and a closed task list: the new turn's list is a new list, even
    // when its slugs and statuses come to read the same.
    setDismissedDock('');
    if (overrideContent === undefined) {
      rememberInput(q);                 // typed by you: ↑ brings it back
      historyCursor.current = freshCursor();
      putComposer('');
    }
    const runMode: ChatMode = overrideMode ?? chatMode;
    setActiveRunMode(runMode);   // remember it so canSteer can disable for team
    // Edit-and-resend: consume the pending "editing from" marker for this send.
    const editFrom = editingFrom;
    setEditingFrom(null);
    // When replacing an earlier turn, drop the now-stale messages locally so the
    // optimistic append doesn't show duplicates before the server truncation.
    if (editFrom != null) {
      setMessages(prev => {
        const idx = prev.findIndex(m => m.id === editFrom);
        return idx >= 0 ? prev.slice(0, idx) : prev;
      });
    }

    // Ensure we have a session
    let sessionId = activeId;
    if (sessionId === null) {
      const newId = await createSession();
      if (newId === null) return;
      sessionId = newId;
    }
    // A reply or retry while the approved plan is being carried out stays on
    // this agent. Choosing Plan or Team again ends that.
    const carryPlan = !opts?.singleAgent && runMode === 'simple'
      && lastTurnWasApprovedPlan(sessionId);
    if (carryPlan) opts = { ...opts, singleAgent: true };
    rememberSingleAgentTurn(sessionId, !!opts?.singleAgent);

    // Optimistically append user message
    const optimisticUser: ChatMsg = {
      id: -(Date.now()), // placeholder, negative to distinguish
      role: 'user',
      content: q,
      steps: [],
      created_at: new Date().toISOString(),
    };
    setMessages(prev => [...prev, optimisticUser]);

    // Start live assistant turn
    const initialLive: LiveTurn = { role: 'assistant', text: '', steps: [], streaming: true };
    setLiveTurn(initialLive);
    setBusy(true);

    // Start elapsed timer
    sendStartRef.current = Date.now();
    setElapsedSec(0);
    if (timerRef.current !== null) clearInterval(timerRef.current);
    timerRef.current = setInterval(() => {
      setElapsedSec(Math.floor((Date.now() - sendStartRef.current) / 1000));
    }, 1000);

    const isFirstMessage = messages.length === 0;

    // Builder flow for this session (if any): sent on EVERY message; the backend
    // ignores team/plan and forces a single-agent interview when `builder` is set.
    const builder = sessionId != null ? builderBySession[sessionId] : undefined;

    const ctrl = new AbortController();
    abortRef.current = ctrl;
    // True once the run's SSE has opened (POST returned ok). A failure AFTER
    // this is a mid-stream drop of a run that's alive server-side → reattach.
    // A failure BEFORE (a non-ok POST) is a real start error → show it.
    let streamOpened = false;

    // Success tail: freeze the timer, reconcile to persisted messages, refresh
    // the sidebar (auto-title on the first message lands from another thread).
    async function finishSend() {
      if (timerRef.current !== null) {
        clearInterval(timerRef.current);
        timerRef.current = null;
      }
      const finalElapsed = Math.max(0, Math.round((Date.now() - sendStartRef.current) / 1000));
      setElapsedSec(finalElapsed);
      setLiveTurn(prev => prev ? { ...prev, streaming: false, elapsedSec: finalElapsed } : null);
      if (sessionId != null) await loadSession(sessionId);
      // The server stores duration_s, and loadSession maps it. If that write
      // hasn't landed, keep the timer we already measured — including a turn
      // that stopped to ask a question.
      setMessages(prev => {
        const next = [...prev];
        for (let i = next.length - 1; i >= 0; i--) {
          if (next[i].role !== 'assistant') continue;
          if (next[i].elapsedSec == null)
            next[i] = { ...next[i], elapsedSec: finalElapsed };
          break;
        }
        return next;
      });
      setLiveTurn(null);
      if (isFirstMessage) {
        await loadSessions(true);
        setTimeout(() => loadSessions(true), 3000);
      } else {
        loadSessions(true);
      }
    }

    // Failure tail: Stop/navigate is not an error; a mid-stream drop of a still
    // live run re-attaches (bounded); anything else renders a persistent error.
    function handleSendError(e: any) {
      if (timerRef.current !== null) {
        clearInterval(timerRef.current);
        timerRef.current = null;
      }
      if (e?.name === 'AbortError') {
        setLiveTurn(prev => prev ? { ...prev, streaming: false } : null);
        return;
      }
      if (streamOpened && sessionId != null && reconnectRef.current < 3) {
        // The SSE dropped mid-run but the run is alive + replayable server-side.
        // Re-attach instead of surfacing a spurious "network error". Done after
        // this function's finally (which clears busy/abortRef) so attachToRun's
        // busy guard passes.
        reconnectRef.current += 1;
        setLiveTurn(prev => prev ? { ...prev, streaming: true } : prev);
        setTimeout(() => { if (activeIdRef.current === sessionId) attachToRun(sessionId); }, 900);
        return;
      }
      reconnectRef.current = 0;
      const finalElapsed = Math.max(0, Math.round((Date.now() - sendStartRef.current) / 1000));
      setElapsedSec(finalElapsed);
      // Render a PERSISTENT error turn — even when the failure happened before
      // any stream event created a live turn (e.g. a non-ok POST), so the error
      // stays on screen instead of only flashing in a toast.
      const errText = `Agent error: ${e.message}`;
      setLiveTurn(prev => prev
        ? { ...prev, text: errText, streaming: false, elapsedSec: finalElapsed }
        : { role: 'assistant', text: errText, steps: [], streaming: false, elapsedSec: finalElapsed });
      toast.error(`Agent failed: ${e.message}`);
    }

    try {
      const res = await fetch(chatSessionMessageURL(sessionId), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(buildSendPayload(q, runMode, builder, editFrom, opts, reviewEdits, keepGoing, contextMode)),
        signal: ctrl.signal,
      });
      await raiseForStatus(res);
      streamOpened = true;
      await pumpStream(res, sessionId);
      reconnectRef.current = 0;   // clean completion — reset the retry budget
      await finishSend();
    } catch (e: any) {
      handleSendError(e);
    } finally {
      abortRef.current = null;
      setBusy(false);
      textareaRef.current?.focus();
    }

  }

  // ── Mid-run steering (Gap A) ───────────────────────────────────────────────
  // While a run is streaming, the Enter/Send action injects guidance into the
  // LIVE run (queued + folded in at the agent's next step) instead of opening
  // a new turn. The server echoes a role:'steer' thought when it's applied.
  // A message typed while the run is going goes to that run: the agent reads
  // it at its next step and decides what it means. The "Side task" button is
  // the explicit action that starts a second agent run beside this one.
  async function steer(as: 'auto' | 'task' | 'steer' = 'auto') {
    const q = input.trim();
    // FE2: never steer a gated run (resolve the approval first).
    // FE6: ignore re-entry while a steer POST is already in flight.
    if (!q || !busy || activeId === null || pendingApproval || steering) return;
    rememberInput(q);
    historyCursor.current = freshCursor();
    setSteering(true);
    followRef.current.stick = true;   // your own message is shown where it lands
    putComposer('');
    try {
      let r: any;
      try {
        r = await chatSideMessage(activeId, q, chatMode, as);
      } catch {
        r = { action: 'steer', queued: false };
      }
      if (r.action === 'status') {
        // Answered from the run itself, at once; nothing was queued or started.
        // The server puts the answer in the run's stream and the saved turn
        // (r.noted); the page holds it itself only when that did not happen.
        if (!r.noted) setLiveTurn(prev => prev ? { ...prev, status: { question: q, text: r.text } } : prev);
      } else if (r.action === 'task') {
        const why = r.auto ? 'Separate from the running task — ' : '';
        toast(r.task.state === 'running'
          ? `${why}started as a side task in parallel — this run keeps going`
          : r.single_slot
            ? `${why}queued as a side task — the model server runs one request at a time, so it starts when this run ends`
            : `${why}queued as a side task — starts when it will not disturb the running one`);
        loadSessions(true);
        loadSideTasks();
      } else if (r.action === 'send') {
        // The run ended in the meantime. Send the message as a normal turn the
        // moment the screen has caught up, instead of leaving it in the box for
        // the user to resend. If the screen never catches up, give it back.
        queuedSendRef.current = q;
        toast('That run just finished — sending your message');
        setTimeout(() => {
          if (queuedSendRef.current === q) {
            queuedSendRef.current = '';
            setInput(q);
            toast('Press Run to send your message');
          }
        }, 4000);
      } else if (r.queued) {
        // Show the message IMMEDIATELY, on the right like every message of
        // the user's, where it lands in the run. The server's role:'steer'
        // echo replaces this copy once the agent has read it (Chat.reduce).
        // The run may have read it already (the echo came before this reply).
        setLiveTurn(prev => prev && !prev.steps.some(s => s.kind === 'thought' && s.role === 'steer'
            && !s.sent && !s.routed && s.text.replace(/\s+/g, ' ').trim().toLowerCase() === q.replace(/\s+/g, ' ').trim().toLowerCase())
          ? { ...prev, steps: [...prev.steps, { kind: 'thought' as const, role: 'steer', text: q, sent: true }] }
          : prev);
        toast('Message sent. The agent will read it in a moment.');
      } else if (r.unsupported) {
        putComposer(q);   // restore — nothing was queued
        toast('Steering not available for this run');
      } else {
        putComposer(q);   // restore so the user can retry or Stop
        toast('Could not reach the run. Your message is back in the box; press Run to send it.');
      }
    } finally {
      setSteering(false);
    }
  }

  // ── Render ─────────────────────────────────────────────────────────────────

  const activeSession = sessions.find(s => s.id === activeId) || null;
  const activeBuilder = activeId !== null ? builderBySession[activeId] : undefined;

  // Composer state machine (FE1/FE2): `busy` conflates three states. Steering is
  // only valid while ACTUALLY running — not while a turn is awaiting the user's
  // reply, and not while an approval gate is open.
  const lastAssistantMsg = [...messages].reverse().find(m => m.role === 'assistant') || null;
  const lastUserMsg = [...messages].reverse().find(m => m.role === 'user') || null;
  // A turn the server stopped (runaway cap / turn deadline / Stop) leaves its
  // banner as the assistant text. Retrying one is a RESUME, not a re-ask.
  const lastTurnStopped = isStoppedTurn(lastAssistantMsg);
  // M2: re-run the last request. After a stopped turn the server prepends a
  // brief of what already landed + what is still pending, so this finishes the
  // job instead of starting it again.
  function regenerate() {
    if (busy || !lastUserMsg?.content) return;
    const carry = lastTurnWasApprovedPlan(activeId) && chatMode === 'simple';
    send(lastUserMsg.content, carry ? 'simple' : undefined, {
      resume: lastTurnStopped,
      ...(carry ? { singleAgent: true } : {}),
    });
  }
  const [compacting, setCompacting] = useState(false);
  // The Compact button: while a turn runs the agent compacts at its next step
  // and carries on; when idle the carried context is compacted, and a stopped
  // or unfinished task is continued (a run the server starts — attach to it).
  function compactContext(sessionId: number) {
    setCompacting(true);
    chatApi.compactContext(sessionId).then(r => {
      if (r.mode === 'running') {
        toast.success(r.message || 'Compacting at the next step — the task goes on by itself.');
      } else if (!r.ok) {
        toast.error(`Could not compact: ${r.error || 'unknown error'}`);
      } else if (!r.compacted) {
        toast(r.handoff && r.resumed
          ? 'This stopped task is already kept as a short summary (goal, what is done, the next step) — continuing from it…'
          : r.resumed ? 'Nothing to compact — continuing the stopped task…'
          : (r.reason || 'Nothing to compact.'));
      } else {
        const k = (n?: number) => `~${Math.round((n ?? 0) / 4000)}k`;
        toast.success(`Context compacted (${k(r.before)} → ${k(r.after)} tokens).`
          + (r.resumed ? ' Continuing the task…' : ''));
      }
      if (r.resume_error) toast.error(`Could not continue the task: ${r.resume_error}`);
      if (r.resumed && activeIdRef.current === sessionId) {
        loadSession(sessionId).then(() => attachToRun(sessionId));
      }
    }, (e: Error) => toast.error(`Could not compact: ${e.message}`))
      .finally(() => setCompacting(false));
  }

  // The escape hatch: the partial work may be junk the user wants abandoned.
  // Without this, every route back to "run this again" meant "continue this".
  function rerunFresh() {
    if (busy || !lastUserMsg?.content) return;
    const carry = lastTurnWasApprovedPlan(activeId) && chatMode === 'simple';
    send(lastUserMsg.content, carry ? 'simple' : undefined, {
      resume: false,
      ...(carry ? { singleAgent: true } : {}),
    });
  }
  // M2: pull the last user message back into the composer to edit + resend.
  function editLastUser() {
    if (busy || !lastUserMsg?.content) return;
    editUserMessage(lastUserMsg);
  }
  // Edit-and-resend ANY earlier user turn: pull it into the composer and mark
  // the turn so sending truncates history there (server also restores the
  // workspace to that turn's checkpoint) before re-running.
  function editUserMessage(msg: ChatMsg) {
    if (busy || !msg?.content || msg.role !== 'user') return;
    putComposer(msg.content);
    setEditingFrom(msg.id > 0 ? msg.id : null);
    setTimeout(() => textareaRef.current?.focus(), 30);
  }
  const isLastTurn = messages.length > 0 && lastAssistantMsg === messages.at(-1);
  const persistedAwaiting = !!(isLastTurn && lastAssistantMsg && msgAwaiting(lastAssistantMsg));
  // The current turn is waiting for the user to answer — Enter/primary button
  // must SEND a reply (a normal turn), not steer.
  const awaitingReply = !!liveTurn?.awaiting || persistedAwaiting;
  // Steering is valid while genuinely running (not awaiting a reply, not
  // gated on an approval) — every mode drains the queue now: simple/plan's
  // ReAct loop, the parallel-team subtask loop (folds into SPEC.md), and
  // the sequential team ADK driver's Doer/Refiner before_model callback.
  const canSteer = busy && !awaitingReply && !pendingApproval;

  // SPEC.md preview modal (opened from the subtask dock header).
  const [specModal, setSpecModal] = useState<{ loading: boolean; content: string } | null>(null);
  async function openSpec() {
    if (activeId === null) return;
    setSpecModal({ loading: true, content: '' });
    try {
      const r = await chatSessionSpec(activeId);
      setSpecModal({ loading: false, content: r.exists ? (r.content || '') : '_No SPEC.md in this workspace yet — it’s written when a team/parallel plan runs._' });
    } catch (e: any) {
      setSpecModal({ loading: false, content: `Failed to load SPEC.md: ${e.message}` });
    }
  }

  // Does this session actually HAVE a SPEC.md? Six different producers feed the
  // task dock and only the team/parallel one writes a spec, so the chip used to
  // offer a document that does not exist — you clicked it and were told so.
  // Asking the server is truthful for every producer AND for turns restored
  // from history, where no event flag would survive.
  const [specExists, setSpecExists] = useState(false);

  // Subtasks for the pinned bottom dock — see pickDockSubtasks: tasks belong to
  // the turn that produced them, so an older request's list never lingers.
  const pickedSubtasks: SubtaskItem[] | undefined = pickDockSubtasks(liveTurn?.subtasks, messages);
  // A list the user closed stays closed until the list changes (a new turn's
  // list, or a status moving): it is keyed by its content.
  const dockKey = pickedSubtasks ? `${activeId}:${pickedSubtasks.map(s => `${s.slug}=${s.status}`).join(',')}` : '';
  const dockSubtasks = pickedSubtasks && dockKey !== dismissedDock ? pickedSubtasks : undefined;

  // Re-checked when the session changes and whenever the dock appears or the
  // run ends — a team run writes SPEC.md partway through, so a single check at
  // mount would say "no spec" for the rest of the session.
  useEffect(() => {
    let live = true;
    if (activeId === null || !dockSubtasks?.length) { setSpecExists(false); return; }
    chatSessionSpec(activeId)
      .then(r => { if (live) setSpecExists(!!r.exists); })
      .catch(() => { if (live) setSpecExists(false); });
    return () => { live = false; };
  }, [activeId, dockSubtasks?.length, busy]);

  const chatMounted = useRef(true);
  const draftEpoch = useRef(0);
  const inputMirror = useRef(input);
  const spokenAnchors = useRef<SpokenAnchor[]>([]);
  useEffect(() => {
    chatMounted.current = true;
    return () => { chatMounted.current = false; };
  }, []);

  function putComposer(value: string) {
    // A late tidy from the previous draft must not rewrite this one.
    draftEpoch.current += 1;
    spokenAnchors.current = [];
    inputMirror.current = value;
    setInput(value);
  }

  function onComposerChange(value: string) {
    inputMirror.current = value;
    setInput(value);
  }

  function appendSpoken(spoken: string): SpokenAnchor {
    const raw = spoken.trim().replace(/\s+/g, ' ');
    const anchor: SpokenAnchor = { start: -1, raw, epoch: draftEpoch.current };
    if (!chatMounted.current || !raw) return anchor;
    const planned = planSpokenInsert(inputMirror.current, raw);
    anchor.start = planned.start;
    spokenAnchors.current = [...spokenAnchors.current, anchor];
    inputMirror.current = planned.text;
    setInput(planned.text);
    textareaRef.current?.focus();
    return anchor;
  }

  function replaceSpoken(anchor: SpokenAnchor, corrected: string) {
    if (!chatMounted.current) return;
    const next = applySpokenCorrection(
      inputMirror.current, spokenAnchors.current, anchor, corrected, draftEpoch.current);
    spokenAnchors.current = spokenAnchors.current.filter(item => item !== anchor);
    if (next === inputMirror.current) return;
    inputMirror.current = next;
    setInput(next);
  }

  function onKey(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if ((e.key === 'ArrowUp' || e.key === 'ArrowDown')
        && !e.shiftKey && !e.altKey && !e.ctrlKey && !e.metaKey
        && !e.nativeEvent.isComposing) {
      const dir = e.key === 'ArrowUp' ? 'up' : 'down';
      if (atEdge(e.currentTarget, dir)) {
        const next = historyStep(historyCursor.current, dir, input);
        if (next !== null) {
          e.preventDefault();
          putComposer(next);
          const el = e.currentTarget;
          // caret at the start after ↑ and the end after ↓, so the next press
          // keeps walking even through a multi-line entry
          setTimeout(() => {
            const at = dir === 'up' ? 0 : el.value.length;
            el.selectionStart = el.selectionEnd = at;
          }, 0);
        }
        return;
      }
    }
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      if (draftInChat) { replyToDraft(); return; }   // answers the draft
      if (awaitingReply) { send(); return; }   // FE1: reply, not steer
      if (busy) {
        if (pendingApproval) return;            // FE2: resolve the gate first
        if (canSteer) steer('auto');            // goes to the running agent
      } else {
        send();
      }
    }
  }

  return (
    <RuleStateCtx.Provider value={ruleState}>
    <div className={`chat-shell-v2${project ? ' in-project' : ''}${overviewOpen && activeId !== null ? ' with-overview' : ''}`}>
      {/* ── Left sidebar: sessions list ─────────────────────────────────────── */}
      <div className="chat-sessions-sidebar">
        <div className="chat-sessions-header" style={{ display: 'flex', gap: 6 }}>
          {/* Never disabled by a running chat: the run goes on in the background
              (it is saved server-side) and you can start, or switch to, another. */}
          <button type="button" onClick={handleNewChat} style={{ flex: 1 }}>
            <Icon.Plus size={13} /> New chat
          </button>
          {sessions.length > 0 && !project && (
            <button type="button"
              className="danger"
              title="Delete every chat session. Memory, skills, workflows and rules are NOT touched."
              disabled={busy}
              onClick={async () => {
                if (!window.confirm('Delete ALL chat sessions? Memory, skills, workflows and rules are kept.')) return;
                try {
                  const r = await api.resetChats();
                  toast.success(`Deleted ${r.deleted} chats`);
                  setMessages([]); setLiveTurn(null); setActiveId(null);
                  localStorage.removeItem(lsSessionKey);
                  // Reset RECYCLES session ids, so every stale builder mapping
                  // would now collide with a brand-new normal chat (id 1, 2, …)
                  // and wrongly open it as a job/rule/workflow builder. Wipe them.
                  setBuilderBySession({});
                  localStorage.removeItem(LS_BUILDER_KEY);
                  await loadSessions();
                } catch (e: any) { toast.error(e.message); }
              }}
            >
              <Icon.Trash size={13} />
            </button>
          )}
        </div>
        <div className="chat-sessions-list">
          {(() => {
            if (sessionsLoading) return (
            <div style={{ padding: '12px 10px', display: 'flex', flexDirection: 'column', gap: 6 }}>
              {[1,2,3].map(i => (
                <div key={i} className="skeleton" style={{ height: 44, borderRadius: 8 }} />
              ))}
            </div>
            );
            // Side tasks are reached from their chat's task strip, not listed here.
            const topLevel = sessions.filter(s => !s.parent_id);
            if (topLevel.length === 0) return (
            <div style={{ padding: '16px 10px', textAlign: 'center', color: 'var(--fg-3)', fontSize: 'var(--fs-xs)' }}>
              No conversations yet
            </div>
            );
            return topLevel.map(s => (
            <div
              key={s.id}
              className={`chat-session-item ${s.id === activeId ? 'active' : ''}`}
              {...clickable(() => { if (renaming?.id !== s.id) selectSession(s.id); })}
            >
              <div className="chat-session-item-body">
                {renaming?.id === s.id ? (
                  <input
                    ref={renameInputRef}
                    className="chat-session-rename-input"
                    value={renaming.value}
                    onChange={e => setRenaming(r => r ? { ...r, value: e.target.value } : r)}
                    onKeyDown={onRenameKey}
                    onBlur={commitRename}
                    onClick={e => e.stopPropagation()}
                  />
                ) : (
                  <>
                    <div className="chat-session-title" title={s.title}>
                      {(s.id === activeId ? (bgActive && !busy)
                        : (s.running || s.background)) && (
                        <span className="session-running"
                              title={s.running ? 'A run is going in this chat'
                                : 'A watch or scheduled job is working in this chat'} />
                      )}
                      {s.title || 'Untitled'}
                      <ModeBadge mode={s.last_mode} />
                    </div>
                    {s.glance && !(s.id === activeId && busy) && (
                      <div className={`chat-session-glance g-${s.glance.kind}`} title={s.glance.text}>
                        <span aria-hidden="true">{GLANCE_ICON[s.glance.kind] ?? '•'}</span> {s.glance.text}
                      </div>
                    )}
                    <div className="chat-session-meta">
                      <span title={new Date(s.updated_at).toLocaleString()}>
                        {dateTimeLabel(s.updated_at)} · {relTime(s.updated_at)}
                      </span>
                      {msgCountLabel(s.message_count)}
                    </div>
                  </>
                )}
              </div>
              {renaming?.id !== s.id && (
                <div className="chat-session-actions">
                  <button type="button"
                    title="Rename"
                    onClick={e => startRename(s, e)}
                  >
                    ✎
                  </button>
                  <button type="button"
                    title="Delete"
                    onClick={e => { e.stopPropagation(); deleteSession(s.id); }}
                  >
                    <Icon.X size={11} />
                  </button>
                </div>
              )}
            </div>
          ));
          })()}
        </div>
      </div>

      {/* ── Main pane ──────────────────────────────────────────────────────────── */}
      <div className="chat-v2-main">
        {/* Topbar */}
        <div className="chat-topbar">
          <div style={{ display: 'flex', flexDirection: 'column', gap: 2, minWidth: 0, flex: '1 1 220px' }}>
            {/* Title — click to rename (no separate button). */}
            <button type="button"
              onClick={() => activeSession && setRenaming({ id: activeSession.id, value: activeSession.title })}
              disabled={!activeSession}
              title={activeSession ? 'Click to rename' : undefined}
              style={{ background: 'none', border: 'none', padding: 0, cursor: activeSession ? 'pointer' : 'default',
                       fontSize: 'var(--fs-md)', fontWeight: 600, color: 'var(--fg-1)',
                       textAlign: 'left', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
            >
              {activeSession ? (activeSession.title || 'Untitled') : 'Agent Chat'}
            </button>
            {activeSession && (
              <span className="xs muted" title={activeSession.cwd || 'default workspace'}
                    style={{ fontFamily: 'var(--font-mono)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                <Icon.Folder size={12} style={{ verticalAlign: '-2px', marginRight: 4 }} />
                {cwdLabel(activeSession.cwd)}
              </span>
            )}
            {(project || activeSession) && (
              <span className="row" style={{ gap: 6, flexWrap: 'wrap', marginTop: 2 }}>
                {project && !project.noRepo && (
                  <NavLink to={`/memory?project=${encodeURIComponent(project.name)}`}
                           className="chip" title="Open this project's memory"
                           style={{ textDecoration: 'none' }}>
                    <Icon.Memory size={11} /> {project.name} memory
                  </NavLink>
                )}
                {worktree?.active && (
                  <>
                    <span className="chip ok"
                          title={`This chat works in its own git worktree, so other chats in the project do not touch its files.\n${worktree.path}\nStarted from ${worktree.base_branch || 'HEAD'}.`}>
                      ⎇ {worktree.branch}
                      {(worktree.ahead ?? 0) > 0 && ` · ${worktree.ahead} commit${worktree.ahead === 1 ? '' : 's'}`}
                      {(worktree.uncommitted ?? 0) > 0 && ' · editing'}
                    </span>
                    {(worktree.held_out?.length ?? 0) > 0 && (
                      <span className="chip"
                            title={`Made only to check the work, so not committed and not merged:\n${worktree.held_out!.join('\n')}\nThe file${worktree.held_out!.length === 1 ? ' is' : 's are'} still in the chat's folder. Name one in a message to have it committed.`}>
                        {worktree.held_out!.length} helper file{worktree.held_out!.length === 1 ? '' : 's'} not committed
                      </span>
                    )}
                    {((worktree.ahead ?? 0) > 0 || (worktree.uncommitted ?? 0) > 0) && (
                      <button type="button" className="ghost sm" disabled={busy || merging}
                              title={`Fast-forward ${worktree.base_branch || 'your branch'} to this chat's commits. Your folder is not touched while the chat works; if it has uncommitted changes the merge waits.`}
                              onClick={mergeWorktree}>
                        {merging ? 'Merging…' : `Merge into ${worktree.base_branch || 'main'}`}
                      </button>
                    )}
                  </>
                )}
                {sameFolderRunning > 0 && (
                  <span className="chip warn"
                        title="Another chat in this folder has a run going. Both can edit the same files; ask one to wait if they overlap.">
                    ⚠ {sameFolderRunning} other {sameFolderRunning === 1 ? 'chat is' : 'chats are'} running here
                  </span>
                )}
                {activeSession && !activeSession.temporary && (
                  <button type="button" className="ghost sm" disabled={busy}
                          title={activeSession.learn === false
                            ? 'Nothing from this chat is saved to memory. Click to turn learning on.'
                            : 'Facts from this chat are saved to memory. Click to stop learning from this chat.'}
                          onClick={() => toggleLearn(activeSession)}>
                    {activeSession.learn === false ? 'Learning off' : 'Learning on'}
                  </button>
                )}
              </span>
            )}
            {activeBuilder && (
              <span className="chip ok" title="Click to exit builder mode and chat normally"
                    {...clickable(() => { if (activeId !== null) clearBuilderForSession(activeId); })}
                    style={{ alignSelf: 'flex-start', marginTop: 2, cursor: 'pointer', display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                <Icon.Sparkles size={11} /> {BUILDER_LABELS[activeBuilder]} · exit ✕
              </span>
            )}
          </div>
          <div className="row" style={{ gap: 'var(--s-2)' }}>
            {activeId !== null && !overviewOpen && (
              <button type="button" className="ghost sm" onClick={() => showOverview(true)}
                      title="Show the run overview: what runs now and how far the plan got">
                ☰ Progress
              </button>
            )}
            <ModeToggle chatMode={chatMode} setChatMode={setChatMode} busy={busy} />
            <TemporaryToggle temporary={!!activeSession?.temporary} busy={busy}
              onStart={() => { createSession(undefined, true); }}
              onEnd={() => { if (activeId !== null) endTemporary(activeId); }} />
            <KeepGoingToggle chatMode={chatMode} keepGoing={keepGoing} setKeepGoing={setKeepGoing} busy={busy} />
            <ContextToggle chatMode={chatMode} contextMode={contextMode} setContextMode={setContextMode} busy={busy}
              compacting={compacting}
              onCompact={activeId !== null ? () => compactContext(activeId) : undefined} />
            <ApprovalsToggle approvalsOn={approvalsOn} toggleApprovals={toggleApprovals}
                             modeApprovalKey={modeApprovalKey} chatMode={chatMode} />
            <ModelSelect busy={busy} modelActive={modelActive}
                         selectedModel={selectedModel} selectedUrl={selectedUrl}
                         onPick={pickModel}
                         own={modelOwn} onDefault={useDefaultModel}
                         modelOptions={modelOptions} />
            <OrchSelect chatMode={chatMode} orchOptions={orchOptions} orchModel={orchModel}
                        setOrchModel={setOrchModel} chatProvider={chatProvider} busy={busy} />
            <OverflowMenu menuRef={menuRef} menuOpen={menuOpen} setMenuOpen={setMenuOpen}
                          chatMode={chatMode} selectedModel={selectedModel} setModelActive={setModelActive}
                          fullPipeline={fullPipeline} toggleFullPipeline={toggleFullPipeline} busy={busy}
                          compactionDisabled={compactionDisabled} toggleCompaction={toggleCompaction}
                          activeSession={activeSession} openCheckpoints={openCheckpoints}
                          killAll={killAll} deleteSession={deleteSession}
                          onFresh={activeId !== null ? () => {
                            chatApi.freshContext(activeId).then(
                              () => toast.success('The next message starts from a fresh context. Earlier answers stay in the chat.'),
                              (e: Error) => toast.error(`Could not reset the context: ${e.message}`));
                          } : undefined} />
          </div>
        </div>

        {/* Shared hidden file input — used by the attach button in either
            composer (active session or brand-new chat). */}
        <input ref={mediaInputRef} type="file" multiple
               accept="image/*,.pdf,.doc,.docx,.pptx,.xls,.xlsx,.csv,.txt,.md,.json,.log,.yaml,.yml"
               style={{ display: 'none' }}
               onChange={e => { uploadMedia(e.target.files); e.target.value = ''; }} />

        {/* Message log or empty state */}
        {activeId === null ? (
          <div className="chat-empty-state">
            <div className="empty-icon">💬</div>
            <h3>Start a conversation</h3>
            <p>Click <strong>New chat</strong> to begin, or select a past conversation from the sidebar.</p>
            <button type="button" onClick={handleNewChat}>
              <Icon.Plus size={14} /> New chat
            </button>
          </div>
        ) : (
          <>
            {msgsLoading ? (
            <div className="chat-log" style={{ justifyContent: 'center', alignItems: 'center' }}>
              <div className="typing"><span /><span /><span /></div>
            </div>
            ) : (
            <div className="chat-log" ref={logRef} onScroll={onLogScroll}>
              {/* Captured auto-approve flags are IGNORED while this mode requires
                  approval, so don't advertise them then — only surface the panel
                  when approvals are OFF and a bypass can actually take effect. */}
              {!approvalsOn && <AutoApprovalsPanel />}
              {messages.length === 0 && !liveTurn && !busy && (
                <div className="chat-empty-state" style={{ flex: 'none' }}>
                  <div className="empty-icon">✨</div>
                  <p style={{ maxWidth: 320 }}>Send a message to get started. The agent can read and write files, run commands, and implement features.</p>
                </div>
              )}

              {/* Persisted messages */}
              {messages.map(msg => (
                <div
                  key={msg.id}
                  className={`bubble ${msg.role === 'user' ? 'user' : 'sys'}`}
                >
                  <div className="bubble-avatar">{msg.role === 'user' ? 'You' : 'AI'}</div>
                  <div style={{ flex: 1, minWidth: 0 }}>
                    {msg.role === 'assistant' ? (
                      <>
                        <AssistantBubble
                          text={msg.content}
                          steps={(msg.steps || []).map(toAgentStep).filter((s): s is AgentStep => s !== null)}
                          streaming={false}
                          elapsedSec={msg.elapsedSec}
                          /* subtasks render in the pinned bottom dock; only their evidence shows here */
                          evidenceItems={evidenceItemsOf(
                            ((msg.steps || []).find((s: any) => s?.type === 'subtasks') as any)?.items,
                            ([...(msg.steps || [])].reverse().find((s: any) => s?.type === 'turn_evidence') as any)?.evidence) as any}
                          captured={(msg.steps || []).filter((s: any) => s?.type === 'captured').map((s: any) => ({
                            id: s.id, category: s.category, scope: s.scope, text: s.text || '',
                            repo: s.repo, gate_intent: s.gate_intent,
                          }))}
                          onRegenerate={msg === lastAssistantMsg && !busy ? regenerate : undefined}
                          stopped={msg === lastAssistantMsg && lastTurnStopped}
                          onRerunFresh={msg === lastAssistantMsg && !busy && lastTurnStopped
                                          ? rerunFresh : undefined}
                          mode={msg.mode}
                          stopNote={stopReason(msg.steps)}
                          usage={usageLine(msg.steps)}
                          stageNames={stages(msg.steps)}
                        />
                        {/* FE1: awaiting affordance survives loadSession — shown
                            on the last assistant turn when it ended awaiting. */}
                        {msg === lastAssistantMsg && persistedAwaiting && (
                          <div style={{
                            marginTop: 6, fontSize: 12, fontWeight: 600,
                            color: 'var(--accent, #2563eb)',
                          }}>
                            ❓ Waiting for your reply — answer below to continue.
                          </div>
                        )}
                      </>
                    ) : (
                      <div className="bubble-body">
                        <span style={{ whiteSpace: 'pre-wrap' }}>{msg.content}</span>
                        {/* M2: edit/copy. Edit-and-resend works on ANY user turn
                            (not just the last) — sending replaces it + everything
                            after, restoring the workspace to that turn's checkpoint. */}
                        {!busy && (
                          <div className="xs muted" style={{ marginTop: 4, display: 'flex', gap: 8 }}>
                            <button type="button" className="ghost xs"
                                    title={msg === lastUserMsg
                                      ? 'Edit this message in the composer'
                                      : 'Edit & resend from here — replaces this and all later turns'}
                                    style={{ padding: '0 4px', cursor: 'pointer' }}
                                    onClick={() => editUserMessage(msg)}>✎ Edit</button>
                            <button type="button" className="ghost xs" title="Copy"
                                    style={{ padding: '0 4px', cursor: 'pointer' }}
                                    onClick={() => copyText(msg.content)}>⧉ Copy</button>
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                </div>
              ))}

              {/* Live streaming assistant turn */}
              {liveTurn && (
                <div className="bubble sys">
                  <div className="bubble-avatar">AI</div>
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <AssistantBubble
                      text={liveTurn.text || liveTurn.streamText || ''}
                      draft={liveTurn.draft}
                      steps={liveTurn.steps}
                      streaming={liveTurn.streaming}
                      elapsedSec={liveTurn.streaming ? elapsedSec : liveTurn.elapsedSec}
                      quiet={liveTurn.streaming ? liveTurn.quiet : undefined}
                      status={liveTurn.status}
                      /* subtasks render in the pinned bottom dock; evidence shows once the turn ends */
                      evidenceItems={liveTurn.streaming ? undefined
                        : evidenceItemsOf(liveTurn.subtasks, liveTurn.turnEvidence) as any}
                      captured={liveTurn.captured}
                      stageNames={stages(liveTurn.steps as any[])}
                    />
                    {liveTurn.awaiting && (
                      <div style={{
                        marginTop: 6, fontSize: 12, fontWeight: 600,
                        color: 'var(--accent, #2563eb)',
                      }}>
                        ❓ Waiting for your reply — answer below to continue.
                      </div>
                    )}
                    {/* Requests actually sent to the LLM. One question is
                        rarely one call — every ReAct step, retry and condense
                        is a request — and that surprise is what people report
                        as "request overload". Stays visible after the turn
                        ends, unlike the context meter. */}
                    {liveTurn.usage?.llmTurn !== undefined && (
                      <div className="xs muted" style={{ marginTop: 4, display: 'flex', alignItems: 'center', gap: 6 }}
                           title={`${liveTurn.usage.llmTurn} request(s) to the model for this message · `
                                  + `${liveTurn.usage.llmSession ?? 0} in this chat since the server started · `
                                  + `${liveTurn.usage.llmPerMin ?? 0}/min across all chats right now. `
                                  + ((liveTurn.usage.llmTurnFailed ?? 0) > 0
                                      ? `${liveTurn.usage.llmTurnFailed} of this message's requests came back `
                                        + `with no answer (timeout, error or empty) and were retried. `
                                      : '')
                                  + `Counted at the wire, so retries count too.`}>
                        <span>⚡ {liveTurn.usage.llmTurn} LLM {liveTurn.usage.llmTurn === 1 ? 'request' : 'requests'}</span>
                        {(liveTurn.usage.llmTurnTokensOut ?? 0) > 0 && (
                          // What the model WROTE. The request count cannot say
                          // it: 40 one-line steps and one 6000-token essay are
                          // both "41 requests".
                          <span>· {fmtTokens(liveTurn.usage.llmTurnTokensOut ?? 0)} written</span>
                        )}
                        {(liveTurn.usage.llmTurnFailed ?? 0) > 0 && (
                          // Named, not netted out: "12 requests, 7 failed" is a
                          // retry storm; "12 requests" alone reads as a
                          // thorough turn.
                          <span style={{ color: 'var(--err,#e5534b)' }}>
                            · {liveTurn.usage.llmTurnFailed} failed
                          </span>
                        )}
                        {(liveTurn.usage.llmSession ?? 0) > (liveTurn.usage.llmTurn ?? 0) && (
                          <span>· {liveTurn.usage.llmSession} this chat</span>
                        )}
                        {(liveTurn.usage.llmPerMin ?? 0) > 0 && (
                          <span style={{ color: (liveTurn.usage.llmPerMin ?? 0) > 60 ? 'var(--err,#e5534b)' : undefined }}>
                            · {liveTurn.usage.llmPerMin}/min
                          </span>
                        )}
                      </div>
                    )}
                    {/* M3: context-window fill meter while streaming */}
                    {liveTurn.streaming && liveTurn.usage
                      && (liveTurn.usage.budget ?? 0) > 0 && (
                      <div className="xs muted" style={{ marginTop: 4, display: 'flex', alignItems: 'center', gap: 6 }}
                           title={`~${Math.round((liveTurn.usage.tokens ?? liveTurn.usage.chars / 4) / 1000)}k of the model's ${Math.round((liveTurn.usage.windowTokens ?? liveTurn.usage.budget / 4) / 1000)}k-token window; auto-compaction at ${liveTurn.usage.compactPct ?? 80}% (~${Math.round((liveTurn.usage.compactAtTokens ?? 0) / 1000)}k). ${WINDOW_SOURCE_HINT[liveTurn.usage.windowSource ?? ''] ?? ''}`}>
                        <span style={{ position: 'relative', width: 60, height: 4, background: 'var(--bg-2,#222)', borderRadius: 2, overflow: 'hidden' }}>
                          <span style={{ display: 'block', height: '100%', width: `${liveTurn.usage.pct ?? 0}%`,
                                         background: (liveTurn.usage.pct ?? 0) >= (liveTurn.usage.compactPct ?? 80) ? 'var(--err,#e5534b)' : 'var(--accent,#2563eb)' }} />
                          {/* where auto-compaction fires */}
                          <span style={{ position: 'absolute', top: 0, bottom: 0, width: 1, left: `${liveTurn.usage.compactPct ?? 80}%`, background: 'var(--fg-3,#888)' }} />
                        </span>
                        context {Math.round((liveTurn.usage.tokens ?? liveTurn.usage.chars / 4) / 1000)}k / {Math.round((liveTurn.usage.windowTokens ?? liveTurn.usage.budget / 4) / 1000)}k ({liveTurn.usage.pct ?? 0}%) · compacts at {liveTurn.usage.compactPct ?? 80}%
                        {liveTurn.usage.stage && <> · {liveTurn.usage.stage}</>}
                        {liveTurn.usage.windowSource && <> · window from {WINDOW_SOURCE_LABEL[liveTurn.usage.windowSource] ?? liveTurn.usage.windowSource}</>}
                      </div>
                    )}
                  </div>
                </div>
              )}

              {/* Side tasks: answered here the moment they are ready, even while
                  the main run is still going. Once the main turn ends the server
                  files them into the history and these disappear (posted). */}
              {activeId === familyId && sideTasks.filter(t => !t.posted && (t.state === 'running' || t.state === 'queued'
                  || (t.state === 'done' && t.answer))).map(t => (
                <div key={`side-${t.id}`} className="bubble sys">
                  <div className="bubble-avatar">AI</div>
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <div className="bubble-body" style={{ padding: '8px 12px' }}>
                      <div className="xs muted" style={{ marginBottom: 4 }}>
                        Side task · {t.prompt.length > 90 ? `${t.prompt.slice(0, 90)}…` : t.prompt}
                      </div>
                      {t.state === 'done'
                        ? <MdLite text={t.answer || ''} />
                        : (
                          <div className="xs muted">
                            {t.state === 'queued'
                              ? 'Waiting — it starts when it will not disturb the running edit.'
                              : `Working on it${t.status ? ` — ${t.status}` : '…'}`}
                            <div className="typing" style={{ padding: '4px 0' }}><span /><span /><span /></div>
                          </div>
                        )}
                    </div>
                    {t.state === 'done' && (
                      <button type="button" className="ghost sm" style={{ marginTop: 4 }}
                              onClick={() => selectSession(t.id)}>Open this task</button>
                    )}
                  </div>
                </div>
              ))}

              {/* Approval gate (#1): run is paused, awaiting Approve/Reject */}
              {draftInChat && pendingApproval && (
                <DraftPreview p={pendingApproval}
                              onYes={() => answerDraft('yes')}
                              onCancel={() => resolveApproval('reject', '')} />
              )}
              {pendingApproval && !draftInChat && (
                <div style={{
                  // STICKY so a pending Approve/Reject is ALWAYS visible at the
                  // bottom of the chat as it streams — an inline card scrolls
                  // out of view and gets ignored. Pinned above the composer with
                  // a strong warn border + shadow so it reads as "act now".
                  position: 'sticky', bottom: 8, zIndex: 30,
                  margin: '8px 0', padding: 12,
                  border: '2px solid var(--warn, #f59e0b)',
                  borderRadius: 8, background: 'var(--bg-1)',
                  boxShadow: '0 6px 24px rgba(0,0,0,0.28)',
                }}>
                  {(() => {
                    const a = (pendingApproval.args || {}) as any;
                    const path = a.path || a.file || a.filename || a.file_path || '';
                    const ext = String(path).split('.').pop()?.toLowerCase() || '';
                    const LANG: Record<string, string> = {
                      py: 'Python', java: 'Java', go: 'Go', ts: 'TypeScript',
                      tsx: 'TSX', js: 'JavaScript', rs: 'Rust', c: 'C', cpp: 'C++',
                      rb: 'Ruby', php: 'PHP', sh: 'Shell', xml: 'XML', json: 'JSON',
                      yaml: 'YAML', yml: 'YAML', md: 'Markdown', sql: 'SQL',
                    };
                    const lang = LANG[ext];
                    return (
                      <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 4,
                                    display: 'flex', alignItems: 'center', gap: 8,
                                    flexWrap: 'wrap' }}>
                        <span>⚠ Approval needed — <code>{pendingApproval.name}</code></span>
                        {path && <code style={{ fontSize: 12, opacity: 0.85 }}>{path}</code>}
                        {lang && <span style={{ fontSize: 11, padding: '1px 7px',
                                   border: '1px solid var(--fg-3)', borderRadius: 6,
                                   color: 'var(--fg-2)' }}>{lang}</span>}
                      </div>
                    );
                  })()}
                  {pendingApproval.reason && (
                    <div className="muted xs" style={{ marginBottom: 6 }}>{pendingApproval.reason}</div>
                  )}
                  {/* Guidance box — chat on the approval. Text here steers the
                      agent on Reject (it adjusts + continues); optional. */}
                  <textarea
                    value={approvalNote}
                    onChange={e => setApprovalNote(e.target.value)}
                    placeholder="Optional guidance — e.g. 'use single-star bold'. On Reject this steers the agent to fix + continue."
                    rows={2}
                    onKeyDown={e => {
                      if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
                        e.preventDefault();
                        resolveApproval(approvalNote.trim() ? 'reject' : 'approve');
                      }
                    }}
                    style={{ width: '100%', boxSizing: 'border-box', fontSize: 12,
                             padding: 6, borderRadius: 6, marginBottom: 8,
                             border: '1px solid var(--fg-3)', background: 'var(--bg-2)',
                             color: 'var(--fg-1)', resize: 'vertical' }}
                  />
                  {/* Buttons FIRST — always reachable without scrolling past a
                      tall preview (the old layout buried them under the diff). */}
                  <div style={{ display: 'flex', gap: 8, marginBottom: 8, alignItems: 'center' }}>
                    <button type="button" onClick={() => resolveApproval('approve')}>✓ Approve</button>
                    <button type="button" className="danger" onClick={() => resolveApproval('reject')}>
                      {approvalNote.trim() ? '✗ Reject + send guidance' : '✗ Reject'}
                    </button>
                  </div>
                  {pendingApproval.preview && (
                    // Collapsible so the change PREVIEW (a diff / page body) is
                    // available but doesn't dominate the card as a wall of code.
                    // Already read in the chat when it was a draft there.
                    <details open={!previewInChatFirst(pendingApproval.name, pendingApproval.preview)}>
                      <summary style={{ cursor: 'pointer', fontSize: 12,
                                        color: 'var(--fg-2)', marginBottom: 6 }}>
                        Preview changes
                      </summary>
                      <div style={{
                        maxHeight: '50vh', overflow: 'auto', fontSize: 12,
                        background: 'var(--bg-2)', padding: 8, borderRadius: 6,
                      }}>
                        {/* markdown (Confluence/Jira page bodies) + ```diff
                            fences MdLite colors. Container scrolls. */}
                        <MdLite text={pendingApproval.preview} />
                      </div>
                    </details>
                  )}
                </div>
              )}

              {/* The predicted next step for the turn that just ended, at the
                  BOTTOM OF THE TRANSCRIPT — it belongs to the conversation, and
                  beside the Run button it read as part of the composer's
                  controls. Shown whether it was ACTED on or is being OFFERED: a
                  chip that appeared only for questions would teach the user that
                  no chip means nothing happened. */}
              {suggestion && !busy && (
                <SuggestionChip s={suggestion}
                                onSend={(text) => {
                                  setSuggestion(null);
                                  sentFromSuggestion.current = true;
                                  send(text);
                                }} />
              )}

              {/* Files the run changed without being asked — one card, with a
                  revert of exactly those paths. Beside the suggestion because
                  it is the same kind of thing: about the turn that just ended. */}
              {scopeNet && !busy && activeId !== null && scopeNet.sessionId === activeId && (
                <ScopeNetCard sessionId={activeId} net={scopeNet.net}
                              onDone={(msg) => {
                                setScopeNet(null);
                                if (msg) toast.success(msg);
                              }} />
              )}

              {/* Commands the run used that this project has no recipe for —
                  one card per verb; saving or declining removes that card. */}
              {recipeOffers && !busy && activeId !== null && recipeOffers.sessionId === activeId
                && recipeOffers.offers.map(offer => (
                <RecipeOfferCard key={offer.verb} sessionId={activeId} offer={offer}
                                 onDone={() => {
                                   // Remembered so a reload does not rebuild
                                   // the card from the persisted step.
                                   addDismissedRecipe(activeId, offer.verb);
                                   setRecipeOffers(prev => {
                                     if (!prev) return prev;
                                     const offers = prev.offers.filter(o => o.verb !== offer.verb);
                                     return offers.length ? { ...prev, offers } : null;
                                   });
                                 }} />
              ))}
            </div>
            )}

            {/* Pinned subtask dock — the Planner decomposition stays stuck to
                the bottom (above the composer, OUTSIDE the scroll region) and
                updates status live via subtask_update events as the run works.
                Sourced from the live run, falling back to the most recent turn
                that carried subtasks so it persists after the run finishes. */}
            {dockSubtasks && dockSubtasks.length > 0 && (
              <div className="chat-subtask-dock" style={{
                borderTop: '1px solid var(--border,#2a2f3a)',
                background: 'var(--bg-0,#0d1017)',
                padding: '6px 10px', maxHeight: '40vh', overflowY: 'auto',
              }}>
                {/* Its OWN boundary. This dock is fed by six different
                    producers' event payloads, and a single bad field in one of
                    them took the ENTIRE chat view down — messages, composer
                    and all — because the only boundary is around the whole
                    route. A panel should degrade to a panel. */}
                <ErrorBoundary fallback={tasksPanelFallback}>
                  <SubtaskList items={dockSubtasks}
                               onViewSpec={specExists ? openSpec : undefined}
                               onDismiss={busy ? undefined : () => setDismissedDock(dockKey)} />
                </ErrorBoundary>
              </div>
            )}

            {/* SPEC.md preview modal */}
            {specModal && (
              <div {...backdrop(() => setSpecModal(null))} aria-label="Close"
                   style={{ position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.5)',
                            display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 1000 }}>
                <dialog open className="dialog-reset" aria-modal="true" aria-label="SPEC.md"
                     style={{ background: 'var(--bg-0,#0d1017)', border: '1px solid var(--border,#2a2f3a)',
                              borderRadius: 8, width: 'min(820px, 92vw)', maxHeight: '85vh', overflowY: 'auto',
                              padding: '18px 22px', boxShadow: '0 12px 40px rgba(0,0,0,0.5)' }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10 }}>
                    <strong>📄 SPEC.md</strong>
                    <button type="button" className="ghost" style={{ cursor: 'pointer' }} onClick={() => setSpecModal(null)}>✕</button>
                  </div>
                  {specModal.loading ? <div className="muted">Loading…</div>
                    : <MdLite text={specModal.content} />}
                </dialog>
              </div>
            )}

            {uploadingMedia && (
              <div className="upload-banner" role="status" aria-live="polite">
                <span className="af-spin"><Icon.Refresh size={14} /></span>
                <span>Uploading &amp; analyzing{uploadingName ? ` ${uploadingName}` : ''}…</span>
                <span className="muted" style={{ fontWeight: 400 }}>large PDFs / Word docs may take a moment</span>
              </div>
            )}

            <MediaStrip media={media} vision={mediaVision}
                        onDescribe={async (id, d) => {
                          try { await chatMediaDescribe(id, d); if (activeId !== null) loadMedia(activeId); }
                          catch (e: any) { toast.error(`Save failed: ${e.message}`); }
                        }}
                        onDelete={async (id) => {
                          try { await chatMediaDelete(id); if (activeId !== null) loadMedia(activeId); }
                          catch (e: any) { toast.error(`Delete failed: ${e.message}`); }
                        }} />

            <ProcessDock sessionId={activeId} />
            {familyId !== null && (
              <SideTasks tasks={sideTasks} viewingId={activeId} parentId={familyId} limit={sideLimit}
                         onOpen={id => selectSession(id)}
                         onStop={id => { chatSessionStop(id).then(() => loadSideTasks()); }}
                         onRemove={removeSideTask} />
            )}
            <div className="chat-composer">
              {editingFrom != null && (
                <div className="xs" style={{
                  marginBottom: 6, padding: '4px 8px', borderRadius: 6,
                  background: 'var(--bg-1)', border: '1px solid var(--warn,#f59e0b)',
                  display: 'flex', alignItems: 'center', gap: 8,
                }}>
                  <span>✎ Editing an earlier message — sending replaces it and every later turn, and restores the workspace to that turn.</span>
                  <button type="button" className="ghost xs" style={{ cursor: 'pointer' }}
                          onClick={() => { setEditingFrom(null); putComposer(''); }}>cancel</button>
                </div>
              )}
              {/* Buttons keep their own height at the foot of the box: stretched
                  (the flex default) they grew with every line typed. */}
              <div style={{ display: 'flex', gap: 6, alignItems: 'flex-end' }}>
                <textarea
                  ref={textareaRef}
                  onPaste={onPasteMedia}
                  /* Short while a run is active (you're mostly steering/watching,
                     not composing) — full height when idle. It grows with the
                     text up to COMPOSER_MAX_LINES, then scrolls. */
                  rows={busy && !draftInChat ? 1 : 3}
                  placeholder={(() => {
                    if (draftInChat) return "Type yes to go ahead, or say what to change in the draft…";
                    if (pendingApproval) return "Resolve the approval above first (Approve / Reject)…";
                    if (awaitingReply) return "The agent is waiting for your reply — type your answer, Enter to send…";
                    if (busy) return activeRunMode === 'team'
                      ? "Steer the run — your note is folded into SPEC.md for the remaining tasks (Enter to send)…"
                      : "Steer the running agent — type guidance, Enter to inject (no Stop needed)…";
                    return "Ask the agent to read/write files, run commands, implement a feature…  (Enter to send, Shift+Enter for newline)";
                  })()}
                  value={input}
                  onChange={e => onComposerChange(e.target.value)}
                  onKeyDown={onKey}
                  style={{ flex: 1, resize: 'vertical', minHeight: busy && !draftInChat ? 34 : 64 }}
                />
                <VoiceButton onText={appendSpoken} onCorrect={replaceSpoken} />
                <button type="button" onClick={() => mediaInputRef.current?.click()} disabled={uploadingMedia}
                        title={uploadingMedia ? 'Uploading & analyzing…' : 'Attach a file — image, PDF, Word, Excel, text — queryable all session'}
                        style={{ whiteSpace: 'nowrap', display: 'inline-flex', alignItems: 'center' }}>
                  {uploadingMedia
                    ? <span className="af-spin"><Icon.Refresh size={15} /></span>
                    : <Icon.Paperclip size={15} />}
                </button>
                {busy && (
                  <button type="button" onClick={stopRun} className="danger"
                          title="Stop all agents + processes for this run"
                          style={{ whiteSpace: 'nowrap' }}>
                    ■ Stop
                  </button>
                )}
                {(() => {
                  if (draftInChat) return (
                  <button type="button" onClick={replyToDraft} disabled={!input.trim()}
                          title="Yes goes ahead; anything else is sent to the agent as the change to make"
                          style={{ whiteSpace: 'nowrap' }}>
                    Reply
                  </button>
                  );
                  if (canSteer) return (
                  <>
                  <button type="button" onClick={() => steer('steer')} disabled={!input.trim() || steering}
                          title="Inject this guidance into the running agent without stopping it"
                          style={{ whiteSpace: 'nowrap' }}>
                    ↳ Steer
                  </button>
                  <button type="button" className="ghost" onClick={() => steer('task')}
                          disabled={!input.trim() || steering}
                          title="Run this as a separate task beside the running one. Enter sends the message to the running agent."
                          style={{ whiteSpace: 'nowrap' }}>
                    ＋ Side task
                  </button>
                  </>
                  );
                  if (busy && !awaitingReply) return (
                  // canSteer is false here only because pendingApproval is set
                  // (the review-edits gate — simple/plan only, team doesn't use
                  // it, so this is never actually a team-mode restriction).
                  <button type="button" disabled
                          title="Resolve the approval above before steering"
                          style={{ whiteSpace: 'nowrap' }}>
                    ↳ Steer
                  </button>
                  );
                  return (
                  // Idle, or awaiting the user's reply — primary action sends a
                  // normal turn (FE1).
                  <button type="button" onClick={() => send()} disabled={busy || !input.trim()}>
                    <Icon.Agents size={14} /> {awaitingReply ? 'Reply' : 'Run'}
                  </button>
                  );
                })()}
              </div>
              {/* Plan→approve→execute: the same agent carries the plan out.
                  A team run is what the user picks in the mode toggle. */}
              {planReady && !busy && (
                <div style={{ display: 'flex', alignItems: 'center', gap: 8,
                              marginTop: 8, padding: '8px 10px',
                              border: '1px solid var(--accent, #6366f1)',
                              borderRadius: 6, background: 'var(--bg-2)' }}>
                  {(() => {
                    const pf = planFacts(planReady.plan || planReady.spec);
                    return (
                      <span className="small muted" style={{ flex: 1 }}
                            title={pf.files.length ? `Files the plan names: ${pf.files.join(', ')}` : undefined}>
                        Plan ready{pf.short ? ` (${pf.short})` : ''}. Approve and the agent carries it out.
                      </span>
                    );
                  })()}
                  <button type="button" onClick={() => {
                            // FE3: remember the dismissal so loadSession (reload /
                            // session switch / Stop) doesn't resurrect the pill.
                            if (activeId !== null && planReady.msgId != null) {
                              addDismissedPlan(activeId, planReady.msgId);
                            }
                            setPlanReady(null);
                          }} className="ghost"
                          style={{ whiteSpace: 'nowrap' }}>Dismiss</button>
                  <button type="button" onClick={() => {
                            // Carrying a plan out is a Simple turn, and so are the
                            // follow-ups. Say so: a toggle that moved in silence
                            // had the next "plan this" carried out instead.
                            if (chatMode !== 'simple') {
                              toast('Mode is now Simple — the agent carries the plan out. Pick Plan again for the next plan.');
                            }
                            setChatMode('simple');
                            const plan = (planReady.plan || '').trim();
                            const text = plan
                              ? `Carry out the approved plan.\n\n${plan}`
                              : planReady.spec;
                            send(text, 'simple', { singleAgent: true });
                          }}
                          title="Carry out this plan with the agent"
                          style={{ whiteSpace: 'nowrap' }}>
                    ✓ Approve &amp; Execute
                  </button>
                </div>
              )}
            </div>
          </>
        )}

        {/* Composer shown even when no session: send will create one */}
        {activeId === null && (
          <div className="chat-composer">
            <div style={{ display: 'flex', gap: 6 }}>
              <textarea
                ref={textareaRef}
                onPaste={onPasteMedia}
                rows={4}
                placeholder="Type a message to start a new conversation…  (Enter to send, paste or attach an image too)"
                value={input}
                onChange={e => onComposerChange(e.target.value)}
                onKeyDown={onKey}
                disabled={busy}
                style={{ flex: 1, minHeight: 96, resize: 'vertical',
                         fontSize: 14, lineHeight: 1.5, padding: 10 }}
              />
              <VoiceButton onText={appendSpoken} onCorrect={replaceSpoken} />
              <button type="button" onClick={() => mediaInputRef.current?.click()} disabled={uploadingMedia}
                      title="Attach a file — image, PDF, Word, Excel, text — starts a chat, queryable all session"
                      style={{ whiteSpace: 'nowrap', display: 'inline-flex', alignItems: 'center' }}>
                {uploadingMedia ? '…' : <Icon.Paperclip size={15} />}
              </button>
              {busy && (
                <button type="button" onClick={stopRun} className="danger"
                        title="Stop all agents + processes for this run"
                        style={{ whiteSpace: 'nowrap' }}>
                  ■ Stop
                </button>
              )}
              <button type="button" onClick={() => send()} disabled={busy || !input.trim()}>
                <Icon.Agents size={14} /> Run
              </button>
            </div>
          </div>
        )}

        {/* Checkpoints panel (#3) */}
        <CheckpointsModal checkpoints={checkpoints} setCheckpoints={setCheckpoints}
                          restoreCheckpoint={restoreCheckpoint} />

      </div>
      {overviewOpen && activeId !== null && (
        <ErrorBoundary fallback={tasksPanelFallback}>
          <RunOverview sessionId={activeId} busy={busy}
                       awaiting={!!liveTurn?.awaiting || (!busy && persistedAwaiting)}
                       subtasks={pickedSubtasks}
                       steps={liveTurn?.streaming ? liveTurn.steps : undefined}
                       phase={liveTurn?.quiet?.phase}
                       onClose={() => showOverview(false)}
                       onBackground={setBgActive} />
        </ErrorBoundary>
      )}
    </div>
    </RuleStateCtx.Provider>
  );
}
