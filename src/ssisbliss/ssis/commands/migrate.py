"""Migration to Microsoft Fabric: how the estate's databases map onto a medallion architecture."""
from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from ..ispac import Ispac
from ..model import Package, ProjectInfo
from .common import Reply, _catalog, _env, reply

_SKIP = ("bin", "obj")


def _project_dirs(root: Path) -> list[Path]:
    """root itself when it holds packages, else the folders below it (two levels) that do."""
    if any(root.glob("*.dtsx")):
        return [root]
    found = []
    for pattern in ("*/*.dtsx", "*/*/*.dtsx"):
        for f in sorted(root.glob(pattern)):
            d = f.parent
            if d not in found and not any(x.startswith(".") or x.lower() in _SKIP for x in d.relative_to(root).parts):
                found.append(d)
    return found


def _label(folder: Path) -> str:
    dtproj = next(iter(sorted(folder.glob("*.dtproj"))), None)
    return dtproj.stem if dtproj else folder.resolve().name


def read_estate(a) -> tuple[dict[str, Package], str]:
    """Every package of the estate, keyed PROJECT/Package.dtsx: from project folders, or every project deployed
    to the server."""
    packages: dict[str, Package] = {}
    if a.env or a.server:
        env = _env(a)
        cat = _catalog(env, a)
        rows = [(r["folder"], r["project"]) for r in cat.list_projects(getattr(a, "folder", None)) if r.get("project")]
        names = [p for _, p in rows]
        for folder, project in rows:
            p = cat.project(folder, project)
            if p is None:
                continue
            label = project if names.count(project) == 1 else f"{folder}/{project}"
            ispac = Ispac(cat.get_project(folder, project))
            info = ProjectInfo.from_ispac(ispac, label, cat.parameter_bindings(p.project_id),
                                          cat.environment_values(p.project_id))
            for n in ispac.package_names:
                packages[f"{label}/{n}"] = Package.parse(ispac.package(n), info)
        return packages, f"{env.name or env.server}: {len(rows)} deployed projects"
    roots = [Path(d) for d in (a.dir or ["."])]
    folders = [f for r in roots for f in _project_dirs(r)]
    if not folders:
        raise ValueError(f"no .dtsx files in {', '.join(map(str, roots))} or the folders below: give --dir with the "
                         f"folder that holds the SSIS projects, or --env for the deployed projects")
    labels = [_label(f) for f in folders]
    for folder, label in zip(folders, labels, strict=True):
        if labels.count(label) > 1:
            label = f"{folder.resolve().parent.name}/{label}"
        info = ProjectInfo.from_folder(folder, label)
        for file in sorted(folder.glob("*.dtsx")):
            packages[f"{label}/{file.name}"] = Package.parse(file.read_bytes(), info)
    return packages, f"{len(folders)} project folders (your files)"


def settings_from(a):
    """The [migration] section of ssisbliss.toml (--config, else here or a parent, else the user's own file), with
    this command's options over it."""
    import tomllib

    from ..config import find_config
    from ..layers import Settings
    path = Path(a.config) if a.config else find_config()
    if a.config and not path.exists():
        raise ValueError(f"--config {a.config}: no such file")
    section = tomllib.loads(path.read_text()).get("migration") if path else None
    s = Settings.from_toml(section, str(path)) if section is not None else Settings()
    for m in a.map:
        db, sep, target = m.partition("=")
        if not sep or not db.strip() or not target.strip():
            raise ValueError(f"--map takes DATABASE=LAYER or DATABASE=LAYER/SCHEMA, not {m!r}")
        s.map[db.strip().lower()] = target.strip().lower()
        s.from_options.add(db.strip().lower())
    s.transform = a.transform or s.transform
    s.adapter = a.dbt_adapter or s.adapter
    s.gold = a.gold or s.gold
    s.check("options")
    return s


