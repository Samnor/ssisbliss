"""What a Fabric Warehouse would not run (warehouse.check, ssisbliss migrate-check). Each rule comes from a
Microsoft Learn page; these cases pin what each rule finds, and what it must leave alone."""
import json
import sys
from pathlib import Path

import pytest

from ssisbliss.ssis import cli, dbtgen, warehouse

CLIMB = Path(__file__).resolve().parents[1] / "climb"


@pytest.fixture(autouse=True)
def no_user_config(monkeypatch, tmp_path):
    monkeypatch.setenv("SSISBLISS_CONFIG", str(tmp_path / "no-user-config.toml"))
    monkeypatch.chdir(tmp_path)


def run(capsys, *argv):
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def found(sql, persisted=True):
    return {(f["status"], f["rule"]) for f in warehouse.check(sql, persisted)}


@pytest.mark.parametrize("sql, expected", [
    ("SELECT a FROM t WITH (NOLOCK) JOIN u (READUNCOMMITTED) ON 1 = 1", {("unsupported", "table hint")}),
    ("SELECT a FROM t OPTION (MAXDOP 1)", {("unsupported", "query hint")}),
    ("SELECT a FROM t OPTION (RECOMPILE)", {("review", "query hint")}),
    ("SELECT a FROM t OPTION (HASH GROUP)", set()),
    ("WITH r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r WHERE n < 5) SELECT n FROM r",
     {("unsupported", "recursive CTE")}),
    ("WITH a AS (WITH b AS (SELECT 1 AS x) SELECT x FROM b) SELECT x FROM a", {("preview", "nested CTE")}),
    ("SELECT (SELECT a FROM t FOR XML PATH('')) AS x", {("unsupported", "FOR XML")}),
    ("SELECT (SELECT a FROM t FOR JSON PATH) AS x", {("unsupported", "FOR JSON in a subquery")}),
    ("SELECT a FROM t FOR JSON PATH", set()),                       # the last operator: allowed
    ("SELECT p.* FROM t PIVOT (SUM(v) FOR k IN ([a], [b])) AS p", {("review", "PIVOT")}),
    ("SELECT NEWSEQUENTIALID() AS g, SCOPE_IDENTITY() AS i, SYSDATETIMEOFFSET() AS o",
     {("unsupported", "NEWSEQUENTIALID"), ("unsupported", "SCOPE_IDENTITY"), ("unsupported", "SYSDATETIMEOFFSET")}),
    ("SELECT 'SCOPE_IDENTITY()' AS s -- @@ROWCOUNT", set()),          # in a string or a comment: not code
    ("SELECT NEXT VALUE FOR dbo.s AS n", {("unsupported", "NEXT VALUE FOR")}),
    ("SELECT a FROM srv.db.dbo.t", {("review", "linked server")}),
    ("SELECT value FROM STRING_SPLIT('a,b', ',', 1)", {("unsupported", "STRING_SPLIT enable_ordinal")}),
    ("SELECT value FROM STRING_SPLIT('a,b', ',')", set()),
    ("SELECT o.name FROM sys.objects o JOIN dbo.t ON t.id = o.object_id", {("unsupported", "system and user tables")}),
    ("SELECT name FROM sys.objects", set()),
    ("CREATE TABLE dbo.x (a int, b AS a + 1)", {("unsupported", "computed column")}),
    ("INSERT INTO #t EXEC dbo.p", {("unsupported", "INSERT ... EXEC")}),
    ("SELECT a INTO ##g FROM t", {("unsupported", "global temp table")}),
    ("DECLARE c CURSOR FAST_FORWARD FOR SELECT a FROM t", {("unsupported", "cursor")}),
    ("WAITFOR DELAY '00:00:05'", {("unsupported", "WAITFOR")}),
    ("SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED", {("unsupported", "SET TRANSACTION ISOLATION LEVEL")}),
    ("CREATE TABLE dbo.c AS SELECT a FROM t WHERE d > @since", {("unsupported", "variable in CTAS")}),
    # FORMAT, STRING_AGG, TRY_CAST, MERGE and an IDENTITY column all run on a Warehouse
    ("SELECT FORMAT(d, 'yyyyMMdd') AS f, STRING_AGG(a, ',') AS s, TRY_CAST(b AS int) AS i FROM t", set()),
    ("CREATE TABLE dbo.k (id bigint IDENTITY, a varchar(10))", set()),
])
def test_rules(sql, expected):
    assert found(sql) == expected


