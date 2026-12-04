"""A dbt project from an SSIS estate (ssisbliss migrate-dbt): sources for bronze, a model or snapshot for every
table in silver and gold with the packages' loads translated to T-SQL for dbt-fabric, and tests for what the old
tables enforced.

The translation is a start for review, not a finished project. Every model says which package it came from;
a model the translation could not finish is a draft, with what is left marked TODO. Translated:

  INSERT ... SELECT    a model; CTEs kept, temp tables (#x) become CTEs, several loads into one table UNION ALL
  MERGE                an incremental model on the MERGE's key; an IDENTITY key keeps its numbers
  SCD type 2 by hand   an UPDATE that closes current rows and an INSERT of new ones: a snapshot, and a model over
                       it with the old table's key and validity columns; when the new rows bring their own validity
                       (SET [Valid To] = s.[Valid From]), an incremental model that does what the procedure did
  batches of facts     an UPDATE that sets keys in staging before the load: a CTE the load reads; DELETE of the
                       staged keys before the INSERT: incremental delete+insert on that key; TRUNCATE: a table
  loops                a WHILE loop over a counter: the counter's values as rows; an inline table-valued function
                       is its SELECT, and a procedure's parameters are what the EXEC passes
  data flows           OLE DB sources, Derived Column, Data Conversion, Lookup, Conditional Split, Aggregate,
                       Multicast, Row Count and Sort, into an OLE DB destination; SSIS expressions become T-SQL

Each model gives its columns the old table's types, as a Fabric Warehouse has them (ssisexpr.fabric_type). A data
flow's decimals are cut to the column's scale, as SSIS cuts them; an INSERT's are rounded, as SQL Server rounds.
What a Warehouse does not run is rewritten where there is a sure rewrite (rows counted from system views come
from generated rows). Every model is then checked as a Warehouse would take it (warehouse.check): what it does not
run is a TODO, and what the pages leave open is reported.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from . import layers
from .deps import qualified, sql_tables, table_name
from .model import Component, Package, Task
from .ssisexpr import ExprError, fabric_type, ssis_type, to_tsql

# ------------------------------------------------------------------------------------ the database project --


@dataclass
class Column:
    name: str
    type: str
    nullable: bool = True
    identity: bool = False           # numbered by the table: IDENTITY, or a DEFAULT from a sequence
    key: bool = False
    sequence: str = ""

    @property
    def numbered(self) -> str:
        return f"numbered by the sequence {self.sequence}" if self.sequence else "an IDENTITY"


@dataclass
class Table:
    name: str                 # schema.Name, as the database project writes it
    columns: list[Column]

    def column(self, name: str) -> Column | None:
        return next((c for c in self.columns if c.name.lower() == name.lower()), None)


_NAME = r"(?:\[[^\]]+\]|\w+)"
_CREATE_TABLE = re.compile(rf"\bCREATE\s+TABLE\s+({_NAME}(?:\s*\.\s*{_NAME})?)\s*\(", re.I)
_TABLE_CONSTRAINT = ("CONSTRAINT", "PRIMARY", "UNIQUE", "INDEX", "FOREIGN", "CHECK", "PERIOD")


def _balanced(text: str, start: int) -> str | None:
    """What is inside the parenthesis at text[start]."""
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return text[start + 1:i]
    return None


def _split_top(text: str) -> list[str]:
    out, depth, cur = [], 0, []
    for ch in text:
        depth += ch == "("
        depth -= ch == ")"
        if ch == "," and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    return out + ["".join(cur)]


def read_tables(root) -> dict[str, Table]:
    """CREATE TABLE statements in a database project, by db.schema.name (lower case). The database is the
    file's USE statement, else the first folder below root, as read_procedures finds it."""
    root = Path(root)
    out = {}
    for f in sorted(root.rglob("*.sql")):
        text = re.sub(r"--[^\n]*", "", f.read_text(encoding="utf-8-sig", errors="replace"))
        for m in _CREATE_TABLE.finditer(text):
            body = _balanced(text, m.end() - 1)
            if body is None:
                continue
            uses = re.findall(r"\bUSE\s+\[?(\w+)\]?", text[:m.start()], re.I)
            parts = f.relative_to(root).parts
            db = (uses[-1] if uses else parts[0] if len(parts) > 1 else layers.UNKNOWN_DB).lower()
            name = [p.strip("[] ") for p in m.group(1).split(".")]
            schema, table = (["dbo"] if len(name) == 1 else [name[0]]) + [name[-1]]
            cols, keys = [], set()
            for piece in _split_top(body):
                p = piece.strip()
                if not p:
                    continue
                if p.split()[0].upper() in _TABLE_CONSTRAINT:
                    k = re.search(r"PRIMARY\s+KEY\s*(?:CLUSTERED|NONCLUSTERED)?\s*\(([^)]*)\)", p, re.I)
                    if k:
                        keys |= {re.match(rf"\s*({_NAME})", c).group(1).strip("[]").lower()
                                 for c in k.group(1).split(",")}
                    continue
                c = re.match(r"(?:\[([^\]]+)\]|(\S+))\s+((?:\[?\w+\]?\s*\.\s*)?\[?\w+\]?(?:\s*\([^)]*\))?)(.*)",
                             p, re.S)
                if not c or re.match(r"AS\b", c.group(3), re.I):
                    continue          # a computed column
                rest = c.group(4)
                seq = re.search(r"\bNEXT\s+VALUE\s+FOR\s+([\[\]\w.]+)", rest, re.I)
                cols.append(Column(c.group(1) or c.group(2), re.sub(r"[\s\[\]]", "", c.group(3)),
                                   nullable=not re.search(r"\bNOT\s+NULL\b|\bPRIMARY\s+KEY\b", rest, re.I),
                                   identity=bool(seq or re.search(r"\bIDENTITY\b", rest, re.I)),
                                   key=bool(re.search(r"\bPRIMARY\s+KEY\b", rest, re.I)),
                                   sequence=seq.group(1).replace("[", "").replace("]", "") if seq else ""))
            for col in cols:
                if col.name.lower() in keys:
                    col.key, col.nullable = True, False
            out[f"{db}.{schema}.{table}".lower()] = Table(f"{schema}.{table}", cols)
    return out


_CREATE_FUNCTION = re.compile(rf"\bCREATE\s+(?:OR\s+ALTER\s+)?FUNCTION\s+({_NAME}(?:\s*\.\s*{_NAME})?)\s*\(([^)]*)\)"
                              r"\s*RETURNS\s+TABLE\b.*?\bRETURN\b\s*(.*?)\s*(?:^\s*GO\s*$|\Z)", re.I | re.S | re.M)


def read_functions(root) -> dict[str, tuple[list[str], str]]:
    """Inline table-valued functions in a database project (RETURNS TABLE AS RETURN SELECT ...): schema.name (lower
    case) -> (the parameters' names, the SELECT)."""
    out = {}
    for f in sorted(Path(root).rglob("*.sql")):
        text = f.read_text(encoding="utf-8-sig", errors="replace")
        for m in _CREATE_FUNCTION.finditer(text):
            name = [p.strip("[] ") for p in m.group(1).split(".")]
            body = m.group(3).strip().rstrip(";").strip()
            while body.startswith("(") and _balanced(body, 0) is not None and len(_balanced(body, 0)) == len(body) - 2:
                body = body[1:-1].strip()
            params = re.findall(r"@\w+", m.group(2))
            out[".".join((["dbo"] if len(name) == 1 else []) + name).lower()] = (params, body)
    return out


# ----------------------------------------------------------------------------------- what loads a table --


@dataclass
class Load:
    where: str                       # PROJECT/Package.dtsx: task (-> procedure)
    db: str | None                   # the connection's database
    tree: object = None              # the statement that writes the table (sqlglot)
    text: list = field(default_factory=list)    # every statement of the same SQL text: temp tables, SCD
    flow: Task | None = None
    dest: Component | None = None
    raw: str = ""                    # a statement that did not parse
    script: str = ""                 # the SQL text it came from, as written (a loop around it is only here)


def _writes(tree) -> bool:
    from sqlglot import exp
    return isinstance(tree, (exp.Insert, exp.Merge, exp.Update, exp.Delete, exp.TruncateTable)) or \
        (isinstance(tree, exp.Select) and tree.args.get("into") is not None)


def collect_loads(packages: dict[str, Package], procedures: dict) -> dict[str, list[Load]]:
    """db.schema.table (lower case) -> the statements and data flows that write it, in run order."""
    loads: dict[str, list[Load]] = {}

    def sql(text: str, db: str | None, where: str, depth: int = 0) -> None:
        trees = layers.flatten(layers._parse(text))
        for tree in trees:
            if isinstance(tree, str):
                for w in sql_tables(tree)[1]:
                    loads.setdefault(qualified(w, db).lower(), []).append(Load(where, db, raw=tree))
            elif _writes(tree):
                for w in sql_tables(tree.sql(dialect="tsql"))[1]:
                    if not w.split(".")[-1].startswith("#"):
                        loads.setdefault(qualified(w, db).lower(), []).append(Load(where, db, tree, trees,
                                                                                   script=text))
        for call in layers._exec_calls(text, db):
            found = procedures.get(call)
            if found and depth < 5:
                from . import tsqlrewrite as rw
                bound = rw.bound_parameters(text, call, found[2] if len(found) > 2 else [])
                sql(f"{bound}\n{found[1]}" if bound else found[1], found[0], f"{where} -> {call}", depth + 1)

    for key in sorted(packages):
        p = packages[key]
        for t in p.walk():
            if t.disabled:
                continue
            if t.kind == "sql" and t.sql_data is not None:
                if t.sql_source == "DirectInput" and not t.expressions.get("SqlStatementSource"):
                    sql(t.sql or "", t.connection.database if t.connection else None, f"{key}: {t.name}")
            elif t.components:
                for c in t.components:
                    if "destination" not in c.cls.lower():
                        continue
                    name = table_name((c.prop("OpenRowset") or c.prop("TableOrViewName") or "").split("."))
                    if name:
                        db = c.connection.database if c.connection else None
                        loads.setdefault(qualified(name, db).lower(), []).append(
                            Load(f"{key}: {t.name}", db, flow=t, dest=c))
    return loads