def cmd_migrate_layers(a) -> Reply:
    """How the estate's databases map onto a medallion in Fabric: roles, target layers and items, and checks."""
    from .. import layers
    settings = settings_from(a)
    packages, source = read_estate(a)
    procedures = None
    if a.sql:
        procedures = {}
        for d in a.sql:
            if not Path(d).is_dir():
                raise ValueError(f"--sql {d}: not a folder (give the database project's folder, with a folder per "
                                 f"database or USE statements in the files)")
            procedures |= layers.read_procedures(Path(d))
    doc = layers.layer_map(packages, settings, with_tables=a.tables, procedures=procedures)
    if a.format == "mermaid":
        return Reply(None, text=doc["mermaid"])
    if a.format == "toml":
        return Reply(None, text=layers.toml({**doc, "source": source}, settings))
    known = {d["database"] for d in doc["databases"]}
    given = sorted({m.partition("=")[0].strip().lower() for m in a.map} - known)
    if given:
        raise ValueError(f"--map names databases the packages do not use: {', '.join(given)}; they use "
                         f"{', '.join(sorted(known))}")
    notes, nxt = [], []
    stale = sorted((set(settings.roles) | set(settings.exclude) | set(settings.map)) - known)
    if stale:
        notes.append(f"{settings.source} names databases the packages read here do not use: {', '.join(stale)}")
    if any(d.get("unsure") for d in doc["databases"]):
        notes.append("an archive is told from a source system by its name only: check on the server that it is "
                     "read-only")
    if not a.sql and any("--sql" in t for f in doc["findings"] if f["kind"] == "not_followed" for t in f["tasks"]):
        notes.append("packages run stored procedures: give --sql with the database project (a folder per database, "
                     "or scripts with USE) so their loads are followed")
    if not (a.env or a.server) and any(f["kind"] in ("unknown_database", "not_followed") for f in doc["findings"]):
        notes.append("some databases are values the catalog sets: read the deployed projects with --env for them")
    if settings.source == "defaults":
        from ..config import user_config
        notes.append(f"no [migration] section found (looked for ssisbliss.toml in {Path.cwd()} and its parents, then "
                     f"{user_config()}; --config gives one): defaults are used, dbt Core with dbt-fabric. --format toml "
                     f"writes a section to review and keep, outside the SSIS repository (docs/fabric-adapt.md)")
    import shlex
    collide = [f for f in doc["findings"] if f["kind"] == "name_collision" and "--map" in f["suggestion"]]
    if collide:
        nxt.append("ssisbliss " + shlex.join([*a.invocation.argv, *(x for f in collide
                                                                    for x in ("--map", f["suggestion"].split("--map ")[1]))]))
    if not a.tables:
        nxt.append("ssisbliss " + shlex.join([*a.invocation.argv, "--tables"]))
    if settings.source == "defaults":
        nxt.append("ssisbliss " + shlex.join([*a.invocation.argv, "--format", "toml"]))
    return reply({"summary": doc.pop("summary"), "source": source, **doc,
                  **({"note": "; ".join(notes)} if notes else {}), **({"next": nxt} if nxt else {})})


