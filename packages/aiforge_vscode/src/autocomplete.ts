// Tab autocomplete: ghost text from AIForge's POST /api/complete.
//
// VS Code asks on every pause in typing and cancels the token on the next
// keystroke. We wait out a short debounce first (most asks are cancelled
// before it ends, so no request is sent at all), and abort the HTTP request
// when the token is cancelled — the server then cancels its model call.
// Tab accepts (VS Code's default); Ctrl/Cmd+→ accepts word by word. Nothing
// is recorded or sent anywhere but the AIForge API.
import * as vscode from 'vscode';
import { Api, CompleteBody } from './api';
import { debounce, finalText, settingsFrom, skipDocument, skipPosition, sliceAround } from './completeLogic';

const SECTION = 'aiforge';
const CONTEXT_CHARS = 600;      // per other visible editor
const CONTEXT_EDITORS = 2;

export function readSettings() {
  const c = vscode.workspace.getConfiguration(SECTION);
  return settingsFrom((k, d) => c.get(k, d));
}

export class AutocompleteProvider implements vscode.InlineCompletionItemProvider {
  constructor(private readonly api: () => Api) {}

  async provideInlineCompletionItems(doc: vscode.TextDocument, pos: vscode.Position,
                                     _ctx: vscode.InlineCompletionContext,
                                     token: vscode.CancellationToken)
      : Promise<vscode.InlineCompletionItem[] | undefined> {
    const s = readSettings();
    if (skipDocument(doc.uri.scheme, doc.getText().length, s)) return undefined;
    if (!await debounce(s.debounceMs, () => token.isCancellationRequested,
                        fn => token.onCancellationRequested(fn))) return undefined;
    const text = doc.getText();
    const { prefix, suffix } = sliceAround(text, doc.offsetAt(pos));
    if (skipPosition(prefix, suffix)) return undefined;
    const body: CompleteBody = {
      path: vscode.workspace.asRelativePath(doc.uri, false),
      language: doc.languageId, prefix, suffix, max_lines: s.maxLines,
      context: otherEditors(doc),
    };
    const ctrl = new AbortController();
    const sub = token.onCancellationRequested(() => ctrl.abort());
    let completion = '';
    try {
      completion = (await this.api().complete(body, ctrl.signal)).completion || '';
    } catch {
      return undefined;           // aborted, offline, auth: no ghost text, no noise
    } finally {
      sub.dispose();
    }
    if (token.isCancellationRequested) return undefined;
    const insert = finalText(completion, s.maxLines);
    if (!insert) return undefined;
    return [new vscode.InlineCompletionItem(insert, new vscode.Range(pos, pos))];
  }
}

/** A little of what the other visible editors show — cheap, already on screen. */
function otherEditors(doc: vscode.TextDocument): { path: string; text: string }[] {
  const out: { path: string; text: string }[] = [];
  for (const ed of vscode.window.visibleTextEditors) {
    if (out.length >= CONTEXT_EDITORS) break;
    if (ed.document === doc || ed.document.uri.scheme !== 'file') continue;
    const range = ed.visibleRanges[0];
    if (!range) continue;
    const t = ed.document.getText(range).slice(0, CONTEXT_CHARS);
    if (t.trim()) out.push({ path: vscode.workspace.asRelativePath(ed.document.uri, false), text: t });
  }
  return out;
}

/** Status bar toggle "AIForge: autocomplete on/off". */
export class AutocompleteToggle implements vscode.Disposable {
  static readonly command = 'aiforge.toggleAutocomplete';
  private readonly item = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
  private readonly subs: vscode.Disposable[] = [];

  constructor() {
    this.item.command = AutocompleteToggle.command;
    this.render();
    this.item.show();
    this.subs.push(vscode.workspace.onDidChangeConfiguration(e => {
      if (e.affectsConfiguration(`${SECTION}.autocomplete`)) this.render();
    }));
  }

  async toggle(): Promise<void> {
    const on = readSettings().enabled;
    await vscode.workspace.getConfiguration(SECTION)
      .update('autocomplete.enabled', !on, vscode.ConfigurationTarget.Global);
    this.render();
  }

  private render(): void {
    const on = readSettings().enabled;
    this.item.text = on ? '$(sparkle) AIForge' : '$(circle-slash) AIForge';
    this.item.tooltip = `AIForge: autocomplete ${on ? 'on' : 'off'} — click to turn it ${on ? 'off' : 'on'}`;
  }

  dispose(): void {
    this.item.dispose();
    this.subs.forEach(d => d.dispose());
  }
}
