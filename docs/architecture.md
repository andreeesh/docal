# Architecture

## Layout

```
~/.docal/                           # docal's own code + state (never your sites)
├── repo/                           # git checkout — what `docal update` pulls
│   ├── scripts/
│   │   ├── docal                   # CLI entrypoint
│   │   ├── lib-config.sh           # global config + sites_dir resolution
│   │   ├── lib-doctor.sh           # `docal doctor` checks
│   │   ├── setup-wordpress.sh      # create / import wizard
│   │   ├── lib-import-wpress.sh    # shared .wpress restore + finalize logic
│   │   ├── import-wordpress-zip-sql.py # new-site importer
│   │   ├── pull-wordpress-ssh.py   # read-only-designed SSH acquisition
│   │   ├── safe-start.py          # disposable file + MySQL preview
│   │   ├── snapshot_store.py      # private snapshot storage primitives
│   │   ├── start-proxy.sh
│   │   ├── ensure-wp-rewrites.sh
│   │   ├── fix-wp-permissions.sh
│   │   └── lint-php.sh
│   ├── templates/                  # docker-compose.yml.tpl, Dockerfile.tpl
│   ├── plugins/                    # optional local plugin .zips (gitignored)
│   ├── wpress/                     # optional All-in-One .wpress (gitignored)
│   ├── dbs/                        # optional .sql / .sql.gz dumps (gitignored)
│   └── files/                      # optional uploads .zips (gitignored)
├── proxy/
│   ├── docker-compose.yml          # Traefik (auto-generated)
│   └── certs/                      # TLS certificates, one per site
└── config                          # flat KEY=value file (docal config)

<sites_dir>/                        # default ~/Sites — see docs/configuration.md
└── <site-slug>/
    ├── docker-compose.yml
    ├── Dockerfile
    ├── uploads.ini
    ├── .env                        # per-site credentials and settings
    ├── .docal-snapshot-identity.json # random identity + path binding (created on use)
    ├── .docal-imported             # marker for imported sites (when applicable)
    ├── .docal-safe-runtime/        # temporary preview; deleted by safe stop
    └── wordpress/                  # WordPress source
```

`~/.docal` holds code and shared state; `<sites_dir>` holds every WordPress project, and can live
anywhere (a different drive, a synced folder, wherever). Neither one needs the other to exist in
any particular relative location — that's the whole point of the split. See
[configuration.md](configuration.md) for how `sites_dir` is resolved.

## Legacy clone/symlink installs

Before this split existed, docal was just a git clone with sites living in `<clone>/sites/`. That
still works: run `scripts/docal` straight out of an old clone and `docal install` symlinks it, the
same as always. The first time any command resolves `sites_dir` and finds no config yet, it checks
whether the clone it's running from has a non-empty `sites/` folder — if so, that folder is adopted
as `sites_dir` and saved to `~/.docal/config`, instead of silently starting a second, empty
`~/Sites`. Nothing is moved or renamed. See `resolve_sites_dir()` in
`scripts/lib-config.sh`.

## Snapshot storage foundation

`scripts/snapshot_store.py` provides filesystem-only primitives for the
planned snapshot feature: configurable private storage, path-bound per-site
identity, per-site process locks, sortable IDs, versioned JSON manifests,
SHA-256 verification and staged atomic publication. It does not depend on
Docker Compose and is not connected to the CLI yet. No `docal snapshot`
commands are available; it does not create database or WordPress backups.

The default store is `${XDG_DATA_HOME:-~/.local/share}/docal/snapshots`.
`DOCAL_SNAPSHOTS_DIR` accepts an absolute path. The store must be disjoint
from the managed sites directory (including siblings of the selected site),
Docal's code, home and proxy directories. The caller supplies a managed site
directly under its resolved sites directory. The storage module does not
parse the shell config, discover Compose projects or establish which site
owns a database volume.

**Filesystem contract.** Use a local Linux filesystem such as ext4 inside
WSL2. Paths are opened one directory at a time, without following symlinks.
Storage directories and files must be private and owned by the invoking
user. Ancestors must be trusted; a sticky temporary directory is supported.
The protocol requires Unix ownership and modes, process-level `flock`,
directory `fsync`, and libc/filesystem support for Linux
`renameat2(RENAME_NOREPLACE)`. Windows-mounted drives and network shares are
outside the tested contract. The operator controls the mount namespace and
the local user account. Bind-mount aliases of protected paths and processes
modifying the private store under that same account are outside this boundary.

**Commit and failure semantics.** One writer holds the site's lock from
stage creation through publication. A reader can list an ID as soon as the
directory rename succeeds. Before rename, the writer syncs the payloads,
manifest, checksum and staging directory, then reopens and verifies the
staged bytes. Atomic no-replace rename preserves an existing ID. Success
also requires syncing the containing directory and the entries leading to
the store. An interrupted write can leave a hidden stage. A sync failure
after rename reports `DURABILITY_UNCERTAIN`; the caller keeps the ID and
checks that exact snapshot before retrying. Listing is an index operation.
Verification checks the strict v1 schema and SHA-256 digests. Someone who
controls the store can rewrite those digests.

