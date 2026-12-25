import { j, BASE, apiFetch } from './core';
import { api } from './client';

// ── Chat session types ────────────────────────────────────────────

export interface ChatSession {
  id: number;
  title: string;
  cwd: string | null;
  role?: string | null;
  created_at: string;
  updated_at: string;
  message_count?: number;
  last_mode?: 'simple' | 'plan' | 'team';   // mode the latest user turn ran in
  learn?: boolean;        // false = this chat writes no memory
  parent_id?: number | null;   // set on a side task: the chat it was spun off
  running?: boolean;          // a run is going in this chat right now
  background?: boolean;       // a watch, background command or scheduled run is busy in it
  /** where the chat stands, in one line: running / waiting / background /
   *  stopped / done / partial / failed */
  glance?: { kind: string; text: string };
  workdir?: string | null;   // this chat's own git worktree, when it has one
  temporary?: boolean;       // nothing of it is kept; deleted when closed
}

/** A chat's own git worktree (a branch of its own in a separate folder). */
export interface ChatWorktree {
  active: boolean;
  enabled?: boolean;
  branch?: string;
  base_branch?: string;
  ahead?: number;           // commits on the chat's branch not yet merged
  uncommitted?: number;     // files changed since the last commit
  held_out?: string[];      // new files the chat only ran: left out of its commits
  main_branch?: string;
  main_moved?: boolean;
  main_dirty?: number;
  path?: string;
  repo?: string;
}

/** Another agent run going on beside a chat (a child chat of it). */
export interface SideTask {
  id: number;
  title: string;
  state: 'queued' | 'running' | 'done' | 'stopped';
  prompt: string;
  mode: 'simple' | 'plan' | 'team';
  edits: boolean;
  posted: boolean;
  preview: string;
  status?: string;
  answer?: string;        // the whole answer once done
  error?: string | null;
}

export type SideAction =
  | { action: 'send' }
  | { action: 'status'; text: string }
  | { action: 'steer'; queued: boolean; unsupported?: boolean; reason?: string; where?: string }
  | { action: 'task'; task: SideTask };

export interface ChatModelEntry {
  id: string;
  label: string;
  active: boolean;
  /** The endpoint this copy of the model is registered against. Two entries can
   *  share `id` and differ only here — send it back when picking. */
  base_url?: string;
}

export interface ChatModelsResponse {
  provider: string;
  current: string | null;
  /** Endpoint of the currently selected copy — pairs with `current`. */
  current_base_url?: string;
  current_active: boolean;
  models: ChatModelEntry[];
}

export interface ChatMsg {
  id: number;
  role: 'user' | 'assistant';
  content: string;
  steps: any[];
  created_at: string;
  /** Seconds the turn took, saved with the assistant message. */
  duration_s?: number | null;
  elapsedSec?: number;
  /** The mode the turn ran in. */
  mode?: 'simple' | 'plan' | 'team';
}

export interface ChatTraceAction {
  type: 'tool' | 'thought' | 'error' | 'plan_ready';
  name?: string;
  args?: any;
  result?: any;
  text?: string;
}

export interface ChatTraceTurn {
  ts: string;
  mode: 'simple' | 'team';
  cwd?: string;
  prompt: string;
  n_tools: number;
  actions: ChatTraceAction[];
  response: string;
}

// ── Chat session API methods ──────────────────────────────────────

