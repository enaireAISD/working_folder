"""Import matching AIXM 5.1.1 features from Donlon.xml into an existing GeoPackage."""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from shapely.geometry import LineString, Point, Polygon
from shapely import wkb


ROOT = Path(__file__).parent
DEFAULT_XML = ROOT / "Donlon.xml"
DEFAULT_TEMPLATE_GPKG = ROOT / "features_1_0.gpkg"
DEFAULT_OUTPUT_GPKG = ROOT / "donlon.gpkg"
AIXM = "http://www.aixm.aero/schema/5.1.1"
GML = "http://www.opengis.net/gml/3.2"
MESSAGE = f"{AIXM}/message"
X_LINK = "http://www.w3.org/1999/xlink"

FEATURE_TABLES = {
    "OrganisationAuthority": "Organisation",
    "Unit": "ATSUnit",
    "VerticalStructure": "Obstacle",
}

STANDARD_AIRSPACE_TYPES = {
        
    "FIR", "A", "ADV", "AIR_TRAFFIC_CONTROLLED_AIRSPACE",
    "APPROACH_CONTROL_AIRSPACE", "AREA", "AREA_OF_INTEREST",
    "AREA_OF_PROTECTION", "AREA_OF_RESPONSIBILITY", "ASR", "ATZ",
    "ATZ_P", "AUA", "AUAG", "AWY", "CBA", "CDA", "CENTER_AIRSPACE",
    "CLASS", "CLUS", "CRSA", "CS", "CTA", "CTA_P", "CTR", "CTR_P",
    "ENROUTE", "ERSA", "ES", "FIR_P", "HTZ", "IFPZ", "LTO", "MTR",
    "NAS", "NAS_P", "NO_FIR", "OCA", "OCA_P", "OTA", "PART", "PCA",
    "POLITICAL", "PROTECTED", "RAS", "RCA", "SECTOR", "SECTOR_C", "TMA",
    "TMA_P", "TOWER_AIRSPACE", "UADV", "UIR", "UIR_P", "UTA", "UTA_P", "W",
}
SPECIAL_ACTIVITY_AIRSPACE_TYPES = {"ADIZ", "P", "D", "MTR", "R", "TRA", "TSA"}

def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def scalar_text(element: ET.Element) -> str | None:
    value = "".join(element.itertext()).strip()
    return value or None


def reference_value(value: str) -> str:
    return value.removeprefix("urn:uuid:").removeprefix("#")


def flatten(element: ET.Element, values: dict[str, object], prefix: str = "") -> None:
    name = local_name(element.tag)
    current = f"{prefix}_{name}" if prefix else name
    children = list(element)
    if not children:
        value = scalar_text(element)
        href = element.attrib.get(f"{{{X_LINK}}}href")
        if href:
            value = reference_value(href)
        if value is not None:
            values.setdefault(name, value)
            values.setdefault(current, value)

        for key, attribute_value in element.attrib.items():
            if not key.startswith("{"):
                values.setdefault(f"{name}_{key}", attribute_value)
                values.setdefault(f"{current}_{key}", attribute_value)
        return
    for child in children:
        flatten(child, values, current)
    for key, value in element.attrib.items():
        if not key.startswith("{"):
            values.setdefault(f"{name}_{key}", value)


def aixm_field_paths(element: ET.Element, prefix: str = "") -> list[tuple[str, set[str]]]:
    name = local_name(element.tag)
    current = f"{prefix} > {name}" if prefix else name
    flattened_name = current.replace(" > ", "_")
    inside_class = " > class > " in f" > {current} > "
    children = list(element)
    fields: list[tuple[str, set[str]]] = []
    if not children:
        candidates = set() if inside_class else {name, flattened_name}
        if element.attrib.get(f"{{{X_LINK}}}href"):
            if not inside_class:
                candidates.update({f"{name}_href", f"{flattened_name}_href"})
        fields.append((current, candidates))
    for key in element.attrib:
        if not key.startswith("{"):
            candidates = set() if inside_class else {f"{name}_{key}", f"{flattened_name}_{key}"}
            fields.append((f"{current} > {key}", candidates))
    for child in children:
        fields.extend(aixm_field_paths(child, current))
    return fields


def derived_source_path(field: str, paths: list[str], feature_type: str) -> str:
    root_paths = {
        "id": f"{feature_type} > identifier",
        "isPartOf_obstacle": "VerticalStructure > identifier",
    }
    special_suffixes = {
        "startValidity": "validTime > TimePeriod > beginPosition",
        "endValidity": "validTime > TimePeriod > endPosition",
        "startEntityLifetime": "featureLifetime > TimePeriod > beginPosition",
        "endEntityLifetime": "featureLifetime > TimePeriod > endPosition",
        "activation_activity": "activation > activity",
        "lightElement_colour": "LightElement > colour",
        "lightElement_type": "LightElement > type",
    }
    if field in root_paths:
        return root_paths[field]
    if field in special_suffixes:
        suffix = special_suffixes[field]
        for path in paths:
            if " > class > " not in f" > {path} > " and (
                path == suffix or path.endswith(f" > {suffix}")
            ):
                return path
    base_field = field.rsplit("_", 1)[0] if field.endswith(("_value", "_uom")) else field
    for path in paths:
        if " > class > " not in f" > {path} > " and (
            path == base_field or path.endswith(f" > {base_field}")
        ):
            return path
    return f"{feature_type} > {field}"


