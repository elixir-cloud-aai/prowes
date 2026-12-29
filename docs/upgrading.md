# Upgrading

Changes to existing deployments and data, per version. Upgrade one version
at a time and read all sections between your version and the target.

## To version 0.20.0 (FOCA 0.23)

proWES 0.20.0 upgrades FOCA from 0.12 to 0.23. Operators need to check the
following.

### Stop the earlier version first

There is no rolling upgrade to this version: stop the app and all Celery
workers of the earlier version before you start this one. Otherwise, runs
that the earlier version still accepts have no owner, and its workers replace
run identifiers, don't know new run states, and don't mark the runs that they
track, so that runs may be lost or tracked twice.

1. Block new runs, but keep the app and the workers running: delete the
   Ingress or Route of the legacy Helm chart (`prowes`), or close the reverse
   proxy or the published port (8090 with Docker Compose) to clients. Clients
   in the same cluster or network may still reach the app: stop them, too.
2. Wait until all runs have ended in the database: runs stored before the
   upgrade have no owner, so callers can't read or cancel them afterwards
   (see [Authentication](#authentication-breaking)). List those that haven't
   in `mongosh` (`mongo` for MongoDB 3.2 of the earlier Docker Compose file),
   connected to the database of proWES (default: `runStore`):

    ```javascript
    db.runs.find(
      {
        "run_log.state": {
          $nin: ["COMPLETE", "EXECUTOR_ERROR", "SYSTEM_ERROR", "CANCELED"],
        },
      },
      { _id: 0, "run_log.run_id": 1, "run_log.state": 1, wes_endpoint: 1 },
    )
    ```

    Cancel runs that take too long, in proWES (`POST
    /ga4gh/wes/v1/runs/<run_log.run_id>/cancel`, for example through `kubectl
    port-forward svc/prowes 8080:8080`; with the owner's token, if your
    deployment checks tokens) or at their WES instance (`wes_endpoint`). Then
    wait until the query no longer lists them, as the workers store the final
    state only when they next ask the WES instance.

    Don't wait for these, which stay listed:

    - runs without `wes_endpoint.run_id`: no WES instance accepted them;
    - runs that ended at their WES instance minutes ago: no worker tracks them
      any longer. The workers of this version do (see [Run
      tracking](#run-tracking)).

    Once no others are listed, wait another minute, as the workers store the
    run logs last.

3. Stop the app and the workers, but not the database. With the legacy Helm
   chart (`prowes` and `celery-worker` are the defaults of its values
   `prowes.appName` and `celeryWorker.appName`):

    ```bash
    kubectl scale deployment prowes celery-worker --replicas=0 -n <namespace>
    ```

    With Docker Compose, before you update the files:

    ```bash
    docker compose stop prowes prowes-worker
    ```

4. To keep the runs, export the database (see [MongoDB 4.4 or
   later](#mongodb-44-or-later)) and check it for duplicates (see [Database
   indexes](#database-indexes)).
5. Remove the earlier version: uninstall the legacy chart (see [From the
   legacy chart](deployment.md#from-the-legacy-chart)), or run `docker compose
   down`, and only then update the files.

### Authentication (breaking)

The WES API now requires access tokens (before: it was served without
authentication, `disable_auth: True`): set the trusted issuers and audiences
of the deployment in `security.auth` (see [Access
control](access-control.md#authentication)); without them, all requests but
`GET /service-info` get `401 Unauthorized`. Clients must send their access
tokens (`Authorization: Bearer <token>`). Everyone who gets an accepted token
can start runs (see [Who can start
runs](access-control.md#who-can-start-runs)).

Each new run belongs to the caller that created it, the subject of its
token namespaced by its issuer, and only that caller lists, reads and
cancels it. Runs stored before have no owner and can't be read anymore:
let them finish (or cancel them) before upgrading, or set their `user_id`
in the database to the owner: `<namespace>|<subject>`, where the namespace
is the issuer unless its entry in `security.auth.issuers` sets `namespace`,
and the bare subject if that is empty (see [Run
ownership](access-control.md#run-ownership)).

Issuers whose URL contains `|` (or a comma or line break) need a
`namespace` of their own in `security.auth.issuers`: FOCA 0.23 refuses to
start otherwise, as such an issuer can't be the namespace of its subjects.

### MongoDB 4.4 or later

Current PyMongo releases refuse to connect to older servers; Docker Compose
now runs MongoDB 7.0 (before: 3.2). The data files of MongoDB 3.2 can't be
opened by MongoDB 7.0: either start with an empty database
(`$PROWES_DATA_DIR/db`; the runs stored so far are lost), or upgrade the
database one major version at a time (3.2 → 3.4 → 3.6 → 4.0 → 4.2 → 4.4 →
5.0 → 6.0 → 7.0, with `setFeatureCompatibilityVersion` after each step), or
export the runs with `mongodump` before and import them with `mongorestore`
after the upgrade.

### Configuration

Configuration files of earlier versions fail validation, naming the keys
that FOCA removed. Changed sections: `server` (no `environment` and
`use_reloader`; `debug` is `False`), `security.auth` (no
`validation_methods` and `validation_checks`), `exceptions` (`mapping`
instead of `exceptions`, `required_members` and `status_member`), and
`custom.post_runs.id_charset`, whose characters are now taken as is (before:
a Python expression such as `string.ascii_uppercase + string.digits`). Start
from
[`pro_wes/config.yaml`](https://github.com/elixir-cloud-aai/prowes/blob/dev/pro_wes/config.yaml).

### WES instances

Breaking: proWES no longer sends runs to a built-in WES instance
(`https://wes-na.cloud.e-infra.cz`): set the WES instances of the
deployment in `custom.wes.backends` (see [WES
instances](configuration.md#wes-instances); Helm chart:
`config.custom.wes.backends`, see [WES
instances](deployment.md#wes-instances)). Without any, `POST /runs` is
refused with `503 Service Unavailable`. To keep the previous behaviour, list
the former WES instance:

```yaml
custom:
  wes:
    backends:
      - type: ga4gh-wes
        url: https://wes-na.cloud.e-infra.cz
        auth: none
```

Runs stored before the upgrade are tracked and canceled at the WES instance
stored with them, as long as the backend list still has an entry for it
(see below).

Breaking: proWES authenticates at WES instances with credentials of its
own, by default with a token of its client (`auth: client_credentials`, see
[Credentials of WES
instances](access-control.md#credentials-of-wes-instances)): set the
identity provider in `custom.wes.client_credentials` and the client in the
environment variables `PROWES_CLIENT_ID` and `PROWES_CLIENT_SECRET`, or set
`auth: none` on entries of WES instances that require no credentials (as
the former one in the snippet above); the app doesn't start otherwise (and the Celery
worker can't track runs). The token of the
client is no longer passed on, also not for runs stored before the upgrade
(with authentication off, as in earlier versions, there was none to pass
on). Runs whose WES instance is not in the backend list get no requests:
keep the entries of WES instances with runs that are still tracked.
Workers of earlier versions have no credentials for WES instances, another
reason to [stop them first](#stop-the-earlier-version-first).

### WES versions

proWES reads the WES version of each WES instance (the label `wes.version`
of its entry, or its service info, `GET /service-info` of its WES API,
without credentials) and forwards each run in that version, to a WES
instance that can run it unchanged (see [WES versions](wes-versions.md),
and [how proWES reads the versions](configuration.md#wes-versions)). WES
instances that don't serve their service info anonymously, or report no
version, count as WES
1.0, with a warning in the logs: set their label `wes.version`, e.g.,
`"1.1"`. Labels of other versions stop the app on startup. Runs stored
before the upgrade are tracked as runs of WES 1.0, whose run logs are valid
in WES 1.1.0.

### Requests to WES instances (breaking)

Requests to WES instances go through FOCA's guarded HTTP client (see [WES
instances](configuration.md#wes-instances)). Check the following:

- Responses larger than `custom.wes.max_response_size` (new; default 16
  MiB) fail the request, and nothing of the run log is stored. Raise it
  for WES instances with larger run logs (and the worker's memory with it);
  fields that don't fit into a run document of 16 MiB are still left out
  (see [Run logs](#run-logs)).
- Proxy settings (`HTTPS_PROXY` and the like) and `.netrc` files of the
  environment are ignored: WES instances must be reachable directly.
- Certificates are verified with the public certificate authorities of
  proWES's dependencies, or with those of `REQUESTS_CA_BUNDLE` (as before);
  `CURL_CA_BUNDLE` is no longer read.
- Runs whose WES instance is no longer in `custom.wes.backends` (or no
  longer listed by a registry entry) get no requests, as proWES has no
  credentials for it: tracking them fails (`SYSTEM_ERROR`).
- Run requests are sent as `multipart/form-data`, as the WES API specifies
  (before: `application/x-www-form-urlencoded`).
- Failed requests are tried again (new: `custom.wes.retry`, by default 3
  tries, after 1 and 2 seconds; before: once), and new runs that a WES
  instance certainly didn't get go to the next WES instance that can run
  them (new: within `custom.post_runs.forward_timeout`, 30 seconds; before:
  the run was `SYSTEM_ERROR`), see [Retries](configuration.md#retries).
  `POST /runs` may now take over a minute: keep the timeouts of proxies
  in front of proWES (e.g., 30 seconds of the OpenShift router) and the
  Gunicorn `gracefulTimeout` longer, see [Request
  timeouts](deployment.md#request-timeouts), or lower `forward_timeout`
  (`attempts: 1` tries each request once).

### Run identifiers

`POST /runs` returns the run's own identifier, by which `GET
/runs/{run_id}` finds it (before: the identifier at the remote WES, which
proWES didn't find).

### Database indexes

The collection `runs` gets three indexes, which the app creates at its first
start (see [Database indexes](operations.md#database-indexes)): a unique
index on the run identifier (`run_log.run_id`), one for listing the
runs of a user (`user_id`, `_id` descending), and one for finding the runs
whose tracking is to be queued again (`tracking.due`). Before, the unique index was
on the keys `run_id` (which run documents don't have at the top level; the
run identifier is `run_log.run_id`) and `task_id`: duplicate run
identifiers were rejected only by the working directory of each run, not
across instances of the app that share the database but not the storage.

Workers of earlier versions replace run identifiers (see below), workers of
this version don't. Once the earlier version is
[stopped](#stop-the-earlier-version-first), and before this one starts,
check that no run identifier is stored twice, as the app doesn't start
otherwise (`IndexConflictError`). Earlier versions replaced
the identifier of a run with that of the remote WES, or with none, once the
run was tracked, so databases of long-running deployments may well hold
duplicates. In `mongosh`, connected to the database of proWES (default:
`runStore`):

```javascript
db.runs.aggregate([
  { $group: { _id: "$run_log.run_id", count: { $sum: 1 } } },
  { $match: { count: { $gt: 1 } } },
])
```

Without output, there are none. Otherwise, delete or change all but one of
the runs of each identifier listed. The index is not sparse (the previous
one was): runs without an identifier (`run_log.run_id`) count as runs of
the same identifier, listed as `_id: null`.

With `db.create_indexes_on_startup: false`, the app creates no indexes:
create the new ones by hand (see [Database
indexes](operations.md#database-indexes)).

The previous index (`run_id_1_task_id_1`) is kept, but no longer used;
drop it after the upgrade:

```javascript
db.runs.dropIndex("run_id_1_task_id_1")
```

On large collections, building the new indexes makes the first start take
longer.

### Limits of run requests

Run requests are limited and sanitized (see
[Security](configuration.md#security)): request bodies to 10 MiB
(`server.max_content_length`; before: unlimited), workflow attachments to 100
per run of 1 MiB each (`custom.post_runs.max_attachments`,
`max_attachment_size`), all with `413 Content Too Large`. Runs with
credentials in URLs (`https://user:password@host/...`) are rejected with
`400 Bad Request` (`custom.post_runs.url_credentials: reject`; set `strip` to
remove the credentials instead), as are `tags` and
`workflow_engine_parameters` with values other than strings, and runs with
`tags` larger than 16 KiB of JSON text (`custom.post_runs.max_tags_size`;
before: up to the 500 kB of a form field). Raise the limits for clients
that send larger runs, also at the reverse proxy in front of proWES. Requests
without a valid token get `401 Unauthorized` before their body is read,
also if it is larger than the limit.

### Run lists (breaking)

`GET /runs` lists at most 100 runs per page
(`custom.list_runs.max_page_size`, see [Run
lists](configuration.md#run-lists)): larger `page_size` values get `400 Bad
Request`, and so does `page_size=0`, which listed all runs before. Clients
that list all runs at once must follow `next_page_token` instead, page by
page. A `custom.list_runs.default_page_size` of `0`, or above
`max_page_size`, now stops the app on startup: set a page size from 1 to
`max_page_size` (default: 5; set it too if you set `max_page_size`
below 5). Runs stored before with tags larger than
`custom.post_runs.max_tags_size` are listed with `{}` as tags, and a
warning is logged; their run logs keep the tags, and no migration is
needed. Raise `max_tags_size` to list them with their tags. Their tags
are still read from the database for each list (up to the 500 kB of a
form field each, for at most `max_page_size` runs per page); new runs are
bounded at submission.

Workflow attachments are written with their contents, under safe file names
(before: runs with attachments failed with `500`); their contents are no
longer stored in the database. A run whose attachments can't be written
(e.g., a full volume) is stored with the state `SYSTEM_ERROR` and gets
`500`. Workers of earlier versions can't read the attachments of runs that
this version stores: [stop them first](#stop-the-earlier-version-first).

Workflow attachments are forwarded to the WES instance with the run
(before: they never reached it), under their names as sent, or under their
safe file names where the WES API doesn't allow those names or WES
instances on Windows couldn't create them (e.g., `C:/x` or `CON`), or where
they are longer than 1024 bytes (see [Runs](api.md#runs)). Attachments
named like Windows devices (e.g., `con.txt`) are written under safe file
names with a leading `_` (`_con.txt`).

The `files` argument of `WesClient.post_run()` is replaced by
`attachments`: the workflow attachments, sent as parts
`workflow_attachment`. Code that imports the client and passes `files=`
needs the new argument.

### Run logs

`GET /runs/{run_id}` returns the run request with `workflow_params`, `tags`
and `workflow_engine_parameters` as JSON objects (before: JSON-encoded
strings), as the WES specification defines them, and leaves out fields
without value (before: `null`). Responses are now validated against the
specification (`validate_responses: True`). Runs stored by earlier versions
need no migration: their run requests are returned as objects too, and
values of `tags` or `workflow_engine_parameters` that aren't strings (which
earlier versions accepted) as their JSON text (e.g., `{"threads": 4}` as
`{"threads": "4"}`), as the specification allows strings only; the database
keeps them as they are. Numbers beyond the range of floats (e.g., `1e999`)
in such values have no JSON text: their run logs get `500 Internal Server
Error`, and `GET /runs` lists them with empty tags. Credentials in the URLs
of runs stored by earlier versions are removed from the run logs returned
(not from the database).

### Errors

Error responses are problem details (`title`, `status` and `detail`, as
`application/json`) instead of `message` and `code`. Clients that read
`message` or `code` need to read `detail` and `status` instead.

The served specification declares them too: schema `ProblemDetails`
replaces `ErrorResponse` (`msg`, `status_code`) in all error responses,
and `400` (endpoints of a run), `409` (`POST /runs/{run_id}/cancel`),
`413`, `415` and `503` (`POST /runs`) are declared. Clients generated from
the specification of earlier versions need to be generated again.

Bad requests that got `500` before get `400` or `415` now: run requests
that aren't forms (e.g., JSON) get `415 Unsupported Media Type`,
`multipart/form-data` run requests without a boundary and `GET /runs` with
a malformed `page_token` get `400`. `GET /runs` with a negative `page_size`
gets `400` too (before: runs were listed as for its absolute value), and a
negative `custom.list_runs.default_page_size` stops the app on startup (see
also [Run lists](#run-lists-breaking)).
URL-encoded run requests with `workflow_attachment` get `400` (before: the
run was started without the attachments).

### Cancellation

`POST /runs/{run_id}/cancel` refuses runs that aren't cancelable with `409
Conflict`, without contacting the WES instance (see [Run
states](api.md#run-states)): finished runs (`COMPLETE`, `EXECUTOR_ERROR`,
`SYSTEM_ERROR` except those that proWES set itself, see below, `CANCELED`,
`PREEMPTED`), runs being canceled (`CANCELING`) and runs of state
`UNKNOWN` that aren't forwarded yet.
Before, every cancellation was forwarded, and proWES answered `200` with
the run identifier even if the WES instance answered with an error (`500`
if it couldn't be reached). Runs without a run at the WES instance (no or
incomplete `wes_endpoint`) now get `500` with the problem details of
`WesEndpointProblem` ("No/few requirements provided for WES endpoint.";
before: `500` "An unexpected error occurred."). Clients that cancel runs
must accept `409`.

Errors of the WES instance are now passed on instead of `200` (see [Run
states](api.md#run-states)), by the HTTP status of its response: `400`,
`401` and `403` as they are, other errors (e.g., `404` for a run it doesn't
know) as `500` ("The remote WES service answered with an error."), and
successful responses without the run identifier as `500` ("The remote WES
service sent an invalid response."; before: `500` "An unexpected error
occurred."). Clients that treated `200` as "canceled"
without checking the state of the run must handle these errors; a `200`
now means that the WES instance accepted the cancellation.

Runs that proWES itself set to `SYSTEM_ERROR` because it lost track of
them are still canceled at the WES instance: proWES now records such
errors in the run document (`system_error_by_prowes`). Runs stored by
earlier versions lack that record, so their `SYSTEM_ERROR`s are refused.
The upgrade doesn't add the record: earlier versions didn't store whether
proWES or the WES instance set `SYSTEM_ERROR`. To find these runs, e.g.,
to cancel them at the WES instance directly, list them in `mongosh`,
connected to the database of proWES (default: `runStore`):

```javascript
db.runs.find(
  {
    "run_log.state": "SYSTEM_ERROR",
    system_error_by_prowes: { $exists: false },
    "wes_endpoint.run_id": { $type: "string" },
  },
  { _id: 0, "run_log.run_id": 1, wes_endpoint: 1 },
)
```

Some of the runs listed may have been reported as `SYSTEM_ERROR` by the
WES instance; check their state there before canceling them.

### Commands

The app is served with `gunicorn --config python:pro_wes.gunicorn
pro_wes.wsgi:app` and the worker started with `celery -A
pro_wes.celery_worker worker`, both from `/app` (before: `gunicorn -c
gunicorn.py wsgi:app` and `celery -A celery_worker worker` from
`/app/pro_wes`), as in
[`docker-compose.yaml`](https://github.com/elixir-cloud-aai/prowes/blob/dev/docker-compose.yaml)
and the Helm chart (deployments that set their own `command` or `args` need
the same change). The app is created once per Gunicorn worker
(no longer also by the Gunicorn master), and the Celery worker replaces its
MongoDB client after forking (no more `MongoClient opened before fork`
warnings). Gunicorn now runs one worker with 4 threads by default
(`GUNICORN_THREADS`; before: 1).

### Image

The image is built on FOCA's image and runs as the non-root user `1000`
(group `0`; before: root); the app is installed from a wheel into
`site-packages` (before: editable, from `/app/pro_wes`, whose `api` directory
was world-writable). Only `/data` and `/tmp` (temporary files) are writable:
volumes mounted at `/data` must be writable for the user (the Helm chart sets
`fsGroup: 1000` on Kubernetes; OpenShift assigns user and group itself; see [Storage of the
runs](deployment.md#storage-of-the-runs)). Runs stored before by root may not
be writable for the user.

**Replace releases of the legacy chart before their pods pull the new
image** (e.g., with `elixircloud/prowes:latest` and `imagePullPolicy:
Always`, on their next restart; see [Helm chart](#helm-chart-breaking)), or
make the volume writable for user `1000` first. The app now refuses to start if
it can't write to `custom.post_runs.storage_path` (before: only `POST /runs`
failed). Run directories that root created before stay root's; to make them
writable too, run `chown -R 1000:1000 /data` as root on the volume (e.g.,
from a debug pod). The image now has a health check (the Swagger UI) and a
default command (Gunicorn, see above).

### Image tags

Images of commits on `dev` are tagged `dev` and `sha-<commit>` (the full
commit hash), and are scanned, signed and attested (see [Verifying
images and charts](operations.md#verifying-images-and-charts));
tags by date (`YYYYMMDD`) are no longer pushed, and `latest` no longer
follows `dev`. Releases are tagged with their version (`X.Y.Z`), and
`latest` moves to the highest final release (never to a pre-release; see
[Versioning and releases](development.md#versioning-and-releases)); until
this release, it keeps the last image pushed the old way. **Deployments
that pull `latest`** (e.g., releases of the legacy Helm chart, whose
default was `elixircloud/prowes:latest`, with `imagePullPolicy: Always`)
get this release's image on their next restart, with the changes above:
replace them before (see [Helm chart](#helm-chart-breaking)), and pin a
release (`X.Y.Z`) rather than `latest`, or, to follow `dev`, `dev` or
better an existing `sha-<commit>` tag, which never moves (commits that a
newer push overtook before their image was published have none). The tag
`dev` exists from the first commit published this way.

### Docker Compose

[`docker-compose.yaml`](https://github.com/elixir-cloud-aai/prowes/blob/dev/docker-compose.yaml)
builds the image `prowes:local` (before: `prowes:latest`) and keeps its data
in named volumes instead of `PROWES_DATA_DIR` (default `../data/pro_wes`),
whose data isn't migrated. It runs MongoDB 7.0, RabbitMQ 4.4 with the
credentials `prowes:prowes` (configurable, see [Getting
started](getting-started.md#quick-start); before: `guest`) and Flower 2.1
only with the profile `monitoring` and basic authentication. proWES (port
8090) and Flower (port 5565) are published on the host's loopback interface
only; RabbitMQ (before: 5682) and MongoDB (before: 27027) are no longer
published.

### Broker

`RABBIT_HOST` and `RABBIT_PORT` are read by the app configuration (`jobs`);
`CELERY_BROKER_URL` takes precedence.

### Logs

The Celery worker logs in the format of the app (section `log`) instead of
Celery's own.

### Service info (breaking)

The service info is served by FOCA from the configuration, no longer from
the database:

- Move `custom.service_info` to `service_info.service` (the app refuses to
  start with `custom.service_info`). The WES fields
  (`workflow_type_versions`, ...) stay in it and are checked on startup;
  `contactUrl` must be a URI (e.g., `mailto:support@example.org`, not
  `support@example.org`).
- `POST /service-info` is gone (`405 Method Not Allowed`): change the
  service info in the configuration and restart the app. Service info
  posted to or changed in the database before is ignored; the collection
  `service_info` is no longer used and can be dropped
  (`db.service_info.drop()` in the database of the runs).
- `version` is the version of the installed package unless
  `service_info.service.version` is set (before: `0.18.0` from the
  example configuration). Images built without
  `--build-arg SETUPTOOLS_SCM_PRETEND_VERSION=<version>` report
  `0.0.0.dev0`.
- Fields that aren't set are left out instead of being served as `null`,
  and values are served as configured (e.g., URLs are no longer
  normalized). Runs with states that proWES doesn't know are left out of
  `system_state_counts`. Startup no longer fetches the GA4GH service info
  schema from GitHub.
- The Helm chart no longer creates the collection `service_info`; set the
  service info of the deployment in `config.service_info` of the chart's
  values, which the chart passes to the app as a configuration overlay
  (see [Service info](deployment.md#service-info) in Deployment).
- Runs that proWES accepted keep being tracked if their workflow type or
  version is later removed from `workflow_type_versions` (new runs are
  still checked). Workers of earlier versions still check stored runs
  against the service info in the database, so [stop them
  first](#stop-the-earlier-version-first).

### Helm chart (breaking)

The Helm chart was rebuilt on FOCA's library chart `foca-common`, like the
charts of proTES and cloud-registry, and runs on vanilla Kubernetes and
OpenShift alike: the values changed (rendering fails on those of the legacy
chart, naming their replacements), and resource names are derived from the
release name. Releases of the legacy chart can't be upgraded in place:
uninstall them and install the chart anew, as described in [From the legacy
chart](deployment.md#from-the-legacy-chart). The chart passes `config` to the
app and the worker as a configuration overlay, takes all credentials from
Secrets of your own, and deploys the image of its own version by default (the
chart in the repository: `dev`; set `prowes.tag` for another one).

### WES 1.1.0 (breaking)

proWES serves WES 1.1.0 instead of 1.0.1 (see [API](api.md#wes-110)):

- Service info: `workflow_engine_versions` maps each engine to an object
  (`cwltool: {workflow_engine_version: ["3.1"]}`; before: `cwltool:
  "3.1"`); the app refuses to start with the old form. Set
  `type.version` and `supported_wes_versions` to `1.1.0` if your
  configuration sets them (see [Service info](configuration.md#service-info)).
  The example of the Helm chart's `config` (`deployment/values.yaml`) has
  the new form.
- `GET /runs/{run_id}/tasks` and `GET /runs/{run_id}/tasks/{task_id}` are
  served: read at WES instances of WES 1.1, else from the stored task logs
  (see [Tasks](api.md#tasks)). Task logs of runs tracked from now on keep
  the `id` and `tes_uri` of the WES instance; run logs get `task_logs_url`
  where `server.public_url` is set (for every run). Runs
  stored by earlier versions need no migration: their task logs, without
  identifiers, get their positions as identifiers.
- `workflow_engine` and `workflow_engine_version` in `POST /runs` are
  stored and forwarded to WES instances of WES 1.1 only (see [WES
  versions](wes-versions.md#routing)); empty fields choose no engine, as
  with WES 1.0.1, whose specification didn't have them. If a WES instance
  of WES 1.1 reports no version of the WES specification in its service
  info (e.g., Sapporo), label it `wes.version: "1.1"`: it counts as WES
  1.0 otherwise, and runs that choose the engine are refused if no other
  WES instance of WES 1.1 is configured (`400 Bad Request`, or `503
  Service Unavailable` while a WES instance hasn't answered yet, or if its
  version changed meanwhile).
- Run and task logs keep the `system_logs` of the WES instance (runs
  tracked from now on).
- Runs that the WES instance preempts get the final state `PREEMPTED`
  (before: proWES couldn't read the state, retried
  `custom.post_runs.polling_attempts` times and then set the run to
  `SYSTEM_ERROR`); they aren't resubmitted (see [Run
  states](api.md#run-states)). Clients must accept the new state, which
  `system_state_counts` of the service info counts, too.
  Older app and worker versions don't know `PREEMPTED`: an older worker
  sets a preempted run to `SYSTEM_ERROR`, and an older app fails with
  `500` on `GET /runs/{run_id}` for runs stored as `PREEMPTED`. So [stop
  the earlier version first](#stop-the-earlier-version-first), and don't
  downgrade below this version once runs are stored as `PREEMPTED`.
- `GET /runs` lists runs as `RunSummary` (before: `RunStatus`): besides
  `run_id` and `state`, each run has `tags` (`{}` without tags) and, once
  the WES instance has reported them, `start_time` and `end_time` (see
  [Run lists](api.md#run-lists)). WES 1.1.0 allows both forms, and the
  new fields are additions: clients that read only `run_id` and `state`
  keep working. Runs stored before are listed with the times and tags
  that are stored; no migration is needed.
- Clients that read the service info must accept the object form of
  `workflow_engine_versions` (and the version `1.1.0`). Otherwise, the
  endpoints and fields of WES 1.0.1 are unchanged: clients of the runs
  endpoints keep working.

### Timeouts (breaking)

Gunicorn's threaded workers don't stop requests that hang, so requests to
the remote WES are limited: forwarding runs by
`custom.post_runs.timeout_post` (now 30 seconds; before: none), also for
reading run logs, canceling runs by `custom.defaults.timeout`. Both now
limit each request as a whole (before: each wait for data), and both are
required positive numbers of at most 86400 seconds: configurations that set
them to `null` (to disable them) fail validation on startup; set a number of
seconds instead.
`custom.post_runs.timeout_job` (the time limit of tracking a run) may still
be `null`.

### Run logs

The Celery worker stores the outputs, the engine log and the task logs of
the remote run log, each if it is valid (invalid ones and run logs that
can't be read are logged as warnings); the run keeps its own identifier and
state (before: the task failed before storing any). Other fields, e.g., of
WES 1.1, are left out, and so are fields that MongoDB can't store (for
example, as the run document would be larger than 16 MiB).

### Run tracking

Workers go on tracking runs after a worker was stopped, or if a run couldn't
be queued (before: such runs kept their last state for good), see [Restarts
of the worker](operations.md#restarts-of-the-worker). `POST /runs` returns
the run if the broker is unavailable (before: `500`, although the WES
instance had got the run).

[Stop the earlier version](#stop-the-earlier-version-first) before you start
the first new worker: it doesn't mark the runs that it creates and tracks, so
runs could be tracked twice for a while, or be lost with an old worker.

Each time a worker of this version starts, it also queues the tracking
of all runs of earlier versions that have no final state, but an identifier
at the WES instance. Runs that the WES instance no longer knows, or whose
WES instance is no longer in `custom.wes.backends`, become `SYSTEM_ERROR`
after `custom.post_runs.polling_attempts` failed requests (about 5 minutes
by default). Until then, each of them occupies a process of a worker, so new
runs may have to wait if there are many: to count them before the upgrade,
run in `mongosh`, connected to the database of proWES (default: `runStore`):

```javascript
db.runs.countDocuments({
  "run_log.state": {
    $nin: ["COMPLETE", "EXECUTOR_ERROR", "SYSTEM_ERROR", "CANCELED"],
  },
  "wes_endpoint.run_id": { $type: "string" },
})
```

The number of runs that are tracked at a time is limited by the processes of
the workers, as before: the Helm chart now has 10 processes instead of 2,
and the worker requests 1 GiB of memory instead of 512 MiB (also its limit),
with a CPU limit of 500m instead of 200m; check the quotas of your namespace.
If you set `worker.command` or `worker.resources` yourself, your values stay:
adapt both together (see [Number of tracked
runs](operations.md#number-of-tracked-runs)).

### Tokens and failed runs

Requests to WES instances carry proWES's own credentials, if any (see [WES
instances](#wes-instances); before: `Authorization: Bearer None` for runs
submitted without a token, which WES instances that check tokens rejected
as an invalid token), and headers of one request to the remote WES no
longer stick to later ones (e.g., a `Content-Type`).

The HTTP status of the answer of the WES instance to `POST /runs` now
decides whether it accepted the run (before: an answer of an error status
with a `run_id` counted as success). Errors other than `400`, `401` and `403`
get `500` "The remote WES service answered with an error." (before: "An
unexpected error occurred.", or "Could not reach remote WES service." if the
answer was no JSON), and successful answers without a usable run
identifier get `500` "The remote WES service sent an invalid response." and
set the run to `SYSTEM_ERROR` (before: the run stayed `UNKNOWN`). Runs that
earlier versions left `UNKNOWN` without an identifier of the remote run
(`wes_endpoint.run_id`) stay so.

Runs whose document has no identifier of the remote run are set to
`SYSTEM_ERROR` when the Celery worker fails to track them (before: they
stayed `INITIALIZING`).
