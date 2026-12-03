"""An answer key from a test run of the old estate (ssisbliss migrate-answer): what the packages wrote, read back
from the server they ran on, in the format migrate-verify checks a migration against (lab/mock-answer.json).

Every table the packages write is kept with its rows, sorted; a source system's or archive's tables only with
their row count. Dates and times are read as SQL Server writes them (style 121, all seven digits of a
datetime2(7)), so no driver rounds them. A table of more than LARGE rows is kept as a hash of its rows.

Columns whose values change from run to run are volatile: kept out of the rows and named, so a rerun or a
migration is not counted as different for them. They are found in the estate itself:
  - a default constraint with the clock or NEWID() (LoggedAt DEFAULT SYSDATETIME());
  - a load that sets the column from the clock, NEWID() or a variable (ValidFrom = @now, the SSIS StartTime);
  - a variable set from SCOPE_IDENTITY() (a batch id: the key of the run's own row in a batch table).
A table whose loads filter on the clock (WHERE YEAR(d) = YEAR(GETDATE())) is named too: its rows depend on the
day it runs.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, time
from decimal import Decimal

from .dbtgen import Load

LARGE = 1000
_CLOCK = re.compile(r"\b(GETDATE|GETUTCDATE|SYSDATETIME|SYSUTCDATETIME|SYSDATETIMEOFFSET|CURRENT_TIMESTAMP|NEWID|"
                    r"NEWSEQUENTIALID)\b|@\[System::(StartTime|ContainerStartTime|CreationDate|ExecutionInstanceGUID)\]",
                    re.I)
_VARIABLE = re.compile(r"(?<![@\w])@\w+")
# a key the run gives itself: the identity of a row it just inserted (a batch or run table)
_RUN_ID = re.compile(r"\bSCOPE_IDENTITY\s*\(|@@IDENTITY\b|\bIDENT_CURRENT\s*\(", re.I)
_TIMES = ("datetime", "datetime2", "smalldatetime", "time", "datetimeoffset")


def _assigned(name: str, script: str) -> str | None:
    """What a T-SQL variable is first set to in the script (DECLARE @v type = x, SET @v = x, SELECT @v = x)."""
    from .tsqlrewrite import assigned
    found = assigned(name, script)
    return found[0] if found else None


def _fetched(name: str, script: str) -> bool:
    """True when FETCH ... INTO sets the variable."""
    return any(re.search(rf"{re.escape(name)}\b", into, re.I)
               for into in re.findall(r"\bFETCH\b[^;]*?\bINTO\s+(@\w+(?:\s*,\s*@\w+)*)", script, re.I))


def _why(text: str, script: str = "") -> str | None:
    """Why a value written from `text` changes from run to run, or None. A variable counts by what the script sets
    it to; one the script does not set (a parameter, an SSIS variable) may be anything, so it counts too."""
    m = _CLOCK.search(text)
    if m:
        return f"set from {m.group(0)}"
    for m in _VARIABLE.finditer(text):
        if _fetched(m.group(0), script):
            continue                         # a cursor's row: what the cursor's SELECT reads, not a parameter
        value = _assigned(m.group(0), script)
        if value is None:
            return f"set from {m.group(0)}, which the load does not set (a parameter): check"
        if _CLOCK.search(value) or _RUN_ID.search(value):
            return f"set from {m.group(0)} = {value}"
    return None


_DEFAULT = re.compile(r"^\s*\[?(\w+)\]?\s+\w+.*?\bDEFAULT\b(?:\s*\()?\s*(\w+)", re.I | re.M)


def volatile_defaults(ddl: dict[str, str]) -> dict[str, dict[str, str]]:
    """db.schema.table -> column -> why, for columns whose default is the clock or NEWID() (CREATE TABLE text, or
    sys.default_constraints' definitions as 'column DEFAULT (definition)')."""
    out: dict[str, dict[str, str]] = {}
    for table, text in ddl.items():
        for m in _DEFAULT.finditer(text):
            if _CLOCK.fullmatch(m.group(2)):
                out.setdefault(table.lower(), {})[m.group(1)] = f"DEFAULT {m.group(2).upper()}()"
    return out


def volatile_columns(loads: dict[str, list[Load]]) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    """(db.schema.table -> column -> why, db.schema.table -> why its rows depend on the day) from the loads."""
    from sqlglot import exp
    out: dict[str, dict[str, str]] = {}
    dated: dict[str, str] = {}
    for table, ls in loads.items():
        for load in ls:
            found: dict[str, str] = {}
            t = load.tree
            script = "\n".join(x if isinstance(x, str) else x.sql(dialect="tsql") for x in load.text)
            if isinstance(t, exp.Insert) and t.expression is not None:
                cols = [i.name for i in t.this.expressions] if isinstance(t.this, exp.Schema) else []
                query = t.expression
                first = query
                while isinstance(first, exp.SetOperation):
                    first = first.this
                values = first.expressions if isinstance(first, exp.Select) else \
                    (query.expressions[0].expressions if isinstance(query, exp.Values) else [])
                for c, v in zip(cols, values, strict=False):
                    why = _why(v.sql(dialect="tsql"), script)
                    if why:
                        found[c] = why
                where = query.find(exp.Where)
                if where is not None and _CLOCK.search(where.sql(dialect="tsql")):
                    dated[table] = f"{load.where} filters on the clock: {where.sql(dialect='tsql')[:120]}"
            elif isinstance(t, exp.Update):
                for e in t.expressions:
                    if isinstance(e, exp.EQ) and (why := _why(e.expression.sql(dialect="tsql"), script)):
                        found[e.this.name] = why
            elif isinstance(t, exp.Merge):
                for w in t.find_all(exp.When):
                    action = w.args.get("then")
                    if isinstance(action, exp.Update):
                        for e in action.expressions:
                            if isinstance(e, exp.EQ) and (why := _why(e.expression.sql(dialect="tsql"), script)):
                                found[e.this.name] = why
                    elif isinstance(action, exp.Insert) and isinstance(action.expression, exp.Tuple):
                        cols = [c.name for c in action.this.expressions] if action.this is not None else []
                        for c, v in zip(cols, action.expression.expressions, strict=False):
                            if why := _why(v.sql(dialect="tsql"), script):
                                found[c] = why
            elif load.flow is not None:
                for c in load.flow.components:
                    for col in c.element.iter():
                        if col.tag not in ("outputColumn", "inputColumn"):
                            continue
                        props = {p.get("name"): p.text or "" for p in col.findall("properties/property")}
                        text = props.get("FriendlyExpression") or props.get("Expression") or ""
                        clock = _CLOCK.search(text)
                        if clock:
                            found[col.get("cachedName") or col.get("name") or ""] = f"set from {clock.group(0)}"
            for c, why in found.items():
                out.setdefault(table, {}).setdefault(c, f"{load.where}: {why}")
    return out, dated


def value(v):
    if isinstance(v, Decimal):
        return format(v, "f")
    if isinstance(v, (datetime, date, time)):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray)):
        return v.hex()
    if isinstance(v, bool):
        return int(v)
    if v is not None and not isinstance(v, (int, float, str)):
        return str(v)
    return v