def feature_field_mapping(
    connection: sqlite3.Connection,
    table: str,
    element: ET.Element,
    values: dict[str, object],
    feature_type: str,
    path_prefix: str = "",
) -> dict[str, str | None]:
    columns = table_columns(connection, table)
    mapping: dict[str, str | None] = {}
    aixm_paths = aixm_field_paths(element, path_prefix)
    for path, candidates in aixm_paths:
        if (
            feature_type == "VerticalStructure"
            and " > part > VerticalStructurePart > " in f" > {path} > "
        ):
            candidates = set()
        destination = next((candidate for candidate in candidates if candidate in columns), None)
        if feature_type == "VisualGlideSlopeIndicator" and path.endswith(" > slopeAngle"):
            destination = "slopeAngle_value"
        if feature_type == "Runway":
            for measurement in ("lengthStrip", "nominalLength", "nominalWidth", "widthStrip"):
                if path.endswith(f" > {measurement}"):
                    destination = f"{measurement}_value"
            for surface_field in (
                "classPCN",
                "composition",
                "evaluationMethodPCN",
                "maxTyrePressurePCN",
                "pavementSubgradePCN",
                "pavementTypePCN",
            ):
                if path.endswith(f" > SurfaceCharacteristics > {surface_field}"):
                    destination = f"surfaceProperties_{surface_field}"
        if feature_type == "RunwayDirection" and path.endswith(" > elevationTDZ"):
            destination = "touchDownZoneElevation_value"
        if feature_type == "RunwayDirection" and path.endswith(" > elevationTDZ > uom"):
            destination = "touchDownZoneElevation_uom"
        if feature_type == "RunwayDirectionLightSystem" and path.endswith(" > position"):
            destination = "type"
        if feature_type == "RunwayCentrelinePoint" and path.endswith(" > role"):
            if values.get("role") in {"THR", "DISTHR", "START_RUN"}:
                destination = "usage"
            else:
                destination = None
        if feature_type == "RunwayCentrelinePoint":
            for measurement in ("elevation", "geoidUndulation", "verticalAccuracy"):
                if path.endswith(f" > ElevatedPoint > {measurement}"):
                    destination = f"{measurement}_value"
                if path.endswith(f" > ElevatedPoint > {measurement} > uom"):
                    destination = f"{measurement}_uom"
        mapping[path] = destination
    direct_destinations = {destination for destination in mapping.values() if destination is not None}
    for field in values:
        if field in columns and field not in direct_destinations:
            paths = [path for path, _ in aixm_paths]
            if field == "designator" and feature_type == "VerticalStructure":
                continue
            if field == "contact" and feature_type == "OrganisationAuthority":
                contact_paths = [
                    path
                    for path in paths
                    if " > contact > ContactInformation > " in path
                ]
                source_path = contact_paths[0] if contact_paths else "contact > ContactInformation"
            elif field == "isMarkingICAOStandard" and feature_type == "VerticalStructure":
                marking_paths = [
                    path for path in paths if path.endswith(" > markingICAOStandard")
                ]
                source_path = (
                    marking_paths[0]
                    if marking_paths
                    else "VerticalStructure > markingICAOStandard"
                )
            elif field == "isMobile" and feature_type == "VerticalStructurePart":
                mobile_paths = [path for path in paths if path.endswith(" > mobile")]
                source_path = mobile_paths[0] if mobile_paths else "VerticalStructurePart > mobile"
            elif field == "guidanceLineMarking_colour" and feature_type == "GuidanceLineMarking":
                colour_paths = [
                    path for path in paths if path.endswith(" > MarkingElement > colour")
                ]
                source_path = (
                    colour_paths[0]
                    if colour_paths
                    else "GuidanceLineMarking > MarkingElement > colour"
                )
            elif field == "guidanceLineMarking_style" and feature_type == "GuidanceLineMarking":
                style_paths = [
                    path for path in paths if path.endswith(" > MarkingElement > style")
                ]
                source_path = (
                    style_paths[0]
                    if style_paths
                    else "GuidanceLineMarking > MarkingElement > style"
                )
            elif field == "apronLocation_location" and feature_type == "AircraftStand":
                apron_paths = [path for path in paths if path.endswith(" > apronLocation")]
                source_path = apron_paths[0] if apron_paths else "AircraftStand > apronLocation"
            elif (
                field in {"slopeAngle_value", "slopeAngle_uom"}
                and feature_type == "VisualGlideSlopeIndicator"
            ):
                slope_paths = [path for path in paths if path.endswith(" > slopeAngle")]
                slope_path = (
                    slope_paths[0]
                    if slope_paths
                    else "VisualGlideSlopeIndicator > slopeAngle"
                )
                source_path = f"{slope_path} > {field.removeprefix('slopeAngle_')}"
            else:
                source_path = derived_source_path(field, paths, feature_type)
            mapping[source_path] = field
    return mapping


