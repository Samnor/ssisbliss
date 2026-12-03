#!/usr/bin/env python3
"""A local stand-in for a Fabric workspace, for checking a migrated estate without Fabric.

One SQL Server 2022 container (Developer Edition) plays both sides:
  - the old estate's source systems, as they are on premises (the server's own collation);
  - the Fabric items, one database each, with Fabric's collation Latin1_General_100_BIN2_UTF8:
      lh_bronze  a Lakehouse's SQL analytics endpoint: what pipelines land, with the types Delta gives
                 (strings varchar(8000), timestamps datetime2(6))
      wh_silver, wh_gold   Warehouses, built by dbt (dbt-sqlserver standing in for dbt-fabric)
      meta       the SQL database for pipeline control tables

What it cannot show: Fabric's engine (distributed execution, V-Order). With load --delta, bronze goes through
real Delta tables (delta-rs) on the way, as a Copy activity writes them and the SQL endpoint reads them. What it does show: the
collation (case-sensitive comparisons, sort order), the types a Lakehouse and a Warehouse take, and whether the
translated loads give the rows the old ones gave (ssisbliss migrate-verify, against an answer key).

    python fabricsim/sim.py up          start the container (accepts the SQL Server Developer EULA)
    python fabricsim/sim.py load        the mock estate's sources, and pipelines landing them in lh_bronze
    python fabricsim/sim.py load --delta   the same, landed as Delta tables (fabricsim/.lake) that the SQL
                                           endpoint reads (needs deltalake and pyarrow: uv run --with ...)
    python fabricsim/sim.py env         shell exports for dbt and ssisbliss (eval "$(python fabricsim/sim.py env)")
    python fabricsim/sim.py sql "Q"     run T-SQL
    python fabricsim/sim.py down        remove the container

The sa password is generated on first use and kept in fabricsim/.local.json (gitignored)."""
from __future__ import annotations

import csv
import io
import json
import os
import secrets
import shutil
import string
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
LOCAL = HERE / ".local.json"
LAKE = HERE / ".lake"                  # the Lakehouses' files: <item>/Tables/<schema>/<table>, as OneLake has them
CONTAINER = "ssisbliss-fabricsim"
IMAGE = "mcr.microsoft.com/mssql/server:2022-latest"
PORT = int(os.environ.get("FABRICSIM_PORT", "14333"))
FABRIC = "Latin1_General_100_BIN2_UTF8"
ITEMS = ("lh_bronze", "wh_silver", "wh_gold", "meta")


def settings() -> dict:
    if LOCAL.exists():
        return json.loads(LOCAL.read_text())
    alphabet = string.ascii_letters + string.digits
    s = {"password": "Sim-" + "".join(secrets.choice(alphabet) for _ in range(20)) + "9a!"}
    LOCAL.write_text(json.dumps(s))
    LOCAL.chmod(0o600)
    return s


def odbc_env() -> dict[str, str]:
    """ODBC settings for a Homebrew that is not at /opt/homebrew: an odbcinst.ini naming the driver where it is."""
    env = {}
    try:
        prefix = Path(subprocess.run(["brew", "--prefix"], capture_output=True, text=True, check=True).stdout.strip())
    except (OSError, subprocess.CalledProcessError):
        return env
    lib = next(iter(sorted(prefix.glob("lib/libmsodbcsql.18*.dylib"))), None)
    if lib is None:
        return env
    ini = HERE / ".odbc" / "odbcinst.ini"
    ini.parent.mkdir(exist_ok=True)
    ini.write_text(f"[ODBC Driver 18 for SQL Server]\nDescription=Microsoft ODBC Driver 18 for SQL Server\nDriver={lib}\n")
    env["ODBCSYSINI"] = str(ini.parent)
    if prefix != Path("/opt/homebrew"):
        # unixODBC for pyodbc, OpenSSL for the driver's TLS (it dlopens by path, so only DYLD_LIBRARY_PATH reaches it)
        env["DYLD_LIBRARY_PATH"] = ":".join(str(prefix / "opt" / x / "lib") for x in ("unixodbc", "openssl@3"))
    return env


def connect(db: str = "master"):
    import pyodbc
    return pyodbc.connect(f"DRIVER={{ODBC Driver 18 for SQL Server}};SERVER=127.0.0.1,{PORT};DATABASE={db};UID=sa;"
                          f"PWD={settings()['password']};TrustServerCertificate=yes;APP=ssisbliss-fabricsim",
                          autocommit=True)


def batch(cur, sql: str) -> None:
    cur.execute(sql)
    while cur.nextset():
        pass


# ------------------------------------------------------------------------------------- container --

