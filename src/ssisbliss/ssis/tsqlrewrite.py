"""Rewrites of hand-written T-SQL into one SELECT a dbt model can hold, each sure under a condition it states.

  hints           table hints (NOLOCK) and OPTION (...) go: they change locking and plans, not rows
  steps           a temp table filled, then UPDATEd in steps: a CTE per step; an UPDATE becomes a CASE per column
  recursive CTE   unrolled to the depth OPTION (MAXRECURSION n) allows: SQL Server fails past it, so no row is lost
  FOR XML PATH    STUFF((SELECT ',' + x ... FOR XML PATH('')), 1, 1, '') becomes STRING_AGG ... WITHIN GROUP
  PIVOT           a CASE per value with GROUP BY the other columns, which is what PIVOT does
  cursor          a cursor that inserts each row it fetches and keeps running sums: one SELECT with SUM() OVER
  variables       a variable becomes what the SQL sets it to (a literal, the clock, a scalar subquery), a string
                  in the variable's type; a batch id from SCOPE_IDENTITY(), or a value from control tables, a dbt var
  parameters      a procedure's parameters are what the EXEC that runs it passes
  functions       an inline table-valued function in FROM becomes its SELECT
  WHILE loop      a counter stepped by a constant: its values as rows, and the INSERT reads them once

What none of these covers raises Unfinished with what is left for a person.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


class Unfinished(Exception):
    pass


def script(statements: list) -> str:
    """The SQL text of a load's statements, as sqlglot gives them back."""
    return "\n".join(s if isinstance(s, str) else s.sql(dialect="tsql") for s in statements)


def _top_commas(text: str) -> list[str]:
    parts, depth, cur = [], 0, ""
    for ch in text:
        depth += ch == "("
        depth -= ch == ")"
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    return [*parts, cur]


def assignments(name: str, text: str) -> list[tuple[str, str]]:
    """(DECLARE or SET, value) for each place the text sets a T-SQL variable, in order."""
    found = []
    for m in re.finditer(r"\bDECLARE\s+([^;\n]+)", text, re.I):
        for item in _top_commas(m.group(1)):
            hit = re.match(rf"\s*{re.escape(name)}\s+[^=]+?=\s*(.+?)\s*$", item, re.I)
            if hit:
                found.append((m.start(), "DECLARE", hit.group(1)))
    for m in re.finditer(rf"\b(?:SET|SELECT)\s+{re.escape(name)}\s*=\s*([^;\n]+)", text, re.I):
        found.append((m.start(), "SET", m.group(1).strip()))
    return [(k, v) for _, k, v in sorted(found)]


def declared_type(name: str, text: str) -> str | None:
    """The type a DECLARE gives a T-SQL variable."""
    for m in re.finditer(r"\bDECLARE\s+([^;\n]+)", text, re.I):
        for item in _top_commas(m.group(1)):
            hit = re.match(rf"\s*{re.escape(name)}\s+(?:AS\s+)?(\w+\s*(?:\([^)]*\))?)", item, re.I)
            if hit:
                return hit.group(1)
    return None


def assigned(name: str, text: str) -> list[str]:
    """What a T-SQL variable is set to in the text: DECLARE @v type = x, SET @v = x, SELECT @v = x."""
    return [v for _, v in assignments(name, text)]


# ------------------------------------------------------------------------------------------- hints --

def drop_hints(tree, notes: list[str]) -> None:
    """Table hints and query options go, each named in the notes."""
    from sqlglot import exp
    for tbl in tree.find_all(exp.Table):
        if tbl.args.get("hints"):
            text = " ".join(h.sql(dialect="tsql") for h in tbl.args["hints"])
            tbl.set("hints", None)
            _note(notes, f"{text} left out: a Warehouse takes no table hints, and the rows are the same")
    for node in list(tree.find_all(exp.Select, exp.Union, exp.Insert)):
        options = node.args.get("options")
        if options:
            text = ", ".join(o.sql(dialect="tsql") for o in options)
            node.set("options", None)
            _note(notes, f"OPTION ({text}) left out: it changes the plan, not the rows")


def _note(notes: list[str], text: str) -> None:
    if text not in notes:
        notes.append(text)