def merge_field_mapping(
    report: dict[str, dict[str, str | None]],
    mapping: dict[str, str | None],
) -> None:
    for source, destination in mapping.items():
        if source not in report or report[source] is None:
            report[source] = destination


def mapping_log_line(source: str, destination: str | None) -> str:
    if destination is None:
        marker = "[BAD]"
        color = "\033[31m"
        result = "unmapped"
    else:
        marker = "[OK] "
        color = "\033[32m"
        result = destination
    reset = "\033[0m" if sys.stdout.isatty() else ""
    return f"    {color}{marker}{reset}{source} -> {result}"


def normalize_limit_values(element: ET.Element, values: dict[str, object]) -> None:
    special_values = {"CEILING", "FLOOR", "GND", "UNL"}
    airspace_volumes = [
        candidate
        for candidate in element.iter()
        if local_name(candidate.tag) == "AirspaceVolume"
    ]
    limit_source = airspace_volumes[0] if airspace_volumes else element
    for limit in ("upperLimit", "lowerLimit"):
        for candidate in limit_source.iter():
            if local_name(candidate.tag) != limit:
                continue
            value = scalar_text(candidate)
            if value:
                target = "specialHeightValue" if value in special_values else "value"
                values[f"{limit}_{target}"] = value
            unit = candidate.attrib.get("uom")
            if unit:
                values[f"{limit}_uom"] = unit
            reference = next(
                (
                    scalar_text(sibling)
                    for sibling in limit_source
                    if local_name(sibling.tag) == f"{limit}Reference"
                ),
                None,
            )
            if reference:
                values[f"{limit}_verticalReference"] = reference


def normalize_activation_values(element: ET.Element, values: dict[str, object]) -> None:
    for activation in element.iter():
        if local_name(activation.tag) != "activation":
            continue
        activity = next(
            (
                scalar_text(child)
                for child in activation.iter()
                if local_name(child.tag) == "activity"
            ),
            None,
        )
        if activity:
            values["activation_activity"] = activity
            return


def normalize_organisation_contact(element: ET.Element, values: dict[str, object]) -> None:
    contact = next(
        (candidate for candidate in element.iter() if local_name(candidate.tag) == "contact"),
        None,
    )
    if contact is None:
        return
    leaves: list[str] = []

    def collect_path(current: ET.Element, prefix: list[str]) -> None:
        name = local_name(current.tag)
        children = list(current)
        if not children:
            value = scalar_text(current)
            if value:
                leaves.append(" > ".join([*prefix, name, value]))
            return
        for child in children:
            collect_path(child, [*prefix, name])

    for information in contact:
        if local_name(information.tag) == "ContactInformation":
            for child in information:
                collect_path(child, [])
        else:
            collect_path(information, [])
    if leaves:
        values["contact"] = " | ".join(leaves)


def normalize_vertical_structure_values(element: ET.Element, values: dict[str, object]) -> None:
    marking = next(
        (
            candidate
            for candidate in element.iter()
            if local_name(candidate.tag) == "markingICAOStandard"
        ),
        None,
    )
    if marking is None:
        return
    value = scalar_text(marking)
    if value is not None:
        values["isMarkingICAOStandard"] = value.upper() == "YES"


def normalize_guidance_line_marking_values(
    element: ET.Element,
    values: dict[str, object],
) -> None:
    marking = next(
        (candidate for candidate in element.iter() if local_name(candidate.tag) == "MarkingElement"),
        None,
    )
    if marking is None:
        return
    colour = next(
        (candidate for candidate in marking if local_name(candidate.tag) == "colour"),
        None,
    )
    if colour is not None:
        value = scalar_text(colour)
        if value is not None:
            values["guidanceLineMarking_colour"] = value
    style = next(
        (candidate for candidate in marking if local_name(candidate.tag) == "style"),
        None,
    )
    if style is not None:
        value = scalar_text(style)
        if value is not None:
            values["guidanceLineMarking_style"] = value


def normalize_approach_lighting_system_values(
    element: ET.Element,
    values: dict[str, object],
) -> None:
    length = next(
        (candidate for candidate in element.iter() if local_name(candidate.tag) == "length"),
        None,
    )
    if length is None:
        return
    value = scalar_text(length)
    if value is not None:
        values["length_value"] = value
    unit = length.attrib.get("uom")
    if unit is not None:
        values["length_uom"] = unit


