"""Hand-written T-SQL as one SELECT a dbt model can hold (tsqlrewrite), and the hard mock estate that has it all:
a recursive CTE, NOLOCK, a batch id, TRY/CATCH, a temp table built in steps, an UPDATE after the load, a cursor,
PIVOT, FOR XML PATH and sp_executesql. The lab runs the hard estate on real SSIS (lab.py mock --hard), and on
fabricsim its generated project gives the answer key's rows."""
import json
import sys
from pathlib import Path

import pytest
import sqlglot

from ssisbliss.ssis import answer, cli, dbtgen, layers, tsqlrewrite as rw

CLIMB = Path(__file__).resolve().parents[1] / "climb"


@pytest.fixture(autouse=True)
def no_user_config(monkeypatch, tmp_path):
    monkeypatch.setenv("SSISBLISS_CONFIG", str(tmp_path / "no-user-config.toml"))
    monkeypatch.chdir(tmp_path)


def run(capsys, *argv):
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def parse(sql):
    return sqlglot.parse_one(sql, dialect="tsql")


def flat(sql):
    return " ".join(sql.split())


def test_hints_go():
    notes = []
    tree = parse("SELECT a FROM t WITH (NOLOCK) JOIN u WITH (NOLOCK) ON 1 = 1 OPTION (MAXDOP 1)")
    rw.drop_hints(tree, notes)
    assert tree.sql(dialect="tsql") == "SELECT a FROM t JOIN u ON 1 = 1"
    assert len(notes) == 2 and "WITH (NOLOCK)" in notes[0] and "MAXDOP 1" in notes[1]


def test_a_recursive_cte_is_unrolled_to_its_maxrecursion():
    tree = parse("WITH tree AS (SELECT a.Id, a.Parent, 1 AS Level FROM acc a WHERE a.Parent IS NULL "
                 "UNION ALL SELECT c.Id, c.Parent, t.Level + 1 FROM acc c JOIN tree t ON t.Id = c.Parent) "
                 "SELECT * FROM tree OPTION (MAXRECURSION 2)")
    cte = tree.args["with_"].expressions[0]
    assert rw.is_recursive(cte) and rw.maxrecursion(tree) == 2
    notes = []
    levels = rw.unroll(cte, 2, notes)
    assert [n for n, _ in levels] == ["tree_0", "tree_1", "tree_2", "tree"]
    assert "JOIN tree_1 AS t" in levels[2][1].sql(dialect="tsql")
    assert "t.Level + 1 AS Level" in levels[1][1].sql(dialect="tsql")          # the anchor's column names
    assert flat(levels[3][1].sql(dialect="tsql")) == \
        "SELECT * FROM tree_0 UNION ALL SELECT * FROM tree_1 UNION ALL SELECT * FROM tree_2"
    assert "no row is lost" in notes[0]
    with pytest.raises(rw.Unfinished, match="states no depth"):
        rw.unroll(cte, None, [])


def test_for_xml_path_becomes_string_agg():
    notes = []
    tree = parse("SELECT c.Cat, STUFF((SELECT ', ' + p.Sku FROM p WHERE p.Cat = c.Cat ORDER BY p.Sku "
                 "FOR XML PATH('')), 1, 2, '') AS Skus FROM c")
    rw.string_agg(tree, notes)
    assert "STRING_AGG(p.Sku, ', ') WITHIN GROUP (ORDER BY p.Sku)" in tree.sql(dialect="tsql")
    assert "FOR XML" not in tree.sql(dialect="tsql") and "&amp;" in notes[0]
    odd = parse("SELECT STUFF((SELECT ',' + x FROM t FOR XML PATH('')), 1, 2, '') AS s")   # cuts 2 of 1
    rw.string_agg(odd, [])
    assert "FOR XML" in odd.sql(dialect="tsql")


def test_pivot_becomes_case_with_group_by():
    notes = []
    tree = parse("SELECT pv.Cat, pv.[1], pv.[2] FROM (SELECT Cat, Q, Amount FROM f) s "
                 "PIVOT (SUM(Amount) FOR Q IN ([1], [2])) pv")
    rw.unpivot_pivot(tree, notes)
    sql = flat(tree.sql(dialect="tsql"))
    assert "SUM(CASE WHEN Q = 1 THEN Amount END) AS [1]" in sql and "GROUP BY Cat" in sql and ") AS pv" in sql
    assert "PIVOT" not in sql and "GROUP BY Cat" in notes[0]