def maxrecursion(tree) -> int | None:
    from sqlglot import exp
    for opt in tree.find_all(exp.QueryOption):
        if opt.this is not None and opt.this.name.upper() == "MAXRECURSION" and opt.expression is not None:
            return int(opt.expression.name)
    return None


# ------------------------------------------------------------------------------------ recursive CTE --

def is_recursive(cte) -> bool:
    from sqlglot import exp
    name = cte.alias_or_name.lower()
    return isinstance(cte.this, exp.Union) and any(t.name.lower() == name and not t.db
                                                   for t in cte.this.expression.find_all(exp.Table))


def unroll(cte, depth: int | None, notes: list[str]) -> list[tuple[str, object]]:
    """A recursive CTE as one CTE per level, and the CTE itself as their UNION ALL."""
    from sqlglot import exp
    name = cte.alias_or_name
    if depth is None:
        raise Unfinished(f"{name} is a recursive CTE, which a Warehouse does not run, and the SQL states no depth: "
                         f"OPTION (MAXRECURSION n) with the deepest level there can be lets it be unrolled")
    if depth > 32:
        raise Unfinished(f"{name} is a recursive CTE allowed {depth} levels: too deep to unroll; write the levels a "
                         f"hierarchy really has, or keep the hierarchy flattened in bronze")
    union = cte.this
    if not isinstance(union.this, exp.Select) or not isinstance(union.expression, exp.Select) or union.args.get("distinct"):
        raise Unfinished(f"{name} is a recursive CTE of more than one anchor and one UNION ALL member")
    anchor, member = union.this, union.expression
    columns = [c.name for c in cte.args["alias"].columns] if cte.args.get("alias") and cte.args["alias"].columns else \
        [p.alias_or_name for p in anchor.expressions]
    out = [(f"{name}_0", anchor.copy())]
    for k in range(1, depth + 1):
        step = member.copy()
        for t in step.find_all(exp.Table):
            if t.name.lower() == name.lower() and not t.db:
                t.set("this", exp.to_identifier(f"{name}_{k - 1}"))
        step.set("expressions", [exp.alias_(p.unalias() if isinstance(p, exp.Alias) else p, c)
                                 for p, c in zip(step.expressions, columns, strict=True)])
        out.append((f"{name}_{k}", step))
    first = anchor.copy()
    first.set("expressions", [exp.alias_(p.unalias() if isinstance(p, exp.Alias) else p, c)
                              for p, c in zip(first.expressions, columns, strict=True)])
    out[0] = (f"{name}_0", first)
    import sqlglot
    out.append((name, sqlglot.parse_one(" union all ".join(f"select * from {name}_{k}" for k in range(depth + 1)),
                                        dialect="tsql")))
    _note(notes, f"the recursive CTE {name} is unrolled to {depth} levels below its anchor, the depth OPTION "
                 f"(MAXRECURSION {depth}) allowed: SQL Server fails past it, so no row is lost")
    return out


# ------------------------------------------------------------------------------------- FOR XML PATH --

def string_agg(tree, notes: list[str]) -> None:
    """STUFF((SELECT sep + x FROM ... ORDER BY y FOR XML PATH('')), 1, len(sep), '') -> STRING_AGG."""
    from sqlglot import exp
    for stuff in list(tree.find_all(exp.Stuff)):
        sub = stuff.this
        sel = sub.this if isinstance(sub, exp.Subquery) else None
        fc = sel.args.get("for_") if isinstance(sel, exp.Select) else None
        if fc is None or fc.args.get("kind", "").upper() != "XML" or "PATH('')" not in fc.sql(dialect="tsql").replace(" ", ""):
            continue
        if len(sel.expressions) != 1 or not isinstance(sel.expressions[0], (exp.Add, exp.DPipe)):
            continue
        sep, value = sel.expressions[0].this, sel.expressions[0].expression
        start, length = stuff.args.get("start"), stuff.args.get("length")
        if not (isinstance(sep, exp.Literal) and sep.is_string and start is not None and start.name == "1"
                and length is not None and length.name == str(len(sep.name))):
            continue
        agg = sel.copy()
        agg.set("for_", None)
        order = agg.args.get("order")
        agg.set("order", None)
        this = exp.Order(this=value.copy(), expressions=[o.copy() for o in order.expressions]) if order else value.copy()
        agg.set("expressions", [exp.GroupConcat(this=this, separator=sep.copy())])
        stuff.replace(exp.Subquery(this=agg))
        _note(notes, "a list put together with FOR XML PATH is STRING_AGG ... WITHIN GROUP: the same text unless "
                     "a value holds &, < or >, which FOR XML PATH wrote as &amp;, &lt; and &gt;")


