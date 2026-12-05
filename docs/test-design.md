# Test design and coverage

## Scope and approach

The tests are derived from the HTTP and configuration behavior described in
the [README](../README.md) and implemented in
[`main.py`](../src/hermesbaby/hermes/main.py). The primary use cases are
checking service health, publishing an archive to a path (including replacing
an existing deployment), and deleting a deployment. Authentication, URL
restrictions, configuration, and archive safety affect these use cases.

[`hermes.bats`](../tests/e2e/hermes.bats) exercises real HTTP requests with
curl against a locally spawned Uvicorn server. Each test has a temporary data
directory, a configured token and URL allowlist, and a fresh server. It checks
HTTP status, selected JSON fields, and filesystem effects. The existing
[`test_main.py`](../tests/test_main.py) complements this with FastAPI
`TestClient` tests and subprocess configuration checks; those are not
network-level end-to-end tests.

Run both layers with `poetry run bats tests/e2e` and
`poetry run pytest tests/`. Bats, curl, and tar must be installed separately.

## Techniques used

* **Use-case and scenario testing:** derive a success and relevant failure
  paths for each operation. In particular, publish again to the same path to
  check replacement, and delete an existing path and then a missing one.
* **Equivalence partitioning:** select representatives of supported archive
  types, valid and invalid credentials, permitted and forbidden URLs, and
  existing and missing targets. `.tgz` is an alternative extension for the
  tar.gz format and is tested separately in pytest.
* **Boundary analysis:** distinguish root from non-root paths, safe from unsafe
  archive entries, and empty from non-empty parent directories. The table
  below identifies the layer exercising each boundary.
* **Decision tables and combinatorial selection:** exercise meaningful
  combinations of operation, credentials, URL policy, archive type and
  target state, rather than assuming that checking each input independently
  verifies all interactions. The selected combinations are listed below.
* **State-transition and negative testing:** check filesystem state after
  create, replace, delete and rejected requests, as well as status codes and
  selected response fields. Unsafe ZIP entries are a representative adversarial
  input over HTTP.

## Use-case and boundary traceability

Test names below refer to Bats test titles or pytest test names. A pytest class
name denotes the relevant tests in that class, not an end-to-end claim.

| Use case or boundary | Representative input and expected result | Bats coverage | Additional pytest coverage |
| --- | --- | --- | --- |
| Health | GET `/health`, no credentials, token configured: 200 and service/status/version | `health is accessible without authentication` | `TestHealthEndpoint`, `test_health_endpoint_not_protected` |
| Publish | PUT a valid tar.gz, ZIP or 7z at an allowed nested path: 200, extracted contents | `uploads supported archives and replaces existing content` | `TestPutArchiveEndpoints` simple and nested tests; `test_put_various_endpoints_with_archives` |
| Alternative extension | Valid `.tgz`: 200, reported as tar.gz | Not covered | `test_put_tgz_extension` |
| Replace | PUT at an existing directory: new content exists and stale content is removed | `uploads supported archives and replaces existing content` (tar.gz) | `test_put_replaces_existing_content` |
| Invalid upload | Unsupported extension: 400; absent multipart file: 422 | `write requests require a valid token and allowed URL` (unsupported extension) | `test_put_invalid_file_type`, `test_put_no_file_provided` |
| Unsafe archive paths | Absolute or traversal entry: 400 | `rejects archive entries that escape the deployment directory` (ZIP traversal) | `test_put_unsafe_paths_rejected_tarball` (absolute), `test_put_unsafe_paths_rejected_zip` and `test_put_unsafe_paths_rejected_7z` (traversal) |
| Delete existing / missing | Delete a nested directory: 200 and removed; repeat: 404 | `delete removes the deployment and empty parents` | `test_delete_existing_directory`, `test_delete_single_file`, `test_delete_missing_path_returns_404` |
| Delete cleanup boundary | Remove empty parents without removing the base; stop when a parent contains a sibling | `delete removes the deployment and empty parents` (empty parents and base) | `test_delete_removes_empty_parent_directories`, `test_delete_stops_at_non_empty_parent`, `test_delete_protects_base_directory` |
| Root boundary | PUT `/` is allowed without a URL restriction; DELETE `/` is rejected with 400 | Not covered | `test_put_various_endpoints_with_archives`, `test_delete_root_path_rejected` |
| Credentials | Configured token: missing or invalid yields 401; valid bearer or X-API-Token allows writes; no configured token allows PUT | `write requests require a valid token and allowed URL`, `uploads supported archives and replaces existing content`, `delete removes the deployment and empty parents` | `TestApiTokenSecurity`, `test_delete_requires_token_when_configured`, `test_delete_with_valid_token` |
| URL policy | With a regex, matching write is allowed and nonmatching write is rejected with 403 | Successful PUT/DELETE under `/deployments/`; rejected DELETE in `write requests require a valid token and allowed URL` | `TestUrlRegexRestrictions` (allowed PUT, rejected PUT and DELETE) |
| Configuration | Missing required base-directory variable fails import; configured value is loaded | Setup uses a valid base directory | `TestConfiguration` |
| Other HTTP routes | Undefined methods fail; API schema and docs are available | Not covered | `TestOtherHttpMethods`, `TestApiMetadata` |

