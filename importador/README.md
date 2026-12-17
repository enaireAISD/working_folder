# AIXM to AGFS Importer

`migrate_donlon_to_gpkg.py` converts AIXM 5.x XML features into an
Aeronautical Geospatial Feature Service (AGFS) GeoPackage and generates a
self-contained HTML migration dashboard.

The script uses the pure AIXM parser and geometry code from the
`qgis-aixm-loader-main/aixm_loader/core` package, including the code used by
the QGIS AIXM Loader plugin. This provides shared parsing, timeslice,
cross-file xlink, GML geometry, and AIXM geometry-resolution behavior.

## What the script produces

With the default settings, it reads `Donlon.xml` and creates:

- `AGFS.gpkg`: schema-derived AGFS tables and spatial data
- `AGFS.report.html`: forward mappings, reverse audit, relationships,
  feature details, and geometry information

The importer also creates `schema_manifest` in the GeoPackage. This table
records which AGFS JSON schema files produced each collection.

## Requirements

- Python
- Shapely
- The AIXM Loader plugin source in one of these locations:
  - `importador/qgis-aixm-loader-main/aixm_loader/core`
  - `qgis-aixm-loader-main/aixm_loader/core`

The colocated `importador/qgis-aixm-loader-main` directory is preferred.

## Basic usage

Run the script from this `importador` directory:

```powershell
cd importador
python migrate_donlon_to_gpkg.py
```

The default options are:

| Option | Default |
|---|---|
| AIXM XML | `Donlon.xml` |
| AGFS schemas | `AGFS_schemas_workinprogress` |
| AGFS version | `0.3` |
| GeoPackage | `AGFS.gpkg` |
| HTML report | `AGFS.report.html` |

## Command-line options

```powershell
python migrate_donlon_to_gpkg.py `
  --xml Donlon.xml `
  --reference-xml Donlon_extended.xml `
  --schemas AGFS_schemas_workinprogress `
  --agfs-version 0.3 `
  --gpkg AGFS.gpkg `
  --report AGFS.report.html
```

- `--xml`: Primary AIXM message file. Features imported into AGFS come from
  this file.
- `--reference-xml`: Additional AIXM file used only to resolve references and
  geometries. It may be repeated. Reference files do not become the primary
  feature set.
- `--schemas`: Directory containing the AGFS JSON schema files.
- `--agfs-version`: Label written to the report and migration metadata.
- `--gpkg`: Destination GeoPackage.
- `--report`: Destination HTML report. By default, it is named after the
  GeoPackage with a `.report.html` suffix.

Example with multiple reference files:

```powershell
python migrate_donlon_to_gpkg.py `
  --xml Donlon.xml `
  --reference-xml Donlon_extended.xml `
  --reference-xml another-borders.xml
```

## Supported input layout

The primary input may use AIXM namespace prefixes and message wrappers detected
from the XML. Reference XML files supply resolution context for UUID/xlink
relationships and cross-file geometry.

The default AIXM inputs are:

- `Donlon.xml`
- `Donlon_extended.xml`

The older `AGFS_schemas_0.2` directory is for AGFS 0.2 work. The default
`AGFS_schemas_workinprogress` directory defines the AGFS 0.3 schema set.

## Import process

The script performs the following operations:

1. Detects the AIXM and message namespaces.
2. Creates the GeoPackage structure from the AGFS JSON schemas.
3. Loads the primary and reference AIXM datasets.
4. Uses the QGIS plugin core code to resolve timeslices, geometries, and
   cross-feature references.
5. Builds indexes for units, organisations, services, runways, airspaces,
   marking context, and related objects.
6. Routes AIXM feature types to AGFS tables and applies feature-specific
   normalization.
7. Suspends spatial triggers while rows are loaded, restores them, and runs a
   reverse audit.
8. Writes an embedded-data HTML migration dashboard.

## Inspecting the result

After running the importer, check:

- The command output for processed feature counts, written records, skipped
  features, and elapsed time.
- The `schema_manifest` table in `AGFS.gpkg`.
- The GeoPackage in QGIS or another SQLite/OGR-compatible tool.
- `AGFS.report.html`, especially forward/reverse mappings, relationship links,
  unmapped fields, and reverse-audit results.

## Relationship reporting

The migration report preserves relationship outcomes, including unresolved or
incomplete links. A relationship that cannot be resolved is reported rather
than silently discarded.
