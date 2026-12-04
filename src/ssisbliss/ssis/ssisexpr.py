"""SSIS expressions (Derived Column, Conditional Split) as T-SQL, for a dbt model in a Fabric Warehouse.

    to_tsql('UPPER(REPLACENULL(CountryCode, "SE"))')          -> UPPER(COALESCE(CountryCode, 'SE'))
    to_tsql('Quantity <= 0 || Status == "X"', condition=True) -> Quantity <= 0 OR Status = 'X'
    to_tsql('(DT_I4)(DT_WSTR,8)YEAR(d)')                      -> CAST(CAST(YEAR(d) AS varchar(32)) AS int)

A cast applies to the operand right after it, as in SSIS. A comparison used as a value becomes a CASE giving a
bit; a value used as a condition is compared with 1. What has no T-SQL counterpart here (TOKEN, HEX, bitwise
operators, variables) raises ExprError, and the model that needed it is left a draft.
"""
from __future__ import annotations

import re


class ExprError(ValueError):
    pass


_TOKEN = re.compile(r"""
    (?P<ws>\s+)
  | (?P<cast>\(\s*DT_\w+\s*(?:,[^()]*)?\))
  | (?P<str>"(?:[^"\\]|\\.)*")
  | (?P<num>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?[LlUu]*)
  | (?P<var>@\[[^\]]+\]|@\w+(?:::\w+)?)
  | (?P<col>\[[^\]]+\])
  | (?P<lineage>\#\{[^}]+\}|\#\d+)
  | (?P<name>[A-Za-z_]\w*)
  | (?P<op>==|!=|<=|>=|&&|\|\||[-+*/%<>!?:(),&|^~])
""", re.X)

# binary operators: SSIS precedence, the T-SQL spelling, and whether the result is a condition
_BINARY = {"||": (1, "OR", True), "&&": (2, "AND", True), "==": (4, "=", True), "!=": (4, "<>", True),
           "<": (5, "<", True), ">": (5, ">", True), "<=": (5, "<=", True), ">=": (5, ">=", True),
           "+": (6, "+", False), "-": (6, "-", False), "*": (7, "*", False), "/": (7, "/", False),
           "%": (7, "%", False)}
_UNSUPPORTED_OPS = {"&", "|", "^", "~"}

_SAME = {"UPPER", "LOWER", "LTRIM", "RTRIM", "TRIM", "SUBSTRING", "RIGHT", "LEFT", "REPLACE", "REVERSE", "YEAR",
         "MONTH", "DAY", "ABS", "CEILING", "FLOOR", "ROUND", "POWER", "SQRT", "SIGN", "EXP", "SQUARE", "REPLICATE",
         "GETDATE", "GETUTCDATE", "LEN"}
_RENAMED = {"REPLACENULL": "COALESCE", "LN": "LOG", "LOG": "LOG10", "CODEPOINT": "UNICODE"}
_DATEPARTS = {"DATEADD", "DATEDIFF", "DATEPART"}


def ssis_type(name: str, args: list[str]) -> str:
    """The T-SQL type (in a Fabric Warehouse's types) for an SSIS data type: DT_I4, DT_WSTR with 50, ..."""
    n = name.upper()
    a = [x.strip() for x in args if x.strip()]
    simple = {"DT_I1": "smallint", "DT_I2": "smallint", "DT_I4": "int", "DT_I8": "bigint", "DT_UI1": "smallint",
              "DT_UI2": "int", "DT_UI4": "bigint", "DT_UI8": "decimal(20,0)", "DT_R4": "real", "DT_R8": "float",
              "DT_BOOL": "bit", "DT_CY": "decimal(19,4)", "DT_DBDATE": "date", "DT_DATE": "datetime2(6)",
              "DT_DBTIMESTAMP": "datetime2(3)", "DT_DBTIME": "time(0)", "DT_GUID": "uniqueidentifier",
              "DT_TEXT": "varchar(max)", "DT_NTEXT": "varchar(max)", "DT_IMAGE": "varbinary(max)",
              "DT_FILETIME": "datetime2(6)"}
    if n in simple:
        return simple[n]
    if n == "DT_WSTR" and a:
        return fabric_type(f"nvarchar({a[0]})")
    if n == "DT_STR" and a:
        return f"varchar({a[0]})"
    if n == "DT_NUMERIC" and len(a) >= 2:
        return f"decimal({a[0]},{a[1]})"
    if n == "DT_DECIMAL" and a:
        return f"decimal(38,{a[0]})"
    if n in ("DT_DBTIMESTAMP2", "DT_DBTIME2") and a:
        return f"{'datetime2' if n == 'DT_DBTIMESTAMP2' else 'time'}({min(int(a[0]), 6)})"
    if n == "DT_DBTIMESTAMPOFFSET":
        return "datetime2(6)"
    if n == "DT_BYTES" and a:
        return f"varbinary({a[0]})"
    raise ExprError(f"no T-SQL type for ({name}{', ' + ', '.join(a) if a else ''})")


