# Migrating to Microsoft Fabric: `ssisbliss migrate-layers`

Tailoring this to your own estate (as an agent or a person): [fabric-adapt.md](fabric-adapt.md).

The target is a medallion architecture in Fabric: bronze, silver and gold. SQL Server estates usually have more
layers than three: a landing database for API and file loads, a staging copy, a core warehouse, data marts, an
outbound database, control and audit databases, read-only archives. `migrate-layers` maps each of them onto the
medallion, says why, and lists what the mapping leads to. Read-only.

```bash
ssisbliss migrate-layers --dir path/to/ssis              # every project folder below it (your files)
ssisbliss migrate-layers --env prod                      # every project deployed to the catalog
ssisbliss migrate-layers --dir path/to/ssis --sql path/to/database-project   # follow EXEC into stored procedures
ssisbliss migrate-layers --dir path/to/ssis --tables     # also every table with the Fabric table it becomes
ssisbliss migrate-layers --dir path/to/ssis --map GOLD_ARCHIVE=gold/history --map BRONZE_API=bronze/api
ssisbliss migrate-layers --dir path/to/ssis --format mermaid   # the databases grouped by layer
```

Read from your files, a database that comes from a project parameter is its design value. The catalog may set
another value, so read the deployed projects (`--env`) when databases are bound to environments.

## Roles: from what the packages do

Every write in every package is classified by its shape:

| Shape | What it looks like |
|---|---|
| copy | columns straight from one table: `INSERT ... SELECT a, b FROM t`, or a data flow with only a source, a destination and type conversions |
| transform | joins, filters, expressions, lookups, derived columns, conditional splits, CTEs |
| aggregate | `GROUP BY`, aggregate functions, the Aggregate component |
| merge | `MERGE`, the Slowly Changing Dimension component |
| log | literals, dates, variables and `COUNT(*)`: log rows, row counts, watermarks (`UPDATE ... SET x = GETDATE()`, `SET x = (SELECT MAX(..) FROM t)`) |

A table written only with log rows is a control table, and so is one loaded only from control tables (a cutoff set
from the run log). Log writes do not link layers. A hand-written SCD type 2 counts as SCD: an `UPDATE` joined to the
source that closes the current row, and an `INSERT` into the same table. The UPDATE closes the row either by setting
literals, dates or variables, or by setting a column that its WHERE uses to find the current row
(`SET [Valid To] = s.[Valid From] WHERE [Valid To] = @EndOfTime`). Execute SQL tasks in event handlers (an OnError handler writing an error log) count too. A temp table carries
what filled it to the statement that reads it, so `SELECT ... INTO #t` followed by `INSERT ... FROM #t` still links
the two databases.

Many estates load through stored procedures: the package only runs `EXEC dbo.usp_Load`. Give the database project
with `--sql` (an SSDT project, or scripted databases: a folder per database, or `.sql` files with `USE`) and each
`EXEC` is followed into the procedure's body, five calls deep. Without it, each procedure is named under
`not_followed`, and `note` asks for `--sql`.

From the writes, each database gets a role:

| Role | Evidence | Fabric layer |
|---|---|---|
| source | read by packages, written by none | outside: ingested into bronze |
| archive | the same, with a name that says archive or history (`unsure`: check it is read-only) | outside, or `--map` it |
| landing | most loads come from source systems, files or scripts | bronze |
| copy | every load copies tables unchanged from the estate | bronze |
| cleansing | loads transform | silver |
| dimensional | loads merge or use SCD, or most tables are named as dimensions or facts | gold |
| mart | loads aggregate, or it is loaded from the dimensional layer and nothing below silver | gold, a schema of its own |
| export | read by packages that write files | serving: pipelines, not a layer |
| control | only log rows, counts and watermarks | meta |

A database is never below a layer it loads from: one whose role says silver but which loads from gold is lifted
to gold, and `lifted` says so. The exception is a table that was landed and is then updated in place from a higher
layer, such as staging given its dimension keys before the facts load. It does not lift its database, and it is
reported as `updated_in_place`.

Some databases do the work of several layers, each in its own schema. Wide World Importers' warehouse has
`Integration` (staging and control tables), `Dimension` and `Fact`. Such a database is split: each schema gets a
role of its own, named `database.schema`, when its schemas' roles fall in different layers. Control tables in a
schema that also holds data go to `meta`. A schema named `Dimension`, `Dim` or `Fact` counts as dimensions or
facts. You can also split a database yourself by naming a schema: `--map wwi_dw.integration=bronze`, or the same key
in `[migration.map]` or `[migration.roles]`. A database mapped or given a role as a whole (`--map wwi_dw=gold`) is
never split.

The Fabric items depend on what builds silver and gold:

| `transform` | bronze | silver | gold |
|---|---|---|---|
| `dbt` with dbt-fabric (the default) | `lh_bronze`, Lakehouse, loaded by pipelines | `wh_silver`, Warehouse | `wh_gold`, Warehouse |
| `dbt` with dbt-fabricspark | `lh_bronze` | `lh_silver`, Lakehouse | `lh_gold`, Lakehouse |
| `none` (pipelines and notebooks) | `lh_bronze` | `lh_silver` | `wh_gold` when most loads into gold are T-SQL, else `lh_gold` (`--gold` decides) |

