// Tab autocomplete — the pure parts and the API call (no VS Code host needed).
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { Api, anySignal } from '../src/api';
import {
  DEFAULTS, debounce, finalText, settingsFrom, skipDocument, skipPosition, sliceAround,
} from '../src/completeLogic';

test('settings: defaults, clamping and the off switch', () => {
  assert.deepEqual(settingsFrom((_k, d) => d), DEFAULTS);
  const s = settingsFrom(<T>(k: string, d: T) => (({
    'autocomplete.enabled': false, 'autocomplete.debounceMs': -5,
    'autocomplete.maxLines': 1000, 'autocomplete.maxFileKb': 'x',
  } as Record<string, unknown>)[k] ?? d) as T);
  assert.equal(s.enabled, false);
  assert.equal(s.debounceMs, 0);
  assert.equal(s.maxLines, 200);
  assert.equal(s.maxFileKb, DEFAULTS.maxFileKb);
});

test('documents: off, non-editor schemes and huge files are skipped', () => {
  assert.equal(skipDocument('file', 10, DEFAULTS), null);
  assert.equal(skipDocument('untitled', 10, DEFAULTS), null);
  assert.equal(skipDocument('output', 10, DEFAULTS), 'scheme');
  assert.equal(skipDocument('git', 10, DEFAULTS), 'scheme');
  assert.equal(skipDocument('file', 2 * 1024 * 1024, DEFAULTS), 'large');
  assert.equal(skipDocument('file', 10, { ...DEFAULTS, enabled: false }), 'off');
});

test('positions: not inside a word; comments are allowed', () => {
  assert.equal(skipPosition('const fo', 'o = 1'), 'mid-word');
  assert.equal(skipPosition('foo(', ')'), null);
  assert.equal(skipPosition('# compute the sum ', '\n'), null);
  assert.equal(skipPosition('', ''), 'empty');
});

test('slice: prefix and suffix around the cursor, capped', () => {
  assert.deepEqual(sliceAround('abcdef', 3, 2, 2), { prefix: 'bc', suffix: 'de' });
  assert.deepEqual(sliceAround('abc', 0), { prefix: '', suffix: 'abc' });
});

test('debounce: resolves true after the pause, false on a keystroke', async () => {
  let cancelled = false;
  let fire: (() => void) | undefined;
  const onCancel = (fn: () => void) => { fire = fn; return { dispose() { fire = undefined; } }; };
  const t0 = Date.now();
  assert.equal(await debounce(30, () => cancelled, onCancel), true);
  assert.ok(Date.now() - t0 >= 25);
  const p = debounce(1000, () => cancelled, onCancel);
  cancelled = true;
  fire?.();
  assert.equal(await p, false);
  assert.equal(await debounce(10, () => true, onCancel), false);   // already cancelled
});

test('final text: line cap, trailing space, blank answers', () => {
  assert.equal(finalText('a\nb\nc\n', 2), 'a\nb');
  assert.equal(finalText('  \n ', 5), '');
  assert.equal(finalText('return x  ', 5), 'return x');
});

test('api.complete posts the body with the token and passes the answer through', async () => {
  const seen: { url: string; init: RequestInit }[] = [];
  const fetchFn = (async (url: string, init: RequestInit) => {
    seen.push({ url, init });
    return new Response(JSON.stringify({ completion: 'a + b', mode: 'fim:qwen' }), { status: 200 });
  }) as unknown as typeof fetch;
  const api = new Api(() => 'http://box:8799/', async () => 'tok', { fetchFn });
  const r = await api.complete({ path: 'a.py', language: 'python', prefix: 'return ', suffix: '' });
  assert.equal(r.completion, 'a + b');
  assert.equal(seen[0].url, 'http://box:8799/api/complete');
  assert.equal((seen[0].init.headers as Record<string, string>).Authorization, 'Bearer tok');
  assert.equal(JSON.parse(String(seen[0].init.body)).prefix, 'return ');
});

test('api.complete: an HTTP error is an empty answer; abort reaches fetch', async () => {
  const api401 = new Api(() => 'http://box', async () => undefined, {
    fetchFn: (async () => new Response('no', { status: 401 })) as unknown as typeof fetch });
  assert.equal((await api401.complete({ path: '', language: '', prefix: 'x', suffix: '' })).completion, '');

  const ctrl = new AbortController();
  const api = new Api(() => 'http://box', async () => undefined, {
    fetchFn: ((_u: string, init: RequestInit) => new Promise((_r, rej) => {
      if (init.signal?.aborted) rej(new Error('aborted'));
      init.signal?.addEventListener('abort', () => rej(new Error('aborted')));
    })) as unknown as typeof fetch });
  const p = api.complete({ path: '', language: '', prefix: 'x', suffix: '' }, ctrl.signal);
  ctrl.abort();
  await assert.rejects(p, /aborted/);
});

test('anySignal fires on the first of its signals', () => {
  const a = new AbortController();
  const b = new AbortController();
  const s = anySignal([a.signal, b.signal]);
  assert.equal(s.aborted, false);
  b.abort();
  assert.equal(s.aborted, true);
});
