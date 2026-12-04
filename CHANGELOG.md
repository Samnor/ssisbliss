# Changelog

## Unreleased

- `ssisbliss migrate-dbt` translates facts loaded as Wide World Importers loads them. An `UPDATE` that sets
  dimension keys in a staging table before the load, in the same procedure, becomes a CTE the model reads.
  `DELETE ... WHERE k IN (SELECT k FROM staging)` before an `INSERT` becomes an incremental model with
  `delete+insert` on `k`, with no `unique` test on `k`. A `TRUNCATE` before the load makes a table model. In an
  incremental model, an IDENTITY or sequence key continues after the highest number already in the table.
  `unique_key` is given in brackets, which dbt-sqlserver needs for names with spaces. A MERGE's values get their
  variables put in, and a model that still holds a T-SQL variable is a draft.
- `ssisbliss migrate-dbt` translates an SCD type 2 whose new rows bring their own validity (the `UPDATE` closes
  current rows with `s.[Valid From]`) as an incremental model that closes and adds rows as the procedure did. A
  dbt snapshot is no longer used for it, and `migrate-layers` plans it that way. A `WHILE` loop that steps a counter
  becomes the counter's values as rows. An inline table-valued function becomes its SELECT. A procedure's
  parameters get what the `EXEC` passes. A variable read from a control table becomes a dbt var, and a string
  variable keeps its declared type, so `'9999-12-31 23:59:59.9999999'` still equals a `datetime2(6)` end date.
- `ssisbliss migrate-dbt` reads column and table names with spaces (`[City Key]`, `[Payment Method]`) and keys
  numbered by a sequence. Model and source names lose their spaces (`payment_method`). `geography` and `geometry`
  columns become `varbinary(max)`. `DATENAME` is kept as written: it was rewritten to `FORMAT` patterns that give
  other values. A model that reads a table its package updates in place before the load is a draft with a TODO.
- `ssisbliss migrate-layers` maps by schema when a database's schemas do different work (staging, control and the
  dimensional model in one database). Each schema gets its own role as `database.schema`, and `--map` and
  `[migration]` accept `database.schema` keys. Control tables in a schema with data go to `meta`. Staging that is
  updated in place from a higher layer is reported as `updated_in_place` and does not lift the schema.
- `ssisbliss migrate-layers` recognises an SCD type 2 close that sets the end date from the source, and a table loaded
  only from control tables as a control table. A CTE, a DELETE's alias, and an alias that a CTE inside an UPDATE
  reuses are no longer taken for tables.
- `ssisbliss migrate-layers` follows a data flow source that runs a stored procedure (`EXEC p ?, ? WITH RESULT
  SETS (...)`) into the procedure's body, and counts what a cursor's SELECT reads as read. A temp table that shares a
  name with an alias (`#c` and `... AS c`) is no longer taken for the aliased table.
- `ssisbliss migrate-check` finds temporal tables (`SYSTEM_VERSIONING = ON`, `PERIOD FOR SYSTEM_TIME`) and
  `FOR SYSTEM_TIME` queries: a Fabric Warehouse has neither.
- `ssisbliss migrate-dbt` translates hand-written procedures: table and query hints are left out; a recursive
  CTE is unrolled to its `MAXRECURSION` depth; temp tables built with `CREATE`, `INSERT` and `UPDATE` become CTEs,
  as does an `UPDATE` after the load; a cursor with a running sum becomes `SUM() OVER`; `FOR XML PATH` lists
  become `STRING_AGG`; `PIVOT` becomes `CASE` with `GROUP BY`; and `sp_executesql` with constant SQL is read.
  Each model names the condition its rewrite depends on.
- `ssisbliss migrate-layers` reads statements inside `TRY/CATCH` and `WHILE`, and reads `PIVOT` as an aggregate.
- `ssisbliss migrate-answer` finds a batch id set from `SCOPE_IDENTITY()` as volatile, and does not mark
  variables set by a cursor's `FETCH` as volatile.
- `ssisbliss migrate-check`: finds the T-SQL a Fabric Warehouse would not run. It checks a dbt project (as dbt
  compiled it, or its models with jinja taken out), the old estate's `.sql` files, or the SQL in its packages
  (`--dir`). Each finding has a status: `unsupported`, `preview` or `review`. It also says what to write instead,
  and it names the Microsoft Learn page it comes from. The checks cover:
  - table and query hints
  - recursive and nested CTEs
  - `FOR XML`, cursors, sequences, `@@ROWCOUNT` and `SCOPE_IDENTITY`
  - queries that read system views and user tables together
  - computed columns
  - types a Warehouse does not store

  `migrate-dbt` runs the same check on every model it writes. A model with something a Warehouse does not run is
  a draft.
