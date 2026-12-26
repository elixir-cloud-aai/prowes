# API

proWES serves the [GA4GH WES
API](https://github.com/ga4gh/workflow-execution-service-schemas), version
[1.1.0](https://github.com/ga4gh/workflow-execution-service-schemas/releases/tag/1.1.0),
at the base path `/ga4gh/wes/v1`. The specification is served at
`/ga4gh/wes/v1/openapi.json` and a Swagger UI at `/ga4gh/wes/v1/ui/`. The
specifications are in
[`pro_wes/api/`](https://github.com/elixir-cloud-aai/prowes/tree/dev/pro_wes/api):
the WES specification as published (one change: it references the schema
of the GA4GH service info in `additions.openapi.yaml` instead of fetching it
from GitHub on startup), and `additions.openapi.yaml`, which is merged over
it. So the vendored file has that one change only, while the two files
merged deviate from WES 1.1.0 in the following only (when serving, FOCA
adds the controllers to all operations, `x-openapi-router-controller`, and
fills in OpenAPI defaults, e.g., `style` of parameters):

| Deviation | Why |
| --- | --- |
| `openapi`, `info` (except `info.version`) and `servers` | Those of proWES |
| `x-openapi-router-controller` of `GET /service-info` | The service info is served by FOCA |
| `security` (bearer tokens, scheme `bearerAuth`), `security: []` of `GET /service-info` | WES recommends bearer tokens, but declares no security scheme; all operations but the service info require access tokens (see [Access control](access-control.md#authentication)) |
| Schemas `Service` and `ServiceType` | The schemas of the GA4GH service info 1.0.0, which WES references on GitHub |
| Schema `ProblemDetails`, used by all error responses instead of `ErrorResponse` (`msg`, `status_code`) | Errors are problem details (see [Errors](#errors)); `ErrorResponse` stays in the specification, unused |
| `400` of the endpoints of a run (`/runs/{run_id}...`); `413`, `415` and `503` of `POST /runs`; `409` of `POST /runs/{run_id}/cancel` | proWES extensions: statuses that proWES answers with (`400` for unknown or invalid parameters, which all operations reject), but WES doesn't declare (clients generated from the published WES specification don't know them) |
| Descriptions of `401`, `403` and `500` of `POST /runs/{run_id}/cancel`, of `500` of `GET /runs/{run_id}/tasks` and `GET /runs/{run_id}/tasks/{task_id}` (and of their `400`) | They may also be the answer of the WES instance to the cancellation (see [Run states](#run-states)) or to the request for tasks (see [Tasks](#tasks)) |

Statuses that any request can get, whatever its operation, are not declared
per operation: `404` for unknown paths, `405 Method Not Allowed`, and `413
Content Too Large` for bodies larger than `server.max_content_length` (on
operations other than `POST /runs`, which declares it). They are problem
details too.

The contract tests (`tests/ga4gh/wes/test_spec.py`) fail on any other
change of the vendored file or deviation of the merged specification;
`tests/ga4gh/wes/test_error_responses.py` checks that error responses are
those declared.

| Endpoint | Description |
| --- | --- |
| `GET /service-info` | The service info, served by FOCA from the configuration (see [Service info](configuration.md#service-info)) |
| `POST /runs` | Start a run: forwards it to a WES instance (see [Runs](#runs)) |
| `GET /runs` | List runs, newest first, as `RunSummary` (see [Run lists](#run-lists)), with `page_size` and `page_token`; `next_page_token` is empty on the last page. `page_size` defaults to `custom.list_runs.default_page_size` (5), and may be 1 to `custom.list_runs.max_page_size` (100); other sizes and malformed page tokens (not 24 hexadecimal characters, as the `next_page_token` of proWES) get `400 Bad Request` |
| `GET /runs/{run_id}` | The run log of a run |
| `GET /runs/{run_id}/status` | The state of a run |
| `POST /runs/{run_id}/cancel` | Cancel a run, if it is cancelable (see [Run states](#run-states)) |
| `GET /runs/{run_id}/tasks` | The tasks of a run (WES 1.1.0), with `page_size` and `page_token`, read at its WES instance or from the stored task logs (see [Tasks](#tasks)); `page_size` has the bounds of `GET /runs` |
| `GET /runs/{run_id}/tasks/{task_id}` | A task of a run (WES 1.1.0), read at its WES instance or from the stored task logs (see [Tasks](#tasks)); `404` for unknown tasks |

### WES 1.1.0

What proWES does with the additions of WES 1.1.0 so far:

| Addition | proWES |
| --- | --- |
| `workflow_engine` and `workflow_engine_version` of `POST /runs` | Stored, returned in the run log (`request`) and forwarded to WES instances of WES 1.1, the only ones that can run them (see [WES versions](wes-versions.md#routing)); empty fields choose no engine and are left out. `workflow_engine_version` requires `workflow_engine`, as specified; both must be form fields, not files |
| Task endpoints, `task_logs_url` of run logs | Served (see [Tasks](#tasks)); run logs keep `task_logs` (deprecated in WES 1.1.0), as the WES instance sent them: `TaskLog` objects (with `id` and `tes_uri`) or `Log` objects; `task_logs_url` is the URL of the tasks at proWES, for every run where `server.public_url` is set |
| `system_logs` of logs | Stored from the run logs of the WES instance and returned in `run_log` and `task_logs` |
| State `PREEMPTED` | Tracked as a final state and returned as is (see [Run states](#run-states)) |
| `RunSummary` in `GET /runs` | Runs are listed as `RunSummary` (identifier, state, start and end time, tags), which WES 2.0.0 will require, as the description of `RunListResponse` in WES 1.1.0 announces (see [Run lists](#run-lists)) |
| `workflow_engine_versions` of the service info | Versions of each engine as objects (`{"cwltool": {"workflow_engine_version": ["3.1"]}}`), see [Service info](configuration.md#service-info) |

The WES instances that runs are forwarded to may serve WES 1.0 (1.0.0,
1.0.1) or 1.1.0: proWES forwards each run in the version of its WES
instance, to one that can run it unchanged, and serves their responses in
WES 1.1.0 (see [WES versions](wes-versions.md)).

## Runs

For `POST /runs`, proWES validates the request (a form, as the WES API
defines it), checks its limits and the credentials in its URLs (see [Run
requests](configuration.md#run-requests)), stores the run in its database,
writes its workflow attachments to the storage of the runs
(`custom.post_runs.storage_path`, see
[Configuration](configuration.md#settings)) and forwards the request to a
WES instance: the first of `custom.wes.backends` that can run it, in the
WES version of that WES instance (see [WES
instances](configuration.md#wes-instances) and [WES
versions](wes-versions.md)). Without any, it refuses the run with `503
Service Unavailable`, before anything is stored.

The workflow attachments (`workflow_attachment`) are forwarded with the
run, in their order, to each WES instance that the run is sent to. Their
file names are forwarded as sent, directories included, so that relative
paths in the run request (e.g., `workflow_url: main.cwl` or an input
`data/input.txt`) find them at the WES instance. Names that the WES API
doesn't allow, or that aren't relative paths, are forwarded under the safe
file name that proWES writes them under instead (see [Run
requests](configuration.md#run-requests)), so that neither WES instances
on Linux nor those on Windows write them outside the run's directory:

- absolute paths, and names with `..`, `.` or empty parts (e.g., `a//b`)
- names with parts that start or end with a space or end with a dot
- names with parts that Windows reserves for devices (`CON`, `PRN`, `AUX`,
  `NUL`, `COM0` to `COM9`, `LPT0` to `LPT9`, `CONIN$` and `CONOUT$`, in any
  case and also with extensions, e.g., `con.txt`)
- names with backslashes, percent signs, characters that aren't printable,
  or characters that Windows doesn't allow in file names: `:` (which also
  makes drive-qualified names such as `C:/x` absolute), `<`, `>`, `|`, `?`,
  `*` and double quotes
- names with lookalikes of `\`, `/`, `:` or double quotes that Windows code
  pages turn into them (e.g., `¥` and `∕`, U+00A5 and U+2215)
- names that Unicode normalization (NFKC) changes (e.g., the fullwidth
  `．．／`, which would become `../`)
- names longer than 1024 bytes, or with a part longer than 255 bytes (the
  limit leaves room for the run directory within the 4096 bytes of a path
  on Linux; WES instances on Windows may need long paths enabled for names
  longer than about 200 characters)

For example, `../input.txt` is forwarded as `input.txt`, `C:/input.txt` as
`C_input.txt` and `con.txt` as `_con.txt`. Names that clash only at the WES
instance (e.g., `data` and `data/input.txt`) are forwarded as they are.

`POST /runs` returns the run's own identifier, by which `GET
/runs/{run_id}` finds it; the identifier at the WES instance is kept in the
database. A Celery worker then tracks the run at the WES instance: it polls
its state and, once the run has finished, stores its outputs, its engine log
and its task logs (see [Run tracking](operations.md#run-tracking)). `GET
/runs/{run_id}` and `GET /runs/{run_id}/status` answer from the database;
`POST /runs/{run_id}/cancel` forwards the cancellation to the WES instance
if the run is cancelable (see [Run states](#run-states)). The number of runs
that are tracked at a time is limited (see [Number of tracked
runs](operations.md#number-of-tracked-runs)): further runs, which the WES
instances may already execute, stay `UNKNOWN` until others have finished.

`GET /runs/{run_id}` returns the run request with `workflow_params`, `tags`
and `workflow_engine_parameters` as JSON objects, as the WES specification
defines `RunLog` (the form of `POST /runs` has them as JSON-encoded
strings), and leaves out fields without value (e.g., an `exit_code` that the
WES instance didn't report). Fields that are empty or missing in the form
(`tags`, `workflow_engine_parameters`) are empty objects; fields that aren't
JSON objects are refused with `400 Bad Request` before the run is stored
(see [Errors](#errors)). The database keeps the fields as JSON text, as they
were sent to the WES instance; runs that versions before 0.20.0 stored with
values other than strings in the objects `tags` or
`workflow_engine_parameters` have those values returned as their JSON text
(e.g., `{"threads": 4}` as `{"threads": "4"}`). All responses are
validated against the specification (see
[Responses](configuration.md#responses)).

### Run lists

`GET /runs` lists the runs of the caller (see [Run
ownership](access-control.md#run-ownership)) as `RunSummary` objects, from
the database:

| Field | proWES |
| --- | --- |
| `run_id` | Identifier of the run at proWES |
| `state` | State of the run (see [Run states](#run-states)) |
| `start_time` | `start_time` of the engine log (`run_log`) that the WES instance reported, as is; left out until it is reported |
| `end_time` | `end_time` of the engine log, as is; left out until it is reported (e.g., while the run is running) |
| `tags` | `tags` of the run request, as an object (`{}` without tags) |

```json
{
  "runs": [
    {
      "run_id": "Q7HXBD",
      "state": "COMPLETE",
      "start_time": "2026-11-19T10:00:00Z",
      "end_time": "2026-11-19T11:00:00Z",
      "tags": {"project": "demo"}
    }
  ],
  "next_page_token": ""
}
```

The tags of runs stored by earlier versions are returned as WES defines
them, objects of strings: other values (numbers, booleans, `null`, objects
and arrays) as JSON (e.g., `"1"`, `"true"`), and URLs without credentials.
Tags that can't be read (e.g., with malformed URLs) are returned as `{}`,
and an error is logged, so that one run doesn't fail the whole list.

Lists are bounded: pages have at most `custom.list_runs.max_page_size` runs
(default 100), and tags at most `custom.post_runs.max_tags_size` bytes of
JSON text (default 16 KiB; see [Run lists](configuration.md#run-lists) and
[Run requests](configuration.md#run-requests)). WES calls `page_size` the
preferred number of runs, and has services return at most that many:
proWES refuses page sizes above the maximum with `400 Bad Request`, as
cloud-registry does with its page sizes, rather than returning fewer, so
that clients learn the limit; it refuses `0`, as a page of at most 0 runs
lists none, rather than listing all runs. The served specification keeps
the description of `page_size` of WES: the maximum is configured, so it
isn't declared there. Tags of stored runs larger than the limit (e.g.,
stored before it) are listed as `{}`, with a warning logged for each run
listed; run logs keep them.

### Tasks

`GET /runs/{run_id}/tasks` and `GET /runs/{run_id}/tasks/{task_id}` (WES
1.1.0) serve the tasks of a run, with the access checks of `GET
/runs/{run_id}`: unknown runs get `404`, runs of other users `403` (see
[Run ownership](access-control.md#run-ownership)).

For runs at a WES instance of WES 1.1 (see [WES versions](wes-versions.md)),
proWES asks the WES instance, for the run there, with the credentials of
the WES instance, never the client's (see [Credentials of WES
instances](access-control.md#credentials-of-wes-instances)), and returns
the tasks as the WES instance sent them. Task lists ask for the page size
of the request, with the bounds of `GET /runs` (`custom.list_runs`, see
[Run lists](#run-lists)), and pass the page tokens of the WES instance on
with the prefix `remote:` (e.g., `"remote:p2"`), which proWES strips before
it sends them back to the WES instance; page tokens without a prefix are sent
as they are. So a page token of the WES instance never looks like one of the
stored task logs (see below), even if it starts with `stored:`. A page
with more tasks than asked for, or a task of another identifier than asked
for, is an invalid response (`500`, "The remote WES service sent an invalid
response."). Task identifiers `.` and `..` are never sent to the WES
instance (they would address other resources there): they are looked up in
the stored task logs; so are the tasks of runs whose identifier at the WES
instance is `.` or `..`. Tasks whose identifier contains `/` are listed, but
`GET /runs/{run_id}/tasks/{task_id}` can't address them (`404`): `%2F` is
decoded before routing, as for all path parameters.

The stored task logs answer instead (`task_logs` of the run log, which the
worker stores from the run log of the WES instance, see [Run
tracking](operations.md#run-tracking)):

- for runs at WES instances of WES 1.0, which have no task endpoints, or
  of a version that proWES doesn't know (e.g., runs stored by earlier
  versions);
- for runs without a run at a WES instance (e.g., runs that failed before
  they were forwarded): they have no tasks;
- for runs at a WES instance that the backend list no longer yields (e.g.,
  removed from `custom.wes.backends`): proWES has no credentials for it,
  so it isn't asked;
- when the WES instance answers `404`, `405` or `501`: it doesn't serve the
  task endpoints, or doesn't know the run (e.g., any longer) or the task.

Stored task logs keep the identifiers (and TES URIs) of the WES instance if
they are strings, also those of task logs without name. If no stored task log has one (`Log`, e.g., of WES 1.0),
their positions in `task_logs` are their identifiers, from `"0"`; otherwise
those without get their position with the prefix `pos-` (e.g., `"pos-3"`,
with a suffix such as `"pos-3-1"` if another task has that identifier
already), so that generated identifiers never collide with stored ones
(identifiers that the WES instance sent twice are kept as they are). Task
logs without
name get their identifier as name. They are
paged with page tokens of proWES: `stored:` and the position of the first
task of the next page (e.g., `"stored:5"`). The prefix tells them apart from
page tokens of WES instances (`remote:`, see above): proWES never sends them
to the WES instance, and reads the page from the stored task logs. A page
token of the WES instance that reaches the stored task logs (e.g., the WES instance served
the first pages, but now answers `404`) gets `400 Bad Request` saying that
paging restarted: request the first page again, without `page_token`.
Malformed page tokens get `400 Bad Request` too. Runs get their
task logs once the worker has read the run log of the WES instance, when it
starts tracking the run and once the run has finished; a run that is still
running may list no tasks or not all of them yet.

Other answers of the WES instance: `400` is passed on. `401` and `403`
become `500` ("The remote WES service refused the credentials of
proWES."): the requests carry only proWES's credentials, so they say
nothing about the client's, unlike for cancellations, which the client
asks for (see [Run states](#run-states)). Other errors become `500` ("The
remote WES service answered with an error."), and so do invalid responses
and WES instances that can't be reached.

Run logs (`GET /runs/{run_id}`) have `task_logs_url`, as proWES serves the
tasks of every run (at the WES instance, or from the stored task logs, also
for runs at WES 1.0): the URL of `GET /runs/{run_id}/tasks` at proWES,
built from `server.public_url` (see [WES
instances](configuration.md#wes-instances)), never the URL of the WES
instance, which clients can't use without its credentials. Without
`server.public_url`, run logs have no `task_logs_url`, as proWES doesn't
build URLs from requests, whose `Host` header clients control.

### Run states

Runs have the states of WES 1.1.0. proWES stores the state that the WES
instance reports, as is, and returns it in `GET /runs`, `GET
/runs/{run_id}` and `GET /runs/{run_id}/status`; the service info counts
the runs in each state (`system_state_counts`).

| State | Final | Cancelable | proWES |
| --- | --- | --- | --- |
| `UNKNOWN` | No | Once forwarded | Set when a run is stored, until the worker starts tracking it, or stored as reported; tracking goes on |
| `QUEUED` | No | Yes | Stored as reported; tracking goes on |
| `INITIALIZING` | No | Yes | Set when the worker starts tracking an `UNKNOWN` run, or stored as reported; tracking goes on |
| `RUNNING` | No | Yes | Stored as reported; tracking goes on |
| `PAUSED` | No | Yes | Stored as reported; tracking goes on |
| `CANCELING` | No | No | Stored as reported; tracking goes on |
| `COMPLETE` | Yes | No | Stored; tracking ends |
| `EXECUTOR_ERROR` | Yes | No | Stored; tracking ends |
| `SYSTEM_ERROR` | Yes | If set by proWES, and it knows the run's identifier at the WES instance | Stored; tracking ends. Also set by proWES for runs it fails to forward or track (see [Run tracking](operations.md#run-tracking)) |
| `CANCELED` | Yes | No | Stored; tracking ends |
| `PREEMPTED` | Yes | No | Stored; tracking ends (WES 1.1.0) |

Once a run has a final state, the Celery worker stops polling it and
stores its run log. `PREEMPTED` means that the WES instance stopped the
run, e.g., because the resources it ran on were reclaimed. proWES treats it
like the other final states: it doesn't resubmit the run, to the same or to
another WES instance, and returns `PREEMPTED` to clients, which can submit
the run again.

`POST /runs/{run_id}/cancel` forwards cancellations of cancelable runs
only, by the state that proWES has stored at the time of the request:
runs in the states `QUEUED`, `INITIALIZING`, `RUNNING` and `PAUSED`, and
runs whose state proWES doesn't know, once they have a run at the WES
instance: runs of state `UNKNOWN` (e.g., forwarded but not yet tracked by
the worker, or reported as `UNKNOWN` by the WES instance), and runs that
proWES itself set to `SYSTEM_ERROR` (see below). Other runs get `409
Conflict` (problem details, "The run can't be canceled in its current
state."), and the WES instance isn't contacted: finished runs (including
those that the WES instance reported as `SYSTEM_ERROR`), runs that are
being canceled already (`CANCELING`), and runs of state `UNKNOWN` that
proWES hasn't forwarded yet (try again once `POST /runs` has returned). A
run in a cancelable state without a run at the WES instance gets `500`
("No/few requirements provided for WES endpoint.").

proWES sets runs to `SYSTEM_ERROR` itself when it gives up tracking them
(see [Run tracking](operations.md#run-tracking)): the WES instance is
unreachable or answers with errors for too long, or tracking takes longer
than `custom.post_runs.timeout_job`. Such a run may still be running at the
WES instance, so proWES forwards its cancellation. The stored state stays
`SYSTEM_ERROR`, as proWES doesn't track the run any longer; check the
outcome at the WES instance. proWES records which `SYSTEM_ERROR`s it set
itself (`system_error_by_prowes` of the stored run); runs stored by earlier
versions don't have that record, and their cancellations are refused, as
are those of runs without an identifier at the WES instance: runs that the
WES instance refused or didn't get, and runs whose identifier proWES
couldn't read from its answer (see [Errors](#errors)).

proWES answers `200` with the run identifier only once the WES instance has
accepted the cancellation. If it refuses it or can't be reached, proWES
answers with an error, and the stored state stays as it is. Errors are
told by the HTTP status of the response, whatever its body (e.g., an
`ErrorResponse` of WES, problem details, or an error page of a proxy):

| WES instance | proWES |
| --- | --- |
| `400`, `401` or `403` | The same status (as when a run is forwarded); proWES sends its own credentials to WES instances, never the client's, so `401` and `403` mean that the WES instance refused proWES's credentials |
| Another error status (e.g., `404`: it doesn't know the run, or `500`) | `500`, "The remote WES service answered with an error." |
| `2xx` without the run identifier (a JSON object `RunId`) | `500`, "The remote WES service sent an invalid response." |
| Not reached, or its response not read (e.g., connecting or the TLS handshake failed, the response timed out, see `custom.defaults.timeout`, a redirect, which proWES doesn't follow, see [Failed requests to WES instances](operations.md#failed-requests-to-wes-instances), or a `2xx` response is no JSON) | `500`, "Could not reach remote WES service." |

The WES instance may have canceled the run even if proWES couldn't read
its response; check the state of the run later (`GET /runs/{run_id}`).

## Errors

Errors are sent as problem details ([RFC
9457](https://www.rfc-editor.org/rfc/rfc9457)), with the members `title`,
`status` and `detail`, as `application/json` (section `exceptions` of the
configuration, see the [API reference](reference.md#errors)), as the
served specification declares them (schema `ProblemDetails`), so that
clients generated from it can read them. If proWES knows the invalid fields
of a request, they are listed (`errors`), with `type` and `code`
(`invalid-request`).
For example, a run that doesn't exist:

```json
{
  "title": "Not found",
  "status": 404,
  "detail": "The requested run wasn't found."
}
```

Requests without a valid access token get `401 Unauthorized`, with a
Bearer challenge (`WWW-Authenticate`); requests for runs of other users, and
with tokens whose subject can't own runs, get `403 Forbidden` (see [Access
control](access-control.md)). Only `GET /service-info` needs no token.
The token is checked first: run requests without a valid token get `401`
whatever their body, so `400` and `415` for bodies that aren't readable
forms are answered to authenticated clients only.

Errors of the WES instance when a run is forwarded become `400`, `401`,
`403` or, for all others, `500` responses of proWES ("The remote WES service
answered with an error."), and the run gets the state `SYSTEM_ERROR`. The
HTTP status of its answer decides, whatever the body (for example, problem
details). The run gets the state `SYSTEM_ERROR` in these cases, too:

- The WES instance answers with `2xx` and JSON without a usable run
  identifier: `500`, "The remote WES service sent an invalid response."
- The WES instance can't be reached, or its answer can't be read (for
  example, a timeout, or a `2xx` answer that is no JSON): `500`, "Could not
  reach remote WES service."
- The workflow attachments can't be written to the storage of the runs:
  `500`, "Storage is not accessible."; the run is not forwarded.

After an invalid answer, one that can't be read, or `502`, `503` or `504`
(which gateways may send after the WES instance got the run), the WES
instance may be executing the run. proWES can't track or cancel it, as it
doesn't know its identifier there; check the WES instance.

Error responses of `POST /runs` for requests that proWES rejects (neither
stored nor forwarded):

| Status | Cause |
| --- | --- |
| `400 Bad Request` | The form is invalid (e.g., a `multipart/form-data` body without a boundary, a URL-encoded body with `workflow_attachment` (URL-encoded forms can't carry files), a missing field, `workflow_engine_version` without `workflow_engine`, `workflow_engine` or `workflow_engine_version` sent as a file, `workflow_params` that is no JSON object or has an object with duplicate keys, `tags` or `workflow_engine_parameters` with values other than strings, `tags` larger than `custom.post_runs.max_tags_size`), the workflow type or version isn't supported, no WES instance can run the run unchanged (e.g., it chooses the workflow engine, and all WES instances are of WES 1.0; see [WES versions](wes-versions.md#routing)), a URL has credentials (`custom.post_runs.url_credentials: reject`) or is malformed, or a workflow attachment has no file name, a safe file name longer than 255 bytes, or the same safe file name as another one (see [Run requests](configuration.md#run-requests)) |
| `413 Content Too Large` | The request body is larger than `server.max_content_length` (see [Request size limit](configuration.md#request-size-limit)), the run has more workflow attachments than `custom.post_runs.max_attachments`, or an attachment is larger than `custom.post_runs.max_attachment_size` |
| `415 Unsupported Media Type` | The body isn't a form: run requests are `multipart/form-data` (as in WES), or `application/x-www-form-urlencoded` if they have no workflow attachments; other media types (e.g., JSON) and bodies without a media type are refused |
| `503 Service Unavailable` | No WES instance is available: none is configured (`custom.wes.backends`), or its registries list none (yet) (see [WES instances](configuration.md#wes-instances)) |

The `detail` of most names the cause, for some with the invalid fields in
`errors` (for example, unknown fields, tags that are too large, or a workflow
engine that no WES instance lets runs choose). Missing required fields and
fields with invalid values (for example, `workflow_params` that is no JSON
object) only get "The request is malformed."; so do requests that the WES
instance refuses with `400`. Credentials of URLs are never echoed.
`POST /runs/{run_id}/cancel` refuses runs that aren't cancelable with `409
Conflict` (see [Run states](#run-states)).
Responses that don't conform to the specification (e.g., a
stored run log that is invalid) become `500 Internal server error`.