def test_an_update_is_a_case():
    notes = []
    plain = rw.fold_update(parse("UPDATE #r SET Tier = 'Gold' WHERE Rnk <= 3"), "prev", ["Id", "Rnk", "Tier"], {}, notes)
    assert flat(plain.sql(dialect="tsql")) == ("SELECT r.Id AS Id, r.Rnk AS Rnk, CASE WHEN Rnk <= 3 THEN 'Gold' "
                                              "ELSE r.Tier END AS Tier FROM prev AS r")
    joined = rw.fold_update(parse("UPDATE r SET r.Rnk = x.Rnk FROM #r r JOIN (SELECT Id, RANK() OVER (ORDER BY a) "
                                  "AS Rnk FROM #r) x ON x.Id = r.Id"), "prev", ["Id", "Rnk"], {"r": "prev"}, notes)
    sql = flat(joined.sql(dialect="tsql"))
    assert "LEFT JOIN (SELECT Id AS Id, RANK() OVER (ORDER BY a) AS Rnk, 1 AS ssisbliss_matched_1 FROM prev) AS x" in sql
    assert "CASE WHEN x.ssisbliss_matched_1 = 1 THEN x.Rnk ELSE r.Rnk END AS Rnk" in sql
    assert any("at most once" in n for n in notes)
    assert rw.updated_table(parse("UPDATE r SET a = 1 FROM #r r")) == "r"
    with pytest.raises(rw.Unfinished, match="outer join"):
        rw.fold_update(parse("UPDATE r SET a = x.a FROM t r LEFT JOIN u x ON x.id = r.id"), "p", ["a"], {}, [])


CURSOR = """DECLARE @k char(7), @v decimal(38,4), @run decimal(38,4) = 0;
DECLARE c CURSOR LOCAL FAST_FORWARD FOR SELECT d.Month, SUM(f.Amount) FROM f JOIN d ON d.Id = f.Id GROUP BY d.Month ORDER BY d.Month;
OPEN c;
FETCH NEXT FROM c INTO @k, @v;
WHILE @@FETCH_STATUS = 0
BEGIN
    SET @run = @run + @v;
    INSERT INTO dbo.T (Month, Amount, Running) VALUES (@k, @v, @run);
    FETCH NEXT FROM c INTO @k, @v;
END"""


def test_a_cursor_with_a_running_sum_is_one_select():
    insert = parse("INSERT INTO dbo.T (Month, Amount, Running) VALUES (@k, @v, @run)")
    notes = []
    cursor, body = rw.cursor_select(CURSOR, insert, notes)
    assert "ORDER BY" not in cursor.sql(dialect="tsql") and "d.Month AS k" in cursor.sql(dialect="tsql")
    assert flat(body.sql(dialect="tsql")).upper() == (
        "SELECT K AS MONTH, V AS AMOUNT, 0 + SUM(V) OVER (ORDER BY K ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) "
        "AS RUNNING FROM CURSOR_ROWS")
    assert rw.cursor_select("SELECT 1", insert, []) is None
    with pytest.raises(rw.Unfinished, match="no ORDER BY"):
        rw.cursor_select(CURSOR.replace(" ORDER BY d.Month", ""), insert, [])


def test_variables_are_put_in():
    notes = []
    jinja = {}
    tree = parse("SELECT a, @batch AS BatchId, @since AS Since FROM t")
    text = "DECLARE @batch int; SET @batch = SCOPE_IDENTITY(); DECLARE @since date = '2026-01-01'"
    rw.inline_variables(tree, text, notes, lambda j: jinja.setdefault(j, "__dbt0__"))
    # a string keeps the variable's type: as text it would compare as a datetime2(7) no Warehouse column equals
    assert tree.sql(dialect="tsql") == "SELECT a, __dbt0__ AS BatchId, CAST('2026-01-01' AS DATE) AS Since FROM t"
    assert "{{ var('batch_id', 0) }}" in jinja and any("batch id" in n for n in notes)
    with pytest.raises(rw.Unfinished, match="does not set"):
        rw.inline_variables(parse("SELECT @p AS x"), "", [], str)
    assert rw.assignments("@r", "DECLARE @a int, @r decimal(38, 4) = 0\nSET @r = @r + @a") == \
        [("DECLARE", "0"), ("SET", "@r + @a")]


