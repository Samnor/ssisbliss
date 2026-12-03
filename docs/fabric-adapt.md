# Tailoring the Fabric migration to your estate

This page is for an AI agent (or a person) who has cloned this repository to plan the migration of **their own**
SQL Server and SSIS estate to a medallion architecture in Microsoft Fabric, with dbt Core building silver and
gold. Follow it in order. Every step is read-only towards the estate's servers.

## 0. Ground rules

- **Read-only.** `migrate-layers` reads `.dtsx` files, or the SSIS catalog with `--env`. It never changes a
  server or the SSIS repository.
- **The estate's names stay out of this repository.** Package files, database names and findings from a real
  estate do not go into commits here. Put them in the gitignored `private/` folder, or outside the clone, and
  install the guard once: `python scripts/privacy_check.py --install-hooks` (see [private-data.md](private-data.md)).
- **Your choices live in a config file, not in code.** The `[migration]` section of `ssisbliss.toml` holds
  everything that is particular to one estate. Change code only for a pattern that is not particular to one
  estate (step 7).
- **The mapping is a proposal.** Every role comes with its evidence. The people who know the estate decide,
  and the config records what they decided.

## 1. Set up

```bash
git clone https://github.com/Samnor/ssisbliss && cd ssisbliss
uv sync
uv run pytest -q tests/test_layers.py           # the migration tests, under a second
uv run ssisbliss migrate-layers --help
```

The tests build a synthetic estate (`climb/estatecases.py`) with eleven databases. They check that the roles come
from what the packages do, also under names that say nothing. Read that file to see the patterns the tool knows.
`climb/mockestate.py` is a fuller mock estate laid out like a real repository (packages, a database project, seed
data); `tests/test_mockestate.py` runs on it. Build it to try every step below before running on your own estate:

```bash
uv run python climb/mockestate.py /tmp/estate     # then --dir /tmp/estate/mock/ssis --sql /tmp/estate/mock/sql
```

## 2. Read the estate

Use the SSIS repository as it is. Nothing needs to be added to it:

```bash
uv run ssisbliss migrate-layers --dir /path/to/ssis-repo          # every project folder below it
```

When packages load through stored procedures (`EXEC dbo.usp_Load_X`), give the database project as well, so the
tool follows each `EXEC` into its body. An SSDT project works as it is (a folder per database), and so do
scripted databases where each file starts with `USE`:

```bash
uv run ssisbliss migrate-layers --dir /path/to/ssis-repo --sql /path/to/database-project
```

Without `--sql`, each procedure a package runs is listed under `not_followed`, and `note` asks for it.

Or read the deployed projects. This is better when connection databases come from parameters bound to SSIS
environments, because the catalog has the real values:

```bash
# ssisbliss.toml: [environments.prod] server = "host\\instance"   (see ssis-deploy.md)
uv run ssisbliss migrate-layers --env prod
```

Start from `summary`. It counts databases (every database the packages' connections and SQL name, so usually more
than there are project folders), packages and projects. Then go through `databases`, where each database has a `role`, its `evidence` and the
`layer` and Fabric `target` it gets. Then go through `findings`, each with a `suggestion`. `note` and `next` say
what to run next.

## 3. Pin the mapping

Make a working folder for the estate's migration, **outside** both this clone and the SSIS repository, and run
from there. The config file is looked up from the **current working directory** and its parents, not from `--dir`,
then at `~/.config/ssisbliss/ssisbliss.toml`. `--config PATH` names it outright.

```bash
mkdir -p ~/migration-work && cd ~/migration-work
uv run --project /path/to/ssisbliss ssisbliss migrate-layers --dir /path/to/ssis-repo --format toml > ssisbliss.toml
uv run --project /path/to/ssisbliss ssisbliss migrate-layers --dir /path/to/ssis-repo     # now reads ./ssisbliss.toml
```

This writes the whole mapping as a `[migration]` section. Every role is pinned, with its evidence as a comment
above it, so a later version of the tool cannot move a database without anyone deciding to. The exception is a
role decided only by a name (an archive): its line is written commented out (`# "db" = "archive"`). It stays
`unsure` in the output until someone confirms it and removes the `#`, so the confirmation is recorded in the
file itself.

The output's `settings.from` says which file was read. Without one, `note` says where the tool looked. `note`
and `next` are present only when there is something to say.

## 4. Decide with the people who know the estate

Go through the file and the findings with them. Each decision becomes an edit:

| Question | Where it goes |
|---|---|
| Is this database's role right? | `[migration.roles]`: `"db" = "cleansing"` |
| Is the database the tool calls an archive really read-only? | confirmed: remove the `#` in front of its `"db" = "archive"` line; not an archive: `"db" = "source"` |
| Should a read-only archive be loaded once into gold? | `[migration.map]`: `"db" = "gold/history"`. The finding `one_time_load` then says it needs one copy, and dbt reads it as a source |
| Should a database sit in another layer, or get its own schema? | `[migration.map]`: `"db" = "gold/finance"` |
| Does one database hold several layers, a schema each? | ssisbliss splits it when its schemas' roles differ; to decide yourself, name the schema: `"db.staging" = "bronze"`. Mapping the whole database (`"db" = "gold"`) keeps it whole |
| Which databases are not part of the migration (SSISDB, msdb, MDS)? | `exclude = ["ssisdb", "mds"]` |
| What are the Fabric items called in their workspace? | `[migration.items]`: `bronze = "lh_raw"`, `gold = "wh_dw"` |
| dbt-fabric (Warehouses, T-SQL) or dbt-fabricspark (Lakehouses, Spark SQL)? | `[migration.dbt]`: `adapter = "fabric"` |
| No dbt: pipelines and notebooks build the layers? | `transform = "none"` (then `gold = "warehouse"` or `"lakehouse"`) |
| Their own names for archives or dimension tables? | `[migration.names]`: regular expressions |