def copies_of(packages: dict[str, Package], procedures: dict, roles: dict[str, str]) -> dict[str, str]:
    """A table in a copy database (staging) -> the table it is an unchanged copy of, followed to the first."""
    out = {}
    for key, p in packages.items():
        for w in layers.package_facts(key, p, procedures).writes:
            table = w.table.lower()
            if roles.get(layers.unit_of(table, roles)) != "copy" or w.shape != "copy" or len(w.inputs) != 1:
                continue
            (src,) = w.inputs
            if src.lower().split(".", 1)[1] == table.split(".", 1)[1]:
                out[table] = src.lower()
    for t in list(out):
        seen = {t}
        while out[t] in out and out[t] not in seen:
            seen.add(out[t])
            out[t] = out[out[t]]
    return out


# ------------------------------------------------------------------------------------- SQL in a model --

_RESERVED = {"add", "all", "alter", "and", "any", "as", "asc", "between", "by", "case", "check", "column", "create",
             "current", "default", "delete", "desc", "distinct", "drop", "else", "end", "exists", "file", "for",
             "foreign", "from", "full", "function", "grant", "group", "having", "identity", "in", "index", "inner",
             "insert", "into", "is", "join", "key", "left", "like", "lineno", "merge", "not", "null", "of", "on",
             "open", "option", "or", "order", "outer", "percent", "pivot", "plan", "primary", "public", "references",
             "right", "rule", "schema", "select", "set", "table", "then", "to", "top", "tran", "union", "unique",
             "update", "use", "user", "values", "view", "when", "where", "with"}


def q(name: str) -> str:
    """A column name as T-SQL needs it."""
    return name if re.fullmatch(r"[A-Za-z_]\w*", name) and name.lower() not in _RESERVED else f"[{name}]"


_SYSTEM = ("sys", "information_schema")


@dataclass
class Model:
    table: str                       # the old table, db.schema.name (lower case)
    name: str
    path: str
    kind: str = "model"              # model | snapshot
    materialized: str = "table"
    config: dict = field(default_factory=dict)
    sql: str = ""
    loads: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    todo: list[str] = field(default_factory=list)
    warehouse: list[str] = field(default_factory=list)   # what a Warehouse would not run, as written
    tests: dict[str, list] = field(default_factory=dict)
    uses_rows: bool = False

    @property
    def status(self) -> str:
        return "draft" if self.todo else "review" if self.notes or self.warehouse else "translated"


class Resolver:
    """Where a table the old SQL reads is in the dbt project: source() for bronze and the archives, ref() for a
    model, followed through unchanged staging copies to the table they copy."""

    def __init__(self, doc: dict, copies: dict[str, str], ddl: dict[str, Table], functions: dict | None = None):
        self.rows = {r["source"]: r for r in doc["tables"]}
        self.copies, self.ddl, self.functions = copies, ddl, functions or {}
        self.updated: dict[str, str] = {}     # a source table the packages UPDATE in place -> where
        self.sources: dict[str, dict] = {}

    def __call__(self, table: str) -> str | None:
        t = self.copies.get(table, table)
        row = self.rows.get(t)
        if not row or "dbt" not in row:
            return None
        d = row["dbt"]
        if "source" in d:
            db, schema, name = t.split(".")
            named = re.match(r"source\('([^']+)'", str(d["source"]))      # a database, or database_schema
            db = named.group(1) if named else db
            item, tschema = ((row.get("target") or "").split(".") + ["", ""])[:2]
            src = self.sources.setdefault(db, {"database": item, "schema": tschema or schema, "tables": {}})
            src["tables"][layers.dbt_name(name)] = self.ddl[t].name.split(".")[-1] if t in self.ddl else name
            return f"{{{{ source('{db}', '{layers.dbt_name(name)}') }}}}"
        return f"{{{{ ref('{d['name']}') }}}}"

    def control(self, table: str) -> bool:
        """A table the layer map puts in meta: a run log, a watermark, a lineage table."""
        return (self.rows.get(table) or {}).get("layer") == "meta"


class Renderer:
    """Renders statements of one model: tables become source() and ref(), temp tables CTEs, and what a Warehouse
    does not run is rewritten or reported on the model."""

    def __init__(self, resolve: Resolver, model: Model, db: str | None, ctes: set[str] = frozenset()):
        self.resolve, self.model, self.db, self.ctes = resolve, model, db, {c.lower() for c in ctes}
        self.jinja: dict[str, str] = {}
        self.folded: set[str] = set()      # tables whose UPDATE before the load is a CTE of this model

    def _placeholder(self, text: str) -> str:
        key = f"__dbt{len(self.jinja)}__"
        self.jinja[key] = text
        return key

    def tables(self, tree):
        """Replaces the tables a statement reads (a copy of it)."""
        from sqlglot import exp
        tree = tree.copy()
        ctes = self.ctes | {c.alias_or_name.lower() for w in tree.find_all(exp.With) for c in w.expressions}
        for tbl in list(tree.find_all(exp.Table)):
            ident = tbl.this
            if not isinstance(ident, exp.Identifier) or not tbl.name:
                continue
            if ident.args.get("temporary") or tbl.name.startswith("#"):
                tbl.set("this", exp.to_identifier("tmp_" + tbl.name.lstrip("#")))
                continue
            if not tbl.db and not tbl.catalog and (tbl.name.lower() in ctes or tbl.name in self.jinja):
                continue
            parts = [tbl.catalog, tbl.db or ("dbo" if tbl.catalog else ""), tbl.name]
            name = table_name([p for p in parts if p] if not tbl.catalog else parts)
            if not name:
                continue
            full = qualified(name, self.db).lower()
            if full.split(".")[1] in _SYSTEM:
                if self._rows_only(tbl):
                    self._swap(tbl, "({{ ssisbliss_rows() }})", alias=True)
                    self.model.uses_rows = True
                    note = (f"rows counted from {name} (a system view a Warehouse query cannot read) come from "
                            f"ssisbliss_rows() instead")
                    if note not in self.model.notes:
                        self.model.notes.append(note)
                else:
                    self.model.warehouse.append(f"reads the system view {name}, which a Warehouse query cannot read")
                    self.model.todo.append(f"reads {name}: find what it needs elsewhere")
                continue
            if full == self.model.table:
                self._swap(tbl, "{{ this }}")
                self.model.notes.append("reads its own table: {{ this }} is the table dbt built last time")
                continue
            ref = self.resolve(full)
            if ref and full in self.resolve.updated and full not in self.folded:
                self.model.todo.append(f"reads {full}, which {self.resolve.updated[full]} updates in place before "
                                       f"this load (the source does not have what it sets): fold that UPDATE into "
                                       f"this model")
            if ref:
                self._swap(tbl, ref)
            else:
                self.model.todo.append(f"reads {full}, which has no place in Fabric's layers: land it in bronze "
                                       f"first, or map its database (--map)")
        return tree

    def _swap(self, tbl, text: str, alias: bool = False) -> None:
        from sqlglot import exp
        tbl.set("this", exp.to_identifier(self._placeholder(text)))
        tbl.set("db", None)
        tbl.set("catalog", None)
        if alias and not tbl.alias:
            tbl.set("alias", exp.TableAlias(this=exp.to_identifier(f"r{len(self.jinja)}")))

    @staticmethod
    def _rows_only(tbl) -> bool:
        """True when a system view is only there for its number of rows: no column of the SELECT that reads it
        names it, and none is unqualified."""
        from sqlglot import exp
        sel = tbl.find_ancestor(exp.Select)
        if sel is None:
            return False
        names = {tbl.alias_or_name.lower()}
        for col in sel.find_all(exp.Column):
            if col.find_ancestor(exp.Select) is not sel:
                continue
            if not col.table or col.table.lower() in names:
                return False
        return True

    def rewrite(self, tree):
        """Types become the Warehouse's; hints go; FOR XML PATH lists and PIVOT become what a Warehouse runs."""
        from sqlglot import exp

        from . import tsqlrewrite as rw
        rw.drop_hints(tree, self.model.notes)
        rw.string_agg(tree, self.model.notes)
        rw.unpivot_pivot(tree, self.model.notes)
        for dt in list(tree.find_all(exp.DataType)):
            if not dt.this or dt.find_ancestor(exp.DataType) is not None:
                continue
            old = dt.sql(dialect="tsql")
            new = fabric_type(old)
            if new != old.lower():
                dt.replace(exp.DataType.build(new, dialect="tsql"))
        return tree

    def sql(self, tree) -> str:
        return self.text(self.rewrite(self.tables(tree)).sql(dialect="tsql", pretty=True))

    def reads_control(self, sql: str) -> bool:
        """True when the SQL reads tables and every one of them is a control table."""
        read = [qualified(t, self.db).lower() for t in sql_tables(sql)[0]]
        return bool(read) and all(self.resolve.control(t) for t in read)

    def inline(self, tree, text: str) -> None:
        from . import tsqlrewrite as rw
        rw.inline_variables(tree, text, self.model.notes, self._placeholder, self.reads_control)

    def text(self, s: str) -> str:
        for k, v in self.jinja.items():
            s = s.replace(k, v)
        return s


def _indent(text: str, n: int = 4) -> str:
    return "\n".join((" " * n + line) if line.strip() else line for line in text.splitlines())


def _batch_key(delete) -> tuple[str, str] | None:
    """(column, table) for DELETE ... WHERE col IN (SELECT col FROM table): the rows of a batch's keys, deleted
    before the batch is loaded again."""
    from sqlglot import exp
    where = delete.args.get("where")
    cond = where.this if where is not None else None
    if not isinstance(cond, exp.In) or not isinstance(cond.this, exp.Column) or cond.args.get("query") is None:
        return None
    sub = cond.args["query"]
    sub = sub.this if isinstance(sub, exp.Subquery) else sub
    if not isinstance(sub, exp.Select) or len(sub.expressions) != 1 or sub.args.get("where") is not None:
        return None
    col, src = sub.expressions[0], sub.find(exp.Table)
    if not isinstance(col, exp.Column) or col.name.lower() != cond.this.name.lower() or src is None:
        return None
    return cond.this.name, ".".join(p for p in (src.db, src.name) if p)


def _with(ctes: list[tuple[str, str]]) -> str:
    return ("with " + ",\n".join(f"{q(name)} as (\n{_indent(body)}\n)" for name, body in ctes) + "\n") if ctes else ""


