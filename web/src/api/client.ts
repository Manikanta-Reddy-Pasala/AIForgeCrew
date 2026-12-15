import { j, apiFetch, authHeaders } from './core';
import type {
  RegistryModel, ModelInput, LlmSettings, LlmSettingsInput,
  AgentRole, AgentRoleConfig, AgentRoleConfigInput, ProviderCatalog, LlmUsage,
} from './agents';
import type {
  MemorySource, MemoryOverview, SyncStatus, SyncRow,
} from './memory';
import type { WorkflowSpec, RoutePreview } from './workflows';
import type { JobPreview, JobDraft, Job } from './jobs';

/** Where each allowed host came from. `derived` is read-only here: it follows
 *  the integration config, so the way to remove one is to unconfigure the
 *  integration rather than prune a list that will silently regrow. */
export type EgressHosts = {
  /** Isolated docker mode: the NETWORK allowlist as the box sees it
   *  (read-only mount). Edited through /egress-admin/ (networkAllowlist…). */
  network?: { isolated: boolean; mode?: 'guarded' | 'isolated'; hosts: string[]; allow_all?: boolean } | null;
  /** Admin switch: any host may be reached (reads). Writes stay limited. */
  allow_all?: boolean;
  derived: string[];
  extra_hosts: string[];
  env: string[];
  effective: string[];
  /** The subset that may RECEIVE data. Hosts you add here are read-only:
   *  adding a docs site must not also create somewhere to post to. */
  writable: string[];
};

/** The English variety and tone every model writes in. `language` is
 *  "en-IN" / "en-US", `style` "simple" / "formal"; "" = no preference. */
export type ResponseLanguage = {
  language: string;
  style: string;
  options: { code: string; label: string }[];
  styles: { code: string; label: string }[];
};

/** The certificate authority this box trusts. `source` is an env var name,
 *  "ui" for one saved from this screen, or "" when there is none — an env-set
 *  bundle wins, so the screen says so instead of pretending the box is
 *  editable. */
/** Settings → Network: the explicit "Don't verify TLS certificates" switch
 *  (net.tls). `scopes` are the service scopes; `integrations` mirror the
 *  per-integration checkboxes (saved on each integration card). */
/** Settings → Browser: saved logins for the browse tool (opt-in). */
export interface BrowserLoginsStatus {
  keep_logins: boolean;
  sites: string[];
  enabled: boolean;
  env_managed: boolean;
  saved_sites: string[];
}

export type TlsStatus = {
  insecure_all: boolean;
  env_insecure_all: boolean;
  scopes: Record<string, boolean>;
  integrations: Record<string, boolean>;
  ca_bundle: string;
};

export type CaStatus = {
  configured: boolean;
  source: string;
  path: string;
  readable: boolean;
  /** Only what the operator supplied — pasted in, or dropped into the ca/
   *  folder. NOT the bundle in force: that is merged with the platform's own
   *  roots, and listing those buried the one certificate they added. */
  certificates: { sha256: string; subject: string; issuer: string;
                  not_after: string; kind: string; is_ca: boolean;
                  origin: 'ui' | 'dropped'; file: string }[];
  /** How many certificates the bundle in force holds in total, and how many of
   *  those are not the operator's — shown as a count, so nothing is hidden. */
  bundle_total: number;
  others_in_bundle: number;
  /** Things worth saying out loud — an intermediate whose root is missing,
   *  or a server certificate pasted in place of a CA. Never a refusal: most
   *  servers send their chain, so the bundle still works. */
  warnings: string[];
  applies_to: string[];
};

// The model one chat runs on: its own pick (own: true), else the global one.
export interface SessionModel {
  model: string | null; base_url: string; provider: string | null;
  own: boolean; active: boolean; warning?: string | null;
  // Set when the pick was made while the chat's turn runs: "retrying" = the
  // request waiting on the old model was aborted and the step is sent again
  // on this one; "next_step" = nothing was in flight, the next step uses it.
  switch?: 'retrying' | 'next_step';
}

