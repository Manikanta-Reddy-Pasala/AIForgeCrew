"""A small LRU of recent completions.

Keyed by the tail of the prefix and the head of the suffix (plus model and
mode): the far-away parts of a file rarely change the answer and would make
every key unique. Two kinds of hit:

* exact — the same cursor context again (undo, re-focus, a provider asked
  twice by the editor);
* typed-ahead — the user typed the first characters of a suggestion we gave:
  the rest of that suggestion is still the answer, no model call needed.
"""
from __future__ import annotations

import threading
from collections import OrderedDict

#: Prefix tail / suffix head that make up the key.
PREFIX_KEY_CHARS = 400
SUFFIX_KEY_CHARS = 120
#: Recent entries scanned for a typed-ahead hit, and the most typed chars.
_TYPED_SCAN = 16
_TYPED_MAX = 80


class CompletionCache:
    def __init__(self, size: int = 256):
        self.size = max(1, size)
        self._d: "OrderedDict[tuple, str]" = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    @staticmethod
    def key(scope: str, prefix: str, suffix: str) -> tuple:
        return (scope, prefix[-PREFIX_KEY_CHARS:], suffix[:SUFFIX_KEY_CHARS])

    def get(self, scope: str, prefix: str, suffix: str) -> "str | None":
        k = self.key(scope, prefix, suffix)
        with self._lock:
            if k in self._d:
                self._d.move_to_end(k)
                self.hits += 1
                return self._d[k]
            got = self._typed_ahead(scope, prefix, suffix)
            if got is None:
                self.misses += 1
            else:
                self.hits += 1
            return got

    def _typed_ahead(self, scope: str, prefix: str, suffix: str) -> "str | None":
        sh = suffix[:SUFFIX_KEY_CHARS]
        for (sc, ep, es), comp in list(reversed(self._d.items()))[:_TYPED_SCAN]:
            if sc != scope or not comp:
                continue
            for n in range(1, min(len(comp) - 1, _TYPED_MAX) + 1):
                typed = prefix[-n:]
                if comp[:n] != typed:
                    continue
                before = prefix[:-n]
                if es == sh and before[-PREFIX_KEY_CHARS:] == ep:
                    rest = comp[n:]
                    return rest if rest.strip() else None
        return None

    def put(self, scope: str, prefix: str, suffix: str, completion: str) -> None:
        k = self.key(scope, prefix, suffix)
        with self._lock:
            self._d[k] = completion
            self._d.move_to_end(k)
            while len(self._d) > self.size:
                self._d.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._d.clear()
            self.hits = self.misses = 0

    def __len__(self) -> int:
        return len(self._d)


__all__ = ["CompletionCache", "PREFIX_KEY_CHARS", "SUFFIX_KEY_CHARS"]
