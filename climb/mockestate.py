"""A mock SQL Server + SSIS estate for planning and checking a migration to Fabric, with no real data in it.

One specification is rendered three ways:
  - files an estate would have: SSIS project folders (.dtsx, .dtproj) and a database project (sql/<DB>/Tables,
    sql/<DB>/Procedures), so `migrate-layers --dir ssis --sql sql` reads it as it would an estate's own repository;
  - runnable T-SQL: DDL, stored procedures and seed data with the edge cases migrations break on, so the lab can
    load it and run the packages as the answer key (`lab/lab.py mock`: lab/tools/mock_build.cs reads spec.json);
  - spec.json: the same, as data, for builders on other platforms.

Twelve databases, more layers than a medallion:

  SRC_ERP, SRC_CRM  source systems (seeded, never written by packages)
  LANDING           loads from the sources: full loads, a watermark load, a stored procedure, a flat file fed by
                    a Python script
  STAGE             typed copies of LANDING, run by a master package (Execute Package tasks)
  ODS               cleansing: derived columns, lookups, a conditional split to a reject table, a temp table,
                    deduplication in a procedure, a Script task
  DW                dimensional: SCD type 2 in a hand-written procedure, a MERGE (type 1), a generated date
                    dimension, facts with lookups to unknown members, delete-and-insert by period
  DW_ARCHIVE        read-only history, read by a mart
  MART_SALES, MART_FINANCE   aggregates; one reads ODS directly (bypasses the core)
  OUTBOUND          an export to a flat file, and SQL built at run time
  ETL, AUDIT        load log, watermarks, error log from OnError event handlers

`RENAMED` gives the same estate under names that do not say what anything is. The seed data is deterministic.

The hard variant (`HARD`, `LAB_HARD`: names with "hard") adds what hand-written ETL procedures are made of, in a
thirteenth database, MART_OPS, and an account tree landed from the ERP: a recursive CTE, NOLOCK, a batch id
from SCOPE_IDENTITY(), TRY/CATCH, a temp table filled in steps with UPDATE, an UPDATE after the load, @@ROWCOUNT
logging, a cursor with a running total, PIVOT, FOR XML PATH and sp_executesql.
"""
from __future__ import annotations

import json
import random
from datetime import date, datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from estatecases import _cm, _file_cm, _id

DEFAULT = {"ERP": "SRC_ERP", "CRM": "SRC_CRM", "LND": "LANDING", "STG": "STAGE", "ODS": "ODS", "DW": "DW",
           "MS": "MART_SALES", "MF": "MART_FINANCE", "ARC": "DW_ARCHIVE", "OUT": "OUTBOUND", "ETL": "ETL",
           "AUD": "AUDIT", "OPS": "MART_OPS", "DimCustomer": "DimCustomer", "DimProduct": "DimProduct", "DimDate": "DimDate",
           "FactSales": "FactSales", "FactGL": "FactGL"}

RENAMED = {"ERP": "AFFAR", "CRM": "KUNDREG", "LND": "INLAS", "STG": "MELLAN", "ODS": "TVATT", "DW": "KARNA",
           "MS": "KARNA_FORSALJNING", "MF": "KARNA_EKONOMI", "ARC": "KARNA_HISTORIK", "OUT": "UTLAMNING",
           "ETL": "STYR", "AUD": "KVAL", "OPS": "KARNA_DRIFT", "DimCustomer": "Kund", "DimProduct": "Artikel", "DimDate": "Kalender",
           "FactSales": "Forsaljning", "FactGL": "Huvudbok"}

# role and Fabric layer per database (by the DEFAULT keys), once the procedures are read (--sql)
DATABASES = ("ERP", "CRM", "LND", "STG", "ODS", "DW", "MS", "MF", "ARC", "OUT", "ETL", "AUD", "OPS")
# In the AWS lab, next to the lab's own estate (which has an AUDIT and an OUTBOUND of its own).
LAB = {k: f"MOCK_{v}" if k in DATABASES else v for k, v in DEFAULT.items()}
HARD = {**DEFAULT, "hard": "1"}
LAB_HARD = {**LAB, "hard": "1"}

EXPECTED = {"ERP": ("source", "source"), "CRM": ("source", "source"), "LND": ("landing", "bronze"),
            "STG": ("copy", "bronze"), "ODS": ("cleansing", "silver"), "DW": ("dimensional", "gold"),
            "MS": ("mart", "gold"), "MF": ("mart", "gold"), "ARC": ("archive", "archive"),
            "OUT": ("export", "serving"), "ETL": ("control", "meta"), "AUD": ("control", "meta")}
EXPECTED_HARD = {**EXPECTED, "OPS": ("mart", "gold")}


# ----------------------------------------------------------------------------------------- tables --

def tables(n: dict[str, str]) -> dict[str, dict[str, list[str]]]:
    """database -> table (schema.name) -> column definitions."""
    out = _tables(n)
    if n.get("hard"):
        for db, tbls in _hard_tables(n).items():
            out.setdefault(db, {}).update(tbls)
    return out


def _hard_tables(n: dict[str, str]) -> dict[str, dict[str, list[str]]]:
    account = ["AccountNo varchar(10) NOT NULL PRIMARY KEY", "ParentAccountNo varchar(10) NULL",
               "Name nvarchar(100) NOT NULL"]
    return {
        n["ERP"]: {"dbo.Account": account},
        n["LND"]: {"dbo.Account": account},
        n["ETL"]: {"dbo.Batch": ["BatchId int IDENTITY(1,1) NOT NULL PRIMARY KEY", "Package nvarchar(200) NOT NULL",
                                 "StartedAt datetime2(3) NOT NULL DEFAULT SYSDATETIME()"]},
        n["OPS"]: {"dbo.AccountTree": ["AccountNo varchar(10) NOT NULL PRIMARY KEY", "ParentAccountNo varchar(10) NULL",
                                       "Level int NOT NULL", "Path varchar(200) NOT NULL", "TopAccount varchar(10) NOT NULL"],
                   "dbo.CustomerRank": ["CustomerKey int NOT NULL", "CustomerNo varchar(20) NOT NULL",
                                        "Amount decimal(38,4) NOT NULL", "Orders int NOT NULL", "Rnk int NOT NULL",
                                        "Tier varchar(10) NOT NULL", "BatchId int NOT NULL"],
                   "dbo.MonthlyTotals": ["YearMonth char(7) NOT NULL PRIMARY KEY", "Amount decimal(38,4) NOT NULL",
                                         "RunningAmount decimal(38,4) NOT NULL"],
                   "dbo.CategoryQuarter": ["Category nvarchar(50) NOT NULL", "Q1 decimal(38,4) NOT NULL",
                                           "Q2 decimal(38,4) NOT NULL", "Q3 decimal(38,4) NOT NULL",
                                           "Q4 decimal(38,4) NOT NULL", "Skus varchar(400) NULL"],
                   "dbo.SalesSnapshot": ["YearMonth char(7) NOT NULL", "Amount decimal(38,4) NOT NULL"]},
    }


