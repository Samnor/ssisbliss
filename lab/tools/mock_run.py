"""The mock estate on the lab host, in two steps (mock-estate.ps1 runs them around the package build):

  mock_run.py setup   create the databases from spec.json, the database project (sql/) and the seed data
  mock_run.py run     deploy the .ispac files to the catalog folder MOCK, run the packages in load order, and
                      write answer.json: every execution's outcome and the contents of every table the
                      packages write, the answer key for a migrated estate

Only the standard library and pyodbc (from the lab's tools venv)."""
import hashlib
import json
import sys
import time
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pyodbc

MOCK = Path(r"C:\lab\mock")
SERVER = "localhost,14331"
FOLDER = "MOCK"
LARGE = 1000           # rows; a larger table is kept as a hash of its rows (a generated date dimension)
SPEC = json.loads((MOCK / "spec.json").read_text(encoding="utf-8"))


def connect(db: str = "master") -> pyodbc.Connection:
    driver = sorted(d for d in pyodbc.drivers() if d.startswith("ODBC Driver") and "SQL Server" in d)[-1]
    return pyodbc.connect(f"DRIVER={{{driver}}};SERVER={SERVER};DATABASE={db};Trusted_Connection=yes;"
                          "TrustServerCertificate=yes;APP=ssisbliss-mock", autocommit=True)


def batch(cur, sql: str) -> None:
    cur.execute(sql)
    while cur.nextset():
        pass


def setup() -> None:
    cur = connect().cursor()
    for db in SPEC["databases"]:
        batch(cur, f"IF DB_ID(N'{db}') IS NOT NULL BEGIN ALTER DATABASE [{db}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
                   f"DROP DATABASE [{db}]; END; CREATE DATABASE [{db}];")
        db_cur = connect(db).cursor()
        for kind in ("Tables", "Procedures"):
            for f in sorted((MOCK / "sql" / db / kind).glob("*.sql")):
                batch(db_cur, f.read_text(encoding="utf-8"))
    for f in sorted((MOCK / "seed").glob("*.sql")):
        batch(cur, f.read_text(encoding="utf-8"))
    for db in SPEC.get("read_only", []):
        batch(cur, f"ALTER DATABASE [{db}] SET READ_ONLY WITH ROLLBACK IMMEDIATE;")
    print(f"setup: {len(SPEC['databases'])} databases")


def load_order() -> list[tuple[str, str]]:
    """Projects in the spec's order (sources first). In a project with master packages (only Execute Package
    tasks), the masters run; otherwise every package, in the spec's order."""
    out = []
    for project, pkgs in SPEC["projects"].items():
        masters = [p for p, s in pkgs.items() if s["tasks"] and all(t[0] == "exec" for t in s["tasks"])]
        out += [(project, p) for p in (masters or list(pkgs))]
    return out


def execute(cur, project: str, package: str) -> dict:
    cur.execute("""SET NOCOUNT ON; DECLARE @id bigint;
        EXEC SSISDB.catalog.create_execution @folder_name = ?, @project_name = ?, @package_name = ?,
             @use32bitruntime = 0, @execution_id = @id OUTPUT;
        EXEC SSISDB.catalog.set_execution_parameter_value @id, @object_type = 50, @parameter_name = N'SYNCHRONIZED',
             @parameter_value = 1;
        EXEC SSISDB.catalog.start_execution @id;
        SELECT @id""", FOLDER, project, f"{package}.dtsx")
    while cur.description is None and cur.nextset():
        pass
    eid = int(cur.fetchone()[0])
    status = cur.execute("SELECT status FROM SSISDB.catalog.executions WHERE execution_id = ?", eid).fetchone()[0]
    errors = [r[0][:400] for r in cur.execute(
        "SELECT TOP 5 message FROM SSISDB.catalog.event_messages WHERE operation_id = ? AND message_type = 120 "
        "ORDER BY event_message_id", eid).fetchall()]
    return {"project": project, "package": package, "execution_id": eid,
            "status": {7: "succeeded", 4: "failed", 6: "ended unexpectedly", 3: "canceled"}.get(status, str(status)),
            "errors": errors}


def value(v):
    if isinstance(v, Decimal):
        return format(v, "f")
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray)):
        return v.hex()
    if isinstance(v, bool):
        return int(v)
    if v is not None and not isinstance(v, (int, float, str)):
        return str(v)
    return v