Control tables go to `meta`, a small SQL database for metadata-driven pipelines. A mart named after the core
warehouse (`GOLD_SALES` next to `GOLD`) gets the schema `sales` in gold. With dbt, each database also gets a
`dbt` plan: bronze databases are sources, and silver and gold databases are model folders. `--tables` gives each
table its source, model or snapshot (see [fabric-adapt.md](fabric-adapt.md#5-what-the-mapping-gives-the-dbt-project)).
Names, roles, layers and the adapter can all be set per estate in `ssisbliss.toml`.

## Checks

| Finding | What it means | Suggestion |
|---|---|---|
| `name_collision` | two databases' tables get one name in one Fabric item (copies: one finding per pair of databases) | when one is a copy of the other, keep the original; else `--map` a schema per database |
| `redundant_copy` | a package only copies between databases that become one layer | leave it out; readers of the copy read the original |
| `needs_landing` | a silver or gold load reads a source system or archive, which stays on SQL Server | land it in bronze with a pipeline first (dbt reads only what is in Fabric); load an archive once |
| `dbt_name_collision` | two silver or gold tables would be dbt models with one name | name models by layer and keep the table name with `alias` |
| `one_time_load` | a database no package loads (an archive) is put in a layer | copy it once before the cut-over, after checking it is read-only; dbt reads it as a source |
| `layer_skip` | a load skips a layer inside Fabric: gold straight from bronze | land it in between, or keep it as a documented exception |
| `backwards` | a load reads a higher layer (after `--map`) | move it up, or turn the read around |
| `updated_in_place` | landed tables are updated in place from a higher layer (staging given its dimension keys) | land them as sent, and do the lookups in the models that read them |
| `bypasses_core` | a mart is loaded from silver, not from the core warehouse | build it from gold |
| `control_dependency` | a data load reads control tables (a watermark) | keep them in `meta`, pass the values to the pipeline as parameters |
| `scripted` | Script tasks, Execute Process tasks, script components | rewrite as a notebook or a pipeline activity |
| `not_followed`, `unknown_database` | SQL built at run time, tables from variables, unknown databases | map by hand, or read the deployed projects |

## How it is checked

`climb/estatecases.py` builds the lab's estate (`lab/seed/estate.json`: 11 databases, 7 projects, 19
packages) with packages that move data the way real estates do. It is built twice: with the lab's names, and
with names that do not give the roles away (`LAND`, `STG`, `ODS`, `DWH`, `DWH_FORSALJNING`, `UT`, `ETL`, `KVALITET`,
and tables `Kund`, `Order`, `Korning`). Both give the same roles and layers (`tests/test_layers.py`).

`climb/mockestate.py` is a fuller mock estate: twelve databases and 34 packages written the way an estate's own
repository is, with `.dtsx` files, a database project (`sql/<DB>/Tables`, `sql/<DB>/Procedures`), seed data with the
edge cases migrations break on (trailing spaces, case-only duplicates, `åäö`, `NULL` against empty, unknown members,
`datetime2(7)`, `decimal(38,10)`), a flat file, and `spec.json` with all of it as data. Its loads use stored
procedures, a watermark, a hand-written SCD type 2, a `MERGE`, temp tables, master packages, OnError handlers,
Script and Execute Process tasks, and SQL built at run time. It is also built twice, under names that say nothing,
and both give the designed roles (`tests/test_mockestate.py`):

```bash
python climb/mockestate.py /tmp/estate            # or --renamed
ssisbliss migrate-layers --dir /tmp/estate/mock/ssis --sql /tmp/estate/mock/sql
```

In the AWS lab, `python lab/lab.py mock` builds the same estate on SQL Server 2019 and runs its packages on real SSIS.
It writes the answer key, `lab/mock-answer.json`, and checks the roles read back from the catalog.

## Translating to dbt: `ssisbliss migrate-dbt`

```bash
ssisbliss migrate-dbt --dir path/to/ssis --sql path/to/database-project --out path/to/dbt-project
```

It writes a dbt project for dbt-fabric from the same mapping as `migrate-layers --tables`. Bronze and the archives
become sources, and each silver and gold table gets a model or snapshot with its package's load translated to
T-SQL. It writes files below `--out` and changes no server.

| The load | The model |
|---|---|
| `INSERT ... SELECT` | its SELECT. CTEs are kept and temp tables (`#x`) become CTEs. Several loads into one table are joined with `UNION ALL` |
| `MERGE` | an `incremental` model on the MERGE's key. An IDENTITY key keeps its numbers, and new rows get the next ones |
| `DELETE ... WHERE k IN (SELECT k FROM staging)`, then an `INSERT` from staging | an `incremental` model with `delete+insert` on `k`: each run replaces the staged batches (invoices, orders) whole. `k` gets no `unique` test, because a batch has many rows |
| `TRUNCATE`, then an `INSERT` | a `table` model, built again each run, even where the layer plan said incremental |
| an `INSERT` from staging into a table planned as incremental | an `incremental` model that appends. An IDENTITY or sequence key is numbered after the highest number already in the table |
| a hand-written SCD type 2: an `UPDATE` that closes current rows with the load's time (`SET ValidTo = @now`), then an `INSERT` of new ones | a `check` snapshot on the compared columns, and a model over it with the old key and validity columns |
| a hand-written SCD type 2 whose new rows bring their own validity: the `UPDATE` closes with a value from them (`SET [Valid To] = s.[Valid From]`) | an `incremental` model on the table's key. Its later runs read the rows the `UPDATE` changes from `{{ this }}`, and the new rows, numbered after the last key. dbt merges both. A snapshot would date each version by the run, and takes one row per key a run |
| a data flow | CTEs, one per component. Supported: OLE DB source, Derived Column, Data Conversion, Lookup, Conditional Split, Aggregate, Multicast, Row Count and Sort. SSIS expressions become T-SQL |

Each model gives its columns the old table's types, as a Fabric Warehouse has them. A data flow's decimals are
cut to the column's scale, because SSIS cuts them; T-SQL would round them. A Lookup that ignores rows with no match
becomes a `left join`, and one that fails on them becomes a `join`. A Conditional Split output keeps the rows
whose first true condition is its own, as in SSIS.

What a Warehouse does not run is rewritten where the rewrite gives the same rows (`tsqlrewrite.py`). Each
rewrite has a condition, and when the condition does not hold, the model is a draft:

| The procedure has | The model has | When |
|---|---|---|
| `WITH (NOLOCK)` or another table hint, `OPTION (...)` | nothing: they change locks and plans, not rows | always |
| a recursive CTE | the CTE unrolled one level at a time, joined with `UNION ALL` | `OPTION (MAXRECURSION n)` gives a depth of 32 or less: SQL Server fails past it, so no row is lost |
| a temp table made with `CREATE`, filled by `INSERT` and changed by `UPDATE` | one CTE per step. An `UPDATE` is a `CASE` per column, over a `LEFT JOIN` for its `FROM` | the joins match each row at most once |
| an `UPDATE` of the loaded table after its `INSERT`, in the same procedure | the same, as a CTE after the load | the same |
| an `UPDATE` of a staging table before the load reads it, in the same procedure (dimension keys looked up in place) | the staging table's rows as landed, then the `UPDATE` as a CTE, which the load reads. A lookup by correlated subquery stays one | the staging table is in `--sql`. An `UPDATE` in another task or procedure leaves the model a draft |
| a cursor that inserts one row per fetch, with a running sum | the cursor's SELECT as a CTE, and the sum as `SUM() OVER (ORDER BY ...)` | the cursor has `ORDER BY`, and the sum starts from a constant |
| `STUFF((SELECT ', ' + x ... FOR XML PATH('')), 1, 2, '')` | `STRING_AGG(x, ', ') WITHIN GROUP (ORDER BY ...)` | the same text unless a value holds `&`, `<` or `>` |
| `PIVOT` | a `CASE` per value with `GROUP BY` | always |
| `sp_executesql` with SQL the procedure sets as a constant | that SQL, with the call's literal parameters put in | SQL built from pieces at run time is not read |
| a variable | its value: a constant, or `{{ var('batch_id', 0) }}` for a batch id set from `SCOPE_IDENTITY()`. A string keeps the variable's type, as the Warehouse has it | the procedure sets it |
| a variable read from a control table (`@LineageKey` from `Lineage`) | `{{ var('lineage_key', 0) }}`: the dbt run takes the place of that row | every table it reads is in `meta` |
| a parameter of a procedure an `EXEC` runs | what the `EXEC` passes | a literal, or a variable the caller sets once |
| a call of an inline table-valued function (`RETURNS TABLE AS RETURN SELECT`) | its SELECT, with the parameters put in | the function is in `--sql` |
| a `WHILE` loop that steps a counter and inserts once a value | the counter's values as rows (`ssisbliss_rows()`), read once by the INSERT. With `IF NOT EXISTS` around the INSERT, an `incremental` model that adds only the values not there yet | the step is a constant (`DATEADD(day, 1, @d)`, `@i + 1`), and the condition stops holding once and for all, as a bound does |

Rows counted from system views come from `ssisbliss_rows()`, a macro of generated rows. Every model is then checked as `migrate-check` checks it. If a
Warehouse does not run something in a model, that model is a draft with a TODO. Anything the pages leave open
is listed under `warehouse`. Tests come from what the old tables enforced: `not_null` and `unique` from NOT NULL
columns, primary keys and MERGE keys. A Warehouse does not enforce keys.

A T-SQL variable still in a model's SQL after the translation makes the model a draft: a dbt model has no
variables, and the run would fail.

Every model starts with the package and task that loaded the old table, and with what to check (`NOTE`,
`WAREHOUSE`, `TODO`). Each model has a status in the output and in the project's `README.md`:
- `translated`: nothing to check.
- `review`: translated, with something to check.
- `draft`: some of the load could not be translated and is marked TODO. Examples: a Script component, a Union
  All, a variable in an expression, or a table outside the layers.

## An answer key from your own estate: `ssisbliss migrate-answer`

```bash
ssisbliss migrate-answer --server test-sql --folder ETL --sql path/to/database-project --out answer.json
ssisbliss migrate-answer --dir path/to/ssis --sql path/to/database-project --data-server test-sql --out answer.json
```

Run the packages first, on a test server with synthetic or masked data. The command then reads back what they
wrote and changes nothing. Either form reads the packages: the first from the catalog, with each package's
latest execution, and the second from files. It reads every table in the estate's databases:

- A table the packages write is kept with its rows, sorted. Dates and times are kept as SQL Server writes them
  (style 121). A table of more than 1000 rows is kept as a hash.
- A source system's or an archive's table is kept as its row count only.

A column that changes from run to run is volatile. The key names it and leaves it out, and `why` says how it
was found:

| Found in | Example |
|---|---|
| a default on the server | `LoggedAt DEFAULT SYSDATETIME()` |
| a load that sets it from the clock or `NEWID()` | `INSERT ... SELECT ..., GETDATE()`, a Derived Column with `GETDATE()` or `@[System::StartTime]` |
| a variable the load sets from the clock | `DECLARE @now datetime2 = SYSDATETIME(); ... ValidFrom = @now` |
| a variable the load does not set | a procedure's parameter: it may be anything, so it is named with "check" |

A variable the load sets from the data (`SELECT @max = MAX(Id) ...`) is not volatile. `--volatile
DB.SCHEMA.TABLE=COLUMN` adds a column the loads do not show. `dated` names tables whose loads filter on the
clock (`WHERE YEAR(d) = YEAR(GETDATE())`). Their rows depend on the day of the run, so compare a migration run
on the same day. `not_mapped` lists tables the packages' loads do not show writing, such as one a procedure
that was not followed writes; they are kept with their rows anyway. `missing` lists tables in the map that are
not on the server.

## What a Warehouse would not run: `ssisbliss migrate-check`

```bash
ssisbliss migrate-check path/to/dbt-project                        # after dbt compile: the SQL dbt sends
ssisbliss migrate-check --dir path/to/ssis path/to/database-project  # the old estate, before it moves
```

fabricsim runs the Fabric items in SQL Server, which runs everything SQL Server runs. This command covers what
the simulator cannot. It reads files only. A dbt project is read as dbt compiled it (`target/compiled`). Without
a compile, the command reads the models with jinja taken out, and each branch of an `{% if %}` is checked on its
own. A folder or file of `.sql` is read as T-SQL. `--dir` reads the SQL in the packages: Execute SQL tasks and
data flow sources.

Each rule comes from a Microsoft Learn page and names it in `source`. For a function or a statement, the rule
uses the "Applies to" line on its reference page. If that line does not list "Warehouse in Microsoft Fabric", the
Warehouse does not run it. The pages were read on 2026-12-03 (`warehouse.CHECKED`). Read them again before you
trust an old result.

| Status | Meaning | Examples |
|---|---|---|
| `unsupported` | the page says a Warehouse does not run it | table hints (`NOLOCK`), `OPTION (MAXDOP)`, recursive CTEs, `FOR XML`, `FOR JSON` in a subquery, cursors, `NEXT VALUE FOR`, `@@ROWCOUNT`, `SCOPE_IDENTITY()`, `NEWSEQUENTIALID()`, `SYSDATETIMEOFFSET()`, `INSERT ... EXEC`, `##temp`, computed columns, a variable in CTAS, a query that reads system views and user tables, a kept column of a type a Warehouse does not store |
| `preview` | the page says it is a preview feature | a nested CTE |
| `review` | the pages leave it open | `PIVOT` (missing from the Fabric syntax of `FROM`), a query hint the page does not list, a four-part name |

A type only counts where it is kept: in a column of a table, or in a column of the model's outermost `SELECT`.
The data types page allows any type in memory. Some things a SQL Server habit would doubt do run on a Warehouse,
according to their pages: `FORMAT`, `STRING_AGG`, `TRY_CAST`, `GENERATE_SERIES`, `MERGE`, and IDENTITY columns.

## Verifying a migration: `ssisbliss migrate-verify`

```bash
ssisbliss migrate-verify --answer lab/mock-answer.json --dir path/to/ssis --sql path/to/database-project \
    --target 127.0.0.1,14333 --target-user sa --trust-server-certificate
```

`--answer` is what the old loads wrote, as JSON: every table, with its columns, types and rows. `lab/lab.py mock`
writes one by running the packages on real SSIS. The mapping comes from the estate, as `migrate-layers --tables`
gives it. `--target` is a server where each Fabric item is a database (`fabricsim/`), with the password in
`SSISBLISS_SQL_PASSWORD`. Each table gets a status:

| Status | Meaning |
|---|---|
| `same` | the same rows, compared as data: 12.5000 equals 12.5, a `datetime` is compared to the millisecond |
| `same_at_microseconds` | the same, except the seventh fractional digit of a `datetime2(7)`, which Fabric does not keep |
| `differs` | rows differ: `columns_differ` names the columns, `examples` puts rows side by side |
| `missing` | the Fabric item has no such table |
| `replaced` | a control table that dbt's run results and incremental models replace |
| `not_migrated` | the mapping gives it no Fabric table (an archive, an export) |

Surrogate keys, the IDENTITY columns of the database project (`--sql`), are compared through the row they stand
for. The Fabric items are also checked for types, collations and default constraints that Fabric does not take
(`findings`).

## What we are learning

The aim is a set of capabilities that make the translation and verification of a future migration faster.
Each entry records what a step taught us and what it means for the next one.

| Capability | What it speeds up | Status and evidence |
|---|---|---|
| A role per database from the shape of its writes | the first workshop on the target architecture: the mapping is a proposal with evidence, not a blank page | built; the renamed estate gives the same roles as the named one |
| Copy detection | fewer packages to migrate: copies between databases that merge into one layer disappear | 3 of 19 packages in the lab estate |
| Name collisions in the target | schema decisions are made before tables are created in Fabric | built |
| Layer skips and backwards reads | the medallion exceptions are known and decided up front, not found in testing | built |
| Control tables apart from data | the meta store and pipeline parameters are designed from the estate | built |
| An answer key from real SSIS | a migrated load is checked against what the old one wrote, row by row, without the old server | built: `lab/mock-answer.json` from `lab.py mock`; `migrate-answer` for your own estate |
| Volatile columns from the estate | the columns a migration cannot reproduce (timestamps, run ids) are found in the loads and defaults, not listed by hand | built: `migrate-answer` finds the five the mock names by hand |
| Fabric without Fabric | the translated loads run and are checked on a laptop: collation, types, row by row | built: `fabricsim/` with dbt-sqlserver; `migrate-verify` |
| T-SQL a Warehouse would not run | what the simulator accepts and a Warehouse refuses is found before Fabric, with the page that says so | built: `migrate-check`, also run on every model `migrate-dbt` writes |
| Comparing as data, not as types | surrogate keys, the seventh digit and `datetime` rounding are not reported as wrong, so what is reported is wrong | built: `migrate-verify` |
| Loads in stored procedures, event handlers and temp tables | estates that load through procedures are mapped from the code that runs, not only from the package | built: `--sql` follows `EXEC` into the database project |
| Archive versus source system | a database written by no package looks the same either way in the files | open: needs the server (`is_read_only`) |
| A dbt plan per table (source, model, snapshot, materialization) | the dbt project's skeleton and its materializations are decided from the loads, not table by table | built: SCD becomes a snapshot, MERGE and watermarks incremental, copies views |
| Estate settings in one reviewed file | another team, or another agent, tailors the tool without changing code; the decisions are recorded | built: `[migration]` in ssisbliss.toml, written by `--format toml` |

Learned so far:

- **2026-12-03.** Names are a weak signal. An estate's names follow its own history (`STG`, `ODS`, `DWH`),
  but the shape of the writes holds across naming schemes. Name hints are kept only where behaviour cannot
  decide (archives), and the output says so (`unsure`).
- **2026-12-03.** Log writes must be kept apart from data writes. Otherwise every layer looks linked to
  `CONTROL` and `AUDIT`, and the layer order breaks. A log row is literals, dates and `COUNT(*)`.
- **2026-12-03.** A load with any input from outside is not a landing load. A mart that also reads an archive
  is still a mart. A load counts as external only when all of its inputs come from outside the estate.

- **2026-12-03.** dbt changes what the checks mean. A silver load that reads a source system is no longer only
  a skipped layer: dbt cannot read it at all until a pipeline lands it (`needs_landing`). Model names are unique
  across a whole dbt project, so the same table name in silver and gold is a collision that Fabric itself
  would allow.
- **2026-12-03.** For another team to use the tool, its choices must be data, not code. A config that the tool
  writes itself (`--format toml`), with every role pinned and its evidence beside it, makes the review a reading
  task. Refusing unknown keys with the list of accepted ones lets an agent correct itself.
- **2026-12-03.** The renamed estate found a bug that the lab names hid: a suggestion looked up a database
  named like its layer (`bronze`). Keep testing with names that say nothing.

- **2026-12-03.** An agent that had never seen the tool cloned it and followed `fabric-adapt.md` on the renamed
  estate. It applied three decisions from the estate's owners, and all three showed up in the output. It also
  showed what the guide lacked:
  - where the config is looked up (the working directory, not `--dir`)
  - how to record that an archive was confirmed read-only (now: an unsure role is written commented out)
  - what happens to an archive mapped into gold (now: `one_time_load`, and dbt reads it as a source)

  It also found long local paths repeated in the output. A fresh agent on the guide is a cheap test of whether
  someone else can tailor the tool. Run it again after every change to the guide.

- **2026-12-03.** A mock estate written like a real repository found five gaps that the first synthetic estate,
  built to test the rules, did not:
  - a watermark moved forward with `SET x = (SELECT MAX(..))` looked like a transformation, so the control
    database was taken for silver
  - Execute SQL tasks in event handlers were not read, so an error-log database was missing altogether
  - loads in stored procedures were invisible: the package only says `EXEC`. Following them needs the database
    project, which most estates have next to the packages (`--sql`)
  - `SELECT ... INTO #t` then `INSERT ... FROM #t` lost the link between the two databases
  - a staging database that copies landing table by table gave one collision finding per table, which buried
    the other findings

  The lesson: write the mock estate the way estates are written, not the way the rules are. Each of these is a
  case in `tests/test_mockestate.py`.

- **2026-12-03.** The mock estate runs on real SSIS in the AWS lab (`lab/lab.py mock`). The SSIS object model
  builds every package from `spec.json`, and all 21 executions in load order succeed (SQL Server 2019, about 90 s).
  The result is the answer key: `lab/mock-answer.json`, with every table the packages write, row by row. Read back
  from the catalog, which holds the XML that SSIS itself saved and not the files `climb/` renders,
  `migrate-layers` gives every database the role it was designed with. What the run taught:
  - **A real server is the cheapest test of the mock itself.** It found two mistakes that parsing did not:
    `LineNo` is a reserved word, and `IF ... WITH cte AS` is not valid T-SQL.
  - **The answer key must not round.** A driver reads `datetime2(7)` with six fractional digits, so the key
    stores date and time values as SQL Server writes them (style 121). Columns that are set from the clock are
    listed per table and left out. A rule by column name was too broad: it also dropped a real `ValidFrom` date.
  - **The key already holds what a migration must reproduce:**
    - Derived Column's `TRIM` removes leading spaces as well as trailing ones.
    - A full-cache Lookup matches `SMB` and `smb` as different values.
    - Unknown members become `-1`.
    - Rows with a quantity of 0 or less, or status `X`, go to a reject table.
  - **The object model has its own rules.** Lookup and Aggregate set the types of their output columns
    themselves. Derived Column expressions refer to columns by lineage ID. A Script task cannot be built without
    VSTA, so in the lab it is kept but disabled.

- **2026-12-03.** The loop is closed without Fabric. In `fabricsim/`, a SQL Server container stands in for the
  Fabric items, with their collation and the types a Lakehouse gives. A dbt project translates the mock estate by
  hand, and `migrate-verify` compares every table with the answer key from real SSIS. On the first run, 23 of 30
  tables were the same. The rest showed what a migration gets wrong:
  - **SSIS cuts, T-SQL rounds.** A decimal(38,7) written to a decimal(19,4) column by the SSIS load lost its last
    digits (75.5062620 became 75.5062). `CAST` in the dbt model rounded it (75.5063), and so 156 order lines and
    every sum above them differed. The model now truncates with `round(x, 4, 1)`. Only a comparison with real
    SSIS output finds this: both versions look right.
  - **Surrogate keys must be compared through what they stand for.** SSIS numbers customers with IDENTITY, and
    dbt numbers them another way. `migrate-verify` takes the IDENTITY columns from the database project and
    compares each key, in the dimension and in the facts, as the dimension row it points at.
  - **What the type change does is expected, not wrong.** A `datetime2(7)` keeps six digits in Fabric:
    `same_at_microseconds`. A `datetime` is kept in 1/300 seconds, so `.183` and the `.183333` a copy reads are the
    same instant, compared to the millisecond.
  - **Names are case-sensitive in the items.** With Fabric's collation, `lh_bronze.dbo.customer` does not find
    `Customer`. The dbt sources name each table as it is (`identifier`).
  - **Some of the old SQL does not move.** The date dimension read `sys.all_objects`, which a Warehouse query
    cannot read, and used `FORMAT`. The model uses `VALUES` and `CONVERT` styles.

  After these changes, all 30 tables are the same, two of them to the microsecond.

**2026-12-03, a generated translation.** `migrate-dbt` translated the mock estate into 16 models and a snapshot,
with no drafts. `dbt build` on fabricsim ran 80 models, snapshots and tests without an error. `migrate-verify`
found all 30 tables the same as the answer key, as the hand-written translation does. Getting there taught us:
  - **varchar counts bytes in UTF-8.** In a Fabric item, `CAST(N'Åsa Öberg' AS varchar(9))` gives `Åsa Öbe`
    without an error. `nvarchar(n)` therefore becomes `varchar(4n)`, not `varchar(n)` as the type tables suggest.
  - **A load inside `IF NOT EXISTS (...) BEGIN ... END` was missing from the layer map.** That is the shape of a
    load that runs once, here a date dimension. `migrate-layers` now reads statements inside IF blocks.
  - **Read a Lookup as SSIS saves it.** The mock wrote "ignore no match" as `NoMatchBehavior 0`. SSIS saves that
    as an error that the match output ignores (`errorRowDisposition="IgnoreFailure"`); without it, a row with no
    match fails the load. The mock now writes it as SSIS does, with paths between components. Read that way, the
    difference is a `left join` or a `join`.
  - **The mechanical part works.** The rules that made the hand translation right now come from the files: cut
    decimals in data flows, follow staging copies to what they copy, name tables as they are, and replace
    `FORMAT` and system views. What is left for a person is in each model's NOTE lines.

**2026-12-03, bronze through Delta.** `sim.py load --delta` writes each bronze table as a Delta table with
delta-rs, with the types a Copy activity gives:
- strings as `string`, `tinyint` as `short` (Delta's byte is signed)
- `money` as `decimal(19,4)`
- every date and time with a time of day as a UTC `timestamp` in microseconds

The simulated SQL endpoint then reads the tables back as `varchar(8000)`, `datetime2(6)` and the other endpoint
types. The generated project built on that bronze as it did before, and all 30 tables were the same as the answer
key. A `datetime` that passes through Delta is kept to the millisecond. A `datetime2(7)` loses its seventh digit
there, not in the Warehouse. The chain from SQL Server through Delta to the endpoint changes no value that the
loads above it read.

**2026-12-03, packages as SSIS saves them.** `lab/lab.py mock` now keeps the packages that the SSIS object
model built and saved in the lab, in `lab/mock-packages/`. They have lineage ids, paths, error dispositions and
each destination's column mapping. `migrate-dbt` gives the same project from them, file for file, as from the
mock's own files. Built on fabricsim, that project gives the answer key's rows in all 30 tables. The lab run gave
the same answer key as before: 21 of 21 executions succeeded, and only the run's times and ids differ.
`tests/test_dbtgen.py` keeps both readings equal.

**2026-12-03, an answer key from the estate itself.** Until now the mock's own runner wrote the answer key,
with its volatile columns listed by hand in the spec. `migrate-answer` read the same lab server and the deployed
projects and wrote the same key. It has the same 44 tables, the same rows and hashes, and the same 21
executions. It also found the same five volatile columns without being told them: three came from
`SYSDATETIME()` defaults, and two came from `DECLARE @now = SYSDATETIME()` in the SCD procedure. It also named
BudgetVsActual as a table whose rows depend on the day (`YEAR(GETDATE())`). Nothing in the spec says that, and
the hand-made key does not say it either. `lab.py mock` now checks that both keys are the same on every run.
Two things are learned. First, the volatile columns can be read from the estate itself, and a variable must be
followed to what sets it. Second, a load that filters on the clock is the case to ask about in a workshop: no
key holds what it would write on another day.

**2026-12-03, what a Warehouse would not run.** fabricsim is SQL Server, so it runs T-SQL that a Warehouse
refuses. `migrate-check` covers that gap with rules from the Learn pages. For functions and statements it uses
each page's "Applies to" line, because the surface-area page does not name functions. Learned:
  - **An assumption was wrong, and only the pages showed it.** `migrate-dbt` rewrote `FORMAT` as `CONVERT`
    because "a Warehouse has no `FORMAT`". That holds for older Synapse pools, not for Fabric: the `FORMAT` page
    lists Warehouse in Microsoft Fabric. The rewrite is gone. The date dimension keeps its `FORMAT`, and on
    fabricsim all 30 tables are still the same as the answer key. A rule that cites no page is a guess. Each rule
    now names its page and the date it was read.
  - **What does not move is what SQL Server habit writes.** The pages exclude `NOLOCK` and every other table
    hint, `@@ROWCOUNT`, `SCOPE_IDENTITY()`, cursors, sequences and `SYSDATETIMEOFFSET()`. These are the usual tools
    of hand-written ETL procedures, and they are what a lift-and-shift of procedures runs into.
  - **The mock estate is clean apart from its types.** In the old SQL, 51 findings: 50 are types (`nvarchar`,
    `datetime`, `money`, `tinyint`, `datetime2(7)`), which `migrate-dbt` maps. The other is the date dimension,
    which reads `sys.all_objects` and fills a user table in one query. The generated project and the hand-written
    one have no findings. A real estate will have more, so this is the first command to run on one.
  - **The mock is too clean to test the rules.** The rules are tested on their own cases. A harder mock estate,
    with procedures as they are really written, is what would test them end to end.

**2026-12-03, a harder mock estate.** `mockestate.py --hard` adds a mart, MART_OPS, whose five procedures are
written the way estates write them: a recursive account tree with `NOLOCK` and `MAXRECURSION`; a customer ranking
with a batch id from `SCOPE_IDENTITY()`, `TRY/CATCH` logging to the error table, and a temp table built in steps
and then updated; a cursor that writes a running total; a `PIVOT` with a list from `FOR XML PATH`; and
`sp_executesql`. All 27 packages ran on real SSIS in the lab (`lab.py mock --hard`). The generated project gives
the same rows as the answer key in all 36 tables on fabricsim. Learned:
  - **The roles broke before the translation did.** In the first reading, the error log was a cleansing
    database and MART_OPS was too. sqlglot reads `BEGIN TRY ... END TRY` as one opaque command, so the statements
    inside were never seen. A `PIVOT` with `SUM`, or a temp table filled by an aggregate, was not read as an
    aggregate. A `WHILE` loop's body was skipped. Each fix is small, but each one moved a whole database to
    another layer. Get the roles right before you trust anything built on them.
  - **Every rewrite needs a stated condition.** A recursive CTE can be unrolled only because `MAXRECURSION`
    caps its depth: without that cap, the model stays a draft. `FOR XML PATH` becomes `STRING_AGG` only with
    the note that `&`, `<` and `>` were escaped before. An `UPDATE` becomes a `CASE` over a `LEFT JOIN` only when
    each row matches at most once. The condition goes in the model's NOTE, so a reviewer checks one sentence and
    not the whole model.
  - **A cursor's variables are not parameters.** `migrate-answer` marked the cursor's month and amount as
    volatile, because nothing assigns them except `FETCH ... INTO`. It now follows `FETCH`. The real-SSIS run
    and the mock runner's key are the same again, and comparing them is what caught it.
  - **A batch id from `SCOPE_IDENTITY()` is a run id.** `migrate-answer` finds it as a volatile column, and the
    model takes it as `{{ var('batch_id', 0) }}`.

**2026-12-03, an estate someone else wrote.** `scripts/fetch-wwi.sh` fetches Microsoft's Wide World Importers
sample: one daily ETL package, the source and warehouse database projects, and both databases. It is the first
estate that ssisbliss was not built against. Learned:
  - **The source was invisible.** Every extract data flow reads the source with `EXEC Integration.GetXUpdates
    ?, ? WITH RESULT SETS (...)`, and ssisbliss only followed `EXEC` in Execute SQL tasks. So the source
    database was missing from the estate, and its 13 flows were "not followed". A data flow source that runs a
    procedure is now followed into the body. WideWorldImporters becomes a source with 36 tables to land.
  - **History hides in cursors and temporal tables.** The source procedures find changes with a cursor over the
    `_Archive` history tables and read each row `FOR SYSTEM_TIME AS OF` its time. What a cursor reads was not
    counted. Without it, the 12 history tables would not have been landed. A Warehouse has neither temporal
    tables nor `FOR SYSTEM_TIME` (the FROM syntax for Fabric has no such clause), and `migrate-check` now says so.
    The history has to be landed as tables, and a dbt snapshot keeps it from there on.
  - **A bug the mock could not show.** `INSERT #c ... FROM Application.Cities AS c` wrote to `Cities`: the
    temp table `#c` was resolved as the alias `c`. Our own mock names temp tables and aliases differently.
  - **One database, several layers.** WideWorldImportersDW holds staging tables, the control tables `ETL Cutoff`
    and `Lineage`, and the dimensions and facts, each in its own schema. A role per database puts all of it in
    gold, and 27 of 28 models are drafts. This is the next thing to learn: map by schema, not only by database.

**2026-12-03, a mapping by schema.** The roles are now given per schema when a database's schemas do different
work. Wide World Importers' warehouse becomes `integration` (landing, bronze), `dimension` and `fact` (gold),
with `Lineage` and `ETL Cutoff` in `meta`. Learned:
  - **Splitting was easy. Reading what each schema does was not.** The first split put staging in silver and the
    dimensions in cleansing. Three parser bugs from before were behind it, and the mock could not show any of them:
    a CTE (`WITH RowsToCloseOff AS ... UPDATE`) was read as a table; `UPDATE c ... FROM Dimension.City AS c` took
    the `c` inside the CTE (`City_Staging AS c`), so the dimension's close looked like an update of staging; and
    `DELETE o FROM Fact.[Order] AS o` read the alias `o` as a table. Aliases are now resolved in the statement's
    own FROM.
  - **SCD type 2 has more than one form.** The mock closed rows with `SET ValidTo = @now`. Wide World Importers
    closes them with the next version's start, `SET [Valid To] = s.[Valid From] WHERE [Valid To] = @EndOfTime`.
    Both close the current row. (The day after, the second form became an incremental model instead.)
  - **A rule had to bend for a habit.** Staging is given its dimension keys in place before the facts load, so
    bronze reads gold. Lifting staging to gold would hide the lineage. It stays in bronze, and
    `updated_in_place` says that the lookups belong in the fact models.
  - **What was left was translation.** 20 of 21 models were still drafts. The reasons are now about translating:
    the dimension close via a CTE in a snapshot, the lineage key the facts read from a control table, and a date
    dimension filled in a loop. None of them is about the mapping anymore.

**2026-12-04, the dimensions translated.** All eight Wide World Importers dimensions are now models to review,
not drafts. Two runs on fabricsim, with rows of our own in bronze, did what the procedures do. The second run
closed the first version of a city on the next one's `Valid From`, and numbered the new rows after the last key.
The date dimension got 365 days and no duplicates. Learned:
  - **A snapshot was the wrong form.** WWI's staging holds every version since the last cutoff, each with its own
    `Valid From` and `Valid To` from the source's temporal history. A dbt snapshot dates a version by its run and
    takes one row per key. The faithful form is what the procedure does: an incremental model that merges the
    closed rows, read from `{{ this }}`, with the new ones. `migrate-layers` now tells this form apart.
  - **Seven digits do not compare.** `@EndOfTime` is `'99991231 23:59:59.9999999'`. A Warehouse keeps six digits,
    and the string, compared as it is, becomes a `datetime2(7)` that no stored value equals. Every current row
    would have stayed open, without an error. A string now keeps its variable's type, as the Warehouse has it.
  - **sqlglot changed what DATENAME means.** It writes `DATENAME(day, d)` back as `FORMAT(d, 'dd')`, which gives
    `01` for `1`, and `DATENAME(week, d)` as `FORMAT(d, 'wk')`, which gives the text `wk`. ssisbliss now keeps
    `DATENAME` as written. Check what a parser writes back, not only what it reads.
  - **Names have spaces.** `[City Key]` was read as `City`, `[Payment Method]` was no table, and a model file was
    called `payment method.sql`. The keys come from sequences, which a Warehouse does not have, not from IDENTITY.
  - **A loop is a set.** The date dimension is a `WHILE` loop over a day counter that calls an inline function.
    It is now the counter's days as rows and the function's SELECT. The `EXEC`'s year is bound to the parameter.
  - **The facts had looked finished.** The fact models read staging, which the package gives its dimension keys
    in place first. The source has no keys, so the models would have loaded empty keys and been marked "review". A
    model that reads a table updated in place is now a draft, until those lookups are folded into it.

**2026-12-04, the facts translated.** All six Wide World Importers facts are now models to review, so all 14
models translate and none is a draft. Two runs on fabricsim, with rows of our own in bronze, did what the
procedures do. The second run replaced a sale's two lines with its one new line, and kept the other invoices. It
looked up the city's second version for rows modified after it began. It updated a movement in place, keeping its
key, appended transactions, and rebuilt stock holdings. Learned:
  - **The lookup is part of the load.** Each procedure first sets the dimension keys in staging (`UPDATE s SET
    [City Key] = (SELECT TOP(1) ...)`) and then reads staging. That `UPDATE` is now a CTE over the staged rows, so
    the fact model looks the keys up itself. The pattern for temp tables was already there; a staging table in the
    same procedure is the same case.
  - **A full rebuild was wrong for a batch.** `DELETE ... WHERE [WWI Invoice ID] IN (SELECT ... FROM staging)` had
    become a full rebuild. That gives the same rows only while the source keeps every row, and WWI's staging holds
    only what changed since the last cutoff. It is now dbt's `delete+insert` on the invoice. The rebuild stays for
    other partial deletes, with its note.
  - **Incremental needs numbers that continue.** An identity numbered with `row_number()` started from 1 again on
    each run of an incremental model. Numbers now start after the highest already in the table.
  - **dbt-sqlserver does not quote `unique_key`.** `unique_key='WWI Invoice ID'` gave a syntax error on the second
    run only, because the first run creates the table and uses no key. Keys are now given in brackets. A first run
    proves less than a second.
  - **A variable slipped past every check.** The MERGE path left `@LineageKey` in the SQL, and `migrate-check`
    reported nothing, because a variable is valid T-SQL. fabricsim failed on it. A variable left in a model now
    makes it a draft.

Next, and still without Fabric:
- The answer key from a run of Wide World Importers in the lab, and `migrate-verify` on fabricsim.
- Spark SQL for dbt-fabricspark, where silver and gold are Lakehouses.
- `MERGE` with `OUTPUT` into an audit table, and procedures that call other procedures.
