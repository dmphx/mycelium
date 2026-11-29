
FSH admission binds the actual loaded bytes, not a fresh DB label. A builder
inside an earned release guard writes a versioned token/full-identity/SHA-256
sidecar alongside the unchanged FSH layout. HTTP readers join that proof to
one loaded buffer and the captured release before using any header or size.
Legacy, interrupted, malformed or mismatched pairs are cold misses. A guarded
rebuild preserves exact-key old cache files in `.fsh/.retired/`; release swaps
preserve and invalidate both FSH and its identity proof. No media is deleted.

Go metadata hits recheck inode, size and mtime. Preamble parsing uses the opened
file's stat, and a header read checks that same file identity again. A replaced
or absent FSH cannot keep a positive cached size forever. Existing offline
`go-tests` runs `go test -race -count=1 -p=4 ./...`, including the replacement
regressions. This adds a local stat per metadata lookup, without provider HTTP.

The coordinator's review cap accepts only subsequently identified races whose
effect is confined to one request and does not persist wrong metadata/cache or
serve wrong content beyond that request. Such residuals require recorded ids;
persisted wrong state and wrong-content findings still block. This source change
does not authorize deployment or establish cross-process writer completeness.
