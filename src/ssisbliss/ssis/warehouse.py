"""What a Fabric Warehouse would not run in a piece of T-SQL: a dbt model, as written or compiled, or the old
estate's own SQL.

Every rule names the Microsoft Learn page it comes from. For a function or a statement that is the page's
"Applies to" line: when it does not list "Warehouse in Microsoft Fabric", the Warehouse does not run it. The pages
were read on CHECKED; the surface changes quickly, so read them again before you trust an old result. A finding
has a status:

  unsupported   the page says a Warehouse does not run it
  preview       the page says it runs as a preview feature
  review        the pages leave it open: the Fabric syntax block leaves it out, or a hint is not listed

fabricsim runs a Warehouse's items in SQL Server, which runs all of these: this check is what stands for the rest.
"""
from __future__ import annotations

import re

CHECKED = "2026-12-03"
_LEARN = "https://learn.microsoft.com/en-us"
SURFACE = f"{_LEARN}/fabric/data-warehouse/tsql-surface-area"
TYPES = f"{_LEARN}/fabric/data-warehouse/data-types"
TABLES = f"{_LEARN}/fabric/data-warehouse/tables#limitations"
TEMP = f"{_LEARN}/fabric/data-warehouse/temp-tables#limitations"
TABLE_HINTS = f"{_LEARN}/sql/t-sql/queries/hints-transact-sql-table"
QUERY_HINTS = f"{_LEARN}/sql/t-sql/queries/hints-transact-sql-query?view=fabric"
FROM = f"{_LEARN}/sql/t-sql/queries/from-transact-sql"
CTAS = f"{_LEARN}/sql/t-sql/statements/create-table-as-select-azure-sql-data-warehouse"
INSERT = f"{_LEARN}/sql/t-sql/statements/insert-transact-sql"
TEMPORAL = f"{_LEARN}/sql/relational-databases/tables/temporal-tables"


def _fn(slug: str) -> str:
    return f"{_LEARN}/sql/t-sql/functions/{slug}-transact-sql"


def _lang(slug: str) -> str:
    return f"{_LEARN}/sql/t-sql/language-elements/{slug}-transact-sql"


# Functions and statements whose page's "Applies to" leaves out Warehouse in Microsoft Fabric, found in the text
# (strings and comments taken out). (name, pattern, what to do instead, source)
_TEXT_RULES = [
    ("NEWSEQUENTIALID", r"\bNEWSEQUENTIALID\s*\(", "NEWID(), or a key the load computes", _fn("newsequentialid")),
    ("SYSDATETIMEOFFSET", r"\bSYSDATETIMEOFFSET\s*\(", "SYSDATETIME() or SYSUTCDATETIME(): a Warehouse stores no "
     "datetimeoffset", _fn("sysdatetimeoffset")),
    ("SCOPE_IDENTITY", r"\bSCOPE_IDENTITY\s*\(", "read the key back by the business key", _fn("scope-identity")),
    ("IDENT_CURRENT", r"\bIDENT_CURRENT\s*\(", "MAX() of the key column", _fn("ident-current")),
    ("@@ROWCOUNT", r"@@ROWCOUNT\b", "COUNT(*) of what was loaded, or dbt's run results", _fn("rowcount")),
    ("FORMATMESSAGE", r"\bFORMATMESSAGE\s*\(", "CONCAT or FORMAT", _fn("formatmessage")),
    ("OPENQUERY", r"\bOPENQUERY\s*\(", "land the remote data in bronze", _fn("openquery")),
    ("OPENXML", r"\bOPENXML\s*\(", "parse the XML before it lands", _fn("openxml")),
    ("NEXT VALUE FOR", r"\bNEXT\s+VALUE\s+FOR\b", "an IDENTITY column, or ROW_NUMBER() over the new rows",
     f"{_LEARN}/sql/t-sql/functions/next-value-for-transact-sql"),
    ("CREATE SEQUENCE", r"\bCREATE\s+SEQUENCE\b", "an IDENTITY column", TABLES),
    ("cursor", r"\bCURSOR\s+(?:LOCAL|GLOBAL|FORWARD_ONLY|SCROLL|STATIC|KEYSET|DYNAMIC|FAST_FORWARD|READ_ONLY|FOR)\b",
     "a set-based statement", _lang("declare-cursor")),
    ("WAITFOR", r"\bWAITFOR\s+(?:DELAY|TIME)\b", "a Wait activity in the pipeline", _lang("waitfor")),
    ("SET ROWCOUNT", r"\bSET\s+ROWCOUNT\b", "TOP", SURFACE),
    ("SET TRANSACTION ISOLATION LEVEL", r"\bSET\s+TRANSACTION\s+ISOLATION\s+LEVEL\b", "leave it out: a Warehouse "
     "runs snapshot isolation", SURFACE),
    ("trigger", r"\bCREATE\s+(?:OR\s+ALTER\s+)?TRIGGER\b", "do in the load what the trigger did", TABLES),
    ("synonym", r"\bCREATE\s+SYNONYM\b", "a view, or the three-part name", TABLES),
    ("global temp table", r"(?<![\w#])##\w+", "a #temp table or a table in the Warehouse", TEMP),
    ("PREDICT", r"\bPREDICT\s*\(", "score the model outside the Warehouse", SURFACE),
    ("sp_showspaceused", r"\bsp_showspaceused\b", "leave it out", SURFACE),
    ("INSERT ... EXEC", r"\bINSERT\s+(?:INTO\s+)?[\w.\[\]#]+(?:\s*\([^()]*\))?\s+EXEC(?:UTE)?\b",
     "SELECT what the procedure returns, or let it insert", INSERT),
    ("FOR XML", r"\bFOR\s+XML\b", "STRING_AGG, or build the XML outside the Warehouse", SURFACE),
    # FROM's syntax for Fabric Data Warehouse has no FOR SYSTEM_TIME, and the temporal tables page's "Applies to"
    # names SQL database in Fabric, not Warehouse
    ("FOR SYSTEM_TIME", r"\bFOR\s+SYSTEM_TIME\s+(?:AS\s+OF|FROM|BETWEEN|CONTAINED\s+IN|ALL)\b",
     "a history table the load keeps (a dbt snapshot), or time travel: OPTION (FOR TIMESTAMP AS OF ...) for up to "
     "the retention period", FROM),
    ("temporal table", r"\bPERIOD\s+FOR\s+SYSTEM_TIME\b|\bSYSTEM_VERSIONING\s*=\s*ON\b",
     "a dbt snapshot keeps the history; land the history table as it is", TEMPORAL),
]
_TEXT = [(n, re.compile(p, re.I), d, s) for n, p, d, s in _TEXT_RULES]