def cmd_up() -> None:
    running = subprocess.run(["docker", "ps", "-a", "--filter", f"name=^{CONTAINER}$", "--format", "{{.Status}}"],
                             capture_output=True, text=True, check=True).stdout.strip()
    if running.startswith("Up"):
        print(f"{CONTAINER} is running on 127.0.0.1,{PORT}")
        return
    if running:
        subprocess.run(["docker", "start", CONTAINER], check=True, capture_output=True)
    else:
        subprocess.run(["docker", "run", "-d", "--name", CONTAINER, "--platform", "linux/amd64",
                        "-e", "ACCEPT_EULA=Y", "-e", "MSSQL_PID=Developer",
                        "-e", f"MSSQL_SA_PASSWORD={settings()['password']}",
                        "-p", f"127.0.0.1:{PORT}:1433", IMAGE], check=True, capture_output=True)
    for _ in range(90):
        try:
            connect().cursor().execute("SELECT 1").fetchone()
            print(f"{CONTAINER} is up on 127.0.0.1,{PORT}")
            return
        except Exception:   # noqa: BLE001 - not ready yet
            time.sleep(2)
    sys.exit(f"{CONTAINER} did not answer on 127.0.0.1,{PORT}: docker logs {CONTAINER}")


def cmd_down() -> None:
    subprocess.run(["docker", "rm", "-f", CONTAINER], check=False)


def cmd_env() -> None:
    env = {**odbc_env(), "FABRICSIM_SERVER": f"127.0.0.1,{PORT}", "FABRICSIM_PORT": str(PORT),
           "FABRICSIM_PASSWORD": settings()["password"], "SSISBLISS_SQL_PASSWORD": settings()["password"]}
    print("\n".join(f"export {k}='{v}'" for k, v in env.items()))


def cmd_sql(query: str) -> None:
    cur = connect().cursor()
    cur.execute(query)
    while True:
        if cur.description:
            print("\t".join(c[0] for c in cur.description))
            for row in cur.fetchall():
                print("\t".join("NULL" if v is None else str(v) for v in row))
        if not cur.nextset():
            break


# ---------------------------------------------------------------------------- the estate, landed --

def lakehouse_type(defn: str) -> str:
    """The type a column gets in a Lakehouse when a Copy activity lands it as Delta, as the SQL analytics
    endpoint shows it (Microsoft Learn, Fabric data types: string -> varchar(8000), timestamp -> datetime2(6))."""
    t = defn.split()[1].lower()
    base = t.split("(")[0]
    if base in ("char", "varchar", "nchar", "nvarchar", "text", "ntext", "uniqueidentifier", "xml"):
        return f"varchar(8000) COLLATE {FABRIC}"
    if base in ("datetime", "datetime2", "smalldatetime", "datetimeoffset"):
        return "datetime2(6)"
    if base == "money":
        return "decimal(19,4)"
    if base == "tinyint":
        return "smallint"
    return t


# ------------------------------------------------------------------------------- bronze, as Delta --
# A Copy activity writes a SQL Server table to a Lakehouse as Delta, and the SQL analytics endpoint reads Delta's
# types back as SQL types. Two maps, as Microsoft Learn gives them (Copy activity: SQL Server and Lakehouse
# connectors; Fabric data types: the SQL analytics endpoint).

def delta_type(defn: str):
    """The Delta (Arrow) type a Copy activity writes for a SQL Server column."""
    import pyarrow as pa
    t = defn.split()[1].lower()
    base, args = t.split("(")[0], [a for a in t.partition("(")[2].rstrip(")").split(",") if a]
    if base in ("bigint",):
        return pa.int64()
    if base == "int":
        return pa.int32()
    if base in ("smallint", "tinyint"):            # Delta's byte is signed: a tinyint needs a short
        return pa.int16()
    if base == "bit":
        return pa.bool_()
    if base in ("decimal", "numeric"):
        return pa.decimal128(int(args[0]), int(args[1]) if len(args) > 1 else 0)
    if base == "money":
        return pa.decimal128(19, 4)
    if base == "smallmoney":
        return pa.decimal128(10, 4)
    if base == "float":
        return pa.float64()
    if base == "real":
        return pa.float32()
    if base == "date":
        return pa.date32()
    if base in ("datetime", "datetime2", "smalldatetime", "datetimeoffset"):
        return pa.timestamp("us", tz="UTC")       # Delta keeps microseconds, as UTC
    if base in ("binary", "varbinary", "image", "rowversion", "timestamp"):
        return pa.binary()
    return pa.string()                             # char, varchar, nchar, nvarchar, text, xml, uniqueidentifier, time