def fabric_type(sql_type: str) -> str:
    """A SQL Server column type as a Fabric Warehouse has it. Text is UTF-8 there and varchar(n) counts bytes, so
    nvarchar(n) becomes varchar(4n) (at most 8000): varchar(n) would cut 'Åsa Öberg' to 'Åsa Öbe' without an
    error. datetime keeps its milliseconds, datetime2 and time keep at most six digits. geography and geometry are
    their well-known binary (WKB), as varbinary."""
    t = re.sub(r"^sys\s*\.\s*", "", sql_type.strip().lower())
    m = re.fullmatch(r"(\w+)\s*(?:\(\s*([^)]*)\))?", t)
    if not m:
        return t
    base, args = m.group(1), [a.strip() for a in (m.group(2) or "").split(",") if a.strip()]
    if base in ("nvarchar", "nchar"):
        if not args or args[0] == "max" or int(args[0]) * 4 > 8000:
            return "varchar(max)" if base == "nvarchar" and (not args or args[0] == "max") else "varchar(8000)"
        return f"varchar({int(args[0]) * 4})"
    if base in ("text", "ntext", "xml"):
        return "varchar(max)"
    if base in ("image", "geography", "geometry"):         # spatial values as their well-known binary
        return "varbinary(max)"
    if base == "datetime":
        return "datetime2(3)"
    if base == "smalldatetime":
        return "datetime2(0)"
    if base in ("datetime2", "time", "datetimeoffset"):
        digits = min(int(args[0]), 6) if args else 6
        return f"{'time' if base == 'time' else 'datetime2'}({digits})"
    if base == "money":
        return "decimal(19,4)"
    if base == "smallmoney":
        return "decimal(10,4)"
    if base == "tinyint":
        return "smallint"
    if base == "numeric":
        return f"decimal({','.join(args)})" if args else "decimal(18,0)"
    if base == "rowversion" or base == "timestamp":
        return "varbinary(8)"
    return t


def _tokens(text: str) -> list[tuple[str, str]]:
    out, i = [], 0
    while i < len(text):
        m = _TOKEN.match(text, i)
        if not m:
            raise ExprError(f"cannot read {text[i:i + 20]!r}")
        if m.lastgroup != "ws":
            out.append((m.lastgroup, m.group()))
        i = m.end()
    return out


class _Node:
    """T-SQL text, its precedence (9 for an operand) and whether it is a condition (a boolean)."""
    __slots__ = ("sql", "prec", "cond")

    def __init__(self, sql: str, prec: int = 9, cond: bool = False):
        self.sql, self.prec, self.cond = sql, prec, cond


def _value(n: _Node) -> str:
    return f"CASE WHEN {n.sql} THEN CAST(1 AS bit) ELSE CAST(0 AS bit) END" if n.cond else n.sql


def _condition(n: _Node) -> str:
    return n.sql if n.cond else f"{_wrap(n, 4)} = 1"


def _wrap(n: _Node, prec: int) -> str:
    return f"({n.sql})" if n.prec < prec else n.sql