# ------------------------------------------------------------------------------------------- PIVOT --

def unpivot_pivot(tree, notes: list[str]) -> None:
    """FROM (SELECT ...) s PIVOT (AGG(v) FOR k IN ([a], [b])) p -> FROM (SELECT others, AGG(CASE WHEN k = 'a' THEN v
    END) AS [a], ... FROM (SELECT ...) s GROUP BY others) p."""
    from sqlglot import exp
    for source in list(tree.find_all(exp.Subquery, exp.Table)):
        pivots = source.args.get("pivots")
        if not pivots:
            continue
        pivot = pivots[0]
        if pivot.args.get("unpivot") or not isinstance(source, exp.Subquery) or not isinstance(source.this, exp.Select):
            raise Unfinished("a PIVOT over a table, or an UNPIVOT: write it as CASE with GROUP BY")
        columns = [p.alias_or_name for p in source.this.expressions]
        aggs = pivot.expressions
        field = pivot.args["fields"][0]
        key = field.this.name
        values = [v.name for v in field.expressions]
        used = {key.lower()} | {c.name.lower() for a in aggs for c in a.find_all(exp.Column)}
        others = [c for c in columns if c.lower() not in used]
        inner = source.copy()
        inner.set("pivots", None)
        if not inner.alias:
            inner.set("alias", exp.TableAlias(this=exp.to_identifier("pivot_source")))
        parts = [exp.column(c) for c in others]
        for v in values:
            literal = exp.Literal.number(v) if re.fullmatch(r"-?\d+(\.\d+)?", v) else exp.Literal.string(v)
            for a in aggs:
                agg = a.copy()
                arg = agg.this
                case = exp.Case(ifs=[exp.If(this=exp.EQ(this=exp.column(key), expression=literal), true=arg.copy())])
                agg.set("this", case)
                parts.append(exp.alias_(agg, exp.to_identifier(v, quoted=True)))
        select = exp.Select(expressions=parts).from_(inner)
        if others:
            select = select.group_by(*[exp.column(c) for c in others])
        alias = pivot.args.get("alias") or source.args.get("alias")
        source.replace(exp.Subquery(this=select, alias=alias.copy() if alias else None))
        _note(notes, f"PIVOT on {key} is a CASE per value ({', '.join(values)}) with GROUP BY "
                     f"{', '.join(others) or 'nothing'}, which is what PIVOT does")


# --------------------------------------------------------------------------------- UPDATE as CASE --

def updated_table(update) -> str:
    """The table an UPDATE writes: its own name, or the table its alias stands for in FROM."""
    from sqlglot import exp
    name = update.this.name
    source = update.args.get("from_") or update.args.get("from")
    if source is not None:
        for t in source.find_all(exp.Table):
            if t.alias_or_name.lower() == name.lower():
                return t.name
    return name