def _projection(columns: list[str], table: Table | None, cut: bool, model: Model, order: list[str] | None = None
                ) -> list[str]:
    """The model's columns: the old table's, in its order and types. Decimals cut to the scale when cut (a data
    flow), else rounded (an INSERT). An IDENTITY column the load does not give is numbered."""
    have = {c.lower(): c for c in columns}
    if table is None:
        model.notes.append("no CREATE TABLE for the table in --sql: the columns are as the load gives them, untyped")
        return [q(c) for c in columns]
    out = []
    for c in table.columns:
        t = fabric_type(c.type)
        src = have.get(c.name.lower())
        if src is None:
            if c.identity:
                keys = order or [x for x in columns][:1]
                num = f"row_number() over (order by {', '.join(q(k) for k in keys)})"
                after = ""
                if model.materialized == "incremental":
                    num = (f"{{% if is_incremental() %}}(select coalesce(max({q(c.name)}), 0) from {{{{ this }}}}) + "
                           f"{{% endif %}}{num}")
                    after = ", after the highest number already in the table"
                out.append(f"cast({num} as {t}) as {q(c.name)}")
                model.notes.append(f"{c.name} was {c.numbered}: numbered here by {', '.join(keys)}{after}, so its "
                                   f"numbers differ from the old ones (migrate-verify compares it by the row it stands "
                                   f"for)")
            else:
                out.append(f"cast(null as {t}) as {q(c.name)}")
                model.notes.append(f"{c.name} is not loaded: NULL here (the old table may have given it a default)")
            continue
        expr = q(src)
        m = re.fullmatch(r"decimal\((\d+),(\d+)\)", t)
        if cut and m:
            expr = f"round({expr}, {m.group(2)}, 1)"
        out.append(f"cast({expr} as {t}) as {q(c.name)}")
    return out


def _select(lines: list[str], source: str) -> str:
    return "select\n" + ",\n".join("    " + x for x in lines) + f"\nfrom {source}"


# ------------------------------------------------------------------------------------------- statements --

def _leftmost(query):
    from sqlglot import exp
    while isinstance(query, exp.SetOperation):
        query = query.this
    return query


def _insert_parts(load: Load, r: Renderer, table: Table | None) -> tuple[list[tuple[str, str]], str, list[str]]:
    """(CTEs, the SELECT, its columns) of an INSERT ... SELECT or SELECT ... INTO, with temp tables as CTEs, a
    cursor's rows as one SELECT, recursive CTEs unrolled and variables put in."""
    from sqlglot import exp

    from . import tsqlrewrite as rw
    tree = load.tree
    if isinstance(tree, exp.Select):                   # SELECT ... INTO the table
        query = tree.copy()
        query.set("into", None)
        cols = [p.alias_or_name for p in query.expressions]
    else:
        query = tree.expression.copy() if tree.expression is not None else None
        if isinstance(query, exp.Values):
            fed = rw.cursor_select(rw.script(load.text), tree, r.model.notes)
            if fed is not None:
                cursor, body = fed
                ctes = _temp_ctes(cursor, load, r)
                r.ctes.add("cursor_rows")
                ctes.append(("cursor_rows", r.sql(cursor)))
                return ctes, r.sql(body), [p.alias_or_name for p in body.expressions]
        if query is None or isinstance(query, (exp.Values, exp.Tuple)):
            raise _Unfinished("an INSERT of VALUES: a seed, or a model of literals")
        schema = tree.this
        cols = [i.name for i in schema.expressions] if isinstance(schema, exp.Schema) and schema.expressions else \
            [c.name for c in table.columns if not c.identity] if table else []
        with_ = tree.args.get("with_") or tree.args.get("with")
        if with_ is not None and not (query.args.get("with_") or query.args.get("with")):
            query.set("with_" if "with_" in query.arg_types else "with", with_.copy())
    first = _leftmost(query)
    if any(isinstance(p, exp.Star) for p in first.expressions):
        r.model.notes.append("SELECT *: the columns are matched by name")
    elif cols and len(cols) == len(first.expressions):
        first.set("expressions", [exp.alias_(p.unalias() if isinstance(p, exp.Alias) else p, c)
                                  for p, c in zip(first.expressions, cols, strict=True)])
    elif cols:
        raise _Unfinished(f"the INSERT names {len(cols)} columns and the SELECT gives {len(first.expressions)}")
    rw.inline_functions(query, r.resolve.functions, r.model.notes)
    loop = rw.counter_loop(load.script, query, r.model.notes, r._placeholder("({{ ssisbliss_rows() }})")) \
        if load.script else None
    if loop is not None:
        r.ctes.add("counter")
    r.inline(query, rw.script(load.text))
    ctes = _staged_ctes(query, load, r) + _temp_ctes(query, load, r)
    if loop is not None:
        ctes.insert(0, ("counter", _counter(loop, load, r)))
    key = "with_" if "with_" in query.arg_types else "with"
    own = query.args.get(key)
    if own is not None:
        depth = rw.maxrecursion(tree)
        r.ctes |= {c.alias_or_name.lower() for c in own.expressions}
        for c in own.expressions:
            if rw.is_recursive(c):
                levels = rw.unroll(c, depth, r.model.notes)
                r.ctes |= {n.lower() for n, _ in levels}
                ctes += [(n, r.sql(t)) for n, t in levels]
            else:
                ctes.append((c.alias_or_name, r.sql(c.this)))
        query.set(key, None)
    return ctes, r.sql(query), cols or [p.alias_or_name for p in first.expressions]


def _temporary(tbl) -> bool:
    from sqlglot import exp
    return tbl.name.startswith("#") or (isinstance(tbl.this, exp.Identifier) and bool(tbl.this.args.get("temporary")))


def _updates_before(load: Load, r: Renderer) -> dict[str, list]:
    """db.schema.table -> the UPDATEs of that table (not a temp table) that run in the same SQL before the load."""
    from sqlglot import exp

    before = next((i for i, s in enumerate(load.text) if s is load.tree), len(load.text))
    out: dict[str, list] = {}
    for s in load.text[:before]:
        if not isinstance(s, exp.Update):
            continue
        source = s.args.get("from_") or s.args.get("from")
        tbl = next((t for t in source.find_all(exp.Table) if t.alias_or_name.lower() == s.this.name.lower()), None) \
            if source is not None else None
        tbl = tbl or s.this
        if _temporary(tbl):
            continue
        full = qualified(table_name([p for p in (tbl.db, tbl.name) if p]), r.db).lower()
        out.setdefault(full, []).append(s)
    return out


def _staged_ctes(query, load: Load, r: Renderer) -> list[tuple[str, str]]:
    """A CTE for each table the query reads that the same SQL UPDATEs first, as a staging table whose keys are
    looked up before the load: the table's rows as landed, then each UPDATE folded in as a CASE (fold_update).
    The query then reads the CTE."""
    from sqlglot import exp

    from . import tsqlrewrite as rw
    ups = _updates_before(load, r)
    if not ups:
        return []
    out, done = [], {}
    for tbl in list(query.find_all(exp.Table)):
        if not tbl.name or _temporary(tbl):
            continue
        full = qualified(table_name([p for p in (tbl.db, tbl.name) if p]), r.db).lower()
        if full not in ups or full == r.model.table:
            continue
        if full not in done:
            ddl = r.resolve.ddl.get(full)
            if ddl is None:
                raise _Unfinished(f"{load.where} updates {full} before the load, and --sql has no CREATE TABLE for "
                                  f"it: its columns are needed to fold the UPDATE in")
            base = layers.dbt_name(full.split(".")[-1])
            names = [f"{base}_landed"] + [f"{base}_{k}" for k in range(1, len(ups[full]))] + [base]
            r.folded.add(full)
            r.ctes |= {n.lower() for n in names}
            schema, name = full.split(".")[1:]
            out.append((names[0], r.sql(exp.select("*").from_(exp.table_(name, db=schema)))))
            columns = [c.name for c in ddl.columns]
            for u, prev, cte in zip(ups[full], names[:-1], names[1:], strict=True):
                out.append((cte, r.sql(rw.fold_update(u, prev, columns, {}, r.model.notes))))
            r.model.notes.append(f"{load.where} set columns of {full} (an UPDATE) before reading it: the UPDATE is "
                                 f"folded in as the CTE {base}, which the load reads")
            done[full] = base
        alias = tbl.alias
        tbl.set("this", exp.to_identifier(done[full]))
        tbl.set("db", None)
        tbl.set("catalog", None)
        if not alias:
            tbl.set("alias", exp.TableAlias(this=exp.to_identifier(tbl.name)))
    return out


def _counter(loop, load: Load, r: Renderer) -> str:
    """The CTE of a WHILE loop's counter values. IF NOT EXISTS around the INSERT makes the model incremental,
    adding only the values not there yet; without it every run adds them again, as every run of the loop did."""
    from . import tsqlrewrite as rw
    r.inline(loop.counter, rw.script(load.text))
    text = r.sql(loop.counter)
    m = r.model
    m.uses_rows, m.materialized = True, "incremental"
    if loop.guard is None:
        m.notes.append("the loop inserts every value each run: an incremental model that adds them again each run")
        return text
    table, column = loop.guard
    if qualified(table_name([x.strip("[] ") for x in table.split(".")]), r.db).lower() != m.table:
        raise _Unfinished(f"the loop skips values found in {table}, not in the table it loads")
    m.notes.append(f"IF NOT EXISTS skipped values already in the table: an incremental model that adds only the "
                   f"values whose {column} is not there yet")
    return (text + f"\n{{% if is_incremental() %}}\n  AND NOT EXISTS (SELECT 1 FROM {{{{ this }}}} AS t "
                   f"WHERE t.{q(column)} = c.v)\n{{% endif %}}")


