# Rotating Spore stream tokens

A Spore token is a bearer capability. `/stream/<token>` and
`/spore-stream/<token>` serve the media with no login, because Jellyfin's
ffmpeg and Plex's transcoder fetch them with no session. Anyone who learns a
token can stream that item until the token changes. `scripts/rotate_spore_tokens.py`
replaces tokens with new ones. Use it after any disclosure; it can be run again
at any time.

## What moves

| Where | What |
|---|---|
| Database | `virtual_items.token`, `media_enrichment_queue.token`, `identity_repairs.token`, `plex_playback_events.token` |
| `MEDIA_PATH` | every `.strm` whose content ends `/stream/<token>` (the URL prefix is kept as written) |
| `SPORE_MEDIA_PATH` | every `.minfo` `token=` line (other lines, size and mtime are kept) |
| `SPORE_MEDIA_PATH/.fsh` | `<token>.fsh` and `<token>.fsh.identity.json`, including the token inside the JSON |
| `ENRICHMENT_CACHE_DIR` | `<token>.media` and `<token>.media.json` |

File names, folders and library paths do not change. Plex, Jellyfin and the
Spore NFS server identify an item by its path (NFS handles and inode numbers
are derived from the path), so library identity and watch state stay put.

Not moved, on purpose:

- The read-through block cache is keyed on the token. It starts cold after a
  rotation and the old blocks age out on the cache budget.
- `.release-invalidations`, `.fsh/.retired` and other hidden history folders
  keep the old names. They are never read for playback.
- Database backups hold the old tokens. Restoring one brings them back.

## Mycelium must be stopped

The running process keeps token-keyed state in memory: the availability map
behind the NFS tree, CDN links, per-token locks and open files. An item whose
new token it has not seen is reported unavailable, which changes its NFS size
and mtime and makes Plex rescan it. Run the tool in a one-off container of the same image
with the same mounts and no network.

That container has its own network and process view, so it cannot see whether
the application is running: its port probe would pass against a live app. The
tool therefore does not rely on the probe. Every changing mode (`--apply`,
`--resume`, `--rollback`) needs `--app-state FILE`, written on the host just
before the run:

```
if out=$(docker inspect --format '{{.State.Status}} {{.State.Running}} {{.State.Pid}}' mycelium 2>&1); then
    printf '%s\n' "$out" > app-state
elif printf '%s' "$out" | grep -q 'No such object'; then
    echo absent > app-state
else
    rm -f app-state; echo "docker could not be asked: $out" >&2
fi
```

Write `absent` only when docker itself said there is no such container. Any
other failure (no access to the socket, a wrong `DOCKER_HOST`, a mistyped
name) proves nothing and must leave no file.

It refuses unless the file is a regular file written in the last ten minutes
that reads `exited false 0`, `created false 0`, `dead false 0` or `absent`.
It still refuses while anything answers on `LISTEN_PORT`. Nothing may start
the container while the tool runs: check that no health repair, updater or
`restart` policy will bring it back, and read the state again afterwards.

## Running it

A dry run is the default. It reads everything, changes nothing and prints
counts. Tokens are never printed in full.

```
python3 rotate_spore_tokens.py                       # dry run, all items
python3 rotate_spore_tokens.py --token <t>           # dry run, one item
python3 rotate_spore_tokens.py --apply --work-dir /data/ops/token_rotation_<date>
python3 rotate_spore_tokens.py --resume   /data/ops/token_rotation_<date>
python3 rotate_spore_tokens.py --verify   /data/ops/token_rotation_<date>
python3 rotate_spore_tokens.py --rollback /data/ops/token_rotation_<date>
```

`--apply` mints the new tokens, saves the plan in the work folder (mode 0600,
folder 0700), copies the database there, records the plan in the database,
then rotates files first and the database last in one transaction, and
verifies. Every file is replaced atomically and synced. Every step accepts
work that is already done, so `--resume` finishes an interrupted run from the
saved plan and never mints a second set. `--rollback` applies the same plan in
reverse.

### What is checked before the first write

