# Local transport patch

Upstream: github.com/willscott/go-nfs v0.0.4. The original Apache-2.0 LICENSE is retained verbatim. The initial operational proposal called this MIT; the pinned v0.0.4 artifact itself carries Apache-2.0, which governs this copy. UPSTREAM.json records the original file hashes and module checksum. conn.go carries the transport patch below and conn_concurrent_test.go adds its regression tests. nfs_onlookup.go and nfs_onreaddir.go carry the status patch described at the end. Every other copied file is byte-identical to its UPSTREAM.json pin.

The patch copies a complete RPC request before dispatch, limits a connection to eight active handlers and a one MiB request frame, and serializes complete response frames through one acknowledged writer. A clean TCP read half-close drains accepted responses. Cancellation and transport errors close the socket and retire context-aware handlers. Responses retain their RPC transaction IDs and may finish out of request order.

This removes a slow READ's unconditional ordering barrier for later metadata calls on the same connection. Eight blocked handlers can still fill all slots; this is bounded concurrency, not a latency guarantee. Provider/CDN and cache policies, NFS procedure implementations, and the read-only Spore filesystem are unchanged.

Run tests in this directory with `go test -race ./...`; also run the Spore module's tests. The metadata-overtaking regression must fail against the original upstream conn.go. upstream-transport.diff.json records the exact transport delta.

The pinned upstream module contains no NOTICE file. The modified upstream conn.go, nfs_onlookup.go and nfs_onreaddir.go each carry an explicit Onyx modification notice; other copied upstream files remain byte-identical to UPSTREAM.json.

# Local status patch (2026-12-08)

Upstream LOOKUP answers NFS3ERR_NOENT for every error the filesystem returns for the child, and READDIR/READDIRPLUS answer NFS3ERR_NOTDIR for every listing error that is not a permission error. A Linux client caches NOENT as a negative dentry and revalidates it only when the parent directory's attributes change. The Spore export root has a constant mtime, so one NOENT for `series` or `movies` while the backing tree was still loading hid the whole library from Plex until the host's dentry cache was dropped (P920, 2026-12-08).

The patch keeps NOENT and NOTDIR for a definite `os.ErrNotExist` and answers NFS3ERR_IO for any other filesystem error. The client reports an I/O error for that one call, caches nothing, and asks again. upstream-status.diff.json records the exact delta. `TestInitializingExportAnswersIOAndNeverNoEntOverNFS` in the Spore module drives a real mount, LOOKUP and READDIRPLUS through this code and must fail against the upstream files.
