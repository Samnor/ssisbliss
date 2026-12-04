"""How an estate's databases map onto a medallion architecture in Microsoft Fabric.

A SQL Server estate often has more layers than bronze, silver and gold: a landing database for API and file
loads, a staging copy, a core warehouse, several data marts, an outbound database, control and audit
databases, read-only archives. Each database gets a role from what the packages do with it, not from its name:

  source       read by packages, written by none (a source system outside the estate)
  archive      the same, with a name that says history or archive (the files cannot tell them apart)
  landing      loaded from source systems, files or scripts
  copy         only copied, unchanged, from other databases in the estate
  cleansing    loaded with transformations: lookups, derived columns, joins, filters
  dimensional  dimensions and facts: SCD components, MERGE, dim/fact tables
  mart         aggregated from the dimensional layer, and read by little else
  export       read by packages that write files, or only feeds such a database
  control      written only with log rows, counts and watermarks

A write is classified by its shape: a copy (columns straight from one table), a transformation, an aggregate,
a merge or SCD, or a log row (literals, counts, dates). Log writes do not link layers; reads of control
tables (watermarks) are listed, since pipelines in Fabric need them somewhere.

Roles map to a medallion layer (landing and copy: bronze; cleansing: silver; dimensional and mart: gold;
control: meta; export: serving; source and archive stay outside the layers). A layer is never below a layer
it reads from: a database is lifted to the highest layer it is loaded from, and the lift is reported.
--map DATABASE=LAYER[/SCHEMA] overrides a database's layer.

A database whose schemas do different work (staging, control and the dimensional model, each in its own schema,
as Wide World Importers' warehouse has them) is split: each schema gets a role of its own, named database.schema.
That happens when its schemas' roles fall in different layers, or when --map or [migration] names one of its
schemas (DATABASE.SCHEMA=LAYER).

The checks are what the mapping leads to: tables from two databases that would get the same name in one
Fabric item, copy packages that become unnecessary when their source and target share a layer, loads that read
a source system from above bronze (it must be landed first), reads that skip a layer or go backwards, marts
that bypass the core warehouse, and what could not be followed.

By default dbt Core builds silver and gold (dbt-fabric: Warehouses; dbt-fabricspark: Lakehouses), bronze is
loaded by pipelines and read by dbt as sources, and each silver or gold table gets a model or snapshot with the
materialization its loads suggest. An estate's own choices (items, roles, layers, adapter, names) come from the
[migration] section of ssisbliss.toml: `Settings`, documented in docs/fabric-adapt.md.
"""
from __future__ import annotations

import re
from contextvars import ContextVar
from dataclasses import dataclass, field

from .deps import UNKNOWN_DB, _dataflow_tables, qualified, sql_tables
from .model import Package

LAYERS = ("bronze", "silver", "gold")
ORDER = {"source": 0, "bronze": 1, "silver": 2, "gold": 3}
OTHER_TARGETS = ("meta", "serving", "source", "archive")
ROLE_LAYER = {"landing": "bronze", "copy": "bronze", "cleansing": "silver", "dimensional": "gold", "mart": "gold",
              "control": "meta", "export": "serving", "source": "source", "archive": "archive"}

ARCHIVE_NAMES = r"arch|arkiv|hist"
DIMENSION_NAMES = r"^(dim|fact|d|f)_?[a-z]"
DIMENSION_SCHEMAS = r"^(dim|dimension|fact)s?$"     # a schema of dimensions or facts (dim.Customer, Fact.Sale)

# data flow component classes (componentClassID, lower case, matched by substring)
_COPY_OK = ("dataconvert", "datacon", "rowcount", "multicast")
_SCD = ("scd", "slowlychanging")
_AGG = ("aggregate",)
_FILE_SOURCES = ("flatfilesource", "excelsource", "xmlsource", "rawsource", "odatasource")
_FILE_DESTINATIONS = ("flatfiledestination", "exceldestination", "rawdestination")
_SCRIPTED = ("scriptcomponent",)


@dataclass(frozen=True)
class Write:
    package: str
    table: str                    # database.schema.table
    shape: str                    # copy | transform | aggregate | merge | scd | log
    inputs: frozenset[str]        # tables read by the same statement or data flow
    external: tuple[str, ...] = ()   # files, scripts or processes feeding it


@dataclass
class PackageFacts:
    key: str
    writes: list[Write] = field(default_factory=list)
    reads: set[str] = field(default_factory=set)
    exports: set[str] = field(default_factory=set)          # tables written out to files
    scripted: list[str] = field(default_factory=list)       # Script tasks, Execute Process tasks, script components
    unknown: list[str] = field(default_factory=list)        # SQL built at run time, or a table from a variable
    procedures: list[str] = field(default_factory=list)     # stored procedures followed into
    tsql_writes: int = 0                                     # data writes done by Execute SQL (T-SQL)
    flow_writes: int = 0                                     # data writes done by data flows


# --------------------------------------------------------------------------------- write shapes --

def _projection_shape(select) -> str:
    """copy, transform, aggregate or log for a SELECT that feeds a table."""
    from sqlglot import exp
    if not isinstance(select, exp.Select):
        return "transform"           # UNION, EXCEPT, a CTE chain the parser kept as a set operation
    columns_outside = [c for p in select.expressions for c in p.find_all(exp.Column)
                       if not c.find_ancestor(exp.AggFunc)]
    aggregates = [a for p in select.expressions for a in p.find_all(exp.AggFunc)]
    if not columns_outside and all(isinstance(a, exp.Count) for a in aggregates) and not select.args.get("group"):
        return "log"                 # literals, dates, variables and counts: a log row
    if select.args.get("group") or aggregates or any(p.find(exp.AggFunc) for p in select.find_all(exp.Pivot)):
        return "aggregate"           # a PIVOT aggregates too
    source = select.args.get("from_") or select.args.get("from")      # the key's name differs between versions
    froms = list(source.find_all(exp.Table)) if source is not None else []
    plain = all(isinstance(p.unalias() if isinstance(p, exp.Alias) else p, (exp.Column, exp.Star))
                for p in select.expressions)
    if plain and len(froms) == 1 and not select.args.get("joins") and not select.args.get("where") \
            and not select.args.get("distinct") and not (select.args.get("with_") or select.args.get("with")):
        return "copy"
    return "transform"


def statement_shape(tree) -> str | None:
    """The shape of one parsed statement's write, None when it writes nothing worth a layer (DELETE, TRUNCATE,
    DDL, control flow)."""
    from sqlglot import exp
    if isinstance(tree, exp.Merge):
        return "merge"
    if isinstance(tree, exp.Insert):
        source = tree.expression
        if source is None or isinstance(source, (exp.Values, exp.Tuple)):
            return "log"
        shape = _projection_shape(source)
        return "transform" if shape == "copy" and (tree.args.get("with_") or tree.args.get("with")) else shape
    if isinstance(tree, exp.Update):
        values = [e.expression for e in tree.expressions if isinstance(e, exp.EQ)]
        joined = tree.args.get("from_") or tree.args.get("from") or tree.args.get("joins")
        if not joined and not any(c for v in values for c in v.find_all(exp.Column) if not c.find_ancestor(exp.AggFunc)):
            return "log"             # SET x = GETDATE(), a literal, a variable or (SELECT MAX(..)): a watermark
        return "transform"
    if isinstance(tree, exp.Select) and tree.args.get("into"):
        return _projection_shape(tree)
    return None