# Types a Warehouse does not store, and what it stores instead (the data types page)
_TYPES = {"money": "decimal(19,4)", "smallmoney": "decimal(10,4)", "datetime": "datetime2(3)",
          "smalldatetime": "datetime2(0)", "datetimeoffset": "datetime2(6), converted with AT TIME ZONE",
          "nchar": "char (in a UTF-8 collation, 4 bytes a character)", "nvarchar": "varchar (in a UTF-8 collation, "
          "4 bytes a character)", "text": "varchar(max)", "ntext": "varchar(max)", "image": "varbinary(max)",
          "tinyint": "smallint", "geography": "varbinary (WKB) or varchar (WKT)",
          "geometry": "varbinary (WKB) or varchar (WKT)", "json": "varchar", "xml": "varchar (no equivalent)"}
_PRECISE = ("datetime2", "time")
# Query hints the Fabric page lists as Warehouse's own, and those it labels for other products only
_HINTS_OK = {"FORCE", "HASH GROUP", "ORDER GROUP", "CONCAT UNION", "HASH UNION", "MERGE UNION", "USE", "LABEL",
             "FOR TIMESTAMP"}
_HINTS_NO = {"MAXDOP", "MAX_GRANT_PERCENT", "MIN_GRANT_PERCENT", "NO_PERFORMANCE_SPOOL",
             "IGNORE_NONCLUSTERED_COLUMNSTORE_INDEX", "DISABLE_OPTIMIZED_PLAN_FORCING"}
_SYSTEM = ("sys", "information_schema")
_DML = re.compile(r"\s*(?:WITH|SELECT|INSERT|UPDATE|DELETE|MERGE|CREATE\s+(?:OR\s+ALTER\s+)?(?:VIEW|TABLE))\b", re.I)