def fold_update(update, prev: str, columns: list[str], replace: dict[str, str], notes: list[str]):
    """The rows of `prev` after the UPDATE: each column it sets is CASE WHEN the row matched THEN the new value ELSE
    the old. A join becomes a LEFT JOIN with a marker; `replace` maps tables in it (the temp table being updated)
    to the CTE of their current rows."""
    from sqlglot import exp
    target = update.this
    alias = target.name
    source = update.args.get("from_") or update.args.get("from")
    joins = []
    if source is not None:
        base = source.this
        if not isinstance(base, exp.Table) or base.alias_or_name.lower() != alias.lower():
            raise Unfinished("an UPDATE whose FROM does not start with the table it updates")
        joins = list(base.args.get("joins") or []) + list(update.args.get("joins") or [])
    sets = {}
    for e in update.expressions:
        if not isinstance(e, exp.EQ) or not isinstance(e.this, exp.Column):
            raise Unfinished(f"an UPDATE that sets {e.sql(dialect='tsql')}")
        sets[e.this.name.lower()] = e.expression.copy()
    conditions = []
    where = update.args.get("where")
    if where is not None:
        conditions.append(where.this.copy())
    new_joins = []
    for i, j in enumerate(joins, 1):
        if j.side or (j.kind and j.kind.upper() not in ("INNER",)):
            raise Unfinished("an UPDATE with an outer join")
        src = j.this.copy()
        marker = f"ssisbliss_matched_{i}"
        if isinstance(src, exp.Subquery) and isinstance(src.this, exp.Select):
            src.this.set("expressions", [*src.this.expressions, exp.alias_(exp.Literal.number(1), marker)])
        elif isinstance(src, exp.Table):
            src = exp.Subquery(this=exp.select("*", exp.alias_(exp.Literal.number(1), marker)).from_(
                exp.Table(this=src.this.copy(), db=src.args.get("db"), catalog=src.args.get("catalog"))),
                alias=exp.TableAlias(this=exp.to_identifier(src.alias_or_name)))
        else:
            raise Unfinished("an UPDATE joined to something other than a table or a subquery")
        for t in src.find_all(exp.Table):
            if t.name.lower() in replace and not t.db:
                t.set("this", exp.to_identifier(replace[t.name.lower()]))
        new_joins.append(exp.Join(this=src, on=j.args["on"].copy(), side="LEFT"))
        conditions.append(exp.EQ(this=exp.column(marker, src.alias), expression=exp.Literal.number(1)))
    cond = None
    for c in conditions:
        cond = c if cond is None else exp.And(this=cond, expression=c)
    parts = []
    for c in columns:
        old = exp.column(c, alias)
        if c.lower() in sets:
            new = sets[c.lower()]
            value = new if cond is None else exp.Case(ifs=[exp.If(this=cond.copy(), true=new)], default=old)
            parts.append(exp.alias_(value, c))
        else:
            parts.append(exp.alias_(old, c))
    select = exp.Select(expressions=parts).from_(exp.Table(this=exp.to_identifier(prev),
                                                           alias=exp.TableAlias(this=exp.to_identifier(alias))))
    for j in new_joins:
        select = select.join(j)
    if joins:
        _note(notes, "an UPDATE joined to other rows is a LEFT JOIN and a CASE: the same rows while the join "
                     "matches each row at most once, as an UPDATE needs")
    return select


# ------------------------------------------------------------------------------------------ cursor --

_CURSOR = re.compile(r"\bDECLARE\s+(\w+)\s+CURSOR\b.*?\bFOR\s+(SELECT\b.*?)(?=;|\bOPEN\b|$)", re.I | re.S)


