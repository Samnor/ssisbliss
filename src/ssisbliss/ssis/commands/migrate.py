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
    procedures, ddl = {}, {}
    for d in a.sql:
        if not Path(d).is_dir():
            raise ValueError(f"--sql {d}: not a folder (give the database project's folder)")
        procedures |= layers.read_procedures(Path(d))
        ddl |= dbtgen.read_tables(Path(d))
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", a.name):
        raise ValueError(f"--name {a.name!r}: a dbt project name is lower case letters, digits and _")
    result = dbtgen.scaffold(packages, settings, procedures, ddl, a.name)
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