def _tables(n: dict[str, str]) -> dict[str, dict[str, list[str]]]:
    customer_src = ["CustomerId int NOT NULL PRIMARY KEY", "CustomerNo varchar(20) NOT NULL", "Name nvarchar(100) NOT NULL",
                    "City nvarchar(50) NULL", "CountryCode char(2) NULL", "Email varchar(200) NULL",
                    "CreatedAt datetime NOT NULL", "ModifiedAt datetime NOT NULL"]
    product_src = ["ProductId int NOT NULL PRIMARY KEY", "Sku varchar(30) NULL", "Name nvarchar(100) NOT NULL",
                   "Category nvarchar(50) NULL", "ListPrice money NOT NULL", "Discontinued bit NOT NULL"]
    order_src = ["OrderId int NOT NULL PRIMARY KEY", "CustomerId int NOT NULL", "OrderDate datetime2(7) NOT NULL",
                 "Status char(1) NOT NULL", "Currency char(3) NOT NULL", "ModifiedAt datetime NOT NULL"]
    line_src = ["OrderId int NOT NULL", "LineNumber smallint NOT NULL", "ProductId int NOT NULL",
                "Quantity decimal(18,3) NOT NULL", "UnitPrice decimal(19,4) NOT NULL"]
    gl_src = ["EntryId bigint NOT NULL", "Account varchar(10) NOT NULL", "CostCenter varchar(10) NULL",
              "PostingDate date NOT NULL", "Amount decimal(38,10) NOT NULL", "Text nvarchar(200) NULL",
              "RowGuid uniqueidentifier NOT NULL"]
    country = ["CountryCode char(2) NOT NULL", "Name nvarchar(60) NOT NULL"]
    contact = ["ContactId int NOT NULL", "CustomerNo varchar(20) NOT NULL", "Email varchar(200) NULL",
               "Phone varchar(30) NULL", "Segment varchar(20) NULL", "UpdatedAt datetime2(3) NOT NULL"]
    log = ["LogId int IDENTITY(1,1) NOT NULL", "Package nvarchar(200) NOT NULL", "RowsLoaded int NOT NULL",
           "LoggedAt datetime2(3) NOT NULL DEFAULT SYSDATETIME()"]
    dim_customer = ["CustomerKey int IDENTITY(1,1) NOT NULL PRIMARY KEY", "CustomerNo varchar(20) NOT NULL",
                    "Name nvarchar(100) NOT NULL", "City nvarchar(50) NULL", "CountryName nvarchar(60) NULL",
                    "Segment varchar(20) NULL", "ValidFrom datetime2(0) NOT NULL", "ValidTo datetime2(0) NULL",
                    "IsCurrent bit NOT NULL"]
    return {
        n["ERP"]: {"dbo.Customer": customer_src, "dbo.Product": product_src, "dbo.SalesOrder": order_src,
                   "dbo.SalesOrderLine": line_src, "dbo.GLEntry": gl_src, "dbo.Country": country},
        n["CRM"]: {"dbo.Contact": contact},
        n["LND"]: {"dbo.Customer": customer_src, "dbo.Product": product_src, "dbo.SalesOrder": order_src,
                   "dbo.SalesOrderLine": line_src, "dbo.GLEntry": gl_src, "dbo.Country": country,
                   "dbo.Contact": contact,
                   "dbo.PriceRaw": ["Sku varchar(30) NULL", "Price varchar(20) NULL", "ValidFrom varchar(20) NULL"]},
        n["STG"]: {"dbo.Customer": customer_src, "dbo.Product": product_src, "dbo.SalesOrder": order_src,
                   "dbo.SalesOrderLine": line_src, "dbo.GLEntry": gl_src, "dbo.Country": country,
                   "dbo.Contact": contact,
                   "dbo.Price": ["Sku varchar(30) NULL", "Price decimal(19,4) NULL", "ValidFrom date NULL"]},
        n["ODS"]: {"dbo.Customer": ["CustomerNo varchar(20) NOT NULL", "Name nvarchar(100) NOT NULL",
                                    "City nvarchar(50) NULL", "CountryCode char(2) NOT NULL",
                                    "CountryName nvarchar(60) NULL", "Email varchar(200) NULL",
                                    "Segment varchar(20) NULL"],
                   "dbo.Product": ["Sku varchar(30) NOT NULL", "Name nvarchar(100) NOT NULL",
                                   "Category nvarchar(50) NOT NULL", "ListPrice money NOT NULL",
                                   "CurrentPrice decimal(19,4) NULL", "Discontinued bit NOT NULL"],
                   "dbo.SalesLine": ["OrderId int NOT NULL", "LineNumber smallint NOT NULL", "CustomerNo varchar(20) NULL",
                                     "Sku varchar(30) NULL", "OrderDate date NOT NULL", "Quantity decimal(18,3) NOT NULL",
                                     "Amount decimal(19,4) NOT NULL", "Currency char(3) NOT NULL"],
                   "dbo.SalesLineReject": ["OrderId int NOT NULL", "LineNumber smallint NOT NULL", "Status char(1) NOT NULL",
                                           "Quantity decimal(18,3) NOT NULL"],
                   "dbo.GLEntry": ["EntryId bigint NOT NULL", "Account varchar(10) NOT NULL", "CostCenter varchar(10) NOT NULL",
                                   "PostingDate date NOT NULL", "Amount decimal(38,10) NOT NULL", "Text nvarchar(200) NULL"]},
        n["DW"]: {f"dbo.{n['DimCustomer']}": dim_customer,
                  f"dbo.{n['DimProduct']}": ["ProductKey int IDENTITY(1,1) NOT NULL PRIMARY KEY", "Sku varchar(30) NOT NULL",
                                             "Name nvarchar(100) NOT NULL", "Category nvarchar(50) NOT NULL",
                                             "CurrentPrice decimal(19,4) NULL"],
                  f"dbo.{n['DimDate']}": ["DateKey int NOT NULL PRIMARY KEY", "Date date NOT NULL", "Year smallint NOT NULL",
                                          "Month tinyint NOT NULL", "YearMonth char(7) NOT NULL"],
                  f"dbo.{n['FactSales']}": ["DateKey int NOT NULL", "CustomerKey int NOT NULL", "ProductKey int NOT NULL",
                                            "OrderId int NOT NULL", "LineNumber smallint NOT NULL",
                                            "Quantity decimal(18,3) NOT NULL", "Amount decimal(19,4) NOT NULL"],
                  f"dbo.{n['FactGL']}": ["DateKey int NOT NULL", "Account varchar(10) NOT NULL",
                                         "CostCenter varchar(10) NOT NULL", "Amount decimal(38,10) NOT NULL"]},
        n["ARC"]: {"dbo.FactSalesHistory": ["DateKey int NOT NULL", "CustomerNo varchar(20) NOT NULL",
                                            "Sku varchar(30) NOT NULL", "Amount decimal(19,4) NOT NULL"]},
        n["MS"]: {"dbo.SalesByMonth": ["YearMonth char(7) NOT NULL", "Amount decimal(38,4) NOT NULL",
                                       "Orders int NOT NULL"],
                  "dbo.SalesByCustomer": ["CustomerKey int NOT NULL", "Amount decimal(38,4) NOT NULL"],
                  "dbo.SalesHistory": ["Year smallint NOT NULL", "Amount decimal(38,4) NOT NULL"]},
        n["MF"]: {"dbo.GLByAccount": ["YearMonth char(7) NOT NULL", "Account varchar(10) NOT NULL",
                                      "Amount decimal(38,10) NOT NULL"],
                  "dbo.BudgetVsActual": ["Account varchar(10) NOT NULL", "Actual decimal(38,10) NOT NULL"]},
        n["OUT"]: {"dbo.SalesExport": ["YearMonth char(7) NOT NULL", "Amount decimal(38,4) NOT NULL"]},
        n["ETL"]: {"dbo.LoadLog": log,
                   "dbo.Watermark": ["TableName varchar(100) NOT NULL PRIMARY KEY", "LastValue datetime2(7) NOT NULL"]},
        n["AUD"]: {"dbo.ErrorLog": ["ErrorId int IDENTITY(1,1) NOT NULL", "Package nvarchar(200) NULL",
                                    "Message nvarchar(4000) NULL", "LoggedAt datetime2(3) NOT NULL DEFAULT SYSDATETIME()"],
                   "dbo.RowCounts": ["TableName varchar(200) NOT NULL", "RowsCounted int NOT NULL",
                                     "CountedAt datetime2(3) NOT NULL DEFAULT SYSDATETIME()"]},
    }


def _cols(defs: list[str]) -> list[str]:
    return [d.split()[0] for d in defs if "IDENTITY" not in d and "DEFAULT" not in d]


# ------------------------------------------------------------------------------------ procedures --

def procedures(n: dict[str, str]) -> dict[str, dict[str, str]]:
    """database -> procedure (schema.name) -> CREATE PROCEDURE text."""
    out = _procedures(n)
    if n.get("hard"):
        for db, procs in _hard_procedures(n).items():
            out.setdefault(db, {}).update(procs)
    return out