def _temp_ctes(query, load: Load, r: Renderer, seen: set[str] | None = None, before: int | None = None
               ) -> list[tuple[str, str]]:
    """A CTE for each temp table the query reads, from the statements in the same SQL that fill it before the
    query runs: a SELECT ... INTO or an INSERT, then each UPDATE of it as a CTE of its own."""
    from sqlglot import exp

    from . import tsqlrewrite as rw
    seen = seen if seen is not None else set()
    if before is None:
        before = next((i for i, s in enumerate(load.text) if s is load.tree), len(load.text))
    text = rw.script(load.text)
    out = []
    for tbl in list(query.find_all(exp.Table)):
        if not (tbl.this.args.get("temporary") if isinstance(tbl.this, exp.Identifier) else False) \
                and not tbl.name.startswith("#"):
            continue
        name = tbl.name.lstrip("#").lower()
        if name in seen:
            continue
        seen.add(name)
        steps = [(i, s) for i, s in enumerate(load.text[:before]) if not isinstance(s, str) and _fills(s, name)]
        created = next((s for _, s in steps if isinstance(s, exp.Create)), None)
        columns = [c.name for c in created.this.expressions if isinstance(c, exp.ColumnDef)] \
            if created is not None and isinstance(created.this, exp.Schema) else None
        steps = [(i, s) for i, s in steps if not isinstance(s, exp.Create)]
        if not steps or isinstance(steps[0][1], exp.Update):
            raise _Unfinished(f"reads the temp table #{name}, filled somewhere this SQL does not show")
        names = [f"tmp_{name}_{k}" for k in range(1, len(steps))] + [f"tmp_{name}"]
        prev = None
        for (i, s), cte in zip(steps, names, strict=True):
            if isinstance(s, exp.Update):
                fill = rw.fold_update(s, prev, columns, {name: prev, f"#{name}": prev}, r.model.notes)
            elif isinstance(s, exp.Select):
                fill = s.copy()
                fill.set("into", None)
                columns = [p.alias_or_name for p in fill.expressions]
            else:
                fill = s.expression.copy()
                listed = [c.name for c in s.this.expressions] if isinstance(s.this, exp.Schema) else None
                fill = _fill_columns(fill, listed, columns, created)
                columns = columns or [p.alias_or_name for p in _leftmost(fill).expressions]
            r.inline(fill, text)
            out += _temp_ctes(fill, load, r, seen, before=i)
            r.ctes.add(cte)
            out.append((cte, r.sql(fill)))
            prev = cte
    r.ctes |= {f"tmp_{n}" for n in seen}
    return out


def _fills(s, name: str) -> bool:
    """True when the statement creates, fills or updates the temp table #name."""
    from sqlglot import exp

    from . import tsqlrewrite as rw
    if isinstance(s, exp.Select) and s.args.get("into") is not None:
        return s.args["into"].find(exp.Table).name.lstrip("#").lower() == name
    if isinstance(s, (exp.Insert, exp.Create)) and s.this is not None and s.this.find(exp.Table) is not None:
        return s.this.find(exp.Table).name.lstrip("#").lower() == name and \
            (not isinstance(s, exp.Create) or (s.args.get("kind") or "").upper() == "TABLE")
    if isinstance(s, exp.Update):
        return rw.updated_table(s).lstrip("#").lower() == name
    return False


def _fill_columns(fill, listed: list[str] | None, columns: list[str] | None, created):
    """An INSERT's SELECT as the temp table's rows: its columns named, those it leaves out NULL of their type."""
    from sqlglot import exp
    first = _leftmost(fill)
    if listed and len(listed) == len(first.expressions):
        first.set("expressions", [exp.alias_(p.unalias() if isinstance(p, exp.Alias) else p, c)
                                  for p, c in zip(first.expressions, listed, strict=True)])
    if columns and listed and created is not None:
        types = {c.name.lower(): c.args.get("kind") for c in created.this.expressions if isinstance(c, exp.ColumnDef)}
        given = {c.lower() for c in listed}
        parts = {p.alias_or_name.lower(): p for p in first.expressions}
        first.set("expressions", [parts[c.lower()] if c.lower() in given else
                                  exp.alias_(exp.Cast(this=exp.Null(), to=types[c.lower()].copy()), c)
                                  for c in columns])
    return fill


from .tsqlrewrite import Unfinished as _Unfinished  # noqa: E402 - one exception for both modules


def _key_pairs(cond, target_alias: str) -> list[tuple[str, str]]:
    """(target column, source column) for each t.x = s.y in an ON condition."""
    from sqlglot import exp
    out = []
    for eq in cond.find_all(exp.EQ):
        a, b = eq.this, eq.expression
        if isinstance(a, exp.Column) and isinstance(b, exp.Column):
            if a.table.lower() == target_alias:
                out.append((a.name, b.name))
            elif b.table.lower() == target_alias:
                out.append((b.name, a.name))
    return out


def merge_model(m: Model, load: Load, r: Renderer, table: Table | None) -> None:
    from sqlglot import exp
    tree = load.tree
    target = tree.this
    alias = target.alias_or_name.lower()
    keys = _key_pairs(tree.args["on"], alias)
    if not keys:
        raise _Unfinished("the MERGE's ON condition is not a list of column equalities")
    using = tree.args["using"]
    s_alias = using.alias_or_name
    inserts, updates, deletes, conditional = None, [], False, []
    whens = tree.args.get("whens")
    for w in (whens.expressions if whens is not None else tree.expressions):
        action = w.args.get("then")
        if w.args.get("condition") is not None:
            conditional.append(w.args["condition"].sql(dialect="tsql"))
        if isinstance(action, exp.Insert):
            cols = [c.name for c in action.this.expressions] if isinstance(action.this, exp.Schema) else \
                [c.name for c in action.this.expressions] if action.this is not None else []
            values = action.expression.expressions if isinstance(action.expression, exp.Tuple) else \
                action.expression.expressions[0].expressions
            inserts = list(zip(cols, values, strict=False))
        elif isinstance(action, exp.Update):
            updates += [e.this.name for e in action.expressions]
        elif "DELETE" in action.sql(dialect="tsql").upper() if action is not None else False:
            deletes = True
    if not inserts:
        raise _Unfinished("a MERGE without WHEN NOT MATCHED THEN INSERT")
    if load.text:                       # variables in the values, set earlier in the same SQL
        from . import tsqlrewrite as rw
        values = exp.select(*[v.copy() for _, v in inserts])
        r.inline(values, rw.script(load.text))
        inserts = [(c, v) for (c, _), v in zip(inserts, values.expressions, strict=True)]
    reads = using.this.copy() if isinstance(using, exp.Subquery) else exp.select("*").from_(using.copy())
    staged = _staged_ctes(reads, load, r)
    src = r.sql(reads)
    lines = [f"{r.sql(v)} as {q(c)}" for c, v in inserts]
    m.loads.append(load.where)
    key_cols = [t for t, _ in keys]
    m.config.update({"unique_key": q(key_cols[0]) if len(key_cols) == 1 else [q(k) for k in key_cols]})
    m.materialized = "incremental"
    if conditional:
        m.notes.append(f"the MERGE updated a matched row only when {' and '.join(conditional)}; dbt's merge updates "
                       f"every matched row")
    if deletes:
        m.notes.append("the MERGE deleted rows missing from the source; an incremental model keeps them (a table "
                       "model would rebuild without them)")
    if set(c.lower() for c, _ in inserts) - {u.lower() for u in updates} - {k.lower() for k in key_cols}:
        m.notes.append("columns the MERGE only inserted are updated too by dbt's merge")
    ident = next((c for c in table.columns if c.identity), None) if table else None
    body = _with(staged + [(s_alias, src), ("loaded", _select(lines, q(s_alias)))])
    cols = [c for c, _ in inserts]
    if ident is None:
        m.sql = body + _select(_projection(cols, table, False, m), "loaded")
        return
    rest = _projection(cols, table, False, m)
    rest = [x for x in rest if not x.endswith(f" as {q(ident.name)}")]
    m.notes = [n for n in m.notes if not n.startswith(f"{ident.name} was ")]
    m.notes.append(f"{ident.name} was {ident.numbered}: new rows get the next numbers, rows already there keep theirs")
    t = fabric_type(ident.type)
    on = " and ".join(f"t.{q(k)} = loaded.{q(k)}" for k in key_cols)
    order = ", ".join(f"loaded.{q(k)}" for k in key_cols)
    m.sql = (body + "{% if is_incremental() %}\n"
             + _select([f"cast(coalesce(t.{q(ident.name)}, (select coalesce(max({q(ident.name)}), 0) from {{{{ this }}}})"
                        f" + row_number() over (partition by case when t.{q(ident.name)} is null then 1 else 0 end "
                        f"order by {order})) as {t}) as {q(ident.name)}", *[_on(x, 'loaded') for x in rest]],
                       f"loaded\nleft join {{{{ this }}}} t on {on}")
             + "\n{% else %}\n"
             + _select([f"cast(row_number() over (order by {order}) as {t}) as {q(ident.name)}",
                        *[_on(x, 'loaded') for x in rest]], "loaded")
             + "\n{% endif %}")


def _on(line: str, alias: str) -> str:
    """A projection line with its column qualified by alias: cast(x as t) as x -> cast(alias.x as t) as x."""
    return re.sub(r"^cast\((round\()?(\[?[\w ]+\]?)", lambda m: f"cast({m.group(1) or ''}{alias}.{m.group(2)}", line)