def cmd_migrate_dbt(a) -> Reply:
    """A dbt project from the estate: what migrate-layers maps, with the loads translated."""
    import shlex

    from .. import dbtgen, layers
    settings = settings_from(a)
    if settings.transform != "dbt":
        raise ValueError(f"{settings.source} sets transform = {settings.transform!r}: migrate-dbt writes a dbt project")
    if settings.adapter != "fabric":
        raise ValueError(f"migrate-dbt writes T-SQL for dbt-fabric; {settings.source} sets the adapter "
                         f"{settings.adapter!r} (Spark SQL for Lakehouses is not written yet)")
    out = Path(a.out)
    if out.exists() and not out.is_dir():
        raise ValueError(f"--out {a.out}: a file, not a folder")
    if out.is_dir() and any(out.iterdir()) and not a.force:
        raise ValueError(f"--out {a.out} holds files: give an empty folder, or --force to write over them")
    packages, source = read_estate(a)
    procedures, ddl, functions = {}, {}, {}
    for d in a.sql:
        if not Path(d).is_dir():
            raise ValueError(f"--sql {d}: not a folder (give the database project's folder)")
        procedures |= layers.read_procedures(Path(d))
        ddl |= dbtgen.read_tables(Path(d))
        functions |= dbtgen.read_functions(Path(d))
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", a.name):
        raise ValueError(f"--name {a.name!r}: a dbt project name is lower case letters, digits and _")
    result = dbtgen.scaffold(packages, settings, procedures, ddl, a.name, functions)
    for rel, text in result["files"].items():
        path = out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    models = result["models"]
    count = Counter(m.status for m in models)
    notes = []
    if not a.sql:
        notes.append("no --sql: procedures are not followed and columns are not typed; give the database project")
    nxt = [f"(cd {shlex.quote(str(out))} && dbt build)"]
    nxt.append("ssisbliss migrate-verify --answer ANSWER.json " + " ".join(
        f"{flag} {shlex.quote(v)}" for flag, vs in (("--dir", a.dir), ("--sql", a.sql), ("--map", a.map)) for v in vs)
        + " --target SERVER")
    return reply({
        "summary": f"{len(models)} models and snapshots written to {out}: {count['translated']} translated, "
                   f"{count['review']} to review, {count['draft']} drafts",
        "source": source, "out": str(out),
        "models": [{"model": m.path, "table": m.table, "status": m.status, "loads": m.loads,
                    **({"todo": m.todo} if m.todo else {}), **({"warehouse": m.warehouse} if m.warehouse else {}),
                    **({"notes": m.notes} if m.notes else {})} for m in models],
        "files": sorted(set(result["files"]) - {m.path for m in models}),
        **({"note": "; ".join(notes)} if notes else {}), "next": nxt})


def _estate_map(a) -> tuple[dict, dict[str, set[str]]]:
    """The estate's table mapping (migrate-layers --tables) and its surrogate keys, from --dir and --sql."""
    from .. import layers, verify
    settings = settings_from(a)
    packages, _ = read_estate(a)
    dirs = [Path(d) for d in a.sql]
    for d in dirs:
        if not d.is_dir():
            raise ValueError(f"--sql {d}: not a folder")
    procedures = {k: v for d in dirs for k, v in layers.read_procedures(d).items()} if dirs else None
    doc = layers.layer_map(packages, settings, with_tables=True, procedures=procedures)
    return doc, verify.identity_columns(*dirs)


