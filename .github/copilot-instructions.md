# Repository overview

The primary implementation is `importador/migrate_donlon_to_gpkg.py`. It
converts AIXM 5.x XML data into an AGFS GeoPackage and produces a self-contained
HTML migration dashboard.

Supporting data and schema directories live alongside it:

- `importador/AGFS_schemas_workinprogress/` is the default AGFS schema set.
- `importador/AGFS_schemas_0.2/` contains the older 0.2 schema set.
- `importador/Donlon.xml` and `importador/Donlon_extended.xml` are the default
  and reference AIXM inputs.
- `importador/AGFS.gpkg` and `importador/AGFS.report.html` are generated
  outputs.

The repository also contains the `qgis-aixm-loader-main/` plugin, Docker
publishers, and WIP data. Treat those as reference or integration components;
they are not the primary importer unless the task explicitly targets them.

# AGFS importer

## Run commands

Run the importer from `importador/`:

```powershell
python migrate_donlon_to_gpkg.py
```

The defaults are `Donlon.xml`, `AGFS_schemas_workinprogress/`,
`AGFS.gpkg`, AGFS version `0.3`, and a report at
`AGFS.report.html`.

Override inputs and outputs explicitly:

```powershell
python migrate_donlon_to_gpkg.py `
  --xml Donlon.xml `
  --reference-xml Donlon_extended.xml `
  --schemas AGFS_schemas_workinprogress `
  --agfs-version 0.3 `
  --gpkg AGFS.gpkg `
  --report AGFS.report.html
```

Repeat `--reference-xml` for each additional file that should resolve xlinks
without becoming the primary feature set. Example:

```powershell
python migrate_donlon_to_gpkg.py --reference-xml Donlon_extended.xml --reference-xml another-borders.xml
```

There is no test, lint, or package-manifest command in `importador/`. Validate
changes by running the importer on the Donlon data, then inspect:

- the printed import counts and elapsed time;
- the GeoPackage with QGIS or SQLite/OGR tooling;
- the generated HTML report, especially relationship links and reverse audit;
- `schema_manifest` in the generated GeoPackage.

The script requires Python, Shapely, and access to the sibling
`qgis-aixm-loader-main/aixm_loader/core` modules. It uses SQLite/GeoPackage
APIs directly and must be run in an environment that can create spatial
tables and spatial triggers.

## Architecture

`migrate_donlon_to_gpkg.py` is the complete pipeline:

1. Read and detect AIXM namespaces and message wrapper structure.
2. Derive AGFS collections and columns from JSON schemas.
3. Create/recreate the output GeoPackage and `schema_manifest`.
4. Build cross-feature indexes for units, organisations, services, runway
   references, airspaces, marking context, and other relationships.
5. Use `AixmGeometryIndex` plus the shared `AixmDataset` to resolve AIXM
   geometries and xlinks.
6. Map AIXM features into AGFS tables, normalize values, and write rows.
7. Suspend spatial triggers during the bulk load, restore them, and run a
   reverse audit from GeoPackage rows back to AGFS/AIXM mappings.
8. Render a self-contained HTML dashboard with forward/reverse mappings,
   relationship status, feature detail, and audit results.

The schema-driven layer creation is the source of AGFS table structure:
`collect_schema_collections()` discovers GeoJSON Feature definitions,
`flatten_schema_properties()` derives column names, and
`create_geopackage_from_schemas()` creates tables and the schema manifest.
Preserve the `schema_manifest` because it records which schema files produced
each collection.

The shared parser is `qgis-aixm-loader-main/aixm_loader/core/`. In particular,
`AixmDataset` and `AixmGeometryIndex` resolve cross-file UUID/xlink and
geometry information. Do not duplicate parser behavior in the importer.

## Key conventions

- Use `target_table()` and `import_feature()` as the routing and row-writing
  entry points. Feature-specific routing is intentionally centralized rather
  than implemented as one generic XML-to-schema copy.
- Special feature normalization belongs in the existing `normalize_*`
  functions. Examples include timesheets, runway direction data, approach
  lighting, obstacle parts, airspaces, and activation values.
- Cross-feature relationships are resolved first and recorded in
  `MigrationReport`/`record_relationship()`. When a link cannot be resolved,
  preserve the relationship failure or warning in the report instead of
  silently dropping it.
- AGFS schema property names are flattened into columns. Nested schema objects
  use underscore-separated names such as `parent_child_grandchild`; do not
  invent an alternate naming scheme.
- Geometry code uses Shapely for final shape operations and `make_valid()`
  where repair is required. Preserve geometry column types and only use
  `polygon_only()`, `line_only()`, or `point_only()` where the target schema
  requires a specific type.
- Temporarily suspended spatial triggers are restored in `main()`, and bulk
  writes must remain inside the SQLite connection established there.
- Every imported feature should contribute forward mapping data and, when
  available, geometry/audit detail to `MigrationReport`. Keep
  `DEFINED_AGFS_MAPPINGS` aligned with the AIXM paths that AGFS columns
  intentionally map.
- Namespace handling is dynamic. `detect_aixm_namespaces()` identifies the
  AIXM/message namespaces from the input XML; AGFS mapping code should use
  `local_name()` and namespace-aware element selection rather than hard-coded
  namespace prefixes.
- Reference XML files supply resolution context only. Primary members come
  only from `--xml`/the default `Donlon.xml`.
- The HTML report is generated from embedded JSON; keep report generation
  self-contained and avoid adding external assets.
- The current default AGFS version is `0.3`, with
  `AGFS_schemas_workinprogress/` as the default schema folder. Older
  `AGFS_schemas_0.2/` work should be isolated from 0.3 changes.

# Reference components

`qgis-aixm-loader-main/` is an installable QGIS plugin. Its pure AIXM
parser/geometry code is reused by the importer; QGIS UI, Qt, task, style, and
project code is separate under `aixm_loader/qgis_io/`. Plugin test commands,
when this plugin is explicitly in scope, are documented in
`qgis-aixm-loader-main/README.md`.

`ldproxy/`, `pygeoapi/`, and `qgis-server/` publish generated GeoPackages.
Their `docker-compose.yml` files use the external Docker network
`root_default`; start them from their own directories with `docker compose
up -d` when deployment work is requested.
