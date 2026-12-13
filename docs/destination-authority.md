# Offline destination and reader/writer fence foundation

The pinned path inventory records actual dispatch, processor, monitor, import,
retry, repair, upgrade, enrichment, metadata, cache and webplayer writers, plus
bearer, NFS, server/indexer, generation and range/cache reader domains. Static
source coverage is not runtime completeness. Every listed legacy group remains
unfenced by this new model. Excluded runtime assets, dynamic/manual writers and
external readers remain unknown. In particular timestamps, idle player cleanup,
zero Plex sessions or an empty observed list never prove all readers absent.

The weekly hygiene host flocks serialize that job with cooperating Plex host
edit and scanner jobs only. They are not this model's durable destination fence
and do not establish all-reader or all-writer completeness. The source inventory
includes the hygiene runner while preserving those unproved runtime limits.

The v12 inventory re-pins `app.py` and `mp4_faststart.py` after the Spore
cold-start header build gained a one-time stale-link retry. It adds no writer or
reader: the `.fsh` atomic write keeps its path and only moves into
`_build_once`. Runtime completeness stays UNPROVED.

The v13 inventory re-pins `app.py` and `media_servers.py` after the direct Plex
refresh calls were removed: every Plex folder scan, including the Spore flip
rescan, now goes through the guarded host scan queue. Sink calls are unchanged
and runtime completeness stays UNPROVED.

The v14 inventory re-pins `phantom_cleanup.py` for the hygiene phantom
classifier. Its one new sink is the over-cap `proposal.json` atomic write; it
adds no writer group or reader. Runtime completeness stays UNPROVED.

`destination_authority.py` is explicitly initialized on a disposable owned SQLite
connection only. It models an opaque synthetic destination, not a filesystem path.
It is not imported by startup, dispatch, db.init, import, retry, repair or scheduler.
The closed fixture manifest pins a finite set of synthetic gateways. Every writer
and reader must explicitly register the exact pinned gateway before closure. A
missing member, wrong gateway or unknown external domain prevents closure, even
with zero recorded active readers. This is a controlled model assumption, not a
live authority issuer: pinning or registering a caller dictionary cannot enroll
real legacy processes or certify real reader completeness.

All synthetic reader and writer entries use the same SQLite admission gate.
Durable generations advance on entry and explicit completion. Unknown/abandoned
entries remain blocking, with no expiry, clock, idle or process-restart inference.
Membership cannot change after closure. Claiming a destination fence requires a
validated current owned plan, exact metadata generation/hash and unchanged native
owner/scope/body/future cutoff. It compares actual model preimage bytes, destination
revision and reader/writer generations with the pinned plan and expected snapshot.
One cross-process CAS winner blocks every new synthetic reader and writer. Checking
revalidates all of this, including a changed plan head or revoked owner. Interrupted
or checked fences cannot be reclaimed, replayed or automatically retried.

Only model bookkeeping is written. The destination preimage remains unchanged.
Even a checked winner reports qualified_for_effects false; the effect gate always
refuses before any fake or actual destination, provider or shared writer callback.
There is no real publication, rollback, deletion or activation adapter. The tests
qualify mismatch/refusal, source bindings and cross-process gate mechanics, not
real all-writer or all-reader authority. Real deployment still needs complete
source/destination/reader authority and every legacy effect boundary wired and
qualified together under a separately scoped implementation.

Participant event identity and history are also guarded in SQLite. Entries cannot
be deleted or reassigned, and only active entries can become explicitly closed or
unknown. An unknown entry cannot be rewritten as completed. These guards preserve
the evidence needed for model completeness even if bookkeeping SQL is mistaken.

The v15 inventory re-pins `strm_generator.py`, `cleanup.py`, `placeholder_cleanup.py`,
`nfo_generator.py` and `app.py` after every episode-tag regex began reading 3-4 digit
episodes whole. Only line numbers of their existing sink calls move; runtime
completeness stays UNPROVED.

The v16 inventory re-pins `episode_scheme.py`: the hygiene numbering pass keeps a
per-season duplicate that has playback history instead of quarantining it. Its
sink calls are unchanged (only line numbers move) and runtime completeness stays
UNPROVED.

The v17 inventory re-pins `monitor.py`, after `strm_exists_episode` began matching
an episode file by its exact tag rather than a substring, and every other
episode-tag file, after their season group widened to four digits. Only line
numbers of existing sink calls move; runtime completeness stays UNPROVED.

The v28 inventory re-pins `integration_auth.py`, after a malformed keyring file
became a configuration error (503) instead of a caller error (400). No sink call
is added, removed or moved; runtime completeness stays UNPROVED.

The v29 inventory re-pins `spore-nfs/main.go`, after the NFS reader began
answering an I/O error instead of "no such file" until its first tree has loaded.
The reader domain's gap is unchanged, no Python file or sink call changes, and
runtime completeness stays UNPROVED.

The v30 inventory re-pins `auth.py`, after the login hook began answering 404
for a no-login path whose request line hides a separator or a parent step. No
sink call is added, removed or moved; runtime completeness stays UNPROVED.

The v30 inventory re-pins `app.py`, `config.py`, `db.py`, `integration_api.py` and
`request_intents.py` for the signed request route, which is off unless
`INTEGRATION_REQUEST_WRITES=true`. That route is a new caller of the existing

The v30 inventory re-pins `app.py`, `config.py`, `db.py`, `integration_api.py`,
`monitor.py` and `request_intents.py` for the signed request route, which is off unless
`INTEGRATION_REQUEST_WRITES=true`. `monitor.py` and `app.py` also keep a selected-season
monitoring scope through processing and never narrow a shared one, whatever mode a later
request or a processed release carries; `db.py` reads, merges and writes that
`monitored_series` row in one transaction, through the same calls as before. A selected row
that also receives a future request keeps both: the additive `future_from` column holds the date
from which every other season is monitored, and code that does not read it sees a selected row. That route is a new caller of the existing
`native_and_compat_dispatch` writer group, so `integration_api.py` joins that
group's sources; the group stays unfenced. Sink membership is unchanged and only
line numbers move; runtime completeness stays UNPROVED.