def endpoint_type(t) -> str:
    """The type the SQL analytics endpoint gives a Delta column."""
    import pyarrow as pa
    if pa.types.is_string(t) or pa.types.is_large_string(t):
        return f"varchar(8000) COLLATE {FABRIC}"
    if pa.types.is_timestamp(t):
        return "datetime2(6)"
    if pa.types.is_decimal(t):
        return f"decimal({t.precision},{t.scale})"
    if pa.types.is_binary(t) or pa.types.is_large_binary(t):
        return "varbinary(8000)"
    for check, sql in ((pa.types.is_int64, "bigint"), (pa.types.is_int32, "int"), (pa.types.is_int16, "smallint"),
                       (pa.types.is_int8, "smallint"), (pa.types.is_boolean, "bit"), (pa.types.is_float64, "float"),
                       (pa.types.is_float32, "real"), (pa.types.is_date32, "date")):
        if check(t):
            return sql
    raise ValueError(f"no endpoint type for the Delta type {t}")


def land_delta(cur, item: str, table: str, defs: list[str], select: str) -> Path:
    """A Copy activity: the rows of a SELECT written as a Delta table in the Lakehouse's files."""
    import pyarrow as pa
    from datetime import timezone
    from deltalake import write_deltalake
    schema = pa.schema([pa.field(d.split()[0], delta_type(d)) for d in defs])
    rows = cur.execute(select).fetchall()
    cols = list(zip(*rows, strict=True)) if rows else [[] for _ in defs]
    arrays = []
    for f, values in zip(schema, cols, strict=True):
        if pa.types.is_timestamp(f.type):
            values = [v.replace(tzinfo=timezone.utc) if v is not None and v.tzinfo is None else v for v in values]
        elif pa.types.is_string(f.type):
            values = [None if v is None else str(v) for v in values]
        arrays.append(pa.array(values, type=f.type))
    schema_name, name = table.split(".")
    path = LAKE / item / "Tables" / schema_name / name
    write_deltalake(str(path), pa.Table.from_arrays(arrays, schema=schema), mode="overwrite")
    return path


def endpoint_sync(db_cur, path: Path, table: str) -> int:
    """The SQL analytics endpoint: a Delta table as a table of the item, with the endpoint's types."""
    import warnings

    from deltalake import DeltaTable
    with warnings.catch_warnings():          # to_pyarrow_table's engine is deprecated; it reads plain tables right
        warnings.simplefilter("ignore", DeprecationWarning)
        data = DeltaTable(str(path)).to_pyarrow_table()
    cols = ", ".join(f"[{f.name}] {endpoint_type(f.type)} NULL" for f in data.schema)
    batch(db_cur, f"IF OBJECT_ID(N'{table}') IS NOT NULL DROP TABLE {table}; CREATE TABLE {table} ({cols})")
    rows = [tuple(v.replace(tzinfo=None) if hasattr(v, "tzinfo") and v.tzinfo is not None else v for v in r.values())
            for r in data.to_pylist()]
    if rows:
        db_cur.fast_executemany = True
        db_cur.executemany(f"INSERT INTO {table} VALUES ({', '.join('?' * len(data.schema))})", rows)
    return len(rows)


