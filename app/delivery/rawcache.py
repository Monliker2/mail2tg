"""Bounded in-memory store of raw delivered mail bytes.

Design: "in-RAM first, no mail on disk".

We do NOT write raw mail to the filesystem (the old ``.eml`` files lived in
the mail2tg-data volume — a plaintext surface at rest).  Instead, for a
bounded window after delivery the raw bytes live in a small LRU so:

  * ``/source <id>`` keeps working for recent mail (served from RAM), and
  * inline-reply (swipe-left) keeps working even after eviction — it only
    needs the DB row
    (subject / In-Reply-To / From / To), never the raw bytes.

When a record is evicted (LRU) or the process restarts, ``/source`` degrades
gracefully to "the raw copy has expired — take the .eml or open it in your mail
client".  Nothing on disk is touched, so there is no plaintext mail at rest.

The byte/item limit is small on purpose (tens of MB); this is a recency
cache, not an archive.  Sized via ``RAW_CACHE_MAX_BYTES`` / ``RAW_CACHE_MAX_ITEMS``.
Thread-safe: guarded by one lock.  The event-loop delivery path is the only
writer; readers are cheap dict lookups.
"""
from __future__ import annotations

import threading
from collections import OrderedDict

from app.config import get_settings

_LOCK = threading.RLock()
_D: OrderedDict[int, bytes] = OrderedDict()
_SIZE = 0


def _recount() -> int:
    return sum(len(v) for v in _D.values())


def _limits() -> tuple[int, int]:
    s = get_settings()
    return (
        max(1_048_576, int(s.RAW_CACHE_MAX_BYTES)),   # floor: 1 MiB
        max(1, int(s.RAW_CACHE_MAX_ITEMS)),
    )


def put(record_id: int, raw: bytes) -> None:
    """Store raw bytes by record id, evicting LRU entries past the limits.

    A single raw that exceeds the byte budget (possible up to the 500 MB
    fetch cap) is allowed to occupy the whole cache on its own — it is the
    *only* thing cached at that point — rather than being rejected.
    """
    global _SIZE
    if raw is None:
        return
    max_bytes, max_items = _limits()
    with _LOCK:
        if record_id in _D:
            _D.move_to_end(record_id)
        if len(raw) > max_bytes:
            # Too big even for a solo slot; keep the cache empty instead of
            # holding a 500 MB blob.  /source for this one degrades.
            _D.clear()
            _SIZE = 0
            return
        # Evict least-recently-used until we fit both the item and byte cap.
        while _D and (len(_D) >= max_items or _SIZE + len(raw) > max_bytes):
            _D.popitem(last=False)
        _D[record_id] = raw
        _SIZE = _recount()


def get(record_id: int) -> bytes | None:
    """Return raw bytes if still cached and requeue it as most-recent, else None."""
    with _LOCK:
        blob = _D.pop(record_id, None)
        if blob is not None:
            _D[record_id] = blob
            _D.move_to_end(record_id)
            _SIZE = _recount()
        return blob


def remove(record_id: int) -> None:
    global _SIZE
    with _LOCK:
        if record_id in _D:
            del _D[record_id]
            _SIZE = _recount()


def clear() -> None:
    global _SIZE
    with _LOCK:
        _D.clear()
        _SIZE = 0


def stats() -> dict:
    with _LOCK:
        return {"entries": len(_D), "bytes": _SIZE}