def strip_jinja(text: str) -> list[str]:
    """A dbt model as the T-SQL it runs: source() and ref() become names, config() goes. An {% if %} gives two
    texts, one with each branch (an incremental model's first run and its later runs), each checked."""
    text = re.sub(r"\{#.*?#\}", "", text, flags=re.S)
    text = re.sub(r"\{\{\s*ssisbliss_rows\(\)\s*\}\}", "select 1 as n", text)
    text = re.sub(r"\{\{\s*(?:source|ref)\(([^)]*)\)\s*\}\}",
                  lambda m: "dbt_" + "_".join(re.findall(r"\w+", m.group(1))), text)
    text = re.sub(r"\{\{\s*this\s*\}\}", "dbt_this", text)
    text = re.sub(r"\{\{\s*config\(.*?\)\s*\}\}", "", text, flags=re.S)
    text = re.sub(r"\{\{.*?\}\}", "dbt_expression", text, flags=re.S)
    branch = re.compile(r"\{%-?\s*if\b.*?%\}(.*?)(?:\{%-?\s*else\s*-?%\}(.*?))?\{%-?\s*endif\s*-?%\}", re.S)
    texts = [branch.sub(lambda m: m.group(1), text)]
    if branch.search(text):
        texts.append(branch.sub(lambda m: m.group(2) or "", text))
    return [re.sub(r"\{%-?.*?-?%\}", "", t, flags=re.S) for t in texts]


def _plain(text: str) -> str:
    """The text without comments and string literals, for the text rules."""
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    text = re.sub(r"--[^\n]*", " ", text)
    return re.sub(r"N?'(?:[^']|'')*'", "''", text)


def _finding(rule: str, status: str, what: str, instead: str, source: str) -> dict:
    return {"rule": rule, "status": status, "what": what[:160], "instead": instead, "source": source}


def check(sql: str, persisted: bool = True) -> list[dict]:
    """What a Warehouse would not run in `sql` (T-SQL, jinja taken out). persisted: the outermost SELECT's columns
    become a table's or a view's (a dbt model), so their types must be ones a Warehouse stores."""
    import logging

    from sqlglot import exp

    found: list[dict] = []
    plain = _plain(sql)
    for name, pattern, instead, source in _TEXT:
        for m in pattern.finditer(plain):
            found.append(_finding(name, "unsupported", m.group(0).strip(), instead, source))
    quiet = logging.getLogger("sqlglot")
    level, quiet.level = quiet.level, logging.ERROR
    try:
        for piece, tree in _statements(sql):
            if tree is not None:
                found += _tree(tree, persisted, exp)
            elif _DML.match(piece) and not any(p.search(_plain(piece)) for _, p, _, _ in _TEXT):
                found.append(_finding("not parsed", "review", " ".join(piece.split()), "check it by hand: only the "
                                      "text rules ran", SURFACE))
    finally:
        quiet.level = level
    return _unique(found)


def _statements(sql: str) -> list[tuple[str, object]]:
    """(text, tree) per statement, read as migrate-layers reads SQL (IF blocks opened); tree None for one that does
    not parse, or that sqlglot keeps only as text (a Command)."""
    from sqlglot import exp

    from . import layers
    out = []
    for t in layers.flatten(layers._parse(sql)):
        if isinstance(t, str):
            out.append((t, None))
        elif isinstance(t, exp.Command):
            out.append((t.sql(dialect="tsql"), None))
        else:
            out.append((t.sql(dialect="tsql"), t))
    return out


def _unique(found: list[dict]) -> list[dict]:
    seen, out = set(), []
    for f in found:
        key = (f["rule"], f["what"])
        if key not in seen:
            seen.add(key)
            out.append(f)
    return out


