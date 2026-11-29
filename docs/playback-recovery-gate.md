# Recent playback and failed starts

The live Plex session check remains protective for playing, paused and buffering
sessions. Missing credentials, malformed or inconsistent session responses,
transport failures and history-query failures still defer background work.

The additional ten-minute historical quiet period now uses observed playback
progress. Session polling records bounded nonnegative `viewOffset` milliseconds.
An increase from an earlier offset in the same durable session/item event sets
`last_progress_at`; sightings and retries alone only update `last_seen_at`.
Missing offsets, a first observation, identical positions and backward seeks do
not prove progress. A later increasing position does.

This removes the indefinite deferral caused by repeated failed starts when Plex
currently reports no sessions. It does not grant background work permission
during a stuck but still live session, or infer successful decoding from a
request. The progress record is the server's observed position, not a claim
that every client played successfully.

Migration adds nullable `last_view_offset_ms` and `last_progress_at` columns plus
an index on the latter. Existing events and all their original fields remain
unchanged. No historical attempt is backfilled as successful progress.