def scd_model(m: Model, snap: Model, load: Load, update, r: Renderer, table: Table | None,
              target_layer: dict) -> None:
    """A hand-written SCD type 2: the UPDATE closes current rows, the INSERT adds new ones."""
    from sqlglot import exp
    alias = update.this.alias_or_name.lower()
    from_ = update.args.get("from_") or update.args.get("from")
    joins = list(update.args.get("joins") or []) + (list(from_.find_all(exp.Join)) if from_ is not None else [])
    tables = [t for t in update.find_all(exp.Table) if t.alias_or_name.lower() != alias]
    if not tables:
        raise _Unfinished("the UPDATE that closes rows joins no source")
    source = tables[0]
    pairs = []
    for j in joins:
        if j.args.get("on") is not None:
            pairs += _key_pairs(j.args["on"], alias)
    if not pairs:
        raise _Unfinished("the UPDATE's join is not a list of column equalities")
    checked = []
    where = update.args.get("where")
    for ne in (where.find_all(exp.NEQ) if where is not None else []):
        for col in ne.find_all(exp.Column):
            if col.table.lower() == alias and col.name not in checked:
                checked.append(col.name)
    sets = {e.this.name.lower(): e.expression for e in update.expressions if isinstance(e, exp.EQ)}
    closed = [c for c, v in sets.items() if not isinstance(v, exp.Literal)]      # ValidTo = @now
    current = [c for c, v in sets.items() if isinstance(v, exp.Literal)]         # IsCurrent = 0
    ins = load.tree
    cols = [i.name for i in ins.this.expressions] if isinstance(ins.this, exp.Schema) else []
    first = _leftmost(ins.expression)
    if len(cols) != len(first.expressions):
        raise _Unfinished("the INSERT of new rows does not name its columns")
    kept, valid_from = [], None
    for c, p in zip(cols, first.expressions, strict=True):
        e = p.unalias() if isinstance(p, exp.Alias) else p
        if isinstance(e, exp.Column) and e.table.lower() != alias:
            kept.append((c, e))
        elif c.lower() not in closed and c.lower() not in current and not isinstance(e, (exp.Null, exp.Literal)):
            valid_from = c
    key = pairs[0][0]
    snap.kind, snap.materialized = "snapshot", ""
    snap.loads.append(load.where)
    snap.config.update({"target_database": target_layer.get("database"), "target_schema": "snapshots",
                        "unique_key": key, "strategy": "check", "check_cols": checked or "all"})
    src_alias = source.alias_or_name
    stmt = exp.select(*[exp.alias_(e.copy(), c) for c, e in kept]).from_(source.copy())
    snap.sql = r.sql(stmt)
    m.loads.append(load.where)
    m.notes.append(f"the history is kept by the snapshot {snap.name} (checked: {', '.join(checked) or 'all columns'})")
    names = [c for c, _ in kept]
    lines = []
    for c in (table.columns if table else []):
        t = fabric_type(c.type)
        low = c.name.lower()
        if c.identity:
            lines.append(f"cast(row_number() over (order by {q(key)}, dbt_valid_from) as {t}) as {q(c.name)}")
        elif low in {n.lower() for n in names}:
            lines.append(f"cast({q(c.name)} as {t}) as {q(c.name)}")
        elif valid_from and low == valid_from.lower():
            lines.append(f"cast(dbt_valid_from as {t}) as {q(c.name)}")
        elif low in closed:
            lines.append(f"cast(dbt_valid_to as {t}) as {q(c.name)}")
        elif low in current:
            lines.append(f"cast(case when dbt_valid_to is null then 1 else 0 end as {t}) as {q(c.name)}")
        else:
            lines.append(f"cast(null as {t}) as {q(c.name)}")
            m.todo.append(f"{c.name}: neither kept from the source nor a validity column")
    if not table:
        lines = [q(n) for n in names] + ["dbt_valid_from", "dbt_valid_to"]
    if any(c.identity for c in (table.columns if table else [])):
        m.notes.append("the key was an IDENTITY: numbered here by key and validity, so its numbers differ from the "
                       "old ones (migrate-verify compares it by the row it stands for)")
    m.sql = _select(lines, f"{{{{ ref('{snap.name}') }}}}")
    del src_alias


# ------------------------------------------------------------------------------------------- data flows --

def _outputs(c: Component) -> list:
    return [o for o in c.element.findall("outputs/output") if o.get("isErrorOut") != "true"]


def closes_from_source(update) -> bool:
    """True when the UPDATE closes rows with a value the new rows bring (SET [Valid To] = s.[Valid From]): the
    history comes with the source's rows, each with its own validity, rather than being dated by the load."""
    from sqlglot import exp
    alias = update.this.alias_or_name.lower()
    return any(isinstance(e, exp.EQ) and isinstance(e.expression, exp.Column) and e.expression.table
               and e.expression.table.lower() != alias for e in update.expressions)


def scd_incremental(m: Model, ins: Load, upd: Load, r: Renderer, table: Table | None) -> None:
    """An SCD type 2 whose new rows bring their own validity (closes_from_source): an incremental model that does
    what the procedure did. The UPDATE becomes the rows it changes, read from {{ this }}; the INSERT the new
    rows, numbered after the last key; dbt merges both on the table's key. A dbt snapshot would date each
    version by the run instead, and takes one row per key a run, where these loads bring every version."""
    from sqlglot import exp

    from . import tsqlrewrite as rw
    if table is None:
        raise _Unfinished("no CREATE TABLE for the table in --sql: the key to merge the closed rows on is not known")
    update = upd.tree
    alias = update.this.alias_or_name
    from_ = update.args.get("from_") or update.args.get("from")
    base = from_.this if from_ is not None else None
    if not isinstance(base, exp.Table) or base.alias_or_name.lower() != alias.lower():
        raise _Unfinished("the UPDATE that closes rows does not start its FROM with the table it updates")
    ident = next((c for c in table.columns if c.identity), None)
    keys = [c.name for c in table.columns if c.key]
    unique = [ident.name] if ident else keys
    if not unique:
        raise _Unfinished("the table has no key to merge the closed rows on: give it a PRIMARY KEY in --sql")
    joins = list(base.args.get("joins") or []) + list(from_.args.get("joins") or []) + \
        list(update.args.get("joins") or [])
    pairs = [p for j in joins if j.args.get("on") is not None for p in _key_pairs(j.args["on"], alias.lower())]
    sets = {}
    for e in update.expressions:
        if not isinstance(e, exp.EQ) or not isinstance(e.this, exp.Column):
            raise _Unfinished(f"the UPDATE that closes rows sets {e.sql(dialect='tsql')}")
        sets[e.this.name.lower()] = e.expression
    unknown = [c for c in sets if table.column(c) is None]
    if unknown:
        raise _Unfinished(f"the UPDATE sets {', '.join(unknown)}, which the CREATE TABLE does not have")

    ctes, body, cols = _insert_parts(ins, r, table)          # the new rows, variables put in
    m.loads.append(ins.where)
    lines = _projection(cols, table, False, m)
    m.notes = [n for n in m.notes if not (ident and n.startswith(f"{ident.name} was "))]

    closing = exp.Select(expressions=[exp.alias_(sets[c.name.lower()].copy() if c.name.lower() in sets
                                                 else exp.column(c.name, alias, quoted=None), c.name)
                                      for c in table.columns])
    plain = base.copy()
    plain.set("joins", None)
    closing = closing.from_(plain)
    for j in joins:
        closing = closing.join(j.copy())
    if update.args.get("where") is not None:
        closing = closing.where(update.args["where"].this.copy())
    r.inline(closing, rw.script(upd.text))
    own = update.args.get("with_") or update.args.get("with")
    close_ctes = [(c.alias_or_name, r.sql(c.this)) for c in (own.expressions if own is not None else [])]
    r.ctes |= {n.lower() for n, _ in close_ctes}
    clash = {n.lower() for n, _ in close_ctes} & ({n.lower() for n, _ in ctes} | {"loaded", "closed"})
    if clash:
        raise _Unfinished(f"the UPDATE and the INSERT use the same CTE names ({', '.join(sorted(clash))})")
    m.loads.append(upd.where) if upd.where not in m.loads else None
    close_ctes.append(("closed", r.sql(closing)))

    order = [p[0] for p in pairs][:1] + [c for c in (e.expression.name for e in update.expressions
                                                      if isinstance(e.expression, exp.Column))
                                         if table.column(c) is not None]
    order = order or [c for c in cols][:1]
    typed = [f"cast({q(c.name)} as {fabric_type(c.type)}) as {q(c.name)}" for c in table.columns]
    first = list(lines)
    later = list(lines)
    if ident is not None:
        t, k = fabric_type(ident.type), q(ident.name)
        by = ", ".join(q(c) for c in order)
        at = next(i for i, x in enumerate(lines) if x.endswith(f" as {k}"))
        first[at] = f"cast(row_number() over (order by {by}) as {t}) as {k}"
        later[at] = (f"cast((select coalesce(max({k}), 0) from {{{{ this }}}}) + row_number() over (order by {by}) "
                     f"as {t}) as {k}")
        m.notes.append(f"{ident.name} was {ident.numbered}: new rows are numbered after the last key, by "
                       f"{', '.join(order)} (migrate-verify compares it by the row it stands for)")
    m.materialized = "incremental"
    m.config["unique_key"] = q(unique[0]) if len(unique) == 1 else [q(k) for k in unique]
    m.notes.append(f"history that comes with the source's rows (the UPDATE closes current rows with "
                   f"{', '.join(e.expression.sql(dialect='tsql') for e in update.expressions if isinstance(e.expression, exp.Column))}"
                   f"): an incremental model that closes them and adds the new ones on {', '.join(unique)}, as the "
                   f"procedure did")
    m.sql = (_with(ctes + [("loaded", body)]).rstrip("\n")
             + "{% if is_incremental() %},\n"
             + ",\n".join(f"{q(n)} as (\n{_indent(b)}\n)" for n, b in close_ctes)
             + "{% endif %}\n"
             + "{% if is_incremental() %}\n" + _select(later, "loaded")
             + "\nunion all\n" + _select(typed, "closed")
             + "\n{% else %}\n" + _select(first, "loaded") + "\n{% endif %}")


def _lineage_ref(value: str | None) -> str:
    """A lineage reference as a property holds it: #{Package\\Flow\\Src.Outputs[...].Columns[X]}, or the id."""
    v = (value or "").strip()
    return v[2:-1] if v.startswith("#{") and v.endswith("}") else v


def _props(e) -> dict[str, str]:
    return {p.get("name") or "": p.text or "" for p in e.findall("properties/property")}


def _flow_chain(task: Task, dest: Component) -> list[tuple[Component, str]]:
    """The components from a source to the destination, each with the name of the output the rows leave by."""
    comps = {c.ref_id: c for c in task.components}
    pipeline = task.element.find(".//pipeline")
    paths = pipeline.findall("paths/path") if pipeline is not None else []
    up: dict[str, list[tuple[str, str]]] = {}
    for p in paths:
        m = re.match(r"(.*)\.Outputs\[(.*)\]$", p.get("startId") or "")
        if m:
            up.setdefault((p.get("endId") or "").split(".Inputs[")[0], []).append((m.group(1), m.group(2)))
    if not paths:                                       # no paths saved: one chain in document order
        order = [c for c in task.components if c is not dest and "destination" not in c.cls.lower()] + [dest]
        up = {b.ref_id: [(a.ref_id, "")] for a, b in zip(order, order[1:], strict=False)}
    chain, cur = [], dest.ref_id
    while cur in up:
        if len(up[cur]) > 1:
            raise _Unfinished(f"{comps[cur].name} has {len(up[cur])} inputs (Union All, Merge Join): join them by hand")
        src, out = up[cur][0]
        if src not in comps:
            break
        chain.insert(0, (comps[src], out))
        cur = src
    return chain