def cmd_migrate_verify(a) -> Reply:
    """The Fabric items' tables against an answer key of what the old loads wrote, row by row."""
    import json

    from ...sql import connection_string
    from .. import verify
    key_file = Path(a.answer)
    if not key_file.exists():
        raise ValueError(f"--answer {a.answer}: no such file (lab/lab.py mock writes one from a run on real SSIS)")
    answer = json.loads(key_file.read_text(encoding="utf-8"))
    if "tables" not in answer:
        raise ValueError(f"--answer {a.answer}: not an answer key (it has no \"tables\")")
    doc, identities = _estate_map(a)
    mapping = {t["source"]: {"target": t["target"], "layer": t["layer"]} for t in doc["tables"]}
    wanted = {m["target"] for m in mapping.values() if m["target"]}
    items = sorted({t.split(".")[0] for t in wanted})

    import pyodbc
    try:
        conn = pyodbc.connect(connection_string(a.target, a.target_user, a.trust_server_certificate,
                                                database="master", app="ssisbliss-verify"), autocommit=True)
    except pyodbc.Error as e:
        raise ValueError(f"--target {a.target}: cannot connect ({e.args[-1] if e.args else e})") from e
    cur = conn.cursor()
    present = {r[0] for r in cur.execute("SELECT name FROM sys.databases").fetchall()}
    columns, defaults, found = [], [], {}
    for item in items:
        if item not in present:
            continue
        rows = cur.execute(f"SELECT c.TABLE_SCHEMA, c.TABLE_NAME, c.COLUMN_NAME, c.DATA_TYPE, c.DATETIME_PRECISION, "
                           f"c.COLLATION_NAME FROM [{item}].INFORMATION_SCHEMA.COLUMNS c "
                           f"JOIN [{item}].INFORMATION_SCHEMA.TABLES t ON t.TABLE_SCHEMA = c.TABLE_SCHEMA "
                           f"AND t.TABLE_NAME = c.TABLE_NAME AND t.TABLE_TYPE = 'BASE TABLE' "
                           f"ORDER BY c.TABLE_SCHEMA, c.TABLE_NAME, c.ORDINAL_POSITION").fetchall()
        for schema, table, col, typ, prec, coll in rows:
            columns.append({"item": item, "table": f"{schema}.{table}", "column": col, "type": typ,
                            "precision": prec, "collation": coll})
            found.setdefault(f"{item}.{schema}.{table}".lower(), (schema, table, []))[2].append(col)
        defaults += [{"item": item, "table": f"{s}.{t}", "column": c} for s, t, c in cur.execute(
            f"SELECT s.name, o.name, c.name FROM [{item}].sys.default_constraints d "
            f"JOIN [{item}].sys.columns c ON c.object_id = d.parent_object_id AND c.column_id = d.parent_column_id "
            f"JOIN [{item}].sys.objects o ON o.object_id = d.parent_object_id "
            f"JOIN [{item}].sys.schemas s ON s.schema_id = o.schema_id").fetchall()]
    targets: dict[str, dict | None] = {}
    for t in wanted:
        hit = found.get(t.lower())
        if hit is None:
            targets[t] = None
            continue
        schema, table, cols = hit
        item = t.split(".")[0]
        data = cur.execute(f"SELECT {', '.join(f'[{c}]' for c in cols)} FROM [{item}].[{schema}].[{table}]").fetchall()
        targets[t] = {"columns": cols, "rows": [list(r) for r in data]}
    result = verify.compare(answer["tables"], mapping, targets, identities)
    findings = verify.fabric_findings([c for c in columns if f"{c['item']}.{c['table']}".lower() in wanted],
                                      [d for d in defaults if f"{d['item']}.{d['table']}".lower() in wanted])
    counts = Counter(r["status"] for r in result["tables"])
    compared = sum(counts[s] for s in ("same", "same_at_microseconds", "differs"))
    summary = (f"{counts['same'] + counts['same_at_microseconds']} of {compared} tables the old loads wrote hold the "
               f"same rows in Fabric ({counts['same_at_microseconds']} only to the microsecond), {counts['differs']} "
               f"differ, {counts['missing']} missing; {counts['replaced']} control tables replaced, "
               f"{counts['not_migrated']} not migrated; {len(findings)} findings on Fabric types")
    nxt = []
    if counts["differs"]:
        first = next(r for r in result["tables"] if r["status"] == "differs")
        nxt.append(f"look at {first['target']} against {first['source']}: columns {', '.join(first.get('columns_differ', []) or first.get('missing_columns', []))}")
    return reply({"summary": summary, "verdict": "same" if not counts["differs"] and not counts["missing"] else "differs",
                  "answer": {"file": str(key_file), "run_at": answer.get("run_at"), "server": answer.get("server")},
                  "target": a.target, "surrogates": result["surrogates"], "tables": result["tables"],
                  "findings": findings, **({"next": nxt} if nxt else {})})


