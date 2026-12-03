# fabricsim: a Fabric workspace on your machine, for checking a migration

A migrated estate is checked here without Fabric. One SQL Server 2022 container (Developer Edition) plays both
sides: the old source systems, as on premises, and the Fabric items, one database each, with Fabric's collation
`Latin1_General_100_BIN2_UTF8`:

| Database | Stands in for | Built by |
|---|---|---|
| `lh_bronze` | a Lakehouse's SQL analytics endpoint | `sim.py load`, as pipelines would: strings `varchar(8000)`, times `datetime2(6)`. With `--delta`, each table is first written as a Delta table in `fabricsim/.lake/lh_bronze/Tables/dbo/` with the types a Copy activity gives, and the endpoint reads it back with the types it gives Delta |
| `wh_silver`, `wh_gold` | Warehouses | dbt Core with dbt-sqlserver, standing in for dbt-fabric |
| `meta` | the SQL database for pipeline control tables | (not needed by the mock: dbt replaces them) |

It shows the collation (case-sensitive comparisons and names), the types the items take, and whether the
translated loads give the rows the old ones gave. It cannot show Fabric's engine: distributed execution, V-Order, or T-SQL that SQL Server accepts and a Warehouse refuses.
For that last one, run `ssisbliss migrate-check` on the dbt project. It checks every model against the Microsoft
Learn pages for the Warehouse's T-SQL surface.

## Run it on the mock estate

Needs Docker and, for `sim.py`, the repository's environment (`uv sync`). Starting the container accepts the
[SQL Server Developer Edition licence](https://www.microsoft.com/en-us/sql-server/sql-server-downloads) (free for
development and test, not for production).

```bash
uv run python fabricsim/sim.py up        # the container on 127.0.0.1,14333; the sa password goes to fabricsim/.local.json
uv run python fabricsim/sim.py load      # source systems, the Fabric items, bronze landed, the archive loaded once
# or bronze through Delta files, as a Copy activity writes them and the SQL endpoint reads them:
# uv run --with deltalake --with pyarrow python fabricsim/sim.py load --delta
uv venv fabricsim/.venv --python 3.12 && uv pip install --python fabricsim/.venv/bin/python -r fabricsim/requirements.txt
eval "$(uv run python fabricsim/sim.py env)"
(cd fabricsim/dbt_mock && DBT_PROFILES_DIR=. ../.venv/bin/dbt build)
uv run python climb/mockestate.py /tmp/estate --lab   # the estate's files, with the lab's database names
uv run ssisbliss migrate-verify --answer lab/mock-answer.json --dir /tmp/estate/mock/ssis --sql /tmp/estate/mock/sql \
    --target 127.0.0.1,14333 --target-user sa --trust-server-certificate
uv run python fabricsim/sim.py down
```

To check a generated translation instead of the hand-written one, write it and build it in place of
`dbt_mock`. Then run the same `migrate-verify`:

```bash
uv run ssisbliss migrate-dbt --dir /tmp/estate/mock/ssis --sql /tmp/estate/mock/sql --map MOCK_DW_ARCHIVE=gold/history \
    --out /tmp/estate-dbt --name mock_estate
(cd /tmp/estate-dbt && DBT_PROFILES_DIR=. "$OLDPWD/fabricsim/.venv/bin/dbt" build --target fabricsim)
```

The hard estate (`--hard`) adds MART_OPS, whose procedures use hints, a recursive CTE, a cursor, `TRY/CATCH`, a batch
id, `PIVOT`, `FOR XML PATH` and `sp_executesql`. It has its own answer key and no hand-written translation:

```bash
uv run python fabricsim/sim.py load --hard
uv run python climb/mockestate.py /tmp/hard --lab --hard
uv run ssisbliss migrate-dbt --dir /tmp/hard/mock/ssis --sql /tmp/hard/mock/sql --map MOCK_DW_ARCHIVE=gold/history \
    --out /tmp/hard-dbt --name mock_hard
(cd /tmp/hard-dbt && DBT_PROFILES_DIR=. "$OLDPWD/fabricsim/.venv/bin/dbt" build --target fabricsim)
uv run ssisbliss migrate-verify --answer lab/mock-hard-answer.json --dir /tmp/hard/mock/ssis --sql /tmp/hard/mock/sql \
    --map MOCK_DW_ARCHIVE=gold/history --target 127.0.0.1,14333 --target-user sa --trust-server-certificate
```

`lab/mock-answer.json` is the answer key: every table the old packages wrote, from running them on real SSIS
(`lab/lab.py mock`). `dbt_mock/` is the estate translated to dbt by hand. It is the reference a generated
translation will be measured against.

On a Mac whose Homebrew is not at `/opt/homebrew`, the ODBC driver cannot find its libraries. `sim.py env` sets
`ODBCSYSINI` and `DYLD_LIBRARY_PATH` for that, and `sim.py` sets them for itself.

## A public estate written by someone else

`scripts/fetch-wwi.sh` fetches Microsoft's Wide World Importers sample (MIT) into `estates/wwi/`, which git ignores:
the daily ETL package, the source and warehouse database projects (one folder per database under `sql/`), and
both databases as backups. Sources come from a pinned commit, and the backups are checked against their SHA-256.

```bash
scripts/fetch-wwi.sh
uv run ssisbliss migrate-layers --dir estates/wwi/wwi-ssis/wwi-ssis --sql estates/wwi/sql --tables
```