def normalize_visual_glide_slope_indicator_values(
    element: ET.Element,
    values: dict[str, object],
) -> None:
    height = next(
        (
            candidate
            for candidate in element.iter()
            if local_name(candidate.tag) == "minimumEyeHeightOverThreshold"
        ),
        None,
    )
    if height is None:
        return
    value = scalar_text(height)
    if value is not None:
        values["minimumEyeHeightOverThreshold_value"] = value
    unit = height.attrib.get("uom")
    if unit is not None:
        values["minimumEyeHeightOverThreshold_uom"] = unit
    slope = next(
        (candidate for candidate in element.iter() if local_name(candidate.tag) == "slopeAngle"),
        None,
    )
    if slope is not None:
        value = scalar_text(slope)
        if value is not None:
            values["slopeAngle_value"] = value
        values["slopeAngle_uom"] = slope.attrib.get("uom", "DEG")


def normalize_runway_values(element: ET.Element, values: dict[str, object]) -> None:
    for measurement in ("lengthStrip", "nominalLength", "nominalWidth", "widthStrip"):
        value_element = next(
            (candidate for candidate in element.iter() if local_name(candidate.tag) == measurement),
            None,
        )
        if value_element is None:
            continue
        value = scalar_text(value_element)
        if value is not None:
            values[f"{measurement}_value"] = value
        unit = value_element.attrib.get("uom")
        if unit is not None:
            values[f"{measurement}_uom"] = unit

    for surface_field in (
        "classPCN",
        "composition",
        "evaluationMethodPCN",
        "maxTyrePressurePCN",
        "pavementSubgradePCN",
        "pavementTypePCN",
    ):
        surface_value = next(
            (
                candidate
                for candidate in element.iter()
                if local_name(candidate.tag) == surface_field
            ),
            None,
        )
        if surface_value is not None:
            value = scalar_text(surface_value)
            if value is not None:
                values[f"surfaceProperties_{surface_field}"] = value


def normalize_runway_direction_values(element: ET.Element, values: dict[str, object]) -> None:
    elevation = next(
        (candidate for candidate in element.iter() if local_name(candidate.tag) == "elevationTDZ"),
        None,
    )
    if elevation is None:
        return
    value = scalar_text(elevation)
    if value is not None:
        values["touchDownZoneElevation_value"] = value
    unit = elevation.attrib.get("uom")
    if unit is not None:
        values["touchDownZoneElevation_uom"] = unit


def normalize_runway_direction_light_system_values(
    element: ET.Element,
    values: dict[str, object],
) -> None:
    position = next(
        (candidate for candidate in element.iter() if local_name(candidate.tag) == "position"),
        None,
    )
    if position is not None:
        value = scalar_text(position)
        if value is not None:
            values["type"] = value


def normalize_runway_centreline_point_values(
    element: ET.Element,
    values: dict[str, object],
) -> None:
    elevated_point = next(
        (candidate for candidate in element.iter() if local_name(candidate.tag) == "ElevatedPoint"),
        None,
    )
    if elevated_point is None:
        return
    for measurement in ("elevation", "geoidUndulation", "verticalAccuracy"):
        value_element = next(
            (child for child in elevated_point if local_name(child.tag) == measurement),
            None,
        )
        if value_element is None:
            continue
        value = scalar_text(value_element)
        if value is not None:
            values[f"{measurement}_value"] = value
        unit = value_element.attrib.get("uom")
        if unit is not None:
            values[f"{measurement}_uom"] = unit

    role = next(
        (candidate for candidate in element.iter() if local_name(candidate.tag) == "role"),
        None,
    )
    role_to_usage = {
        "THR": "LANDING_THRESHOLD_POINT",
        "DISTHR": "DISPLACED_THRESHOLD",
        "START_RUN": "START_OF_TAKE_OFF_RUN",
    }
    if role is not None:
        role_value = scalar_text(role)
        if role_value in role_to_usage:
            values["usage"] = role_to_usage[role_value]


def normalize_elevated_surface_values(element: ET.Element, values: dict[str, object]) -> None:
    surface = next(
        (candidate for candidate in element.iter() if local_name(candidate.tag) == "ElevatedSurface"),
        None,
    )
    if surface is None:
        return
    for child in surface:
        name = local_name(child.tag)
        if name in {"horizontalAccuracy", "elevation", "verticalAccuracy"}:
            value = scalar_text(child)
            if value:
                values[f"{name}_value"] = value
            unit = child.attrib.get("uom")
            if unit:
                values[f"{name}_uom"] = unit
        elif name == "verticalDatum":
            value = scalar_text(child)
            if value:
                values["verticalDatum"] = value


def normalize_obstacle_part_elevation(values: dict[str, object]) -> None:
    if "elevation_value" not in values and "topElevation_value" in values:
        values["elevation_value"] = values["topElevation_value"]
    if "elevation_uom" not in values and "topElevation_uom" in values:
        values["elevation_uom"] = values["topElevation_uom"]
    if "topElevation_value" not in values and "elevation_value" in values:
        values["topElevation_value"] = values["elevation_value"]
    if "topElevation_uom" not in values and "elevation_uom" in values:
        values["topElevation_uom"] = values["elevation_uom"]