def _hard_procedures(n: dict[str, str]) -> dict[str, dict[str, str]]:
    """As estates write them: each is what a migration meets in hand-written ETL."""
    LND, DW, ETL, AUD = n["LND"], n["DW"], n["ETL"], n["AUD"]
    DC, DD, FS = n["DimCustomer"], n["DimDate"], n["FactSales"]
    return {n["OPS"]: {
        # a recursive CTE over a hierarchy, read WITH (NOLOCK), its row count logged from @@ROWCOUNT
        "dbo.usp_Load_AccountTree": f"""CREATE PROCEDURE dbo.usp_Load_AccountTree
AS
BEGIN
    SET NOCOUNT ON;
    DECLARE @rows int;
    TRUNCATE TABLE dbo.AccountTree;
    WITH tree AS (
        SELECT a.AccountNo, a.ParentAccountNo, 1 AS Level, CAST(a.AccountNo AS varchar(200)) AS Path,
               a.AccountNo AS TopAccount
        FROM {LND}.dbo.Account a WITH (NOLOCK)
        WHERE a.ParentAccountNo IS NULL
        UNION ALL
        SELECT c.AccountNo, c.ParentAccountNo, t.Level + 1, CAST(t.Path + '/' + c.AccountNo AS varchar(200)),
               t.TopAccount
        FROM {LND}.dbo.Account c WITH (NOLOCK)
        JOIN tree t ON t.AccountNo = c.ParentAccountNo
    )
    INSERT INTO dbo.AccountTree (AccountNo, ParentAccountNo, Level, Path, TopAccount)
    SELECT AccountNo, ParentAccountNo, Level, Path, TopAccount FROM tree
    OPTION (MAXRECURSION 10);
    SET @rows = @@ROWCOUNT;
    INSERT INTO {ETL}.dbo.LoadLog (Package, RowsLoaded) VALUES (N'Ops_AccountTree', @rows);
END
""",
        # a batch id from SCOPE_IDENTITY(), TRY/CATCH, a temp table built in steps, an UPDATE after the load
        "dbo.usp_Load_CustomerRank": f"""CREATE PROCEDURE dbo.usp_Load_CustomerRank
AS
BEGIN
    SET NOCOUNT ON;
    SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;
    DECLARE @batch int, @rows int;
    INSERT INTO {ETL}.dbo.Batch (Package) VALUES (N'Ops_CustomerRank');
    SET @batch = SCOPE_IDENTITY();
    BEGIN TRY
        SELECT f.CustomerKey, SUM(f.Amount) AS Amount, COUNT(DISTINCT f.OrderId) AS Orders
        INTO #s
        FROM {DW}.dbo.{FS} f WITH (NOLOCK)
        GROUP BY f.CustomerKey;
        CREATE TABLE #r (CustomerKey int NOT NULL, Amount decimal(38,4) NOT NULL, Orders int NOT NULL,
                         Rnk int NULL, Tier varchar(10) NULL);
        INSERT INTO #r (CustomerKey, Amount, Orders) SELECT CustomerKey, Amount, Orders FROM #s;
        UPDATE r SET r.Rnk = x.Rnk
        FROM #r r JOIN (SELECT CustomerKey, RANK() OVER (ORDER BY Amount DESC) AS Rnk FROM #r) x
          ON x.CustomerKey = r.CustomerKey;
        UPDATE #r SET Tier = CASE WHEN Rnk <= 3 THEN 'Gold' WHEN Rnk <= 10 THEN 'Silver' ELSE 'Bronze' END;
        TRUNCATE TABLE dbo.CustomerRank;
        INSERT INTO dbo.CustomerRank (CustomerKey, CustomerNo, Amount, Orders, Rnk, Tier, BatchId)
        SELECT r.CustomerKey, ISNULL(d.CustomerNo, 'UNKNOWN'), r.Amount, r.Orders, r.Rnk, r.Tier, @batch
        FROM #r r
        LEFT JOIN {DW}.dbo.{DC} d WITH (NOLOCK) ON d.CustomerKey = r.CustomerKey AND d.IsCurrent = 1;
        SET @rows = @@ROWCOUNT;
        UPDATE dbo.CustomerRank SET Tier = 'Unknown' WHERE CustomerKey = -1;
        INSERT INTO {ETL}.dbo.LoadLog (Package, RowsLoaded) VALUES (N'Ops_CustomerRank', @rows);
    END TRY
    BEGIN CATCH
        INSERT INTO {AUD}.dbo.ErrorLog (Package, Message) VALUES (N'Ops_CustomerRank', ERROR_MESSAGE());
        THROW;
    END CATCH
END
""",
        # a cursor that keeps a running total, a row at a time
        "dbo.usp_Load_MonthlyTotals": f"""CREATE PROCEDURE dbo.usp_Load_MonthlyTotals
AS
BEGIN
    SET NOCOUNT ON;
    DECLARE @ym char(7), @amount decimal(38,4), @running decimal(38,4) = 0;
    TRUNCATE TABLE dbo.MonthlyTotals;
    DECLARE months CURSOR LOCAL FAST_FORWARD FOR
        SELECT d.YearMonth, SUM(f.Amount)
        FROM {DW}.dbo.{FS} f JOIN {DW}.dbo.{DD} d ON d.DateKey = f.DateKey
        GROUP BY d.YearMonth
        ORDER BY d.YearMonth;
    OPEN months;
    FETCH NEXT FROM months INTO @ym, @amount;
    WHILE @@FETCH_STATUS = 0
    BEGIN
        SET @running = @running + @amount;
        INSERT INTO dbo.MonthlyTotals (YearMonth, Amount, RunningAmount) VALUES (@ym, @amount, @running);
        FETCH NEXT FROM months INTO @ym, @amount;
    END
    CLOSE months;
    DEALLOCATE months;
END
""",
    }}


def _procedures(n: dict[str, str]) -> dict[str, dict[str, str]]:
    ERP, STG, ODS, DW, ETL = n["ERP"], n["STG"], n["ODS"], n["DW"], n["ETL"]
    dc = n["DimCustomer"]
    return {
        n["LND"]: {"dbo.usp_Load_GLEntry": f"""CREATE PROCEDURE dbo.usp_Load_GLEntry
AS
BEGIN
    SET NOCOUNT ON;
    DECLARE @last datetime2(7) = (SELECT LastValue FROM {ETL}.dbo.Watermark WHERE TableName = 'GLEntry');
    INSERT INTO dbo.GLEntry (EntryId, Account, CostCenter, PostingDate, Amount, Text, RowGuid)
    SELECT EntryId, Account, CostCenter, PostingDate, Amount, Text, RowGuid
    FROM {ERP}.dbo.GLEntry
    WHERE PostingDate > CAST(@last AS date);
    UPDATE {ETL}.dbo.Watermark SET LastValue = (SELECT MAX(PostingDate) FROM dbo.GLEntry) WHERE TableName = 'GLEntry';
END
"""},
        ODS: {"dbo.usp_Clean_GL": f"""CREATE PROCEDURE dbo.usp_Clean_GL
AS
BEGIN
    SET NOCOUNT ON;
    TRUNCATE TABLE dbo.GLEntry;
    WITH d AS (
        SELECT EntryId, Account, CostCenter, PostingDate, Amount, Text,
               ROW_NUMBER() OVER (PARTITION BY EntryId ORDER BY PostingDate DESC) AS rn
        FROM {STG}.dbo.GLEntry
    )
    INSERT INTO dbo.GLEntry (EntryId, Account, CostCenter, PostingDate, Amount, Text)
    SELECT EntryId, UPPER(LTRIM(RTRIM(Account))), ISNULL(CostCenter, 'NONE'), PostingDate, Amount, Text
    FROM d
    WHERE rn = 1;
END
"""},
        DW: {f"dbo.usp_Load_{dc}": f"""CREATE PROCEDURE dbo.usp_Load_{dc}
AS
BEGIN
    SET NOCOUNT ON;
    DECLARE @now datetime2(0) = SYSDATETIME();
    UPDATE d SET d.ValidTo = @now, d.IsCurrent = 0
    FROM dbo.{dc} d
    JOIN {ODS}.dbo.Customer s ON s.CustomerNo = d.CustomerNo
    WHERE d.IsCurrent = 1
      AND (d.Name <> s.Name OR ISNULL(d.City, N'') <> ISNULL(s.City, N'') OR ISNULL(d.Segment, '') <> ISNULL(s.Segment, ''));
    INSERT INTO dbo.{dc} (CustomerNo, Name, City, CountryName, Segment, ValidFrom, ValidTo, IsCurrent)
    SELECT s.CustomerNo, s.Name, s.City, s.CountryName, s.Segment, @now, NULL, 1
    FROM {ODS}.dbo.Customer s
    LEFT JOIN dbo.{dc} d ON d.CustomerNo = s.CustomerNo AND d.IsCurrent = 1
    WHERE d.CustomerNo IS NULL;
END
"""},
    }