def test_statements_are_read_inside_try_catch_and_while():
    sql = """BEGIN TRY
    INSERT INTO dbo.T (a) SELECT a FROM s;
END TRY
BEGIN CATCH
    INSERT INTO audit.dbo.ErrorLog (Message) VALUES (ERROR_MESSAGE());
    THROW;
END CATCH;
WHILE 1 = 0 BEGIN UPDATE dbo.T SET a = CASE WHEN a > 1 THEN 1 ELSE 0 END; END"""
    shapes = {next(iter(w)): s for r, w, s in layers._sql_statements(sql) if w}
    assert shapes == {"dbo.t": "transform", "audit.dbo.errorlog": "log"}
    assert any("ELSE 0 END" in t.sql(dialect="tsql") for t in layers.flatten(layers._parse(sql)) if not isinstance(t, str))
    dynamic = "DECLARE @sql nvarchar(max) = N'INSERT INTO dbo.S (m) SELECT m FROM x WHERE m <= @upto'; " \
              "EXEC sp_executesql @sql, N'@upto char(7)', @upto = '2026-06'"
    assert "WHERE m <= '2026-06'" in layers._inline_dynamic(dynamic)


@pytest.fixture(scope="module")
def hard(tmp_path_factory):
    if not CLIMB.is_dir():
        pytest.skip("climb/ is only in the repository")
    sys.path.insert(0, str(CLIMB))
    import mockestate as M
    return M, M.build(tmp_path_factory.mktemp("hard"), M.HARD)


def test_the_hard_estate(capsys, hard, tmp_path):
    M, root = hard
    code, doc = run(capsys, "migrate-layers", "--dir", str(root / "ssis"), "--sql", str(root / "sql"), "--tables")
    assert code == 0, doc
    got = {d["database"]: (d["role"], d["layer"]) for d in doc["databases"]}
    assert got == {M.HARD[k].lower(): v for k, v in M.EXPECTED_HARD.items()}
    assert {t["source"] for t in doc["tables"] if t["source"].startswith("mart_ops.")} == {
        f"mart_ops.dbo.{t}" for t in ("accounttree", "customerrank", "monthlytotals", "categoryquarter", "salessnapshot")}
    # the old SQL, as a Warehouse would take it
    code, doc = run(capsys, "migrate-check", "--dir", str(root / "ssis"), str(root / "sql"))
    rules = {r["rule"] for r in doc["rules"]}
    assert {"table hint", "recursive CTE", "cursor", "FOR XML", "SCOPE_IDENTITY", "@@ROWCOUNT"} <= rules
    assert "not parsed" not in rules
    # the translation: every table a model, none a draft, nothing a Warehouse would not run
    out = tmp_path / "dbt"
    code, doc = run(capsys, "migrate-dbt", "--dir", str(root / "ssis"), "--sql", str(root / "sql"), "--map",
                    "DW_ARCHIVE=gold/history", "--out", str(out), "--name", "mock_hard")
    assert code == 0 and not [m for m in doc["models"] if m["status"] == "draft"], doc["models"]
    assert not any(m.get("warehouse") for m in doc["models"])
    ops = {p.stem: p.read_text() for p in (out / "models" / "gold" / "mart_ops").glob("*.sql")}
    assert "tree_10 as (" in ops["accounttree"] and "NOLOCK" not in ops["accounttree"].split("#}")[1]
    assert all(f"tmp_r{s} as (" in ops["customerrank"] for s in ("_1", "_2", "")) and "updated_1 as (" in ops["customerrank"]
    assert "{{ var('batch_id', 0) }} AS BatchId" in ops["customerrank"]
    assert "SUM(amount) OVER (ORDER BY ym" in ops["monthlytotals"]
    assert "STRING_AGG(p2.Sku, ',')" in ops["categoryquarter"] and "PIVOT" not in ops["categoryquarter"].split("#}")[1]
    assert "WHERE\n      YearMonth <= '2026-06'" in ops["salessnapshot"]
    code, doc = run(capsys, "migrate-check", str(out))
    assert doc["files"] == []