def _scd2_tables(trees) -> tuple[set[str], set[str]]:
    """Tables a hand-written SCD type 2 load keeps history in: in the same SQL, an UPDATE joined to the source that
    closes the current row, and an INSERT into the same table. It closes the row when it sets only variables, dates
    and literals, or when it sets a column its WHERE finds the current row by (SET [Valid To] = s.[Valid From]
    WHERE [Valid To] = @EndOfTime, or ... IS NULL). The second set: those whose new rows bring their own validity,
    the UPDATE closing with a value from them (s.[Valid From]) rather than the load's time."""
    from sqlglot import exp
    closed, inserted, versions = set(), set(), set()
    for tree in trees:
        if isinstance(tree, exp.Update) and (tree.args.get("from_") or tree.args.get("from") or tree.args.get("joins")):
            sets = [e for e in tree.expressions if isinstance(e, exp.EQ)]
            values = [e.expression for e in sets]
            set_names = {e.this.name.lower() for e in sets if isinstance(e.this, exp.Column)}
            where = tree.args.get("where")
            current = where is not None and any(
                isinstance(c, (exp.EQ, exp.Is)) and isinstance(c.this, exp.Column) and c.this.name.lower() in set_names
                and not c.expression.find(exp.Column) for c in where.find_all(exp.EQ, exp.Is))
            if values and (current or not any(v.find(exp.Column) for v in values)):
                closed |= sql_tables(tree.sql(dialect="tsql"))[1]
                alias = tree.this.alias_or_name.lower()
                if any(isinstance(v, exp.Column) and v.table and v.table.lower() != alias for v in values):
                    versions |= sql_tables(tree.sql(dialect="tsql"))[1]
        elif isinstance(tree, exp.Insert):
            inserted |= sql_tables(tree.sql(dialect="tsql"))[1]
    return closed & inserted, versions & inserted


_TEMP = re.compile(r"#\w+")
_EXEC = re.compile(r"\bEXEC(?:UTE)?\s+(?:@\w+\s*=\s*)?(\[?[A-Za-z_][\w\]\[]*\]?(?:\s*\.\s*\[?[\w]+\]?){0,2})", re.I)


_LEADING = re.compile(r"^\s*(?:(?:BEGIN|END)(?:\s+(?:TRY|CATCH|TRAN|TRANSACTION))?\b\s*)+", re.I)
_TRAILING = re.compile(r"\s*\b(?:BEGIN|END)(?:\s+(?:TRY|CATCH|TRAN|TRANSACTION))?\s*$", re.I)


def _unblock(piece: str) -> str:
    """A statement without the BEGIN, END, TRY and CATCH around it; an END that closes a CASE stays."""
    piece = _LEADING.sub("", piece.strip())
    while True:
        m = _TRAILING.search(piece)
        if not m:
            return piece.strip()
        ends = len(re.findall(r"\bEND\b", piece, re.I))
        if m.group(0).strip().upper() == "END" and ends <= len(re.findall(r"\bCASE\b", piece, re.I)):
            return piece.strip()
        piece = piece[:m.start()]


_DYNAMIC = re.compile(r"\bEXEC(?:UTE)?\s+(?:sys\.|dbo\.)?sp_executesql\s+(@\w+|N?'(?:[^']|'')*')"
                      r"((?:\s*,\s*(?:@\w+\s*=\s*)?(?:N?'(?:[^']|'')*'|[\w@.\-]+))*)", re.I)


def _inline_dynamic(text: str) -> str:
    """sp_executesql with SQL the text sets as a constant (N'...' itself, or a variable set to one): the SQL it
    runs, with the parameters the call gives as literals put in. SQL built from pieces at run time stays hidden."""
    def constant(arg: str) -> str | None:
        if arg.startswith("@"):
            m = re.search(rf"(?:DECLARE\s+{re.escape(arg)}\s+n?varchar\s*\([^)]*\)\s*=|SET\s+{re.escape(arg)}\s*=)"
                          rf"\s*N?'((?:[^']|'')*)'\s*(?:;|$|\n)", text, re.I)
            return m.group(1).replace("''", "'") if m else None
        return arg.lstrip("Nn")[1:-1].replace("''", "'")

    def run(m: re.Match) -> str:
        sql = constant(m.group(1))
        if sql is None:
            return m.group(0)
        args = re.findall(r"(@\w+)\s*=\s*(N?'(?:[^']|'')*'|[\w.\-]+)", m.group(2))
        for name, value in args:
            sql = re.sub(rf"{re.escape(name)}\b", value, sql)
        return f"; {sql} ;"
    return _DYNAMIC.sub(run, text)


def _parse(sql: str) -> list:
    """The statements of a T-SQL text, parsed. When the whole text does not parse, each piece between
    semicolons is parsed on its own, without the BEGIN/END, TRY and CATCH around it, and the pieces that still do
    not parse are left out (returned as text). SQL run by sp_executesql is read where the text sets it."""
    import logging
    import sqlglot
    logging.getLogger("sqlglot").setLevel(logging.ERROR)     # "falling back to a Command" is not news here
    text = _inline_dynamic(re.sub(r"(?im)^\s*GO\s*$", ";", sql))
    try:
        if re.search(r"\bBEGIN\s+(?:TRY|CATCH)\b", text, re.I):
            raise ValueError("sqlglot reads BEGIN TRY ... as one command, which hides the statements in it")
        return [t for t in sqlglot.parse(text, dialect="tsql") if t is not None]
    except Exception:   # noqa: BLE001 - parse what can be parsed
        out = []
        for piece in text.split(";"):
            piece = _unblock(piece)
            if not piece:
                continue
            try:
                out += [t for t in sqlglot.parse(piece, dialect="tsql") if t is not None]
            except Exception:   # noqa: BLE001
                out.append(piece)
        return out


def flatten(trees: list) -> list:
    """Statements, with those inside IF ... BEGIN ... END and WHILE ... BEGIN ... END taken out of their block
    (IF NOT EXISTS (...) BEGIN INSERT ... END loads a table once; a WHILE loop runs a cursor's rows)."""
    from sqlglot import exp
    out = []
    for t in trees:
        if isinstance(t, exp.IfBlock):
            out += flatten([t.args.get("true"), t.args.get("false")])
        elif isinstance(t, exp.WhileBlock):
            out += flatten([t.args.get("body")])
        elif isinstance(t, exp.Block):
            out += flatten(t.expressions)
        elif isinstance(t, (str, exp.Expression)):
            out.append(t)
    return out


def _sql_statements(sql: str) -> list[tuple[frozenset[str], frozenset[str], str | None]]:
    """(reads, writes, shape) per statement, reads also for statements that write nothing. A temp table carries
    what was read to fill it to the statements that read it. A hand-written SCD type 2 is shaped scd."""
    trees = flatten(_parse(sql))
    scd, scd_rows = _scd2_tables([t for t in trees if not isinstance(t, str)])
    temps: dict[str, frozenset[str]] = {}
    shapes: dict[str, str] = {}              # a temp table filled by an aggregate makes what reads it one
    fetched = _cursor_variables(sql)
    out = []
    for tree in trees:
        if isinstance(tree, str):            # did not parse: tables by pattern, shaped as a transformation
            r, w, _ = sql_tables(tree)
            out.append((r, w, "transform" if w else None))
            continue
        text = tree.sql(dialect="tsql")
        shape = statement_shape(tree)
        r, w, _ = sql_tables(text)
        if shape == "log" and fetched:
            used = [v for v in re.findall(r"@\w+", text) if v.lower() in fetched]
            if used:                         # a cursor's rows, inserted one at a time: shaped as its SELECT
                r_cur, shape = fetched[used[0].lower()]
                r = r | r_cur
        read_temps = [t.lower() for t in _TEMP.findall(text)]
        r = r | frozenset(x for t in read_temps for x in temps.get(t, ()))
        if shape in ("copy", "transform") and any(shapes.get(t) == "aggregate" for t in read_temps):
            shape = "aggregate"
        filled = [t.lower() for t in _TEMP.findall(text) if re.search(rf"\b(INTO|INSERT\s+INTO)\s+{re.escape(t)}\b",
                                                                       text, re.I)]
        for t in filled:
            temps[t] = temps.get(t, frozenset()) | r
            if shape == "aggregate" or any(shapes.get(x) == "aggregate" for x in read_temps):
                shapes[t] = "aggregate"
        if scd & w:
            shape = "scd_rows" if scd_rows & w else "scd"
        out.append((r, w, shape))
    for _, select in _CURSOR.findall(sql):   # what a cursor reads is read, whatever its rows go to
        out.append((sql_tables(select)[0], frozenset(), None))
    return out