def normalize_obstacle_part_mobile(element: ET.Element, values: dict[str, object]) -> None:
    mobile = next(
        (candidate for candidate in element.iter() if local_name(candidate.tag) == "mobile"),
        None,
    )
    if mobile is None:
        return
    value = scalar_text(mobile)
    if value is not None:
        values["isMobile"] = value.upper() == "YES"


def normalize_obstacle_part_vertical_values(
    element: ET.Element,
    values: dict[str, object],
) -> None:
    vertical_extent = next(
        (candidate for candidate in element.iter() if local_name(candidate.tag) == "verticalExtent"),
        None,
    )
    if vertical_extent is not None:
        extent_value = scalar_text(vertical_extent)
        if extent_value:
            values["verticalExtent_value"] = extent_value
        extent_uom = vertical_extent.attrib.get("uom")
        if extent_uom:
            values["verticalExtent_uom"] = extent_uom

    elevation = next(
        (candidate for candidate in element.iter() if local_name(candidate.tag) == "elevation"),
        None,
    )
    if elevation is not None:
        elevation_value = scalar_text(elevation)
        if elevation_value:
            values["topElevation_value"] = elevation_value
        elevation_uom = elevation.attrib.get("uom")
        if elevation_uom:
            values["topElevation_uom"] = elevation_uom


def normalize_obstacle_part_lighting(element: ET.Element, values: dict[str, object]) -> None:
    light_element = next(
        (candidate for candidate in element.iter() if local_name(candidate.tag) == "LightElement"),
        None,
    )
    if light_element is None:
        return
    for child in light_element:
        name = local_name(child.tag)
        value = scalar_text(child)
        if not value:
            continue
        if name == "colour":
            values["lightElement_colour"] = value
        elif name == "type":
            light_type = value.rsplit(":", 1)[-1]
            if light_type == "FLASHING":
                light_type = "STROBE"
            if light_type in {"FLOOD", "STROBE"}:
                values["lightElement_type"] = light_type


def normalize_temporal_values(element: ET.Element, values: dict[str, object]) -> None:
    mappings = {
        "validTime": ("startValidity", "endValidity"),
        "featureLifetime": ("startEntityLifetime", "endEntityLifetime"),
    }
    for container_name, (start_field, end_field) in mappings.items():
        container = next(
            (
                candidate
                for candidate in element.iter()
                if local_name(candidate.tag) == container_name
            ),
            None,
        )
        if container is None:
            continue
        for child in container.iter():
            child_name = local_name(child.tag)
            if child_name == "beginPosition":
                values[start_field] = scalar_text(child)
            elif child_name == "endPosition":
                values[end_field] = scalar_text(child)


def feature_identifier(feature: ET.Element) -> str | None:
    identifier = next(
        (scalar_text(child) for child in feature if local_name(child.tag) == "identifier"),
        None,
    )
    return identifier or feature.attrib.get(f"{{{GML}}}id")


def coordinates(feature: ET.Element) -> list[tuple[float, float]]:
    result: list[tuple[float, float]] = []
    for element in feature.iter(f"{{{GML}}}pos"):
        values = (element.text or "").split()
        if len(values) >= 2:
            result.append((float(values[1]), float(values[0])))
    for element in feature.iter(f"{{{GML}}}posList"):
        values = (element.text or "").split()
        result.extend(
            (float(values[index + 1]), float(values[index]))
            for index in range(0, len(values) - 1, 2)
        )
    return result


def make_geometry(feature: ET.Element, geometry_type: str | None):
    coords = coordinates(feature)
    if not coords or not geometry_type:
        return None
    geometry_type = geometry_type.upper()
    if geometry_type == "GEOMETRY":
        names = {local_name(element.tag) for element in feature.iter()}
        if "Point" in names or "ElevatedPoint" in names:
            geometry_type = "POINT"
        elif "Polygon" in names or "Surface" in names or "ElevatedSurface" in names:
            geometry_type = "POLYGON"
        elif "Curve" in names or "LineString" in names or "ElevatedCurve" in names:
            geometry_type = "LINESTRING"
    if geometry_type == "POINT":
        return Point(coords[0])
    if geometry_type in {"LINESTRING", "MULTILINESTRING"} and len(coords) >= 2:
        return LineString(coords)
    if geometry_type in {"POLYGON", "MULTIPOLYGON"} and len(coords) >= 3:
        if coords[0] != coords[-1]:
            coords.append(coords[0])
        return Polygon(coords)
    return None


def table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')}


def geometry_info(connection: sqlite3.Connection) -> dict[str, tuple[str, str, int]]:
    return {
        table: (column, geometry_type, srs_id)
        for table, column, geometry_type, srs_id in connection.execute(
            "SELECT table_name, column_name, geometry_type_name, srs_id FROM gpkg_geometry_columns"
        )
    }


