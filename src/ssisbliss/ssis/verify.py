"""A migrated estate checked against an answer key: what the old loads wrote (lab/mock-answer.json, from running
the packages on real SSIS) against what the Fabric items hold, table by table and row by row.

Values are compared as data, not as types: 12.5000 in a decimal(19,4) equals 12.5 in a decimal(38,10), a
datetime is compared with the datetime2 it became. What a migration changes on purpose is named, not counted
as a difference:
  - a surrogate key (an IDENTITY column in the database project) is numbered anew by the new loads: it is
    compared through the row it stands for, in the dimension and in every table that carries it;
  - datetime2(7) keeps six fractional digits in Fabric: a table that differs only in the seventh is
    `same_at_microseconds`.
The Fabric items are also checked for what Fabric does not take (types, collations, default constraints)."""
from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from pathlib import Path

NUMERIC = {"bit", "tinyint", "smallint", "int", "bigint", "decimal", "numeric", "money", "smallmoney", "float", "real"}
TEMPORAL = {"datetime", "datetime2", "smalldatetime", "datetimeoffset", "time"}
# Fabric Warehouse and Lakehouse SQL analytics endpoint: types a table cannot have, and what to use instead
# (Microsoft Learn, "Data types in Fabric Data Warehouse").
UNSUPPORTED = {"nvarchar": "varchar", "nchar": "char", "ntext": "varchar", "text": "varchar", "money": "decimal(19,4)",
               "smallmoney": "decimal(10,4)", "datetime": "datetime2(6)", "smalldatetime": "datetime2(0)",
               "datetimeoffset": "datetime2(6)", "tinyint": "smallint", "image": "varbinary", "xml": "varchar",
               "geography": "varbinary or varchar (WKB, WKT)", "geometry": "varbinary or varchar (WKB, WKT)",
               "sql_variant": "a column per type", "hierarchyid": "varchar", "timestamp": "a rowversion is not kept"}
FABRIC_COLLATIONS = ("Latin1_General_100_BIN2_UTF8", "Latin1_General_100_CI_AS_KS_WS_SC_UTF8")
EXAMPLES = 3

_IDENTITY = re.compile(r"(?:^|[(,])\s*\[?(\w+)\]?\s+\[?\w+\]?(?:\([^)]*\))?\s+IDENTITY\b", re.I | re.M)
_CREATE_TABLE = re.compile(r"\bCREATE\s+TABLE\s+(\[?\w+\]?\.\[?\w+\]?|\[?\w+\]?)", re.I)


def identity_columns(*roots: Path) -> dict[str, set[str]]:
    """Surrogate keys from a database project: db.schema.table (lower case) -> its IDENTITY columns. The database
    is the file's USE, else the first folder below the root (as for stored procedures)."""
    out: dict[str, set[str]] = {}
    for root in roots:
        for f in sorted(Path(root).rglob("*.sql")):
            text = f.read_text(encoding="utf-8-sig", errors="replace")
            m = _CREATE_TABLE.search(text)
            if not m:
                continue
            use = re.search(r"\bUSE\s+\[?(\w+)\]?", text[:m.start()], re.I)
            parts = f.relative_to(root).parts
            db = (use.group(1) if use else parts[0] if len(parts) > 1 else "").lower()
            name = [p.strip("[]").lower() for p in m.group(1).split(".")]
            name = (["dbo"] if len(name) == 1 else []) + name
            cols = {c.lower() for c in _IDENTITY.findall(text[m.end():])}
            if db and cols:
                out[f"{db}.{'.'.join(name)}"] = cols
    return out


# ------------------------------------------------------------------------------------------ values --

def _temporal(v) -> str | None:
    """A date and time as text with seven fractional digits, whatever it came as."""
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S.%f") + "0"
    if isinstance(v, time):
        return v.strftime("%H:%M:%S.%f") + "0"
    s = str(v).replace("T", " ")
    m = re.match(r"^(.*?\d{2}:\d{2}:\d{2})(?:\.(\d+))?(.*)$", s)
    if not m:
        return s
    return f"{m.group(1)}.{(m.group(2) or '').ljust(7, '0')[:7]}{m.group(3)}"