# -------------------------------------------------------------------------------------- packages --

SRC, DST = "Microsoft.OLEDBSource", "Microsoft.OLEDBDestination"


def packages(n: dict[str, str]) -> dict[str, dict[str, dict]]:
    """project (= its database) -> package -> {"tasks": [...], "on_error": bool}. See _packages."""
    out = _packages(n)
    if n.get("hard"):
        LND, ERP, OPS, MS = n["LND"], n["ERP"], n["OPS"], n["MS"]
        DW, DP, DD, FS = n["DW"], n["DimProduct"], n["DimDate"], n["FactSales"]
        cols = "AccountNo, ParentAccountNo, Name"
        out[LND]["Load_Account"] = {"tasks": [("sql", LND, "TRUNCATE TABLE dbo.Account"),
                                              ("sql", LND, f"INSERT INTO dbo.Account ({cols}) SELECT {cols} "
                                                           f"FROM {ERP}.dbo.Account")]}
        out[OPS] = {
            "Ops_AccountTree": {"tasks": [("sql", OPS, "EXEC dbo.usp_Load_AccountTree")], "on_error": True},
            "Ops_CustomerRank": {"tasks": [("sql", OPS, "EXEC dbo.usp_Load_CustomerRank")]},
            "Ops_MonthlyTotals": {"tasks": [("sql", OPS, "EXEC dbo.usp_Load_MonthlyTotals")]},
            # PIVOT, and a list of SKUs put together with FOR XML PATH
            "Ops_CategoryQuarter": {"tasks": [
                ("sql", OPS, "TRUNCATE TABLE dbo.CategoryQuarter"),
                ("sql", OPS, f"INSERT INTO dbo.CategoryQuarter (Category, Q1, Q2, Q3, Q4, Skus) "
                             f"SELECT pv.Category, ISNULL(pv.[1], 0), ISNULL(pv.[2], 0), ISNULL(pv.[3], 0), ISNULL(pv.[4], 0), "
                             f"STUFF((SELECT ',' + p2.Sku FROM {DW}.dbo.{DP} p2 WHERE p2.Category = pv.Category "
                             f"ORDER BY p2.Sku FOR XML PATH('')), 1, 1, '') "
                             f"FROM (SELECT p.Category, DATEPART(quarter, d.Date) AS Q, f.Amount "
                             f"FROM {DW}.dbo.{FS} f JOIN {DW}.dbo.{DP} p ON p.ProductKey = f.ProductKey "
                             f"JOIN {DW}.dbo.{DD} d ON d.DateKey = f.DateKey) s "
                             f"PIVOT (SUM(Amount) FOR Q IN ([1], [2], [3], [4])) pv")]},
            # SQL in a string, run with sp_executesql
            "Ops_Snapshot": {"tasks": [
                ("sql", OPS, "TRUNCATE TABLE dbo.SalesSnapshot"),
                ("sql", OPS, f"DECLARE @sql nvarchar(max) = N'INSERT INTO dbo.SalesSnapshot (YearMonth, Amount) "
                             f"SELECT YearMonth, Amount FROM {MS}.dbo.SalesByMonth WHERE YearMonth <= @upto'; "
                             f"EXEC sp_executesql @sql, N'@upto char(7)', @upto = '2026-06'")]},
        }
    return out