def reverse_audit(
    connection: sqlite3.Connection,
    tables: set[str],
    geometries: dict[str, tuple[str, str, int]],
) -> tuple[dict[str, int], dict[str, list[str]]]:
    row_counts: dict[str, int] = {}
    empty_attributes: dict[str, list[str]] = {}
    for table in sorted(tables):
        row_counts[table] = connection.execute(
            f'SELECT COUNT(*) FROM "{table}"'
        ).fetchone()[0]
        geometry_column = geometries.get(table, (None, "", 0))[0]
        attributes = [
            column
            for column in table_columns(connection, table)
            if column not in {"fid", "geom", geometry_column}
        ]
        empty_attributes[table] = [
            column
            for column in sorted(attributes)
            if connection.execute(
                f'SELECT COUNT("{column}") FROM "{table}"'
            ).fetchone()[0]
            == 0
        ]
    return row_counts, empty_attributes


def suspend_spatial_triggers(connection: sqlite3.Connection) -> list[str]:
    trigger_sql = [
        row[0]
        for row in connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name LIKE 'rtree_%'"
        )
        if row[0]
    ]
    for name, in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'rtree_%'"
    ):
        connection.execute(f'DROP TRIGGER "{name}"')
    return trigger_sql


def restore_spatial_triggers(connection: sqlite3.Connection, trigger_sql: list[str]) -> None:
    for sql in trigger_sql:
        connection.execute(sql)


def part_table(part: ET.Element) -> str | None:
    names = {local_name(element.tag) for element in part.iter()}
    if "ElevatedPoint" in names or "Point" in names:
        return "ObstaclePartPoint"
    if "ElevatedSurface" in names or "Surface" in names or "Polygon" in names:
        return "ObstaclePartPolygon"
    if "ElevatedCurve" in names or "Curve" in names or "LineString" in names:
        return "ObstaclePartLineString"
    return None


def write_row(
    connection: sqlite3.Connection,
    gpkg: Path,
    table: str,
    values: dict[str, object],
    geometry,
    geometries: dict[str, tuple[str, str, int]],
) -> None:
    columns = table_columns(connection, table)
    connection.execute(f'DELETE FROM "{table}" WHERE id = ?', (values["id"],))
    if table in geometries:
        geometry_column, _, srs_id = geometries[table]
        row = {column: values.get(column) for column in columns if column not in {"fid", geometry_column}}
        row[geometry_column] = None
        feature_id = None
        if geometry is not None:
            rtree_table = f"rtree_{table}_{geometry_column}"
            feature_id = connection.execute(
                f'SELECT COALESCE(MAX(fid), 0) + 1 FROM "{table}"'
            ).fetchone()[0]
            connection.execute(f'DELETE FROM "{rtree_table}" WHERE id = ?', (feature_id,))
            row[geometry_column] = (
                b"GP"
                + bytes((0, 1))
                + int(srs_id).to_bytes(4, "little", signed=True)
                + wkb.dumps(geometry, hex=False)
            )
            minimum_x, minimum_y, maximum_x, maximum_y = geometry.bounds
            row["fid"] = feature_id
    else:
        row = {column: values.get(column) for column in columns if column not in {"fid", "geom"}}
    names = list(row)
    quoted = ", ".join(f'"{name}"' for name in names)
    placeholders = ", ".join("?" for _ in names)
    connection.execute(
        f'INSERT INTO "{table}" ({quoted}) VALUES ({placeholders})',
        [row[name] for name in names],
    )
    if table in geometries and geometry is not None:
        connection.execute(
            f'INSERT INTO "{rtree_table}" (id, minx, maxx, miny, maxy) VALUES (?, ?, ?, ?, ?)',
            (feature_id, minimum_x, maximum_x, minimum_y, maximum_y),
        )


def airspace_type_code(feature: ET.Element) -> str | None:
    for element in feature.iter():
        if local_name(element.tag) in {"type", "type_code"}:
            value = scalar_text(element)
            if value:
                return value
    return None


def target_table(
    feature_type: str,
    available: set[str],
    feature: ET.Element | None = None,
) -> str | None:
    if feature_type == "Airspace":
        type_code = airspace_type_code(feature) if feature is not None else None
        if type_code in STANDARD_AIRSPACE_TYPES:
            table = "ATSAirspace"
        elif type_code in SPECIAL_ACTIVITY_AIRSPACE_TYPES:
            table = "SpecialActivityAirspace"
        else:
            return None
        return table if table in available else None
    table = FEATURE_TABLES.get(feature_type, feature_type)
    return table if table in available else None