class _Parser:
    def __init__(self, text: str):
        self.text = text
        self.toks = _tokens(text)
        self.i = 0

    def peek(self, k: int = 0) -> tuple[str, str] | None:
        return self.toks[self.i + k] if self.i + k < len(self.toks) else None

    def at(self, value: str, kind: str | None = None) -> bool:
        t = self.peek()
        return t is not None and (t[1] == value if kind is None else t[0] == kind)

    def take(self, value: str | None = None) -> tuple[str, str]:
        t = self.peek()
        if t is None or (value is not None and t[1] != value):
            raise ExprError(f"expected {value or 'more'} in {self.text!r}")
        self.i += 1
        return t

    def parse(self) -> _Node:
        n = self.ternary()
        if self.peek() is not None:
            raise ExprError(f"unexpected {self.take()[1]!r} in {self.text!r}")
        return n

    def ternary(self) -> _Node:
        cond = self.binary(1)
        if self.at("?"):
            self.take("?")
            a = self.ternary()
            self.take(":")
            b = self.ternary()
            return _Node(f"CASE WHEN {_condition(cond)} THEN {_value(a)} ELSE {_value(b)} END")
        return cond

    def binary(self, min_prec: int) -> _Node:
        left = self.unary()
        while True:
            t = self.peek()
            if t is None or t[0] != "op":
                return left
            if t[1] in _UNSUPPORTED_OPS:
                raise ExprError(f"the bitwise operator {t[1]} in {self.text!r}")
            if t[1] not in _BINARY or _BINARY[t[1]][0] < min_prec:
                return left
            prec, sql, cond = _BINARY[self.take()[1]]
            right = self.binary(prec + 1)
            if prec <= 2:
                left = _Node(f"{_wrap_cond(left, prec)} {sql} {_wrap_cond(right, prec)}", prec, True)
            else:
                lhs, rhs = (_value(left), _value(right)) if cond else (left.sql, right.sql)
                lhs = f"({lhs})" if left.prec < prec and not left.cond else lhs
                rhs = f"({rhs})" if right.prec <= prec and not right.cond else rhs
                left = _Node(f"{lhs} {sql} {rhs}", prec, cond)

    def unary(self) -> _Node:
        t = self.peek()
        if t is None:
            raise ExprError(f"{self.text!r} ends too soon")
        if t[0] == "op" and t[1] == "!":
            self.take()
            n = self.unary()
            return _Node(f"NOT {_condition(n)}" if n.prec == 9 and n.cond else f"NOT ({_condition(n)})", 3, True)
        if t[0] == "op" and t[1] == "-":
            self.take()
            n = self.unary()
            return _Node(f"-{_wrap(n, 8)}", 8)
        if t[0] == "cast":
            self.take()
            name, *args = t[1].strip("() ").split(",")
            n = self.unary()
            return _Node(f"CAST({_value(n)} AS {ssis_type(name, args)})")
        return self.primary()

    def primary(self) -> _Node:
        kind, text = self.take()
        if kind == "op" and text == "(":
            n = self.ternary()
            self.take(")")
            return _Node(n.sql if n.prec == 9 else f"({n.sql})", 9, n.cond)
        if kind == "str":
            body = re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t", "r": "\r"}.get(m.group(1), m.group(1)), text[1:-1])
            return _Node("'" + body.replace("'", "''") + "'")
        if kind == "num":
            return _Node(text.rstrip("LlUu"))
        if kind == "col":
            return _Node(text)
        if kind == "var":
            raise ExprError(f"the variable {text} (a dbt var() is the place for it)")
        if kind == "lineage":
            raise ExprError(f"a lineage reference {text}: use the FriendlyExpression")
        if kind == "name":
            upper = text.upper()
            if upper in ("TRUE", "FALSE"):
                return _Node("1 = 1" if upper == "TRUE" else "1 = 0", 4, True)
            if upper == "NULL" and self.at("", "cast"):
                name, *args = self.take()[1].strip("() ").split(",")
                return _Node(f"CAST(NULL AS {ssis_type(name, args)})")
            if self.at("("):
                return self.call(upper)
            return _Node(text)
        raise ExprError(f"unexpected {text!r} in {self.text!r}")

    def call(self, fn: str) -> _Node:
        self.take("(")
        args: list[_Node] = []
        if not self.at(")"):
            while True:
                args.append(self.ternary())
                if self.at(","):
                    self.take(",")
                    continue
                break
        self.take(")")
        values = [_value(a) for a in args]
        if fn == "ISNULL":
            if len(args) != 1:
                raise ExprError("ISNULL takes one argument in SSIS")
            return _Node(f"{_wrap(args[0], 8)} IS NULL", 4, True)
        if fn in _DATEPARTS:
            part = values[0].strip("'") if values else ""
            if not re.fullmatch(r"[A-Za-z]+", part):
                raise ExprError(f"{fn} with a date part that is not a literal")
            return _Node(f"{fn}({part}, {', '.join(values[1:])})")
        if fn == "FINDSTRING":
            if len(values) == 3 and values[2] == "1":
                return _Node(f"CHARINDEX({values[1]}, {values[0]})")
            raise ExprError("FINDSTRING for an occurrence other than the first")
        if fn in _RENAMED:
            return _Node(f"{_RENAMED[fn]}({', '.join(values)})")
        if fn in _SAME:
            return _Node(f"{fn}({', '.join(values)})")
        raise ExprError(f"the SSIS function {fn}")


def to_tsql(text: str, condition: bool = False) -> str:
    """The T-SQL for an SSIS expression: a value, or with condition=True a search condition."""
    n = _Parser(text).parse()
    return _condition(n) if condition else _value(n)


def _wrap_cond(n: _Node, prec: int) -> str:
    s = _condition(n)
    return f"({s})" if n.cond and n.prec < prec else s
