// Inline completion — the pure parts (no `vscode` import, so node:test can run
// them): which documents and cursor positions to complete at all, how much of
// the file goes to the server, the cancellable debounce, and the last trim of
// the answer before it becomes ghost text.

export type CompleteSettings = {
  enabled: boolean;
  debounceMs: number;
  maxLines: number;
  maxFileKb: number;
};

export const DEFAULTS: CompleteSettings = {
  enabled: true, debounceMs: 250, maxLines: 12, maxFileKb: 1024,
};

/** Chars sent before / after the cursor. The server trims again (its own
 *  limits win); sending more than it keeps only costs upload time. */
export const PREFIX_CHARS = 4000;
export const SUFFIX_CHARS = 1500;

// Documents that hold code a person is editing. Output panels, git views,
// the SCM commit box and the like get no completions.
const SCHEMES = new Set(['file', 'untitled', 'vscode-remote', 'vscode-notebook-cell',
                         'vscode-vfs', 'vscode-userdata']);

export function settingsFrom(get: <T>(key: string, def: T) => T): CompleteSettings {
  const num = (k: string, d: number, lo: number, hi: number) => {
    const v = Number(get(k, d));
    return Number.isFinite(v) ? Math.min(hi, Math.max(lo, Math.round(v))) : d;
  };
  return {
    enabled: get('autocomplete.enabled', DEFAULTS.enabled) !== false,
    debounceMs: num('autocomplete.debounceMs', DEFAULTS.debounceMs, 0, 5000),
    maxLines: num('autocomplete.maxLines', DEFAULTS.maxLines, 1, 200),
    maxFileKb: num('autocomplete.maxFileKb', DEFAULTS.maxFileKb, 1, 1_000_000),
  };
}

/** Why a document gets no completion, or null when it does. */
export function skipDocument(scheme: string, length: number, s: CompleteSettings): string | null {
  if (!s.enabled) return 'off';
  if (!SCHEMES.has(scheme)) return 'scheme';
  if (length > s.maxFileKb * 1024) return 'large';
  return null;
}

/** Why this cursor position gets no completion, or null. Inside a word
 *  (``fo|o``) a suggestion would split it; everything else — comments
 *  included — is fair game. */
export function skipPosition(prefix: string, suffix: string): string | null {
  const after = suffix.slice(0, 1);
  if (/[\w$]/.test(after)) return 'mid-word';
  if (!prefix.trim() && !suffix.trim()) return 'empty';
  return null;
}

export function sliceAround(text: string, offset: number,
                            before = PREFIX_CHARS, after = SUFFIX_CHARS): { prefix: string; suffix: string } {
  return {
    prefix: text.slice(Math.max(0, offset - before), offset),
    suffix: text.slice(offset, offset + after),
  };
}

/** Wait ``ms``; false when cancelled first (a keystroke came in). */
export function debounce(ms: number, isCancelled: () => boolean,
                         onCancel: (fn: () => void) => { dispose(): void }): Promise<boolean> {
  if (isCancelled()) return Promise.resolve(false);
  if (ms <= 0) return Promise.resolve(true);
  return new Promise(resolve => {
    let sub: { dispose(): void } | undefined;
    const timer = setTimeout(() => { sub?.dispose(); resolve(!isCancelled()); }, ms);
    sub = onCancel(() => { clearTimeout(timer); sub?.dispose(); resolve(false); });
  });
}

/** The server already cleaned the answer; keep the line cap the user set and
 *  drop a suggestion that is only whitespace. */
export function finalText(completion: string, maxLines: number): string {
  if (!completion || !completion.trim()) return '';
  const lines = completion.split('\n');
  return lines.slice(0, Math.max(1, maxLines)).join('\n').replace(/\s+$/, '');
}