def _packages(n: dict[str, str]) -> dict[str, dict[str, dict]]:
    """project (= its database) -> package -> {"tasks": [...], "on_error": bool}.

    Tasks: ("sql", DB, statement), ("expr", DB, expression) for SQL built at run time, ("flow", [components]),
    ("exec", child package), ("process", arguments), ("script", what it does).
    Components: ("src", DB, table or SELECT), ("dst", DB, table), ("derived", [(column, expression)]),
    ("convert", [(column, type)]), ("lookup", DB, query, [(column, reference column)], [returned columns], on no match),
    ("split", [(output, condition)], reject (DB, table) or None), ("agg", [group by], [(function, column, alias)]),
    ("filesrc", file, [columns]), ("filedst", file).
    """
    ERP, CRM, LND, STG, ODS, DW = n["ERP"], n["CRM"], n["LND"], n["STG"], n["ODS"], n["DW"]
    MS, MF, ARC, OUT, ETL = n["MS"], n["MF"], n["ARC"], n["OUT"], n["ETL"]
    DC, DP, DD, FS, FG = n["DimCustomer"], n["DimProduct"], n["DimDate"], n["FactSales"], n["FactGL"]
    t = tables(n)

    def log(pkg: str, table: str | None = None, db: str | None = None) -> tuple:
        rows = f"(SELECT COUNT(*) FROM {db}.{table})" if table else "0"
        return ("sql", ETL, f"INSERT INTO dbo.LoadLog (Package, RowsLoaded) SELECT N'{pkg}', {rows}")

    def copy_sql(src_db: str, table: str, dst_db: str, truncate: bool = True) -> list[tuple]:
        cols = ", ".join(_cols(t[dst_db][table]))
        return ([("sql", dst_db, f"TRUNCATE TABLE {table}")] if truncate else []) + \
            [("sql", dst_db, f"INSERT INTO {table} ({cols}) SELECT {cols} FROM {src_db}.{table}")]

    def flow_copy(src_db: str, table: str, dst_db: str, *middle: tuple) -> list[tuple]:
        return [("sql", dst_db, f"TRUNCATE TABLE {table}"), ("flow", [("src", src_db, table), *middle, ("dst", dst_db, table)])]

    landing = {
        "Load_Customer": {"tasks": [*flow_copy(ERP, "dbo.Customer", LND), log("Load_Customer", "dbo.Customer", LND)]},
        "Load_Product": {"tasks": [*copy_sql(ERP, "dbo.Product", LND), log("Load_Product")]},
        "Load_Country": {"tasks": copy_sql(ERP, "dbo.Country", LND)},
        "Load_SalesOrder": {"tasks": [
            ("sql", LND, f"INSERT INTO dbo.SalesOrder (OrderId, CustomerId, OrderDate, Status, Currency, ModifiedAt) "
                         f"SELECT o.OrderId, o.CustomerId, o.OrderDate, o.Status, o.Currency, o.ModifiedAt "
                         f"FROM {ERP}.dbo.SalesOrder o "
                         f"WHERE o.ModifiedAt > (SELECT w.LastValue FROM {ETL}.dbo.Watermark w WHERE w.TableName = 'SalesOrder')"),
            ("sql", ETL, f"UPDATE dbo.Watermark SET LastValue = (SELECT MAX(ModifiedAt) FROM {LND}.dbo.SalesOrder) "
                         f"WHERE TableName = 'SalesOrder'"),
            log("Load_SalesOrder")], "on_error": True},
        "Load_SalesOrderLine": {"tasks": [*copy_sql(ERP, "dbo.SalesOrderLine", LND), log("Load_SalesOrderLine")]},
        "Load_GLEntry": {"tasks": [("sql", LND, "EXEC dbo.usp_Load_GLEntry"), log("Load_GLEntry")], "on_error": True},
        "Load_Contact": {"tasks": flow_copy(CRM, "dbo.Contact", LND)},
        "Fetch_Prices": {"tasks": [
            ("process", "fetch_prices.py --out C:\\lab\\mock\\files\\prices.csv"),
            ("sql", LND, "TRUNCATE TABLE dbo.PriceRaw"),
            ("flow", [("filesrc", "prices", ["Sku", "Price", "ValidFrom"]), ("dst", LND, "dbo.PriceRaw")]),
            log("Fetch_Prices")]},
    }
    stage = {
        "Stage_Main": {"tasks": [("exec", p) for p in ("Stage_Customer", "Stage_Product", "Stage_SalesOrder",
                                                       "Stage_SalesOrderLine", "Stage_GLEntry", "Stage_Country",
                                                       "Stage_Contact", "Stage_Price")]},
        "Stage_Customer": {"tasks": flow_copy(LND, "dbo.Customer", STG)},
        "Stage_Product": {"tasks": copy_sql(LND, "dbo.Product", STG)},
        "Stage_SalesOrder": {"tasks": copy_sql(LND, "dbo.SalesOrder", STG)},
        "Stage_SalesOrderLine": {"tasks": copy_sql(LND, "dbo.SalesOrderLine", STG)},
        "Stage_GLEntry": {"tasks": copy_sql(LND, "dbo.GLEntry", STG, truncate=False)},   # incremental: appends
        "Stage_Country": {"tasks": copy_sql(LND, "dbo.Country", STG)},
        "Stage_Contact": {"tasks": copy_sql(LND, "dbo.Contact", STG)},
        "Stage_Price": {"tasks": [("sql", STG, "TRUNCATE TABLE dbo.Price"),
                                  ("flow", [("src", LND, "dbo.PriceRaw"),
                                            ("convert", [("Price", "numeric(19,4)"), ("ValidFrom", "dbDate")]),
                                            ("dst", STG, "dbo.Price")])]},
    }
    ods = {
        "Clean_Customer": {"tasks": [
            ("sql", ODS, "TRUNCATE TABLE dbo.Customer"),
            ("flow", [("src", STG, "SELECT CustomerNo, Name, City, CountryCode, Email FROM dbo.Customer"),
                      ("derived", [("Name", "TRIM(Name)"), ("CountryCode", 'UPPER(REPLACENULL(CountryCode, "SE"))'),
                                   ("Email", 'LOWER(TRIM(REPLACENULL(Email, "")))')]),
                      ("lookup", STG, "SELECT CountryCode, Name AS CountryName FROM dbo.Country",
                       [("CountryCode", "CountryCode")], ["CountryName"], "ignore"),
                      ("lookup", STG, "SELECT CustomerNo, MAX(Segment) AS Segment FROM dbo.Contact GROUP BY CustomerNo",
                       [("CustomerNo", "CustomerNo")], ["Segment"], "ignore"),
                      ("dst", ODS, "dbo.Customer")]),
            ("script", "Mail the data steward when customers lack a country"),
            log("Clean_Customer", "dbo.Customer", ODS)], "on_error": True},
        "Clean_Product": {"tasks": [
            ("sql", ODS, "TRUNCATE TABLE dbo.Product"),
            ("sql", ODS, f"SELECT Sku, Name, ISNULL(Category, N'Unknown') AS Category, ListPrice, Discontinued INTO #p "
                         f"FROM {STG}.dbo.Product WHERE Sku IS NOT NULL; "
                         f"INSERT INTO dbo.Product (Sku, Name, Category, ListPrice, CurrentPrice, Discontinued) "
                         f"SELECT p.Sku, p.Name, p.Category, p.ListPrice, pr.Price, p.Discontinued FROM #p p "
                         f"LEFT JOIN {STG}.dbo.Price pr ON pr.Sku = p.Sku "
                         f"AND pr.ValidFrom = (SELECT MAX(x.ValidFrom) FROM {STG}.dbo.Price x WHERE x.Sku = p.Sku)")]},
        "Clean_SalesOrder": {"tasks": [
            ("sql", ODS, "TRUNCATE TABLE dbo.SalesLine; TRUNCATE TABLE dbo.SalesLineReject"),
            ("flow", [("src", STG, "SELECT l.OrderId, l.LineNumber, c.CustomerNo, p.Sku, CAST(o.OrderDate AS date) AS OrderDate, "
                                   "l.Quantity, l.Quantity * l.UnitPrice AS Amount, o.Currency, o.Status "
                                   "FROM dbo.SalesOrderLine l JOIN dbo.SalesOrder o ON o.OrderId = l.OrderId "
                                   "LEFT JOIN dbo.Customer c ON c.CustomerId = o.CustomerId "
                                   "LEFT JOIN dbo.Product p ON p.ProductId = l.ProductId"),
                      ("split", [("Rejected", 'Quantity <= 0 || Status == "X"')], (ODS, "dbo.SalesLineReject")),
                      ("dst", ODS, "dbo.SalesLine")]),
            log("Clean_SalesOrder", "dbo.SalesLine", ODS)]},
        "Clean_GL": {"tasks": [("sql", ODS, "EXEC dbo.usp_Clean_GL"), log("Clean_GL")]},
    }
    dw = {
        "DW_Main": {"tasks": [("exec", p) for p in (f"Load_{DD}", f"Load_{DC}", f"Load_{DP}", f"Load_{FS}", f"Load_{FG}")]},
        f"Load_{DC}": {"tasks": [("sql", DW, f"EXEC dbo.usp_Load_{DC}"), log(f"Load_{DC}")], "on_error": True},
        f"Load_{DP}": {"tasks": [("sql", DW, f"MERGE dbo.{DP} AS t USING (SELECT Sku, Name, Category, CurrentPrice "
                                             f"FROM {ODS}.dbo.Product) AS s ON t.Sku = s.Sku "
                                             f"WHEN MATCHED AND (t.Name <> s.Name OR t.Category <> s.Category) THEN "
                                             f"UPDATE SET Name = s.Name, Category = s.Category, CurrentPrice = s.CurrentPrice "
                                             f"WHEN NOT MATCHED BY TARGET THEN INSERT (Sku, Name, Category, CurrentPrice) "
                                             f"VALUES (s.Sku, s.Name, s.Category, s.CurrentPrice);")]},
        f"Load_{DD}": {"tasks": [("sql", DW, f"IF NOT EXISTS (SELECT 1 FROM dbo.{DD}) BEGIN; "
                                             f"WITH n AS (SELECT TOP (4018) ROW_NUMBER() OVER (ORDER BY (SELECT NULL)) - 1 AS i "
                                             f"FROM sys.all_objects a CROSS JOIN sys.all_objects b) "
                                             f"INSERT INTO dbo.{DD} (DateKey, Date, Year, Month, YearMonth) "
                                             f"SELECT CONVERT(int, FORMAT(DATEADD(day, i, '2020-01-01'), 'yyyyMMdd')), "
                                             f"DATEADD(day, i, '2020-01-01'), YEAR(DATEADD(day, i, '2020-01-01')), "
                                             f"MONTH(DATEADD(day, i, '2020-01-01')), FORMAT(DATEADD(day, i, '2020-01-01'), 'yyyy-MM') "
                                             f"FROM n; END")]},
        f"Load_{FS}": {"tasks": [
            ("sql", DW, f"TRUNCATE TABLE dbo.{FS}"),
            ("flow", [("src", ODS, "SELECT OrderId, LineNumber, CustomerNo, Sku, OrderDate, Quantity, Amount FROM dbo.SalesLine"),
                      ("lookup", DW, f"SELECT CustomerKey, CustomerNo FROM dbo.{DC} WHERE IsCurrent = 1",
                       [("CustomerNo", "CustomerNo")], ["CustomerKey"], "ignore"),
                      ("lookup", DW, f"SELECT ProductKey, Sku FROM dbo.{DP}", [("Sku", "Sku")], ["ProductKey"], "ignore"),
                      ("derived", [("CustomerKey", "REPLACENULL(CustomerKey, -1)"), ("ProductKey", "REPLACENULL(ProductKey, -1)"),
                                   ("DateKey", '(DT_I4)((DT_WSTR,8)YEAR(OrderDate) + RIGHT("0" + (DT_WSTR,2)MONTH(OrderDate), 2) '
                                               '+ RIGHT("0" + (DT_WSTR,2)DAY(OrderDate), 2))')]),
                      ("dst", DW, f"dbo.{FS}")]),
            log(f"Load_{FS}", f"dbo.{FS}", DW)], "on_error": True},
        f"Load_{FG}": {"tasks": [
            ("sql", DW, f"DELETE f FROM dbo.{FG} f WHERE f.DateKey >= (SELECT MIN(CONVERT(int, FORMAT(PostingDate, 'yyyyMMdd'))) "
                        f"FROM {ODS}.dbo.GLEntry)"),
            ("sql", DW, f"INSERT INTO dbo.{FG} (DateKey, Account, CostCenter, Amount) "
                        f"SELECT d.DateKey, g.Account, g.CostCenter, SUM(g.Amount) FROM {ODS}.dbo.GLEntry g "
                        f"JOIN dbo.{DD} d ON d.Date = g.PostingDate GROUP BY d.DateKey, g.Account, g.CostCenter")]},
    }
    mart_sales = {
        "Sales_ByMonth": {"tasks": [
            ("sql", MS, "TRUNCATE TABLE dbo.SalesByMonth"),
            ("sql", MS, f"INSERT INTO dbo.SalesByMonth (YearMonth, Amount, Orders) SELECT d.YearMonth, SUM(f.Amount), "
                        f"COUNT(DISTINCT f.OrderId) FROM {DW}.dbo.{FS} f JOIN {DW}.dbo.{DD} d ON d.DateKey = f.DateKey "
                        f"GROUP BY d.YearMonth")]},
        "Sales_ByCustomer": {"tasks": [
            ("sql", MS, "TRUNCATE TABLE dbo.SalesByCustomer"),
            ("flow", [("src", DW, f"dbo.{FS}"), ("agg", ["CustomerKey"], [("sum", "Amount", "Amount")]),
                      ("dst", MS, "dbo.SalesByCustomer")])]},
        "Sales_History": {"tasks": [
            ("sql", MS, "TRUNCATE TABLE dbo.SalesHistory"),
            ("sql", MS, f"INSERT INTO dbo.SalesHistory (Year, Amount) SELECT y, SUM(a) FROM ("
                        f"SELECT d.Year AS y, f.Amount AS a FROM {DW}.dbo.{FS} f JOIN {DW}.dbo.{DD} d ON d.DateKey = f.DateKey "
                        f"UNION ALL SELECT h.DateKey / 10000, h.Amount FROM {ARC}.dbo.FactSalesHistory h) x GROUP BY y")]},
    }
    mart_finance = {
        "GL_ByAccount": {"tasks": [
            ("sql", MF, "TRUNCATE TABLE dbo.GLByAccount"),
            ("sql", MF, f"INSERT INTO dbo.GLByAccount (YearMonth, Account, Amount) SELECT d.YearMonth, f.Account, SUM(f.Amount) "
                        f"FROM {DW}.dbo.{FG} f JOIN {DW}.dbo.{DD} d ON d.DateKey = f.DateKey GROUP BY d.YearMonth, f.Account")]},
        "Budget_vs_Actual": {"tasks": [
            ("sql", MF, "TRUNCATE TABLE dbo.BudgetVsActual"),
            ("sql", MF, f"INSERT INTO dbo.BudgetVsActual (Account, Actual) SELECT g.Account, SUM(g.Amount) "
                        f"FROM {ODS}.dbo.GLEntry g WHERE YEAR(g.PostingDate) = YEAR(GETDATE()) GROUP BY g.Account")]},
    }
    outbound = {
        "Export_Sales": {"tasks": [
            ("sql", OUT, "TRUNCATE TABLE dbo.SalesExport"),
            ("sql", OUT, f"INSERT INTO dbo.SalesExport (YearMonth, Amount) SELECT YearMonth, Amount FROM {MS}.dbo.SalesByMonth"),
            ("flow", [("src", OUT, "dbo.SalesExport"), ("filedst", "sales_export")])]},
        "Export_ByParameter": {"tasks": [
            ("expr", OUT, '"SELECT * FROM " + @[$Package::SourceTable] + " WHERE YearMonth >= \'" + @[User::FromMonth] + "\'"')]},
    }
    return {LND: landing, STG: stage, ODS: ods, DW: dw, MS: mart_sales, MF: mart_finance, OUT: outbound}


