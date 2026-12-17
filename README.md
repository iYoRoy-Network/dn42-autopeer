# iyoroynet-autopeer

Python/FastAPI control-plane API for DN42 autopeering backed by the existing
`Bird2-Configuration` Ansible repository.

## Scope of this MVP

- ASN is the login identity and ownership key.
- Normal users may only create/update/delete `ansible/host_vars/<node>/dn42-peers/<asn>.yml`
  for their own ASN.
- User-editable peer fields are intentionally narrow: contact information (stored as the
  generated BIRD description), one WireGuard public key, one endpoint, link MTU, BGP transport
  address, address-family request, and extended-next-hop.
- WireGuard preshared keys are deliberately out of scope for this MVP until their lifecycle,
  encryption, and rotation policy are designed.
- Peer configuration is stored in Git as canonical YAML. Existing `lla`, `src`/`dst`, and
  `bgp.sessions` formats remain readable, while mutations write explicit sessions.
- The worker validates an isolated Git revision, publishes it, records the desired revision, and
  optionally applies it through the single-peer playbooks in Bird2-Configuration.
- Metrics are fetched periodically by a bounded background collector, kept in process memory, and
  parsed from exporter `/metrics` endpoints with `prometheus-client`; Prometheus is not required for
  the MVP.

## Synchronization model

`AUTOPEER__SYNC_MODE` selects one of three behaviours.

| Mode | Behaviour |
|---|---|
| `local` | Validate and commit into the local config checkout. Suitable for development. |
| `git` | Push the validated commit to `origin/<branch>` and record the confirmed revision. |
| `deploy` | Push, then run `ansible/playbooks/deploy-dn42-peer.yml` for each changed Peer and verify the result. |

Every mutation is prepared in a detached Git worktree. A failed validation or push leaves the
shared checkout at its last confirmed revision. SQLite stores the job record, Git cursor, desired
revision, applied revision, retry schedule, and verification state. On first startup the worker
records the current Git commit as a baseline, so existing Peers are not mass-deployed.

In deploy mode the worker accepts a successful play only with a receipt matching the target
node, ASN and desired state. Keep the validation and deployment playbooks, their peer inspection
and receipt tasks, and the WireGuard deployment helper together in the config revision used by
the worker. Inspection compares the live files, WireGuard device, peer public key and listen
port, and the loaded BIRD protocol names. The worker retries failed verification. If the live
key or port differs while the file still matches, the next apply can restart the affected
interface. BGP establishment is reported separately in the frontend.

Automatic synchronization is scoped to `ansible/host_vars/<node>/dn42-peers/<asn>.yml`. Manual
changes to those Peer files are discovered from Git and follow the same deployment flow. Changes to
shared templates, node metadata, intra links, and IANA configuration continue through the normal
operator deployment workflow.

The Go agent source remains in `agent/` as legacy code during the migration period. The backend no
longer sends deployments to agents. Legacy deployment settings such as `DEPLOY_ENABLED`,
`GIT_PUSH_ENABLED`, `GIT_SYNC_ENABLED`, and `ALLOW_DIRTY_REPO` now cause startup validation to fail
so stale environments cannot silently select a different deployment path.

The current `Bird2-Configuration` layout stores peer files under `host_vars/<node>/dn42-peers/`.
Ansible recursively loads host var subdirectories, so these peer YAML files also leak keys like
`asn`, `wireguard`, `lla`, and `bgp` into the host variable namespace. The existing render works
because `ansible/tasks/load-dn42-peers.yml` aggregates them into `dn42.peers`, but this is a known
configuration limitation. The backend therefore never reads host state through `ansible-inventory`;
it parses the YAML files directly and only writes the fixed `dn42-peers/<asn>.yml` path.

## Repository layout

```text
src/autopeer/
  api/            FastAPI routers and dependencies
  adapters/       Git, Ansible, config-repo and metrics adapters
  core/           settings, logging and auth helpers
  domain/         Pydantic domain models and validators
  services/       peer, job, worker and metrics orchestration
  db/             SQLite job store
frontend/         Vue 3 + TypeScript + Ant Design Vue peer/admin UI
tests/            unit/integration tests
```

## Frontend

