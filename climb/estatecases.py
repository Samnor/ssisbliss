"""An estate with more layers than a medallion, for `ssisbliss migrate-layers`: the lab's shape (lab/seed/estate.json)
with packages that move data the way real estates do, one SSIS project per database.

  ERP           source system: read, never written
  BRONZE_API    landing: copies from ERP, a flat file fed by a Python script
  BRONZE        copies: BRONZE_API's tables unchanged, and Product straight from ERP
  SILVER        cleansing: lookups and derived columns, joins and filters; Ledger straight from ERP
  GOLD          dimensional: an SCD dimension, a MERGE fact; Dim_Product reads BRONZE (skips silver)
  GOLD_SALES    mart: aggregates from GOLD
  GOLD_FINANCE  mart: aggregates from GOLD; Budget reads SILVER (bypasses the core) and GOLD_ARCHIVE
  GOLD_ARCHIVE  read-only history: read, never written
  OUTBOUND      export: a copy of a mart, written out to a flat file
  CONTROL       LoadLog rows from every package, a watermark the landing loads read
  AUDIT         row counts

`RENAMED` is the same estate under other names, none of which says its role (no BRONZE, GOLD, Dim, Fact, Log):
the roles must come from what the packages do.
"""
from __future__ import annotations

import uuid
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

DEFAULT = {db: db for db in ("ERP", "BRONZE_API", "BRONZE", "SILVER", "GOLD", "GOLD_SALES", "GOLD_FINANCE",
                             "GOLD_ARCHIVE", "OUTBOUND", "CONTROL", "AUDIT")} | {
    "DimCustomer": "DimCustomer", "DimProduct": "DimProduct", "FactSalesOrder": "FactSalesOrder",
    "FactLedger": "FactLedger", "LoadLog": "LoadLog", "Watermark": "Watermark"}

RENAMED = {"ERP": "AFFAR", "BRONZE_API": "LAND", "BRONZE": "STG", "SILVER": "ODS", "GOLD": "DWH",
           "GOLD_SALES": "DWH_FORSALJNING", "GOLD_FINANCE": "DWH_EKONOMI", "GOLD_ARCHIVE": "DWH_ARKIV",
           "OUTBOUND": "UT", "CONTROL": "ETL", "AUDIT": "KVALITET",
           "DimCustomer": "Kund", "DimProduct": "Produkt", "FactSalesOrder": "Order", "FactLedger": "Huvudbok",
           "LoadLog": "Korning", "Watermark": "Senast"}

# what each database's role and Fabric layer should be (by the DEFAULT names)
EXPECTED = {"ERP": ("source", "source"), "BRONZE_API": ("landing", "bronze"), "BRONZE": ("copy", "bronze"),
            "SILVER": ("cleansing", "silver"), "GOLD": ("dimensional", "gold"), "GOLD_SALES": ("mart", "gold"),
            "GOLD_FINANCE": ("mart", "gold"), "GOLD_ARCHIVE": ("archive", "archive"),
            "OUTBOUND": ("export", "serving"), "CONTROL": ("control", "meta"), "AUDIT": ("control", "meta")}


def _id(text: str) -> str:
    return "{" + str(uuid.uuid5(uuid.NAMESPACE_URL, text)).upper() + "}"


def _cm(db: str) -> str:
    return (f'<DTS:ConnectionManager DTS:refId="Package.ConnectionManagers[{db}]" DTS:ObjectName="{db}" '
            f'DTS:DTSID="{_id(db)}" DTS:CreationName="OLEDB"><DTS:ObjectData><DTS:ConnectionManager '
            f'DTS:ConnectionString="Data Source=localhost;Initial Catalog={db};Provider=MSOLEDBSQL;'
            f'Integrated Security=SSPI;" /></DTS:ObjectData></DTS:ConnectionManager>')


def _file_cm(name: str) -> str:
    return (f'<DTS:ConnectionManager DTS:refId="Package.ConnectionManagers[{name}]" DTS:ObjectName="{name}" '
            f'DTS:DTSID="{_id(name)}" DTS:CreationName="FLATFILE"><DTS:ObjectData><DTS:ConnectionManager '
            f'DTS:ConnectionString="C:\\data\\{name}.csv" /></DTS:ObjectData></DTS:ConnectionManager>')