# -------------------------------------------------------------------------------------- seed data --

def _q(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, datetime):
        return "'" + v.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + "'"      # datetime takes milliseconds
    if isinstance(v, date):
        return f"'{v.isoformat()}'"
    if isinstance(v, str) and v.startswith("decimal:"):
        return v[8:]
    return "N'" + str(v).replace("'", "''") + "'"


def seed(n: dict[str, str]) -> dict[str, dict[str, list[tuple]]]:
    out = _seed(n)
    if n.get("hard"):
        # two trees: the result accounts the GL posts to (4010 without the GL's trailing space), and a balance tree
        out[n["ERP"]]["dbo.Account"] = [
            ("1000", None, "Resultat"), ("3000", "1000", "Intäkter"), ("3010", "3000", "Försäljning varor"),
            ("3011", "3000", "Försäljning tjänster"), ("4000", "1000", "Kostnader"), ("4010", "4000", "Inköp"),
            ("5000", "4000", "Personal"), ("5010", "5000", "Löner"), ("6000", "4000", "Övrigt"),
            ("6110", "6000", "Kontorsmaterial"), ("7000", "1000", "Avskrivningar"),
            ("9000", None, "Balans"), ("9100", "9000", "Tillgångar"), ("9110", "9100", "Kassa")]
    return out


def _seed(n: dict[str, str]) -> dict[str, dict[str, list[tuple]]]:
    """database -> table -> rows (in the order of the table's columns), deterministic, with the edge cases
    migrations break on: trailing spaces, case, åäö, NULL against empty strings, unknown keys, rejected rows,
    tiny decimals, 7-digit fractional seconds."""
    r = random.Random(20261203)
    names = ["Anna Berg", "Åsa Öberg", "ACME AB", "Acme AB", "Björn Ärlig  ", "  Ceylan Kaya", "Daniel Ek", "Émile Zola",
             "Fia Ståhl", "Göran Persson", "Hanna Lind", "Ida Ödman", "Jens Holm", "Karin Åkesson", "Lars Ulf",
             "Maja Nyström", "Nils Ögren", "Olle Ljung", "Pia Sund", "Quentin Dahl"]
    cities = ["Stockholm", "Göteborg", "Malmö", "Umeå", None, "stockholm", "Täby", "Örebro"]
    countries = ["SE", "se", "NO", "FI", None, "DK"]
    t0 = datetime(2026, 1, 1, 8, 0, 0)
    customers = []
    for i, name in enumerate(names, 1):
        email = None if i % 7 == 0 else ("" if i % 5 == 0 else f"{name.strip().split()[0].lower()}{i}@example.com")
        customers.append((i, f"C{i:05d}", name, cities[i % len(cities)], countries[i % len(countries)], email,
                          t0 + timedelta(days=i), t0 + timedelta(days=i, hours=i)))
    products = []
    for i in range(1, 16):
        products.append((i, None if i == 13 else f"SKU-{i:04d}", f"Produkt {i}" + (" ä" if i % 4 == 0 else ""),
                         None if i % 6 == 0 else ["Verktyg", "Kontor", "Lager"][i % 3],
                         f"decimal:{r.randint(100, 99999) / 100:.4f}", i % 9 == 0))
    orders, lines = [], []
    for o in range(1, 121):
        cust = 9999 if o % 37 == 0 else r.randint(1, len(names))           # 9999: a customer the ERP does not have
        od = t0 + timedelta(days=r.randint(0, 300), seconds=r.randint(0, 86399), microseconds=r.randint(0, 999999))
        status = "X" if o % 19 == 0 else r.choice("OOOS")
        orders.append((o, cust, f"decimal:'{od.strftime('%Y-%m-%d %H:%M:%S.%f')}1'", status, r.choice(["SEK", "SEK", "EUR"]),
                       od + timedelta(hours=1)))
        for ln in range(1, r.randint(1, 4) + 1):
            qty = 0 if (o + ln) % 29 == 0 else (-1 if (o + ln) % 41 == 0 else r.randint(1, 20))
            lines.append((o, ln, r.randint(1, 15), f"decimal:{qty}.{r.randint(0, 999):03d}",
                          f"decimal:{r.randint(100, 500000) / 10000:.4f}"))
    gl = []
    for e in range(1, 201):
        amount = "0.0000000001" if e == 7 else f"{r.choice([-1, 1]) * r.randint(1, 10**9) / 10**4:.10f}"
        gl.append((e, r.choice(["3010", "3011", "4010 ", "5010", "6110"]), None if e % 11 == 0 else f"CC{e % 5}",
                   date(2026, 1, 1) + timedelta(days=r.randint(0, 330)), f"decimal:{amount}",
                   None if e % 13 == 0 else f"Verifikat {e} ö", f"decimal:'{_uuid(r)}'"))
    countries_table = [("SE", "Sverige"), ("NO", "Norge"), ("FI", "Finland"), ("DK", "Danmark")]
    contacts = []
    for i in range(1, 26):
        cno = f"C{((i - 1) % len(names)) + 1:05d}"
        contacts.append((i, cno, f"Kontakt{i}@Example.COM" if i % 3 else None, None if i % 4 else f"+46 70 {i:03d} 00",
                         [None, "Enterprise", "SMB", "smb"][i % 4], f"decimal:'2026-0{1 + i % 9}-1{i % 9} 10:00:00.123'"))
    history = [(20250101 + (i % 12) * 100, f"C{(i % 20) + 1:05d}", f"SKU-{(i % 15) + 1:04d}",
                f"decimal:{r.randint(100, 900000) / 100:.4f}") for i in range(60)]
    return {
        n["ERP"]: {"dbo.Customer": customers, "dbo.Product": products, "dbo.SalesOrder": orders,
                   "dbo.SalesOrderLine": lines, "dbo.GLEntry": gl, "dbo.Country": countries_table},
        n["CRM"]: {"dbo.Contact": contacts},
        n["ARC"]: {"dbo.FactSalesHistory": history},
        n["ETL"]: {"dbo.Watermark": [("SalesOrder", "decimal:'1900-01-01'"), ("GLEntry", "decimal:'1900-01-01'")]},
    }


