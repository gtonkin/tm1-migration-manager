# TM1 Migration Manager

Compare TM1 objects between a Source and a Target Planning Analytics database, follow their
dependencies, and save what should move into a deployment package. Phase 1 is **read-only** on both
databases. Phase 2 (deploying a package through the REST API) is not built yet.

Built on the TM1 Health Check code: the same `connections.yaml` format, the same OS keychain entries
(service `paw-workbench`), OAuth with PKCE for PA on Cloud v11 and API keys for PAaaS v12.

## First run

Needs Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bat
cd "C:\Users\georg\Projects\Migration Manager"
uv venv --python 3.12
uv pip install -e ".[dev]"
start.bat            rem desktop window on port 8767
start.bat --browser  rem or a browser tab
```

Then, on **Connections**, click *Import from Health Check* to copy your connections. The keys already in
the keychain are reused, so you are not asked for them again. Pick one connection with *Use as Source* and
one with *Use as Target*.

Run the tests with `.venv\Scripts\python -m pytest -q`.

## Pages

- **Connections**: add, edit, import, and test connections. Each has a role (dev, test, prod, other) and an
  *Allow deploy (Phase 2)* switch, which is off by default and does nothing yet.
- **Compare**: pick the Source and Target connection and database, then Connect. The left side is the Source
  object tree. Pick an object (or paste a list) and the results table fills with it and its dependencies.
  Click *Compare* to read the Target and set each row to New, Same, Differs or Blocker (for example, a cube whose dimensions differ), with +/- counts,
  findings, and Last Updated on both sides where TM1 keeps it. Click *diff* on a row to open a side-by-side
  diff. Tick rows and click *Add ticked to package*. The switches are *Control objects*,
  *Include dependencies*, and *Resolve config cells* (reads `CellGetS` config cells on the Source when a TI
  process takes a cube name from one).
- **Packages**: a list of saved packages. Open one to see it by dependency or by type, re-compare against a
  Target, check Source drift, refresh items from the Source, remove items, add notes, see the history, and
  export to Excel.
- **Settings**: exclude patterns (default `Z-*`, `zz*`, `}tp_*`, `}TI_*`, `*.bak`, `zTest*`), cache age, the
  member limit (default 100: larger hierarchies and static subsets are counted, not compared element by
  element, and show as Skipped), and clearing the cache per database.

## How it works

- **Disk cache** (`data/cache/<connection>/<database>/`): Source objects are saved as JSON, with rules
  as `.rux` and TI as `.ti`, the way PA-Code keeps them. An object is read again when TM1's Last Updated
  timestamp changes, or, where TM1 has no timestamp, when it is older than the cache age. Compare always
  reads the Target fresh.
- **Dependencies**: a cube brings its dimensions, rules, views and their subsets, and the processes that
  read or write it. Rules bring the cubes they reference, but no further dependencies. Processes are read
  with a static analyser that follows variables (`sCube = 'Sales'`), parameter defaults, `Expand`,
  `SUBST` (including the `-Caller` pattern), `IF` branches, config-cell lookups and the data source.
  Each process link shows how sure it is: exact, default, lookup, pattern, or unresolved. Unresolved names
  can be mapped by hand.
- **Dimensions never delete elements.** Elements that exist only on the Target are reported as "kept".
  This applies to every dimension, including attribute dimensions.
- **Packages** (`data/packages/<id>/`): `package.json` plus a frozen copy of every object under `objects/`,
  saved each time items are added. A package diff is the frozen copy against the live Target.

## Status

- 65 automated tests pass. They run against fake v11/v12 TM1 servers, not live ones. The suite includes 46
  TI snippets and one test that drives every page.
- The app has **not been run against a live database yet**. The first live run is the next step.
- For Phase 2, the scratch Target is the Demo database on the v12 environment
  (eu-central-1, tenant Z8KJ1UQRMO6G).

## Layout

```
src/tm1_migration/
  core/       config, keychain secrets, OAuth, PAW session, app state
  tm1/        REST client, object references, readers
  inventory/  disk cache and per-database inventory
  deps/       TI analyser, rule references, dependency graph
  compare/    compare engine, diffs, compare workflow
  packages/   package store
  report/     Excel export
  ui/         NiceGUI pages
tests/        fake TM1 server and tests
```
