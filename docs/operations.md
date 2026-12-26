# Operations

## Components

A deployment of proWES consists of:

- **the app**, served by Gunicorn (`gunicorn --config python:pro_wes.gunicorn
  pro_wes.wsgi:app`, see [Server](configuration.md#server)), which serves the
  [API](api.md) and forwards runs to WES instances;
- **the Celery worker** (`celery -A pro_wes.celery_worker worker`), from the
  same image, which tracks forwarded runs (see [Run
  tracking](#run-tracking)), as many at a time as it has processes;
- **MongoDB** (4.4 or later; Docker Compose runs 7.0), which stores the runs;
- **RabbitMQ**, the broker between the app and the worker (4.3 or later;
  earlier versions close the connection to a worker whose waiting tasks
  aren't acknowledged within `consumer_timeout`, by default 30 minutes, so
  raise that limit there);
- **a volume for the storage of the runs** (`/data`), shared by the app and
  the worker, which holds the workflow attachments of each run.

[Flower](https://flower.readthedocs.io/) can be added to monitor the worker
(the profile `monitoring` of the Docker Compose setup, see [Getting
started](getting-started.md#quick-start)).

## Run tracking

For each forwarded run, the app starts a Celery task that polls the state of
the run at the WES instance every `custom.post_runs.polling_wait` seconds
(default: 3). If the WES instance doesn't answer with a valid state
`custom.post_runs.polling_attempts` times in a row (default: 100), the run
gets the state `SYSTEM_ERROR`. Once the run has a final state (see [Run
states](api.md#run-states)), the worker stores the outputs, the engine log
and the task logs of the remote run log (also when it starts tracking the
run, see [Tasks](api.md#tasks)), each if it is valid (invalid ones,
and run logs that can't be read, are logged as warnings); the run keeps its
own identifier and state. Tasks run without a time limit unless
`custom.post_runs.timeout_job` is set (in seconds); runs whose tracking
takes longer get the state `SYSTEM_ERROR`, too, unless they have finished
already (e.g., the limit is hit while the final run log is read). Runs
that proWES sets to `SYSTEM_ERROR` this way may still run at the WES
instance and can still be canceled (see [Run states](api.md#run-states)).

Fields of a run log that MongoDB can't store (for example, as the run
document would be larger than 16 MiB, or with integers above 64 bits) are
left out, with a warning in the logs of the worker; the other fields are
stored.

### Number of tracked runs

Each run occupies one process of a worker until it has a final state, so
the number of runs that are tracked at a time, for all users together, is
the number of workers times the processes of each (`--concurrency`; by
default, the number of CPUs). Further runs are executed by the WES
instances, but stay `UNKNOWN` in proWES, without outputs and logs, until a
process is free. Therefore:

- Provide at least as many processes as runs that you expect to be active at
  a time, over all WES instances; runs that wait in the queue of a WES
  instance count, too.
- Each process takes about 20 to 30 MiB of memory, plus about 80 MiB for
  each worker, and more while it reads large run logs (up to
  `custom.wes.max_response_size`). Processes wait most of the time, so they
  need little CPU time.
- Set `custom.post_runs.timeout_job` if single runs must not occupy a
  process for good (for example, if a WES instance never finishes them).

With the Helm chart, set `worker.replicas` and `worker.command` (see [Celery
worker and broker](deployment.md#celery-worker-and-broker)); with Docker
Compose, add `--concurrency` to the command of the service `prowes-worker`.

### Restarts of the worker

If a worker is stopped while it tracks runs (for example, on upgrades and
changes of the configuration, or if it crashes), a worker goes on tracking
them, from their stored states, so workers can be restarted while runs are
active. This takes a few minutes: the task that tracks a run holds it for a
limited time (`tracking.due` of the run document; 276 seconds by default,
longer with longer timeouts, more tries or a longer `polling_wait`), which
it extends while it polls, so that no run is tracked twice. Each worker
looks for runs whose time has passed when it starts, and then every 30
seconds, and queues their tracking again (logged as "Tracking of the run
queued again"). `custom.post_runs.timeout_job` starts anew then. Keep the
clocks of the hosts of the workers in sync.

If the broker is unavailable when a run is created, `POST /runs` still
returns the run (and logs an error); it stays `UNKNOWN` until the broker is
back and a worker has queued its tracking. Runs that are queued, but whose
tracking hasn't started after an hour (for example, as the broker lost its
data), are queued again, too.

To list the runs that aren't tracked to their end yet, with the times until
which they are held or queued, run in `mongosh`, connected to the database
of proWES (default: `runStore`):

```javascript
db.runs.find(
  { "tracking.due": { $type: "date" } },
  { "run_log.run_id": 1, "run_log.state": 1, tracking: 1 },
)
```

## Failed requests to WES instances

Requests to WES instances are tried again as `custom.wes.retry` says, and
new runs that a WES instance certainly didn't get go to the next one that
can run them (see [Retries](configuration.md#retries)); each retry and
each such run is logged as a warning ("trying again", "sending it to the
next WES instance"). Requests that still fail answer `500 Internal Server
Error` ("Could not reach remote WES service"; `POST /runs` also sets the run
to `SYSTEM_ERROR`), and the worker counts them as failed polls. Besides WES
instances that are down, causes are the limits of the guarded HTTP client
(see [WES instances](configuration.md#wes-instances)): redirects, responses
larger than `custom.wes.max_response_size` (logged as errors), timeouts,
`http` URLs and private addresses where they aren't allowed, and
certificates that `REQUESTS_CA_BUNDLE` or the public certificate
authorities don't verify. Requests without credentials of proWES for the
WES instance aren't sent, and not tried again (reason `no_credentials`):
when its token can't be fetched (e.g., the identity provider is
unavailable or refuses the client; FOCA retries failed token requests only
after a short pause), the environment variables of the credentials aren't
set (e.g., in the worker), or the backend list doesn't yield the WES
instance (see [Credentials of WES
instances](access-control.md#credentials-of-wes-instances)). The worker logs failed polls as warnings, with
the error: `EngineOutcomeUnknown` if the WES instance may have got the
request, `EngineRequestNotSent` if it certainly didn't, each caused by the
error of the guarded client that names the cause. After
`EngineOutcomeUnknown` on `POST /runs` (e.g., a timeout, a redirect or a
`2xx` answer that is no JSON), the run is `SYSTEM_ERROR` in proWES, but the
WES instance may still have created and run it. The same holds after the
error "sent an invalid response to workflow run" (a `2xx` answer without a
usable run identifier). After "answered workflow run ... with status ...",
the WES instance refused the run, except for `502`, `503` and `504`, which
gateways in front of it may send after it got the run.

## Database indexes

The app creates the indexes of the collection `runs` at start if they are
missing (`db.dbs.runStore.collections.runs.indexes` in
[`pro_wes/config.yaml`](https://github.com/elixir-cloud-aai/prowes/blob/dev/pro_wes/config.yaml)):

| Index | Keys | Purpose |
| --- | --- | --- |
| `run_log.run_id_1` | `run_log.run_id` (unique, not sparse) | Run identifiers are unique, also across instances of the app that share the database but not the storage: `POST /runs` tries another identifier if one is taken |
| `user_id_1__id_-1` | `user_id`, `_id` descending | `GET /runs` with authentication finds the runs of the caller, newest first, without reading the runs of other users |
| `tracking.due_1` | `tracking.due` | Workers find runs whose tracking is to be queued again (see [Restarts of the worker](#restarts-of-the-worker)), without reading all runs |

Existing indexes are kept, also ones that are no longer configured (see
[Upgrading](upgrading.md#database-indexes)). The app doesn't start if a
configured index can't be created: e.g., if stored runs share an identifier
(as the index is not sparse, runs without `run_log.run_id` count as runs of
the same identifier), or the database user may not create indexes. On large
collections, the index builds make the first start take longer.

With `db.create_indexes_on_startup: false` (FOCA; default: `true`), the app
creates no indexes: create them by hand before the first start, e.g., in
`mongosh`, connected to the database of proWES (default: `runStore`):

```javascript
db.runs.createIndex({ "run_log.run_id": 1 }, { unique: true })
db.runs.createIndex({ user_id: 1, _id: -1 })
db.runs.createIndex({ "tracking.due": 1 })
```

Without the unique index, run identifiers are unique only by the working
directory of each run in the storage.

## Logs

The app and the worker log to standard error, in the format of the section
`log` of the configuration (`[<time>: <level>] <message> [<logger>]`). With
Docker Compose, `docker compose logs` shows them.

## Image

The
[`Dockerfile`](https://github.com/elixir-cloud-aai/prowes/blob/dev/Dockerfile)
builds the image on FOCA's image (`elixircloud/foca`, with the FOCA release
that `uv.lock` locks), pinned by digest:

- **Locked installs**: the runtime dependencies and the build requirements
  (dependency group `build-system` of `pyproject.toml`) are installed at the
  versions of `uv.lock`, checked against their hashes, as wheels only; the app
  is built as a wheel in a separate stage, offline, and installed without its
  build tools, pip or uv.
- **User**: the image runs as the non-root user `1000` (group `0`); the app
  files are read-only for it. The only writable directory is `/data`, the
  storage of the runs (`custom.post_runs.storage_path`), owned by the user and
  writable for group `0`, for platforms that run images with an arbitrary user
  ID in group `0` (e.g., OpenShift). Volumes mounted at `/data` must be
  writable for the user (see [Deployment](deployment.md)); the app refuses to
  start if it can't write to the storage of the runs.
- **Command**: `gunicorn --config python:pro_wes.gunicorn pro_wes.wsgi:app`;
  the Celery worker runs `celery -A pro_wes.celery_worker worker` with the
  same image.
- **Health check**: probes the Swagger UI
  (`http://localhost:8080/ga4gh/wes/v1/ui/`); set `HEALTHCHECK_URL` if the
  port, the base path or the Swagger UI setting change. Containers of the
  Celery worker need their own health check (see
  [`docker-compose.yaml`](https://github.com/elixir-cloud-aai/prowes/blob/dev/docker-compose.yaml)).
- **Version**: the build argument `SETUPTOOLS_SCM_PRETEND_VERSION` sets the
  version of the package, which the service info reports unless
  `service_info.service.version` is set; without it, `0.0.0.dev0`.
- **Labels**: OCI annotations (`org.opencontainers.image.*`); CI adds the
  version, the commit and the creation date.

## Verifying images and charts

Images on Docker Hub (`elixircloud/prowes`) are built by this repository's
workflows on GitHub Actions and pushed by digest, with an SBOM and the build
provenance attached as attestations. Each image is scanned for known
vulnerabilities with [Trivy](https://trivy.dev/) in a job of its own, and
only once the scan has passed does it get a [GitHub artifact
attestation](https://docs.github.com/en/actions/concepts/security/artifact-attestations)
of its provenance and a keyless [Sigstore](https://www.sigstore.dev/)
signature, and then its tags:

- **Releases** (`X.Y.Z`; for pre-releases, e.g., `X.Y.Zrc1`): the release
  workflow
  ([`.github/workflows/release.yml`](https://github.com/elixir-cloud-aai/prowes/blob/dev/.github/workflows/release.yml)),
  for a signed version tag `vX.Y.Z`, after approval in the environment
  `release` (see [Versioning and
  releases](development.md#versioning-and-releases)). The highest final
  release (`X.Y.Z`, never a pre-release) is also tagged `latest`.
- **Commits on `dev`** (`dev` and `sha-<commit>`, the full commit hash): CI
  (jobs `push`, `scan` and `publish` of
  [`.github/workflows/ci.yml`](https://github.com/elixir-cloud-aai/prowes/blob/dev/.github/workflows/ci.yml)),
  once the scan and all other checks have passed (the images of pull
  requests are built and scanned too, but not pushed). Only a commit that is
  still the head of `dev` when `publish` runs is signed, attested and
  tagged: the digests of commits that a newer push overtook stay on Docker
  Hub untagged and unsigned, so not every commit has a `sha-<commit>` tag.

Images published before (`latest` until the first release since then,
and tags by date, `YYYYMMDD`) are neither scanned, signed nor attested.

To check that an image was built by the release workflow for release
`X.Y.Z` (replace `X.Y.Z` with the version), run (with the [GitHub
CLI](https://cli.github.com/) or
[cosign](https://docs.sigstore.dev/cosign/system_config/installation/) 3 or
later, which reads the signatures in the Sigstore bundle format):

```bash
gh attestation verify oci://docker.io/elixircloud/prowes:X.Y.Z \
    --repo elixir-cloud-aai/prowes \
    --signer-workflow elixir-cloud-aai/prowes/.github/workflows/release.yml \
    --source-ref refs/tags/vX.Y.Z
cosign verify docker.io/elixircloud/prowes:X.Y.Z \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com \
    --certificate-identity https://github.com/elixir-cloud-aai/prowes/.github/workflows/release.yml@refs/tags/vX.Y.Z
```

To check that an image was built by CI for this repository's branch `dev`,
run:

```bash
gh attestation verify oci://docker.io/elixircloud/prowes:dev \
    --repo elixir-cloud-aai/prowes \
    --signer-workflow elixir-cloud-aai/prowes/.github/workflows/ci.yml \
    --source-ref refs/heads/dev
cosign verify docker.io/elixircloud/prowes:dev \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com \
    --certificate-identity https://github.com/elixir-cloud-aai/prowes/.github/workflows/ci.yml@refs/heads/dev
```

Replace the tag `dev` with `sha-<commit>` to check the image of a given
commit. `--source-ref` and the ref in `--certificate-identity` check that
the workflow ran for the release tag or for branch `dev`, not for another
branch. To show an image's SBOM or provenance, run:

```bash
docker buildx imagetools inspect docker.io/elixircloud/prowes:dev \
    --format '{{ json .SBOM }}'
docker buildx imagetools inspect docker.io/elixircloud/prowes:dev \
    --format '{{ json .Provenance }}'
```

The Helm chart of a release is published by the release workflow too, as
an OCI artifact (`oci://ghcr.io/elixir-cloud-aai/charts/prowes`, version
`X.Y.Z`; for pre-releases, e.g., `X.Y.Z-rc1`) and as a file attached to the
GitHub release (`prowes-X.Y.Z.tgz`, e.g., `prowes-X.Y.Z-rc1.tgz`). Both
have a GitHub artifact attestation of their provenance and a Sigstore
signature: the OCI artifact in the registry, the file in a Sigstore bundle
(`prowes-X.Y.Z.tgz.sigstore.json`, attached too). To check the OCI artifact
(replace `X.Y.Z` with the chart version):

```bash
gh attestation verify oci://ghcr.io/elixir-cloud-aai/charts/prowes:X.Y.Z \
    --repo elixir-cloud-aai/prowes \
    --signer-workflow elixir-cloud-aai/prowes/.github/workflows/release.yml \
    --source-ref refs/tags/vX.Y.Z
cosign verify ghcr.io/elixir-cloud-aai/charts/prowes:X.Y.Z \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com \
    --certificate-identity https://github.com/elixir-cloud-aai/prowes/.github/workflows/release.yml@refs/tags/vX.Y.Z
```

For pre-releases, the tag in `--source-ref` and in `--certificate-identity`
is the release tag (e.g., `vX.Y.Zrc1`), not the chart version. To check the
file:

```bash
gh release download vX.Y.Z --repo elixir-cloud-aai/prowes \
    --pattern 'prowes-X.Y.Z.tgz*'
gh attestation verify prowes-X.Y.Z.tgz \
    --repo elixir-cloud-aai/prowes \
    --signer-workflow elixir-cloud-aai/prowes/.github/workflows/release.yml \
    --source-ref refs/tags/vX.Y.Z
cosign verify-blob prowes-X.Y.Z.tgz \
    --bundle prowes-X.Y.Z.tgz.sigstore.json \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com \
    --certificate-identity https://github.com/elixir-cloud-aai/prowes/.github/workflows/release.yml@refs/tags/vX.Y.Z
```

For pre-releases, the release tag and the chart version differ (for
example, tag `vX.Y.ZrcN` and chart version `X.Y.Z-rcN`): download with

```bash
gh release download vX.Y.ZrcN --repo elixir-cloud-aai/prowes \
    --pattern 'prowes-X.Y.Z-rcN.tgz*'
```

and use the file `prowes-X.Y.Z-rcN.tgz` (and its bundle) with the release
tag `vX.Y.ZrcN` in `--source-ref` and `--certificate-identity` above.

The scans fail on critical and high vulnerabilities that have a fix, whose
findings are listed in the repository's code scanning alerts; the release
workflow scans the release image again before it is published, and a weekly
workflow (`scan.yml`) scans the image of the highest release, from the
first release on (and keeps a full report, findings without a fix included,
as a workflow artifact of each run). Accepted findings are listed, each with a reason and an expiry
date, in
[`.trivyignore.yaml`](https://github.com/elixir-cloud-aai/prowes/blob/dev/.trivyignore.yaml).

Images published to another Docker Hub organization (forks that set
`DOCKERHUB_ORG`) are verified the same way, with that organization and the
fork's repository in place of `elixircloud` and `elixir-cloud-aai/prowes`;
the charts of forks go to the GHCR namespace of the fork's owner
(`ghcr.io/<owner>/charts/prowes`).

## Secrets

Secrets (e.g., passwords, tokens, private keys) are never part of the image:
pass them only at runtime, as environment variables or mounted secrets (e.g.,
Kubernetes Secrets), never as build arguments, which are recorded in the image
history. The image build receives only the files it needs (an allowlist in
[`.dockerignore`](https://github.com/elixir-cloud-aai/prowes/blob/dev/.dockerignore)).
As a safety net, common secret files are left out even within `pro_wes/`:
`.env` files (except `.env.example`), key, certificate and keystore files
(e.g., `*.pem`, `*.key`, `*.p12`, `*.jks`), SSH keys, `.netrc`, `.pgpass`,
`.aws/` and kubeconfig files. Don't keep other secrets in the working tree
either.