def cursor_select(text: str, insert, notes: list[str]):
    """A cursor's rows inserted one at a time, as (the cursor's SELECT, a SELECT from cursor_rows, its CTE). None
    when the INSERT is not fed by a cursor."""
    import sqlglot
    from sqlglot import exp
    values = insert.expression
    if not isinstance(values, exp.Values) or len(values.expressions) != 1:
        return None
    row = values.expressions[0].expressions
    for name, select in _CURSOR.findall(text):
        fetch = re.search(rf"\bFETCH\s+(?:NEXT\s+)?FROM\s+{re.escape(name)}\s+INTO\s+(@\w+(?:\s*,\s*@\w+)*)", text, re.I)
        if not fetch:
            continue
        fetched = [v.lower() for v in re.findall(r"@\w+", fetch.group(1))]
        used = [v.lower() for e in row for v in re.findall(r"@\w+", e.sql(dialect="tsql"))]
        if not set(used) & set(fetched):
            continue
        query = sqlglot.parse_one(select, dialect="tsql")
        if len(query.expressions) != len(fetched):
            raise Unfinished(f"the cursor {name} fetches {len(fetched)} variables from {len(query.expressions)} columns")
        order = query.args.get("order")
        if order is None:
            raise Unfinished(f"the cursor {name} has no ORDER BY: the order its rows came in is not known")
        names = [v.lstrip("@") for v in fetched]
        query.set("expressions", [exp.alias_(p.unalias() if isinstance(p, exp.Alias) else p, n)
                                  for p, n in zip(query.expressions, names, strict=True)])
        keys = []
        for o in order.expressions:
            text_o = o.this.sql(dialect="tsql")
            hit = next((n for p, n in zip(query.expressions, names, strict=True)
                        if p.unalias().sql(dialect="tsql") == text_o), None)
            if hit is None:
                raise Unfinished(f"the cursor {name} is ordered by {text_o}, which it does not fetch")
            keys.append(f"{hit}{' desc' if o.args.get('desc') else ''}")
        query.set("order", None)
        sums = {}
        for acc, expr in re.findall(r"\bSET\s+(@\w+)\s*=\s*\1\s*\+\s*([^;\n]+)", text, re.I):
            sets = assignments(acc, text)
            declared = [v for k, v in sets if k == "DECLARE"]
            if len(sets) != 2 or not declared or not re.fullmatch(r"-?[\d.]+", declared[0]):
                raise Unfinished(f"the running value {acc} is set in more places than its DECLARE and the loop")
            sums[acc.lower()] = (declared[0], expr.strip())
        out = []
        for e in row:
            sql = e.sql(dialect="tsql")
            var = sql.lower()
            if var in fetched:
                out.append(var.lstrip("@"))
            elif var in sums:
                start, expr = sums[var]
                expr = re.sub(r"@(\w+)", lambda m: m.group(1) if f"@{m.group(1).lower()}" in fetched else m.group(0), expr)
                if "@" in expr:
                    raise Unfinished(f"the running value {sql} adds {expr}, which is not a fetched column")
                out.append(f"{start} + sum({expr}) over (order by {', '.join(keys)} rows between unbounded preceding "
                           f"and current row)")
            elif "@" not in sql:
                out.append(sql)
            else:
                raise Unfinished(f"the cursor's INSERT uses {sql}, which is neither fetched nor a running sum")
        cols = [i.name for i in insert.this.expressions] if isinstance(insert.this, exp.Schema) else []
        _note(notes, f"the cursor {name} inserted a row per fetch, in the order of {', '.join(keys)}: one SELECT, its "
                     f"running sums as SUM() OVER that order")
        body = sqlglot.parse_one("select " + ", ".join(f"{v} as {c}" if cols else v
                                                       for v, c in zip(out, cols or out, strict=True))
                                 + " from cursor_rows", dialect="tsql")
        return query, body
    return None


# --------------------------------------------------------------------------------------- variables --

_RUN_ID = re.compile(r"\bSCOPE_IDENTITY\s*\(|@@IDENTITY\b|\bIDENT_CURRENT\s*\(", re.I)


def inline_variables(tree, text: str, notes: list[str], jinja, control=None) -> None:
    """Each @variable in the tree becomes what the text sets it to, once and only once. `jinja(text)` gives a
    placeholder for a jinja expression. A value read from control tables (`control(sql)` says so: a run log, a
    lineage row) is the run's own now: a dbt var named as the variable."""
    import sqlglot
    from sqlglot import exp
    for p in list(tree.find_all(exp.Parameter)):
        if isinstance(p.this, exp.Parameter) or p.find_ancestor(exp.Parameter) is not None:
            continue                                  # @@ROWCOUNT and the like
        name = "@" + p.name
        values = assigned(name, text)
        if not values:
            raise Unfinished(f"uses {name}, which the SQL does not set (a parameter or a package variable): give "
                             f"it a value with a dbt var")
        if len(set(values)) > 1:
            raise Unfinished(f"uses {name}, which the SQL sets more than once")
        value = values[0]
        if _RUN_ID.search(value):
            p.replace(exp.to_identifier(jinja("{{ var('batch_id', 0) }}")))
            _note(notes, f"{name} was the batch id the procedure got from its own row in a batch table "
                         f"({value}): the dbt run is the batch now; pass it with --vars '{{batch_id: ...}}', or use "
                         f"invocation_id")
            continue
        if control is not None and control(value):
            var = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", p.name).lower()
            p.replace(exp.to_identifier(jinja(f"{{{{ var('{var}', 0) }}}}")))
            _note(notes, f"{name} came from a control table ({' '.join(value.split())}): the dbt run takes the place "
                         f"of that row; pass it with --vars '{{{var}: ...}}', or use invocation_id")
            continue
        new = sqlglot.parse_one(value, dialect="tsql")
        kind = declared_type(name, text)
        if kind and isinstance(new, exp.Literal) and new.is_string:
            from .ssisexpr import fabric_type        # a string keeps the variable's type: compared as text it
            kind = fabric_type(kind)                  # would be a datetime2(7), which no Warehouse column equals
            new = exp.Cast(this=new, to=exp.DataType.build(kind, dialect="tsql"))
            value = f"{value} as {kind}"
        p.replace(new)
        _note(notes, f"{name} is put in as what the SQL sets it to: {value}")