_AGG = {"1": "count({})", "2": "count(*)", "3": "count(distinct {})", "4": "sum({})", "5": "avg({})", "6": "min({})",
        "7": "max({})"}
_CONVERT = {"i1": "DT_I1", "i2": "DT_I2", "i4": "DT_I4", "i8": "DT_I8", "ui1": "DT_UI1", "ui2": "DT_UI2",
            "ui4": "DT_UI4", "ui8": "DT_UI8", "r4": "DT_R4", "r8": "DT_R8", "bool": "DT_BOOL", "cy": "DT_CY",
            "numeric": "DT_NUMERIC", "decimal": "DT_DECIMAL", "wstr": "DT_WSTR", "str": "DT_STR", "dbdate": "DT_DBDATE",
            "date": "DT_DATE", "dbtimestamp": "DT_DBTIMESTAMP", "dbtimestamp2": "DT_DBTIMESTAMP2",
            "dbtime": "DT_DBTIME", "dbtime2": "DT_DBTIME2", "guid": "DT_GUID", "text": "DT_TEXT", "ntext": "DT_NTEXT",
            "bytes": "DT_BYTES", "image": "DT_IMAGE", "dbtimestampoffset": "DT_DBTIMESTAMPOFFSET"}


def _convert_type(col) -> str:
    """The T-SQL type a Data Conversion output column converts to (attributes, or a DataType property)."""
    spec = _props(col).get("DataType") or col.get("dataType") or ""
    m = re.fullmatch(r"(\w+)\s*(?:\(([^)]*)\))?", spec.strip())
    if not m:
        raise ExprError(f"a conversion to {spec!r}")
    base = m.group(1).lower()
    args = [a.strip() for a in (m.group(2) or "").split(",") if a.strip()]
    if not args:
        if base in ("wstr", "str", "bytes"):
            args = [col.get("length") or "0"]
        elif base == "numeric":
            args = [col.get("precision") or "18", col.get("scale") or "0"]
        elif base in ("decimal", "dbtimestamp2", "dbtime2"):
            args = [col.get("scale") or "0"]
    return ssis_type(_CONVERT.get(base, "DT_" + base.upper()), args)


def flow_model(m: Model, load: Load, r: Renderer, table: Table | None, ddl: dict[str, Table]) -> None:
    task, dest = load.flow, load.dest
    chain = _flow_chain(task, dest)
    if not chain:
        raise _Unfinished("no source reaches the destination")
    pipeline = task.element.find(".//pipeline")
    lineage = {}
    for e in pipeline.iter() if pipeline is not None else []:
        if e.tag in ("outputColumn", "inputColumn"):
            name = e.get("cachedName") or e.get("name")
            for k in ("lineageId", "refId"):
                if e.get(k) and name and (e.tag == "outputColumn" or e.get(k) not in lineage):
                    lineage[e.get(k)] = name
    ctes: list[tuple[str, str]] = []
    cols: list[str] = []
    prev = ""
    r.ctes |= {f"step_{i}" for i in range(1, len(chain) + 1)}
    for i, (c, out) in enumerate(chain, 1):
        cls = c.cls.lower()
        name = f"step_{i}"
        db = c.connection.database if c.connection else None
        r.db = db or load.db
        if i == 1:
            if "source" not in cls or not ("oledb" in cls or "adonet" in cls or "odbc" in cls):
                raise _Unfinished(f"the source {c.name} ({c.cls}) is not a table or query: land it in bronze, "
                                  f"then read it as a source")
            body, cols = _flow_source(c, r, db, ddl)
            ctes.append((name, body))
        elif "derivedcolumn" in cls:
            body, cols = _derived(c, cols, prev, m)
            ctes.append((name, body))
        elif "dataconvert" in cls:
            body, cols = _converted(c, cols, prev, lineage, m)
            ctes.append((name, body))
        elif "lookup" in cls:
            body, cols = _lookup(c, cols, prev, out, r, db, m)
            ctes.append((name, body))
        elif "conditionalsplit" in cls:
            ctes.append((name, _split(c, cols, prev, out, m)))
        elif "aggregate" in cls:
            body, cols = _aggregate(c, cols, prev, out, lineage, m)
            ctes.append((name, body))
        elif any(s in cls for s in ("multicast", "rowcount")):
            continue
        elif "sort" in cls:
            distinct = (c.prop("EliminateDuplicates") or "").lower() in ("true", "1")
            if not distinct:
                continue
            ctes.append((name, _select([q(x) for x in cols], prev).replace("select", "select distinct", 1)))
        else:
            raise _Unfinished(f"the {c.cls} component {c.name}")
        prev = ctes[-1][0]
    # the destination's mapping: input column -> table column
    mapped = {}
    for ic in dest.element.findall("inputs/input/inputColumns/inputColumn"):
        ext = ic.get("externalMetadataColumnId")
        if ext:
            for x in dest.element.iter("externalMetadataColumn"):
                if ext in (x.get("refId"), x.get("id")):
                    mapped[(ic.get("cachedName") or lineage.get(ic.get("lineageId") or "") or "").lower()] = x.get("name")
    carried = [c for c in cols if table is None or table.column(c)]
    if mapped and (any(mapped.get(c.lower(), c) != c for c in cols) or any(c.lower() not in mapped for c in carried)):
        # a column renamed on the way in, or one the destination does not take (it gets the table's default)
        renamed = [(c, mapped[c.lower()]) for c in cols if c.lower() in mapped]
        ctes.append(("mapped", _select([f"{q(a)} as {q(b)}" if a != b else q(a) for a, b in renamed], prev)))
        prev, cols = "mapped", [b for _, b in renamed]
    m.loads.append(load.where)
    m.sql = _with(ctes) + _select(_projection(cols, table, True, m), prev)


def _flow_source(c: Component, r: Renderer, db: str | None, ddl: dict[str, Table]) -> tuple[str, list[str]]:
    import sqlglot
    from sqlglot import exp
    mode = (c.prop("AccessMode") or "0").strip()
    command = (c.prop("SqlCommand") or "").strip()
    out_cols = [oc.get("name") for o in _outputs(c) for oc in o.findall("outputColumns/outputColumn")]
    if mode == "2" and command:
        tree = sqlglot.parse_one(command, dialect="tsql")
        cols = out_cols or [p.alias_or_name for p in _leftmost(tree).expressions]
        if any(isinstance(p, exp.Star) for p in _leftmost(tree).expressions) and not out_cols:
            raise _Unfinished(f"{c.name} selects *: name its columns")
        return r.sql(tree), cols
    if mode in ("1", "3"):
        raise _Unfinished(f"{c.name} reads a table or SQL named by a variable")
    name = table_name((c.prop("OpenRowset") or "").split("."))
    if not name:
        raise _Unfinished(f"{c.name} names no table")
    full = qualified(name, db).lower()
    cols = out_cols or ([x.name for x in ddl[full].columns] if full in ddl else [])
    if not cols:
        raise _Unfinished(f"{c.name} reads {full}, whose columns are not in --sql")
    tree = sqlglot.parse_one(f"SELECT {', '.join(q(x) for x in cols)} FROM {name}", dialect="tsql")
    return r.sql(tree), cols


def _expr(text: str, m: Model, condition: bool = False) -> str:
    try:
        return to_tsql(text, condition)
    except ExprError as e:
        m.todo.append(f"the SSIS expression {text!r}: {e}")
        return "1 = 0 /* TODO */" if condition else "null /* TODO */"


def _derived(c: Component, cols: list[str], prev: str, m: Model) -> tuple[str, list[str]]:
    replaced, added = {}, []
    for ic in c.element.findall("inputs/input/inputColumns/inputColumn"):
        p = _props(ic)
        if p.get("FriendlyExpression") or p.get("Expression"):
            replaced[(ic.get("cachedName") or ic.get("name") or "").lower()] = p.get("FriendlyExpression") or p["Expression"]
    for o in _outputs(c):
        for oc in o.findall("outputColumns/outputColumn"):
            p = _props(oc)
            text = p.get("FriendlyExpression") or p.get("Expression")
            if not text:
                continue
            name = oc.get("name") or ""
            if name.lower() in {x.lower() for x in cols}:
                replaced[name.lower()] = text
            else:
                added.append((name, text))
    lines = [f"{_expr(replaced[x.lower()], m)} as {q(x)}" if x.lower() in replaced else q(x) for x in cols]
    lines += [f"{_expr(t, m)} as {q(n)}" for n, t in added]
    return _select(lines, prev), cols + [n for n, _ in added]


def _converted(c: Component, cols: list[str], prev: str, lineage: dict, m: Model) -> tuple[str, list[str]]:
    replaced, added = {}, []
    for o in _outputs(c):
        for oc in o.findall("outputColumns/outputColumn"):
            p = _props(oc)
            src = lineage.get(_lineage_ref(p.get("SourceInputColumnLineageID"))) or oc.get("name") or ""
            try:
                expr = f"cast({q(src)} as {_convert_type(oc)})"
            except ExprError as e:
                m.todo.append(f"{c.name}: {e}")
                expr = "null /* TODO */"
            name = oc.get("name") or ""
            if name.lower() in {x.lower() for x in cols}:
                replaced[name.lower()] = expr
            else:
                added.append((name, expr))
    lines = [f"{replaced[x.lower()]} as {q(x)}" if x.lower() in replaced else q(x) for x in cols]
    return _select(lines + [f"{e} as {q(n)}" for n, e in added], prev), cols + [n for n, _ in added]


