# AGFS Working Folder

This folder contains prototype services, import tooling, configuration, and
test data for the **Aeronautical Geospatial Feature Service (AGFS)**. The
subfolders provide alternative ways to publish or inspect the same
aeronautical geospatial data.

## Subfolders

### `importador/`

Contains the AIXM-to-AGFS import workflow. The
[`migrate_donlon_to_gpkg.py`](importador/migrate_donlon_to_gpkg.py) script
converts AIXM 5.x XML into an AGFS GeoPackage and generates migration reports.
It also includes the QGIS AIXM Loader source, AGFS schema versions, sample
AIXM XML files, QGIS projects, and generated GeoPackages.

See the [`importador` README](importador/README.md) for requirements, command
line options, and the migration process.

### `ldproxy/`

Contains the Docker Compose setup for an
[ldproxy](https://github.com/interactive-instruments/ldproxy-2) OGC API
prototype. Its `ldproxy_data/` directory stores the service configuration and
the data mounted into the container. The compose file also starts the ldproxy
web configuration editor.

### `pygeoapi/`

Contains the Docker Compose setup for a
[pygeoapi](https://pygeoapi.io/) prototype. The `data/` directory is mounted
into the container and holds the pygeoapi configuration and GeoPackage used
by the service.

### `qgis-server/`

Contains the Docker Compose setup for a
[QGIS Server](https://qgis.org/project/overview/) prototype. The `data/`
directory contains the QGIS project and datasets exposed by the server.

## Further information

For the AGFS concept, specifications, project background, and related decisions,
see the
[Aeronautical Geospatial Feature Service documentation](https://swim-eurocontrol.atlassian.net/wiki/spaces/ASW/pages/327548976/Aeronautical+Geospatial+Feature+Service).