# ------------------------------------------------------------------------------------- parameters --

_LITERAL = re.compile(r"N?'(?:[^']|'')*'|-?\d+(?:\.\d+)?", re.I)


def bound_parameters(caller: str, call: str, params: list[tuple[str, str]]) -> str:
    """DECLARE statements that give a procedure's parameters what the caller's EXEC of it passes: a literal, or a
    variable the caller sets once. `call` is the procedure's name (its last part is matched)."""
    name = call.split(".")[-1]
    out = []
    for m in re.finditer(rf"\bEXEC(?:UTE)?\s+(?:@\w+\s*=\s*)?[\w\[\]. ]*?\[?{re.escape(name)}\]?(?=[\s;]|$)([^;\n]*)",
                         caller, re.I):
        args = [a.strip() for a in _top_commas(m.group(1)) if a.strip()]
        for i, arg in enumerate(args):
            named = re.match(r"(@\w+)\s*=\s*(.+)$", arg, re.S)
            target = next((p for p in params if named and p[0].lower() == named.group(1).lower()), None) if named \
                else params[i] if i < len(params) else None
            value = (named.group(2) if named else arg).strip()
            value = re.sub(r"\s+OUT(?:PUT)?$", "", value, flags=re.I)
            if target is None:
                continue
            if re.fullmatch(r"@\w+", value):
                set_to = assigned(value, caller)
                if len(set(set_to)) != 1:
                    continue
                value = set_to[0]
            elif not _LITERAL.fullmatch(value):
                continue
            out.append(f"DECLARE {target[0]} {target[1]} = {value};")
        break
    return "\n".join(out)


# -------------------------------------------------------------------------------------- functions --

def inline_functions(tree, functions: dict, notes: list[str]) -> None:
    """A call of an inline table-valued function (RETURNS TABLE AS RETURN SELECT ...) in FROM becomes its SELECT,
    with the parameters put in: a Warehouse needs no function, and the rewrites see the SQL it runs.
    `functions` maps schema.name (lower case) -> (parameters, SELECT text)."""
    import sqlglot
    from sqlglot import exp
    for tbl in list(tree.find_all(exp.Table)):
        call = tbl.this
        if not isinstance(call, exp.Anonymous):
            continue
        key = f"{(tbl.db or 'dbo')}.{call.name}".lower()
        if key not in functions:
            continue
        params, text = functions[key]
        body = sqlglot.parse_one(text, dialect="tsql")
        args = list(call.expressions)
        if len(args) != len(params):
            raise Unfinished(f"{key} is called with {len(args)} values for {len(params)} parameters")
        values = {p.lower(): a for p, a in zip(params, args, strict=True)}
        for prm in list(body.find_all(exp.Parameter)):
            v = values.get("@" + prm.name.lower())
            if v is not None:
                prm.replace(v.copy())
        alias = tbl.args.get("alias") or exp.TableAlias(this=exp.to_identifier(call.name))
        tbl.replace(exp.Subquery(this=body, alias=alias.copy()))
        _note(notes, f"the function {key} is put in as the SELECT it returns")


# --------------------------------------------------------------------------------- counter loops --

_STEP = re.compile(r"^DATEADD\s*\(\s*(\w+)\s*,\s*(\d+)\s*,\s*(@\w+)\s*\)$|^(@\w+)\s*\+\s*(\d+)$", re.I)
_UNIT_ROWS = {"day": 730000, "dd": 730000, "d": 730000, "week": 104000, "wk": 104000, "ww": 104000,
              "month": 24000, "mm": 24000, "m": 24000, "quarter": 8000, "qq": 8000, "q": 8000,
              "year": 2000, "yy": 2000, "yyyy": 2000}


@dataclass
class Loop:
    variable: str             # @DateCounter
    counter: object           # the SELECT of the counter's values (column v), variables not yet put in
    guard: tuple | None       # (table, column): IF NOT EXISTS (SELECT 1 FROM table WHERE column = @v)