## Selected combinations

The Bats server always has a token, the regex `^/deployments/`, and the default
temporary-directory setting. Each row represents requests actually made by
the suite; a dash means the factor does not apply. An allowed path is under
`/deployments/`.

| Operation | Credentials | URL | Archive / target state | Expected |
| --- | --- | --- | --- | --- |
| GET health | None | `/health` | — | 200 |
| PUT | Valid bearer | Allowed | Each of tar.gz, ZIP and 7z; new target | 200, matching format and contents |
| PUT | Valid X-API-Token | Allowed | tar.gz; existing directory | 200, old contents replaced |
| PUT | None | Allowed | Unsupported extension | 401 |
| PUT | Valid X-API-Token | Allowed | Unsupported extension | 400, no target created |
| PUT | Valid X-API-Token | Allowed | ZIP traversal entry | 400, no escaped file |
| DELETE | Valid X-API-Token | Allowed | Existing nested directory, then missing target | 200, then 404 |
| DELETE | Invalid X-API-Token | Allowed | Missing target | 401 |
| DELETE | Valid X-API-Token | Forbidden | Missing target | 403 |

These choices exercise each archive format through the network, both valid
header mechanisms, rejected credentials and URL policy, and target-state
transitions. Authentication and URL checks are combined with representative
formats rather than every format: for example, ZIP with X-API-Token and 7z
replacement are not Bats cases. The unauthenticated invalid-extension case
checks that authentication rejects the request before an upload can succeed;
it does not establish which response would take precedence for every invalid
input combination.

The pytest parameterization `test_put_various_endpoints_with_archives` covers
the full **3 formats × 8 selected paths = 24 combinations**, including root,
nested, numeric, hyphenated and underscored paths, with no configured token or
URL regex. `TestApiTokenSecurity` separately checks both header mechanisms,
invalid and missing tokens, and bearer precedence when both headers are
present. These selections are not a full Cartesian product or a guaranteed
pairwise covering array across all factors.

## Known gaps and limits

The tables cover the principal use cases, but do **not** establish exhaustive
coverage of every boundary or combination. In particular:

* Bats does not run with authentication or URL restrictions disabled, test
  `.tgz`, missing multipart data, root DELETE, file DELETE, or a non-empty
  parent; some of these are covered only by pytest as listed above.
* Only ZIP traversal is tested over HTTP. Absolute paths, traversal in every
  format, symlinks, special files, and DELETE containment through traversal or
  symlinks are not exhaustively covered at either layer.
* Separate/missing/unwritable temporary directories, missing or unwritable
  base directories, invalid regex startup, and creation permission failures
  are not covered by the current cases. The missing base-directory
  *configuration variable* is a different tested case.
* Corrupt or empty archives, duplicate entries, case variants, size limits,
  concurrency, and operational failures are not systematically tested.
* Format × authentication × URL policy × target state × directory
  configuration is not exhaustively combined. Further cases should be chosen
  according to risk, especially when those interactions change.
