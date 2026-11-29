# Release-bound Spore metadata

A virtual item keeps its token when its release changes. The token alone does
not identify an FSH header, cached size, or probed audio and subtitle tracks.
Upgrade, compare-and-swap repoint, and file-selection changes therefore clear
the DB track cache and invalidate the exact token's derived files before
committing the new source.

The ownership rule is explicit: `<SPORE_MEDIA_PATH>/.fsh/<token>.fsh` belongs to
that token. The mapped `.minfo` must contain exactly one matching `token=` line.
Unsafe tokens, symlinks, hard-linked metadata and foreign or duplicate token
claims refuse the swap. A failed compare-and-swap does not touch any files.

Old metadata is preserved under a unique private `.release-invalidations`
directory with a manifest. The old FSH leaves its active path. The minfo is
atomically replaced with the same token and `size=0`, removing old size and
codec claims while retaining the export mapping. Existing MKV stubs, STRM/NFO
files and other keys stay unchanged. The normal fresh build/probe fills the
derived metadata; invalidation does not start a provider request or library
scan. A filesystem error refuses the DB change and retains any metadata
already moved to quarantine.

FSH builders and DB source swaps share a per-token reentrant process lock.
Queued preload and route probes check their captured source identity before
publishing and hold that lock through probe publication. A refused route probe
also retires its in-flight marker and wakes its waiting request. This covers
the application's single Gunicorn worker and its threads; it is not a claim
that every external script or runtime writer has acquired a complete fence.
Multi-process maintenance still needs its separately reviewed writer fence.

The lock order is one shared per-token release RLock, then short-lived cache
locks or the SQLite transaction. Catbox materialization, FSH building and
release updates use that same lock; there is no separate Catbox token lock.
Code must not acquire another token's release lock while holding one. URL
resolution captures its release identity while still holding the shared lock,
so a queued old URL is refused after a release change. Swaps also invalidate
the exact token's in-memory URL cache. A builder's unique registration is
retired by compare-and-delete in one finalizer; it cannot clear a newer owner.

A release guard also retains its expected identity in thread-local context.
Reentrancy permits provider selection to change the DB in the same thread,
so lock ownership alone is insufficient. Refresh, byte fetch callbacks, cache
publication, FSH replacement, track saves and stub/minfo publication recheck
the active binding. A changed identity aborts the old build; the next natural
attempt resolves and binds the new identity. It never retries with the old
source key. Range keys include every release-identity field, including file ID.
Read-only serving checks its immutable captured identity without waiting for
the background probe's long-held lock.

Public bound resolution checks the row before creating a shared lock and then
checks again after locking. Unknown requests therefore retain no registry keys.

Hot URL entries store immutable full release identity and episode proof alongside
the URL and expiry. A known row, matching entry and a final row/proof/expiry
recheck permit a read without the background probe's release lock. The URL
string alone is never a binding. Stale, unbound, legacy, expired and missing
entries use the locked path and its known-row revalidation. Short cache locks
are released before DB reads or waiting for a release owner. Cache sweeping
accepts both the old tuple shapes and the new bound entry shape.

Cold file-size entries also use the captured full release key. A hash or file
selection change cannot reuse the previous Content-Length/range bounds even
when a new header build fails. Old size entries expire normally; no file or
media deletion is involved.
