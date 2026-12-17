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

- **Connections**: add, edit, import, and test connections. Drag a card by its title bar (or use the arrows)
  to reorder; cards sit two to a row so a Source and its usual Target can sit side by side. Each has a role (dev, test, prod, other) and an
  *Allow deploy* switch, off by default. Only connections with it on can be deployed to (a card shows "deploy allowed"); a prod Target also asks you to type the package name.
- **Compare**: pick the Source and Target connection and database; the object names are read straight away (and again whenever you change a connection or database; the round button re-reads them by hand). Ticks, rows and the status line stay when you move to another tab and back. The left side is the Source
  object tree. Pick an object (or paste a list) and the results table fills with it and its dependencies.
  Click *Compare* to read the Target and set each row to New, Same, Differs or Blocker (for example, a cube whose dimensions differ), with +/- counts,
  findings, and Last Updated on both sides where TM1 keeps it. Click *diff* on a row to open a side-by-side
  diff. Tick rows and click *Add ticked to package*. The switches are *Control objects*,
  *Include dependencies*, and *Resolve config cells* (reads `CellGetS` config cells on the Source when a TI
  process takes a cube name from one).
- **Deploy** (was Packages): a list of saved packages. Open one to see it by dependency or by type, re-compare against a
  Target, check Source drift, refresh items from the Source, remove items, add notes, see the history, and
  export to Excel.
- **Settings**: exclude patterns (default `Z-*`, `zz*`, `}tp_*`, `}TI_*`, `*.bak`, `zTest*`), cache age, the
  member limit (default 100: larger hierarchies and static subsets are counted, not compared element by
  element, and show as Skipped), the known v11-to-v12 issues list, the execution log (view the last 500 lines,
  filter, download), and clearing the cache per database.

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
- **Control objects** (with *Control objects* on): a cube brings its }CellSecurity_, }PickList_, }CubeDrill_ and
  }SecurityOverlayGlobal_ cubes with their rules, and the }Drill_ processes named in the }CubeDrill_ rules or cells;
  a dimension brings }ElementAttributes_, }ElementSecurity_ and }PickList_}ElementAttributes_.
- **Deploy action** column: what the migration phase will do with each row (Add, Overwrite, Replace when a view
  changes between Native and MDX or a subset between static and dynamic, Add members, Skip, or Blocked for an
  existing cube whose structure changed).
- **Deploy** (Deploy tab): *Dry run* reads the Target fresh, compares every item again and lists every call
  (nothing is written). *Deploy to Target* shows the same list and asks for confirmation, then writes in this
  order: dimensions (new dimension, hierarchies, Source-only members, parent links, then attribute definitions,
  then attribute values, leaving out attributes that rules on `}ElementAttributes_<dim>` calculate, on the Target
  or in the package, since TM1 refuses those cells; a dimension over the member limit is read in full from Source for the plan), subsets, new cubes, views (each title keeps its selected element, read from the Source; a copy without one takes the Source view's, else the first element of the title subset), processes (then a compile check), rules, chores (inactive).
  Members, parent links and attributes go in batches of up to 5,000 per call (attribute values 2,000 per call); if TM1 refuses a batch, its entries are sent one at a time (attribute values: the batch is halved until the refused cells are found and named; the rest are written). Members are never deleted, existing cubes are never recreated, SaveDataAll is never called, and a failed call
  skips the later calls that need it. Switches: *Insert new members* and *Copy attribute values* (both on).
  Each run (dry or real) is saved under `data/deploys/<package>/<time>/`: `plan.json`, `deploy-log-<UTC time>Z.xlsx`, for example `deploy-log-20261216T123624Z.xlsx` (or `dry-run-log-...`; the result window and its Download button appear as soon as the calls finish, before the comparison afterwards; download it from the result window, or later from *Deploy logs* on the Deploy tab)
  (an audit trail that opens on the Calls sheet: a Run sheet with run id, who ran it (Windows and TM1 user), Source, Target and UTC start and finish; Items with UTC time, object type, action, result, reason and findings; Calls with UTC time, HTTP method, endpoint, HTTP status, result, duration and message) and `backup/` (the Target's copy of every item before
  it changed). Afterwards the package is compared again. Not yet: cube data copy, rollback from the backup,
  and views that pick members by hand (unnamed static selections) are skipped with a reason.
- **Known v11-to-v12 issues** (Settings, used when the Target is v12): one line per issue,
  `type | name | action | note`, for TI functions (for example ExecuteCommand, SaveDataAll, CubeUnload), cubes
  (for example }CubeProperties, }Stats*) and dimensions. A cube or dimension hitting a *block* issue gets the
  Deploy action "⚠ Not on v12", cannot be ticked, and is left out of packages; *warn* only adds a finding.
  Processes using unsupported TI functions still migrate: each function gets its own warning with the section
  and line numbers, and the Excel export has a Findings sheet (one row per finding, filterable by
  "v11 to v12"). Defaults come
  from linti rule C510 (IBM's PA 3.1 deprecated-features list) and v12 migration notes.
- **Dimensions never delete elements.** Elements that exist only on the Target are reported as "kept".
  This applies to every dimension, including attribute dimensions.
- **Refresh comparison** (Deploy tab) reads every item again from the Source, at the current member limit, and
  replaces the package copy where it changed (Drift column: "updated from Source"), then compares with the Target
  read fresh. After a deploy the same runs without a new Source sign-in.
- **Execution log** (`data/logs/execution.log`, 5 files of 5 MB): UTC time, level and source of every sign-in,
  object read, compare, plan item, deploy call (status, duration) and REST call (method, path, HTTP status, time,
  bytes; the start of TM1's error text on a 4xx/5xx). No bodies, passwords, keys or tokens. Errors with
  tracebacks also go to `data/tm1-migration-manager.log`.
- **Packages** (`data/packages/<id>/`): `package.json` plus a frozen copy of every object under `objects/`,
  saved each time items are added. A package diff is the frozen copy against the live Target.

## Status

- 102 automated tests pass. They run against fake v11/v12 TM1 servers, not live ones. The suite includes 46
  TI snippets and one test that drives every page.
- Compare has been used live; **deploy has only been tested against the fake server**. Try it first on a scratch database (the v12 test database) with a small package and a dry run.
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