def test_a_batch_id_is_volatile(hard):
    M, root = hard
    from types import SimpleNamespace

    from ssisbliss.ssis.commands.migrate import read_estate
    packages, _ = read_estate(SimpleNamespace(env=None, server=None, dir=[str(root / "ssis")]))
    volatile, _ = answer.volatile_columns(dbtgen.collect_loads(packages, layers.read_procedures(root / "sql")))
    assert "SCOPE_IDENTITY()" in volatile["mart_ops.dbo.customerrank"]["BatchId"]
    assert "mart_ops.dbo.monthlytotals" not in volatile        # FETCH ... INTO sets a cursor's row, not a parameter


def test_a_control_table_value_is_a_dbt_var():
    notes, jinja = [], {}
    tree = parse("SELECT a, @LineageKey AS [Lineage Key] FROM t")
    text = "DECLARE @LineageKey int = (SELECT TOP(1) [Lineage Key] FROM Integration.Lineage WHERE x = 1)"
    rw.inline_variables(tree, text, notes, lambda j: jinja.setdefault(j, "__dbt0__"),
                        control=lambda sql: "Integration.Lineage" in sql)
    assert "{{ var('lineage_key', 0) }}" in jinja and any("control table" in n for n in notes)


def test_a_procedure_gets_what_the_exec_passes():
    caller = "DECLARE @YearNumber int =  YEAR(SYSUTCDATETIME());\n\nEXEC Integration.PopulateYear @YearNumber;"
    assert rw.bound_parameters(caller, "dw.integration.populateyear", [("@YearNumber", "int")]) == \
        "DECLARE @YearNumber int = YEAR(SYSUTCDATETIME());"
    assert rw.bound_parameters("EXEC dbo.Load @Days = 7, @Name = N'x'", "db.dbo.load",
                               [("@Name", "nvarchar(10)"), ("@Days", "int")]) == \
        "DECLARE @Days int = 7;\nDECLARE @Name nvarchar(10) = N'x';"
    assert rw.bound_parameters("EXEC dbo.Load ?", "db.dbo.load", [("@Days", "int")]) == ""   # a package's value


DATE_LOOP = """DECLARE @YearNumber int = 2026;
DECLARE @DateCounter date = DATEFROMPARTS(@YearNumber, 1, 1);
WHILE YEAR(@DateCounter) = @YearNumber
BEGIN
    IF NOT EXISTS (SELECT 1 FROM Dimension.[Date] WHERE [Date] = @DateCounter)
    BEGIN
        INSERT Dimension.[Date] ([Date], [Day]) SELECT [Date], [Day] FROM Integration.DateColumns(@DateCounter);
    END;
    SET @DateCounter = DATEADD(day, 1, @DateCounter);
END;"""


def test_a_counter_loop_is_rows_and_a_function_its_select():
    import ssisbliss.ssis.deps  # noqa: F401 - keeps DATENAME as written
    notes = []
    insert = parse("INSERT Dimension.[Date] ([Date], [Day]) SELECT [Date], [Day] FROM Integration.DateColumns(@DateCounter)")
    query = insert.expression
    rw.inline_functions(query, {"integration.datecolumns": (["@Date"], "SELECT @Date AS [Date], DATENAME(day, @Date) AS [Day]")},
                        notes)
    loop = rw.counter_loop(DATE_LOOP, query, notes, "rows_here")
    assert loop.variable == "@DateCounter" and loop.guard == ("Dimension.[Date]", "Date")
    assert flat(query.sql(dialect="tsql")) == ("SELECT [Date], [Day] FROM (SELECT counter.v AS [Date], DATENAME(day, "
                                               "counter.v) AS [Day] FROM counter) AS DateColumns")
    counter = flat(loop.counter.sql(dialect="tsql"))
    assert "CAST(DATEADD(DAY, 1 * (n - 1), DATEFROMPARTS(@YearNumber, 1, 1)) AS DATE) AS v" in counter
    assert "FROM rows_here AS r" in counter and counter.endswith("WHERE YEAR(v) = @YearNumber")
    assert any("WHILE loop over @DateCounter" in n for n in notes) and any("function" in n for n in notes)
    # a variable set once is no loop; a loop that counts by hour is left for a person
    assert rw.counter_loop("DECLARE @d date = '2026-01-01'", parse("SELECT @d AS d"), [], "r") is None
    with pytest.raises(rw.Unfinished, match="count it by hand"):
        rw.counter_loop(DATE_LOOP.replace("DATEADD(day", "DATEADD(hour"), parse("SELECT @DateCounter AS d"), [], "r")