def _uuid(r: random.Random) -> str:
    h = f"{r.getrandbits(128):032x}"
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def prices_csv(r: random.Random | None = None) -> str:
    r = r or random.Random(7)
    rows = ["Sku;Price;ValidFrom"]
    for i in range(1, 16):
        rows.append(f"SKU-{i:04d};{r.randint(100, 99999) / 100:.2f};2026-01-01")
        if i % 3 == 0:
            rows.append(f"SKU-{i:04d};{r.randint(100, 99999) / 100:.2f};2026-06-01")   # a later price
    rows.append(";12.50;2026-01-01")                                                   # a price without a SKU
    return "\n".join(rows) + "\n"


# --------------------------------------------------------------------------------------- rendering --

def _ddl(db: str, table: str, defs: list[str]) -> str:
    schema = table.split(".")[0]
    return (f"IF SCHEMA_ID(N'{schema}') IS NULL EXEC(N'CREATE SCHEMA [{schema}]');\n" if schema != "dbo" else "") + \
        f"CREATE TABLE {table} (\n    " + ",\n    ".join(defs) + "\n);\n"


def sql_files(n: dict[str, str]) -> dict[str, str]:
    """The database project: relative path -> text. sql/<DB>/Tables/*.sql, sql/<DB>/Procedures/*.sql, and
    seed/<DB>.sql with the seed data."""
    out = {}
    for db, tbls in tables(n).items():
        for table, defs in tbls.items():
            out[f"sql/{db}/Tables/{table}.sql"] = _ddl(db, table, defs)
    for db, procs in procedures(n).items():
        for proc, text in procs.items():
            out[f"sql/{db}/Procedures/{proc}.sql"] = text
    defs = tables(n)
    for db, tbls in seed(n).items():
        lines = [f"USE [{db}];", "SET NOCOUNT ON;"]
        for table, rows in tbls.items():
            cols = ", ".join(_cols(defs[db][table]))
            for i in range(0, len(rows), 100):
                values = ",\n    ".join("(" + ", ".join(_q(v) for v in row) + ")" for row in rows[i:i + 100])
                lines.append(f"INSERT INTO {table} ({cols}) VALUES\n    {values};")
        out[f"seed/{db}.sql"] = "\n".join(lines) + "\n"
    return out


def _props(**kw) -> str:
    return "".join(f'<property name="{k}">{escape(str(v))}</property>' for k, v in kw.items())


def _component(flow: str, i: int, comp: tuple) -> tuple[str, list[str], list[str]]:
    """(XML, databases, files) for one component, shaped like what Visual Studio saves (the parts a reader uses)."""
    kind = comp[0]
    name = f"{kind.capitalize()} {i}"
    ref = f"Package\\{flow}\\{name}"

    def conn(db: str, file: bool = False) -> str:
        return (f'<connections><connection refId="{ref}.Connections[{"FlatFileConnection" if file else "OleDbConnection"}]" '
                f'name="{"FlatFileConnection" if file else "OleDbConnection"}" '
                f'connectionManagerID="Package.ConnectionManagers[{db}]" '
                f'connectionManagerRefId="Package.ConnectionManagers[{db}]" /></connections>')

    def output_columns(cols: list[tuple[str, dict]]) -> str:
        return "".join(f'<outputColumn refId="{ref}.Outputs[Output].Columns[{c}]" name="{c}"><properties>'
                       f'{_props(**p)}</properties></outputColumn>' for c, p in cols)

    def element(cls: str, props: str, extra: str = "", outputs: str = "") -> str:
        return (f'<component refId="{ref}" componentClassID="{cls}" name="{name}"><properties>{props}</properties>'
                f'{extra}<outputs>{outputs}</outputs></component>')

    if kind == "src":
        db, what = comp[1], comp[2]
        props = _props(AccessMode=2, SqlCommand=what) if what.lstrip().upper().startswith("SELECT") else \
            _props(AccessMode=0, OpenRowset=f"[{what.split('.')[0]}].[{what.split('.')[1]}]")
        return element(SRC, props, conn(db)), [db], []
    if kind == "dst":
        db, table = comp[1], comp[2]
        return element(DST, _props(AccessMode=3, OpenRowset=f"[{table.split('.')[0]}].[{table.split('.')[1]}]"),
                       conn(db)), [db], []
    if kind == "derived":
        cols = [(c, {"Expression": e, "FriendlyExpression": e}) for c, e in comp[1]]
        return element("Microsoft.DerivedColumn", "", outputs=f'<output name="Derived Column Output">'
                                                              f'<outputColumns>{output_columns(cols)}</outputColumns></output>'), [], []
    if kind == "convert":
        cols = [(c, {"DataType": ty}) for c, ty in comp[1]]
        return element("Microsoft.DataConvert", "", outputs=f'<output name="Data Conversion Output"><outputColumns>'
                                                            f'{output_columns(cols)}</outputColumns></output>'), [], []
    if kind == "lookup":
        db, query, joins, returned, no_match = comp[1:6]
        inputs = "".join(f'<inputColumn name="{a}"><properties>{_props(JoinToReferenceColumn=b)}</properties></inputColumn>'
                         for a, b in joins)
        cols = [(c, {"CopyFromReferenceColumn": c}) for c in returned]
        # as SSIS saves it: no match is an error (NoMatchBehavior 0) that the match output ignores, or a row sent
        # to the no match output (1)
        ignore = ' errorRowDisposition="IgnoreFailure"' if no_match == "ignore" else ""
        return element("Microsoft.Lookup", _props(SqlCommand=query, NoMatchBehavior=1 if no_match == "redirect" else 0),
                       conn(db) + f"<inputs><input name=\"Lookup Input\"><inputColumns>{inputs}</inputColumns></input></inputs>",
                       f'<output name="Lookup Match Output"{ignore}><outputColumns>{output_columns(cols)}</outputColumns>'
                       f'</output>'), [db], []
    if kind == "split":
        outs = "".join(f'<output name="{o}"><properties>{_props(Expression=c, FriendlyExpression=c)}</properties></output>'
                       for o, c in comp[1])
        return element("Microsoft.ConditionalSplit", "", outputs=outs + '<output name="Conditional Split Default Output" />'), [], []
    if kind == "agg":
        cols = [(g, {"AggregationType": 0}) for g in comp[1]] + \
            [(alias, {"AggregationType": {"count": 3, "sum": 4, "avg": 5, "min": 6, "max": 7}[f], "SourceColumn": c})
             for f, c, alias in comp[2]]
        return element("Microsoft.Aggregate", "", outputs=f'<output name="Aggregate Output 1"><outputColumns>'
                                                          f'{output_columns(cols)}</outputColumns></output>'), [], []
    if kind == "filesrc":
        return element("Microsoft.FlatFileSource", "", conn(comp[1], file=True)), [], [comp[1]]
    if kind == "filedst":
        return element("Microsoft.FlatFileDestination", "", conn(comp[1], file=True)), [], [comp[1]]
    raise ValueError(kind)


# the output each kind of component passes its rows on by
_OUTPUT = {"src": "OLE DB Source Output", "derived": "Derived Column Output", "convert": "Data Conversion Output",
           "lookup": "Lookup Match Output", "split": "Conditional Split Default Output", "agg": "Aggregate Output 1",
           "filesrc": "Flat File Source Output"}