def counter_loop(text: str, query, notes: list[str], rows: str) -> Loop | None:
    """A WHILE loop that steps a counter and runs the INSERT once a value (DECLARE @v = start; WHILE cond BEGIN
    [IF NOT EXISTS (SELECT 1 FROM t WHERE c = @v)] INSERT ... @v ...; SET @v = DATEADD(unit, k, @v) END): the
    counter's values as rows, and the INSERT's query reading them in place of @v. `rows` is the SQL that gives
    rows to number. None when the query uses no variable such a loop steps."""
    import sqlglot
    from sqlglot import exp
    used = {"@" + p.name.lower(): "@" + p.name for p in query.find_all(exp.Parameter)}
    for var in sorted(used.values()):
        sets = assignments(var, text)
        if len(sets) != 2 or sets[0][0] != "DECLARE" or sets[1][0] != "SET":
            continue
        start, step = sets[0][1], sets[1][1].rstrip(";").strip()
        m = _STEP.match(step)
        if not m or (m.group(3) or m.group(4)).lower() != var.lower():
            continue
        loop = re.search(r"\bWHILE\b(.+?)\bBEGIN\b(.*?)\bSET\s+" + re.escape(var) + r"\s*=", text, re.I | re.S)
        if not loop or var.lower() not in loop.group(1).lower():
            continue
        cond, body = loop.group(1).strip(), loop.group(2)
        unit, k = (m.group(1).lower(), int(m.group(2))) if m.group(1) else (None, int(m.group(5)))
        limit = _UNIT_ROWS.get(unit, 0) if unit else 1000000
        if not limit:
            raise Unfinished(f"a WHILE loop steps {var} by DATEADD({unit}, ...): count it by hand")
        kind = declared_type(var, text)
        value = (f"DATEADD({unit}, {k} * (n - 1), {start})" if unit else f"{start} + {k} * (n - 1)")
        if kind:
            value = f"CAST({value} AS {kind})"
        counter = sqlglot.parse_one(
            f"SELECT v FROM (SELECT {value} AS v FROM (SELECT TOP ({limit}) ROW_NUMBER() OVER (ORDER BY (SELECT NULL))"
            f" AS n FROM {rows} AS r) AS s) AS c WHERE {re.sub(re.escape(var), 'v', cond, flags=re.I)}",
            dialect="tsql")
        guard = None
        g = re.search(r"\bIF\s+NOT\s+EXISTS\s*\(\s*SELECT\s+1\s+FROM\s+([\w\[\]. ]+?)\s+WHERE\s+(\[[^\]]+\]|\w+)\s*=\s*"
                      + re.escape(var) + r"\s*\)", body, re.I)
        if g:
            guard = (g.group(1).strip(), g.group(2).strip("[]"))
        _bind_counter(query, var)
        _note(notes, f"the WHILE loop over {var} ({start}, then {step}, while {' '.join(cond.split())}) is the "
                     f"counter's values as rows: the INSERT runs once for all of them")
        return Loop(var, counter, guard)
    return None


def _bind_counter(query, var: str) -> None:
    """@v in the query becomes counter.v; the SELECT that names it reads the counter: as its FROM when it has
    none (a function's SELECT put in), else joined to what it reads (once per value, as the loop ran it)."""
    from sqlglot import exp
    selects = []
    for p in list(query.find_all(exp.Parameter)):
        if "@" + p.name.lower() != var.lower():
            continue
        sel = p.find_ancestor(exp.Select)
        p.replace(exp.column("v", "counter"))
        if sel is not None and all(sel is not s for s in selects):
            selects.append(sel)
    for sel in selects:
        if sel.args.get("group") is not None or sel.args.get("distinct") is not None or sel.args.get("limit") \
                is not None or any(isinstance(e, exp.AggFunc) for x in sel.expressions for e in x.find_all(exp.AggFunc)):
            raise Unfinished("the loop's INSERT groups, counts or takes TOP rows each round: join the counter by hand")
        counter = exp.Table(this=exp.to_identifier("counter"))
        if (sel.args.get("from_") or sel.args.get("from")) is None:
            sel.from_(counter, copy=False)
        else:
            sel.join(counter, join_type="cross", copy=False)
