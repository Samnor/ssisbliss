"""ssisbliss migrate-answer: an answer key from a test run. The columns that change from run to run, found in the
loads and the tables' defaults; a table's contents as the key keeps them. The lab checks the whole command against
the key the mock estate's own runner writes (lab.py mock)."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ssisbliss.ssis import answer, cli, dbtgen, layers
from ssisbliss.ssis.commands.migrate import read_estate

CLIMB = Path(__file__).resolve().parents[1] / "climb"


@pytest.fixture(autouse=True)
def no_user_config(monkeypatch, tmp_path):
    monkeypatch.setenv("SSISBLISS_CONFIG", str(tmp_path / "no-user-config.toml"))
    monkeypatch.chdir(tmp_path)


def run(capsys, *argv):
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


@pytest.fixture(scope="module")
def mock(tmp_path_factory):
    if not CLIMB.is_dir():
        pytest.skip("climb/ is only in the repository")
    sys.path.insert(0, str(CLIMB))
    import mockestate as M
    return M.build(tmp_path_factory.mktemp("mock"), M.LAB)


def test_the_mock_estates_volatile_columns_are_found(mock):
    packages, _ = read_estate(SimpleNamespace(env=None, server=None, dir=[str(mock / "ssis")]))
    loads = dbtgen.collect_loads(packages, layers.read_procedures(mock / "sql"))
    volatile, dated = answer.volatile_columns(loads)
    # what the mock's spec names by hand: the SCD's dates come from DECLARE @now = SYSDATETIME() in the procedure
    assert {t: sorted(c) for t, c in volatile.items()} == {"mock_dw.dbo.dimcustomer": ["ValidFrom", "ValidTo"]}
    assert "@now = GETDATE()" in volatile["mock_dw.dbo.dimcustomer"]["ValidFrom"]
    assert list(dated) == ["mock_mart_finance.dbo.budgetvsactual"] and "GETDATE()" in dated[
        "mock_mart_finance.dbo.budgetvsactual"]
    ddl = {f"{f.parts[-3]}.{f.stem}": f.read_text() for f in (mock / "sql").glob("*/Tables/*.sql")}
    defaults = answer.volatile_defaults(ddl)
    assert {t: sorted(c) for t, c in defaults.items()} == {
        "mock_audit.dbo.errorlog": ["LoggedAt"], "mock_audit.dbo.rowcounts": ["CountedAt"],
        "mock_etl.dbo.loadlog": ["LoggedAt"]}


@pytest.mark.parametrize("text, script, why", [
    ("SYSDATETIME()", "", "set from SYSDATETIME"),
    ("@[System::StartTime]", "", "set from @[System::StartTime]"),
    ("@now", "DECLARE @now DATETIME2 = GETUTCDATE()", "set from @now = GETUTCDATE()"),
    ("@run", "", "set from @run, which the load does not set (a parameter): check"),
    ("@max", "SELECT @max = MAX(Id) FROM t", None),             # set from the data: the same on every run
    ("Amount * 2", "", None),
])
def test_why_a_value_changes_from_run_to_run(text, script, why):
    assert answer._why(text, script) == why


def test_defaults_as_the_server_gives_them():
    got = answer.volatile_defaults({"db.dbo.t": "Stamp x DEFAULT (getdate())", "db.dbo.u": "Id x DEFAULT ((0))",
                                    "db.dbo.v": "RowGuid x DEFAULT (newid())"})
    assert got == {"db.dbo.t": {"Stamp": "DEFAULT GETDATE()"}, "db.dbo.v": {"RowGuid": "DEFAULT NEWID()"}}


class Cursor:
    """sys.columns, then the rows, as SQL Server would answer them."""

    def __init__(self, columns, rows):
        self.columns, self.rows, self.sql = columns, rows, []

    def execute(self, sql, *params):
        self.sql.append(sql)
        self.result = self.columns if "sys.columns" in sql else self.rows
        return self

    def fetchall(self):
        return self.result

    def fetchone(self):
        return self.result[0]


def test_a_tables_contents_as_the_key_keeps_them(monkeypatch):
    from decimal import Decimal
    cur = Cursor([("Id", "int"), ("Amount", "decimal"), ("At", "datetime2"), ("LoggedAt", "datetime2")],
                 [(1, Decimal("1.50"), "2026-12-03 10:00:00.1234567")])
    got = answer.contents(cur, "DB", "dbo", "T", ["loggedat"])
    assert got == {"columns": ["Id", "Amount", "At"], "types": ["int", "decimal", "datetime2"],
                   "volatile": ["LoggedAt"], "count": 1, "rows": [[1, "1.50", "2026-12-03 10:00:00.1234567"]]}
    assert "CONVERT(varchar(40), [At], 121)" in cur.sql[-1] and "LoggedAt" not in cur.sql[-1]
    assert cur.sql[-1].endswith("ORDER BY 1, 2, 3")
    monkeypatch.setattr(answer, "LARGE", 0)
    big = answer.contents(cur, "DB", "dbo", "T", [])
    assert "rows" not in big and len(big["sha256"]) == 64 and big["count"] == 1
    text = answer.dump({"tables": {"DB.dbo.T": got}})
    assert '\n    [1, "1.50", "2026-12-03 10:00:00.1234567"]\n' in text       # one row per line


def test_refusals(capsys, mock, tmp_path):
    out = tmp_path / "answer.json"
    code, doc = run(capsys, "migrate-answer", "--dir", str(mock / "ssis"), "--out", str(out))
    assert code == 2 and "--data-server" in doc["error"]
    code, doc = run(capsys, "migrate-answer", "--dir", str(mock / "ssis"), "--volatile", "T=Col", "--out", str(out))
    assert code == 2 and "DATABASE.SCHEMA.TABLE" in doc["error"]
    out.write_text("{}")
    code, doc = run(capsys, "migrate-answer", "--dir", str(mock / "ssis"), "--data-server", "x", "--out", str(out))
    assert code == 2 and "--force" in doc["error"]