_CURSOR = re.compile(r"\bDECLARE\s+(\w+)\s+CURSOR\b.*?\bFOR\s+(SELECT\b.*?)(?=;|\bOPEN\b)", re.I | re.S)


def _cursor_variables(sql: str) -> dict[str, tuple[frozenset[str], str]]:
    """@variable -> (tables, shape) of the cursor whose rows FETCH puts in it."""
    import sqlglot
    out = {}
    for name, select in _CURSOR.findall(sql):
        try:
            tree = sqlglot.parse_one(select, dialect="tsql")
        except Exception:   # noqa: BLE001
            continue
        reads = sql_tables(select)[0]
        for into in re.findall(rf"\bFETCH\s+(?:NEXT\s+)?FROM\s+{re.escape(name)}\s+INTO\s+(@\w+(?:\s*,\s*@\w+)*)",
                               sql, re.I):
            for v in re.findall(r"@\w+", into):
                out[v.lower()] = (reads, _projection_shape(tree))
    return out


def _sql_writes(sql: str) -> list[tuple[frozenset[str], frozenset[str], str]]:
    """(reads, writes, shape) per statement that writes a table."""
    return [(r, w, s) for r, w, s in _sql_statements(sql) if w and s]


def _flow_shape(classes: list[str]) -> str:
    inner = [c for c in classes if "source" not in c and "destination" not in c]
    if any(any(s in c for s in _SCD) for c in inner):
        return "scd"
    if any(any(s in c for s in _AGG) for c in inner):
        return "aggregate"
    if all(any(s in c for s in _COPY_OK) for c in inner):
        return "copy"
    return "transform"


_SYSTEM_SCHEMAS = ("sys", "information_schema")


def _real(tables) -> set[str]:
    """Without system views (sys.objects, INFORMATION_SCHEMA): they are not data a layer holds."""
    return {t for t in tables if t.split(".")[-2] not in _SYSTEM_SCHEMAS}


# --------------------------------------------------------------------------------- procedures --

_CREATE_PROC = re.compile(r"\bCREATE\s+(?:OR\s+ALTER\s+)?PROC(?:EDURE)?\s+(\[?[\w]+\]?(?:\.\[?[\w]+\]?)?)(.*?)"
                          r"\bAS\b(?!\s+(?:OWNER|CALLER|SELF|'))(.*)", re.I | re.S)   # not WITH EXECUTE AS OWNER


def read_procedures(root) -> dict[str, tuple[str, str]]:
    """Stored procedures in a database project: every .sql file below root with CREATE PROCEDURE. The database
    is the file's USE statement, else the first folder below root (sql/<DB>/Procedures/x.sql, as SSDT projects
    and scripted databases lay them out). Returns db.schema.name (lower case) -> (db, body, parameters), the
    parameters as (@name, type) in order."""
    from pathlib import Path
    root = Path(root)
    out = {}
    for f in sorted(root.rglob("*.sql")):
        text = f.read_text(encoding="utf-8-sig", errors="replace")
        m = _CREATE_PROC.search(text)
        if not m:
            continue
        use = re.search(r"\bUSE\s+\[?(\w+)\]?", text[:m.start()], re.I)
        parts = f.relative_to(root).parts
        db = (use.group(1) if use else parts[0] if len(parts) > 1 else "").lower()
        name = [p.strip("[]").lower() for p in m.group(1).split(".")]
        name = (["dbo"] if len(name) == 1 else []) + name
        head = re.split(r"\bWITH\b", m.group(2), maxsplit=1, flags=re.I)[0]
        params = re.findall(r"(@\w+)\s+(?:AS\s+)?(\[?\w+\]?(?:\s*\([^)]*\))?)", head)
        out[f"{db or UNKNOWN_DB}.{'.'.join(name)}"] = (db or UNKNOWN_DB, m.group(3), params)
    return out


def _exec_calls(sql: str, db: str | None) -> list[str]:
    """The procedures an SQL text runs, as db.schema.name (lower case): EXEC name, EXEC db.schema.name."""
    out = []
    for m in _EXEC.finditer(sql):
        parts = [p.strip(" []").lower() for p in m.group(1).split(".")]
        if parts[-1].startswith(("sp_", "xp_")) or parts[0] in ("(", ""):
            continue                                   # system procedures, EXEC('dynamic SQL')
        if len(parts) == 1:
            parts = ["dbo", *parts]
        if len(parts) == 2:
            parts = [(db or UNKNOWN_DB).lower(), *parts]
        out.append(".".join(parts))
    return out


def package_facts(key: str, p: Package, procedures: dict[str, tuple[str, str]] | None = None) -> PackageFacts:
    """What one package writes, in what shape, from what; what it exports to files and what it runs as script.
    Execute SQL tasks in event handlers count too (an OnError handler writing an error log). EXEC of a stored
    procedure is followed into its body when `procedures` has it (read_procedures)."""
    f = PackageFacts(key)
    procedures = procedures or {}
    for t in p.every_task:
        if t.kind in ("script", "process") and not t.disabled:
            f.scripted.append(f"{t.name} ({'Script task' if t.kind == 'script' else 'Execute Process task'})")
    feeding = tuple(f.scripted)

    def sql(text: str, db: str | None, where: str, depth: int = 0) -> frozenset[str]:
        read = frozenset()
        for reads, writes, shape in _sql_statements(text):
            inputs = frozenset(_real(qualified(x, db) for x in reads))
            f.reads |= inputs
            read |= inputs
            if not (writes and shape):
                continue
            for w in _real(qualified(x, db) for x in writes):
                f.writes.append(Write(key, w, shape, inputs, feeding if not inputs else ()))
                if shape != "log":
                    f.tsql_writes += 1
        for call in _exec_calls(text, db):
            found = procedures.get(call)
            if found and depth < 5:
                f.procedures.append(call)
                read |= sql(found[1], found[0], f"{where} -> {call}", depth + 1)
            elif not found:
                f.unknown.append(f"{where} (runs the procedure {call}, whose body was not given: --sql with the "
                                 f"database project)")
        return read

    for t in p.every_task:
        if t.kind != "sql" or t.sql_data is None or t.disabled:
            continue
        if t.sql_source != "DirectInput" or t.expressions.get("SqlStatementSource"):
            f.unknown.append(f"{t.name} (SQL built at run time)")
            continue
        sql(t.sql or "", t.connection.database if t.connection else None, t.name)
    for t in p.every_task:
        if not t.components or t.disabled:
            continue
        classes = [c.cls.lower() for c in t.components]
        reads, writes, unknown, _, _ = _dataflow_tables(t.components)
        reads, writes = _real(reads), _real(writes)
        for c in t.components:                 # a source that runs a procedure (EXEC p ?, ? WITH RESULT SETS ...)
            command = c.properties.get("SqlCommand", "").strip()
            db = c.connection.database if c.connection else None
            if "destination" in c.cls.lower() or not command or not _exec_calls(command, db):
                continue
            reads |= sql(command, db, f"{t.name}: {c.name}")
            unknown = [u for u in unknown if not u.startswith(f"{c.name} (SQL did not parse")]
        f.unknown += [f"{t.name}: {u}" for u in unknown]
        f.reads |= reads
        files_in = [c.name for c in t.components if any(s in c.cls.lower() for s in _FILE_SOURCES)]
        if any(any(s in c for s in _SCRIPTED) for c in classes):
            f.scripted.append(f"{t.name} (script component)")
        if any(any(s in c.cls.lower() for s in _FILE_DESTINATIONS) for c in t.components):
            f.exports |= reads
        shape = _flow_shape(classes)
        for w in writes:
            f.writes.append(Write(key, w, shape, frozenset(reads), tuple(files_in) + feeding))
            f.flow_writes += 1
    return f


