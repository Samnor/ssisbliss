"""ssisbliss migrate-verify: a migrated estate's tables against an answer key, row by row, as data."""
import json
from datetime import datetime
from decimal import Decimal

from ssisbliss.ssis import cli
from ssisbliss.ssis.verify import canon, compare, fabric_findings, identity_columns


def test_values_compare_as_data():
    assert canon("12.5000", "decimal") == canon(Decimal("12.5"), "decimal") == "12.5"
    assert canon("0.0000000000", "decimal") == "0"
    assert canon(True, "bit") == canon(1, "bit") == "1"
    assert canon("2026-08-05 19:10:44.1834171", "datetime2") == "2026-08-05 19:10:44.1834171"
    assert canon(datetime(2026, 8, 5, 19, 10, 44, 183417), "datetime2") == "2026-08-05 19:10:44.1834170"
    # a datetime is kept in 1/300 seconds: .183 and the .183333 a copy reads are the same instant
    assert canon("2026-08-05 20:10:44.183", "datetime") == canon(datetime(2026, 8, 5, 20, 10, 44, 183333), "datetime")
    assert canon("ABC-1", "uniqueidentifier") == "abc-1"
    assert canon("Björn Ärlig  ", "nvarchar") != canon("Björn Ärlig", "nvarchar")      # trailing spaces count
    assert canon("SMB", "varchar") != canon("smb", "varchar")                          # so does case


def _key(columns, types, rows):
    return {"columns": columns, "types": types, "volatile": [], "count": len(rows), "rows": rows}


MAPPING = {"dw.dbo.dimcustomer": {"target": "wh_gold.dbo.dimcustomer", "layer": "gold"},
           "dw.dbo.factsales": {"target": "wh_gold.dbo.factsales", "layer": "gold"},
           "etl.dbo.loadlog": {"target": "meta.dbo.loadlog", "layer": "meta"},
           "out.dbo.export": {"target": None, "layer": "serving"},
           "lnd.dbo.salesorder": {"target": "lh_bronze.dbo.salesorder", "layer": "bronze"}}


def test_surrogate_keys_compare_through_the_rows_they_stand_for():
    answer = {"DW.dbo.DimCustomer": _key(["CustomerKey", "CustomerNo"], ["int", "varchar"], [[1, "C2"], [2, "C1"]]),
              "DW.dbo.FactSales": _key(["CustomerKey", "Amount"], ["int", "decimal"],
                                       [[1, "10.0000"], [2, "5.0000"], [-1, "1.0000"]])}
    targets = {"wh_gold.dbo.dimcustomer": {"columns": ["CustomerKey", "CustomerNo"], "rows": [[1, "C1"], [2, "C2"]]},
               "wh_gold.dbo.factsales": {"columns": ["CustomerKey", "Amount"],
                                         "rows": [[2, Decimal("10")], [1, Decimal("5")], [-1, Decimal("1")]]}}
    got = compare(answer, MAPPING, targets, {"dw.dbo.dimcustomer": {"customerkey"}})
    assert {t["source"]: t["status"] for t in got["tables"]} == {"DW.dbo.DimCustomer": "same", "DW.dbo.FactSales": "same"}
    assert got["surrogates"] == ["customerkey (dw.dbo.dimcustomer)"]
    # without the database project's IDENTITY, the same numbers mean other customers
    plain = compare(answer, MAPPING, targets, {})
    assert {t["source"]: t["status"] for t in plain["tables"]}["DW.dbo.FactSales"] == "differs"


def test_what_differs_is_shown_side_by_side():
    answer = {"DW.dbo.FactSales": _key(["OrderId", "Amount"], ["int", "decimal"], [[1, "75.5062"], [2, "1.0000"]])}
    targets = {"wh_gold.dbo.factsales": {"columns": ["OrderId", "Amount"], "rows": [[1, Decimal("75.5063")], [2, 1]]}}
    (t,) = compare(answer, MAPPING, targets, {})["tables"]
    assert (t["status"], t["columns_differ"], t["rows"]["only_answer"]) == ("differs", ["amount"], 1)
    assert t["examples"] == [{"row": {"orderid": "1"}, "answer": {"amount": "75.5062"}, "target": {"amount": "75.5063"}}]


def test_the_seventh_digit_and_what_is_not_compared():
    answer = {"LND.dbo.SalesOrder": _key(["OrderId", "OrderDate"], ["int", "datetime2"],
                                         [[1, "2026-08-05 19:10:44.1834171"]]),
              "ETL.dbo.LoadLog": _key(["Package"], ["nvarchar"], [["x"]]),
              "OUT.dbo.Export": _key(["Amount"], ["decimal"], [["1"]]),
              "SRC.dbo.Customer": {"count": 20}}
    targets = {"lh_bronze.dbo.salesorder": {"columns": ["OrderId", "OrderDate"],
                                            "rows": [[1, datetime(2026, 8, 5, 19, 10, 44, 183417)]]},
               "meta.dbo.loadlog": None}
    got = {t["source"]: t["status"] for t in compare(answer, MAPPING, targets, {})["tables"]}
    assert got == {"LND.dbo.SalesOrder": "same_at_microseconds", "ETL.dbo.LoadLog": "replaced",
                   "OUT.dbo.Export": "not_migrated"}


def test_what_fabric_does_not_take():
    cols = [{"item": "wh", "table": "dbo.t", "column": "a", "type": "nvarchar", "precision": None,
             "collation": "Latin1_General_100_BIN2_UTF8"},
            {"item": "wh", "table": "dbo.t", "column": "b", "type": "datetime2", "precision": 7, "collation": None},
            {"item": "wh", "table": "dbo.t", "column": "c", "type": "varchar", "precision": None,
             "collation": "SQL_Latin1_General_CP1_CI_AS"},
            {"item": "wh", "table": "dbo.t", "column": "d", "type": "datetime2", "precision": 6, "collation": None}]
    found = fabric_findings(cols, [{"item": "wh", "table": "dbo.t", "column": "e"}])
    assert [(f["kind"], f["column"]) for f in found] == [
        ("fabric_type", "wh.dbo.t.a"), ("fabric_type", "wh.dbo.t.b"), ("fabric_collation", "wh.dbo.t.c"),
        ("fabric_default", "wh.dbo.t.e")]


def test_identity_columns_come_from_the_database_project(tmp_path):
    (tmp_path / "DW" / "Tables").mkdir(parents=True)
    (tmp_path / "DW" / "Tables" / "dbo.DimCustomer.sql").write_text(
        "CREATE TABLE dbo.DimCustomer (\n    CustomerKey int IDENTITY(1,1) NOT NULL PRIMARY KEY,\n    Name nvarchar(10)\n);")
    (tmp_path / "x.sql").write_text("USE [ETL];\nGO\nCREATE TABLE [dbo].[LoadLog] ([LogId] int IDENTITY NOT NULL, a int);")
    assert identity_columns(tmp_path) == {"dw.dbo.dimcustomer": {"customerkey"}, "etl.dbo.loadlog": {"logid"}}


def test_an_answer_key_that_is_not_one_is_refused(capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    code = cli.main(["migrate-verify", "--answer", "nope.json", "--target", "127.0.0.1,1"])
    assert code == 2 and "no such file" in json.loads(capsys.readouterr().out)["error"]
    (tmp_path / "k.json").write_text("{}")
    code = cli.main(["migrate-verify", "--answer", "k.json", "--target", "127.0.0.1,1"])
    assert code == 2 and "not an answer key" in json.loads(capsys.readouterr().out)["error"]