def _lookup(c: Component, cols: list[str], prev: str, out: str, r: Renderer, db: str | None, m: Model
            ) -> tuple[str, list[str]]:
    import sqlglot
    query = (c.prop("SqlCommand") or "").strip()
    if not query:
        table = table_name((c.prop("OpenRowset") or "").split("."))
        if not table:
            raise _Unfinished(f"the Lookup {c.name} names no reference table or query")
        query = f"SELECT * FROM {table}"
    ref = r.sql(sqlglot.parse_one(query, dialect="tsql"))
    joins = []
    for ic in c.element.findall("inputs/input/inputColumns/inputColumn"):
        to = _props(ic).get("JoinToReferenceColumn")
        if to:
            joins.append((ic.get("cachedName") or ic.get("name") or "", to))
    returned = []
    for o in c.element.findall("outputs/output"):
        for oc in o.findall("outputColumns/outputColumn"):
            frm = _props(oc).get("CopyFromReferenceColumn")
            if frm:
                returned.append((oc.get("name") or "", frm))
    if not joins:
        raise _Unfinished(f"the Lookup {c.name} joins on no columns")
    on = " and ".join(f"lk.{q(b)} = p.{q(a)}" for a, b in joins)
    match_out = next((o for o in c.element.findall("outputs/output") if o.get("name") == "Lookup Match Output"), None)
    no_match = (c.prop("NoMatchBehavior") or "0").strip()
    ignore = match_out is not None and match_out.get("errorRowDisposition") == "IgnoreFailure"
    m.notes.append(f"the Lookup {c.name} became a join: a Lookup takes one match, a join every match, so the "
                   f"reference must be unique on {', '.join(b for _, b in joins)}")
    if out and "no match" in out.lower():
        return (f"select p.*\nfrom {prev} p\nwhere not exists (\n    select 1 from (\n{_indent(ref, 8)}\n    ) lk "
                f"where {on}\n)"), cols
    kind = "left join" if ignore else "join"
    if not ignore and no_match != "1":
        m.notes.append(f"the Lookup {c.name} failed the load when a row had no match: the join drops such rows; "
                       f"a relationships test finds them")
    keep = [f"p.{q(x)}" for x in cols if x.lower() not in {n.lower() for n, _ in returned}]
    lines = keep + [f"lk.{q(b)} as {q(a)}" for a, b in returned]
    body = "select\n" + ",\n".join("    " + x for x in lines) + f"\nfrom {prev} p\n{kind} (\n{_indent(ref)}\n) lk on {on}"
    return body, [x for x in cols if x.lower() not in {n.lower() for n, _ in returned}] + [a for a, _ in returned]


def _split(c: Component, cols: list[str], prev: str, out: str, m: Model) -> str:
    conds = []
    for o in _outputs(c):
        p = _props(o)
        text = p.get("FriendlyExpression") or p.get("Expression")
        if text:
            conds.append((int(p.get("EvaluationOrder") or len(conds)), o.get("name"), text))
    conds.sort()
    case = "case " + " ".join(f"when {_expr(t, m, True)} then {i}" for i, (_, _, t) in enumerate(conds, 1)) + " else 0 end"
    which = next((i for i, (_, n, _) in enumerate(conds, 1) if n == out), 0)
    m.notes.append(f"rows of the Conditional Split's output {out or 'default'}: a row goes to the first output "
                   f"whose condition is true, as in SSIS")
    return _select([q(x) for x in cols], prev) + f"\nwhere {case} = {which}"


def _aggregate(c: Component, cols: list[str], prev: str, out: str, lineage: dict, m: Model) -> tuple[str, list[str]]:
    outputs = _outputs(c)
    o = next((x for x in outputs if x.get("name") == out), outputs[0] if outputs else None)
    if o is None:
        raise _Unfinished(f"the Aggregate {c.name} has no output")
    lines, groups, names = [], [], []
    for oc in o.findall("outputColumns/outputColumn"):
        p = _props(oc)
        name = oc.get("name") or ""
        src = lineage.get(_lineage_ref(p.get("AggregationColumnId"))) or p.get("SourceColumn") or name
        kind = (p.get("AggregationType") or "0").strip()
        if kind == "0":
            groups.append(q(src))
            lines.append(q(src) if src == name else f"{q(src)} as {q(name)}")
        elif kind in _AGG:
            lines.append(f"{_AGG[kind].format(q(src))} as {q(name)}")
            if kind == "5":
                m.notes.append(f"{name}: SSIS averages whole numbers without cutting the result; T-SQL's AVG of an "
                               f"int does cut it")
        else:
            raise _Unfinished(f"the Aggregate {c.name}: aggregation {kind}")
        names.append(name)
    body = _select(lines, prev) + (f"\ngroup by {', '.join(groups)}" if groups else "")
    return body, names


# -------------------------------------------------------------------------------------- the project --