**Identity after a site change.** The site's private marker holds a random
ID and a hash of the ID and canonical path. Concurrent creators adopt the
first complete marker. A move or rename changes the binding and fails
verification. Reinstalling Docal while retaining the site and store at their
original paths preserves access. `docal delete` removes the marker with the
site. Recreating the site, even at the same path, generates a new ID and
an empty history. The old snapshot bytes remain in the store. The current
API requires a matching live marker even for verification.

**Recovery debt before user-facing backups.** A separate PR must define how
to discover and verify a retained snapshot read-only by its original site
and snapshot IDs when the marker is gone. A matching slug, path or copied
marker is insufficient evidence that the current database is the intended
target. The proposed recovery flow presents the archived source IDs,
requires explicit selection and confirmation, and imports into a newly
provisioned isolated site with its own identity and empty volume. It must
reject occupied destinations and preserve the original archive. Rebinding
or overwriting an existing site's database requires a separate continuity
and authorization design.

A future MySQL producer must resolve the actual Compose project, source
container and mounts, coordinate with delete/import/Safe Start, establish
and record dump consistency, and check producer exit status and stream
completion before publication. Compressed bytes and their digest alone
cannot establish that a logical dump is complete. Capacity limits and safe
cleanup of abandoned stages also belong to the producer/retention design.

## How `docal create` works

1. `docal create` runs `setup-wordpress.sh`, which generates `docker-compose.yml` from the
   per-site template.
2. WordPress is cloned (official repo by default, or a custom one with `--repo`) into
   `<site-dir>/wordpress/`.
3. `wp-config.php` is generated with unique credentials and a Unix socket connection to MySQL
   (avoids `caching_sha2_password` issues with MySQL 8.x).
4. mkcert generates a TLS certificate for `<slug>.<domain>`.
5. The shared Traefik proxy is started (if not already running) and the site containers come up.
6. The `wp-init` container installs WordPress via WP-CLI and creates the admin account.
7. If a `.wpress`/db/uploads import source was picked interactively, it runs and finalizes (see
   [importing-sites.md](importing-sites.md)).

MySQL connection uses a Unix socket (`/var/run/mysqld/mysqld.sock`, shared via a Docker volume)
instead of TCP, which avoids `caching_sha2_password` authentication issues with MySQL 8.x from the
bundled MariaDB client.

## Import adapters and Safe Start

- ZIP + SQL import stages inputs privately, creates only a **new**
  site, restores a dedicated DB using a scoped account, and leaves
  normal WordPress PHP stopped. It never replaces the local generated
  `wp-config.php`.
- SSH pull uses an explicit host alias/path and remote read-only-designed
  WP-CLI/rsync acquisition before invoking the same local importer.
  Source file collection and SQL export are not an atomic snapshot.
- Safe Start copies WordPress files without plugins/MU-plugins or common
  drop-ins, clones the healthy **existing local database** into two
  disposable data/socket volumes, and runs only the preview services on
  an internal Docker network. The HTTPS frontend publishes only on
  loopback through a dedicated no-masquerade bridge. Source DB identity,
  configuration, state and network memberships are checked throughout.
  Safe Start never starts or reconciles source MySQL.
- `docal stop <site>` removes an active safe preview's temporary
  web/MySQL containers, networks and files. It leaves the original
  local DB running. See [Safe preview](safe-start.md).

## Mail capture architecture

The shared proxy stack also contains `docal-mailpit` on `docal-proxy`.
Its UI is bound to host `127.0.0.1:8025`; its SMTP port `1025`
is only available to other containers in that Docker network.

New WordPress images include `msmtp-mta` with PHP sendmail configured
to relay ordinary `mail()`/`wp_mail()` into the local Mailpit sink.
The generated PHP image does **not** include any external SMTP relay
credentials. Existing sites are deliberately not overwritten or rebuilt.
The opt-in `docal mail enable <site>` command installs a Docal-owned
WordPress MU-plugin that switches standard PHPMailer to the local SMTP
sink; `docal mail disable` removes it only if unmodified. Both commands
preserve original WordPress configuration and unrelated plugins. The isolated Safe Start preview
remains on separate networks and uses `sendmail_path = /bin/false`.
See [Mailpit](mailpit.md).

## Docker preflight

No Docker Desktop dependency — Docker Engine runs natively inside WSL2, managed by systemd.
`scripts/docal`'s `ensure_docker()` runs before every command that needs it:

1. `docker_is_native()` treats `docker` as "not installed" if the resolved binary lives under
   `/mnt/*` — that's Docker Desktop's WSL-integration shim, which stops responding once Desktop is
   closed — rather than a real package.
2. If not native, `install_docker_engine()` adds the official `download.docker.com/linux/ubuntu`
   apt repo and installs `docker-ce docker-ce-cli containerd.io docker-buildx-plugin
   docker-compose-plugin`.
3. `start_docker_daemon()` starts the daemon via systemd (or `service` as a fallback) and polls
   `docker info`.
4. If the daemon responds but the current shell hasn't picked up the `docker` group yet, the whole
   invocation re-execs itself via `exec sg docker -c '...'` so you never have to open a new
   terminal.

`docal doctor` surfaces the same checks without the auto-install/auto-fix side effects (unless you
pass `--fix`), so you can see what's wrong before anything changes.

## Contributing

See [../CONTRIBUTING.md](../CONTRIBUTING.md) for conventions, known environment quirks, and how to
run the test suite.
