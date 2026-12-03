"""Migration to Microsoft Fabric: how the estate's databases map onto a medallion architecture."""
from __future__ import annotations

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
    for folder, label in zip(folders, labels):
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