# ---------------------------------------------------------------------------------- settings --

ROLES = tuple(ROLE_LAYER)
TRANSFORMS = ("dbt", "none")
ADAPTERS = ("fabric", "fabricspark")
_KEYS = {"transform", "gold", "dbt", "items", "map", "roles", "exclude", "names"}


@dataclass
class Settings:
    """What an estate's own [migration] section in ssisbliss.toml says, over the defaults. See
    docs/fabric-adapt.md for every key."""
    transform: str = "dbt"              # dbt: dbt Core builds silver and gold; none: pipelines and notebooks
    adapter: str = "fabric"             # dbt-fabric (Warehouse, T-SQL) or dbt-fabricspark (Lakehouse, Spark SQL)
    gold: str | None = None             # transform none: warehouse or lakehouse (default: from the loads)
    items: dict[str, str] = field(default_factory=dict)     # layer -> Fabric item name
    map: dict[str, str] = field(default_factory=dict)       # database -> layer or layer/schema
    roles: dict[str, str] = field(default_factory=dict)     # database -> role, over the evidence
    exclude: list[str] = field(default_factory=list)        # databases left out (SSISDB, msdb, MDS ...)
    archive_names: str = ARCHIVE_NAMES
    dimension_names: str = DIMENSION_NAMES
    source: str = "defaults"            # where they came from
    from_options: set[str] = field(default_factory=set)     # databases --map put in a layer

    @classmethod
    def from_toml(cls, section: dict, source: str) -> "Settings":
        """From a [migration] table; a key or value it does not know is refused with what it knows."""
        unknown = sorted(set(section) - _KEYS)
        if unknown:
            raise ValueError(f"[migration] in {source} has unknown keys {', '.join(unknown)}; it takes "
                             f"{', '.join(sorted(_KEYS))} (docs/fabric-adapt.md)")
        dbt = section.get("dbt", {})
        names = section.get("names", {})
        s = cls(transform=section.get("transform", "dbt"), adapter=dbt.get("adapter", "fabric"),
                gold=section.get("gold"), items=dict(section.get("items", {})),
                map={k.lower(): v.lower() for k, v in section.get("map", {}).items()},
                roles={k.lower(): v.lower() for k, v in section.get("roles", {}).items()},
                exclude=[x.lower() for x in section.get("exclude", [])],
                archive_names=names.get("archive", ARCHIVE_NAMES),
                dimension_names=names.get("dimension_fact", DIMENSION_NAMES), source=source)
        s.check(f"[migration] in {source}")
        return s

    def check(self, where: str) -> None:
        def one_of(value, allowed, key):
            if value is not None and value not in allowed:
                raise ValueError(f"{where}: {key} = {value!r}; it is one of {', '.join(allowed)}")
        one_of(self.transform, TRANSFORMS, "transform")
        one_of(self.adapter, ADAPTERS, "dbt.adapter")
        one_of(self.gold, ("warehouse", "lakehouse"), "gold")
        for db, role in self.roles.items():
            one_of(role, ROLES, f"roles.{db}")
        for db, target in self.map.items():
            one_of(target.partition("/")[0], LAYERS + OTHER_TARGETS, f"map.{db}")
        unknown = sorted(set(self.items) - set(LAYERS) - {"meta"})
        if unknown:
            raise ValueError(f"{where}: items has {', '.join(unknown)}; it names bronze, silver, gold and meta")
        for key, pattern in (("names.archive", self.archive_names), ("names.dimension_fact", self.dimension_names)):
            try:
                re.compile(pattern)
            except re.error as e:
                raise ValueError(f"{where}: {key} is not a regular expression: {e}") from None

    def kinds(self, gold_from_loads: str) -> dict[str, str]:
        """The kind of Fabric item per layer."""
        if self.transform == "dbt":
            lake = self.adapter == "fabricspark"
            return {"bronze": "lakehouse", "silver": "lakehouse" if lake else "warehouse",
                    "gold": "lakehouse" if lake else "warehouse"}
        return {"bronze": "lakehouse", "silver": "lakehouse", "gold": self.gold or gold_from_loads}


# ------------------------------------------------------------------------------------- the map --

_SPLIT: ContextVar[frozenset[str]] = ContextVar("split", default=frozenset())   # databases mapped by schema


def _db(table: str) -> str:
    """The unit a table belongs to: its database, or database.schema in a database split by schema."""
    db, _, rest = table.partition(".")
    return f"{db}.{rest.partition('.')[0]}" if db in _SPLIT.get() and rest else db


def _rest(table: str) -> str:
    return table.partition(".")[2]


def unit_of(table: str, units) -> str:
    """The database (or database.schema) that a layer map's databases name the table under."""
    db, schema = (table.lower().split(".") + ["", ""])[:2]
    return f"{db}.{schema}" if f"{db}.{schema}" in units else db


def dbt_name(name: str) -> str:
    """A table's name as a dbt model or source table is named: no spaces or other signs (Payment Method ->
    payment_method)."""
    return re.sub(r"\W+", "_", name).strip("_") or name


def source_name(unit: str) -> str:
    """A dbt source's name, or a folder's, for a database or database.schema."""
    return unit.replace(".", "_")


@dataclass
class Database:
    name: str
    role: str = ""
    layer: str = ""
    schema: str | None = None      # target schema; None: the source schema
    evidence: list[str] = field(default_factory=list)
    sure: bool = True
    writers: set[str] = field(default_factory=set)
    readers: set[str] = field(default_factory=set)
    inputs: set[str] = field(default_factory=set)       # databases its data is loaded from
    tables: set[str] = field(default_factory=set)       # tables written with data
    read: set[str] = field(default_factory=set)         # tables packages read from it
    lifted_from: str = ""
    mapped: bool = False