// Chat failover (Settings): the 1-3 registry models a turn switches to when
// its model stops answering, and the two thresholds.
export interface ChatFailover {
  models: string[];
  stall_s: number; fails: number;
  stall_s_saved: number | null; fails_saved: number | null;
  enabled: boolean; max_models: number;
  options: { id: string; label: string; model: string; base_url: string }[];
}

export const api = {
  health:   () => j<any>('/health'),
  // Machine-wide LLM request meter for the toolbar badge. `series=false` skips
  // the 60-bucket sparkline when the panel is closed and nothing draws it.
  llmUsage: (series = true) =>
    j<LlmUsage>(`/llm/usage?series=${series ? 'true' : 'false'}`),
  agents:   () => j<any[]>('/agents'),
  // ── Egress allowlist ───────────────────────────────────────────
  // Enforcement is always on and the list defaults to DENY, so the GET returns
  // the DERIVED entries too (the configured integrations + the model
  // endpoint). The screen has to show them or an operator re-adds their Jira
  // host by hand and then finds that deleting it changes nothing.
  egressHosts: () => j<EgressHosts>('/runtime/egress_hosts'),
  setEgressHosts: (extra_hosts: string[], allow_all?: boolean) =>
    j<EgressHosts & { ok: boolean }>('/runtime/egress_hosts', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(allow_all === undefined ? { extra_hosts } : { extra_hosts, allow_all }),
    }),
  // ── Local certificate authority ─────────────────────────────────
  // An internal CA has to be trustable from the screen: the alternative is
  // editing a unit file and restarting, which is why "CERTIFICATE_VERIFY_
  // FAILED" used to be a dead end for anyone without shell access.
  ca: () => j<CaStatus>('/runtime/ca'),
  tls: () => j<TlsStatus>('/runtime/tls'),
  browserLogins: () => j<BrowserLoginsStatus>('/runtime/browser-logins'),
  setBrowserLogins: (body: { keep_logins?: boolean; sites?: string[] }) =>
    j<BrowserLoginsStatus & { ok: boolean }>('/runtime/browser-logins', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),
  forgetBrowserLogins: () =>
    j<BrowserLoginsStatus & { ok: boolean; forgotten: number }>('/runtime/browser-logins/forget', {
      method: 'POST',
    }),
  setTls: (body: { insecure_all?: boolean; scopes?: Record<string, boolean> }) =>
    j<TlsStatus & { ok: boolean }>('/runtime/tls', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),
  addCa: (pem: string) =>
    j<CaStatus & { ok: boolean; count: number }>('/runtime/ca', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ pem }),
    }),
  removeCa: (sha256: string) =>
    j<CaStatus & { ok: boolean }>(`/runtime/ca/${sha256}`,
                                  { method: 'DELETE' }),
  saveCa: (pem: string) =>
    j<CaStatus & { ok: boolean; saved: number }>('/runtime/ca', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ pem }),
    }),
  clearCa: () =>
    j<CaStatus & { ok: boolean; removed: boolean }>('/runtime/ca',
                                                    { method: 'DELETE' }),
  // ── Model registry (simplified Settings) ────────────────────────
  models: () => j<{ models: RegistryModel[] }>('/agents/models'),
  addModel: (body: ModelInput) =>
    j<RegistryModel>('/agents/models', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),
  updateModel: (id: string, body: ModelInput) =>
    j<RegistryModel>(`/agents/models/${id}`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),
  deleteModel: (id: string) =>
    apiFetch(`/agents/models/${id}`, { method: 'DELETE' }).then(r => {
      if (!r.ok && r.status !== 204) throw new Error(`${r.status} ${r.statusText}`);
    }),
  // Native tool-calling test: sends a real tools request to {base_url}/chat/
  // completions (the exact chat url) and reports whether the model returns a
  // tool_calls reply. Diagnoses "the model doesn't respond" when native FC is
  // on. Key is recovered server-side from a saved role sharing the base_url.
  testNative: (base_url: string, model: string) =>
    j<{ ok: boolean; model: string; url: string; verdict: string;
        results: Record<string, { ok: boolean; tool_calls?: boolean;
          finish_reason?: string; content_preview?: string; http?: number;
          error?: string }> }>('/providers/test-native', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ base_url, model, insecure_tls: true }),
    }),
  applyModel: (id: string, roles: string[]) =>
    j<{ applied: string[]; errors: Record<string, string> }>(`/agents/models/${id}/apply`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ roles }),
    }),
  syncModels: () => j<{ added: string[]; count: number }>('/agents/models/sync', { method: 'POST' }),
  // Per-chat-mode approval toggles (Chat / Plan / Pipeline). true = that mode
  // pauses for human Approve/Reject on ask-policy / review-gated tools.
  approvalSettings: () =>
    j<{ chat: boolean; plan: boolean; pipeline: boolean }>('/chat/approval-settings'),
  setApprovalMode: (mode: 'chat' | 'plan' | 'pipeline', enabled: boolean) =>
    j<{ chat: boolean; plan: boolean; pipeline: boolean }>(`/chat/approval-settings/${mode}`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    }),
  // One chat's own toggles: its choice per mode, else the Settings default.
  sessionApprovals: (sessionId: number) =>
    j<{ chat: boolean; plan: boolean; pipeline: boolean }>(`/chat/sessions/${sessionId}/approvals`),
  setSessionApproval: (sessionId: number, mode: 'chat' | 'plan' | 'pipeline', enabled: boolean) =>
    j<{ chat: boolean; plan: boolean; pipeline: boolean }>(`/chat/sessions/${sessionId}/approvals/${mode}`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    }),
  sessionModel: (sessionId: number) =>
    j<SessionModel>(`/chat/sessions/${sessionId}/model`),
  setSessionModel: (sessionId: number, model: string, provider?: string, baseUrl?: string) =>
    j<SessionModel>(`/chat/sessions/${sessionId}/model`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, ...(provider ? { provider } : {}),
                             ...(baseUrl ? { base_url: baseUrl } : {}) }),
    }),
  clearSessionModel: (sessionId: number) =>
    j<SessionModel>(`/chat/sessions/${sessionId}/model`, { method: 'DELETE' }),
  chatFailover: () => j<ChatFailover>('/chat/failover'),
  setChatFailover: (models: string[], stall_s: number | null, fails: number | null) =>
    j<ChatFailover>('/chat/failover', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ models, stall_s, fails }),
    }),
  responseLanguage: () => j<ResponseLanguage>('/chat/response-language'),
  setResponseLanguage: (change: { language?: string; style?: string }) =>
    j<ResponseLanguage>('/chat/response-language', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(change),
    }),
  // Capability-based auto-assignment: thinking→reasoning model, coder→fast coder,
  // vision→vision model. Applies to every archetype internally.
  autoAssign: () =>
    j<{ assignments: Record<string, string>; applied: boolean }>('/agents/auto-assign', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    }),

  llmSettings: () =>
    j<LlmSettings>('/runtime/llm-settings'),
  setLlmSettings: (vals: LlmSettingsInput) =>
    j<LlmSettings>('/runtime/llm-settings', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(vals),
    }),
  tickets:  (qs: Record<string, string> = {}) =>
    j<any[]>(`/tickets?${new URLSearchParams(qs).toString()}`),
  ticket:   (id: string) => j<any>(`/tickets/${id}`),
  create:   (body: any) => j<any>('/tickets', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }),
  patch:    (id: string, body: any) => j<any>(`/tickets/${id}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }),
  delete:   (id: string) => j<any>(`/tickets/${id}`, {
    method: 'DELETE',
  }),
  resetTickets: () => j<{ ok: boolean; deleted: number }>('/tickets/reset', { method: 'POST' }),
  resetChats:   () => j<{ ok: boolean; deleted: number }>('/chat/sessions/reset', { method: 'POST' }),
  libraryList:   (kind: string) => j<any[]>(`/library/${kind}`),
  libraryCreate: (kind: string, body: any) => j<any>(`/library/${kind}`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  }),
  libraryGenerate: (kind: string, prompt: string) => j<{ ok: boolean; draft: string }>(`/library/${kind}/generate`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ prompt }),
  }),
  libraryDelete: (kind: string, name: string) =>
    j<any>(`/library/${kind}/${encodeURIComponent(name)}`, { method: 'DELETE' }),
  libraryClear: (kind: string) => j<{ ok: boolean; removed: number }>(`/library/${kind}`, { method: 'DELETE' }),
  comment:  (id: string, body: string) => j<any>(`/tickets/${id}/comments`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ body, author: 'human' }),
  }),
  runParallel: (id: string) =>
    j<{ started: boolean; subtasks: number }>(`/tickets/${id}/run-parallel`, { method: 'POST' }),
  // ── Memory sync (hub, groups, outbound filter) ──────────────────
  // One read for the whole settings panel: the record the sync cycle writes,
  // never a live probe — a page load must not be what discovers the admin is
  // down, because that turns a render into a twenty-second hang.
  syncStatus: () => j<SyncStatus>('/memory/sync/status'),
  syncJoinGroup: (group: string) =>
    j<{ group: string }>('/memory/sync/group', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ group }),
    }),
  // Both answers are recorded. A dismissal is the clearer signal of the two.
  suggestionOutcome: (id: string, accepted: boolean) =>
    j<{ ok: boolean }>(`/chat/suggestion/${encodeURIComponent(id)}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ accepted }),
    }),
  syncNow: () => j<{ rows: SyncRow[] }>('/memory/sync/now', { method: 'POST' }),
  // Naming an admin makes this machine a spoke. An empty url clears it, which
  // hands the decision back to AIFORGE_ADMIN_URL — and with neither set, this
  // machine is the admin again.
  syncSetAdmin: (url: string) =>
    j<{ admin: string; pinned_by_env: boolean }>('/memory/sync/admin', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url }),
    }),
  memoryStats:  () => j<any>('/memory/stats'),
  memorySearch: (q: string, role = 'planner', topK = 12) =>
    j<{
      query: string; used_sources: string[];
      groups: { vector: any[]; md: any[]; other: any[] };
      hits: any[];
    }>(`/memory/search?q=${encodeURIComponent(q)}&role=${role}&top_k=${topK}`),
  // Markdown-file memory (human-readable notes on disk + searchable)
  memoryFiles: () => j<any[]>('/memory/files'),
  memoryFileGet: (name: string) => j<any>(`/memory/files/${encodeURIComponent(name)}`),
  memoryFileCreate: (body: { title: string; text: string; kind?: string; tags?: string[] }) =>
    j<any>('/memory/files', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),
  memoryFilesIngest: () => j<any>('/memory/files/ingest', { method: 'POST' }),
  memoryFilesCompact: (opts?: { group_by?: string; dry_run?: boolean; summarize?: boolean }) => {
    const p = new URLSearchParams();
    if (opts?.group_by) p.set('group_by', opts.group_by);
    if (opts?.dry_run) p.set('dry_run', 'true');
    if (opts?.summarize === false) p.set('summarize', 'false');
    return j<{ ok: boolean; dry_run: boolean; group_by: string;
      groups: Record<string, number>; files_in: number; files_out: number;
      compacted?: string[]; summarized?: string[]; archive?: string; note?: string }>(
      `/memory/files/compact?${p.toString()}`, { method: 'POST' });
  },
  memoryCompactAll: () => j<any>('/memory/compact-all', { method: 'POST' }),
  memoryCompactAllStatus: () => j<{ running: boolean; done: boolean;
    current: string | null;
    sub: { done: number; total: number; key: string } | null;
    steps_done: string[]; total_steps: number;
    error: string | null; elapsed_s: number; result: any }>(
    '/memory/compact-all/status'),
  memoryOkr: () => j<{ ok: boolean; counts: Record<string, number>;
    active_kr: string | null; nodes: any[] }>('/memory/okf'),
  memoryOkrSetActive: (active_kr: string | null) =>
    j<any>('/memory/okf/active', { method: 'POST', body: JSON.stringify({ active_kr }) }),
  memoryOkrMigrate: () => j<{ ok: boolean; migrated: number; topics: number }>(
    '/memory/okf/migrate', { method: 'POST' }),
  memoryFilesCleanup: (dry_run?: boolean) =>
    j<{ ok: boolean; folded?: number; facts?: number; stale?: string[]; count?: number }>(
      `/memory/files/cleanup${dry_run ? '?dry_run=true' : ''}`, { method: 'POST' }),
  memoryFileDelete: (name: string) =>
    j<any>(`/memory/files/${encodeURIComponent(name)}`, { method: 'DELETE' }),
  memoryValidatePath: (location: string) =>
    j<{ ok: boolean; resolved: string; exists: boolean; is_dir: boolean;
        code_files: number; doc_files: number; sample: string[]; message: string }>(
      '/memory/validate-path', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ location }),
      }),
  memorySources: () => j<MemorySource[]>('/memory/sources'),
  memorySourceCreate: (body: { kind: string; location: string; name?: string }) =>
    j<MemorySource>('/memory/sources', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),
  memorySourceDelete: (id: number) =>
    apiFetch(`/memory/sources/${id}`, { method: 'DELETE' }).then(r => {
      if (!r.ok && r.status !== 204) throw new Error(`${r.status} ${r.statusText}`);
    }),
  memorySourceIndex: (id: number) =>
    j<MemorySource>(`/memory/sources/${id}/index`, { method: 'POST' }),
  memorySourceUpload: async (file: File, name?: string): Promise<MemorySource> => {
    const fd = new FormData();
    fd.append('file', file);
    if (name) fd.append('name', name);
    const r = await apiFetch(`/memory/sources/upload`, { method: 'POST', body: fd });
    if (!r.ok) {
      let detail = '';
      try { const b = await r.json(); detail = b?.detail || b?.error || ''; } catch { /* ignore */ }
      throw new Error(`${r.status} ${r.statusText}${detail ? ' — ' + detail : ''}`);
    }
    return r.json();
  },
  // Memory admin — per-datasource overview + DESTRUCTIVE clear (confirm-guarded).
  memoryOverview: () => j<MemoryOverview>('/memory/overview'),
  memoryClearStore: (store: string) =>
    j<any>(`/memory/clear/${encodeURIComponent(store)}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ confirm: true }),
    }),
  memoryClearAll: () =>
    j<any>('/memory/clear-all', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ confirm: true }),
    }),
  chatRetain: (p: {
    query: string; answer: string; worked: boolean;
    topic?: string; hit_refs?: string[];
  }) => j<any>('/chat/retain', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(p),
  }),
  chatAsk: (query: string, topK = 12) => j<any>('/chat/ask', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ query, top_k: topK, role: 'planner' }),
  }),
  agentConfig:    () => j<any>('/config/agents'),
  setAgentConfig: (role: string, provider: string, model: string) =>
    j<any>(`/config/agents/${role}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider, model }),
    }),

  // ── v2 archetype config (used by the Settings page) ─────────────
  // GET  → { [role]: AgentRoleConfig }   (5 v5 archetypes)
  // GET  → ProviderCatalog[]             (3 providers + their models)
  // PUT  → AgentRoleConfig (echo)        (404 unknown role / 400 bad input)
  agentsV2Config:    () => j<Record<AgentRole, AgentRoleConfig>>(
    '/agents/v2/config',
  ),
  agentsV2Providers: () => j<ProviderCatalog[]>('/agents/v2/providers'),
  setAgentV2Config:  (role: AgentRole, body: AgentRoleConfigInput) =>
    j<AgentRoleConfig & { role: AgentRole }>(`/agents/v2/${role}/config`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),

  // Profile presets — bulk-assign one (provider, model) to all 9 archetypes.
  agentsV2Profiles: () => j<{
    profiles: Array<{ name: string; provider: string; model: string }>;
  }>('/agents/v2/profiles'),
  applyAgentV2Profile: (name: string) =>
    j<{ profile: string; roles: Record<AgentRole, AgentRoleConfig> }>(
      `/agents/v2/profile/${name}`,
      { method: 'PUT' },
    ),
  resetAgentsV2: (keepDefault = false) =>
    j<{ ok: boolean; removed?: boolean | string; path?: string; note?: string }>(
      `/agents/v2/reset${keepDefault ? '?keep_default=true' : ''}`,
      { method: 'POST' },
    ),

  getForceFullPipeline: () =>
    j<{ enabled: boolean }>('/runtime/force_full_pipeline'),
  setForceFullPipeline: (enabled: boolean) =>
    j<{ enabled: boolean; persisted: boolean }>('/runtime/force_full_pipeline', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    }),

  getCompaction: () =>
    j<{ disabled: boolean }>('/runtime/compaction'),
  setCompaction: (disabled: boolean) =>
    j<{ disabled: boolean; persisted: boolean }>('/runtime/compaction', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ disabled }),
    }),

  // Test an OpenAI-compatible endpoint reachability. `insecure_tls` skips
  // TLS verification for this probe (self-signed / internal HTTPS box).
  // `role` lets the server fill a blank base_url/api_key from that role's
  // saved config — so Test works after Save without re-typing the token.
  providersTest: (base_url: string, api_key?: string, insecure_tls?: boolean,
                  role?: string) =>
    j<{ ok: boolean; models?: string[]; error?: string }>('/providers/test', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ base_url, api_key, insecure_tls: !!insecure_tls, role }),
    }),

  // Workflow registry + route detection
  workflows: () => j<WorkflowSpec[]>('/workflows'),
  workflowPreview: (body: string, opts: {
    title?: string;
    attachments?: string[];
    intent?: any;
  } = {}) => j<RoutePreview>('/workflows/preview', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      body,
      title: opts.title || '',
      attachments: opts.attachments || [],
      intent: opts.intent || null,
    }),
  }),
  setRoute: (id: string, route: 'code' | 'workflow',
             workflowId?: string) =>
    j<any>(`/tickets/${id}/route`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        route,
        route_workflow: workflowId || null,
        route_source: 'manual',
        route_confidence: 1.0,
      }),
    }),

  // ── Scheduled jobs (NL → cron → recurring tickets) ───────────────
  previewJob: (instructions: string) =>
    j<JobPreview>('/jobs/preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ instructions }),
    }),
  createJob: (draft: JobDraft) =>
    j<Job>('/jobs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(draft),
    }),
  listJobs: () => j<Job[]>('/jobs'),
  patchJob: (id: number, patch: Partial<JobDraft & { enabled: boolean }>) =>
    j<Job>(`/jobs/${id}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    }),
  deleteJob: (id: number) =>
    j<{ ok: boolean }>(`/jobs/${id}`, { method: 'DELETE' }),
  runJobNow: (id: number) =>
    j<{ ok: boolean; job: Job }>(`/jobs/${id}/run-now`, { method: 'POST' }),
};

// ── Network allowlist (isolated docker mode) ──────────────────────
// The egress controller OUTSIDE the box, through the UI front door
// (/egress-admin/, which refuses the box's own network and the proxy). Not
// under /api: the box's API cannot change it.
export type NetworkAllowChange = { at: string; by: string; added: string[]; removed: string[] };

export async function setNetworkAllowlist(hosts: string[], allowAll?: boolean): Promise<string[]> {
  const r = await fetch('/egress-admin/api/hosts', {
    method: 'PUT', headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify(allowAll === undefined ? { hosts } : { hosts, allow_all: allowAll }),
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d?.error || `${r.status} ${r.statusText}`);
  return d.hosts as string[];
}

export async function networkAllowChanges(): Promise<NetworkAllowChange[]> {
  try {
    const r = await fetch('/egress-admin/api/changes', { cache: 'no-store', headers: authHeaders() });
    return r.ok ? ((await r.json()).changes || []) : [];
  } catch {
    return [];
  }
}