def contents(cur, db: str, schema: str, table: str, volatile: list[str]) -> dict:
    """A table's rows, sorted, without its volatile columns; dates and times as SQL Server writes them."""
    cols = cur.execute(f"SELECT c.name, t.name FROM [{db}].sys.columns c JOIN [{db}].sys.types t "
                       f"ON t.user_type_id = c.user_type_id WHERE c.object_id = OBJECT_ID(?) ORDER BY c.column_id",
                       f"[{db}].[{schema}].[{table}]").fetchall()
    gone = {v.lower() for v in volatile}
    kept = [(c, t) for c, t in cols if c.lower() not in gone]
    out = {"columns": [c for c, _ in kept], "types": [t for _, t in kept], "volatile": [c for c, _ in cols
                                                                                       if c.lower() in gone]}
    if not kept:
        n = cur.execute(f"SELECT COUNT(*) FROM [{db}].[{schema}].[{table}]").fetchone()[0]
        return {**out, "count": n, "rows": [[] for _ in range(n)]}
    select = ", ".join(f"CONVERT(varchar(40), [{c}], 121)" if t in _TIMES else f"[{c}]" for c, t in kept)
    order = ", ".join(str(i) for i in range(1, len(kept) + 1))
    rows = [[value(v) for v in r] for r in cur.execute(
        f"SELECT {select} FROM [{db}].[{schema}].[{table}] ORDER BY {order}").fetchall()]
    if len(rows) > LARGE:
        return {**out, "count": len(rows),
                "sha256": hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode()).hexdigest()}
    return {**out, "count": len(rows), "rows": rows}


def dump(answer: dict) -> str:
    """JSON with one row per line, so two runs' differences read as a diff."""
    def enc(o, ind: int) -> str:
        pad = " " * ind
        if isinstance(o, dict) and o:
            return "{\n" + ",\n".join(f"{pad} {json.dumps(k, ensure_ascii=False)}: {enc(v, ind + 1)}"
                                       for k, v in o.items()) + "\n" + pad + "}"
        if isinstance(o, list) and o and all(isinstance(x, (list, dict)) for x in o):
            return "[\n" + ",\n".join(pad + " " + json.dumps(x, ensure_ascii=False) for x in o) + "\n" + pad + "]"
        return json.dumps(o, ensure_ascii=False)
    return enc(answer, 0) + "\n"