export const chatApi = {
  // `cwd` keeps only the chats opened on that folder (a project's own list).
  // `noProject` keeps only the chats that are in no project.
  sessions: (cwd?: string, noProject = false) => {
    if (cwd) return j<ChatSession[]>(`/chat/sessions?cwd=${encodeURIComponent(cwd)}`);
    return j<ChatSession[]>(noProject ? '/chat/sessions?no_project=true' : '/chat/sessions');
  },

  worktree: (id: number) => j<ChatWorktree>(`/chat/sessions/${id}/worktree`),
  // Drop the working transcript this chat carries between messages.
  compactContext: (id: number) =>
    j<{ ok: boolean; mode: 'running' | 'idle'; compacted?: boolean; resumed?: boolean;
        message?: string; reason?: string; error?: string; before?: number; after?: number;
        resume_error?: string; handoff?: boolean; summary?: string }>(
      `/chat/sessions/${id}/compact-context`, { method: 'POST' }),
  freshContext: (id: number) =>
    j<{ ok: boolean }>(`/chat/sessions/${id}/transcript`, { method: 'DELETE' }),

  // ── Recipes + scope net (per-project command recipes; unrequested changes).
  // Save an offered command as this project's recipe for `verb` (test, build…).
  saveRecipe: (id: number, body: { verb: string; cmd: string; cwd?: string }) =>
    j<{ ok: boolean }>(`/chat/sessions/${id}/recipes`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),
  // Decline the offer: the project stops being asked about this verb.
  declineRecipe: (id: number, verb: string) =>
    j<{ ok: boolean }>(`/chat/sessions/${id}/recipes/decline`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ verb, cmd: '' }),
    }),
  // Put files the agent changed without being asked back to how they were at
  // the start of the turn (`head0`, null when the turn started unversioned).
  revertPaths: (id: number, paths: string[], head0: string | null) =>
    j<{ ok: boolean; reverted: string[]; refused: string[] }>(`/chat/sessions/${id}/revert`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ paths, head0 }),
    }),
  worktreeMerge: (id: number) =>
    j<{ ok: boolean; message: string; reason?: string; merged?: number }>(
      `/chat/sessions/${id}/worktree/merge`, { method: 'POST' }),

  sessionLearn: (id: number, learn: boolean) =>
    j<ChatSession>(`/chat/sessions/${id}/learn`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ learn }),
    }),

  // ── Model registry — Settings page calls these via chatApi (the methods
  // live on `api`; delegate so `chatApi.addModel`/`syncModels`/etc. resolve
  // instead of throwing "$.addModel is not a function").
  models: api.models,
  addModel: api.addModel,
  updateModel: api.updateModel,
  deleteModel: api.deleteModel,
  applyModel: api.applyModel,
  autoAssign: api.autoAssign,
  syncModels: api.syncModels,
  approvalSettings: api.approvalSettings,
  setApprovalMode: api.setApprovalMode,
  sessionApprovals: api.sessionApprovals,
  setSessionApproval: api.setSessionApproval,
  sessionModel: api.sessionModel,
  setSessionModel: api.setSessionModel,
  clearSessionModel: api.clearSessionModel,
  responseLanguage: api.responseLanguage,
  setResponseLanguage: api.setResponseLanguage,
  providersTest: api.providersTest,
  testNative: api.testNative,
  // AgentSettings reads the per-role config through chatApi too; without this
  // delegation the call is undefined, throws, and the swallowed catch leaves
  // every agent dropdown stuck on "— pick a model —" despite saved config.
  agentsV2Config: api.agentsV2Config,

  chatModels: () => j<ChatModelsResponse>('/chat/models'),

  // (Re)load a model on the LM Studio host at a chosen context window.
  reloadModel: (model: string, context_length: number, ttl?: number) =>
    j<{ ok: boolean; model: string; context_length: number; parallel: number; ttl: number }>(
      '/chat/model/reload', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, context_length, ...(ttl ? { ttl } : {}) }),
    }),

  orchestratorModel: () =>
    j<{ provider: string; model: string; roles: string[]; models: { id: string; label: string }[] }>('/chat/orchestrator-model'),
  setOrchestratorModel: (model: string, provider?: string) =>
    j<{ ok: boolean; model: string; roles: string[] }>('/chat/orchestrator-model', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, ...(provider ? { provider } : {}) }),
    }),

  sessionCreate: (body?: { title?: string; cwd?: string; temporary?: boolean }) =>
    j<ChatSession>('/chat/sessions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    }),

  sessionGet: (id: number) =>
    j<{ session: ChatSession; messages: ChatMsg[] }>(`/chat/sessions/${id}`),

  // Per-turn action+response trace (from ~/.aiforge/chat_traces) for review.
  sessionTrace: (id: number) =>
    j<{ session_id: number; count: number; turns: ChatTraceTurn[] }>(
      `/chat/sessions/${id}/trace`),

  sessionRename: (id: number, title: string) =>
    j<ChatSession>(`/chat/sessions/${id}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title }),
    }),

  sessionDelete: (id: number) =>
    apiFetch(`/chat/sessions/${id}`, { method: 'DELETE' }).then(r => {
      if (!r.ok && r.status !== 204) throw new Error(`${r.status} ${r.statusText}`);
    }),
  // Leaving a temporary chat (also from a closing page: keepalive lets the
  // request outlive it).
  temporaryDiscard: (id: number) =>
    apiFetch(`/chat/sessions/${id}`, { method: 'DELETE', keepalive: true }).catch(() => undefined),

  // Resolve a pending approval gate (#1) — Approve/Reject a risky action.
  // `note` = optional guidance the user typed on the card; on reject it steers
  // the agent to adjust and continue instead of just stopping.
  approve: (id: number, decision: 'approve' | 'reject', seq?: number, note?: string) =>
    j<{ resolved: boolean; decision: string }>(`/chat/sessions/${id}/approve`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ decision, ...(seq != null ? { id: seq } : {}),
                             ...(note ? { note } : {}) }),
    }),

  // Workspace checkpoints (#3).
  checkpoints: (id: number) =>
    j<{ checkpoints: Array<{ sha: string; label: string; when: string }> }>(
      `/chat/sessions/${id}/checkpoints`),

  checkpointRestore: (id: number, sha: string,
                      opts?: { paths?: string[]; delete_orphans?: boolean }) =>
    j<{ ok: boolean; restored?: string; left_in_place?: string[];
        deleted?: string[]; error?: string }>(
      `/chat/sessions/${id}/checkpoints/restore`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ sha, ...opts }),
      }),
};

export function chatSessionMessageURL(id: number): string {
  return `${BASE}/chat/sessions/${id}/message`;
}

// Re-attach to an in-flight run after navigating back to the Chat view. The
// SSE stream replays the run's buffered events then tails live ones. The first
// event is {type:'attached', running} so the client knows if anything is live.
export function chatSessionAttachURL(id: number): string {
  return `${BASE}/chat/sessions/${id}/attach`;
}

// ── Chat image attachments ────────────────────────────────────────────────
export interface ChatMedia {
  id: number; session_id: number; filename: string; path: string;
  mime: string; description: string; created_at: string; auto_described?: boolean;
}
export function chatMediaUpload(sessionId: number, file: File): Promise<ChatMedia> {
  const fd = new FormData();
  fd.append('file', file);
  return apiFetch(`/chat/sessions/${sessionId}/media`, { method: 'POST', body: fd })
    .then(async r => { if (!r.ok) { throw new Error((await r.json().catch(() => ({}))).detail || `upload failed (${r.status})`); } return r.json(); });
}
export function chatMediaList(sessionId: number): Promise<{ media: ChatMedia[]; vision: boolean }> {
  return j(`/chat/sessions/${sessionId}/media`);
}
export function chatSessionSpec(sessionId: number): Promise<{ exists: boolean; path?: string; content?: string }> {
  return j(`/chat/sessions/${sessionId}/spec`);
}
export function chatMediaDescribe(mediaId: number, description: string): Promise<ChatMedia> {
  return j(`/chat/media/${mediaId}`, {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ description }),
  });
}
export function chatMediaDelete(mediaId: number): Promise<void> {
  return apiFetch(`/chat/media/${mediaId}`, { method: 'DELETE' }).then(r => {
    if (!r.ok && r.status !== 204) throw new Error(`${r.status} ${r.statusText}`);
  });
}
export function chatMediaRawURL(mediaId: number): string {
  return `${BASE}/chat/media/${mediaId}/raw`;
}
// A screenshot ui_check / browse took this turn (see /api/chat/captures).
export function chatCaptureURL(captureId: string): string {
  return `${BASE}/chat/captures/${encodeURIComponent(captureId)}`;
}

// Stop the in-flight run for a session (halts agents + kills subprocesses).
export function chatSessionStop(id: number): Promise<{ stopped: boolean }> {
  return apiFetch(`/chat/sessions/${id}/stop`, { method: 'POST' })
    .then(r => r.ok ? r.json() : { stopped: false })
    .catch(() => ({ stopped: false }));
}

// Force-reset ALL chat runs (kill all) — recovers from a wedged run that left a
// session stuck busy or a new chat waiting on the team run lock.
export function chatKillAll(): Promise<{ killed: number[]; count: number; team_lock_released: boolean }> {
  return apiFetch(`/chat/kill-all`, { method: 'POST' })
    .then(r => r.ok ? r.json() : { killed: [], count: 0, team_lock_released: false })
    .catch(() => ({ killed: [], count: 0, team_lock_released: false }));
}

// Steer the IN-FLIGHT run without stopping it (Gap A — mid-run steering).
// The message is queued and folded into the agent's context at its next step.
/** A message typed while the chat is busy. It goes to the running turn (the
 *  agent reads it at its next step); `as: 'task'` starts a side task instead. */
export function chatSideMessage(id: number, content: string, mode: string,
                                as: 'auto' | 'task' | 'steer' = 'auto'): Promise<SideAction> {
  return j<SideAction>(`/chat/sessions/${id}/side`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ content, mode, as }),
  });
}

export function chatSideTasks(id: number): Promise<{ tasks: SideTask[]; limit: number; running: boolean; bg_running?: number }> {
  return j(`/chat/sessions/${id}/tasks`);
}

export function chatSessionSteer(id: number, content: string): Promise<{ queued: boolean; unsupported?: boolean; reason?: string }> {
  return apiFetch(`/chat/sessions/${id}/steer`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ content }),
  })
    .then(r => r.ok ? r.json() : { queued: false })
    .catch(() => ({ queued: false }));
}


/** A predicted next step, emitted after the reply it follows.
 *
 * ``args`` are deliberately absent from the wire shape: the sentence is what
 * the user reads, and the argument values are the half that may carry a
 * credential.
 */
export interface Suggestion {
  id: string;
  action: string;
  tool: string;
  confidence: number;
  rationale: string;
  verdict: 'ACT' | 'OFFER';
}

/** One command of a chat in the Processes dock. */
export interface ChatProcess {
  id: string;
  cmd: string;
  label: string;
  cwd: string;
  started_at: number;      // epoch seconds
  ended_at?: number;
  running: boolean;
  code: number | null;
  stopped: string | null;  // who ended it, when not itself
  background: boolean;
  bytes: number[];         // per stream: stdout, stderr
  shown: number;           // > 0: the agent asked to show it (higher = newer)
  log_files: string[];     // log files it writes or follows (absolute paths)
  task?: { slug: string; title: string } | null;  // task-board item it ran under
  aka?: string;            // the foreground key it had before it was handed off
}

export interface ChatProcessChunk {
  text: string;
  start: number;
  next: number;
  size: number;
  skipped: number;
}

export function chatProcesses(id: number): Promise<{ processes: ChatProcess[] }> {
  return j(`/chat/sessions/${id}/processes`);
}

/** Output of one command from `offsets` on (one per stream; negative = last N bytes). */
export function chatProcessLog(id: number, key: string, offsets: number[], maxBytes = 64 * 1024):
    Promise<ChatProcess & { streams: ChatProcessChunk[] }> {
  const q = new URLSearchParams({ max_bytes: String(maxBytes) });
  if (offsets.length) q.set('offsets', offsets.join(','));
  return j(`/chat/sessions/${id}/processes/${encodeURIComponent(key)}/log?${q}`);
}

export function chatProcessKill(id: number, key: string): Promise<{ ok: boolean }> {
  return j(`/chat/sessions/${id}/processes/${encodeURIComponent(key)}/kill`, { method: 'POST' });
}

/** A log file of a command from `offset` on (negative = the last N bytes). */
export function chatProcessFile(id: number, key: string, path: string, offset: number,
                                maxBytes = 64 * 1024):
    Promise<ChatProcessChunk & { path: string; running: boolean }> {
  const q = new URLSearchParams({ path, offset: String(offset), max_bytes: String(maxBytes) });
  return j(`/chat/sessions/${id}/processes/${encodeURIComponent(key)}/file?${q}`);
}

/** Save a command's whole output, or one of its log files, as a file. */
export async function chatProcessDownload(id: number, key: string, path?: string): Promise<void> {
  const q = path ? `?${new URLSearchParams({ path })}` : '';
  const r = await apiFetch(`/chat/sessions/${id}/processes/${encodeURIComponent(key)}/download${q}`);
  if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
  const blob = await r.blob();
  const cd = r.headers.get('Content-Disposition') || '';
  const m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(cd);
  const name = m ? decodeURIComponent(m[1]) : (path ? path.split('/').pop() || 'log.txt' : `${key}.log`);
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

/** The Run overview: the chat's goals and what changed the course of the work. */
export type ChatGoal = { id: string; text: string; title?: string; status: 'open' | 'done' | 'dropped' | string;
                         turn?: number; closed_turn?: number;
                         /** open, but of an earlier message and not worked on now */
                         parked?: boolean };
export type ChatDecision = { t: number; by: 'you' | 'agent' | 'harness' | string;
                             kind: string; text: string; why?: string; turn?: number;
                             slug?: string };
export type ChatOverview = { goals: ChatGoal[]; now: string[]; current: string; asked: string;
                             decisions: ChatDecision[]; turn?: number | null };

export function chatOverview(id: number): Promise<ChatOverview> {
  return j<ChatOverview>(`/chat/sessions/${id}/overview`);
}

function goalCall(path: string, method: string, body?: object): Promise<ChatOverview> {
  return apiFetch(path, {
    method, headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  }).then(async r => {
    if (r.ok) return r.json();
    let why = `HTTP ${r.status}`;
    try {
      const d = (await r.json()).detail;
      if (typeof d === 'string' && d) why = d;          // a 422 sends a list
    } catch { /* keep the status */ }
    throw new Error(why);
  });
}

/** Edit a goal from the panel: its words, or open / done / dropped. */
export function chatGoalEdit(id: number, goalId: string,
                             change: { text?: string; status?: string }): Promise<ChatOverview> {
  return goalCall(`/chat/sessions/${id}/goals/${encodeURIComponent(goalId)}`, 'PATCH', change);
}

/** Drop a goal: the agent does no more work on it. */
export function chatGoalDrop(id: number, goalId: string): Promise<ChatOverview> {
  return goalCall(`/chat/sessions/${id}/goals/${encodeURIComponent(goalId)}`, 'DELETE');
}

/** Add a goal from the panel. */
export function chatGoalAdd(id: number, text: string): Promise<ChatOverview> {
  return goalCall(`/chat/sessions/${id}/goals`, 'POST', { text });
}

/** Work of a chat outside a turn: watches, background commands, scheduled jobs. */
/** One run of a schedule; ``ok`` null: stopped by the user, or outcome unknown. */
export type ChatJobRun = { started_at?: string | null; ended_at?: string | null; ok: boolean | null;
                           note?: string | null };
export type ChatBackgroundItem = {
  kind: 'watch' | 'command' | 'schedule' | 'side_task' | string; id: string; title: string;
  state: 'running' | 'scheduled' | 'queued' | 'done' | 'stopped' | string;
  since?: string; for_s?: number;
  cron?: string; next_run_at?: string; last_run_at?: string; expires_at?: string;
  last_error?: string | null;
  /** a schedule's last runs, newest first */
  runs?: ChatJobRun[];
  /** a side task: its own chat, and when it started / ended */
  chat_id?: number; started_at?: string | null; ended_at?: string | null;
};
export type ChatBackground = { items: ChatBackgroundItem[]; active: boolean;
                               /** a watch / command / scheduled run the stop link ends */
                               stoppable?: boolean };

export function chatBackground(id: number): Promise<ChatBackground> {
  return j<ChatBackground>(`/chat/sessions/${id}/background`);
}

/** Stop only the chat's background work (watches, background commands, the
 *  scheduled run in flight): not a live turn, not its services, not the schedule. */
export function chatBackgroundStop(id: number): Promise<ChatBackground> {
  return apiFetch(`/chat/sessions/${id}/background/stop`, { method: 'POST' })
    .then(r => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`))));
}