def _millis(v: str) -> str:
    """A datetime (kept in 1/300 seconds) as SQL Server shows it: rounded to the millisecond. A driver or a copy
    reads .183 as .1833333, the same instant."""
    m = re.match(r"^(.*\d{2}:\d{2}:\d{2})\.(\d{7})$", v)
    if not m:
        return v
    stamp = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
    from datetime import timedelta
    stamp += timedelta(microseconds=round(int(m.group(2)) / 10000) * 1000)
    return stamp.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + "0000"


def canon(v, kind: str):
    """One value as text that compares equal across types: numbers by value, dates and times with seven
    fractional digits, GUIDs in lower case, strings exactly (case and trailing spaces count)."""
    if v is None:
        return None
    if isinstance(v, bool):
        return "1" if v else "0"
    if kind in NUMERIC or isinstance(v, (int, float, Decimal)):
        try:
            d = Decimal(str(v))
        except InvalidOperation:
            return str(v)
        d = d.normalize()
        return "0" if d == 0 else format(d, "f")
    if kind in ("datetime", "smalldatetime"):
        return _millis(_temporal(v))
    if kind in TEMPORAL or isinstance(v, (datetime, time)):
        return _temporal(v)
    if isinstance(v, date):
        return v.isoformat()
    if kind == "uniqueidentifier":
        return str(v).lower()
    if isinstance(v, (bytes, bytearray)):
        return v.hex()
    return str(v)


def _micro(v):
    """A canonical date and time cut to six fractional digits (what datetime2(6) keeps)."""
    return re.sub(r"(\d{2}:\d{2}:\d{2}\.\d{6})\d", r"\1", v) if isinstance(v, str) else v


# ---------------------------------------------------------------------------------------- compare --

def _rows(table: dict, columns: list[str], kinds: list[str]) -> list[tuple]:
    index = {c.lower(): i for i, c in enumerate(table["columns"])}
    return [tuple(canon(r[index[c]], k) for c, k in zip(columns, kinds, strict=True)) for r in table["rows"]]


def compare(answer: dict, mapping: dict[str, dict], targets: dict[str, dict | None],
            identities: dict[str, set[str]]) -> dict:
    """answer: the answer key's "tables" (db.schema.table -> columns, types, rows). mapping: the same names in
    lower case -> {"target": item.schema.table or None, "layer"}. targets: target name -> {"columns", "rows"},
    None where the item has no such table. identities: identity_columns(). Returns {"tables", "surrogates"}."""
    plans: dict[str, dict] = {}
    out_rows: list[dict] = []
    for name, key in answer.items():
        m = mapping.get(name.lower())
        entry = {"source": name, "target": m and m["target"], "layer": m and m["layer"]}
        if "rows" not in key:              # a source system or an archive: counted, not kept
            continue
        if m is None or not m["target"]:
            out_rows.append({**entry, "status": "not_migrated",
                             "why": "the mapping gives it no Fabric table (an archive, an export, or a table no load writes)"})
            continue
        got = targets.get(m["target"])
        if got is None:
            out_rows.append({**entry, "status": "replaced" if m["layer"] == "meta" else "missing",
                             **({"why": "a control table: dbt's run results and incremental models do its work"}
                                if m["layer"] == "meta" else {})})
            continue
        have = {c.lower() for c in got["columns"]}
        cols = [c.lower() for c in key["columns"] if c.lower() in have]
        kinds = [k for c, k in zip(key["columns"], key.get("types", [""] * len(key["columns"])), strict=True) if c.lower() in have]
        plans[name] = {"entry": entry, "cols": cols, "kinds": kinds,
                       "missing": [c for c in key["columns"] if c.lower() not in have],
                       "a": _rows({"columns": [c.lower() for c in key["columns"]], "rows": key["rows"]}, cols, kinds),
                       "t": _rows({"columns": [c.lower() for c in got["columns"]], "rows": got["rows"]}, cols, kinds)}

    # surrogate keys: the value stands for the dimension row it points at, on each side
    surrogates = []
    for table, keys in sorted(identities.items()):
        plan = next((p for n, p in plans.items() if n.lower() == table), None)
        if plan is None:
            continue
        for k in sorted(keys & set(plan["cols"])):
            i = plan["cols"].index(k)
            rest = [j for j, c in enumerate(plan["cols"]) if j != i and c not in keys]
            side = {s: {r[i]: ("row", *(r[j] for j in rest)) for r in plan[s]} for s in ("a", "t")}
            for p in plans.values():
                if k in p["cols"]:
                    j = p["cols"].index(k)
                    for s in ("a", "t"):
                        p[s] = [r[:j] + (side[s].get(r[j], r[j]),) + r[j + 1:] for r in p[s]]
            surrogates.append(f"{k} ({table})")

    for p in plans.values():
        a, t = Counter(p["a"]), Counter(p["t"])
        row = {**p["entry"], "rows": {"answer": len(p["a"]), "target": len(p["t"])}}
        if p["missing"]:
            row["missing_columns"] = p["missing"]
        if a == t:
            row["status"] = "differs" if p["missing"] else "same"
        else:
            cut = Counter(tuple(_micro(v) for v in r) for r in p["a"]), Counter(tuple(_micro(v) for v in r) for r in p["t"])
            if cut[0] == cut[1]:
                row["status"] = "differs" if p["missing"] else "same_at_microseconds"
                row["why"] = "values differ only in the seventh fractional digit of a time: Fabric keeps six"
            else:
                only_a, only_t = a - t, t - a
                row["status"] = "differs"
                row["rows"].update(only_answer=sum(only_a.values()), only_target=sum(only_t.values()))
                row["columns_differ"] = [c for i, c in enumerate(p["cols"])
                                         if Counter(r[i] for r in p["a"]) != Counter(r[i] for r in p["t"])]
                row["examples"] = _examples(p["cols"], row["columns_differ"], list(only_a.elements()),
                                            list(only_t.elements()))
        out_rows.append(row)
    order = {"differs": 0, "missing": 1, "same_at_microseconds": 2, "same": 3, "replaced": 4, "not_migrated": 5}
    out_rows.sort(key=lambda r: (order[r["status"]], r["source"].lower()))
    return {"tables": out_rows, "surrogates": surrogates}