def _tree(tree, persisted: bool, exp) -> list[dict]:
    found = []
    for tbl in tree.find_all(exp.Table):
        for hint in tbl.args.get("hints") or []:
            found.append(_finding("table hint", "unsupported", f"{tbl.name} " + hint.sql(dialect="tsql"),
                                  "leave it out: a Warehouse runs snapshot isolation", TABLE_HINTS))
        if tbl.args.get("pivots"):
            found.append(_finding("PIVOT", "review", tbl.args["pivots"][0].sql(dialect="tsql"),
                                  "the Fabric syntax of FROM leaves PIVOT out: a CASE per value with GROUP BY is sure",
                                  FROM))
        catalog = tbl.args.get("catalog")
        if catalog is not None and isinstance(tbl.this, exp.Dot):
            found.append(_finding("linked server", "review", tbl.sql(dialect="tsql"), "a four-part name reads a linked "
                                  "server: land that data in bronze", FROM))
        if isinstance(tbl.this, exp.Anonymous) and tbl.this.name.upper() == "STRING_SPLIT" and \
                len(tbl.this.expressions) > 2:
            found.append(_finding("STRING_SPLIT enable_ordinal", "unsupported", tbl.sql(dialect="tsql"),
                                  "ROW_NUMBER() over the parts", _fn("string-split")))
        if isinstance(tbl.this, exp.Anonymous) and tbl.this.name.upper() == "OPENROWSET" and \
                "BULK" not in tbl.sql(dialect="tsql").upper():
            found.append(_finding("OPENROWSET", "unsupported", tbl.sql(dialect="tsql"), "OPENROWSET(BULK ...) over "
                                  "files in OneLake, or land the data in bronze", _fn("openrowset")))
    for opt in tree.find_all(exp.QueryOption):
        if opt.find_ancestor(exp.ForClause) is not None:
            continue
        name = opt.this.name.upper() if opt.this is not None else ""
        text = opt.sql(dialect="tsql")
        if name in _HINTS_NO:
            found.append(_finding("query hint", "unsupported", text, "leave it out", QUERY_HINTS))
        elif not any(text.upper().startswith(h) for h in _HINTS_OK):
            found.append(_finding("query hint", "review", text, "the Fabric page does not list it: leave it out",
                                  QUERY_HINTS))
    for fc in tree.find_all(exp.ForClause):
        if fc.args.get("kind", "").upper() == "JSON" and fc.find_ancestor(exp.Subquery) is not None:
            found.append(_finding("FOR JSON in a subquery", "unsupported", fc.sql(dialect="tsql"),
                                  "FOR JSON must be the query's last operator", SURFACE))
    for cte in tree.find_all(exp.CTE):
        name = cte.alias_or_name.lower()
        if any(t.name.lower() == name and not t.db for t in cte.this.find_all(exp.Table)):
            found.append(_finding("recursive CTE", "unsupported", f"{name} reads itself", "a numbers table or a "
                                  "fixed number of joins", SURFACE))
        if cte.this.find(exp.With) is not None:
            found.append(_finding("nested CTE", "preview", f"{name} has a WITH of its own", "move the inner CTEs "
                                  "up beside it", SURFACE))
    tables = [t for t in tree.find_all(exp.Table) if isinstance(t.this, exp.Identifier)]
    system = [t for t in tables if (t.db or "").lower() in _SYSTEM]
    if system and len(system) < len(tables):
        found.append(_finding("system and user tables", "unsupported", ", ".join(sorted({f"{t.db}.{t.name}"
                              for t in system})), "one query reads system views and user tables: take what it needs "
                              "from the system views in a query of its own", SURFACE))
    for col in tree.find_all(exp.ColumnDef):
        if col.find(exp.ComputedColumnConstraint) is not None:
            found.append(_finding("computed column", "unsupported", col.sql(dialect="tsql"),
                                  "compute it in the load or a view", TABLES))
        kind = col.args.get("kind")
        if kind is not None:
            found += _type(kind, f"column {col.name}")
    if isinstance(tree, exp.Create) and (tree.args.get("kind") or "").upper() == "TABLE" and \
            isinstance(tree.expression, exp.Query) and re.search(r"(?<![@\w])@\w+", tree.expression.sql(dialect="tsql")):
        found.append(_finding("variable in CTAS", "unsupported", tree.sql(dialect="tsql"), "put the value in a CTE, "
                              "or INSERT ... SELECT into a created table", CTAS))
    if persisted:
        query = tree.expression if isinstance(tree, (exp.Create, exp.Insert)) else tree
        for select in _outer_selects(query, exp):
            for e in select.expressions:
                inner = e.this if isinstance(e, exp.Alias) else e
                to = inner.args.get("to") if isinstance(inner, (exp.Cast, exp.TryCast)) else \
                    inner.this if isinstance(inner, exp.Convert) else None
                if isinstance(to, exp.DataType):
                    found += _type(to, f"column {e.alias_or_name}")
    return found


def _outer_selects(query, exp) -> list:
    if isinstance(query, exp.SetOperation):
        return _outer_selects(query.this, exp) + _outer_selects(query.expression, exp)
    if isinstance(query, exp.Subquery):
        return _outer_selects(query.this, exp)
    return [query] if isinstance(query, exp.Select) else []


def _type(dt, where: str) -> list[dict]:
    text = dt.sql(dialect="tsql")
    base = re.match(r"\w+", text)
    name = base.group(0).lower() if base else ""
    if name in _TYPES:
        return [_finding("type", "unsupported", f"{where} {text}", _TYPES[name], TYPES)]
    if name in _PRECISE:
        digits = re.search(r"\((\d+)\)", text)
        if digits is None or int(digits.group(1)) > 6:
            return [_finding("type", "unsupported", f"{where} {text}", f"{name}(6): a Warehouse keeps six fractional "
                             f"digits", TYPES)]
    return []