def _volatile_option(values: list[str]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for v in values:
        table, sep, cols = v.partition("=")
        names = [c.strip() for c in cols.split(",") if c.strip()]
        if not sep or table.count(".") != 2 or not names:
            raise ValueError(f"--volatile takes DATABASE.SCHEMA.TABLE=COLUMN[,COLUMN], not {v!r}")
        for c in names:
            out.setdefault(table.strip().lower(), {})[c] = "--volatile"
    return out


def _latest_executions(cur, projects: set[str]) -> list[dict]:
    """The latest execution of each of the estate's packages in SSISDB, as lab/mock-answer.json has them."""
    if cur.execute("SELECT DB_ID(N'SSISDB')").fetchone()[0] is None:
        return []
    rows = cur.execute(
        "SELECT e.execution_id, e.folder_name, e.project_name, e.package_name, e.status, "
        "DATEDIFF(millisecond, e.start_time, e.end_time) FROM SSISDB.catalog.executions e "
        "WHERE e.execution_id IN (SELECT MAX(execution_id) FROM SSISDB.catalog.executions "
        "GROUP BY folder_name, project_name, package_name) ORDER BY e.execution_id").fetchall()
    out = []
    for eid, _folder, project, package, status, ms in rows:
        if project.lower() not in projects:
            continue
        errors = [r[0][:400] for r in cur.execute(
            "SELECT TOP 5 message FROM SSISDB.catalog.event_messages WHERE operation_id = ? AND message_type = 120 "
            "ORDER BY event_message_id", eid).fetchall()]
        out.append({"project": project, "package": package.removesuffix(".dtsx"), "execution_id": eid,
                    "status": {7: "succeeded", 4: "failed", 6: "ended unexpectedly", 3: "canceled",
                               2: "running"}.get(status, str(status)),
                    "errors": errors, "seconds": round(ms / 1000, 1) if ms is not None else None})
    return out


def cmd_migrate_answer(a) -> Reply:
    """An answer key from a test run of the old estate: every table the packages write, read back, with the columns
    that change from run to run named and left out."""
    import shlex
    from datetime import datetime

    from ...sql import connection_string
    from .. import answer, dbtgen, layers
    out = Path(a.out)
    if out.exists() and not a.force:
        raise ValueError(f"--out {a.out} exists: give a new file, or --force to write over it")
    if out.exists() and out.is_dir():
        raise ValueError(f"--out {a.out}: a folder, not a file")
    extra = _volatile_option(a.volatile)
    settings = settings_from(a)
    packages, source = read_estate(a)
    dirs = [Path(d) for d in a.sql]
    for d in dirs:
        if not d.is_dir():
            raise ValueError(f"--sql {d}: not a folder (give the database project's folder)")
    procedures = {k: v for d in dirs for k, v in layers.read_procedures(d).items()}
    doc = layers.layer_map(packages, settings, with_tables=True, procedures=procedures or None)
    loads = dbtgen.collect_loads(packages, procedures)
    volatile, dated = answer.volatile_columns(loads)
    if a.data_server:
        server, user, trust = a.data_server, a.data_user, a.trust_server_certificate
    elif a.env or a.server:
        env = _env(a)
        if env.server.startswith("fake://"):
            raise ValueError("--server fake://...: give --data-server with the SQL Server the packages wrote to")
        server, user, trust = env.server, a.sql_user or env.sql_user, a.trust_server_certificate or \
            env.trust_server_certificate
    else:
        raise ValueError("give --data-server: the SQL Server the packages ran against (or --env/--server, when the "
                         "packages are read from its catalog)")

    import pyodbc
    try:
        conn = pyodbc.connect(connection_string(server, user, trust, database="master", app="ssisbliss-answer"),
                              autocommit=True)
    except pyodbc.Error as e:
        raise ValueError(f"--data-server {server}: cannot connect ({e.args[-1] if e.args else e})") from e
    cur = conn.cursor()
    present = {r[0].lower(): r[0] for r in cur.execute("SELECT name FROM sys.databases").fetchall()}
    roles = {d["database"]: d["role"] for d in doc["databases"]}
    mapped = {t["source"] for t in doc["tables"]}
    tables: dict[str, dict] = {}
    on_server: dict[str, tuple[str, str, str]] = {}
    for db in sorted({u.split(".")[0] for u in roles}):
        real = present.get(db)
        if real is None:
            continue
        for schema, name in cur.execute(f"SELECT s.name, t.name FROM [{real}].sys.tables t JOIN [{real}].sys.schemas s "
                                        f"ON s.schema_id = t.schema_id WHERE t.is_ms_shipped = 0 "
                                        f"ORDER BY s.name, t.name").fetchall():
            on_server[f"{db}.{schema}.{name}".lower()] = (real, schema, name)
        for schema, name, col, definition in cur.execute(
                f"SELECT s.name, o.name, c.name, d.definition FROM [{real}].sys.default_constraints d "
                f"JOIN [{real}].sys.columns c ON c.object_id = d.parent_object_id AND c.column_id = d.parent_column_id "
                f"JOIN [{real}].sys.objects o ON o.object_id = d.parent_object_id "
                f"JOIN [{real}].sys.schemas s ON s.schema_id = o.schema_id").fetchall():
            for t, cols in answer.volatile_defaults({f"{db}.{schema}.{name}": f"{col} x DEFAULT {definition}"}).items():
                for c, why in cols.items():
                    volatile.setdefault(t, {}).setdefault(c, why)
    for t, cols in extra.items():
        for c, why in cols.items():
            volatile.setdefault(t, {})[c] = why
    for key, (real, schema, name) in on_server.items():
        label = f"{real}.{schema}.{name}"
        if roles.get(layers.unit_of(key, roles)) in ("source", "archive"):
            tables[label] = {"count": cur.execute(f"SELECT COUNT_BIG(*) FROM [{real}].[{schema}].[{name}]").fetchone()[0]}
        else:
            tables[label] = answer.contents(cur, real, schema, name, list(volatile.get(key, {})))
    executions = _latest_executions(cur, {p.split("/")[0].lower() for p in packages}) if a.env or a.server else []
    version, collation = cur.execute("SELECT CAST(SERVERPROPERTY('ProductVersion') AS nvarchar(50)), "
                                     "CAST(SERVERPROPERTY('Collation') AS nvarchar(100))").fetchone()
    key = {"server": {"version": version, "collation": collation},
           "run_at": datetime.now().isoformat(timespec="seconds"), "executions": executions, "tables": tables}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(answer.dump(key), encoding="utf-8")

    missing = sorted(t for t in mapped if t not in on_server)
    unmapped = sorted(t for t in on_server if t not in mapped
                      and roles.get(layers.unit_of(t, roles)) not in ("source", "archive"))
    unknown = sorted(t for t in extra if t not in on_server)
    hashed = sorted(t for t, v in tables.items() if "sha256" in v)
    failed = [f"{e['project']}/{e['package']}" for e in executions if e["status"] != "succeeded"]
    kept = sum(1 for v in tables.values() if "columns" in v)
    notes = []
    if failed:
        notes.append(f"the latest run of {', '.join(failed)} did not succeed: the key holds what a failed run left")
    if dated:
        notes.append("some tables' rows depend on the day the packages ran (see dated): compare a migration run on "
                     "the same day, or with the clock pinned")
    if not dirs:
        notes.append("no --sql: procedures are not followed, so columns they set from the clock are not found")
    if unknown:
        notes.append(f"--volatile names tables not on the server: {', '.join(unknown)}")
    if not executions and not (a.env or a.server):
        notes.append("packages read from files: the key has no executions (read them from the catalog with --server "
                     "and --folder to keep each package's latest run)")
    nxt = ["ssisbliss migrate-verify --answer " + shlex.quote(str(out)) + (" --dir DIR" if not a.dir else "") + " "
           + " ".join(f"{flag} {shlex.quote(v)}" for flag, vs in (("--dir", a.dir), ("--sql", a.sql), ("--map", a.map))
                      for v in vs) + " --target SERVER"]
    if volatile:
        nxt.insert(0, "check the volatile columns; add any the estate sets another way with --volatile "
                      "DATABASE.SCHEMA.TABLE=COLUMN and run again with --force")
    return reply({
        "summary": f"answer key written to {out}: {kept} tables with their rows ({len(hashed)} as a hash), "
                   f"{len(tables) - kept} source and archive tables counted; "
                   f"{sum(len(v) for t, v in volatile.items() if t in on_server)} volatile columns left out"
                   + (f"; {len(missing)} tables the packages write are not on the server" if missing else ""),
        "source": source, "server": server, "out": str(out),
        "volatile": [{"table": on_server[t][0] + "." + on_server[t][1] + "." + on_server[t][2], "column": c, "why": w}
                     for t, cols in sorted(volatile.items()) if t in on_server for c, w in cols.items()],
        **({"dated": [{"table": ".".join(on_server.get(t, (t,))), "why": w} for t, w in sorted(dated.items())]}
           if dated else {}),
        "hashed": hashed, "missing": missing, "not_mapped": unmapped,
        "executions": len(executions), **({"note": "; ".join(notes)} if notes else {}), "next": nxt})


def _check_files(path: Path) -> tuple[list[tuple[Path, list[str], bool]], str]:
    """(file, texts to check, persisted) for a dbt project (its compiled SQL when dbt compiled it, else its models
    with jinja taken out), a folder of .sql files or one file; and what was read."""
    from .. import warehouse
    if path.is_file():
        return [(path, [path.read_text(encoding="utf-8-sig", errors="replace")], False)], f"{path} (T-SQL)"
    if (path / "dbt_project.yml").is_file():
        compiled = sorted(f for f in (path / "target" / "compiled").rglob("*.sql")
                          if f.is_file() and not any(p.endswith(".yml") for p in f.parts)) \
            if (path / "target").is_dir() else []
        if compiled:
            return [(f, [f.read_text(encoding="utf-8")], True) for f in compiled], \
                f"{path}: the SQL dbt compiled (target/compiled)"
        files = sorted(f for d in ("models", "snapshots") for f in (path / d).rglob("*.sql"))
        return [(f, warehouse.strip_jinja(f.read_text(encoding="utf-8")), True) for f in files], \
            f"{path}: models and snapshots, jinja taken out (dbt compile gives the SQL dbt sends)"
    files = sorted(f for f in path.rglob("*.sql")
                   if f.is_file() and not any(p.startswith(".") for p in f.relative_to(path).parts))
    return [(f, [f.read_text(encoding="utf-8-sig", errors="replace")], False) for f in files], f"{path} (T-SQL files)"


def cmd_migrate_check(a) -> Reply:
    """What a Fabric Warehouse would not run: in a dbt project's models, or in the old estate's SQL."""
    from .. import warehouse
    order = {"unsupported": 0, "preview": 1, "review": 2}
    read, items = [], []
    if not a.path and not a.dir:
        raise ValueError("give a dbt project, a folder or file of .sql, or --dir with the SSIS projects")
    for given in a.path:
        path = Path(given)
        if not path.exists():
            raise ValueError(f"{given}: no such file or folder")
        files, what = _check_files(path)
        read.append(what)
        for f, texts, persisted in files:
            rel = f.relative_to(path) if path.is_dir() else f.name
            items.append((f"{given.rstrip('/')}/{rel}" if path.is_dir() else str(f), texts, persisted))
    if a.dir:
        packages, source = read_estate(a)
        read.append(f"{source}: the SQL of Execute SQL tasks and data flow sources")
        for key in sorted(packages):
            for t in packages[key].walk():
                if t.disabled:
                    continue
                if t.kind == "sql" and t.sql:
                    items.append((f"{key}: {t.name}", [t.sql], False))
                for c in t.components or []:
                    command = (c.prop("SqlCommand") or "").strip()
                    if command:
                        items.append((f"{key}: {t.name}: {c.name}", [command], False))
    per_file, rules = [], {}
    for label, texts, persisted in items:
        found = warehouse._unique([x for t in texts for x in warehouse.check(t, persisted=persisted)])
        if a.status:
            found = [x for x in found if x["status"] in a.status]
        if not found:
            continue
        per_file.append({"file": label, "findings": [{k: x[k] for k in ("status", "rule", "what")} for x in found]})
        for x in found:
                r = rules.setdefault((x["status"], x["rule"]), {"status": x["status"], "rule": x["rule"], "count": 0,
                                                                "instead": x["instead"], "source": x["source"]})
                r["count"] += 1
    listed = sorted(rules.values(), key=lambda r: (order[r["status"]], -r["count"], r["rule"]))
    count = Counter()
    for r in listed:
        count[r["status"]] += r["count"]
    nxt = []
    if rules.get(("unsupported", "type")) and not any((p / "dbt_project.yml").is_file() for p in map(Path, a.path)):
        nxt.append("the old tables' types: migrate-dbt gives each model's columns the type a Warehouse stores")
    if count["unsupported"]:
        first = next(f for f in per_file if any(x["status"] == "unsupported" for x in f["findings"]))
        nxt.append(f"rewrite what a Warehouse does not run, starting with {first['file']}; each rule's `instead` "
                   f"says how")
    return reply({
        "summary": f"{count['unsupported']} findings a Warehouse does not run, {count['preview']} in preview, "
                   f"{count['review']} to review, in {len(per_file)} of {len(items)} files and tasks",
        "read": read, "checked": f"the Microsoft Learn pages each rule names, as they were on {warehouse.CHECKED}: "
                                 f"read them again before you trust an old result",
        "rules": listed, "files": per_file, **({"next": nxt} if nxt else {})})