def import_feature(
    connection: sqlite3.Connection,
    gpkg: Path,
    feature: ET.Element,
    available: set[str],
    geometries: dict[str, tuple[str, str]],
    field_report: dict[str, dict[str, str | None]] | None = None,
) -> str | None:
    feature_type = local_name(feature.tag)
    table = target_table(feature_type, available, feature)
    if table is None:
        return None
    feature_id = feature_identifier(feature)
    if not feature_id:
        return None
    values: dict[str, object] = {"id": feature_id}
    time_slice = next((child for child in feature if local_name(child.tag) == "timeSlice"), feature)
    flatten(time_slice, values)
    normalize_temporal_values(time_slice, values)
    normalize_limit_values(time_slice, values)
    if table == "SpecialActivityAirspace":
        normalize_activation_values(time_slice, values)
    if feature_type == "OrganisationAuthority":
        normalize_organisation_contact(time_slice, values)
    if feature_type == "VerticalStructure":
        normalize_vertical_structure_values(time_slice, values)
    if feature_type == "GuidanceLineMarking":
        normalize_guidance_line_marking_values(time_slice, values)
    if feature_type == "AircraftStand":
        apron_location = values.get("apronLocation")
        if apron_location is not None:
            values["apronLocation_location"] = apron_location
    if feature_type == "ApproachLightingSystem":
        normalize_approach_lighting_system_values(time_slice, values)
    if feature_type == "VisualGlideSlopeIndicator":
        normalize_visual_glide_slope_indicator_values(time_slice, values)
    if feature_type == "Runway":
        normalize_runway_values(time_slice, values)
    if feature_type == "RunwayDirection":
        normalize_runway_direction_values(time_slice, values)
    if feature_type == "RunwayDirectionLightSystem":
        normalize_runway_direction_light_system_values(time_slice, values)
    if feature_type == "RunwayCentrelinePoint":
        normalize_runway_centreline_point_values(time_slice, values)
    if field_report is not None:
        merge_field_mapping(
            field_report,
            feature_field_mapping(connection, table, time_slice, values, feature_type),
        )
    values = {key: value for key, value in values.items() if key in table_columns(connection, table)}
    values["id"] = feature_id
    geometry = make_geometry(feature, geometries.get(table, ("", "", 0))[1])
    write_row(connection, gpkg, table, values, geometry, geometries)
    return table


