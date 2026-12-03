"""The mock estate (climb/mockestate.py): packages, a database project and seed data, read as an estate's own
repository would be, under its own names and under names that say nothing."""
import json
import sys
from pathlib import Path

import pytest

CLIMB = Path(__file__).resolve().parents[1] / "climb"
if not CLIMB.is_dir():   # the source archive ships the package's tests, not the climb
    pytest.skip("climb/ is only in the repository", allow_module_level=True)
sys.path.insert(0, str(CLIMB))
import mockestate as M  # noqa: E402

from ssisbliss.ssis import cli  # noqa: E402
from ssisbliss.ssis.layers import _parse, _sql_statements  # noqa: E402


@pytest.fixture(autouse=True)
def no_user_config(monkeypatch, tmp_path):
    monkeypatch.setenv("SSISBLISS_CONFIG", str(tmp_path / "no-user-config.toml"))
    monkeypatch.chdir(tmp_path)


def run(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr().out
    return code, json.loads(out)


def kinds(doc, kind):
    return [f for f in doc["findings"] if f["kind"] == kind]


@pytest.fixture(scope="module")
def estates(tmp_path_factory):
    return {k: M.build(tmp_path_factory.mktemp(k), n) for k, n in (("default", M.DEFAULT), ("renamed", M.RENAMED))}


@pytest.mark.parametrize("which", ["default", "renamed"])
def test_roles_match_the_design_under_any_names(capsys, estates, which):
    names = M.DEFAULT if which == "default" else M.RENAMED
    base = estates[which]
    code, doc = run(capsys, "migrate-layers", "--dir", str(base / "ssis"), "--sql", str(base / "sql"))
    assert code == 0, doc
    got = {d["database"]: (d["role"], d["layer"]) for d in doc["databases"]}
    assert got == {names[k].lower(): v for k, v in M.EXPECTED.items()}
    assert len(doc["procedures"]["followed"]) == 3
    assert [f["tasks"] for f in kinds(doc, "not_followed")] == [["SQL 1 (SQL built at run time)"]]


def test_the_checks_on_the_mock_estate(capsys, estates):
    base = estates["default"]
    code, doc = run(capsys, "migrate-layers", "--dir", str(base / "ssis"), "--sql", str(base / "sql"))
    assert code == 0
    assert len(kinds(doc, "redundant_copy")) == 8                  # STAGE copies LANDING: one bronze layer
    (copies,) = kinds(doc, "name_collision")                       # one finding for the pair, not one per table
    assert "landing and stage" in copies["message"] and len(copies["targets"]) == 7
    assert not kinds(doc, "dbt_name_collision")                    # dropped copies need no model
    assert [f["package"] for f in kinds(doc, "needs_landing")] == ["MART_SALES/Sales_History.dtsx"]
    assert [f["package"] for f in kinds(doc, "bypasses_core")] == ["MART_FINANCE/Budget_vs_Actual.dtsx"]
    assert sorted(f["package"] for f in kinds(doc, "control_dependency")) == [
        "LANDING/Load_GLEntry.dtsx", "LANDING/Load_SalesOrder.dtsx"]     # one of them inside a procedure
    assert len(kinds(doc, "scripted")) == 2


def test_without_the_database_project_the_procedures_are_named(capsys, estates):
    code, doc = run(capsys, "migrate-layers", "--dir", str(estates["default"] / "ssis"))
    assert code == 0
    missing = [t for f in kinds(doc, "not_followed") for t in f["tasks"] if "procedure" in t]
    assert len(missing) == 3 and all("--sql" in t for t in missing)
    assert "--sql" in doc["note"]


def test_a_missing_sql_folder_is_refused(capsys, estates):
    code, doc = run(capsys, "migrate-layers", "--dir", str(estates["default"] / "ssis"), "--sql", "nope")
    assert code == 2 and not doc["ok"]


def test_all_the_estate_sql_parses():
    for db, procs in M.procedures(M.DEFAULT).items():
        for name, body in procs.items():
            assert not [t for t in _parse(body) if isinstance(t, str)], f"{db}.{name}"


@pytest.mark.parametrize("sql, expected", [
    # a watermark moved forward is a log row, not a load
    ("UPDATE etl.dbo.Watermark SET LastValue = (SELECT MAX(Modified) FROM landing.dbo.GLEntry) WHERE Name = 'gl'",
     [("log", {"etl.dbo.watermark"})]),
    # a temp table carries what filled it to the statement that reads it
    ("SELECT ProductId, Name INTO #p FROM landing.dbo.Product WHERE Active = 1; "
     "INSERT INTO ods.dbo.Product (ProductId, Name) SELECT ProductId, UPPER(Name) FROM #p",
     [(None, set()), ("transform", {"ods.dbo.product"})]),
    # closing the current row and inserting the new one: SCD type 2 by hand
    ("UPDATE d SET IsCurrent = 0, ValidTo = GETDATE() FROM dw.dbo.DimCustomer d JOIN ods.dbo.Customer c "
     "ON c.CustomerId = d.CustomerId WHERE d.IsCurrent = 1 AND c.Name <> d.Name; "
     "INSERT INTO dw.dbo.DimCustomer (CustomerId, Name, IsCurrent) SELECT CustomerId, Name, 1 FROM ods.dbo.Customer",
     [("scd", {"dw.dbo.dimcustomer"}), ("scd", {"dw.dbo.dimcustomer"})]),
])
def test_statement_patterns(sql, expected):
    got = [(shape if writes else None, {w.lower() for w in writes}) for _, writes, shape in _sql_statements(sql)]
    assert got[-len(expected):] == expected
    if "#p" in sql:
        assert "landing.dbo.product" in {r.lower() for r in _sql_statements(sql)[-1][0]}


def test_the_answer_key_is_for_this_estate():
    """lab/mock-answer.json comes from running this estate on real SSIS (lab/lab.py mock). When the estate
    changes, run that again: a stale key would check a migration against loads that no longer exist."""
    key = Path(__file__).resolve().parents[1] / "lab" / "mock-answer.json"
    answer = json.loads(key.read_text(encoding="utf-8"))
    spec = M.spec_json(M.LAB)
    assert all(e["status"] == "succeeded" for e in answer["executions"])
    assert set(answer["tables"]) == {f"{db}.{t}" for db, d in spec["databases"].items() for t in d["tables"]}
    for name, table in answer["tables"].items():
        if "columns" in table:
            db, t = name.split(".", 1)
            defs = spec["databases"][db]["tables"][t]
            assert table["columns"] == [c.split()[0] for c in defs if c.split()[0] not in table["volatile"]], name