def _component(flow: str, i: int, comp: tuple) -> str:
    cls, db, table = comp[0], comp[1] if len(comp) > 1 else None, comp[2] if len(comp) > 2 else None
    name = f"{cls.split('.')[-1]} {i}"
    props = ""
    if table and cls.endswith(("Source", "Destination")) and "FlatFile" not in cls:
        props = f'<property name="AccessMode">0</property><property name="OpenRowset">{escape(table)}</property>'
    elif table:   # a lookup's reference query
        props = f'<property name="SqlCommand">{escape(table)}</property>'
    conn = ""
    if db:
        conn = (f'<connections><connection refId="Package\\{flow}\\{name}.Connections[Connection]" name="Connection" '
                f'connectionManagerID="Package.ConnectionManagers[{db}]" '
                f'connectionManagerRefId="Package.ConnectionManagers[{db}]" /></connections>')
    return (f'<component refId="Package\\{flow}\\{name}" componentClassID="{cls}" name="{name}">'
            f'<properties>{props}</properties>{conn}</component>')


def package(name: str, tasks: list[tuple]) -> bytes:
    """tasks: ("sql", DB, statement), ("flow", [(class, DB, table)...]), ("process", command), ("script",)."""
    dbs, files, body = [], [], []
    for i, t in enumerate(tasks, 1):
        kind = t[0]
        if kind == "sql":
            dbs.append(t[1])
            body.append(f'<DTS:Executable DTS:refId="Package\\SQL {i}" DTS:ExecutableType="Microsoft.ExecuteSQLTask" '
                        f'DTS:ObjectName="SQL {i}"><DTS:ObjectData><SQLTask:SqlTaskData '
                        f'xmlns:SQLTask="www.microsoft.com/sqlserver/dts/tasks/sqltask" SQLTask:Connection="{_id(t[1])}" '
                        f'SQLTask:SqlStatementSource={quoteattr(t[2])} /></DTS:ObjectData></DTS:Executable>')
        elif kind == "flow":
            flow = f"Flow {i}"
            for c in t[1]:
                if len(c) > 1 and c[1]:
                    (files if c[0].startswith("Microsoft.FlatFile") else dbs).append(c[1])
            comps = "".join(_component(flow, j, c) for j, c in enumerate(t[1], 1))
            body.append(f'<DTS:Executable DTS:refId="Package\\{flow}" DTS:ExecutableType="Microsoft.Pipeline" '
                        f'DTS:ObjectName="{flow}"><DTS:ObjectData><pipeline version="1"><components>{comps}'
                        f'</components></pipeline></DTS:ObjectData></DTS:Executable>')
        elif kind == "process":
            body.append(f'<DTS:Executable DTS:refId="Package\\Run {i}" DTS:ExecutableType="Microsoft.ExecuteProcess" '
                        f'DTS:ObjectName="Run {i}"><DTS:ObjectData><ExecuteProcessData Executable="python.exe" '
                        f'Arguments={quoteattr(t[1])} /></DTS:ObjectData></DTS:Executable>')
        elif kind == "script":
            body.append(f'<DTS:Executable DTS:refId="Package\\Script {i}" DTS:ExecutableType="Microsoft.ScriptTask" '
                        f'DTS:ObjectName="Script {i}" />')
    cms = "".join(_cm(d) for d in dict.fromkeys(dbs)) + "".join(_file_cm(f) for f in dict.fromkeys(files))
    return f"""<?xml version="1.0"?>
<DTS:Executable xmlns:DTS="www.microsoft.com/SqlServer/Dts" DTS:refId="Package" DTS:ExecutableType="Microsoft.Package"
  DTS:ObjectName="{name}" DTS:DTSID="{_id(name)}" DTS:ProtectionLevel="0">
  <DTS:ConnectionManagers>{cms}</DTS:ConnectionManagers>
  <DTS:Executables>{''.join(body)}</DTS:Executables>
</DTS:Executable>
""".encode()


