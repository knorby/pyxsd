# Agent guidance for pyxsd

## Python API documentation

- Write public docstrings in Sphinx-compatible reStructuredText. Record
  behavior, limits, and errors that signatures do not convey.
- Add new exports to `__all__` where the module uses it. AutoAPI picks up
  public members of covered modules; add new supported import paths to
  `PUBLIC_API_MODULES` in `docs/conf.py`.
- Check reference changes with
  `uv run sphinx-build -E -n -W -b html docs docs/_build/html`.

## Prefer schema-backed XML representations

- Always steer new interchange, intermediate, and persisted-document designs
  toward XML representations backed by a supported schema (normally XSD or
  RELAX NG) when the upstream format provides one. Apply this preference in
  design, implementation, review, and examples rather than choosing JSON or
  ad hoc maps merely because they are easier or already implemented.
- Identify and pin the upstream grammar, validate at format boundaries, and
  preserve schema/API versions and provenance. Do not weaken this into an
  untyped XML container: the supported schema is part of the format contract.
- Existing JSON and remote-wire contracts remain where compatibility requires
  them. Any other exception needs a documented reason. When changing a
  published record's representation, introduce a new versioned ID instead of
  redefining the old record in place.
- For Pandoc AST specifically, new routes use Pandoc's `xml` reader/writer and
  a pinned upstream `pandoc-xml.rnc`, not the JSON AST.

## Example outputs carry no library markers

- Rendered artifacts (SVG, HTML, PDF, PNG, WAV, console output) must not
  contain pyxsd branding, "rendered by" comments, generator notices, or any
  other library marker — not in comments, visible text, or document/PDF
  metadata. The output belongs to the user's document.
- Docs and examples describe what a workflow does, never what technology it
  "replaces": no "XSLT replacement" / browser-XSLT framing anywhere.

## Examples organize by data source

- Each data-source family owns its source fetching, schema baseline,
  documentation, and multiple example uses.
- Servers, plots, renderers, and other uses live inside that family; do not
  create cross-family showcase applications or registries.
- Self-contained duplication between families is preferred over a shared
  example umbrella.

## Documentation leads with capabilities

- Introduce features by what they enable and what distinguishes them. Keep
  support boundaries, evidence limits, and non-goals in the relevant reference
  or matrix instead of repeating them across overview, guide, CLI, MCP, and
  changelog summaries.
- For XSLT, lead with Python-native schema-aware processing and integration
  with XSD and Python bindings. Do not make experimental or non-streaming
  status the headline or opening description.

## Documentation matches the project, not the work stream

- A docs page named for a capability (rendering, data workflows, batch)
  covers every example with that capability, not just the ones the current
  change adds. Survey `examples/` and the existing docs before writing or
  renaming; a broader name on a narrower page is a scoping bug.
- Docs state what exists and give commands that run. Link a family README
  instead of restating it; a docs page earns its place with what only it can
  add — cross-family patterns, the boundary with the library, navigation.
- If a proposed page or section would only echo one change's output or say
  what its README already says, it is slop: extend the existing page or the
  README instead of writing it.

## Catalog, routes, providers, and provisioning

- Core owns the reusable catalog and execution machinery: record grammars and
  base models, source discovery, resources/locks/bundles, schema acquisition,
  the typed route graph, provider contracts and probes, requirement/setup
  records, preflight, remediation, budgets, artifacts, and generic Python,
  CLI, and MCP surfaces. `pyxsd-catalog` contributes records, assets, and thin
  adapters; it must not grow a second catalog, routing, or preflight framework.
- Graph nodes are format/representation contracts and edges are atomic
  transforms. There is **no privileged conversion hub**: Pandoc may be a
  significant installed target, but XHTML, Pandoc AST, and other common formats
  are ordinary graph nodes. New input edges must fan out to every compatible
  reachable target without N-by-M workflow records.
- Route enumeration returns every candidate that satisfies the request and
  constraints, including direct and indirect paths to the same target. Ranking
  orders candidates; it does not discard a direct route in favor of an indirect
  one or vice versa. Do not author full end-to-end transform chains or retain
  `ImplementationRecord.steps`; formulas describe goals and constraints and the
  planner discovers chains.
