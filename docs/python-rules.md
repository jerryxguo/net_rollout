# Python code rules

Rules for `net_rollout` and `net_lab`. They are the same rules as in `net_ingest`, and
the examples come from changes made in this codebase.

## 1. Readable beats clever

- **Write the obvious version.** If code needs a walkthrough before someone can change
  it, simplify it, even if that makes it a few lines longer.
- **No decorator factories, closures over closures, or functions that build functions**
  when a plain function or a loop does the job. A method should be defined where it is
  read: `Rollout.read_config` is a normal method with its retry loop inside it, not a
  `with_retry(attempt, on_retry=...)` helper fed two closures.
- **Prefer an explicit loop to a helper that hides it**, when the loop is used in one
  place. Extract a helper only when two or more callers really share it.
- **One function, one job.** Split a function that switches over several cases with a
  different body each.
- **Separate concerns; don't multiplex them with a flag.** When a boolean makes one
  function serve two concerns (do the whole job, or stop halfway, or do something else),
  write one function per concern and share the common steps through small helpers:
  `apply` with `Options.dry_run` became `Rollout.plan` and `Rollout.apply`, which both
  start with `_start_run`; the preflight stage no longer takes a flag to skip its
  read-only scan. A parameter that only changes one detail of the same job is fine.
- **No copy-paste twins.** Two functions that walk the same structure differently become
  one function with a parameter. Shared logic lives once: both stores compute
  percentiles with `duration_percentiles`.
- **Long functions read as numbered steps.** When a function has to do several things in
  order, mark them with short comments (`# 1. Read-only phase.`).

## 2. Names

- **Say what it is, in full words.** No abbreviations in package, module, function,
  variable or service names: `net_lab`, not `netlab`; `device`, not `dev`;
  `connection`, not `conn`; `started_at`, not `t0`.
- **snake_case with underscores between words** for packages and modules:
  `net_rollout`, `net_lab`, `config_diff.py`.
- **Name modules after what they do or what they talk to**, not after a pattern:
  `device_ssh.py` (not `drivers.py`), `mongodb.py` (not `store.py`), `rollout.py`
  (not `engine.py`), `source_of_truth.py` and `state_machine.py` (not one `models.py`),
  `backoff.py` (not `retry.py`). Test files follow the module: `test_mongodb.py`,
  `test_config_diff.py`.
- **Name exception variables after the error**: `except NetworkError as network_error`,
  `except ValueError as prefix_error`. Never `e` or `err` in new code.
- **Loop variables name the item**: `for device_run in device_runs`,
  `for prefix in policy.prefixes`.
- **Mapping names say both sides**: `devices_by_name`, `state_counts`.
- **Environment variables use the package name in upper case as the prefix**:
  `NET_ROLLOUT_MONGO_URL`, `NET_LAB_PASSWORD`.
- **Infrastructure names say the role** and do not clash with code names: the compose
  service that runs one-off commands is `tools` (not `runner`); the Makefile variable is
  `NET_ROLLOUT_CMD` (not `RUN`, which is also a Dockerfile keyword).
- **Loggers**: `logging.getLogger(__name__)` in modules; the package name in entry points.

## 3. Formatting, linting and types

The tools are **isort, Black, flake8 and mypy**. Do not add Ruff or another formatter.

| Tool | Settings | Where |
|---|---|---|
| Black | line length 100, target py312 | `pyproject.toml` |
| isort | `profile = "black"`, line length 100 | `pyproject.toml` |
| flake8 | max line 100, plus bugbear, bandit, simplify | `.flake8` |
| mypy | checks `src/`, every function typed | `pyproject.toml` |

- `make format` before committing; `make lint` must pass. CI runs the same checks.
- **Fix the finding; don't silence it.** A `# noqa`, `# type: ignore[...]` or
  per-file ignore needs a specific code and a comment saying why it is safe
  (see the `--host` default in `src/net_lab/server.py: S104`).
- **Type hints on every function signature** in `src/`. Handle `Optional` honestly
  (`if policy is None: raise ValueError(...)`) rather than ignoring the error.
- **Make component relationships explicit where they are declared.** If one component
  consumes, implements, wraps, or is composed with another, explain that relationship at
  the relevant interface or class so readers do not have to trace other files to infer
  it. Use explicit inheritance for protocol implementations when appropriate; mypy can
  then check required methods and signatures. Inheritance does not provide runtime
  signature validation.
- Use `contextlib.suppress(...)` instead of `try: ... except X: pass`.
- No unused imports, variables or files. When code stops using something, delete it in
  the same change.

## 4. Dependencies and features

- **Keep the dependency list short.** Add a package only for something the code needs
  now. Don't switch frameworks for taste: `net_lab` stays on asyncssh because its faults
  need a real SSH session that can drop halfway (`connection.abort()`), and it must keep
  modelling partial IOS changes and Junos candidate commits.
- **Don't build for a maybe.** Add observability or general features only with a
  concrete consumer.
- **Use public library APIs.** No private attributes when a public equivalent exists.

## 5. Renames and removals are complete

A rename or removal is not done until **nothing refers to the old thing**. Check all of:

- code and imports (`src/`, `tests/`, `scripts/`)
- `pyproject.toml`: project name, `[project.scripts]`, wheel `packages`,
  isort `known_first_party`, dependencies; then `uv lock` and `uv sync`
- `.flake8` per-file ignores
- `Makefile`, `Dockerfile`, `docker-compose.yml` (service names, hostnames, ports,
  env vars, commands), `.github/workflows/ci.yml`
- environment variable names and defaults (`cli.py`, `net_lab/server.py`), database names
- `README.md`, `docs/`, comments and docstrings, ASCII diagrams (keep box borders aligned)
- running things: old containers, images, venvs with the old path

Finish with a search for the old name, case-insensitive, that returns nothing:

```bash
grep -rIni "old_name" --exclude-dir=.venv --exclude-dir=.mypy_cache --exclude=uv.lock .
```

## 6. Comments and docstrings

- Public functions and classes get a one-line docstring saying what they do.
- Comments explain **why**, not what: `# Jitter, so 500 devices do not retry in step`,
  not `# add jitter`.
- Keep docstrings true after a change.

## 7. Tests

- Behavior changes come with test changes in the same commit. Refactors keep the tests
  passing unchanged, except for renamed imports.
- Inject time and sleep (`sleep=`) so tests never wait in real time.
- `make test` needs no Docker. MongoDB tests are marked `mongo` and skip without
  `NET_ROLLOUT_TEST_MONGO_URL`.

## Before you finish a change

```bash
make format
make lint      # isort, Black, flake8, mypy: all clean
make test
```

Then, for a rename or removal, the search in rule 5 returns nothing.
