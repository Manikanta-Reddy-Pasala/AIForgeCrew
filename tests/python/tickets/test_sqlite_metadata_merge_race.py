"""set_status / patch_fields read-merge-write the metadata JSON. Concurrent
patches (threads here; processes share the BEGIN IMMEDIATE lock) must not lose
each other's keys."""
from __future__ import annotations

import threading

from aiforge_core.tickets.backends import sqlite_backend as sb


def _backend(tmp_path):
    b = sb.SqliteBackend(str(tmp_path / "t.db"))
    b.ensure_schema()
    return b


def _new_ticket(b) -> int:
    with b._conn() as c:
        c.execute("INSERT INTO tickets (identifier, title, status, metadata) "
                  "VALUES ('T-1', 't', 'todo', '{}')")
        return int(c.execute("SELECT id FROM tickets").fetchone()[0])


def _hammer(fn, n=40):
    start = threading.Barrier(n)

    def _one(i):
        start.wait()
        fn(i)
    ts = [threading.Thread(target=_one, args=(i,)) for i in range(n)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)


def test_concurrent_patch_fields_keep_every_key(tmp_path):
    b = _backend(tmp_path)
    tid = _new_ticket(b)
    _hammer(lambda i: b.patch_fields(tid, fields={}, metadata_patch={f"k{i}": i}))
    md = b.fetch_ticket(tid)["metadata"]
    assert all(md.get(f"k{i}") == i for i in range(40)), sorted(md)


def test_concurrent_set_status_and_patch_keep_every_key(tmp_path):
    b = _backend(tmp_path)
    tid = _new_ticket(b)

    def _mixed(i):
        if i % 2:
            b.set_status(tid, "in_progress", False, {f"s{i}": i})
        else:
            b.patch_fields(tid, fields={}, metadata_patch={f"p{i}": i})
    _hammer(_mixed)
    md = b.fetch_ticket(tid)["metadata"]
    want = {(f"s{i}" if i % 2 else f"p{i}") for i in range(40)}
    assert want <= set(md), sorted(want - set(md))
