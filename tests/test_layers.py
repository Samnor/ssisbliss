"""ssisbliss migrate-layers: an estate with more layers than a medallion, mapped onto one in Fabric."""
import json
import sys
from pathlib import Path

import pytest

CLIMB = Path(__file__).resolve().parents[1] / "climb"
if not CLIMB.is_dir():   # the source archive ships the package's tests, not the climb
    pytest.skip("climb/ is only in the repository", allow_module_level=True)
sys.path.insert(0, str(CLIMB))
import estatecases as E  # noqa: E402

from ssisbliss.ssis import cli  # noqa: E402
from ssisbliss.ssis.layers import statement_shape  # noqa: E402



@pytest.fixture(autouse=True)
def no_user_config(monkeypatch, tmp_path):
    """No ssisbliss.toml from the developer's machine: run where none is found."""
    monkeypatch.setenv("SSISBLISS_CONFIG", str(tmp_path / "no-user-config.toml"))
    monkeypatch.chdir(tmp_path)


def items(doc):
    return {e["layer"]: (e["item"], e["kind"]) for e in doc["layers"] if "item" in e}


def run(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr().out
    return code, (json.loads(out) if out.startswith("{") else out)


def by_db(doc):
    return {d["database"]: d for d in doc["databases"]}


def kinds(doc, kind):
    return [f for f in doc["findings"] if f["kind"] == kind]


@pytest.mark.parametrize("names", [E.DEFAULT, E.RENAMED], ids=["lab names", "names that say nothing"])
def test_roles_come_from_what_the_packages_do(capsys, tmp_path, names):
    base = E.build(tmp_path, names)
    code, doc = run(capsys, "migrate-layers", "--dir", str(base))
    assert code == 0 and doc["ok"]
    got = {db: (d["role"], d["layer"]) for db, d in by_db(doc).items()}
    assert got == {names[db].lower(): want for db, want in E.EXPECTED.items()}
    assert items(doc)["silver"] == ("wh_silver", "warehouse") and items(doc)["gold"] == ("wh_gold", "warehouse")
    assert items(doc)["bronze"] == ("lh_bronze", "lakehouse")   # dbt-fabric: bronze is loaded by pipelines
    assert doc["settings"] == {"from": "defaults", "transform": "dbt", "dbt_adapter": "fabric"}
    assert by_db(doc)[names["GOLD_SALES"].lower()]["target"] == "wh_gold." + \
        names["GOLD_SALES"].lower().removeprefix(names["GOLD"].lower() + "_")   # a mart gets a schema in gold
    assert by_db(doc)[names["GOLD_ARCHIVE"].lower()]["unsure"]   # told from a source system by its name only


def test_the_checks_name_what_the_mapping_leads_to(capsys, tmp_path):
    code, doc = run(capsys, "migrate-layers", "--dir", str(E.build(tmp_path)))
    assert code == 0
    assert sorted(f["package"] for f in kinds(doc, "redundant_copy")) == [
        "BRONZE/Import_Customer.dtsx", "BRONZE/Import_Price.dtsx", "BRONZE/Import_SalesOrder.dtsx"]
    collisions = kinds(doc, "name_collision")
    assert [f["targets"] for f in collisions] == [["lh_bronze.dbo.customer", "lh_bronze.dbo.salesorder"]]
    assert all("copy of the other" in f["message"] for f in collisions)
    assert [(f["package"], f["tables"]) for f in kinds(doc, "layer_skip")] == [
        ("GOLD/Dim_Product.dtsx", ["bronze.dbo.product"])]
    landing = {(f["package"], tuple(f["tables"])) for f in kinds(doc, "needs_landing")}
    assert landing == {("SILVER/Stage_Ledger.dtsx", ("erp.dbo.glentry",)),
                       ("GOLD_FINANCE/Budget.dtsx", ("gold_archive.dbo.factledgerhistory",))}
    assert all("source()" in f["suggestion"] for f in kinds(doc, "needs_landing"))
    assert "--map gold_archive=gold/history" in kinds(doc, "needs_landing")[0]["suggestion"]
    assert [f["package"] for f in kinds(doc, "bypasses_core")] == ["GOLD_FINANCE/Budget.dtsx"]
    assert [(f["package"], f["tables"]) for f in kinds(doc, "control_dependency")] == [
        ("BRONZE_API/Load_SalesOrder.dtsx", ["control.dbo.watermark"])]
    assert [f["package"] for f in kinds(doc, "scripted")] == ["BRONZE_API/Fetch_Prices.dtsx"]
    assert not kinds(doc, "backwards") and not kinds(doc, "unknown_database")
    assert "3 copy packages are not needed" in doc["summary"]
    assert doc["mermaid"].startswith("flowchart LR") and 'subgraph bronze["bronze"]' in doc["mermaid"]


def test_map_moves_a_database_and_tables_lists_the_targets(capsys, tmp_path):
    base = E.build(tmp_path)
    code, doc = run(capsys, "migrate-layers", "--dir", str(base), "--map", "GOLD_ARCHIVE=gold/history", "--tables")
    assert code == 0
    archive = by_db(doc)["gold_archive"]
    assert (archive["layer"], archive["target"], archive["mapped"]) == ("gold", "wh_gold.history", "--map")
    targets = {t["source"]: t["target"] for t in doc["tables"]}
    assert targets["gold_archive.dbo.factledgerhistory"] == "wh_gold.history.factledgerhistory"
    (once,) = kinds(doc, "one_time_load")      # no package loads the archive: it is copied once, read as a source
    assert once["database"] == "gold_archive" and "wh_gold.history" in once["message"]
    assert archive["dbt"]["sources"] == "gold_archive"
    assert {t["source"]: t.get("dbt") for t in doc["tables"]}["gold_archive.dbo.factledgerhistory"] == {
        "source": "source('gold_archive', 'factledgerhistory')"}
    assert not [f for f in kinds(doc, "needs_landing") if "gold_archive" in f["message"]]
    assert targets["control.dbo.watermark"] == "meta.dbo.watermark"
    assert targets["bronze_api.dbo.priceraw"] == "lh_bronze.dbo.priceraw"
    code, doc = run(capsys, "migrate-layers", "--dir", str(base), "--map", "NOPE=gold")
    assert code == 2 and "nope" in doc["error"] and "gold_sales" in doc["error"]
    code, doc = run(capsys, "migrate-layers", "--dir", str(base), "--map", "gold=platinum")
    assert code == 2 and "bronze, silver, gold" in doc["error"]
    code, text = run(capsys, "migrate-layers", "--dir", str(base), "--format", "mermaid")
    assert code == 0 and text.startswith("flowchart LR")


def _estate(tmp_path, projects):
    for project, pkgs in projects.items():
        d = tmp_path / "estate" / project
        d.mkdir(parents=True)
        for name, tasks in pkgs.items():
            (d / f"{name}.dtsx").write_bytes(E.package(name, tasks))
    return tmp_path / "estate"


def test_a_layer_is_lifted_to_the_highest_layer_it_loads_from(capsys, tmp_path):
    src, dst = "Microsoft.OLEDBSource", "Microsoft.OLEDBDestination"
    base = _estate(tmp_path, {
        "RAW": {"Load": [("sql", "RAW", "INSERT INTO dbo.A (x) SELECT x FROM ERP.dbo.A")]},
        "CORE": {"Dim": [("sql", "CORE", "MERGE dbo.DimA AS t USING (SELECT x FROM RAW.dbo.A) AS s ON t.x = s.x "
                                         "WHEN NOT MATCHED THEN INSERT (x) VALUES (s.x);")]},
        # transforms, so cleansing (silver), but reads gold as well as bronze: it cannot sit below gold
        "MIXED": {"Join": [("sql", "MIXED", "INSERT INTO dbo.B (x, y) SELECT a.x, d.x FROM RAW.dbo.A a "
                                            "JOIN CORE.dbo.DimA d ON d.x = a.x WHERE a.x > 0")],
                  "Copy": [("flow", [(src, "MIXED", "[dbo].[B]"), ("Microsoft.Lookup",), (dst, "MIXED", "[dbo].[C]")])]},
    })
    code, doc = run(capsys, "migrate-layers", "--dir", str(base))
    assert code == 0
    mixed = by_db(doc)["mixed"]
    assert (mixed["role"], mixed["layer"]) == ("cleansing", "gold") and "silver" in mixed["lifted"]
    # a database put below a layer it reads, by --map, is a backwards read
    code, doc = run(capsys, "migrate-layers", "--dir", str(base), "--map", "MIXED=bronze")
    assert [f["package"] for f in kinds(doc, "backwards")] == ["MIXED/Join.dtsx"]


def test_a_collision_between_different_tables_suggests_a_schema_and_gold_follows_the_loads(capsys, tmp_path):
    src, dst = "Microsoft.OLEDBSource", "Microsoft.OLEDBDestination"
    base = _estate(tmp_path, {
        "API": {"Load": [("flow", [(src, "CRM", "[dbo].[Customer]"), (dst, "API", "[dbo].[Customer]")])]},
        "FILES": {"Load": [("flow", [("Microsoft.FlatFileSource", "customers"), (dst, "FILES", "[dbo].[Customer]")])]},
        "DW": {"Dim": [("flow", [(src, "API", "[dbo].[Customer]"), ("Microsoft.SCD", "DW"),
                                 (dst, "DW", "[dbo].[DimCustomer]")])]},
    })
    code, doc = run(capsys, "migrate-layers", "--dir", str(base))
    assert code == 0
    (c,) = kinds(doc, "name_collision")
    assert c["tables"] == ["api.dbo.customer", "files.dbo.customer"] and "--map api=bronze/api" in c["suggestion"]
    assert any("--map api=bronze/api" in n for n in doc["next"])
    code, doc = run(capsys, "migrate-layers", "--dir", str(base), "--transform", "none")
    assert items(doc)["gold"] == ("lh_gold", "lakehouse")     # without dbt: gold follows its loads (data flows)
    code, doc = run(capsys, "migrate-layers", "--dir", str(base), "--transform", "none", "--gold", "warehouse",
                    "--map", "api=bronze/api")
    assert items(doc)["gold"] == ("wh_gold", "warehouse") and not kinds(doc, "name_collision")


@pytest.mark.parametrize("sql, shape", [
    ("INSERT INTO dbo.A (x, y) SELECT x, y FROM dbo.B", "copy"),
    ("INSERT INTO dbo.A (x) SELECT b.x AS x FROM dbo.B AS b", "copy"),
    ("INSERT INTO dbo.A (x) SELECT x FROM dbo.B WHERE x > 0", "transform"),
    ("INSERT INTO dbo.A (x) SELECT b.x FROM dbo.B b JOIN dbo.C c ON c.x = b.x", "transform"),
    ("INSERT INTO dbo.A (x) SELECT UPPER(x) FROM dbo.B", "transform"),
    ("INSERT INTO dbo.A (d, n) SELECT d, SUM(n) FROM dbo.B GROUP BY d", "aggregate"),
    ("INSERT dbo.Log (p, n) VALUES (N'x', 0)", "log"),
    ("INSERT INTO dbo.Log (p, n) SELECT N'x', COUNT(*) FROM dbo.B", "log"),
    ("UPDATE dbo.Watermark SET Last = GETDATE() WHERE T = 'A'", "log"),
    ("UPDATE dbo.A SET x = b.x FROM dbo.A a JOIN dbo.B b ON b.id = a.id", "transform"),
    ("MERGE dbo.A AS t USING dbo.B AS s ON t.id = s.id WHEN NOT MATCHED THEN INSERT (id) VALUES (s.id);", "merge"),
    ("SELECT x INTO dbo.A FROM dbo.B", "copy"),
    ("INSERT INTO dbo.A (x) WITH c AS (SELECT x FROM dbo.B WHERE x > 0) SELECT x FROM c", "transform"),
    ("WITH c AS (SELECT x FROM dbo.B WHERE x > 0) INSERT INTO dbo.A (x) SELECT x FROM c", "transform"),
    ("DELETE FROM dbo.A WHERE x = 1", None),
    ("TRUNCATE TABLE dbo.A", None),
])
def test_statement_shapes(sql, shape):
    import sqlglot
    (tree,) = sqlglot.parse(sql, dialect="tsql")
    assert statement_shape(tree) == shape


def test_the_toml_pins_the_mapping_and_ssisbliss_toml_is_read_back(capsys, tmp_path):
    """--format toml writes a [migration] section; kept in ssisbliss.toml, the same mapping comes back from it,
    and its edits win over the evidence."""
    import tomllib
    base = E.build(tmp_path)
    code, text = run(capsys, "migrate-layers", "--dir", str(base), "--format", "toml")
    assert code == 0
    section = tomllib.loads(text)["migration"]
    assert section["roles"]["bronze_api"] == "landing" and section["map"]["gold_sales"] == "gold/sales"
    assert '# "gold_archive" = "archive"' in text            # decided by its name: left for someone to confirm
    code, before = run(capsys, "migrate-layers", "--dir", str(base))
    (tmp_path / "ssisbliss.toml").write_text(text)
    code, after = run(capsys, "migrate-layers", "--dir", str(base))
    assert code == 0 and after["settings"]["from"].endswith("ssisbliss.toml")
    assert "no [migration] section" in before["note"] and "no [migration] section" not in after.get("note", "")
    assert [(d["database"], d["role"], d["layer"], d.get("target")) for d in after["databases"]] == \
        [(d["database"], d["role"], d["layer"], d.get("target")) for d in before["databases"]]
    # the estate's own decisions: an archive that is a source system, a database left out, other item names
    edited = (text.replace('# "gold_archive" = "archive"', '"gold_archive" = "source"')
              .replace("exclude = []", 'exclude = ["audit"]').replace('gold = "wh_gold"', 'gold = "wh_core"'))
    (tmp_path / "ssisbliss.toml").write_text(edited)
    code, doc = run(capsys, "migrate-layers", "--dir", str(base))
    archive = by_db(doc)["gold_archive"]
    assert (archive["role"], archive["layer"], archive.get("unsure")) == ("source", "source", None)
    assert archive["evidence"][0] == "set in [migration.roles]" and by_db(doc)["audit"]["layer"] == "excluded"
    assert by_db(doc)["audit"]["mapped"] == "[migration.exclude]"
    assert items(doc)["gold"] == ("wh_core", "warehouse") and by_db(doc)["gold_sales"]["target"] == "wh_core.sales"


@pytest.mark.parametrize("section, words", [
    ('[migration]\ntransfrom = "dbt"\n', ["unknown keys transfrom", "transform"]),
    ('[migration.roles]\nerp = "sourcesystem"\n', ["roles.erp", "landing, copy"]),
    ('[migration.dbt]\nadapter = "synapse"\n', ["dbt.adapter", "fabric, fabricspark"]),
    ('[migration.items]\nplatinum = "x"\n', ["platinum", "bronze, silver, gold and meta"]),
    ('[migration.names]\narchive = "("\n', ["names.archive", "regular expression"]),
])
def test_a_wrong_setting_is_refused_with_what_it_takes(capsys, tmp_path, section, words):
    base = E.build(tmp_path)
    (tmp_path / "ssisbliss.toml").write_text(section)
    code, doc = run(capsys, "migrate-layers", "--dir", str(base))
    assert code == 2 and all(w in doc["error"] for w in words), doc["error"]


def test_dbt_models_follow_the_loads(capsys, tmp_path):
    base = E.build(tmp_path)
    code, doc = run(capsys, "migrate-layers", "--dir", str(base), "--tables")
    dbt = {t["source"]: t.get("dbt") for t in doc["tables"]}
    assert dbt["bronze_api.dbo.customer"] == {"source": "source('bronze_api', 'customer')"}
    assert dbt["gold.dbo.dimcustomer"]["snapshot"] == "snapshots/gold/gold/dimcustomer.sql"   # the SCD component
    assert dbt["gold.dbo.factsalesorder"]["materialized"] == "incremental"                 # MERGE
    assert dbt["gold_sales.dbo.salesdaily"] == {"model": "models/gold/sales/salesdaily.sql", "name": "salesdaily",
                                               "materialized": "table", "why": "rebuilt from what it reads"}
    assert dbt["control.dbo.watermark"] is None and by_db(doc)["control"]["dbt"]["how"].startswith("watermarks")
    assert by_db(doc)["bronze_api"]["dbt"]["sources"] == "bronze_api"
    assert "is_incremental()" in kinds(doc, "control_dependency")[0]["suggestion"]
    # dbt-fabricspark: silver and gold are Lakehouses
    code, doc = run(capsys, "migrate-layers", "--dir", str(base), "--dbt-adapter", "fabricspark")
    assert items(doc)["silver"] == ("lh_silver", "lakehouse") and items(doc)["gold"] == ("lh_gold", "lakehouse")
    # without dbt there is no dbt plan
    code, doc = run(capsys, "migrate-layers", "--dir", str(base), "--transform", "none", "--tables")
    assert "dbt" not in by_db(doc)["silver"] and all("dbt" not in t for t in doc["tables"])


def test_dbt_model_names_are_unique_across_schemas(capsys, tmp_path):
    base = _estate(tmp_path, {
        "RAW": {"Load": [("sql", "RAW", "INSERT INTO dbo.Customer (x) SELECT x FROM ERP.dbo.Customer WHERE x > 0")]},
        "CLEAN": {"Load": [("sql", "CLEAN", "INSERT INTO dbo.Customer (x) SELECT UPPER(x) FROM RAW.dbo.Customer")]},
        "CORE": {"Load": [("sql", "CORE", "MERGE dbo.Customer AS t USING (SELECT x FROM CLEAN.dbo.Customer) AS s "
                                          "ON t.x = s.x WHEN NOT MATCHED THEN INSERT (x) VALUES (s.x);")]},
    })
    code, doc = run(capsys, "migrate-layers", "--dir", str(base))
    (f,) = kinds(doc, "dbt_name_collision")
    assert f["tables"] == ["clean.dbo.customer", "core.dbo.customer"] and "alias" in f["suggestion"]
    assert not kinds(doc, "name_collision")          # different Fabric items: wh_silver and wh_gold


SOURCE_PROC = """CREATE PROCEDURE Integration.GetCityUpdates @LastCutoff datetime2(7), @NewCutoff datetime2(7)
AS
BEGIN
    CREATE TABLE #c (Id int, Name nvarchar(50));
    DECLARE @id int;
    DECLARE changes CURSOR FAST_FORWARD READ_ONLY FOR
    SELECT c.CityID FROM [Application].Cities_Archive AS c WHERE c.ValidFrom > @LastCutoff ORDER BY c.CityID;
    OPEN changes;
    FETCH NEXT FROM changes INTO @id;
    WHILE @@FETCH_STATUS = 0
    BEGIN
        INSERT #c (Id, Name) SELECT c.CityID, c.CityName FROM [Application].Cities FOR SYSTEM_TIME AS OF @NewCutoff AS c
        WHERE c.CityID = @id;
        FETCH NEXT FROM changes INTO @id;
    END;
    SELECT Id, Name FROM #c;
END;
"""


def _package(flows: list[tuple[str, str]], sql: list[str] = ()) -> bytes:
    """A package with a source connection (WWI) and a warehouse connection (WWI_DW): a data flow per (source SQL,
    staging table), and Execute SQL tasks on the warehouse."""
    from xml.sax.saxutils import escape, quoteattr

    def cm(name, db, n):
        return (f'<DTS:ConnectionManager DTS:refId="Package.ConnectionManagers[{name}]" DTS:ObjectName="{name}" '
                f'DTS:DTSID="{{00000000-0000-0000-0000-00000000000{n}}}" DTS:CreationName="OLEDB"><DTS:ObjectData>'
                f'<DTS:ConnectionManager DTS:ConnectionString="Data Source=.;Initial Catalog={db};Provider=SQLNCLI11.1;'
                f'Integrated Security=SSPI;" /></DTS:ObjectData></DTS:ConnectionManager>')

    def comp(flow, cls, name, conn, props):
        p = "".join(f'<property name="{k}">{escape(v)}</property>' for k, v in props.items())
        return (f'<component refId="Package\\{flow}\\{name}" componentClassID="{cls}" name="{name}"><properties>{p}'
                f'</properties><connections><connection refId="Package\\{flow}\\{name}.Connections[OleDbConnection]" '
                f'name="OleDbConnection" connectionManagerID="Package.ConnectionManagers[{conn}]" '
                f'connectionManagerRefId="Package.ConnectionManagers[{conn}]" /></connections></component>')
    tasks = "".join(
        f'<DTS:Executable DTS:refId="Package\\Extract {i}" DTS:ExecutableType="Microsoft.Pipeline" '
        f'DTS:ObjectName="Extract {i}"><DTS:ObjectData><pipeline version="1"><components>'
        + comp(f"Extract {i}", "Microsoft.OLEDBSource", "Source", "Src", {"AccessMode": "2", "SqlCommand": command})
        + comp(f"Extract {i}", "Microsoft.OLEDBDestination", "Staging", "Dw", {"AccessMode": "3", "OpenRowset": table})
        + '</components></pipeline></DTS:ObjectData></DTS:Executable>' for i, (command, table) in enumerate(flows, 1))
    tasks += "".join(
        f'<DTS:Executable DTS:refId="Package\\SQL {i}" DTS:ExecutableType="Microsoft.ExecuteSQLTask" DTS:ObjectName="SQL {i}">'
        f'<DTS:ObjectData><SQLTask:SqlTaskData xmlns:SQLTask="www.microsoft.com/sqlserver/dts/tasks/sqltask" '
        f'SQLTask:Connection="{{00000000-0000-0000-0000-000000000002}}" SQLTask:SqlStatementSource={quoteattr(q)} />'
        f'</DTS:ObjectData></DTS:Executable>' for i, q in enumerate(sql, 1))
    return (f'<?xml version="1.0"?><DTS:Executable xmlns:DTS="www.microsoft.com/SqlServer/Dts" DTS:refId="Package" '
            f'DTS:ExecutableType="Microsoft.Package" DTS:ObjectName="DailyETL"><DTS:ConnectionManagers>'
            f'{cm("Src", "WWI", 1)}{cm("Dw", "WWI_DW", 2)}</DTS:ConnectionManagers><DTS:Executables>{tasks}'
            f'</DTS:Executables></DTS:Executable>').encode()


def _exec_source_package() -> bytes:
    """A data flow whose OLE DB source runs a procedure (SQL command, as Wide World Importers' daily ETL does)."""
    return _package([("EXEC Integration.GetCityUpdates ?, ?\nWITH RESULT SETS\n(\n    (\n        [WWI City ID] int,\n"
                      "        City nvarchar(50)\n    )\n);", "[Integration].[City_Staging]")])


def test_a_data_flow_source_that_runs_a_procedure_is_followed(capsys, tmp_path):
    (tmp_path / "ssis").mkdir()
    (tmp_path / "ssis" / "DailyETL.dtsx").write_bytes(_exec_source_package())
    procs = tmp_path / "sql" / "WWI" / "Integration"
    procs.mkdir(parents=True)
    (procs / "GetCityUpdates.sql").write_text(SOURCE_PROC)
    code, doc = run(capsys, "migrate-layers", "--dir", str(tmp_path / "ssis"), "--tables")
    assert code == 0 and kinds(doc, "not_followed")       # without the procedure's body: said, not guessed
    code, doc = run(capsys, "migrate-layers", "--dir", str(tmp_path / "ssis"), "--sql", str(tmp_path / "sql"),
                    "--tables")
    assert code == 0 and not kinds(doc, "not_followed"), doc["findings"]
    assert by_db(doc)["wwi"]["role"] == "source"
    from ssisbliss.ssis.layers import package_facts, read_procedures
    from ssisbliss.ssis.model import Package
    facts = package_facts("DailyETL", Package.parse(_exec_source_package(), None), read_procedures(tmp_path / "sql"))
    # the staging table is loaded from what the procedure reads: the table its cursor reads, and the table it
    # reads as of a time; the temp table #c is not Application.Cities, though Cities' alias is c
    assert [(w.table, w.inputs) for w in facts.writes] == [
        ("wwi_dw.integration.city_staging", frozenset({"wwi.application.cities", "wwi.application.cities_archive"}))]
    code, doc = run(capsys, "migrate-check", str(tmp_path / "sql"))
    assert {"cursor", "FOR SYSTEM_TIME"} <= {r["rule"] for r in doc["rules"]}


# Wide World Importers' warehouse in small: one database whose schemas do different work. Integration holds the
# staging tables (landed from the source) and the control tables; Dimension is kept as SCD type 2 from staging;
# Fact is loaded from staging after staging is given its dimension keys in place.
WWI_DW_SQL = [
    "INSERT INTO Integration.Lineage (TableName, Started) VALUES (N'City', SYSDATETIME())",
    "UPDATE Integration.[ETL Cutoff] SET CutoffTime = (SELECT MAX(l.Started) FROM Integration.Lineage AS l) "
    "WHERE TableName = N'City'",
    "WITH RowsToCloseOff AS (SELECT c.CityID, MIN(c.ValidFrom) AS ValidFrom FROM Integration.City_Staging AS c "
    "GROUP BY c.CityID) UPDATE c SET c.ValidTo = r.ValidFrom FROM Dimension.City AS c JOIN RowsToCloseOff AS r "
    "ON r.CityID = c.CityID WHERE c.ValidTo = '99991231';\n"
    "INSERT Dimension.City (CityID, Name, ValidFrom, ValidTo) SELECT CityID, Name, ValidFrom, '99991231' "
    "FROM Integration.City_Staging;",
    "UPDATE s SET s.CityKey = c.CityKey FROM Integration.Sale_Staging AS s JOIN Dimension.City AS c "
    "ON c.CityID = s.CityID AND c.ValidTo = '99991231'",
    "DELETE o FROM Fact.Sale AS o WHERE o.SaleID IN (SELECT SaleID FROM Integration.Sale_Staging);\n"
    "INSERT Fact.Sale (SaleID, CityKey, Amount) SELECT SaleID, ISNULL(CityKey, 0), Amount FROM Integration.Sale_Staging;",
]
WWI_FLOWS = [("SELECT CityID, Name, ValidFrom FROM Application.Cities", "[Integration].[City_Staging]"),
             ("SELECT SaleID, CityID, Amount FROM Sales.Invoices", "[Integration].[Sale_Staging]")]


@pytest.fixture
def wwi_like(tmp_path):
    (tmp_path / "ssis").mkdir()
    (tmp_path / "ssis" / "DailyETL.dtsx").write_bytes(_package(WWI_FLOWS, WWI_DW_SQL))
    return str(tmp_path / "ssis")


def test_a_database_whose_schemas_do_different_work_is_mapped_by_schema(capsys, wwi_like):
    code, doc = run(capsys, "migrate-layers", "--dir", wwi_like, "--tables")
    assert code == 0, doc
    got = {d["database"]: (d["role"], d["layer"]) for d in doc["databases"]}
    assert got == {"wwi": ("source", "source"), "wwi_dw.integration": ("landing", "bronze"),
                   "wwi_dw.dimension": ("dimensional", "gold"), "wwi_dw.fact": ("dimensional", "gold")}
    assert "whose schemas do different work" in " ".join(by_db(doc)["wwi_dw.integration"]["evidence"])
    rows = {t["source"]: (t["layer"], t["target"]) for t in doc["tables"]}
    assert rows["wwi_dw.integration.city_staging"] == ("bronze", "lh_bronze.integration.city_staging")
    assert rows["wwi_dw.dimension.city"] == ("gold", "wh_gold.dimension.city")
    # control tables in a schema that holds data go to meta: the run log, and the cutoff set from it
    assert rows["wwi_dw.integration.lineage"] == ("meta", "meta.integration.lineage")
    assert rows["wwi_dw.integration.etl cutoff"][0] == "meta"
    dbt = {t["source"]: t.get("dbt", {}) for t in doc["tables"]}
    assert dbt["wwi_dw.integration.city_staging"] == {"source": "source('wwi_dw_integration', 'city_staging')"}
    # SCD type 2 whose staged rows bring their own validity: an incremental model, not a snapshot dated by the run
    assert dbt["wwi_dw.dimension.city"]["model"] == "models/gold/wwi_dw_dimension/city.sql"
    assert dbt["wwi_dw.dimension.city"]["materialized"] == "incremental"
    # staging given its keys from the dimension does not lift staging to gold: it is said instead
    (moved,) = kinds(doc, "updated_in_place")
    assert moved["tables"] == ["wwi_dw.integration.sale_staging"] and "join to the dimensions" in moved["suggestion"]
    assert not kinds(doc, "backwards")
    assert {"wwi_dw.dbo.rowstocloseoff", "wwi_dw.dbo.o"}.isdisjoint(rows)            # a CTE and an alias


def test_a_schema_can_be_mapped_and_a_database_decided_whole_stays_whole(capsys, wwi_like):
    code, doc = run(capsys, "migrate-layers", "--dir", wwi_like, "--map", "wwi_dw.integration=silver")
    assert code == 0 and by_db(doc)["wwi_dw.integration"]["layer"] == "silver"
    assert by_db(doc)["wwi_dw.integration"]["mapped"] == "--map"
    code, doc = run(capsys, "migrate-layers", "--dir", wwi_like, "--map", "wwi_dw=gold")
    assert code == 0 and set(by_db(doc)) == {"wwi", "wwi_dw"}
    code, toml = run(capsys, "migrate-layers", "--dir", wwi_like, "--format", "toml")
    assert '"wwi_dw.integration" = "landing"' in toml


@pytest.mark.parametrize("sql, reads, writes", [
    # the alias in the UPDATE's own FROM, not the same alias inside its CTE
    ("WITH x AS (SELECT c.Id FROM s.Staging AS c) UPDATE c SET c.a = 1 FROM d.Dim AS c JOIN x ON x.Id = c.Id",
     {"s.staging"}, {"d.dim"}),
    ("DELETE o FROM f.Sale AS o WHERE o.Id IN (SELECT Id FROM s.Staging)", {"s.staging"}, {"f.sale"}),
    ("INSERT #c (Id) SELECT c.Id FROM a.Cities AS c", {"a.cities"}, set()),     # #c is not the alias c
])
def test_aliases_ctes_and_temp_tables_are_not_tables(sql, reads, writes):
    from ssisbliss.ssis.deps import sql_tables
    r, w, ok = sql_tables(sql)
    assert ok and set(r) == reads and set(w) == writes


WWI_DDL = {
    "Dimension/Tables/City.sql": """CREATE TABLE [Dimension].[City] (
    [City Key]   INT CONSTRAINT [DF_City_Key] DEFAULT (NEXT VALUE FOR [Sequences].[CityKey]) NOT NULL,
    [WWI City ID] INT NOT NULL,
    [City]       NVARCHAR (50) NOT NULL,  -- a comment, with a comma
    [Location]   [sys].[geography] NULL,
    [Valid From] DATETIME2 (7) NOT NULL,
    [Valid To]   DATETIME2 (7) NOT NULL,
    [Lineage Key] INT NOT NULL,
    CONSTRAINT [PK_Dimension_City] PRIMARY KEY CLUSTERED ([City Key] ASC)
);""",
    "Dimension/Tables/Date.sql": "CREATE TABLE [Dimension].[Date] ([Date] DATE NOT NULL, [Day] NVARCHAR (10) NOT NULL,"
                                 " CONSTRAINT [PK_Dimension_Date] PRIMARY KEY CLUSTERED ([Date] ASC));",
    "Integration/Tables/City_Staging.sql": "CREATE TABLE [Integration].[City_Staging] ([WWI City ID] INT NOT NULL, "
                                           "[City] NVARCHAR (50) NOT NULL, [Location] [sys].[geography] NULL, "
                                           "[Valid From] DATETIME2 (7) NOT NULL, [Valid To] DATETIME2 (7) NOT NULL);",
    "Integration/Stored Procedures/MigrateStagedCityData.sql": """
CREATE PROCEDURE Integration.MigrateStagedCityData
WITH EXECUTE AS OWNER
AS
BEGIN
    DECLARE @EndOfTime datetime2(7) =  '99991231 23:59:59.9999999';
    BEGIN TRAN;
    DECLARE @LineageKey int = (SELECT TOP(1) LineageKey FROM Integration.Lineage WHERE TableName = N'City');
    WITH RowsToCloseOff AS
    (
        SELECT c.[WWI City ID], MIN(c.[Valid From]) AS [Valid From] FROM Integration.City_Staging AS c
        GROUP BY c.[WWI City ID]
    )
    UPDATE c SET c.[Valid To] = rtco.[Valid From]
    FROM Dimension.City AS c INNER JOIN RowsToCloseOff AS rtco ON c.[WWI City ID] = rtco.[WWI City ID]
    WHERE c.[Valid To] = @EndOfTime;

    INSERT Dimension.City ([WWI City ID], City, [Location], [Valid From], [Valid To], [Lineage Key])
    SELECT [WWI City ID], City, [Location], [Valid From], [Valid To], @LineageKey FROM Integration.City_Staging;
    COMMIT;
END;""",
    "Integration/Functions/DateColumns.sql": """CREATE FUNCTION Integration.DateColumns(@Date date)
RETURNS TABLE
AS
RETURN
SELECT @Date AS [Date]                 -- 2013-01-01
     , DATENAME(day, @Date) AS [Day]   -- 1, not 01
""",
    "Integration/Stored Procedures/PopulateDate.sql": """CREATE PROCEDURE Integration.PopulateDate
@YearNumber int
WITH EXECUTE AS OWNER
AS
BEGIN
    DECLARE @DateCounter date = DATEFROMPARTS(@YearNumber, 1, 1);
    BEGIN TRY;
        WHILE YEAR(@DateCounter) = @YearNumber
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM Dimension.[Date] WHERE [Date] = @DateCounter)
            BEGIN
                INSERT Dimension.[Date] ([Date], [Day]) SELECT [Date], [Day] FROM Integration.DateColumns(@DateCounter);
            END;
            SET @DateCounter = DATEADD(day, 1, @DateCounter);
        END;
    END TRY
    BEGIN CATCH
        THROW;
    END CATCH;
END;""",
}


def test_wwi_like_dimensions_become_dbt_models(capsys, tmp_path):
    """WWI's dimensions: history that comes with the staged rows, closed with their own Valid From, and a date
    dimension a loop fills a day at a time from an inline function. Names with spaces, a key from a sequence."""
    (tmp_path / "ssis").mkdir()
    sql = ["INSERT INTO Integration.Lineage (TableName, Started) VALUES (N'City', SYSDATETIME())",
           "EXEC Integration.MigrateStagedCityData;",
           "DECLARE @YearNumber int =  YEAR(SYSUTCDATETIME());\n\nEXEC Integration.PopulateDate @YearNumber;",
           *WWI_DW_SQL[3:]]                         # staging given its keys in place, then the fact
    (tmp_path / "ssis" / "DailyETL.dtsx").write_bytes(_package(WWI_FLOWS, sql))
    for rel, text in WWI_DDL.items():
        f = tmp_path / "sql" / "WWI_DW" / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    code, doc = run(capsys, "migrate-dbt", "--dir", str(tmp_path / "ssis"), "--sql", str(tmp_path / "sql"),
                    "--out", str(tmp_path / "dbt"))
    assert code == 0, doc
    status = {m["model"]: m for m in doc["models"]}
    city = (tmp_path / "dbt" / "models/gold/wwi_dw_dimension/city.sql").read_text()
    assert status["models/gold/wwi_dw_dimension/city.sql"]["status"] == "review", status
    assert "materialized='incremental', unique_key='[City Key]'" in city
    assert "FROM {{ this }} AS c" in city and "rtco.[Valid From] AS [Valid To]" in city     # the UPDATE's rows
    assert "RowsToCloseOff as (" in city and "dbo.rowstocloseoff" not in city.lower()
    assert "c.[Valid To] = CAST('99991231 23:59:59.9999999' AS DATETIME2(6))" in city
    assert "(select coalesce(max([City Key]), 0) from {{ this }}) + row_number()" in city   # after the last key
    assert "{{ var('lineage_key', 0) }} AS [Lineage Key]" in city                            # the run, not Lineage
    assert "cast(Location as varbinary(max)) as Location" in city
    assert "numbered by the sequence Sequences.CityKey" in city
    date = (tmp_path / "dbt" / "models/gold/wwi_dw_dimension/date.sql").read_text()
    assert status["models/gold/wwi_dw_dimension/date.sql"]["status"] == "review", status
    assert "DATEFROMPARTS(YEAR(SYSUTCDATETIME()), 1, 1)" in date                              # the EXEC's value
    assert "DATENAME(day, counter.v) AS [Day]" in date and "FROM counter" in date
    assert "AND NOT EXISTS (SELECT 1 FROM {{ this }} AS t WHERE t.Date = c.v)" in date
    assert (tmp_path / "dbt" / "macros/ssisbliss_rows.sql").exists()
    # the fact reads staging the package gave its keys in place: the source does not have them, so it says so
    sale = status["models/gold/wwi_dw_fact/sale.sql"]
    assert sale["status"] == "draft" and any("updates in place" in t for t in sale["todo"]), sale


WWI_FACT_DDL = {
    "Integration/Tables/Sale_Staging.sql": "CREATE TABLE [Integration].[Sale_Staging] ([Sale Staging Key] BIGINT "
                                           "IDENTITY (1, 1) NOT NULL, [City Key] INT NULL, [WWI City ID] INT NULL, "
                                           "[WWI Invoice ID] INT NULL, [Quantity] INT NULL, "
                                           "[Last Modified When] DATETIME2 (7) NULL);",
    "Fact/Tables/Sale.sql": "CREATE TABLE [Fact].[Sale] ([Sale Key] BIGINT DEFAULT (NEXT VALUE FOR "
                            "[Sequences].[SaleKey]) NOT NULL, [City Key] INT NOT NULL, [WWI Invoice ID] INT NOT NULL, "
                            "[Quantity] INT NOT NULL, [Lineage Key] INT NOT NULL, "
                            "CONSTRAINT [PK_Fact_Sale] PRIMARY KEY CLUSTERED ([Sale Key] ASC));",
    "Integration/Tables/Movement_Staging.sql": "CREATE TABLE [Integration].[Movement_Staging] ([City Key] INT NULL, "
                                               "[WWI City ID] INT NULL, [WWI Movement ID] INT NULL);",
    "Fact/Tables/Movement.sql": "CREATE TABLE [Fact].[Movement] ([Movement Key] BIGINT IDENTITY (1, 1) NOT NULL, "
                                "[City Key] INT NOT NULL, [WWI Movement ID] INT NOT NULL, [Lineage Key] INT NOT NULL);",
    "Integration/Stored Procedures/MigrateStagedSaleData.sql": """
CREATE PROCEDURE Integration.MigrateStagedSaleData
WITH EXECUTE AS OWNER
AS
BEGIN
    DECLARE @LineageKey int = (SELECT TOP(1) [Lineage Key] FROM Integration.Lineage WHERE [Table Name] = N'Sale');
    UPDATE s
        SET s.[City Key] = COALESCE((SELECT TOP(1) c.[City Key] FROM Dimension.City AS c
                                     WHERE c.[WWI City ID] = s.[WWI City ID]
                                     AND s.[Last Modified When] > c.[Valid From]
                                     AND s.[Last Modified When] <= c.[Valid To]
                                     ORDER BY c.[Valid From]), 0)
    FROM Integration.Sale_Staging AS s;
    DELETE s FROM Fact.Sale AS s WHERE s.[WWI Invoice ID] IN (SELECT [WWI Invoice ID] FROM Integration.Sale_Staging);
    INSERT Fact.Sale ([City Key], [WWI Invoice ID], Quantity, [Lineage Key])
    SELECT [City Key], [WWI Invoice ID], Quantity, @LineageKey FROM Integration.Sale_Staging;
END;""",
    "Integration/Stored Procedures/MigrateStagedMovementData.sql": """
CREATE PROCEDURE Integration.MigrateStagedMovementData
AS
BEGIN
    DECLARE @LineageKey int = (SELECT TOP(1) [Lineage Key] FROM Integration.Lineage WHERE [Table Name] = N'Movement');
    UPDATE m SET m.[City Key] = COALESCE((SELECT TOP(1) c.[City Key] FROM Dimension.City AS c
                                          WHERE c.[WWI City ID] = m.[WWI City ID] ORDER BY c.[Valid To] DESC), 0)
    FROM Integration.Movement_Staging AS m;
    MERGE Fact.Movement AS m
    USING Integration.Movement_Staging AS ms ON m.[WWI Movement ID] = ms.[WWI Movement ID]
    WHEN MATCHED THEN UPDATE SET m.[City Key] = ms.[City Key], m.[Lineage Key] = @LineageKey
    WHEN NOT MATCHED THEN INSERT ([City Key], [WWI Movement ID], [Lineage Key])
        VALUES (ms.[City Key], ms.[WWI Movement ID], @LineageKey);
END;""",
}


def test_wwi_like_facts_look_up_their_keys(capsys, tmp_path):
    """WWI's facts: the procedure looks up the dimension keys in staging (an UPDATE), deletes the staged invoices
    and inserts them again, or MERGEs. The lookup becomes a CTE; the batch, delete+insert on its key."""
    (tmp_path / "ssis").mkdir()
    sql = ["INSERT INTO Integration.Lineage (TableName, Started) VALUES (N'Sale', SYSDATETIME())",
           "EXEC Integration.MigrateStagedCityData;", "EXEC Integration.MigrateStagedSaleData;",
           "EXEC Integration.MigrateStagedMovementData;"]
    flows = WWI_FLOWS + [("SELECT CityID, MovementID FROM Warehouse.Movements", "[Integration].[Movement_Staging]")]
    (tmp_path / "ssis" / "DailyETL.dtsx").write_bytes(_package(flows, sql))
    for rel, text in (WWI_DDL | WWI_FACT_DDL).items():
        f = tmp_path / "sql" / "WWI_DW" / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    code, doc = run(capsys, "migrate-dbt", "--dir", str(tmp_path / "ssis"), "--sql", str(tmp_path / "sql"),
                    "--out", str(tmp_path / "dbt"))
    assert code == 0, doc
    status = {m["model"]: m for m in doc["models"]}
    sale_doc = status["models/gold/wwi_dw_fact/sale.sql"]
    assert sale_doc["status"] == "review", (sale_doc["todo"], sale_doc["notes"])
    sale = (tmp_path / "dbt" / "models/gold/wwi_dw_fact/sale.sql").read_text()
    assert "incremental_strategy='delete+insert', unique_key='[WWI Invoice ID]'" in sale
    assert "sale_staging_landed as (" in sale and "FROM sale_staging_landed AS s" in sale
    assert "FROM {{ ref('city') }} AS c" in sale and "s.[Last Modified When] > c.[Valid From]" in sale
    assert "FROM sale_staging AS" in sale and "{{ var('lineage_key', 0) }} AS [Lineage Key]" in sale
    assert "(select coalesce(max([Sale Key]), 0) from {{ this }}) + {% endif %}row_number()" in sale
    tests = (tmp_path / "dbt" / "models/gold/wwi_dw_fact/_tests.yml").read_text()
    invoice = tests.split('"WWI Invoice ID"')[1].split("- name")[0]
    assert "unique" not in invoice                                       # an invoice has many lines
    movement = (tmp_path / "dbt" / "models/gold/wwi_dw_fact/movement.sql").read_text()
    assert status["models/gold/wwi_dw_fact/movement.sql"]["status"] == "review"
    assert "unique_key='[WWI Movement ID]'" in movement and "movement_staging_landed as (" in movement
    assert "@LineageKey" not in movement.split("#}")[1] and "{{ var('lineage_key', 0) }}" in movement


def test_a_variable_left_in_a_model_is_a_todo():
    from ssisbliss.ssis.dbtgen import Model, _check_variables
    m = Model("db.dbo.t", "t", "models/t.sql", sql="{# @a in a note #}\nselect @b as x, '@c' as y, [@d] as z, @@e")
    _check_variables(m)
    assert m.todo == ["@b left in the SQL: a dbt model has no variables; put in its value, a var(), or a column"]