def _roles(dbs: dict[str, Database], writes: list[Write], facts: dict[str, PackageFacts], control: set[str],
           settings: Settings) -> None:
    archive_name = re.compile(settings.archive_names, re.I)
    dimension_name = re.compile(settings.dimension_names, re.I)
    by_db: dict[str, list[Write]] = {}
    for w in writes:
        if w.shape != "log" and w.table not in control and _db(w.table) != UNKNOWN_DB:
            by_db.setdefault(_db(w.table), []).append(w)
    # first the databases no data is loaded into: they decide what counts as coming from outside
    for name, d in dbs.items():
        if name in by_db:
            continue
        if any(_db(t) == name for t in control):
            d.role, d.evidence = "control", ["only log rows, counts and watermarks are written to it"]
        elif archive_name.search(name):
            d.role, d.sure = "archive", False
            d.evidence = ["read by packages and written by none; the name says archive or history (from the "
                          "files alone it looks like a source system: check that it is read-only)"]
        else:
            d.role, d.evidence = "source", ["read by packages and written by none: a source system"]
    outside = {n for n, d in dbs.items() if d.role in ("source", "archive")}
    exported = {_db(t) for f in facts.values() for t in f.exports}
    for name, mine in by_db.items():
        d = dbs[name]
        n = len(mine)
        shapes = [w.shape for w in mine]
        external = [w for w in mine if w.external or (w.inputs and all(_db(i) in outside for i in w.inputs))]
        estate_inputs = {_db(i) for w in mine for i in w.inputs} - outside - {name, UNKNOWN_DB}
        dimfact = [t for t in d.tables if dimension_name.match(t.rsplit(".", 1)[-1])
                   or re.match(DIMENSION_SCHEMAS, t.split(".")[1] if t.count(".") == 2 else "", re.I)]
        merges = shapes.count("merge") + shapes.count("scd") + shapes.count("scd_rows")
        aggs, copies = shapes.count("aggregate"), shapes.count("copy")
        readers = d.readers - d.writers
        if name in exported:
            d.role, d.evidence = "export", ["read by packages that write files"]
        elif external and len(external) * 2 >= n:
            d.role = "landing"
            d.evidence = [f"{len(external)} of {n} loads come from source systems, files or scripts"]
        elif copies == n:
            d.role, d.evidence = "copy", [f"all {n} loads copy tables unchanged from {', '.join(sorted(estate_inputs))}"]
        elif merges or (dimfact and len(dimfact) * 2 >= len(d.tables)):
            d.role = "dimensional"
            d.evidence = [x for x in (f"{merges} of {n} loads merge or use SCD" if merges else "",
                                      f"{len(dimfact)} of {len(d.tables)} tables are named as dimensions or facts"
                                      if dimfact else "") if x]
        elif aggs and aggs * 2 >= n:
            d.role, d.evidence = "mart", [f"{aggs} of {n} loads aggregate"]
        else:
            d.role = "cleansing"
            d.evidence = [f"{n - copies} of {n} loads transform (lookups, derived columns, joins, filters)"]
        if external and d.role != "landing":
            d.evidence.append(f"{len(external)} of {n} loads come straight from source systems, files or scripts")
        if not readers and d.role not in ("export", "mart"):
            d.evidence.append("no package in the estate reads it")


def _landed(writes: list[Write]) -> set[str]:
    """Tables loaded by a copy, or from outside the estate (source systems, files, scripts)."""
    return {w.table for w in writes if w.shape == "copy" or w.external}


def _in_place(w: Write) -> bool:
    """A write that changes rows a copy landed, not a load of its own."""
    return w.shape != "copy" and not w.external


def _mart_check(dbs: dict[str, Database]) -> None:
    """A cleansing database loaded from the dimensional layer, and from nothing below silver, is a mart."""
    core = {n for n, d in dbs.items() if d.role == "dimensional"}
    low = {n for n, d in dbs.items() if d.role in ("landing", "copy")}
    for d in dbs.values():
        if d.role == "cleansing" and d.inputs & core and not d.inputs & low:
            d.role = "mart"
            d.evidence.append("loaded from the dimensional layer: a data mart")


def layer_map(packages: dict[str, Package], settings: Settings | None = None, with_tables: bool = False,
              procedures: dict[str, tuple[str, str]] | None = None) -> dict:
    """The mapping, its checks and the database graph. packages: key -> parsed package (keys as deps.Facts.key);
    procedures: stored procedures to follow EXEC into (read_procedures)."""
    settings = settings or Settings()
    facts = {k: package_facts(k, p, procedures) for k, p in packages.items()}
    writes = [w for f in facts.values() for w in f.writes]

    # tables written only with log rows are control tables
    shapes: dict[str, set[str]] = {}
    for w in writes:
        shapes.setdefault(w.table, set()).add(w.shape)
    control = {t for t, s in shapes.items() if s == {"log"}}
    # and a table loaded only from control tables and itself is one too (a cutoff set from the run log)
    loaded: dict[str, set[str]] = {}
    for w in writes:
        if w.shape != "log":
            loaded.setdefault(w.table, set()).update(w.inputs or {""})
    while more := {t for t, i in loaded.items() if t not in control and i <= control | {t} and i - {t}}:
        control |= more

    # a database is split by schema when the settings name one of its schemas, or when its schemas, each taken on
    # its own, would go to different layers
    named = {k.split(".")[0] for k in (*settings.map, *settings.roles, *settings.exclude) if "." in k}
    schemas: dict[str, set[str]] = {}
    for w in writes:
        if w.table.count(".") == 2 and w.table.partition(".")[0] != UNKNOWN_DB:
            schemas.setdefault(w.table.partition(".")[0], set()).add(w.table.split(".")[1])
    pinned = {k for k in (*settings.map, *settings.roles, *settings.exclude) if "." not in k}  # decided whole
    several = {db for db, s in schemas.items() if len(s) > 1} - named - pinned
    split = named
    if several:
        probe = _units(facts, writes, control, settings, named | several)
        split = named | {db for db in several
                         if len({d.layer for n, d in probe.items() if n.partition(".")[0] == db}) > 1}
    dbs = _units(facts, writes, control, settings, split)
    token = _SPLIT.set(frozenset(split))
    try:
        return _layer_doc(dbs, facts, writes, control, settings, with_tables, procedures)
    finally:
        _SPLIT.reset(token)


def _units(facts: dict[str, PackageFacts], writes: list[Write], control: set[str], settings: Settings,
           split: set[str]) -> dict[str, Database]:
    """The databases (and schemas of split databases) with their roles and layers."""
    token = _SPLIT.set(frozenset(split))
    try:
        return _build(facts, writes, control, settings)
    finally:
        _SPLIT.reset(token)


def _build(facts: dict[str, PackageFacts], writes: list[Write], control: set[str],
           settings: Settings) -> dict[str, Database]:
    dbs: dict[str, Database] = {}
    def db(name: str) -> Database:
        return dbs.setdefault(name, Database(name))
    for f in facts.values():
        for t in f.reads:
            if _db(t) != UNKNOWN_DB:
                db(_db(t)).readers.add(f.key)
                db(_db(t)).read.add(t)
        for w in f.writes:
            if _db(w.table) == UNKNOWN_DB:
                continue
            d = db(_db(w.table))
            d.writers.add(f.key)
            if w.shape != "log" and w.table not in control:
                d.tables.add(w.table)
                d.inputs |= {_db(i) for i in w.inputs if _db(i) != UNKNOWN_DB and i not in control}
        for t in f.exports:
            if _db(t) != UNKNOWN_DB:
                db(_db(t))
    _roles(dbs, writes, facts, control, settings)
    _mart_check(dbs)
    for name, role in settings.roles.items():
        if name in dbs:
            dbs[name].role, dbs[name].sure = role, True
            dbs[name].evidence = ["set in [migration.roles]"] + dbs[name].evidence

    for name, d in dbs.items():
        target = settings.map.get(name)
        if name in settings.exclude:
            d.layer, d.mapped = "excluded", True
        elif target:
            layer, _, schema = target.partition("/")
            d.layer, d.schema, d.mapped = layer, schema or None, True
        else:
            d.layer = ROLE_LAYER[d.role]

    # a layer is never below a layer it is loaded from; a landed table updated in place from above (staging
    # given its dimension keys before the facts load) does not lift it: that is reported as updated_in_place
    landed = _landed(writes)
    lifting: dict[str, set[str]] = {}
    for w in writes:
        if w.shape != "log" and _db(w.table) in dbs and not (w.table in landed and _in_place(w)):
            lifting.setdefault(_db(w.table), set()).update(_db(i) for i in w.inputs if i not in control)
    for _ in range(len(dbs)):
        changed = False
        for d in dbs.values():
            if d.mapped or d.layer not in LAYERS:
                continue
            for i in lifting.get(d.name, ()):
                src = dbs.get(i)
                if src and src.layer in LAYERS and ORDER[src.layer] > ORDER[d.layer]:
                    d.lifted_from, d.layer, changed = d.layer, src.layer, True
        if not changed:
            break

    # marts get a schema of their own in gold: the part of the name after the core warehouse's
    core = sorted(n for n, d in dbs.items() if d.role == "dimensional")
    for d in dbs.values():
        if d.role == "mart" and d.schema is None and d.layer == "gold" and "." not in d.name:
            prefix = next((c for c in core if d.name.startswith(c + "_")), None)
            d.schema = d.name[len(prefix) + 1:] if prefix else d.name
        if "." in d.name:
            d.evidence.append(f"a schema of {d.name.split('.')[0]}, whose schemas do different work: each has a role "
                              f"of its own")
    return dbs