def contents(db: str, table: str) -> dict:
    """The table's rows, sorted, as text where a driver would round: date and time types as SQL Server writes
    them (style 121, all seven fractional digits of a datetime2(7))."""
    cur = connect(db).cursor()
    cols = cur.execute("SELECT c.name, t.name FROM sys.columns c JOIN sys.types t ON t.user_type_id = c.user_type_id "
                       "WHERE c.object_id = OBJECT_ID(?) ORDER BY c.column_id", table).fetchall()
    volatile = SPEC.get("volatile", {}).get(f"{db}.{table}", [])
    kept = [(c, t) for c, t in cols if c not in volatile]
    select = ", ".join(f"CONVERT(varchar(40), [{c}], 121)" if t in ("datetime", "datetime2", "smalldatetime", "time",
                                                                    "datetimeoffset") else f"[{c}]" for c, t in kept)
    order = ", ".join(str(i) for i in range(1, len(kept) + 1))
    rows = [[value(v) for v in r] for r in cur.execute(f"SELECT {select} FROM {table} ORDER BY {order}").fetchall()]
    out = {"columns": [c for c, _ in kept], "types": [t for _, t in kept], "volatile": volatile}
    if len(rows) > LARGE:
        return {**out, "count": len(rows), "sha256": hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode()).hexdigest()}
    return {**out, "count": len(rows), "rows": rows}


def dump(answer: dict) -> str:
    """JSON with one row per line, so a later run's differences read as a diff."""
    def enc(o, ind: int) -> str:
        pad = " " * ind
        if isinstance(o, dict) and o:
            return "{\n" + ",\n".join(f"{pad} {json.dumps(k, ensure_ascii=False)}: {enc(v, ind + 1)}"
                                       for k, v in o.items()) + "\n" + pad + "}"
        if isinstance(o, list) and o and all(isinstance(x, (list, dict)) for x in o):
            return "[\n" + ",\n".join(pad + " " + json.dumps(x, ensure_ascii=False) for x in o) + "\n" + pad + "]"
        return json.dumps(o, ensure_ascii=False)
    return enc(answer, 0) + "\n"


def run() -> None:
    cur = connect("SSISDB").cursor()
    batch(cur, f"IF NOT EXISTS (SELECT 1 FROM catalog.folders WHERE name = N'{FOLDER}') "
               f"EXEC catalog.create_folder @folder_name = N'{FOLDER}';")
    for project in SPEC["projects"]:
        data = (MOCK / "ispac" / f"{project}.ispac").read_bytes()
        cur.execute("SET NOCOUNT ON; DECLARE @op bigint; EXEC catalog.deploy_project @folder_name = ?, @project_name = ?, "
                    "@project_stream = ?, @operation_id = @op OUTPUT; SELECT @op", FOLDER, project, data)
        while cur.description is None and cur.nextset():
            pass
    executions = []
    for project, package in load_order():
        t = time.perf_counter()
        e = execute(cur, project, package)
        e["seconds"] = round(time.perf_counter() - t, 1)
        executions.append(e)
        print(f"{e['status']:>10}  {project}/{package}  {e['seconds']} s" + (f"  {e['errors'][0][:200]}" if e["errors"] else ""))
    server = connect().cursor().execute(
        "SELECT CAST(SERVERPROPERTY('ProductVersion') AS nvarchar(50)), CAST(SERVERPROPERTY('Collation') AS nvarchar(100))"
    ).fetchone()
    sources = set(SPEC["sources"])          # seeded, never written: their row counts are enough
    tables = {}
    for db, spec in SPEC["databases"].items():
        for table in spec["tables"]:
            got = contents(db, table)
            tables[f"{db}.{table}"] = {"count": got["count"]} if db in sources else got
    answer = {"server": {"version": server[0], "collation": server[1]}, "run_at": datetime.now().isoformat(timespec="seconds"),
              "executions": executions, "tables": tables}
    (MOCK / "answer.json").write_text(dump(answer), encoding="utf-8")
    failed = [f"{e['project']}/{e['package']}" for e in executions if e["status"] != "succeeded"]
    print(f"run: {len(executions) - len(failed)} of {len(executions)} executions succeeded"
          + (f"; failed: {', '.join(failed)}" if failed else ""))


if __name__ == "__main__":
    {"setup": setup, "run": run}[sys.argv[1]]()