def cmd_load(delta: bool = False, hard: bool = False) -> None:
    """The mock estate's source systems (as on premises), the Fabric items, and what the pipelines land in
    lh_bronze: each source table the old landing loads copied, and the price file."""
    sys.path.insert(0, str(ROOT / "climb"))
    import mockestate as m
    names = m.LAB_HARD if hard else m.LAB
    work = Path(tempfile.mkdtemp())
    base = m.build(work, names)
    spec = json.loads((base / "spec.json").read_text(encoding="utf-8"))
    cur = connect().cursor()
    sources = [names["ERP"], names["CRM"], names["ARC"]]
    for db in [*sources, *ITEMS]:
        collate = f" COLLATE {FABRIC}" if db in ITEMS else ""
        batch(cur, f"IF DB_ID(N'{db}') IS NOT NULL BEGIN ALTER DATABASE [{db}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
                   f"DROP DATABASE [{db}]; END; CREATE DATABASE [{db}]{collate};")
    for db in sources:
        db_cur = connect(db).cursor()
        for f in sorted((base / "sql" / db / "Tables").glob("*.sql")):
            batch(db_cur, f.read_text(encoding="utf-8"))
        batch(cur, (base / "seed" / f"{db}.sql").read_text(encoding="utf-8"))

    # the pipelines: every table the landing database loads from a source system, copied as it is
    bronze = connect("lh_bronze").cursor()
    landed = []
    if delta:
        shutil.rmtree(LAKE / "lh_bronze", ignore_errors=True)
    for table, defs in spec["databases"][names["LND"]]["tables"].items():
        origin = next((s for s in sources if table in spec["databases"][s]["tables"]), None)
        if origin is None:
            continue
        cols = [d.split()[0] for d in defs]
        src = spec["databases"][origin]["tables"][table]
        select = f"SELECT {', '.join(f'[{c}]' for c in cols)} FROM [{origin}].{table}"
        if delta:
            src_by_name = {d.split()[0]: d for d in src}
            endpoint_sync(bronze, land_delta(cur, "lh_bronze", table, [src_by_name[c] for c in cols], select), table)
        else:
            batch(bronze, f"CREATE TABLE {table} (" + ", ".join(f"[{d.split()[0]}] {lakehouse_type(d)} NULL"
                                                                 for d in src) + ")")
            batch(bronze, f"INSERT INTO {table} ({', '.join(f'[{c}]' for c in cols)}) {select}")
        landed.append(table)
    # the price file, landed raw (as the Copy activity reads text) and typed
    rows = list(csv.reader(io.StringIO((base / "files" / "prices.csv").read_text(encoding="utf-8")), delimiter=";"))
    raw = ["Sku varchar(30)", "Price varchar(20)", "ValidFrom varchar(20)"]
    if delta:
        batch(cur, "IF OBJECT_ID(N'tempdb..##prices') IS NOT NULL DROP TABLE ##prices; "
                   "CREATE TABLE ##prices (Sku varchar(30), Price varchar(20), ValidFrom varchar(20))")
        cur.executemany("INSERT INTO ##prices VALUES (?, ?, ?)", rows[1:])
        endpoint_sync(bronze, land_delta(cur, "lh_bronze", "dbo.PriceRaw", raw,
                                         "SELECT Sku, Price, ValidFrom FROM ##prices"), "dbo.PriceRaw")
        typed = ["Sku varchar(30)", "Price decimal(19,4)", "ValidFrom date"]
        endpoint_sync(bronze, land_delta(cur, "lh_bronze", "dbo.Price", typed,
                                         "SELECT Sku, CAST(Price AS decimal(19,4)), CAST(ValidFrom AS date) FROM ##prices"),
                      "dbo.Price")
    else:
        batch(bronze, f"CREATE TABLE dbo.PriceRaw (Sku varchar(8000) COLLATE {FABRIC} NULL, Price varchar(8000) COLLATE "
                      f"{FABRIC} NULL, ValidFrom varchar(8000) COLLATE {FABRIC} NULL)")
        bronze.executemany("INSERT INTO dbo.PriceRaw VALUES (?, ?, ?)", rows[1:])
        batch(bronze, "SELECT Sku, CAST(Price AS decimal(19,4)) AS Price, CAST(ValidFrom AS date) AS ValidFrom "
                      "INTO dbo.Price FROM dbo.PriceRaw")
    landed += ["dbo.PriceRaw", "dbo.Price"]
    # an archive is loaded once into gold, as the mapping decides (--map ...=gold/history)
    gold = connect("wh_gold").cursor()
    batch(gold, "CREATE SCHEMA history")
    arc = spec["databases"][names["ARC"]]["tables"]["dbo.FactSalesHistory"]
    batch(gold, "CREATE TABLE history.FactSalesHistory (" + ", ".join(
        f"[{d.split()[0]}] {lakehouse_type(d).replace('varchar(8000)', 'varchar(30)')} NULL" for d in arc) + ")")
    batch(gold, f"INSERT INTO history.FactSalesHistory SELECT * FROM [{names['ARC']}].dbo.FactSalesHistory")
    shutil.rmtree(work, ignore_errors=True)
    print(f"load: sources {', '.join(sources)}; items {', '.join(ITEMS)} ({FABRIC}); lh_bronze: {len(landed)} tables "
          f"({', '.join(t.split('.')[1] for t in landed)})"
          + (f" as Delta in {LAKE / 'lh_bronze'}, read by the SQL endpoint" if delta else "")
          + "; wh_gold.history.FactSalesHistory loaded once")


if __name__ == "__main__":
    # the loader reads the library path when a process starts: start again with it
    missing = {k: v for k, v in odbc_env().items() if os.environ.get(k) != v}
    if missing:
        os.execve(sys.executable, [sys.executable, *sys.argv], {**os.environ, **missing})
    if len(sys.argv) < 2 or sys.argv[1] not in ("up", "down", "env", "sql", "load"):
        sys.exit(__doc__)
    {"up": cmd_up, "down": cmd_down, "env": cmd_env, "load": lambda: cmd_load("--delta" in sys.argv, "--hard" in sys.argv),
     "sql": lambda: cmd_sql(sys.argv[2])}[sys.argv[1]]()
