# Migrating to Microsoft Fabric: `ssisbliss migrate-layers`

Tailoring this to your own estate (as an agent or a person): [fabric-adapt.md](fabric-adapt.md).

The target is a medallion architecture in Fabric: bronze, silver and gold. SQL Server estates usually have more
layers than three: a landing database for API and file loads, a staging copy, a core warehouse, data marts, an
outbound database, control and audit databases, read-only archives. `migrate-layers` maps each of them onto the
medallion, says why, and lists what the mapping leads to. Read-only.

```bash
ssisbliss migrate-layers --dir path/to/ssis              # every project folder below it (your files)
ssisbliss migrate-layers --env prod                      # every project deployed to the catalog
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
| log | literals, dates, variables and `COUNT(*)`: log rows, row counts, watermarks (`UPDATE ... SET x = GETDATE()`) |

A table written only with log rows is a control table. Log writes do not link layers.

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
to gold, and `lifted` says so.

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
| `name_collision` | two databases' tables get one name in one Fabric item | when one is a copy of the other, keep the original; else `--map` a schema per database |
| `redundant_copy` | a package only copies between databases that become one layer | leave it out; readers of the copy read the original |
| `needs_landing` | a silver or gold load reads a source system or archive, which stays on SQL Server | land it in bronze with a pipeline first (dbt reads only what is in Fabric); load an archive once |
| `dbt_name_collision` | two silver or gold tables would be dbt models with one name | name models by layer and keep the table name with `alias` |
| `one_time_load` | a database no package loads (an archive) is put in a layer | copy it once before the cut-over, after checking it is read-only; dbt reads it as a source |
| `layer_skip` | a load skips a layer inside Fabric: gold straight from bronze | land it in between, or keep it as a documented exception |
| `backwards` | a load reads a higher layer (after `--map`) | move it up, or turn the read around |
| `bypasses_core` | a mart is loaded from silver, not from the core warehouse | build it from gold |
| `control_dependency` | a data load reads control tables (a watermark) | keep them in `meta`, pass the values to the pipeline as parameters |
| `scripted` | Script tasks, Execute Process tasks, script components | rewrite as a notebook or a pipeline activity |
| `not_followed`, `unknown_database` | SQL built at run time, tables from variables, unknown databases | map by hand, or read the deployed projects |

## How it is checked

`climb/estatecases.py` builds the lab's estate (`lab/seed/estate.json`: 11 databases, 7 projects, 19
packages) with packages that move data the way real estates do. It is built twice: with the lab's names, and
with names that do not give the roles away (`LAND`, `STG`, `ODS`, `DWH`, `DWH_FORSALJNING`, `UT`, `ETL`, `KVALITET`,
and tables `Kund`, `Order`, `Korning`). Both give the same roles and layers (`tests/test_layers.py`).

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

Next, and still without Fabric:

- Run it on the AWS lab's deployed estate (`--env`) and on the field packages in `private/`.
- A dbt scaffold from the mapping: `sources.yml` for bronze, model and snapshot files with the packages' SQL
  translated (T-SQL for dbt-fabric, Spark SQL for dbt-fabricspark), and tests from what SSIS enforces (lookups
  become relationships tests, MERGE keys unique tests).
- Then the per-table checks the mapping enables: data types for Delta and Warehouse, and T-SQL that the
  Warehouse does not support.
- Then verification: the lab runs the SSIS packages as the answer key, and the migrated loads are compared
  with them row by row.