def _layer_doc(dbs: dict[str, Database], facts: dict[str, PackageFacts], writes: list[Write], control: set[str],
               settings: Settings, with_tables: bool, procedures) -> dict:
    kinds = settings.kinds(_gold_kind(dbs, facts))
    items = {layer: (settings.items.get(layer) or f"{'lh' if kinds[layer] == 'lakehouse' else 'wh'}_{layer}",
                     kinds[layer]) for layer in LAYERS}
    items |= {"meta": (settings.items.get("meta") or "meta", "sql_database"), "serving": ("pipelines", "pipelines")}

    table_shapes: dict[str, set[str]] = {}
    for w in writes:
        if w.shape != "log":
            table_shapes.setdefault(w.table, set()).add(w.shape)
    watermarked = {w.table for f in facts.values() if any(t in control for t in f.reads)
                   for w in f.writes if w.shape != "log"}
    dbt = settings.transform == "dbt"
    models = {t: _model(t, dbs, table_shapes.get(t, set()), t in watermarked)
              for d in dbs.values() if d.layer in ("silver", "gold") for t in d.tables} if dbt else {}

    findings = _checks(dbs, facts, writes, control, items, settings, models)
    doc = _document(dbs, facts, findings, items, settings, control)
    if procedures is not None:
        followed = sorted({x for f in facts.values() for x in f.procedures})
        doc["procedures"] = {"read": len(procedures), "followed": followed}
    if with_tables:
        rows = []
        for d in sorted(dbs.values(), key=lambda x: (_rank(x.layer), x.name)):
            for t in sorted(d.tables | {c for c in control if _db(c) == d.name}
                            | (d.read if d.role in ("archive", "source") and d.layer in LAYERS
                               or d.role == "archive" else set())):
                row: dict = {"source": t, "layer": d.layer, "target": target_of(t, dbs, items)}
                if t in control and d.layer in LAYERS:   # a control table in a schema that holds data: meta
                    row = {"source": t, "layer": "meta", "target": f"{items['meta'][0]}.{_rest(t)}"}
                elif dbt and (d.layer == "bronze" or d.layer in LAYERS and d.role in ("archive", "source")):
                    row["dbt"] = {"source": f"source('{source_name(d.name)}', '{dbt_name(t.rsplit('.', 1)[-1])}')"}
                elif t in models:
                    row["dbt"] = models[t]
                rows.append(row)
        doc["tables"] = rows
    return doc


def _model(table: str, dbs: dict[str, Database], shapes: set[str], watermarked: bool) -> dict:
    """A dbt model (or snapshot) for a table in silver or gold, with the materialization its loads suggest."""
    d = dbs[_db(table)]
    name = dbt_name(table.rsplit(".", 1)[-1])
    folder = f"{d.layer}/{d.schema or source_name(d.name)}"
    if "scd_rows" in shapes:
        return {"model": f"models/{folder}/{name}.sql", "name": name, "materialized": "incremental",
                "why": "history that comes with the source's rows (each with its own validity): an incremental model "
                       "closes the current rows and adds the new ones, as the load did"}
    if "scd" in shapes:
        return {"snapshot": f"snapshots/{folder}/{name}.sql", "name": name,
                "why": "an SCD component keeps history: a dbt snapshot does the same"}
    if "merge" in shapes or watermarked:
        return {"model": f"models/{folder}/{name}.sql", "name": name, "materialized": "incremental",
                "why": "loaded with MERGE" if "merge" in shapes else "loaded from a watermark: is_incremental() "
                                                                     "replaces it"}
    if shapes == {"copy"}:
        return {"model": f"models/{folder}/{name}.sql", "name": name, "materialized": "view",
                "why": "an unchanged copy of another table"}
    return {"model": f"models/{folder}/{name}.sql", "name": name, "materialized": "table",
            "why": "rebuilt from what it reads"}


def _gold_kind(dbs: dict[str, Database], facts: dict[str, PackageFacts]) -> str:
    """Warehouse when most loads into gold are T-SQL, else Lakehouse."""
    gold = {n for n, d in dbs.items() if d.layer == "gold"}
    tsql = flows = 0
    for f in facts.values():
        mine = [w for w in f.writes if _db(w.table) in gold and w.shape != "log"]
        if mine:
            tsql += f.tsql_writes
            flows += f.flow_writes
    return "warehouse" if tsql >= flows else "lakehouse"


def target_of(table: str, dbs: dict[str, Database], items: dict) -> str | None:
    d = dbs.get(_db(table))
    if d is None or d.layer not in LAYERS + ("meta",):
        return None            # outside the layers, or serving: pipelines, not tables
    schema, _, name = _rest(table).partition(".")
    return f"{items[d.layer][0]}.{d.schema or schema}.{name}"