The repository includes a Vue 3 + TypeScript frontend under `frontend/`, built with
[Ant Design Vue](https://antdv.com/), `vue-i18n` (English + Simplified Chinese), `vue-router`, and
`dayjs`. It supports DN42 OIDC login (plus development-header login in dev builds), node browsing,
per-node session tables with view/edit/delete actions, a three-step peer wizard, and job polling.
The layout and visual style are inspired by the iEdon-Net Auto Peering frontend (see
[acknowledgments](#acknowledgments)).

Run both services with Docker Compose:

```bash
git clone <bird2-conf-dev-url> workspace/bird2-config
docker compose up --build
```

Compose runs the API and worker as separate containers. The API mounts only
`${AUTOPEER_CHECKOUT}/ansible` read-only for configuration queries and the shared SQLite database.
The worker mounts the full clean checkout, deployment secrets, and SSH directory. Configure
`AUTOPEER_CHECKOUT` in `.env` when the checkout lives elsewhere.

The backend image can also run independently with an embedded worker after mounting a writable
config repository and data directory:

```bash
docker build -t iyoroynet-autopeer .
docker run --rm -p 8082:8082 \
  -v /path/to/Bird2-Configuration:/config-repo \
  -v autopeer-data:/data/autopeer \
  --env-file .env \
  iyoroynet-autopeer
```

The container runs as the unprivileged `autopeer` user (uid 10001), and a bind mount preserves the
host ownership, so the checkout must be owned by that uid. Otherwise the backend can read it but
fails with `permission denied` as soon as it writes a peer file (`ansible/host_vars/<node>/dn42-peers/`)
or commits to the repository:

```bash
sudo chown -R 10001:10001 /path/to/Bird2-Configuration
```

The same uid needs to own any SSH key used when `AUTOPEER__SYNC_MODE` is `git` or `deploy`.

GitHub Actions runs backend checks, frontend builds, and Go agent tests for pull requests. Pushes to `main`
and `v*` tags also publish two GHCR images:

```text
ghcr.io/<owner>/<repository>-backend
ghcr.io/<owner>/<repository>-frontend
```

The frontend image only serves the compiled static files. Route `/api/*`, `/healthz`, and `/readyz`
through your own reverse proxy to the backend service. For local frontend-only development, run
`npm install && npm run dev` from `frontend/`; its Vite proxy target defaults to
`http://localhost:8082`.

## Development

### Local regression tests

Run `python -m pytest tests/unit` with the development dependencies installed. Two optional
integration suites use local fixtures. The browser tests require Python Playwright, a Chromium
executable and a fresh frontend build. The configuration tests require `ansible-playbook`,
`bird` and `wg-quick` on PATH and a compatible bird2-conf-dev checkout. They use a temporary
copy of the Ansible files, placeholder keys, and simulated runtime command output.

```bash
npm --prefix frontend run typecheck
npm --prefix frontend run build -- --mode production
AUTOPEER_TEST_CHROMIUM=/path/to/chromium python -m pytest tests/integration/test_frontend.py
AUTOPEER_TEST_BIRD_REPO=../bird2-conf-dev python -m pytest tests/integration/test_bird_contract.py
```

### Local server

Recommended local setup with `uv`:

```bash
uv venv
uv pip install -e '.[dev]'
cp .env.example .env
uvicorn autopeer.main:app --reload --host 0.0.0.0 --port 8082
```

Without `uv`:

```bash
python3.12 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
uvicorn autopeer.main:app --reload
```

In a second terminal for the frontend:

```bash
cd frontend
npm install
npm run dev
```

Development auth uses headers. Production uses the DN42 OpenID Connect provider at
`https://dn42.g-load.eu` with Authorization Code + PKCE. Register the exact public callback URL
with the OAuth application, for example:

```text
https://autopeer.example.dn42/api/v1/auth/callback
```

The frontend only links to `/api/v1/auth/login`; the backend performs discovery, code exchange,
ID-token validation, and extracts the ASN from the provider's `dn42` claim. Client credentials and
tokens never reach the browser. The reverse proxy must forward `/api/v1/auth/*` to the backend.

```bash
curl -H 'X-Autopeer-ASN: 4242423128' http://127.0.0.1:8082/api/v1/me
```

## Key environment variables

All settings use the `AUTOPEER__` prefix and `__` nested delimiter.

| Variable | Default | Meaning |
|---|---:|---|
| `AUTOPEER__CONFIG_REPO_PATH` | `/config-repo` | Dedicated Bird2-Configuration checkout |
| `AUTOPEER__DATABASE_PATH` | `/data/autopeer/jobs.sqlite3` | SQLite job store |
| `AUTOPEER__SYNC_MODE` | `local` | `local`, `git`, or `deploy`; production requires `git` or `deploy` |
| `AUTOPEER__GIT_BRANCH` | `dev` | Branch fetched from and pushed to `origin` |
| `AUTOPEER__EMBEDDED_WORKER` | `true` | Run the worker inside the API process; Compose disables this |
| `AUTOPEER__RECONCILE_SECONDS` | `60` | Interval for Git reconciliation and drift discovery |
| `AUTOPEER__INSPECT_SECONDS` | `3600` | Interval for verifying an already deployed Peer |
| `AUTOPEER__WIREGUARD_SECRETS_FILE` | unset | Worker-only WireGuard secrets file for deployment |
| `AUTOPEER__GIT_AUTHOR_NAME` | `Autopeer Bot` | Commit author name for automated changes |
| `AUTOPEER__GIT_AUTHOR_EMAIL` | `autopeer@localhost` | Commit author email for automated changes |
| `AUTOPEER__AUTH_MODE` | `dev-header` | `dev-header` locally, `oidc` in production |
| `AUTOPEER__SESSION_SECRET` | unset | Required session-signing secret in OIDC mode |
| `AUTOPEER__OIDC_ISSUER` | `https://dn42.g-load.eu` | OIDC provider issuer |
| `AUTOPEER__OIDC_CLIENT_ID` | unset | OAuth application client ID |
| `AUTOPEER__OIDC_CLIENT_SECRET` | unset | OAuth client secret, preferably supplied through a secret file |
| `AUTOPEER__OIDC_CLIENT_SECRET_FILE` | unset | File containing the OAuth client secret |
| `AUTOPEER__OIDC_REDIRECT_URI` | unset | Exact callback URL registered with the provider |
| `AUTOPEER__ADMIN_ASNS` | empty | Comma-separated admin ASN allowlist, for example `4242422024,4242423128` |
| `AUTOPEER__METRICS_TARGETS_FILE` | unset | YAML map of exporter URLs |

`config/kioubit-public-key.pem` contains the Kioubit public verification key from their example.
It is public material, not a private credential. Configure `AUTOPEER__KIOUBIT_DOMAIN` with the
public host name registered with Kioubit (without a path); it must match the signed `domain` value.
The verified `asn` remains the only authorization identity. A bounded `effective_name` is retained
as the non-authoritative `display_name` shown by `/api/v1/me`; fields such as prefixes, contacts,
maintainer data, and tokens from Kioubit's response are discarded.

Example metrics target file:

```yaml
nodes:
  hkg02-hk:
    wireguard: http://hkg02.example:9586/metrics
    bird: http://hkg02.example:9324/metrics
    node: http://hkg02.example:9100/metrics
```

## API sketch

- `GET /healthz` process health
- `GET /readyz` dependency readiness
- `GET /api/v1/auth/callback` verify Kioubit `params` and `signature`, then create a session
- `POST /api/v1/auth/logout` clear the current session
- `GET /api/v1/me` current principal
- `GET /api/v1/nodes` peering-enabled nodes
- `GET /api/v1/nodes/{node}/peers` current user's peers on a node
- `POST /api/v1/nodes/{node}/peers` create current ASN peer
- `GET/PATCH/DELETE /api/v1/nodes/{node}/peers/{asn}` read/update/delete peer
- `GET /api/v1/jobs` recent jobs owned by the current principal
- `GET /api/v1/jobs/{job_id}` job status
- `GET /api/v1/sync` Peer synchronization states visible to the current principal
- `POST /api/v1/sync/{node}/{asn}/retry` schedule an immediate retry for a failed deployment
- `GET /api/v1/me/peers/status` exporter-derived peer status for current ASN

Mutating endpoints enqueue jobs; they do not run Ansible in the HTTP request path.

## Acknowledgments

The frontend's layout, page structure, and visual style are inspired by the
[iEdon-Net Auto Peering](https://iedon.net) frontend (GitHub: `iedon-net/iedon-net-frontend`).
Attribution is also included in the site footer and in `frontend/src/config.ts`.