- `guarantees` are existential: each fact must be established by at least one
  edge of the route. `preserves` are universal: each property must be declared
  by every edge. One shared evaluator serves planning, preflight, and locking
  and names the exact transform that misses a property.
- Structural eligibility is not local readiness. `Pipeline.routes` returns
  `RouteCandidate` values whose `eligibility` is `"eligible"` or `"ineligible"`:
  a route whose declared structure cannot satisfy the formula in any
  environment is `ineligible` and names why in `structural_remediation`,
  whatever the local setup, while an eligible route's `status` is `available`
  or `blocked` by local readiness alone. `FormulaPreflight.describe` returns
  `SetupRoute` values, which have no `eligibility` field: `SetupRoute.state` is
  `declared` for a structurally eligible route and `ineligible` for a structural
  deficit, and `check` reports `available` or `blocked` for an eligible route.
  Never hide a locally blocked candidate or turn a formula-ineligible one into
  an exception.
- Content resources are declared by the records that use them — transform and
  formula `resources`, schema `closure`, selected bundle members — and never as
  requirement records. Requirement kinds are runtime prerequisites only
  (`bundle`, `extra`, `distribution`, `runner`, `executable`, `native-library`,
  `service`). Preflight reports the relevant closure as `SetupReport.resources`
  and each route's exact `resource_ids`; `describe` reads no resource, and
  `check` verifies each resource once through the offline store.
- Formula enumeration is complete. `FormulaPreflight.describe` and release
  selection plan with `max_routes=None`; interactive surfaces keep the default
  cap of 32 and must disclose `omitted_available` and `omitted_blocked`.
  Search-budget exhaustion means an exhausted expansion budget: only
  `max_expansions` raises `RoutePlanningError` (`route-search-limit`) rather
  than returning a partial success. The `max_steps` and `max_cost` budgets prune
  nonterminal prefixes and report a completed over-budget route as `ineligible`.
  A consumer such as release selection filters `route.state == "ineligible"` out
  of `SetupReport.routes` only after core returned every candidate and lets
  malformed-record, integrity, and lock errors propagate.
- Core distributes the core-owned `catalog:pyxsd/provider/xslt@1` through its
  own installed source. Built-in XSLT trust binds only the exact core provider
  ID with the `pyxsd` distribution, entry point, and installed provenance; a
  manifest that copies the entry-point string from another distribution gains
  no trust, while application-local explicit registration stays available.
- Providers, modules, executables, native libraries, Python extras, runners,
  services, and credentials are installed and configured explicitly by the
  operator. `pyxsd` is not a package manager and never runs Homebrew, apt,
  `uv pip`, `uvx --with`, or another provisioning command as a side effect of
  discovery, inspection, route planning, preflight, or document execution.
- Requirement setup text and channel commands are **display-only guidance** for
  operators and agents, projected through the existing setup/remediation
  models and `catalog info`/`catalog check` surfaces. They are never evaluated
  as manifest code. System executable guidance (for example Pandoc) and Python
  environment guidance (extras, launch interpreters, prepared runners) are
  different requirement layers; neither is installed by `catalog install`,
  which handles content resources only.
- Missing or unconfigured providers block only the routes that need them and
  return actionable setup notes and observed evidence. Other routes remain
  visible and usable. No silent provider fallback, installation, global
  registration, or network acquisition is allowed.
- Keep core independent of `pyxsd-catalog` and concrete provider tools. Test
  these behaviors with synthetic formats, routes, requirements, and providers
  in core; real provider and vocabulary records belong in their contributing
  distributions.
- The public contracts above live in `docs/catalog.md` (records, resources,
  preflight, locks) and `docs/pipelines.md` (routes, eligibility, omissions,
  and execution); a contributing catalog documents its copyable walkthroughs
  in its own `CONTRIBUTING.md` and keeps a generated route matrix current with
  a `--check` that reads installed public declarations only.

## pyxsd and pyxsd-catalog version separately

- `pyxsd` and `pyxsd-catalog` are versioned and released separately. A
  change to one cannot simply be made in the other: coordinated changes need
  explicit version constraints, candidate-wheel verification, and merge and
  release ordering.
- Treat a sibling `pyxsd-catalog` checkout as read-only during core work
  unless the user explicitly authorizes specific catalog work in the current
  request. A plan, spec, or handoff listing a `pyxsd-catalog` task is not
  authorization to modify that repository.