def projects(n: dict[str, str] = DEFAULT) -> dict[str, dict[str, list[tuple]]]:
    """project (= its database) -> package name -> tasks."""
    ERP, API, BR, SI, GO = n["ERP"], n["BRONZE_API"], n["BRONZE"], n["SILVER"], n["GOLD"]
    SA, FI, AR, OUT, CTL, AUD = n["GOLD_SALES"], n["GOLD_FINANCE"], n["GOLD_ARCHIVE"], n["OUTBOUND"], n["CONTROL"], n["AUDIT"]
    DC, DP, FS, FL, LOG, WM = (n["DimCustomer"], n["DimProduct"], n["FactSalesOrder"], n["FactLedger"], n["LoadLog"],
                               n["Watermark"])
    src, dst = "Microsoft.OLEDBSource", "Microsoft.OLEDBDestination"

    def log(pkg: str) -> tuple:
        return ("sql", CTL, f"INSERT INTO dbo.{LOG} (Package, RowsLoaded) VALUES (N'{pkg}', 0)")

    return {
        API: {
            "Load_Customer": [("sql", API, "TRUNCATE TABLE dbo.Customer"),
                              ("flow", [(src, ERP, "[dbo].[Customer]"), (dst, API, "[dbo].[Customer]")]),
                              log("Load_Customer")],
            "Load_SalesOrder": [("sql", API, f"INSERT INTO dbo.SalesOrder (Id, CustomerId, Amount, OrderDate) "
                                             f"SELECT Id, CustomerId, Amount, OrderDate FROM {ERP}.dbo.SalesOrder "
                                             f"WHERE OrderDate > (SELECT LastLoaded FROM {CTL}.dbo.{WM} WHERE Tbl = 'SalesOrder')"),
                                ("sql", CTL, f"UPDATE dbo.{WM} SET LastLoaded = GETDATE() WHERE Tbl = 'SalesOrder'"),
                                log("Load_SalesOrder")],
            "Fetch_Prices": [("process", "fetch_prices.py --out C:\\data\\Prices.csv"),
                             ("flow", [("Microsoft.FlatFileSource", "Prices"), (dst, API, "[dbo].[PriceRaw]")]),
                             log("Fetch_Prices")],
        },
        BR: {
            "Import_Customer": [("flow", [(src, API, "[dbo].[Customer]"), (dst, BR, "[dbo].[Customer]")]),
                                log("Import_Customer")],
            "Import_SalesOrder": [("sql", BR, f"INSERT INTO dbo.SalesOrder (Id, CustomerId, Amount, OrderDate) "
                                              f"SELECT Id, CustomerId, Amount, OrderDate FROM {API}.dbo.SalesOrder"),
                                  log("Import_SalesOrder")],
            "Import_Price": [("flow", [(src, API, "[dbo].[PriceRaw]"), ("Microsoft.DataConvert",),
                                       (dst, BR, "[dbo].[Price]")])],
            "Import_Product": [("flow", [(src, ERP, "[dbo].[Product]"), (dst, BR, "[dbo].[Product]")])],
        },
        SI: {
            "Stage_Customer": [("flow", [(src, BR, "[dbo].[Customer]"), ("Microsoft.DerivedColumn",),
                                         ("Microsoft.Lookup", BR, "SELECT Code, Name FROM dbo.Country"),
                                         (dst, SI, "[dbo].[Customer]")]), log("Stage_Customer")],
            "Stage_SalesOrder": [("sql", SI, f"INSERT INTO dbo.SalesOrder (Id, CustomerId, Amount, Price) "
                                             f"SELECT o.Id, o.CustomerId, o.Amount, p.Price FROM {BR}.dbo.SalesOrder o "
                                             f"JOIN {BR}.dbo.Price p ON p.ProductId = o.ProductId "
                                             f"WHERE o.Amount IS NOT NULL"),
                                 ("sql", AUD, f"INSERT INTO dbo.RowCounts (Tbl, N) SELECT 'SalesOrder', COUNT(*) "
                                              f"FROM {SI}.dbo.SalesOrder")],
            "Stage_Ledger": [("flow", [(src, ERP, "[dbo].[GLEntry]"), ("Microsoft.DerivedColumn",),
                                       ("Microsoft.ConditionalSplit",), (dst, SI, "[dbo].[Ledger]")])],
        },
        GO: {
            "Dim_Customer": [("flow", [(src, SI, "[dbo].[Customer]"), ("Microsoft.SCD", GO),
                                    (dst, GO, f"[dbo].[{DC}]")]), log("Dim_Customer")],
            "Dim_Product": [("sql", GO, f"MERGE dbo.{DP} AS t USING (SELECT Id, Name FROM {BR}.dbo.Product) AS s "
                                      f"ON t.Id = s.Id WHEN MATCHED THEN UPDATE SET Name = s.Name "
                                      f"WHEN NOT MATCHED THEN INSERT (Id, Name) VALUES (s.Id, s.Name);")],
            "Fact_SalesOrder": [("sql", GO, f"MERGE dbo.{FS} AS t USING (SELECT o.Id, c.Id AS CustomerKey, o.Amount "
                                       f"FROM {SI}.dbo.SalesOrder o JOIN dbo.{DC} c ON c.Id = o.CustomerId) AS s "
                                       f"ON t.Id = s.Id WHEN NOT MATCHED THEN INSERT (Id, CustomerKey, Amount) "
                                       f"VALUES (s.Id, s.CustomerKey, s.Amount);")],
            "Fact_Ledger": [("sql", GO, f"INSERT INTO dbo.{FL} (Account, Amount, Period) SELECT l.Account, l.Amount, "
                                       f"l.Period FROM {SI}.dbo.Ledger l WHERE l.Period IS NOT NULL")],
        },
        SA: {
            "Sales_Daily": [("sql", SA, f"INSERT INTO dbo.SalesDaily (Day, Amount) SELECT CAST(OrderDate AS date), "
                                        f"SUM(Amount) FROM {GO}.dbo.{FS} GROUP BY CAST(OrderDate AS date)")],
            "Sales_Customer": [("flow", [(src, GO, f"[dbo].[{FS}]"), ("Microsoft.Aggregate",),
                                         (dst, SA, "[dbo].[SalesCustomer]")])],
        },
        FI: {
            "Ledger": [("sql", FI, f"INSERT INTO dbo.LedgerMonth (Period, Amount) SELECT Period, SUM(Amount) "
                                   f"FROM {GO}.dbo.{FL} GROUP BY Period")],
            "Budget": [("sql", FI, f"INSERT INTO dbo.Budget (Period, Amount) SELECT l.Period, SUM(l.Amount) "
                                   f"FROM {SI}.dbo.Ledger l GROUP BY l.Period "
                                   f"UNION ALL SELECT h.Period, SUM(h.Amount) FROM {AR}.dbo.{FL}History h "
                                   f"GROUP BY h.Period")],
        },
        OUT: {
            "Export_Sales": [("sql", OUT, f"INSERT INTO dbo.SalesExport (Day, Amount) SELECT Day, Amount "
                                          f"FROM {SA}.dbo.SalesDaily"),
                             ("flow", [(src, OUT, "[dbo].[SalesExport]"), ("Microsoft.FlatFileDestination", "SalesOut")])],
        },
    }


def build(root: Path, names: dict[str, str] = DEFAULT) -> Path:
    """The estate's project folders under root/estate, one per database. Returns root/estate."""
    base = root / "estate"
    for project, pkgs in projects(names).items():
        d = base / project
        d.mkdir(parents=True, exist_ok=True)
        items = "".join(f'<SSIS:Package SSIS:Name="{p}.dtsx" SSIS:EntryPoint="1" />' for p in pkgs)
        (d / f"{project}.dtproj").write_text(
            f'<?xml version="1.0" encoding="utf-8"?><Project xmlns:SSIS="www.microsoft.com/SqlServer/SSIS">'
            f'<DeploymentModel>Project</DeploymentModel><DeploymentModelSpecificContent><Manifest>'
            f'<SSIS:Project SSIS:ProtectionLevel="DontSaveSensitive"><SSIS:Properties>'
            f'<SSIS:Property SSIS:Name="Name">{project}</SSIS:Property></SSIS:Properties>'
            f'<SSIS:Packages>{items}</SSIS:Packages></SSIS:Project></Manifest></DeploymentModelSpecificContent></Project>')
        for name, tasks in pkgs.items():
            (d / f"{name}.dtsx").write_bytes(package(name, tasks))
    return base