Each finding is either fixed in the target design or accepted as a documented exception. Keep that decision
log with the estate's own documents, not in this repository.

Run again after every edit. A key or value the tool does not know is refused, with what it takes.

```bash
uv run ssisbliss migrate-layers --dir /path/to/ssis-repo --tables   # every table with its Fabric table and dbt model
```

## 5. What the mapping gives the dbt project

With `transform = "dbt"` (the default):

- **bronze** is loaded by pipelines, with a Copy activity or Copy job, into a Lakehouse. Each bronze database
  becomes a dbt source: `source('bronze_api', 'customer')`.
- **silver and gold** are dbt models under `models/<layer>/<database or schema>/`. Each model's materialization
  follows from its loads:

| The SSIS load | The dbt model |
|---|---|
| a Slowly Changing Dimension component | a snapshot |
| `MERGE`, or a load filtered on a watermark | `incremental` (`is_incremental()` replaces the watermark) |
| an unchanged copy | `view` |
| anything else | `table` |

- **marts** get a schema of their own in gold: `GOLD_SALES` next to `GOLD` becomes `wh_gold.sales`.
- **control tables** go to `meta`. Watermarks become incremental models, and run logs come from dbt's
  `run_results.json`. Keep in `meta` only what the pipelines still need.
- **export** databases become pipelines that run after `dbt build`.

The dbt-specific findings are `dbt_name_collision` (model names are unique across a whole dbt project) and
`needs_landing` (dbt reads only what is in Fabric, so a silver or gold load that reads a source system needs
that table landed in bronze first).

## 6. Translate, then verify

`ssisbliss migrate-dbt --dir ... --sql ... --out ../estate-dbt` writes the dbt project from the same mapping: a
model or snapshot per table, with its load translated (docs/fabric-migration.md). Start with the `draft` models,
then the `review` ones. Keep the project in its own repository, not in this one. Run `ssisbliss migrate-check`
on the project after every hand edit, and on the old SQL (`--dir` and the database project) to see early what
will not move as it is. Each rule names the Learn page it comes from. Read those pages again when a result
matters, because the Warehouse's surface changes quickly.

To check translated loads without Fabric, see [fabricsim/README.md](../fabricsim/README.md). It runs Fabric's
items as databases in a local SQL Server, runs the dbt project there, and uses `ssisbliss migrate-verify` to
compare every table with an answer key of what the old loads wrote. For your own estate, run the packages on a
test server with synthetic or masked data, then write the key with `ssisbliss migrate-answer --server SERVER
--folder FOLDER --sql ... --out answer.json`. Review its `volatile` columns with the people who know the estate.
These are timestamps and run ids, which a migration cannot reproduce. Add any that are missing with
`--volatile`. Never write a key from production data: the rows land in a file.

## 7. When the evidence is wrong for a pattern, not just for one database

First override it in the config (`[migration.roles]`). If the same pattern will recur in other estates, teach
the tool:

1. Reproduce it in `climb/estatecases.py` (or in a test built with `estatecases.package`), using **made-up
   names**.
2. Change the rule in `src/ssisbliss/ssis/layers.py`:
   - how one statement or data flow is classified: `statement_shape`, `_flow_shape` and the component lists
     at the top of the file
   - the roles: `_roles` and `_mart_check`
   - the checks: `_checks`
   - the dbt plan: `_model` and `_dbt_plan`
3. Add a test in `tests/test_layers.py`, then run `uv run pytest -q` (about 30 s).
4. Add a line to `CHANGELOG.md`, and an entry under "What we are learning" in
   [fabric-migration.md](fabric-migration.md): what the estate showed, in general terms.

`AGENTS.md` has the map of the code and the rules that hold everywhere: one JSON document on stdout, and
read-only commands stay read-only.

## Assumptions to check against Microsoft's and dbt's current documentation

Fabric and its dbt adapters change often. The defaults assume the following; confirm them for the estate's
tenant before relying on them:

- dbt-fabric builds tables in Fabric Warehouses with T-SQL, and dbt-fabricspark builds Delta tables in
  Lakehouses.
- A Warehouse can read a Lakehouse's tables in the same workspace through its SQL analytics endpoint (three-part
  names), so silver models in a Warehouse can read the bronze sources.
- A Fabric SQL database suits the small `meta` store for pipeline control tables.
- On-premises SQL Server tables reach Fabric through pipelines (Copy activity, Copy job) over an on-premises
  data gateway, or through mirroring.