def _checks(dbs: dict[str, Database], facts: dict[str, PackageFacts], writes: list[Write], control: set[str],
            items: dict, settings: Settings, models: dict[str, dict]) -> list[dict]:
    out: list[dict] = []
    dbt = settings.transform == "dbt"
    data_writes = [w for w in writes if w.shape != "log" and _db(w.table) != UNKNOWN_DB]

    # copies between databases that end up in one layer are not needed there
    redundant: dict[str, list[str]] = {}
    copied_from: dict[str, set[str]] = {}
    for w in data_writes:
        if w.shape != "copy":
            continue
        for i in w.inputs:
            a, b = dbs.get(_db(i)), dbs.get(_db(w.table))
            if a and b and a is not b and a.layer == b.layer and a.layer in LAYERS:
                redundant.setdefault(w.package, []).append(f"{i} -> {w.table}")
                copied_from.setdefault(w.table, set()).add(i)
    for pkg, hops in sorted(redundant.items()):
        layer = dbs[_db(hops[0].split(" -> ")[1])].layer
        out.append({"kind": "redundant_copy", "package": pkg, "copies": sorted(hops),
                    "message": f"{pkg} only copies tables between two databases that become one {layer} layer: it "
                               f"is not needed in Fabric, and readers of the copy read the original",
                    "suggestion": "leave the package out of the migration; point readers of the copy at the original "
                                  "table" + (" (in dbt: source() or ref() of the original)" if dbt else "")})

    # two tables, one name in the same Fabric item
    targets: dict[str, set[str]] = {}
    for d in dbs.values():
        for t in d.tables | ({x for x in control if _db(x) == d.name} if d.layer == "meta" else set()):
            tgt = target_of(t, dbs, items)
            if tgt:
                targets.setdefault(tgt.lower(), set()).add(t)
    copies: dict[tuple[str, ...], list[tuple[str, list[str]]]] = {}    # one finding per pair of databases
    for tgt, sources in sorted(targets.items()):
        if len(sources) < 2:
            continue
        if any(s in copied_from and copied_from[s] & sources for s in sources):
            copies.setdefault(tuple(sorted({_db(s) for s in sources})), []).append((tgt, sorted(sources)))
            continue
        first = _db(sorted(sources)[0])
        out.append({"kind": "name_collision", "targets": [tgt], "tables": sorted(sources),
                    "message": f"{' and '.join(sorted(sources))} would both become {tgt}",
                    "suggestion": f"give each database a schema of its own: --map {first}={dbs[first].layer}/{first}"})
    for pair, hits in sorted(copies.items()):
        names_ = sorted(t.rsplit(".", 1)[-1] for t, _ in hits)
        out.append({"kind": "name_collision", "targets": [t for t, _ in hits],
                    "tables": sorted(x for _, s in hits for x in s),
                    "message": f"{len(hits)} tables of {' and '.join(pair)} would get one name each in "
                               f"{hits[0][0].split('.')[0]} ({', '.join(names_)}): one is a copy of the other, so "
                               f"one table is enough",
                    "suggestion": "keep the originals and drop the copies (see redundant_copy)"})

    # dbt model names are unique in a project, whatever their schema
    if dbt:
        names: dict[str, list[str]] = {}
        for t, m in models.items():
            if t not in copied_from:          # a copy that is dropped needs no model
                names.setdefault(m["name"].lower(), []).append(t)
        for name, tables in sorted(names.items()):
            if len(tables) > 1:
                out.append({"kind": "dbt_name_collision", "name": name, "tables": sorted(tables),
                            "message": f"{' and '.join(sorted(tables))} would be dbt models with the same name {name}: "
                                       f"model names are unique in a dbt project, across schemas",
                            "suggestion": "name the models after their layer (silver_customer, gold_customer) and keep "
                                          "the table name with the alias config"})

    # reads that need landing first, skip a layer, go backwards, or bypass the core warehouse
    skips: dict[tuple[str, str, str], set[str]] = {}
    landed = _landed(data_writes)
    for w in data_writes:
        b = dbs.get(_db(w.table))
        if b is None or b.layer not in LAYERS:
            continue
        for i in w.inputs:
            a = dbs.get(_db(i))
            if a is None or a is b or i in control:
                continue
            if a.layer in ("source", "archive") and b.layer != "bronze":
                skips.setdefault(("needs_landing", w.package, f"{a.name}->{b.layer}"), set()).add(i)
                continue
            if a.layer not in ORDER or a.layer == "source":
                continue
            gap = ORDER[b.layer] - ORDER[a.layer]
            if gap >= 2:
                skips.setdefault(("layer_skip", w.package, f"{a.layer}->{b.layer}"), set()).add(i)
            elif gap < 0 and w.table in landed and _in_place(w):
                skips.setdefault(("updated_in_place", w.package, f"{a.name}->{b.name}"), set()).add(w.table)
            elif gap < 0:
                skips.setdefault(("backwards", w.package, f"{a.layer}->{b.layer}"), set()).add(i)
            if b.role == "mart" and a.role == "cleansing":
                skips.setdefault(("bypasses_core", w.package, f"{a.name}->{b.name}"), set()).add(i)
    for (kind, pkg, hop), tables in sorted(skips.items()):
        frm, to = hop.split("->")
        listed = ", ".join(sorted(tables))
        message = {"needs_landing": f"{pkg} loads {to} straight from {frm}, which stays on SQL Server: {listed}",
                   "layer_skip": f"{pkg} loads {to} straight from {frm}: {listed}",
                   "backwards": f"{pkg} loads {to} from the higher layer {frm}: {listed}",
                   "updated_in_place": f"{pkg} lands tables in {to}, then updates them in place from the higher "
                                       f"{frm} (keys looked up before a load further up): {listed}",
                   "bypasses_core": f"{pkg} loads the mart {to} from {frm}, not from the core warehouse: {listed}"}[kind]
        if kind == "needs_landing":
            suggestion = ("land these tables in bronze with a pipeline (Copy activity or Copy job) first"
                          + (": dbt reads only what is in Fabric, then with source()" if dbt else "")
                          + (f"; an archive can instead be loaded once: --map {frm}=gold/history"
                             if dbs[frm].role == "archive" else ""))
        elif kind == "layer_skip":
            suggestion = ("land the table in the layers between first, or accept the skip on purpose (it is then a "
                          "documented exception)")
        elif kind == "updated_in_place":
            suggestion = ("land them as the source sends them, and do the lookups in the models that read them"
                          + (": in dbt, a join to the dimensions in the fact's model" if dbt else ""))
        elif kind == "backwards":
            suggestion = "move the load up a layer (--map) or turn the read around; a medallion only reads downwards"
        else:
            suggestion = "build the mart from gold, or move what it needs into the core warehouse"
        out.append({"kind": kind, "package": pkg, "tables": sorted(tables), "message": message,
                    "suggestion": suggestion})

    # a database written by no package, put in a layer: its tables are copied once
    for d in sorted(dbs.values(), key=lambda x: x.name):
        if d.role in ("archive", "source") and d.layer in LAYERS:
            out.append({"kind": "one_time_load", "database": d.name, "tables": sorted(d.read),
                        "message": f"{d.name} goes into {items[d.layer][0]}{'.' + d.schema if d.schema else ''} but "
                                   f"no package loads it: its tables are copied once from SQL Server",
                        "suggestion": "copy it with a pipeline (Copy activity or Copy job) before the cut-over, and "
                                      "check on the server that it is read-only, so the copy stays complete"
                                      + ("; dbt reads it with source()" if dbt else "")})

    # data loads that read control tables
    for f in sorted(facts.values(), key=lambda x: x.key):
        used = sorted(t for t in f.reads if t in control and any(w.shape != "log" for w in f.writes))
        if used:
            out.append({"kind": "control_dependency", "package": f.key, "tables": used,
                        "message": f"{f.key} reads control tables to load data: {', '.join(used)}",
                        "suggestion": ("in dbt the load becomes an incremental model: filter with {% if "
                                       "is_incremental() %} on what the model already holds, and the watermark table "
                                       "is not needed; a landing load keeps it in meta for its pipeline" if dbt else
                                       "keep these tables in the meta store and pass the values to the pipeline as "
                                       "parameters (a Lookup activity), so the notebook or script does not read them")})

    # what has to be rewritten by hand, and what could not be followed
    for f in sorted(facts.values(), key=lambda x: x.key):
        if f.scripted:
            out.append({"kind": "scripted", "package": f.key, "tasks": f.scripted,
                        "message": f"{f.key} runs code that is not SQL or a data flow: {', '.join(f.scripted)}",
                        "suggestion": "rewrite it as a notebook (Python or PySpark) or a pipeline activity"
                                      + (", run before dbt" if dbt else "")})
        if f.unknown:
            out.append({"kind": "not_followed", "package": f.key, "tasks": f.unknown,
                        "message": f"{f.key} has tables that could not be read from the files: {', '.join(f.unknown)}",
                        "suggestion": "map these by hand, or read the deployed project (--env) for its values"})
    unknown = sorted({w.package for w in writes if _db(w.table) == UNKNOWN_DB})
    if unknown:
        out.append({"kind": "unknown_database", "packages": unknown,
                    "message": f"{len(unknown)} packages write tables whose database could not be worked out",
                    "suggestion": "read the deployed projects (--env), where the catalog has the real values"})
    return out


ORDER_KINDS = ("name_collision", "dbt_name_collision", "redundant_copy", "needs_landing", "one_time_load", "backwards",
               "updated_in_place", "layer_skip",
               "bypasses_core", "control_dependency", "scripted", "not_followed", "unknown_database")


