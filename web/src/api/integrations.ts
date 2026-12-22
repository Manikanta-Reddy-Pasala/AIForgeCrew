import { j } from './core';

export type ConfluenceCfg = {
  base_url: string; user: string; insecure_tls: boolean; tls_no_verify?: boolean;
  has_token: boolean; env_managed: boolean;
};

export type GitlabCfg = {
  base_url: string; project: string; oauth: boolean; insecure_tls: boolean; tls_no_verify?: boolean;
  has_token: boolean; env_managed: boolean;
};

export type ScanCfg = { base_url: string; has_token: boolean; env_managed: boolean; tls_no_verify?: boolean };
export type ScanKind = 'sonar' | 'blackduck';

export type EmailCfg = {
  smtp_host: string; smtp_port: number; smtp_user: string; smtp_from: string;
  smtp_starttls: boolean; smtp_plain?: boolean;
  imap_host: string; imap_port: number; imap_user: string; imap_ssl: boolean;
  has_smtp_password: boolean; has_imap_password: boolean; env_managed: boolean;
  tls_no_verify?: boolean;
};

export type TriggerSource = 'jira' | 'gitlab' | 'github';

export type TriggerCfg = {
  enabled: boolean; label: string; keyword: string; bot_user: string;
  projects: string[]; project_map: Record<string, string>; allowed_authors: string[];
  interval_s: number; writeback: boolean; clarify: boolean; download_attachments: boolean;
  transitions: { enabled: boolean; started: string; pr: string; blocked: string; done: string };
  has_webhook_secret: boolean;
  status?: { active: boolean; last_poll?: number | null; last_error?: string;
             last_result?: { scanned?: number; created?: number; updated?: number; posted?: number; at?: string } };
};

export type TriggersState = {
  enabled: boolean;
  sources: Record<TriggerSource, TriggerCfg>;
  github: { base_url: string; has_token: boolean; env_managed: boolean };
  webhook_paths: Record<TriggerSource, string>;
};

export type TriggerTest = {
  ok: boolean; user?: string; bot?: string; error?: string; detail?: string; hint?: string;
  projects?: { project: string; ok: boolean; error?: string }[];
};

export const triggersApi = {
  get: () => j<TriggersState>('/integrations/triggers'),
  set: (source: TriggerSource, cfg: Partial<Omit<TriggerCfg, 'has_webhook_secret' | 'status' | 'transitions'>> & {
    transitions?: Partial<TriggerCfg['transitions']>;
    webhook_secret?: string; github_token?: string; github_base_url?: string;
  }) =>
    j<TriggerCfg>(`/integrations/triggers/${source}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(cfg),
    }),
  test: (source: TriggerSource) =>
    j<TriggerTest>(`/integrations/triggers/${source}/test`, { method: 'POST' }),
  poll: (source: TriggerSource) =>
    j<{ ok: boolean; scanned?: number; created?: number; error?: string; skipped?: string }>(
      `/integrations/triggers/${source}/poll`, { method: 'POST' }),
};

export const integrationsApi = {
  getConfluence: () => j<ConfluenceCfg>('/integrations/confluence'),
  setConfluence: (cfg: { base_url?: string; token?: string; user?: string; insecure_tls?: boolean; tls_no_verify?: boolean }) =>
    j<ConfluenceCfg>('/integrations/confluence', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(cfg),
    }),
  testConfluence: () =>
    j<{ ok: boolean; base_url?: string; auth?: string; error?: string; detail?: string; hint?: string; denied_reason?: string; token_used?: string; env_override?: string[] }>(
      '/integrations/confluence/test', { method: 'POST' }),

  getJira: () => j<ConfluenceCfg>('/integrations/jira'),
  setJira: (cfg: { base_url?: string; token?: string; user?: string; insecure_tls?: boolean; tls_no_verify?: boolean }) =>
    j<ConfluenceCfg>('/integrations/jira', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(cfg),
    }),
  testJira: () =>
    j<{ ok: boolean; base_url?: string; auth?: string; user?: string; error?: string; detail?: string; hint?: string; denied_reason?: string; token_used?: string; env_override?: string[] }>(
      '/integrations/jira/test', { method: 'POST' }),

  getGitlab: () => j<GitlabCfg>('/integrations/gitlab'),
  setGitlab: (cfg: { base_url?: string; token?: string; project?: string; oauth?: boolean; insecure_tls?: boolean; tls_no_verify?: boolean }) =>
    j<GitlabCfg>('/integrations/gitlab', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(cfg),
    }),
  testGitlab: () =>
    j<{ ok: boolean; base_url?: string; auth?: string; user?: string; error?: string; detail?: string; hint?: string; token_used?: string; env_override?: string[] }>(
      '/integrations/gitlab/test', { method: 'POST' }),

  getScan: (kind: ScanKind) => j<ScanCfg>(`/integrations/${kind}`),
  setScan: (kind: ScanKind, cfg: { base_url?: string; token?: string; tls_no_verify?: boolean }) =>
    j<ScanCfg>(`/integrations/${kind}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(cfg),
    }),
  testScan: (kind: ScanKind) =>
    j<{ ok: boolean; base_url?: string; user?: string; version?: string; error?: string; detail?: string; hint?: string; token_used?: string; env_override?: string[] }>(
      `/integrations/${kind}/test`, { method: 'POST' }),

  getSessionCookie: (name: string) =>
    j<{ has_cookie: boolean; cookie_names?: string[] }>(`/integrations/${name}/session-cookie`),
  setSessionCookie: (name: string, cookie: string) =>
    j<{ has_cookie: boolean; cookie_names?: string[] }>(`/integrations/${name}/session-cookie`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ cookie }),
    }),

  getGatewayLogin: (name: string) =>
    j<GatewayLoginStatus>(`/integrations/${name}/gateway-login`),
  gatewaySignIn: (name: string, user: string, password: string) =>
    j<GatewayLoginStatus & { ok?: boolean; error?: string; cookies?: string[] }>(`/integrations/${name}/gateway-login`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user, password }),
    }),
  gatewayForget: (name: string) =>
    j<GatewayLoginStatus>(`/integrations/${name}/gateway-login`, { method: 'DELETE' }),

  getEmail: () => j<EmailCfg>('/integrations/email'),
  setEmail: (cfg: {
    smtp_host?: string; smtp_port?: number; smtp_user?: string; smtp_password?: string;
    smtp_from?: string; smtp_starttls?: boolean; smtp_plain?: boolean;
    imap_host?: string; imap_port?: number; imap_user?: string; imap_password?: string;
    imap_ssl?: boolean; tls_no_verify?: boolean;
  }) =>
    j<EmailCfg>('/integrations/email', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(cfg),
    }),
  testEmail: () =>
    j<{
      ok: boolean; error?: string; hint?: string; warning?: string;
      smtp?: { ok: boolean; host?: string; port?: number; user?: string; error?: string } | null;
      imap?: { ok: boolean; host?: string; port?: number; user?: string; error?: string } | null;
    }>('/integrations/email/test', { method: 'POST' }),
};

export interface GatewayLoginStatus { has_login: boolean; user: string; last_login_at: number }