- Without that explicit authorization, do not edit or create files, switch
  branches, commit, push, or open, modify, or close PRs in `pyxsd-catalog` as
  part of core work. Describe the needed catalog change and its compatibility
  dependency, and leave the catalog repository and any concurrent work in it
  untouched.

## Test in development stages

- While editing, run the narrowest relevant file or node, for example
  `uv run pytest tests/test_schema_api.py -q` or
  `uv run pytest tests/test_schema_api.py::test_name -q`.
- Before committing, run only the affected functional suites and relevant
  lint/type checks:
  `uv run python scripts/test_suite.py SUITE... -- -n auto --dist loadfile`.
  Use `core` for general XSD work, `xslt-engine` for language/compiler/runtime
  work, `xslt-operations` for scheduler/recovery/limit/CI harness work, and the
  matching `xpath`, `relaxng`, `schemaless`, `integrations`, `examples`, or
  `conformance` suite for those areas. Repeat a suite only when its inputs
  change; do not run the monolithic gate after every edit.
- Before opening a PR, run the complete base gate once:
  `uv run python scripts/test_suite.py all -- -n auto --dist loadfile --cov --cov-branch --cov-report=term-missing`,
  then inspect `uv run coverage report --show-missing` against the changed
  lines. Run the dedicated XSTS, oracle, MCP, adapter, or documentation checks
  when the change touches their areas.
- CI runs every functional suite on Python 3.11–3.15 on every PR, regardless
  of changed paths. A partial local suite never establishes the repository-wide
  coverage floor.

## Every change needs 100% patch coverage

- Every change or patch must have **100% statement and branch coverage on its
  added and changed lines**, verified before opening the PR and again on the
  PR. The overall branch-coverage floor (`fail_under = 99` in `pyproject.toml`)
  is only a repository-wide minimum: Codecov evaluates *patch* coverage on
  the PR diff, and every uncovered added line or untaken new branch arm is a
  defect, even when the overall floor passes.
- Before opening the PR, measure the diff, not just the suite. A new condition
  needs a test for each arm — a happy-path test usually executes only one.
  After opening the PR, check the Codecov patch result and resolve every
  reported miss before marking it ready.
- Cover defensive branches too: collision loops, fallback keys, error
  paths, and version-gated code each need a case that actually reaches
  them. Verify by mutation when in doubt: revert the change and confirm the
  new test fails.
- Tests must assert behavior, not merely execute a line. If a line is
  unreachable, delete it instead of contriving a test to touch it.
- New tests run in CI on every supported version (currently 3.11–3.15). A
  test that passes only on the newest interpreter or only on macOS is a CI
  failure. Do not pin interpreter recursion accounting or other
  interpreter-version-specific depths. Document recursion depth as
  version-dependent.

## XSTS conformance

- Increasing the XSTS pass rate is a general project goal. Every durable
  improvement counts, whether intentional or incidental. When a change
  reproducibly flips a case to `pass`, update only that case's baseline
  entry in the same commit and keep every previously passing case passing.
  Follow the baseline contract in `tests/test_xsts_suite.py`; use repeated
  runs to distinguish durable improvements from machine-speed flakiness.
- Keep improvements cheap to land. After reviewing and updating the affected
  baseline entries, run `uv run python tests/report_xsts_docs.py` and commit
  the regenerated fragments with the fix. A case moving from `fail` to `pass`
  must require no disposition cleanup or edits to current-count assertions.
  Dispositions apply only to current failures; resolved cases leave the active
  report automatically. Pin reporting behavior with synthetic fixtures and
  structural invariants, not the current failure totals.

## Do not depend on the developer machine's locale or filesystem

Some jobs run under `LC_ALL=C` with `PYTHONUTF8=0`. On Linux the filesystem
encoding is then ASCII even when `PYTHONIOENCODING` keeps standard streams
UTF-8, so keep non-ASCII text in file *contents*, never in test file
*paths*. macOS uses UTF-8 for the filesystem regardless of locale, so such
a test passes locally and fails in CI.

## Concurrency

One `Schema` must not be parsed concurrently or reentrantly; concurrent
compiles and parses on separate `Schema` objects are supported. Threaded
tests must use a barrier and abort it on a worker exception (see
`tests/test_threading.py`) so a regression fails fast instead of hanging.