- `migrate-dbt` no longer rewrites `FORMAT` as `CONVERT`. Learn's `FORMAT` page lists Warehouse in Microsoft
  Fabric, so the rewrite rested on a wrong assumption. The mock estate gives the same rows either way.
- `ssisbliss migrate-answer`: writes an answer key from a test run of your own estate, for `migrate-verify`.
  Run the packages on a server with synthetic or masked data, then the command reads back every table of the
  estate's databases. It is read-only. It keeps the tables the packages write with their rows, and counts the
  source and archive tables. It finds the columns that change from run to run and leaves them out, giving the
  reason for each. It finds them in the loads (the clock, `NEWID()`, a variable the procedure sets from the clock,
  a parameter) and in the defaults on the server. It also names tables whose loads filter on the clock. In the
  lab it writes the same key, table for table, as the mock estate's own runner.
- `ssisbliss migrate-dbt`: writes a dbt project for dbt-fabric from an estate. Bronze and the archives become
  sources. Each silver and gold table gets a model or snapshot, with its load translated to T-SQL:
  - `INSERT ... SELECT`, with temp tables as CTEs
  - `MERGE`, as an incremental model
  - a hand-written SCD type 2, as a snapshot
  - data flows, with SSIS expressions as T-SQL

  Columns keep the old types, as Fabric has them, and a data flow's decimals are cut as SSIS cuts them. `FORMAT`
  and rows from system views are rewritten. Tests come from NOT NULL columns and keys. A model that could not be
  finished is a draft, with TODOs. On fabricsim, the mock estate's generated project gives the answer key's rows
  in all 30 tables.
- `lab/lab.py mock` keeps the packages as SSIS built and saved them (`lab/mock-packages/`). `migrate-dbt` gives the same project from them as from the mock's own files.
- `fabricsim/sim.py load --delta` lands bronze through real Delta tables (delta-rs), with the types a Copy activity writes, and reads them back as the SQL analytics endpoint types them.
- `migrate-layers` reads loads inside `IF ... BEGIN ... END` (a load that runs once, such as a date dimension).
  Before, they were left out of the map.

- `ssisbliss migrate-layers`: the first tool for migrating to Microsoft Fabric. It reads every SSIS project below
  `--dir` (or every deployed project with `--env`) and maps the estate's databases onto a medallion. Each database
  gets a role from what its packages do, not from its name: source, landing, copy, cleansing, dimensional, mart,
  export, control or archive. The role decides the layer (bronze, silver, gold, meta or serving) and the Fabric item
  (Lakehouse for bronze and silver; gold is a Warehouse when most of its loads are T-SQL). A database is never put
  below a layer it loads from. The checks name what the mapping leads to: tables that would get one name in one
  item, copy packages that are no longer needed, loads that skip a layer, go backwards or bypass the core
  warehouse, loads that read control tables, and Script or Execute Process tasks to rewrite. `--map DB=LAYER[/SCHEMA]`
  moves a database, `--tables` lists every table's Fabric name, `--format mermaid` draws the layers. See
  [docs/fabric-migration.md](docs/fabric-migration.md).
- `migrate-layers` plans for dbt Core by default. Bronze is a Lakehouse loaded by pipelines and read by dbt as
  sources. Silver and gold are built by dbt-fabric in Warehouses (`--dbt-adapter fabricspark`: Lakehouses;
  `--transform none`: no dbt). `--tables` gives each silver or gold table its model or snapshot: an SCD component
  becomes a snapshot, a MERGE or a watermark load an incremental model, an unchanged copy a view. New checks:
  `needs_landing` (a silver or gold load reads a source system, which must be landed in bronze first) and
  `dbt_name_collision` (model names are unique across a dbt project).
- An estate's own choices live in the `[migration]` section of `ssisbliss.toml`: item names, roles, layers and
  schemas, excluded databases, the dbt adapter, and the name patterns for archives and dimensions.
  `--format toml` writes the inferred mapping as that section, every role pinned with its evidence. Unknown keys
  and values are refused with what is accepted. [docs/fabric-adapt.md](docs/fabric-adapt.md) is the guide for an
  agent that clones the repository to tailor the migration to its own estate. A role decided only by a name is
  written commented out, so it stays `unsure` until someone confirms it. A database that no package loads, put in
  a layer (an archive into gold), gets the finding `one_time_load` and is read by dbt as a source.