def _folder_settings(models: list[Model], rows: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for m in models:
        if m.kind != "model":
            continue
        folder = str(Path(m.path).parent.relative_to("models"))
        target = (rows.get(m.table, {}).get("target") or "").split(".")
        if len(target) == 3:
            out.setdefault(folder, {"database": target[0], "schema": target[1]})
    return out


def scaffold(packages: dict[str, Package], settings, procedures: dict, ddl: dict[str, Table],
             name: str = "estate", functions: dict | None = None) -> dict:
    """The dbt project's files and what was translated, per model. Writes nothing."""
    doc = layers.layer_map(packages, settings, with_tables=True, procedures=procedures)
    rows = {r["source"]: r for r in doc["tables"]}
    roles = {d["database"]: d["role"] for d in doc["databases"]}
    resolve = Resolver(doc, copies_of(packages, procedures, roles), ddl, functions)
    loads = collect_loads(packages, procedures)
    from sqlglot import exp
    for table, found in loads.items():
        row = rows.get(table) or {}
        if "source" in (row.get("dbt") or {}):
            ups = [x.where for x in found if isinstance(x.tree, exp.Update)]
            if ups:
                resolve.updated[table] = ups[0]
    models: list[Model] = []
    for row in doc["tables"]:
        d = row.get("dbt") or {}
        if "model" not in d and "snapshot" not in d:
            continue
        table = row["source"]
        layer_folder = str(Path(d.get("model") or d["snapshot"]).parent).split("/", 1)[1]
        m = Model(table, d["name"], f"models/{layer_folder}/{d['name']}.sql", materialized=d.get("materialized", "table"))
        target = (row.get("target") or "").split(".")
        try:
            _translate(m, loads.get(table, []), resolve, ddl.get(table), models,
                       {"database": target[0] if target else None, "folder": layer_folder})
        except _Unfinished as e:
            m.todo.append(str(e))
        except Exception as e:   # noqa: BLE001 - one model's failure leaves the rest
            m.todo.append(f"the translation failed: {type(e).__name__}: {e}")
        if m.todo and not m.sql:
            m.sql = "select 1 as todo  -- TODO: see the notes above"
        elif m.sql:
            _check_warehouse(m)
            _check_variables(m)
        models.append(m)
    files = _files(models, resolve, rows, doc, name)
    return {"models": models, "files": files, "doc": doc}


def _check_variables(m: Model) -> None:
    """A model is one SELECT: a T-SQL variable left in it (one the translation did not put in) fails the run."""
    text = re.sub(r"\{#.*?#\}|'(?:[^']|'')*'|\[[^\]]*\]|--[^\n]*", "", m.sql, flags=re.S)
    left = sorted(set(re.findall(r"(?<![@\w])@\w+", text)))
    if left:
        m.todo.append(f"{', '.join(left)} left in the SQL: a dbt model has no variables; put in its value, a "
                      f"var(), or a column")


def _check_warehouse(m: Model) -> None:
    """The model as a Warehouse would take it: what it does not run becomes a TODO."""
    from . import warehouse
    for f in [f for text in warehouse.strip_jinja(m.sql) for f in warehouse.check(text)]:
        line = f"{f['status']}: {f['rule']}: {f['what']}; instead: {f['instead']} ({f['source']})"
        if line not in m.warehouse:
            m.warehouse.append(line)
            if f["status"] == "unsupported":
                m.todo.append(f"a Warehouse does not run {f['rule']} ({f['what']}): {f['instead']}")


def _translate(m: Model, loads: list[Load], resolve: Resolver, table: Table | None, models: list[Model],
               target: dict) -> None:
    from sqlglot import exp
    if not loads:
        raise _Unfinished("no package loads this table that the files show")
    writes, emptied, batch = [], None, None
    for load in loads:
        t = load.tree
        if load.raw:
            raise _Unfinished(f"{load.where}: SQL that did not parse writes it")
        if isinstance(t, exp.TruncateTable) or (isinstance(t, exp.Delete) and t.args.get("where") is None):
            emptied = load
            continue
        if isinstance(t, exp.Delete) and _batch_key(t):
            batch = (load.where, *_batch_key(t))
            continue
        if isinstance(t, exp.Delete):
            m.notes.append(f"{load.where} deleted part of the table before loading it again: rebuilt in full here, "
                           f"which gives the same rows while the source keeps every row")
            continue
        writes.append(load)
    if not writes:
        raise _Unfinished("only emptied, never loaded, by the packages the files show")
    updates = [w for w in writes if isinstance(w.tree, exp.Update)]
    inserts = [w for w in writes if isinstance(w.tree, exp.Insert)]
    if updates and inserts and len(updates) == 1 and len(inserts) == 1 and updates[0].text is inserts[0].text and \
            (updates[0].tree.args.get("from_") or updates[0].tree.args.get("from") or updates[0].tree.args.get("joins")):
        if closes_from_source(updates[0].tree):
            m.path = f"models/{target['folder']}/{m.name}.sql"
            scd_incremental(m, inserts[0], updates[0], Renderer(resolve, m, inserts[0].db), table)
            return
        snap = Model(m.table, f"{m.name}_snapshot", f"snapshots/{target['folder']}/{m.name}_snapshot.sql")
        r = Renderer(resolve, snap, inserts[0].db)
        scd_model(m, snap, inserts[0], updates[0].tree, r, table, target)
        m.todo += snap.todo
        m.notes += [n for n in snap.notes if n not in m.notes]
        models.append(snap)
        m.path = f"models/{target['folder']}/{m.name}.sql"
        return
    after = []                               # UPDATEs that follow the INSERT in the same SQL: folded in below
    for u in updates:
        ins = next((i for i in inserts if i.text is u.text), None)
        pos = {id(x): k for k, x in enumerate(u.text)}
        if ins is None or pos.get(id(u.tree), -1) < pos.get(id(ins.tree), 0):
            raise _Unfinished(f"{u.where} updates the table after another package loads it: fold the UPDATE into "
                              f"the model")
        after.append(u)
    writes = [w for w in writes if w not in after]
    if batch is not None:
        where, key, staged = batch
        m.materialized = "incremental"
        m.config.update({"incremental_strategy": "delete+insert", "unique_key": q(key)})
        m.notes.append(f"{where} deleted the rows whose {key} is in {staged} before loading them again: an "
                       f"incremental model with delete+insert on {key} does the same")
    elif emptied is not None and m.materialized == "incremental":
        m.materialized = "table"
        m.notes.append(f"{emptied.where} empties the table before each load: a table model, built again each run")
    elif m.materialized == "incremental" and not any(isinstance(w.tree, exp.Merge) for w in writes):
        m.notes.append("each run adds the rows the load reads, as the INSERT did: an incremental model that appends "
                       "(the source holds only the rows staged since the last run)")
    merges = [w for w in writes if isinstance(w.tree, exp.Merge)]
    if merges:
        if len(writes) > 1:
            raise _Unfinished("loaded by a MERGE and by other statements")
        merge_model(m, merges[0], Renderer(resolve, m, merges[0].db), table)
        return
    parts, all_ctes, columns = [], [], None
    for i, w in enumerate(writes, 1):
        r = Renderer(resolve, m, w.db)
        if w.flow is not None:
            sub = Model(m.table, m.name, m.path)
            flow_model(sub, w, r, table, resolve.ddl)
            m.loads += sub.loads
            m.notes += [n for n in sub.notes if n not in m.notes]
            m.todo += sub.todo
            m.warehouse += sub.warehouse
            m.uses_rows |= sub.uses_rows
            if len(writes) == 1:
                m.sql = sub.sql
                return
            all_ctes.append((f"loaded_{i}", sub.sql))
            parts.append(f"loaded_{i}")
            continue
        ctes, body, cols = _insert_parts(w, r, table)
        m.loads.append(w.where)
        clash = {n.lower() for n, _ in ctes} & {n.lower() for n, _ in all_ctes}
        if clash:
            raise _Unfinished(f"two loads use the same CTE names ({', '.join(sorted(clash))}): rename one")
        all_ctes += ctes
        all_ctes.append((f"loaded_{i}" if len(writes) > 1 else "loaded", body))
        parts.append(f"loaded_{i}")
        columns = columns or cols
    if len(writes) > 1:
        m.notes.append(f"{len(writes)} loads write the table: their rows are put together with UNION ALL")
        all_ctes.append(("loaded", "\nunion all\n".join(f"select * from {p}" for p in parts)))
    last = "loaded"
    for k, u in enumerate(after, 1):
        from . import tsqlrewrite as rw
        r = Renderer(resolve, m, u.db, ctes={n for n, _ in all_ctes})
        m.notes.append(f"{u.where} updates the rows after the INSERT: the UPDATE is folded in as a CASE")
        all_ctes.append((f"updated_{k}", r.sql(rw.fold_update(u.tree, last, columns or [], {}, m.notes))))
        last = f"updated_{k}"
    m.sql = _with(all_ctes) + _select(_projection(columns or [], table, False, m), last)


def _config(m: Model) -> str:
    items = ({"materialized": m.materialized} if m.kind == "model" and m.materialized != "table" else {}) | m.config
    if not items:
        return ""
    return "{{ config(" + ", ".join(f"{k}={v!r}" for k, v in items.items()) + ") }}\n"


def _header(m: Model) -> str:
    lines = [f"{m.table}, loaded by {'; '.join(m.loads) or 'no package the files show'}"]
    lines += [f"NOTE: {n}" for n in m.notes] + [f"WAREHOUSE: {w}" for w in m.warehouse] + [f"TODO: {t}" for t in m.todo]
    return "{#\n" + "\n".join("  " + x for x in lines) + "\n#}\n"


def _tests(m: Model, table: Table | None) -> list[dict]:
    if table is None or m.kind != "model":
        return []
    out = []
    keys = [c for c in table.columns if c.key]
    unique_key = m.config.get("unique_key")
    if m.config.get("incremental_strategy") == "delete+insert":
        unique_key = None                   # the key of a batch (an invoice), which many rows share
    for c in table.columns:
        tests = []
        if (len(keys) == 1 and c is keys[0]) or (isinstance(unique_key, str) and unique_key.strip("[]").lower() == c.name.lower()):
            tests.append("unique")
        if not c.nullable:
            tests.append("not_null")
        if tests:
            out.append({"name": c.name, "data_tests": tests})
    return out


def _yaml(value, indent: int = 0) -> str:
    pad = " " * indent
    if isinstance(value, dict):
        return "\n".join(f"{pad}{k}:" + (f" {_scalar(v)}" if not isinstance(v, (dict, list)) or not v else
                                         "\n" + _yaml(v, indent + 2)) for k, v in value.items())
    if isinstance(value, list):
        lines = []
        for v in value:
            if isinstance(v, dict):
                inner = _yaml(v, indent + 2).lstrip()
                lines.append(f"{pad}- {inner}")
            else:
                lines.append(f"{pad}- {_scalar(v)}")
        return "\n".join(lines)
    return pad + _scalar(value)


def _scalar(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, list) and not v:
        return "[]"
    if isinstance(v, dict) and not v:
        return "{}"
    s = str(v)
    return s if re.fullmatch(r"[\w./+-]+", s) and s.lower() not in ("yes", "no", "true", "false", "null", "on", "off") \
        else '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


ROWS_MACRO = """{# Rows to count with: the old SQL numbered rows of system views (sys.all_objects), which a Warehouse
   query cannot read. 10^6 rows from VALUES; the query keeps its own TOP. #}
{% macro ssisbliss_rows() -%}
select 1 as n
from (values (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) a(v)
cross join (values (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) b(v)
cross join (values (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) c(v)
cross join (values (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) d(v)
cross join (values (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) e(v)
cross join (values (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) f(v)
{%- endmacro %}
"""

SCHEMA_MACRO = """{# The schema a model sets is the schema it gets (not target schema + "_" + it), as in the Fabric items. #}
{% macro generate_schema_name(custom_schema_name, node) -%}
    {{ custom_schema_name if custom_schema_name else target.schema }}
{%- endmacro %}
"""


def _files(models: list[Model], resolve: Resolver, rows: dict, doc: dict, name: str) -> dict[str, str]:
    files: dict[str, str] = {}
    for m in models:
        body = m.sql.rstrip() + "\n"
        if m.kind == "snapshot":
            files[m.path] = (_header(m) + f"{{% snapshot {m.name} %}}\n" + _config(m) + body + "{% endsnapshot %}\n")
        else:
            files[m.path] = _header(m) + _config(m) + body
    folders = _folder_settings(models, rows)
    tree: dict = {}
    for folder, s in sorted(folders.items()):
        node = tree
        for part in folder.split("/"):
            node = node.setdefault(part, {})
        node.update({"+database": s["database"], "+schema": s["schema"]})
    project = {"name": name, "version": "1.0", "profile": name, "model-paths": ["models"],
               "snapshot-paths": ["snapshots"], "macro-paths": ["macros"],
               "models": {name: {"+materialized": "table", **tree}}}
    files["dbt_project.yml"] = ("# Written by ssisbliss migrate-dbt from the SSIS estate: review every model before it "
                                "runs.\n" + _yaml(project) + "\n")
    sources = [{"name": db, "database": s["database"], "schema": s["schema"],
                "tables": [{"name": t, "identifier": ident} for t, ident in sorted(s["tables"].items())]}
               for db, s in sorted(resolve.sources.items())]
    files["models/sources.yml"] = ("# What dbt reads and does not build: bronze, landed by pipelines, and the archives "
                                   "loaded once.\n# Names keep their case: a Fabric item's collation makes them "
                                   "case-sensitive.\n" + _yaml({"version": 2, "sources": sources}) + "\n")
    by_folder: dict[str, list] = {}
    for m in models:
        tests = _tests(m, resolve.ddl.get(m.table))
        if tests:
            by_folder.setdefault(str(Path(m.path).parent), []).append({"name": m.name, "columns": tests})
    for folder, entries in sorted(by_folder.items()):
        files[f"{folder}/_tests.yml"] = ("# What the old tables enforced (NOT NULL, primary keys, MERGE keys): a "
                                         "Warehouse does not enforce keys.\n"
                                         + _yaml({"version": 2, "models": entries}) + "\n")
    files["macros/generate_schema_name.sql"] = SCHEMA_MACRO
    if any(m.uses_rows for m in models):
        files["macros/ssisbliss_rows.sql"] = ROWS_MACRO
    items = sorted({s["database"] for s in folders.values()})
    files["profiles.yml"] = _profiles(name, items[0] if items else "warehouse")
    files["README.md"] = _readme(models, name)
    return files


def _profiles(name: str, database: str) -> str:
    return f"""# fabric: the workspace's Warehouse (dbt-fabric). fabricsim: the local simulator (fabricsim/README.md),
# with dbt-sqlserver: dbt build --target fabricsim
{name}:
  target: fabric
  outputs:
    fabric:
      type: fabric
      driver: ODBC Driver 18 for SQL Server
      server: "{{{{ env_var('FABRIC_SQL_ENDPOINT') }}}}"
      port: 1433
      database: {database}
      schema: dbo
      authentication: CLI
      threads: 4
    fabricsim:
      type: sqlserver
      backend: mssql-python
      driver: ODBC Driver 18 for SQL Server
      server: 127.0.0.1
      port: "{{{{ env_var('FABRICSIM_PORT', '14333') | as_number }}}}"
      database: {database}
      schema: dbo
      user: sa
      password: "{{{{ env_var('FABRICSIM_PASSWORD') }}}}"
      trust_cert: true
      threads: 4
"""


def _readme(models: list[Model], name: str) -> str:
    lines = [f"# {name}: the SSIS estate as a dbt project", "",
             "Written by `ssisbliss migrate-dbt`. Each model starts with what loaded the old table and what to look "
             "at. A draft has TODOs left; review means it was translated with something to check.", "",
             "| Model | Status | Old table | What to check |", "|---|---|---|---|"]
    for m in models:
        check = "; ".join([*m.todo, *m.warehouse, *m.notes])[:300].replace("|", "/")
        lines.append(f"| `{m.path}` | {m.status} | {m.table} | {check} |")
    lines += ["", "Check the result against the old estate's answer key with `ssisbliss migrate-verify`."]
    return "\n".join(lines) + "\n"