def _examples(cols: list[str], differ: list[str], only_a: list[tuple], only_t: list[tuple]) -> list[dict]:
    """Rows side by side: an answer row and the target row that agrees with it on every column that does not
    differ, with the columns that do."""
    keep = [i for i, c in enumerate(cols) if c not in differ]
    show = [i for i, c in enumerate(cols) if c in differ]
    by_key: dict[tuple, list[tuple]] = {}
    for r in only_t:
        by_key.setdefault(tuple(r[i] for i in keep), []).append(r)
    out = []
    for r in only_a:
        k = tuple(r[i] for i in keep)
        match = by_key.get(k, [None]).pop(0) if by_key.get(k) else None
        out.append({"row": {cols[i]: r[i] for i in keep},
                    "answer": {cols[i]: r[i] for i in show},
                    "target": {cols[i]: match[i] for i in show} if match else None})
        if len(out) == EXAMPLES:
            break
    return out


def fabric_findings(columns: list[dict], defaults: list[dict]) -> list[dict]:
    """What a Fabric item would not take: columns {item, table, column, type, precision, collation}; defaults
    {item, table, column}."""
    out = []
    for c in columns:
        where = f"{c['item']}.{c['table']}.{c['column']}"
        t = c["type"].lower()
        if t in UNSUPPORTED:
            out.append({"kind": "fabric_type", "column": where, "type": t,
                        "message": f"{where} is {t}, which a Fabric table cannot have", "suggestion": f"use {UNSUPPORTED[t]}"})
        elif t in ("datetime2", "time") and (c.get("precision") or 0) > 6:
            out.append({"kind": "fabric_type", "column": where, "type": f"{t}({c['precision']})",
                        "message": f"{where} is {t}({c['precision']}): Fabric keeps six fractional digits",
                        "suggestion": f"use {t}(6), and expect the seventh digit to be cut"})
        if c.get("collation") and c["collation"] not in FABRIC_COLLATIONS:
            out.append({"kind": "fabric_collation", "column": where, "collation": c["collation"],
                        "message": f"{where} has the collation {c['collation']}",
                        "suggestion": f"Fabric items take {FABRIC_COLLATIONS[0]} (or {FABRIC_COLLATIONS[1]}) for "
                                      f"the whole item, not per column"})
    for d in defaults:
        where = f"{d['item']}.{d['table']}.{d['column']}"
        out.append({"kind": "fabric_default", "column": where, "message": f"{where} has a default constraint",
                    "suggestion": "Fabric Warehouse tables have no default constraints: set the value in the load"})
    return out