def dtsx(name: str, spec: dict) -> bytes:
    dbs, files, body = [], [], []

    def executable(i: int, task: tuple, prefix: str = "Package") -> str:
        kind = task[0]
        if kind in ("sql", "expr"):
            dbs.append(task[1])
            expr = (f'<DTS:PropertyExpression DTS:Name="SqlStatementSource">{escape(task[2])}</DTS:PropertyExpression>'
                    if kind == "expr" else "")
            sql = "SELECT 1" if kind == "expr" else task[2]
            return (f'<DTS:Executable DTS:refId="{prefix}\\SQL {i}" DTS:ExecutableType="Microsoft.ExecuteSQLTask" '
                    f'DTS:ObjectName="SQL {i}">{expr}<DTS:ObjectData><SQLTask:SqlTaskData '
                    f'xmlns:SQLTask="www.microsoft.com/sqlserver/dts/tasks/sqltask" SQLTask:Connection="{_id(task[1])}" '
                    f'SQLTask:SqlStatementSource={quoteattr(sql)} /></DTS:ObjectData></DTS:Executable>')
        if kind == "flow":
            flow, comps, paths = f"Flow {i}", [], []

            def path(a: str, out: str, b: str) -> None:
                paths.append(f'<path refId="Package\\{flow}.Paths[{escape(out)}]" name="{escape(out)}" '
                             f'startId="Package\\{flow}\\{a}.Outputs[{escape(out)}]" '
                             f'endId="Package\\{flow}\\{b}.Inputs[Input]" />')
            before = None
            for j, c in enumerate(task[1], 1):
                xml, d, f = _component(flow, j, c)
                comps.append(xml)
                dbs.extend(d)
                files.extend(f)
                me = f"{c[0].capitalize()} {j}"
                if before:
                    path(*before, me)
                before = (me, _OUTPUT.get(c[0], "Output"))
                if c[0] == "split" and c[2]:
                    xml, d, _ = _component(flow, 100 + j, ("dst", *c[2]))
                    comps.append(xml)
                    dbs.extend(d)
                    path(me, c[1][0][0], f"Dst {100 + j}")
            return (f'<DTS:Executable DTS:refId="{prefix}\\{flow}" DTS:ExecutableType="Microsoft.Pipeline" '
                    f'DTS:ObjectName="{flow}"><DTS:ObjectData><pipeline version="1"><components>{"".join(comps)}'
                    f'</components><paths>{"".join(paths)}</paths></pipeline></DTS:ObjectData></DTS:Executable>')
        if kind == "exec":
            return (f'<DTS:Executable DTS:refId="{prefix}\\Run {task[1]}" DTS:ExecutableType="Microsoft.ExecutePackageTask" '
                    f'DTS:ObjectName="Run {task[1]}"><DTS:ObjectData><ExecutePackageTask><UseProjectReference>True'
                    f'</UseProjectReference><PackageName>{task[1]}.dtsx</PackageName></ExecutePackageTask></DTS:ObjectData>'
                    f'</DTS:Executable>')
        if kind == "process":
            return (f'<DTS:Executable DTS:refId="{prefix}\\Run {i}" DTS:ExecutableType="Microsoft.ExecuteProcess" '
                    f'DTS:ObjectName="Run {i}"><DTS:ObjectData><ExecuteProcessData Executable="python.exe" '
                    f'Arguments={quoteattr(task[1])} /></DTS:ObjectData></DTS:Executable>')
        if kind == "script":
            return (f'<DTS:Executable DTS:refId="{prefix}\\Script {i}" DTS:ExecutableType="Microsoft.ScriptTask" '
                    f'DTS:ObjectName="Script {i}" DTS:Description={quoteattr(task[1])} />')
        raise ValueError(kind)

    body = [executable(i, task) for i, task in enumerate(spec["tasks"], 1)]
    handlers = ""
    if spec.get("on_error"):
        aud = spec["audit"]
        handlers = ('<DTS:EventHandlers><DTS:EventHandler DTS:refId="Package.EventHandlers[OnError]" '
                    'DTS:EventName="OnError"><DTS:Executables>'
                    + executable(1, ("sql", aud, "INSERT INTO dbo.ErrorLog (Package, Message) VALUES (?, ?)"),
                                 "Package.EventHandlers[OnError]")
                    + '</DTS:Executables></DTS:EventHandler></DTS:EventHandlers>')
    cms = "".join(_cm(d) for d in dict.fromkeys(dbs)) + "".join(_file_cm(f) for f in dict.fromkeys(files))
    return f"""<?xml version="1.0"?>
<DTS:Executable xmlns:DTS="www.microsoft.com/SqlServer/Dts" DTS:refId="Package" DTS:ExecutableType="Microsoft.Package"
  DTS:ObjectName="{name}" DTS:DTSID="{_id(name)}" DTS:ProtectionLevel="0">
  <DTS:ConnectionManagers>{cms}</DTS:ConnectionManagers>
  <DTS:Executables>{''.join(body)}</DTS:Executables>{handlers}
</DTS:Executable>
""".encode()


def build(root: Path, names: dict[str, str] = DEFAULT) -> Path:
    """The estate under root/mock: ssis/<PROJECT>/, sql/<DB>/, seed/, files/ and spec.json. Returns root/mock."""
    base = root / "mock"
    pk = packages(names)
    for project, pkgs in pk.items():
        d = base / "ssis" / project
        d.mkdir(parents=True, exist_ok=True)
        items = "".join(f'<SSIS:Package SSIS:Name="{p}.dtsx" SSIS:EntryPoint="1" />' for p in pkgs)
        (d / f"{project}.dtproj").write_text(
            f'<?xml version="1.0" encoding="utf-8"?><Project xmlns:SSIS="www.microsoft.com/SqlServer/SSIS">'
            f'<DeploymentModel>Project</DeploymentModel><DeploymentModelSpecificContent><Manifest>'
            f'<SSIS:Project SSIS:ProtectionLevel="DontSaveSensitive"><SSIS:Properties>'
            f'<SSIS:Property SSIS:Name="Name">{project}</SSIS:Property></SSIS:Properties>'
            f'<SSIS:Packages>{items}</SSIS:Packages></SSIS:Project></Manifest></DeploymentModelSpecificContent></Project>')
        for name, spec in pkgs.items():
            (d / f"{name}.dtsx").write_bytes(dtsx(name, {**spec, "audit": names["AUD"]}))
    for rel, text in sql_files(names).items():
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    (base / "files").mkdir(parents=True, exist_ok=True)
    (base / "files" / "prices.csv").write_text(prices_csv(), encoding="utf-8")
    (base / "spec.json").write_text(json.dumps(spec_json(names), indent=1, ensure_ascii=False), encoding="utf-8")
    return base


def spec_json(names: dict[str, str] = DEFAULT) -> dict:
    """Everything as data, for builders on other platforms (lab/tools/mock_build.cs, run by `lab/lab.py mock`)."""
    return {"databases": {db: {"tables": tbls} for db, tbls in tables(names).items()},
            "procedures": procedures(names),
            "projects": {p: {k: {"tasks": json.loads(json.dumps(v["tasks"])), "on_error": v.get("on_error", False)}
                             for k, v in pkgs.items()}
                         for p, pkgs in packages(names).items()},
            "audit": names["AUD"], "read_only": [names["ARC"]], "sources": [names["ERP"], names["CRM"], names["ARC"]],
            # columns set from the clock when a load runs: left out of an answer key
            "volatile": {f"{names['ETL']}.dbo.LoadLog": ["LoggedAt"], f"{names['AUD']}.dbo.ErrorLog": ["LoggedAt"],
                         f"{names['AUD']}.dbo.RowCounts": ["CountedAt"],
                         f"{names['DW']}.dbo.{names['DimCustomer']}": ["ValidFrom", "ValidTo"],
                         **({f"{names['ETL']}.dbo.Batch": ["StartedAt"], f"{names['OPS']}.dbo.CustomerRank": ["BatchId"]}
                            if names.get("hard") else {})}}


if __name__ == "__main__":
    import sys
    names = RENAMED if "--renamed" in sys.argv else LAB if "--lab" in sys.argv else DEFAULT
    if "--hard" in sys.argv:
        names = {**names, "hard": "1"}
    out = build(Path(next((a for a in sys.argv[1:] if not a.startswith("--")), ".")), names)
    print(out)