def test_types_a_warehouse_does_not_store():
    sql = "SELECT CAST(a AS money) AS m, CONVERT(nvarchar(10), b) AS n, CAST(c AS datetime2) AS c, " \
          "CAST(d AS datetime2(6)) AS d, CAST(e AS varchar(10)) AS e FROM t"
    what = {f["what"]: f["instead"] for f in warehouse.check(sql)}
    assert set(what) == {"column m MONEY", "column n NVARCHAR(10)", "column c DATETIME2"}
    assert what["column m MONEY"] == "decimal(19,4)" and "six fractional digits" in what["column c DATETIME2"]
    # a type inside the query, not in a column it keeps, is in memory only: allowed
    assert found("SELECT a FROM t WHERE CAST(b AS money) > 0") == set()
    assert found("SELECT CAST(a AS money) AS m FROM t", persisted=False) == set()
    assert found("CREATE TABLE dbo.x (a tinyint, b datetime, c datetime2(7), d datetime2(6))") == {("unsupported", "type")}
    assert len(warehouse.check("CREATE TABLE dbo.x (a tinyint, b datetime, c datetime2(7), d datetime2(6))")) == 3


def test_every_rule_names_its_source():
    sql = "SELECT a FROM t WITH (NOLOCK) OPTION (MAXDOP 1); SELECT @@ROWCOUNT AS n"
    for f in warehouse.check(sql):
        assert f["source"].startswith("https://learn.microsoft.com/") and f["instead"]


def test_a_procedure_is_read_statement_by_statement():
    sql = """CREATE PROCEDURE dbo.p AS
BEGIN
    SET NOCOUNT ON;
    IF 1 = 1
    BEGIN
        INSERT INTO dbo.t (a) SELECT a FROM dbo.s WITH (NOLOCK);
    END
    SELECT @@ROWCOUNT AS n;
END"""
    assert found(sql, persisted=False) == {("unsupported", "table hint"), ("unsupported", "@@ROWCOUNT")}


def test_an_incremental_model_is_checked_in_each_branch():
    model = """{{ config(materialized='incremental', unique_key='id') }}
select id, cast(x as money) as x from {{ ref('a') }}
{% if is_incremental() %}
where id > (select max(id) from {{ this }} with (nolock))
{% else %}
where 1 = 1
{% endif %}"""
    texts = warehouse.strip_jinja(model)
    assert len(texts) == 2 and "dbt_this" in texts[0] and "dbt_this" not in texts[1]
    rules = {f["rule"] for t in texts for f in warehouse.check(t)}
    assert rules == {"type", "table hint"}


def test_a_model_a_warehouse_would_not_run_is_a_draft():
    m = dbtgen.Model("db.dbo.t", "t", "models/gold/db/t.sql", sql="select a, @@ROWCOUNT as n from {{ ref('s') }}")
    dbtgen._check_warehouse(m)
    assert m.status == "draft" and any("@@ROWCOUNT" in t for t in m.todo)
    assert any(w.startswith("unsupported: @@ROWCOUNT") and "learn.microsoft.com" in w for w in m.warehouse)


@pytest.fixture(scope="module")
def mock(tmp_path_factory):
    if not CLIMB.is_dir():
        pytest.skip("climb/ is only in the repository")
    sys.path.insert(0, str(CLIMB))
    import mockestate as M
    return M.build(tmp_path_factory.mktemp("mock"), M.LAB)


def test_the_mock_estate_old_and_translated(capsys, mock, tmp_path):
    # the old estate: the date dimension reads sys.all_objects and fills a user table, and the old types
    code, doc = run(capsys, "migrate-check", "--dir", str(mock / "ssis"), str(mock / "sql"))
    assert code == 0, doc
    rules = {(r["status"], r["rule"]): r["count"] for r in doc["rules"]}
    assert set(rules) == {("unsupported", "type"), ("unsupported", "system and user tables")}
    assert [f["file"] for f in doc["files"] if f["findings"][0]["rule"] != "type"] == ["MOCK_DW/Load_DimDate.dtsx: SQL 1"]
    assert any("migrate-dbt" in n for n in doc["next"])
    # the translation: nothing a Warehouse would not run
    out = tmp_path / "dbt"
    code, doc = run(capsys, "migrate-dbt", "--dir", str(mock / "ssis"), "--sql", str(mock / "sql"), "--map",
                    "MOCK_DW_ARCHIVE=gold/history", "--out", str(out), "--name", "mock_estate")
    assert code == 0 and not any(m.get("warehouse") for m in doc["models"])
    code, doc = run(capsys, "migrate-check", str(out))
    assert code == 0 and doc["files"] == [] and "jinja taken out" in doc["read"][0]
    assert doc["summary"].startswith("0 findings")


def test_refusals(capsys):
    code, doc = run(capsys, "migrate-check")
    assert code == 2 and "--dir" in doc["error"]
    code, doc = run(capsys, "migrate-check", "no/such/place")
    assert code == 2 and "no such" in doc["error"]