- `--db` must be an existing database file. The tool never creates one.
- `--media-root` and `--spore-root` must each exist and each hold at least one
  file that carries a token from the plan: a `.strm` under the first, a
  `.minfo` or fast-start file under the second. The staging folder is shared
  by every pool and does not count. A run that would do nothing is refused,
  never reported clean, and `--verify` fails on such folders too.
- The plan must be the one the database recorded. The table
  `spore_token_rotations` holds a random plan id, an item count and a state
  (`started`, `rotated`, `rolled_back`), never a token. `--resume` acts on a
  plan recorded as `started` (database still on the old tokens) or `rotated`
  (database on the new ones: the pass for another pool). `--rollback` also
  accepts `rolled_back`, for the other pool's pass. Anything else is refused:
  a plan the database never recorded, a plan whose tokens the database does
  not hold, a second `--apply` while one is unfinished.
- Sidecars and names are judged in the dry run. A readable `.json` sidecar
  that does not name its own token (`*_sidecar_foreign`) was already ignored by
  the application; it keeps its bytes and follows its name. A sidecar that
  cannot be read, is too large, or cannot be rewritten exactly, or a new name
  that is already taken
  (`*_sidecar_unrewritable`, `*_target_exists`), makes `--apply` refuse before
  anything is written; the dry run lists them under "--apply would refuse".
  During `--resume` and `--rollback` they are left in place and reported by
  the verification, so a stopped run can always be finished or undone.

If a run stops on an error it prints one `STOPPED:` line and exits 1. Tokens
in the message are cut to four characters. Fix the cause, then `--resume` or
`--rollback` the same folder. If `--apply` stopped before it recorded the plan,
nothing was changed: remove the folder and run `--apply` again.

A library spread over more than one pool is rotated one pool at a time on its
physical folders, from the same plan: `--apply` against the first pool, then
`--resume DIR` with `--media-root` and `--spore-root` pointing at the next. The
later passes find the database already rotated and only move files. A path
that exists on two pools has a shadowed copy; both are rewritten this way. Run
`--verify DIR` against every pool. It fails on any old token and on a `.strm`
it cannot read; rows that have no `.strm` are counted, not judged, because many
items never had one. A `--token` rotation is run only against a pool that
holds both that item's `.strm` and its `.minfo` or fast-start file; a pool
that lacks either is refused.

The running-app check uses `LISTEN_PORT`, as the application does.

The plan holds the new tokens. Keep the work folder private and delete it once
the rotation is accepted.

## After it

1. Start Mycelium. Wait for the Spore tree, then check Plex's view of the NFS
   tree, as after any restart.
2. Scan the Jellyfin libraries. Jellyfin stores the URL it read from a `.strm`;
   the files' new mtime makes the scan read them again.
3. Play one item in Plex and one in Jellyfin, and confirm an old token now
   answers 404 on `/spore-stream/<old>`.

## Request-line spelling

A reverse proxy matches the path as sent, and gunicorn decodes it before Flask
routes it. `auth.py` therefore serves a no-login path only when the request
line spells it plainly: an encoded slash (`%2F`), an encoded or literal
backslash, or a parent segment (`..`, `%2E%2E`) on a public prefix answers 404.
This is the application's own copy of the refusal the Traefik routers carry.

The request line must also name a path the usual way, with one leading slash.
`GET http://host/path`, `GET http:path`, `GET path` and `GET //path` answer 404
on every route; clients of this application send none of them. Only the signed
integration receiver keeps its own answer. A server that records no request
line (neither `RAW_URI` nor `REQUEST_URI`) gets 404 too.

## The Spore listing is internal

`/spore-nfs/tree` and `/spore-nfs/size/<token>` have two kinds of readers: the
spore-nfs process in the container, and maintenance jobs on the host. Both
connect straight to the application. `auth.py` answers 404 for `/spore-nfs/`
when the request carries a proxy header (`X-Forwarded-*`, `X-Real-Ip`,
`Forwarded`, `Via`). A proxy that adds none of these is not recognised: do not
give it a route to `/spore-nfs/`. `/stream/` and `/spore-stream/` are served
through a proxy as before.