- `migrate-layers --sql DIR` follows `EXEC` in Execute SQL tasks into the stored procedures of a database project
  (an SSDT project, or scripted databases), so loads written as procedures count. Execute SQL tasks in event
  handlers count too, a temp table carries its inputs to the statements that read it, a hand-written SCD type 2
  is recognized, and a watermark moved forward with `SELECT MAX(..)` is a log write. Copy collisions between two
  databases are one finding, not one per table, and copies that are dropped need no dbt model. A mock estate
  (`climb/mockestate.py`: 12 databases, 34 packages, a database project and seed data) checks all of it.
- `ssisbliss migrate-verify`: checks a migrated estate's Fabric tables against an answer key of what the old
  loads wrote, row by row and as data. Surrogate keys (IDENTITY columns in the database project) are compared
  through the rows they stand for. A `datetime2(7)` that kept six digits is `same_at_microseconds`. The Fabric
  items are checked for types, collations and default constraints that Fabric does not take. `fabricsim/` runs the
  Fabric items locally in a SQL Server container, with dbt-sqlserver standing in for dbt-fabric, and has the mock
  estate translated to dbt.
- `migrate-layers --env/--server --folder F` reads only the projects in that catalog folder. Before this, `--folder`
  was accepted and ignored.
- `ssisbliss deps PACKAGE`: how packages connect, from one. The packages it depends on and that depend on
  it (Execute Package calls, tables one writes and another reads in Execute SQL tasks and data flows),
  followed link by link through the project, from your files or the deployed project (`--env`). JSON with
  every link and why, a run `order` (or the `cycles`), and the graph as Mermaid or Graphviz (`--format`).
  SQL built at run time is marked, not guessed. Links are indexed by table: 2000 packages graph in well
  under a second. `lab verify` checks it on a project saved by the SSIS object model. See
  [docs/deps.md](docs/deps.md).
- Tables are matched with their database: the one the SQL names, else the one the connection manager points
  at (its connection string, an expression on it from parameter values, or the catalog's value, including a
  parameter bound to an SSIS environment). Every medallion layer's `dbo.Customer` is now its own table, in
  `deps` and in `activity`; a link through a database that cannot be worked out is marked unsure.
  `deps` reads several projects (`--dir` per folder, or `--also` / `--all-projects` with `--env`).
- `deps` is harder to misread, for people and for small models. Read from your files, a link through a
  database that comes from a parameter's design value (or a project connection manager) is unsure unless both
  packages take it from the same parameter of the same project: the catalog can set other values. The output
  starts with a one-line `summary` that keeps packages reached only through unsure links apart, and `next`
  gives the commands that settle it: the project folders next to the one read, and the deployed projects
  for each environment. A misspelled package gets the command with the right name, a name in several
  projects one command per project, and a folder without packages the folders that have them. The climb has
  a `deps` suite (three medallion layers whose files all say one development database).
- One package model (`ssisbliss/ssis/model.py`): a package is read once into its connection managers (each
  with the database it points at and where that comes from), its tasks in run order and its data flow
  components, and `outline`, `lint`, the design rules, the data flow column checks, `format` and `deps` all
  read it. Their output is unchanged, except that `outline` now shows each connection's `database`, for a
  file from the project's parameters and for a deployed package from the catalog and its environments.
  Tasks are put in run order in linear time: `lint` on a package with 2000 statements takes half the time.
