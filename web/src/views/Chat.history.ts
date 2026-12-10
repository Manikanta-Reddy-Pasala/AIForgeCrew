// Composer history: ↑ / ↓ walk back through what you typed before (sent
// messages, steers, replies), like a shell. Kept in localStorage across chats.
//
// ↑ only acts when the caret is on the first line (↓: last line), so moving
// inside a multi-line draft still works. Leaving the newest entry with ↓ puts
// back the draft you had before you started browsing.

const KEY = 'aiforge.chat.inputHistory';
const MAX = 200;

export function loadHistory(): string[] {
  try {
    const v = JSON.parse(localStorage.getItem(KEY) || '[]');
    return Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string') : [];
  } catch {
    return [];
  }
}

/** Remember one typed text (newest last; a repeat moves to the end). */
export function rememberInput(text: string): void {
  const t = text.trim();
  if (!t) return;
  const list = loadHistory().filter(x => x !== t);
  list.push(t);
  try {
    localStorage.setItem(KEY, JSON.stringify(list.slice(-MAX)));
  } catch { /* storage full or blocked: history is a nicety */ }
}

export type HistoryCursor = { index: number | null; draft: string };

export const freshCursor = (): HistoryCursor => ({ index: null, draft: '' });

/** The text to show after ↑ ('up') or ↓ ('down'), or null when nothing moves.
 *  `cursor` is updated in place. */
export function step(cursor: HistoryCursor, dir: 'up' | 'down', current: string): string | null {
  const list = loadHistory();
  if (!list.length) return null;
  if (dir === 'up') {
    if (cursor.index === null) {
      cursor.draft = current;
      cursor.index = list.length - 1;
    } else if (cursor.index > 0) {
      cursor.index -= 1;
    } else {
      return null;                       // already at the oldest
    }
    return list[cursor.index];
  }
  if (cursor.index === null) return null; // not browsing: ↓ does nothing
  if (cursor.index < list.length - 1) {
    cursor.index += 1;
    return list[cursor.index];
  }
  cursor.index = null;                   // past the newest: your draft again
  return cursor.draft;
}

/** True when the caret sits on the first (↑) or last (↓) line of the box. */
export function atEdge(el: HTMLTextAreaElement, dir: 'up' | 'down'): boolean {
  if (el.selectionStart !== el.selectionEnd) return false;
  const pos = el.selectionStart;
  return dir === 'up'
    ? !el.value.slice(0, pos).includes('\n')
    : !el.value.slice(pos).includes('\n');
}