def import_nested_light_elements(
    connection: sqlite3.Connection,
    gpkg: Path,
    parent_feature: ET.Element,
    time_slice: ET.Element,
    available: set[str],
    geometries: dict[str, tuple[str, str, int]],
    field_report: dict[str, str | None],
) -> int:
    if "LightElement" not in available:
        return 0
    parent_id = feature_identifier(parent_feature)
    if not parent_id:
        return 0
    imported_count = 0
    inner_time_slice = next(
        (child for child in time_slice if local_name(child.tag).endswith("TimeSlice")),
        time_slice,
    )
    path_prefix = f"timeSlice > {local_name(inner_time_slice.tag)} > element"
    for light_element in time_slice.iter():
        if local_name(light_element.tag) != "LightElement":
            continue
        light_id = light_element.attrib.get(f"{{{GML}}}id")
        if not light_id:
            continue
        values: dict[str, object] = {"id": light_id, "lightSystemID": parent_id}
        flatten(light_element, values)
        normalize_temporal_values(time_slice, values)
        values["lightSystemID"] = parent_id
        merge_field_mapping(
            field_report,
            feature_field_mapping(
                connection,
                "LightElement",
                light_element,
                values,
                "LightElement",
                path_prefix,
            ),
        )
        values = {
            key: value
            for key, value in values.items()
            if key in table_columns(connection, "LightElement")
        }
        values["id"] = light_id
        values["lightSystemID"] = parent_id
        geometry = make_geometry(light_element, geometries["LightElement"][1])
        if geometry is None:
            continue
        write_row(connection, gpkg, "LightElement", values, geometry, geometries)
        imported_count += 1
    return imported_count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--xml", type=Path, default=DEFAULT_XML)
    parser.add_argument(
        "--template",
        type=Path,
        default=DEFAULT_TEMPLATE_GPKG,
        help="Template GeoPackage to copy before importing features.",
    )
    parser.add_argument(
        "--gpkg",
        type=Path,
        default=DEFAULT_OUTPUT_GPKG,
        help="Output GeoPackage that receives the imported features.",
    )
    args = parser.parse_args()

    template = args.template.resolve()
    output = args.gpkg.resolve()
    if template == output:
        parser.error("--template and --gpkg must be different files")
    if not template.is_file():
        parser.error(f"Template GeoPackage not found: {template}")
    output.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(template, output)

    tree = ET.parse(args.xml)
    imported: dict[str, int] = {}
    skipped: dict[str, int] = {}
    field_reports: dict[tuple[str, str], dict[str, dict[str, str | None]]] = {}
    reverse_row_counts: dict[str, int] = {}
    reverse_empty_attributes: dict[str, list[str]] = {}
    with sqlite3.connect(output) as connection:
        available = {row[0] for row in connection.execute("SELECT table_name FROM gpkg_contents")}
        geometries = geometry_info(connection)
        trigger_sql = suspend_spatial_triggers(connection)
        for member in tree.findall(f".//{{{MESSAGE}}}hasMember"):
            feature = next((child for child in member if child.tag.startswith(f"{{{AIXM}}}")), None)
            if feature is None:
                continue
            feature_type = local_name(feature.tag)
            table = target_table(feature_type, available, feature)
            if table is None:
                skipped[feature_type] = skipped.get(feature_type, 0) + 1
                continue
            feature_report = field_reports.setdefault((feature_type, table), {})
            imported_table = import_feature(
                connection,
                output,
                feature,
                available,
                geometries,
                feature_report,
            )
            if imported_table is None:
                skipped[feature_type] = skipped.get(feature_type, 0) + 1
            else:
                imported[imported_table] = imported.get(imported_table, 0) + 1

            time_slice = next(
                (child for child in feature if local_name(child.tag) == "timeSlice"),
                feature,
            )
            light_report = field_reports.setdefault(("LightElement", "LightElement"), {})
            light_count = import_nested_light_elements(
                connection,
                output,
                feature,
                time_slice,
                available,
                geometries,
                light_report,
            )
            if light_count:
                imported["LightElement"] = imported.get("LightElement", 0) + light_count

            if feature_type == "VerticalStructure":
                obstacle_id = feature_identifier(feature)
                for index, part in enumerate(
                    feature.findall(f".//{{{AIXM}}}VerticalStructurePart"), start=1
                ):
                    table = part_table(part)
                    if table not in available:
                        skipped["VerticalStructurePart"] = skipped.get("VerticalStructurePart", 0) + 1
                        continue
                    part_id = f"{obstacle_id}-part-{index}"
                    values: dict[str, object] = {"id": part_id, "isPartOf_obstacle": obstacle_id}
                    flatten(part, values)
                    normalize_elevated_surface_values(part, values)
                    normalize_obstacle_part_vertical_values(part, values)
                    normalize_obstacle_part_elevation(values)
                    normalize_obstacle_part_mobile(part, values)
                    normalize_obstacle_part_lighting(part, values)
                    feature_report = field_reports.setdefault(("VerticalStructurePart", table), {})
                    merge_field_mapping(
                        feature_report,
                        feature_field_mapping(
                            connection,
                            table,
                            part,
                            values,
                            "VerticalStructurePart",
                        ),
                    )
                    values = {
                        key: value
                        for key, value in values.items()
                        if key in table_columns(connection, table)
                    }
                    values.update({"id": part_id, "isPartOf_obstacle": obstacle_id})
                    geometry = make_geometry(part, geometries[table][1])
                    if geometry is None:
                        skipped["VerticalStructurePart"] = skipped.get("VerticalStructurePart", 0) + 1
                        continue
                    write_row(connection, output, table, values, geometry, geometries)
                    imported[table] = imported.get(table, 0) + 1
        restore_spatial_triggers(connection, trigger_sql)
        connection.commit()
        reverse_row_counts, reverse_empty_attributes = reverse_audit(
            connection,
            available,
            geometries,
        )

    imported_total = sum(imported.values())
    skipped_total = sum(skipped.values())
    print()
    print("=" * 64)
    print("Donlon AIXM migration complete")
    print(f"Output: {output}")
    print("=" * 64)
    print(f"Imported AIXM features into GKPG -> ({imported_total} total)")
    for table, count in sorted(imported.items()):
        print(f"  {table:<42} {count:>5}")
    if not imported:
        print("  None")
    print()
    print()
    print()
    print("AIXM to GeoPackage field mapping")
    for feature_type, table in sorted(field_reports):
        print(f"  AIXM feature: {feature_type} -> GeoPackage feature: {table}")
        for source, destination in sorted(field_reports[(feature_type, table)].items()):
            print(mapping_log_line(source, destination))
    if not field_reports:
        print("  None")
    print()
    print()
    print()
    print("GeoPackage reverse audit")
    for table, count in sorted(reverse_row_counts.items()):
        print(f"  {table:<42} {count:>5} records")
    empty_tables = [table for table, count in reverse_row_counts.items() if count == 0]
    print()
    print()
    print("  GPKG Features with no records")
    for table in sorted(empty_tables):
        print(f"    {table}")
    if not empty_tables:
        print("    None")
    print()
    print()
    print("  GPKG Attributes with no values")
    empty_attribute_tables = [
        table for table, attributes in reverse_empty_attributes.items() if attributes
    ]
    for table in sorted(empty_attribute_tables):
        print(f"    {table}")
        for attribute in reverse_empty_attributes[table]:
            print(f"      - {attribute}")
    if not empty_attribute_tables:
        print("    None")
    print()
    print(f"Skipped AIXM features unsupported on GPKG or incomplete ({skipped_total} total)")
    for name, count in sorted(skipped.items()):
        print(f"  {name:<42} {count:>5}")
    if not skipped:
        print("  None")
    print("=" * 64)


if __name__ == "__main__":
    main()