- `executions`: a failing task says which `database` its connection pointed at in that run (a failing data
  flow component, its own connection's), worked out from the run's parameter values, overrides included.
- `pytest` is the quick loop, about 30 seconds: the model checker and the climb's scenarios are marked slow, and
  `pytest -m "slow or not slow"` runs everything, as CI does.
- `AGENTS.md` (and `CLAUDE.md`): a map of the code and how to make the usual changes. On small features, agents
  took 22% to 31% fewer steps with it.
- The package has no import cycles and no process-wide state: an `Invocation` travels with each command.
- `lint --rules` reads no packages: it used to lint everything below the current folder first, and exit 2 when
  those packages had errors.
- A mistyped command suggests the commands that start with it first (`deploy`: `deploy-packages`,
  `deploy-project`).
- A rollback plan says when it undoes only your own deploys; a build refused for its protection level
  points at `status`, so the developer also hears what the server holds.
- `formal/model_check.py`: bounded model checking of the core promises (no lost work, plan binding,
  refusals change nothing, deploys and rollbacks of your own work go through) on every action sequence of
  two developers and a Visual Studio colleague up to a depth, against the real commands; CI runs depth 4.
  See [docs/verification.md](docs/verification.md).
- A deploy after rolling back your own deploy is no longer refused as if someone else had deployed: the
  project version you restored yourself, from before your version, is what your rollback put back.
  Found by the model checker at depth 5; a rollback by someone else still blocks.

## 0.2.0 (2026-11-01)

Changes that scripts may notice: a usage error (unknown command or option, missing argument) now exits 5
with a JSON document, where it was argparse text with exit 2, the same code as a refused plan. Every JSON
document gains `ok` first, `error_kind` when it is false, and `next` when there is a next step; no existing
field changed or moved out.

- `lab verify` drives `ssisbliss mcp` as an MCP client against the real SQL Server: plan, an apply without
  the plan id (refused), the apply, status after it, a read-only chain.
- One output contract for every command, for agents and scripts ([docs/agents.md](docs/agents.md)): `ok`
  (true exactly when the exit code is 0), `error_kind` when it is false, and `next`: what to run next,
  ready to run with the same `--env` or `--server` (a plan's apply command, with its `plan_id` and
  `apply_when`). Usage errors are JSON too, exit 5, with the closest commands. Before, they were
  argparse text with exit 2, the same code as a refused plan.
- `ssisbliss guide` (the skill's rules and recipes) and `ssisbliss commands` (every command and option
  as JSON, and the exit codes), for agents that have no skill installed.
- `ssisbliss mcp` serves every command as an MCP tool over stdio, with schemas built from the commands'
  options and the same safety: nothing changes without `apply` and the plan's `plan_id`.
- The commands moved out of `cli.py` into `ssisbliss/ssis/commands/`; `ssisbliss.ssis.cli.run(argv)`
  returns a command's answer without printing it.
- `--folder` and `--project` may be left out, unlike Visual Studio's deploy wizard, which asks every
  time: the project is the `.dtproj`'s name, and the folder is where you last deployed or pulled that
  project on that server, else the environment's `folder` in `ssisbliss.toml`. The output says which
  ones were chosen and why (`target_from`). The server is still always named.
- `executions` explains errors SSIS logs without a cause (`explained`): the real error inside
  `0xC0202009`, VS_NEEDSNEWMETADATA, truncation, the 64-bit Excel driver, logins and permissions
  with the run's account, mapped drives, no environment in the job step, script tasks built for
  another SQL Server, deadlocks, timeouts and more, each with the usual fix.
- `lint --env` compares every data flow source and destination with the server's tables (SSB401-405):
  a dropped or retyped column, a column that truncates, a new required column in the destination.
- `jobs --check` finds job steps that will fail on their next run: a package renamed or removed by a
  deploy, a `/Par` override for a parameter that is gone, an environment reference the project does
  not have, a jump to a missing step.
- `health`: catalog retention and cleanup, SSISDB size and log, the default logging level, executions
  stuck as running after a restart; each warning with the T-SQL fix.
- `slow` names the tasks that made a run slower than usual: each task's time against its median over
  earlier successful runs, with row counts when the runs logged them. `history` marks a step that took
  much longer than in the other runs listed and points at `slow`.
- New lint rules for speed and for packages that work in Visual Studio but fail under SQL Agent:
  row-by-row components (SSB501), destinations without fast load (SSB502), lookups without a cache
  (SSB503), Sort (SSB504), Excel through Jet or ACE (SSB510; with `--env`, a provider the server does
  not have is SSB511), temp tables on a connection that does not keep its session (SSB520), a server
  name written in a package's connection string (SSB521).

## 0.1.0 (2026-10-30)

First release.

- `ssisbliss`: plan-then-apply SSIS catalog deploys of single packages, project subsets,
  parameters and connection managers that never overwrite other people's work; `status`,
  `pull`, `remove-packages`, `rollback` (refused when it would undo others' deploys),
  `deploy-packages --from-ref`; per-user records that follow the repository across branches
  and worktrees; prod rules (committed, pushed, confirmed).
- `ssisbliss build`: Visual Studio SSIS projects to `.ispac` without Visual Studio.
- `ssisbliss executions` / `outline`, `ssisbliss jobs` / `chain` / `history`: why a
  nightly load or package failed, read-only.
- `ssisbliss activity`: who else is working on a package or on one linked to it (git branches,
  the server's copy, runs by people, Execute Package calls and tables); deploy plans warn about it.
- `ssisbliss strays` and `remove-packages --strays`: find and safely remove deployed packages nobody has.
  The git scan behind them reads every package version through one `git cat-file --batch` process
  (about 4× faster with 40 colleague branches).
- Base records are read once per folder rather than once per package: `status` and deploy plans on a
  200-package project take well under a second (were 3.5 s and 7 s).
- `ssisbliss lint`, `format` and `sql-diff`: lint packages and their SQL (correctness and readability,
  optional server parsing, baselines, `--changed`); lay out SQL readably and safely; show SQL changes
  as a readable diff for pull requests.
- `ssisbliss install-skill`: the ssisbliss skill for Claude Code and Codex.