def _dbt_plan(d: Database, settings: Settings, items: dict) -> dict | None:
    """Where a database goes in the dbt project."""
    if d.layer == "bronze":
        return {"sources": source_name(d.name), "how": f"loaded by pipelines into {items['bronze'][0]}, not by dbt; "
                                                       f"dbt reads it with source('{source_name(d.name)}', ...)"}
    if d.layer in LAYERS and d.role in ("archive", "source"):
        return {"sources": source_name(d.name), "how": f"loaded once by a pipeline into {items[d.layer][0]}"
                                                       f"{'.' + d.schema if d.schema else ''}, not by dbt; dbt reads "
                                                       f"it with source('{source_name(d.name)}', ...)"}
    if d.layer in ("silver", "gold"):
        return {"models": f"models/{d.layer}/{d.schema or source_name(d.name)}",
                "how": f"dbt-{settings.adapter} builds it in {items[d.layer][0]}"}
    if d.layer == "meta":
        return {"how": "watermarks become incremental models and run logs come from dbt's run_results.json; keep only "
                       "what the pipelines need here"}
    if d.layer == "serving":
        return {"how": "pipelines that run after dbt build"}
    return None


def _document(dbs: dict[str, Database], facts: dict[str, PackageFacts], findings: list[dict], items: dict,
              settings: Settings, control: set[str]) -> dict:
    findings.sort(key=lambda f: ORDER_KINDS.index(f["kind"]))
    layers = []
    for layer in LAYERS + ("meta", "serving", "source", "archive", "excluded"):
        names = sorted(n for n, d in dbs.items() if d.layer == layer)
        if not names:
            continue
        entry: dict = {"layer": layer, "databases": names}
        if layer in items:
            entry |= {"item": items[layer][0], "kind": items[layer][1]}
        layers.append(entry)
    databases = []
    for d in sorted(dbs.values(), key=lambda x: (_rank(x.layer), x.name)):
        entry: dict = {"database": d.name, "role": d.role, "layer": d.layer}
        if d.layer in items:
            entry["target"] = f"{items[d.layer][0]}" + (f".{d.schema}" if d.schema else "")
        if not d.sure:
            entry["unsure"] = True
        if d.mapped:
            entry["mapped"] = ("--map" if d.name in settings.from_options else
                               "[migration.exclude]" if d.layer == "excluded" else "[migration.map]")
        if d.lifted_from:
            entry["lifted"] = (f"its role says {d.lifted_from}, but it is loaded from {d.layer}: a layer is never "
                               f"below one it reads")
        entry["evidence"] = d.evidence
        entry["loaded_from"] = sorted(d.inputs - {d.name})
        entry["packages"] = len(d.writers)
        entry["tables"] = len(d.tables) or len([t for t in control if _db(t) == d.name])
        if settings.transform == "dbt" and (plan := _dbt_plan(d, settings, items)):
            entry["dbt"] = plan
        databases.append(entry)
    counts: dict[str, int] = {}
    for f in findings:
        counts[f["kind"]] = counts.get(f["kind"], 0) + 1
    dropped = sum(1 for f in findings if f["kind"] == "redundant_copy")
    projects = len({k.rsplit("/", 1)[0] for k in facts if "/" in k}) or 1
    summary = (f"{len(dbs)} databases (from the connections of {len(facts)} packages in {projects} projects) map to "
               + ", ".join(f"{e['layer']} {len(e['databases'])}" for e in layers)
               + (f"; {dropped} copy packages are not needed" if dropped else "")
               + ("; checks: " + ", ".join(f"{k} {v}" for k, v in counts.items()) if counts else "; no findings"))
    used = {"from": settings.source, "transform": settings.transform}
    if settings.transform == "dbt":
        used["dbt_adapter"] = settings.adapter
    return {"summary": summary, "settings": used, "layers": layers, "databases": databases, "findings": findings,
            "mermaid": mermaid(dbs)}


def _rank(layer: str) -> int:
    return {"source": 0, "archive": 0, "bronze": 1, "silver": 2, "gold": 3, "meta": 4, "serving": 5}.get(layer, 9)


def mermaid(dbs: dict[str, Database]) -> str:
    """The databases grouped by their Fabric layer, with the loads between them."""
    ids = {n: f"d{i}" for i, n in enumerate(sorted(dbs))}
    lines = ["flowchart LR"]
    for layer in ("source", "archive", "bronze", "silver", "gold", "meta", "serving", "excluded"):
        names = sorted(n for n, d in dbs.items() if d.layer == layer)
        if names:
            lines.append(f'    subgraph {layer}["{layer}"]')
            lines += [f'        {ids[n]}["{n} ({dbs[n].role})"]' for n in names]
            lines.append("    end")
    for n, d in sorted(dbs.items()):
        for i in sorted(d.inputs - {n}):
            if i in ids:
                lines.append(f"    {ids[i]} --> {ids[n]}")
    return "\n".join(lines) + "\n"


def toml(doc: dict, settings: Settings) -> str:
    """The mapping as a [migration] section to keep in ssisbliss.toml: every role pinned, so a later version's
    evidence does not move a database without anyone deciding it."""
    def q(s: str) -> str:
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    lines = ["# The Fabric mapping, written by `ssisbliss migrate-layers --format toml` from " + doc["source"] + ".",
             "# Go through it with the people who know the estate, change what is wrong, and keep it in",
             "# ssisbliss.toml outside the SSIS repository (docs/fabric-adapt.md has every key).",
             "[migration]", f"transform = {q(settings.transform)}"]
    if settings.transform == "none" and settings.gold:
        lines.append(f"gold = {q(settings.gold)}")
    lines.append(f"exclude = [{', '.join(q(x) for x in settings.exclude)}]   # databases to leave out, e.g. \"ssisdb\"")
    if settings.transform == "dbt":
        lines += ["", "[migration.dbt]", f"adapter = {q(settings.adapter)}   # fabric: Warehouse (T-SQL); "
                                                                            "fabricspark: Lakehouse (Spark SQL)"]
    lines += ["", "[migration.items]   # the Fabric item per layer"]
    lines += [f"{e['layer']} = {q(e['item'])}   # {e['kind']}" for e in doc["layers"]
              if e["layer"] in LAYERS + ("meta",)]
    lines += ["", "[migration.roles]   # " + ", ".join(ROLES)]
    for d in doc["databases"]:
        lines.append(f"# {d['database']}: {'; '.join(x for x in d['evidence'] if not x.startswith('set in '))}")
        if d.get("unsure"):
            lines.append("# UNSURE, decided by its name only: once someone has confirmed it, remove the # below")
            lines.append(f"# {q(d['database'])} = {q(d['role'])}")
        else:
            lines.append(f"{q(d['database'])} = {q(d['role'])}")
    lines += ["", "[migration.map]   # DATABASE = \"LAYER\" or \"LAYER/SCHEMA\": bronze, silver, gold, meta, serving, "
                  "source, archive", "# a read-only archive loaded once into gold: \"db\" = \"gold/history\""]
    for d in doc["databases"]:
        schema = d.get("target", "").partition(".")[2]
        if d.get("mapped") and d["layer"] != "excluded" or schema:
            lines.append(f"{q(d['database'])} = {q(d['layer'] + ('/' + schema if schema else ''))}")
    lines += ["", "[migration.names]   # regular expressions, used only where what the packages do cannot decide",
              f"archive = {q(settings.archive_names)}", f"dimension_fact = {q(settings.dimension_names)}"]
    return "\n".join(lines) + "\n"
