# SPDX-License-Identifier: MIT
#
# Copyright (c) 2026 GeospatialFeatures contributors
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
# THE SOFTWARE.
#
# Importer version: 0.3.2
# Last updated: 2026-12-17

"""Import matching AIXM 5.x features from an XML dataset into a generated GeoPackage following teh AGFS schema (https://swim-eurocontrol.atlassian.net/wiki/spaces/ASW/pages/327548976/Aeronautical+Geospatial+Feature+Service)."""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

from shapely import make_valid
from shapely import wkb
from shapely.geometry import (
    GeometryCollection,
    LineString,
    MultiLineString,
    MultiPoint,
    MultiPolygon,
    Point,
    Polygon,
)

SCRIPT_DIR = Path(__file__).resolve().parent
QGIS_AIXM_CANDIDATES = (
    SCRIPT_DIR / "qgis-aixm-loader-main",
    SCRIPT_DIR.parent / "qgis-aixm-loader-main",
)
QGIS_AIXM_ROOT = next(
    (path for path in QGIS_AIXM_CANDIDATES if (path / "aixm_loader").is_dir()),
    None,
)
if QGIS_AIXM_ROOT is not None:
    sys.path.insert(0, str(QGIS_AIXM_ROOT))

try:
    from aixm_loader.core.dataset import AixmDataset, iter_geometries
    from aixm_loader.core.geometry import Geom, is_geometry
    from aixm_loader.core.model import AixmObject, Ref, as_list
except ImportError as exc:
    raise ImportError(
        "The AIXM geometry parser is missing. Checked "
        "importador/qgis-aixm-loader-main and the repository-level "
        "qgis-aixm-loader-main directory."
    ) from exc


ROOT = Path(__file__).parent
DEFAULT_XML = ROOT / "Donlon.xml"
DEFAULT_SCHEMAS_DIR = ROOT / "AGFS_schemas_workinprogress"
DEFAULT_OUTPUT_GPKG = ROOT / "AGFS.gpkg"
DEFAULT_AGFS_VERSION = "0.3"
IMPORTER_VERSION = "0.3.2"
IMPORTER_LAST_UPDATED = "2026-12-17"
# Overridden per input file by detect_aixm_namespaces().
AIXM = "http://www.aixm.aero/schema/5.1.1"
GML = "http://www.opengis.net/gml/3.2"
MESSAGE = f"{AIXM}/message"
X_LINK = "http://www.w3.org/1999/xlink"

FEATURE_TABLES = {
    "OrganisationAuthority": "Organisation",
    "Unit": "ATSUnit",
    "VerticalStructure": "Obstacle",
    "SearchRescueService": "ATMService",
    "AirTrafficManagementService": "ATMService",
    "AirTrafficControlService": "ATMService",
    "InformationService": "ATMService",
}

AIRSPACE_SERVICE_TYPES = {
    "SearchRescueService",
    "AirTrafficManagementService",
    "AirTrafficControlService",
    "InformationService",
}

# Canonical AIXM source of an airspace's ATSUnit reference.  The value is
# resolved from AirTrafficControlService > serviceProvider but is written to
# the airspace row, so both report records must use the same fully-qualified
# path to avoid duplicate/misleading mappings in the dashboard.
AIRSPACE_UNIT_SOURCE_PATH = (
    "AirTrafficControlService > timeSlice > "
    "AirTrafficControlServiceTimeSlice > serviceProvider"
)

STAND_MARKING_AERODROME_SOURCE_PATH = (
    "StandMarking > timeSlice > StandMarkingTimeSlice"
    " > markedStand > AircraftStand > apronLocation"
    " > ApronElement > associatedApron > Apron"
    " > associatedAirportHeliport > AirportHeliport"
    " > locationIndicatorICAO"
)

# ApronElement points at an AIXM Apron.  AGFS has no Apron collection, so the
# link is stored as an identifier and the aerodrome ICAO indicator is followed
# on through Apron > associatedAirportHeliport > AirportHeliport.
APRON_ELEMENT_APRON_SOURCE_PATH = "ApronElement > associatedApron"
APRON_ELEMENT_AERODROME_SOURCE_PATH = (
    "ApronElement > associatedApron > Apron > "
    "associatedAirportHeliport > AirportHeliport > locationIndicatorICAO"
)
# Runway links straight to its aerodrome through associatedAirportHeliport.
RUNWAY_AERODROME_SOURCE_PATH = (
    "Runway > associatedAirportHeliport > AirportHeliport > locationIndicatorICAO"
)
# A RunwayElement reaches the aerodrome through the Runway it belongs to:
# associatedRunway > Runway > associatedAirportHeliport > AirportHeliport.
RUNWAY_ELEMENT_AERODROME_SOURCE_PATH = (
    "RunwayElement > associatedRunway > Runway > "
    "associatedAirportHeliport > AirportHeliport > locationIndicatorICAO"
)
# A RunwayMarking links to its Runway through markedRunway; the Runway supplies
# both the designator and, via associatedAirportHeliport, the aerodrome.
RUNWAY_MARKING_DESIGNATOR_SOURCE_PATH = (
    "RunwayMarking > markedRunway > Runway > designator"
)
RUNWAY_MARKING_AERODROME_SOURCE_PATH = (
    "RunwayMarking > markedRunway > Runway > "
    "associatedAirportHeliport > AirportHeliport > locationIndicatorICAO"
)
# A RunwayCentrelinePoint reaches the aerodrome through the runway direction it
# belongs to: onRunway > RunwayDirection > usedRunway > Runway > aerodrome.
RUNWAY_CENTRELINE_AERODROME_SOURCE_PATH = (
    "RunwayCentrelinePoint > onRunway > RunwayDirection > usedRunway > Runway > "
    "associatedAirportHeliport > AirportHeliport > locationIndicatorICAO"
)
# A centreline point can declare several distances (TORA, TODA, ASDA, LDA, ...),
# so the AGFS array column keeps one object per RunwayDeclaredDistance.
RUNWAY_CENTRELINE_DECLARED_DISTANCE_SOURCE_PATH = (
    "RunwayCentrelinePoint > associatedDeclaredDistance > RunwayDeclaredDistance > "
    "declaredValue > RunwayDeclaredDistanceValue > distance"
)
# The AIXM onRunway reference points at the RunwayDirection; the AGFS link
# resolves that direction's usedRunway to the Runway.
RUNWAY_CENTRELINE_ONRUNWAY_SOURCE_PATH = (
    "RunwayCentrelinePoint > onRunway > RunwayDirection > usedRunway > Runway"
)
# RunwayDirection points at its Runway through usedRunway.
RUNWAY_DIRECTION_USEDRUNWAY_DESIGNATOR_SOURCE_PATH = (
    "RunwayDirection > usedRunway > Runway > designator"
)
# RunwayDirectionLightSystem resolves its aerodrome through the associated
# RunwayDirection -> usedRunway (Runway) -> associatedAirportHeliport.
RUNWAY_DIRECTION_LIGHT_SYSTEM_AERODROME_SOURCE_PATH = (
    "RunwayDirectionLightSystem > associatedRunwayDirection > RunwayDirection > "
    "usedRunway > Runway > associatedAirportHeliport > AirportHeliport > "
    "locationIndicatorICAO"
)
APPROACH_LIGHTING_SERVED_DIRECTION_SOURCE_PATH = (
    "ApproachLightingSystem > timeSlice > ApproachLightingSystemTimeSlice"
    " > servedRunwayDirection > RunwayDirection > designator"
)
APPROACH_LIGHTING_AERODROME_SOURCE_PATH = (
    "ApproachLightingSystem > timeSlice > ApproachLightingSystemTimeSlice"
    " > servedRunwayDirection > RunwayDirection > usedRunway > Runway"
    " > associatedAirportHeliport > AirportHeliport > locationIndicatorICAO"
)
RUNWAY_BLAST_PAD_SOURCE_PATH = (
    "RunwayBlastPad > timeSlice > RunwayBlastPadTimeSlice"
    " > usedRunwayDirection > RunwayDirection > usedRunway > Runway"
    " > associatedAirportHeliport > AirportHeliport > locationIndicatorICAO"
)
# RunwayDirection links to centreline points by the point's onRunway reference
# (RunwayCentrelinePoint -> onRunway -> this RunwayDirection) and role.
RUNWAY_DIRECTION_THRESHOLD_SOURCE_PATH = (
    "RunwayCentrelinePoint[role=THR|DISTHR] > onRunway > RunwayDirection (threshold)"
)
RUNWAY_DIRECTION_RUNWAY_END_SOURCE_PATH = (
    "RunwayCentrelinePoint[role=END] > onRunway > RunwayDirection (runwayEnd)"
)
RUNWAY_DIRECTION_DEPARTURE_END_SOURCE_PATH = (
    "RunwayCentrelinePoint[role=START_RUN] > onRunway > RunwayDirection (departureEndOfRunway)"
)
AERODROME_INDICATOR_PATH = (
    "apronLocation > ApronElement > associatedApron > Apron > "
    "associatedAirportHeliport > AirportHeliport > locationIndicatorICAO"
)
APRON_LOCATION_SOURCE_PATH = (
    "AircraftStand > timeSlice > AircraftStandTimeSlice"
    " > apronLocation > ApronElement"
)
APRON_IDENTIFIER_SOURCE_PATH = "Apron > identifier"
AIRPORT_INDICATOR_SOURCE_PATH = "AirportHeliport > locationIndicatorICAO"
APRON_SUPPLY_SERVICE_SOURCE_PATH = (
    "ApronElement > supplyService > AirportSuppliesService "
    "> timeSlice > AirportSuppliesServiceTimeSlice "
    "> fuelSupply > Fuel > category"
)
UNIT_NAME_SOURCE_PATH = (
    "Unit > timeSlice > UnitTimeSlice > name"
)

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

# AGFS column -> AIXM path that is expected to populate it.  These mappings are
# "defined" even when the source dataset supplies no value for them, so the
# dashboard shows them in yellow instead of red and displays the expected path.
# Columns discovered dynamically from a feature's flattened fields are covered
# separately by the aggregate mappings in the report payload.
DEFINED_AGFS_MAPPINGS = {
    # Identity / generic references
    "id": "<Feature> > identifier",
    "obstacle_name": "VerticalStructure > timeSlice > <TimeSlice> > name",
    "lifecycleStageStatus": "ArrestingGear > timeSlice > ArrestingGearTimeSlice > status",
    "identifier": "VerticalStructure > identifier",
    "isPartOf": "VerticalStructure > identifier",
    "startValidity": "validTime > TimePeriod > beginPosition",
    "endValidity": "validTime > TimePeriod > endPosition",
    "startEntityLifetime": "featureLifetime > TimePeriod > beginPosition",
    "endEntityLifetime": "featureLifetime > TimePeriod > endPosition",
    "activation_activity": (
        "Airspace > timeSlice > AirspaceTimeSlice"
        " > activation > AirspaceActivation > activity"
    ),
    "activation_notes": "activation > AirspaceActivation > activity + status",
    "activation_pointOfContact": "activation > AirspaceActivation > user",
    # Airspaces schedule their activation; units schedule their availability
    # (the "worksBy" association of PropertiesWithSchedule).
    "timesheet": {
        "Airspace": "activation > AirspaceActivation > timeInterval > Timesheet",
        "Unit": "availability > UnitAvailability > timeInterval > Timesheet",
    },
    "lightElement_colour": "LightElement > colour",
    "lightElement_type": "LightElement > type",
    # Airspace
    "locationIndicatorICAO": (
        "Airspace > timeSlice > AirspaceTimeSlice > designatorICAO"
    ),
    "classification": (
        "Airspace > timeSlice > AirspaceTimeSlice"
        " > class > AirspaceLayerClass > classification"
    ),
    "lastRevision": "timeSlice > <TimeSlice> > sequenceNumber",
    "upperLimit_value": "AirspaceVolume > upperLimit",
    "upperLimit_uom": "AirspaceVolume > upperLimit > uom",
    "upperLimit_verticalReference": "AirspaceVolume > upperLimitReference",
    "lowerLimit_value": "AirspaceVolume > lowerLimit",
    "lowerLimit_uom": "AirspaceVolume > lowerLimit > uom",
    "lowerLimit_verticalReference": "AirspaceVolume > lowerLimitReference",
    "upperLimit_specialHeightValue": "AirspaceVolume > upperLimit",
    "lowerLimit_specialHeightValue": "AirspaceVolume > lowerLimit",
    # Airspace <-> ATM service relationship
    "Services": (
        "AirTrafficControlService | SearchRescueService | "
        "AirTrafficManagementService | InformationService"
        " > timeSlice > *ServiceTimeSlice > clientAirspace"
    ),
    # Unit callsign/radio data comes from any AIXM *Service feature whose
    # serviceProvider points at the unit.
    "service": {
        "Unit": (
            "Service > call-sign > CallsignDetail "
            "+ Service > radioCommunication > RadioCommunicationChannel "
            "+ Service > type"
        ),
    },
    "frequencies": (
        "Service > timeSlice > *ServiceTimeSlice"
        " > radioCommunication > RadioCommunicationChannel"
        " > frequencyTransmission + frequencyReception"
    ),
    "unitName": (
        "Service > timeSlice > *ServiceTimeSlice"
        " > serviceProvider > Unit > name"
    ),
    "serviceType": "AIXM Service feature type",
    # Organisation / vertical structure / marking
    "contact": "contact > ContactInformation",
    "isMarkingICAOStandard": "markingICAOStandard",
    "associatedApron_identifier": APRON_ELEMENT_APRON_SOURCE_PATH,
    "onRunway_identifier": RUNWAY_CENTRELINE_ONRUNWAY_SOURCE_PATH,
    "associatedAerodrome_locationIndicatorICAO": {
        "AircraftStand": AERODROME_INDICATOR_PATH,
        "ApronElement": APRON_ELEMENT_AERODROME_SOURCE_PATH,
        "Runway": RUNWAY_AERODROME_SOURCE_PATH,
        "RunwayElement": RUNWAY_ELEMENT_AERODROME_SOURCE_PATH,
        "RunwayCentrelinePoint": RUNWAY_CENTRELINE_AERODROME_SOURCE_PATH,
        "RunwayDirectionLightSystem": RUNWAY_DIRECTION_LIGHT_SYSTEM_AERODROME_SOURCE_PATH,
        "ApproachLightingSystem": APPROACH_LIGHTING_AERODROME_SOURCE_PATH,
        "RunwayMarking": RUNWAY_MARKING_AERODROME_SOURCE_PATH,
    },
    "servedRunwayDirection": (
        "ApproachLightingSystem > timeSlice"
        " > ApproachLightingSystemTimeSlice > servedRunwayDirection"
    ),
    "servedRunwayDirection_designator": APPROACH_LIGHTING_SERVED_DIRECTION_SOURCE_PATH,
    "associatedRunwayDirection": {
        "RunwayDirectionLightSystem": "associatedRunwayDirection",
        "VisualGlideSlopeIndicator": "runwayDirection",
    },
    "associatedRunway_identifier": {
        "RunwayElement": "associatedRunway > Runway",
    },
    "associatedRunway": {
        "RunwayElement": "associatedRunway > Runway",
    },
    "guidanceLineMarking_colour": "MarkingElement > colour",
    "guidanceLineMarking_style": "MarkingElement > style",
    "runwayMarkingType": {
        "RunwayMarking": "RunwayMarking > markingLocation",
    },
    "markedRunway_designator": {
        "RunwayMarking": RUNWAY_MARKING_DESIGNATOR_SOURCE_PATH,
    },
    "isMobile": "mobile",
    "isGroundPowerAvailable": "groundPowerAvailability",
    "isDockingAvailable": "dockingAvailability",
    "isTowingAvailable": "towingAvailability",
    "fuelSupply_category": APRON_SUPPLY_SERVICE_SOURCE_PATH,
    "apronElementLocation": APRON_LOCATION_SOURCE_PATH,
    # Approach lighting / visual glide slope
    "length_value": "length",
    "length_uom": "length > uom",
    "width_value": "width",
    "width_uom": "width > uom",
    "radius_value": "radius",
    "radius_uom": "radius > uom",
    "minimumEyeHeightOverThreshold_value": "minimumEyeHeightOverThreshold",
    "minimumEyeHeightOverThreshold_uom": "minimumEyeHeightOverThreshold > uom",
    "slopeAngle_value": "slopeAngle",
    "slopeAngle_uom": "slopeAngle > uom",
    # Runway / runway direction
    "lengthStrip_value": "lengthStrip",
    "lengthStrip_uom": "lengthStrip > uom",
    "nominalLength_value": "nominalLength",
    "nominalLength_uom": "nominalLength > uom",
    "nominalWidth_value": "nominalWidth",
    "nominalWidth_uom": "nominalWidth > uom",
    "widthStrip_value": "widthStrip",
    "widthStrip_uom": "widthStrip > uom",
    "widthShoulder_value": "widthShoulder",
    "widthShoulder_uom": "widthShoulder > uom",
    "associatedDeclaredDistances": {
        "RunwayCentrelinePoint": RUNWAY_CENTRELINE_DECLARED_DISTANCE_SOURCE_PATH,
    },
    "surfaceProperties_classLCN": "SurfaceCharacteristics > classLCN",
    "surfaceProperties_classPCN": "SurfaceCharacteristics > classPCN",
    "surfaceProperties_classPCR": "SurfaceCharacteristics > classPCR",
    "surfaceProperties_composition": "SurfaceCharacteristics > composition",
    "surfaceProperties_evaluationMethodPCN": "SurfaceCharacteristics > evaluationMethodPCN",
    "surfaceProperties_maxTyrePressurePCN": "SurfaceCharacteristics > maxTyrePressurePCN",
    "surfaceProperties_pavementSubgradePCN": "SurfaceCharacteristics > pavementSubgradePCN",
    "surfaceProperties_pavementTypePCN": "SurfaceCharacteristics > pavementTypePCN",
    "surfaceProperties_pavementTypePCR": "SurfaceCharacteristics > pavementTypePCR",
    "surfaceProperties_preparation": "SurfaceCharacteristics > preparation",
    "surfaceProperties_surfaceCondition": "SurfaceCharacteristics > surfaceCondition",
    "touchDownZoneElevation_value": "elevationTDZ",
    "touchDownZoneElevation_uom": "elevationTDZ > uom",
    "touchDownZoneSlope": "slopeTDZ",
    "usedRunway_designator": RUNWAY_DIRECTION_USEDRUNWAY_DESIGNATOR_SOURCE_PATH,
    "threshold": RUNWAY_DIRECTION_THRESHOLD_SOURCE_PATH,
    "runwayEnd": RUNWAY_DIRECTION_RUNWAY_END_SOURCE_PATH,
    "departureEndOfRunway": RUNWAY_DIRECTION_DEPARTURE_END_SOURCE_PATH,
    "category": {"RunwayDirectionLightSystem": "position"},
    "usage": "role",
    # ElevatedPoint (any feature type)
    "elevation_value": "ElevatedPoint > elevation",
    "elevation_uom": "ElevatedPoint > elevation > uom",
    "topElevation_value": "VerticalStructurePart > horizontalProjection > ElevatedPoint/ElevatedCurve/ElevatedSurface > elevation",
    "topElevation_uom": "VerticalStructurePart > horizontalProjection > ElevatedPoint/ElevatedCurve/ElevatedSurface > elevation > uom",
    "geoidUndulation_value": "ElevatedPoint > geoidUndulation",
    "geoidUndulation_uom": "ElevatedPoint > geoidUndulation > uom",
    "horizontalAccuracy_value": "ElevatedPoint > horizontalAccuracy",
    "horizontalAccuracy_uom": "ElevatedPoint > horizontalAccuracy > uom",
    "verticalAccuracy_value": "ElevatedPoint > verticalAccuracy",
    "verticalAccuracy_uom": "ElevatedPoint > verticalAccuracy > uom",
}


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def namespace_uri(tag: str) -> str:
    return tag[1:].split("}", 1)[0] if tag.startswith("{") else ""


def detect_aixm_namespaces(tree: ET.ElementTree) -> tuple[str, str]:
    """Return the AIXM data and message namespaces used by an input document."""
    root = tree.getroot()
    message_ns = ""
    for element in root.iter():
        if local_name(element.tag) != "hasMember":
            continue
        candidate = namespace_uri(element.tag)
        if candidate.startswith("http://www.aixm.aero/schema/"):
            message_ns = candidate
            break
    if not message_ns:
        message_ns = namespace_uri(root.tag)
    if not message_ns.startswith("http://www.aixm.aero/schema/"):
        raise ValueError(f"Unrecognised AIXM namespace: {message_ns or root.tag}")
    return message_ns.removesuffix("/message"), message_ns


def scalar_text(element: ET.Element) -> str | None:
    value = "".join(element.itertext()).strip()
    return value or None


def reference_value(value: str) -> str:
    value = value.removeprefix("urn:uuid:").removeprefix("#")
    return value.removeprefix("uuid.")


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
        "isPartOf": "VerticalStructure > identifier",
    }
    special_suffixes = {
        "startValidity": "validTime > TimePeriod > beginPosition",
        "endValidity": "validTime > TimePeriod > endPosition",
        "startEntityLifetime": "featureLifetime > TimePeriod > beginPosition",
        "endEntityLifetime": "featureLifetime > TimePeriod > endPosition",
        "activation_activity": "activation > activity",
        "upperLimit_specialHeightValue": "AirspaceVolume > upperLimit",
        "lowerLimit_specialHeightValue": "AirspaceVolume > lowerLimit",
        "upperLimit_verticalReference": "AirspaceVolume > upperLimitReference",
        "lowerLimit_verticalReference": "AirspaceVolume > lowerLimitReference",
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
        if feature_type == "Airspace" and path.endswith(" > designatorICAO"):
            destination = (
                "locationIndicatorICAO"
                if "locationIndicatorICAO" in columns
                else None
            )
        # sequenceNumber lives on whichever timeSlice arrives in the AIXM
        # feature (AirspaceTimeSlice, ObstacleTimeSlice, ...), so match by the
        # field name rather than hardcoding one feature/timeSlice type.
        if path.endswith(" > sequenceNumber"):
            destination = "lastRevision" if "lastRevision" in columns else None
        if feature_type == "VisualGlideSlopeIndicator" and path.endswith(" > slopeAngle"):
            destination = "slopeAngle_value"
        if feature_type == "Runway":
            for measurement in ("lengthStrip", "nominalLength", "nominalWidth", "widthStrip", "widthShoulder"):
                if path.endswith(f" > {measurement}"):
                    destination = f"{measurement}_value"
        if feature_type == "VerticalStructure":
            for measurement in ("length", "width", "radius"):
                if path.endswith(f" > {measurement}"):
                    destination = (
                        f"{measurement}_value"
                        if f"{measurement}_value" in columns
                        else None
                    )
                if path.endswith(f" > {measurement} > uom"):
                    destination = (
                        f"{measurement}_uom"
                        if f"{measurement}_uom" in columns
                        else None
                    )
        if feature_type in {"ApronElement", "Runway", "RunwayElement"}:
            for surface_field in (
                "classLCN",
                "classPCN",
                "classPCR",
                "composition",
                "evaluationMethodPCN",
                "maxTyrePressurePCN",
                "pavementSubgradePCN",
                "pavementTypePCN",
                "pavementTypePCR",
                "preparation",
                "surfaceCondition",
            ):
                if path.endswith(f" > SurfaceCharacteristics > {surface_field}"):
                    column = f"surfaceProperties_{surface_field}"
                    destination = column if column in columns else None
        if feature_type == "RunwayDirection" and path.endswith(" > elevationTDZ"):
            destination = "touchDownZoneElevation_value"
        if feature_type == "RunwayDirection" and path.endswith(" > elevationTDZ > uom"):
            destination = "touchDownZoneElevation_uom"
        if feature_type == "RunwayDirection" and path.endswith(" > slopeTDZ"):
            destination = "touchDownZoneSlope"
        if feature_type == "RunwayDirectionLightSystem" and path.endswith(" > position"):
            destination = "category"
        if feature_type == "RunwayDirectionLightSystem" and path.endswith(
            " > associatedRunwayDirection"
        ):
            destination = (
                "associatedRunwayDirection"
                if "associatedRunwayDirection" in columns
                else None
            )
        if feature_type == "VisualGlideSlopeIndicator" and path.endswith(
            " > runwayDirection"
        ):
            destination = (
                "associatedRunwayDirection"
                if "associatedRunwayDirection" in columns
                else None
            )
        if feature_type == "RunwayElement" and path.endswith(" > associatedRunway"):
            destination = next(
                (
                    column
                    for column in ("associatedRunway", "associatedRunway_identifier")
                    if column in columns
                ),
                None,
            )
        if feature_type == "RunwayMarking" and path.endswith(
            " > RunwayMarkingTimeSlice > markingLocation"
        ):
            destination = (
                "runwayMarkingType" if "runwayMarkingType" in columns else None
            )
        if feature_type == "RunwayMarking" and path.endswith(" > markedRunway"):
            destination = (
                "markedRunway_designator"
                if "markedRunway_designator" in columns
                else None
            )
        if feature_type == "RunwayMarking" and path.endswith(" > markingICAOStandard"):
            destination = (
                "isMarkingICAOStandard"
                if "isMarkingICAOStandard" in columns
                else None
            )
        if feature_type == "RunwayCentrelinePoint" and (
            path.endswith(" > onRunway") or path.endswith(" > isLocatedOn")
        ):
            destination = (
                "onRunway_identifier" if "onRunway_identifier" in columns else None
            )
        if feature_type == "RunwayCentrelinePoint" and path.endswith(" > role"):
            if values.get("role") in {"THR", "DISTHR", "START_RUN"}:
                destination = "usage"
            else:
                destination = None
        if feature_type == "ApronElement" and path.endswith(" > associatedApron"):
            destination = (
                "associatedApron_identifier"
                if "associatedApron_identifier" in columns
                else None
            )
        if feature_type == "ApronElement":
            for measurement in ("length", "width"):
                if path.endswith(f" > {measurement}"):
                    destination = (
                        f"{measurement}_value"
                        if f"{measurement}_value" in columns
                        else None
                    )
            apron_availability_destinations = {
                "groundPowerAvailability": "isGroundPowerAvailable",
                "dockingAvailability": "isDockingAvailable",
                "towingAvailability": "isTowingAvailable",
            }
            for source_field, destination_field in apron_availability_destinations.items():
                if path.endswith(f" > {source_field}"):
                    destination = (
                        destination_field
                        if destination_field in columns
                        else None
                    )
        for container in ("ElevatedPoint", "ElevatedSurface", "ElevatedCurve"):
            for measurement in (
                "elevation",
                "geoidUndulation",
                "horizontalAccuracy",
                "verticalAccuracy",
            ):
                if path.endswith(f" > {container} > {measurement}"):
                    if (
                        feature_type == "VerticalStructurePart"
                        and measurement == "elevation"
                    ):
                        destination = (
                            "topElevation_value"
                            if "topElevation_value" in columns
                            else None
                        )
                    else:
                        destination = (
                            f"{measurement}_value"
                            if f"{measurement}_value" in columns
                            else None
                        )
                if path.endswith(f" > {container} > {measurement} > uom"):
                    if (
                        feature_type == "VerticalStructurePart"
                        and measurement == "elevation"
                    ):
                        destination = (
                            "topElevation_uom"
                            if "topElevation_uom" in columns
                            else None
                        )
                    else:
                        destination = (
                            f"{measurement}_uom"
                            if f"{measurement}_uom" in columns
                            else None
                        )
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
            elif field == "service" and feature_type == "Unit":
                source_path = SERVICE_CALLSIGN_SOURCE
            elif field == "frequencies" and feature_type in AIRSPACE_SERVICE_TYPES:
                radio_paths = [
                    path
                    for path in paths
                    if path.endswith(" > radioCommunication")
                ]
                source_path = (
                    f"{radio_paths[0]} + "
                    "RadioCommunicationChannel > frequencyTransmission "
                    "+ frequencyReception"
                    if radio_paths
                    else (
                        f"{feature_type} > timeSlice > {feature_type}TimeSlice"
                        " > radioCommunication > RadioCommunicationChannel"
                        " > frequencyTransmission + frequencyReception"
                    )
                )
            elif field == "unitName" and feature_type in AIRSPACE_SERVICE_TYPES:
                source_path = (
                    f"{feature_type} > timeSlice > {feature_type}TimeSlice"
                    " > serviceProvider > Unit > name"
                )
            elif field == "serviceType" and feature_type in AIRSPACE_SERVICE_TYPES:
                source_path = f"{feature_type} (AIXM feature type)"
            elif field == "timesheet":
                if feature_type == "Unit":
                    container = "UnitAvailability"
                    fallback = (
                        "availability > UnitAvailability > timeInterval > Timesheet"
                    )
                elif feature_type in AIRSPACE_SERVICE_TYPES:
                    container = "ServiceOperationalStatus"
                    fallback = (
                        f"{feature_type} > timeSlice > {feature_type}TimeSlice"
                        " > availability > ServiceOperationalStatus"
                        " > timeInterval > Timesheet"
                    )
                else:
                    container = "AirspaceActivation"
                    fallback = (
                        "activation > AirspaceActivation > timeInterval > Timesheet"
                    )
                timesheet_paths = [
                    path
                    for path in paths
                    if f" > {container} > timeInterval > Timesheet" in f" > {path}"
                    and " > class > " not in f" > {path} > "
                ]
                if feature_type in AIRSPACE_SERVICE_TYPES:
                    source_path = timesheet_paths[0] if timesheet_paths else fallback
                else:
                    source_path = (
                        " > ".join(timesheet_paths[0].split(" > ")[:-1])
                        if timesheet_paths
                        else fallback
                    )
            elif field == "activation_notes":
                activation_paths = [
                    path
                    for path in paths
                    if path.endswith(" > AirspaceActivation > activity")
                    or path.endswith(" > AirspaceActivation > status")
                ]
                source_path = (
                    f"{activation_paths[0].rsplit(' > ', 1)[0]} > activity + status"
                    if activation_paths
                    else "activation > AirspaceActivation > activity + status"
                )
            elif field == "activation_activity":
                activity_paths = [
                    path
                    for path in paths
                    if path.endswith(" > AirspaceActivation > activity")
                ]
                source_path = (
                    activity_paths[0].replace(
                        " > timeSlice > timeSlice > ",
                        " > timeSlice > ",
                    )
                    if activity_paths
                    else "Airspace > timeSlice > AirspaceTimeSlice"
                    " > activation > AirspaceActivation > activity"
                )
            elif field == "activation_pointOfContact":
                user_paths = [
                    path
                    for path in paths
                    if path.endswith(" > AirspaceActivation > user")
                ]
                source_path = (
                    user_paths[0]
                    if user_paths
                    else "activation > AirspaceActivation > user"
                )
            elif field == "apronElementLocation" and feature_type == "AircraftStand":
                apron_paths = [path for path in paths if path.endswith(" > apronLocation")]
                source_path = (
                    f"{apron_paths[0]} > ApronElement"
                    if apron_paths
                    else APRON_LOCATION_SOURCE_PATH
                )
            elif field == "classification" and feature_type == "Airspace":
                classification_paths = [
                    path
                    for path in paths
                    if path.endswith(" > AirspaceLayerClass > classification")
                ]
                source_path = (
                    classification_paths[0]
                    if classification_paths
                    else "Airspace > timeSlice > AirspaceTimeSlice"
                    " > class > AirspaceLayerClass > classification"
                )
            elif field == "Services" and feature_type == "Airspace":
                source_path = (
                    "AirTrafficControlService | SearchRescueService | "
                    "AirTrafficManagementService | InformationService"
                    " > timeSlice > *ServiceTimeSlice > clientAirspace"
                )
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


class MigrationReport:
    """Collects import statistics, attribute lineage and per-feature details."""

    def __init__(self, xml: Path, output: Path, schemas: Path, agfs_version: str) -> None:
        self.xml = xml
        self.output = output
        self.schemas = schemas
        self.agfs_version = agfs_version
        self.generated = datetime.now().astimezone().isoformat(timespec="seconds")
        self.imported: dict[str, int] = {}
        self.aixm_counts: dict[str, int] = {}
        self.pairs: dict[tuple[str, str], int] = {}
        self.skipped: dict[str, int] = {}
        # (AIXM type, AGFS table, AIXM path, AGFS column) -> occurrence/value stats.
        self.mappings: dict[
            tuple[str, str, str, str | None], dict[str, object]
        ] = {}
        self.features: list[dict[str, object]] = []
        self.columns: dict[str, list[str]] = {}
        self.reverse_row_counts: dict[str, int] = {}
        self.reverse_empty_attributes: dict[str, list[str]] = {}
        self.geo_border_refs: dict[str, int] = {}
        self.warnings: list[str] = []
        self.relationship_links: list[dict[str, object]] = []
        self.relationship_warnings: list[str] = []

    def set_context(
        self,
        available: set[str],
        geometries: dict[str, tuple[str, str, int]],
        geometry_index: AixmGeometryIndex,
        reverse_row_counts: dict[str, int],
        reverse_empty_attributes: dict[str, list[str]],
        columns: dict[str, set[str]],
    ) -> None:
        self.columns = {
            table: sorted(names - {"fid", "geom", geometries.get(table, ("geom",))[0]})
            for table, names in columns.items()
        }
        self.reverse_row_counts = reverse_row_counts
        self.reverse_empty_attributes = reverse_empty_attributes
        self.geo_border_refs = dict(geometry_index.geo_border_refs)
        self.warnings = sorted(
            set([*geometry_index.dataset.warnings, *geometry_index.warnings])
        )
        # Keep all schema-derived tables visible in the dashboard.
        for table in sorted(available):
            self.imported.setdefault(table, 0)

    def record_skip(self, feature_type: str, count: int = 1) -> None:
        self.skipped[feature_type] = self.skipped.get(feature_type, 0) + count

    def _record_mapping(
        self,
        aixm_type: str,
        table: str,
        values: dict[str, object],
        mapping: dict[str, str | None],
    ) -> list[dict[str, object]]:
        attributes: list[dict[str, object]] = []
        for source, destination in sorted(mapping.items()):
            value = values.get(destination) if destination else None
            text = None if value is None else str(value)
            key = (aixm_type, table, source, destination)
            stats = self.mappings.setdefault(key, {"count": 0, "values": {}})
            if destination is not None and text is not None:
                stats["count"] += 1
                seen = stats["values"]
                assert isinstance(seen, dict)
                seen[text] = seen.get(text, 0) + 1
            attributes.append({"from": source, "to": destination, "value": text})
        return attributes

    def record_feature(
        self,
        aixm_type: str,
        table: str,
        feature_id: str,
        values: dict[str, object],
        mapping: dict[str, str | None],
        geometry,
    ) -> None:
        self.imported[table] = self.imported.get(table, 0) + 1
        self.aixm_counts[aixm_type] = self.aixm_counts.get(aixm_type, 0) + 1
        self.pairs[(aixm_type, table)] = self.pairs.get((aixm_type, table), 0) + 1
        attributes = self._record_mapping(aixm_type, table, values, mapping)
        self.features.append(
            {
                "id": str(feature_id),
                "aixm": aixm_type,
                "agfs": table,
                "geometry": "Yes" if geometry is not None else "None",
                "attributes": attributes,
            }
        )

    def record_relationship(
        self,
        aixm_type: str,
        table: str,
        values: dict[str, object],
        mapping: dict[str, str | None],
    ) -> None:
        """Record an AIXM feature that feeds an AGFS reference, not a row."""
        self.aixm_counts[aixm_type] = self.aixm_counts.get(aixm_type, 0) + 1
        self.pairs[(aixm_type, table)] = self.pairs.get((aixm_type, table), 0) + 1
        self._record_mapping(aixm_type, table, values, mapping)

    def record_relationships(
        self,
        links: list[dict[str, object]],
        warnings: list[str],
    ) -> None:
        self.relationship_links = links
        self.relationship_warnings = list(dict.fromkeys(warnings))

    def to_payload(self) -> dict[str, object]:
        by_agfs: list[dict[str, object]] = []
        for table, total in sorted(self.imported.items()):
            sources = [
                {"type": aixm, "count": count}
                for (aixm, target), count in self.pairs.items()
                if target == table
            ]
            sources.sort(key=lambda item: (-item["count"], item["type"]))
            by_agfs.append({"type": table, "total": total, "sources": sources})

        by_aixm: list[dict[str, object]] = []
        for aixm, total in sorted(self.aixm_counts.items()):
            targets = [
                {"type": table, "count": count}
                for (source, table), count in self.pairs.items()
                if source == aixm
            ]
            targets.sort(key=lambda item: (-item["count"], item["type"]))
            by_aixm.append({"type": aixm, "total": total, "targets": targets})

        mappings: list[dict[str, object]] = []
        for (aixm, table), count in sorted(self.pairs.items()):
            mapped: list[dict[str, object]] = []
            unmapped: list[dict[str, object]] = []
            for (src_aixm, src_table, source, destination), stats in sorted(
                self.mappings.items(),
                key=lambda item: (
                    item[0][0], item[0][1], item[0][2], item[0][3] or ""
                ),
            ):
                if (src_aixm, src_table) != (aixm, table):
                    continue
                seen = stats["values"]
                assert isinstance(seen, dict)
                entry = {
                    "from": source,
                    "to": destination,
                    "count": stats["count"],
                    "distinct": len(seen),
                    "values": sorted(
                        ((str(value), uses) for value, uses in seen.items()),
                        key=lambda item: (-item[1], item[0]),
                    )[:8],
                }
                (mapped if destination else unmapped).append(entry)
            mapped.sort(key=lambda entry: (-entry["count"], entry["from"]))
            unmapped.sort(key=lambda entry: entry["from"])
            mapped_columns = {entry["to"] for entry in mapped}
            mappings.append(
                {
                    "aixm": aixm,
                    "agfs": table,
                    "features": count,
                    "mapped": mapped,
                    "unmapped": unmapped,
                    "columns": self.columns.get(table, []),
                    "unmappedColumns": [
                        column
                        for column in self.columns.get(table, [])
                        if column not in mapped_columns
                    ],
                }
            )

        return {
            "meta": {
                "generated": self.generated,
                "agfsVersion": self.agfs_version,
                "importerVersion": IMPORTER_VERSION,
                "importerLastUpdated": IMPORTER_LAST_UPDATED,
                "xml": str(self.xml),
                "schemas": str(self.schemas),
                "gpkg": str(self.output),
                "imported": len(self.features),
                "importedTables": len([count for count in self.imported.values() if count]),
                "aixmTypes": len(self.aixm_counts),
                "agfsTypes": len([c for c in self.imported.values() if c]),
                "skipped": sum(self.skipped.values()),
                "warnings": len(self.warnings),
                "relationshipLinks": len(self.relationship_links),
                "relationshipWarnings": len(self.relationship_warnings),
            },
            "byAgfs": by_agfs,
            "byAixm": by_aixm,
            "features": self.features,
            "mappings": mappings,
            "skipped": [
                {"type": name, "count": count}
                for name, count in sorted(self.skipped.items())
            ],
            "definedColumns": DEFINED_AGFS_MAPPINGS,
            "relationships": {
                "links": self.relationship_links,
                "warnings": self.relationship_warnings,
            },
            "audit": {
                "rows": [
                    {"table": table, "count": count}
                    for table, count in sorted(self.reverse_row_counts.items())
                ],
                "emptyAttributes": [
                    {"table": table, "attributes": attributes}
                    for table, attributes in sorted(
                        self.reverse_empty_attributes.items()
                    )
                    if attributes
                ],
            },
            "geometry": {
                "refs": [
                    {"href": href, "count": count}
                    for href, count in sorted(self.geo_border_refs.items())
                ],
                "warnings": self.warnings,
            },
        }


HTML_REPORT_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AIXM to AGFS migration dashboard</title>
<style>
  :root {
    --bg: #0b1220; --panel: #131e33; --panel-2: #18263f; --line: #2a3b58;
    --text: #e8eefb; --muted: #94a6c4; --accent: #4cc9f0; --good: #5dd39e;
    --warn: #ffb703; --bad: #ff6b81; --shadow: 0 12px 30px rgba(0,0,0,.28);
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text);
         font: 14px/1.5 "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }
  a { color: var(--accent); }
  .wrap { max-width: 1480px; margin: 0 auto; padding: 28px 24px 60px; }
  header.hero { background: linear-gradient(135deg,#15325c,#0d1830 60%,#20123f);
                border: 1px solid var(--line); border-radius: 16px; padding: 28px 32px;
                box-shadow: var(--shadow); }
  h1 { margin: 0 0 6px; font-size: 26px; letter-spacing: .3px; }
  h2 { font-size: 18px; margin: 0 0 14px; }
  h3 { font-size: 15px; margin: 18px 0 8px; color: var(--accent); }
  .sub { color: var(--muted); }
  .meta { margin-top: 14px; display: grid; gap: 6px; font-size: 13px; color: var(--muted); }
  .meta code { color: var(--text); }
  .cards { display: grid; grid-template-columns: repeat(auto-fit,minmax(175px,1fr));
           gap: 14px; margin: 22px 0; }
  .card { background: var(--panel); border: 1px solid var(--line); border-radius: 12px;
          padding: 16px 18px; }
  .card .value { font-size: 30px; font-weight: 700; }
  .card .label { color: var(--muted); font-size: 12px; text-transform: uppercase;
                 letter-spacing: .08em; }
  .card.good .value { color: var(--good); }
  .card.warn .value { color: var(--warn); }
  section.panel { background: var(--panel); border: 1px solid var(--line);
                  border-radius: 14px; padding: 20px 22px; margin-bottom: 20px;
                  box-shadow: var(--shadow); }
  .table-wrap { overflow: auto; max-height: 560px; border: 1px solid var(--line);
                border-radius: 10px; }
  table { border-collapse: collapse; width: 100%; font-size: 13px; }
  th, td { padding: 9px 11px; text-align: left; border-bottom: 1px solid var(--line);
           vertical-align: top; }
  thead th { position: sticky; top: 0; background: var(--panel-2); z-index: 1;
             white-space: nowrap; }
  tbody tr:hover { background: rgba(76,201,240,.07); }
  tbody tr[data-feature] { cursor: pointer; }
  td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
  .chip { border: 1px solid #3b6ea5; background: #1b3a5c; color: #cfeaff;
          border-radius: 999px; padding: 3px 10px; margin: 2px 4px 2px 0;
          cursor: pointer; font-size: 12px; }
  .chip:hover { background: #24527d; }
  .link-btn { border: 0; background: transparent; color: var(--accent); cursor: pointer;
              padding: 0; font: inherit; text-align: left; text-decoration: underline;
              text-underline-offset: 2px; }
  .link-btn:hover { color: #8be3ff; }
  .btn { border: 1px solid var(--line); background: var(--panel-2); color: var(--text);
         border-radius: 8px; padding: 6px 12px; cursor: pointer; font-size: 13px; }
  .btn:hover { border-color: var(--accent); }
  .tabs { display: flex; gap: 8px; margin: 12px 0; }
  .tab { border: 1px solid var(--line); background: transparent; color: var(--muted);
         border-radius: 8px; padding: 7px 13px; cursor: pointer; }
  .tab.active { background: #1b3a5c; color: #cfeaff; border-color: #3b6ea5; }
  input.search { width: min(420px,100%); background: #0e1729; color: var(--text);
                 border: 1px solid var(--line); border-radius: 8px;
                 padding: 9px 12px; margin-bottom: 12px; }
  .muted { color: var(--muted); }
  .pill { display: inline-block; border-radius: 999px; padding: 2px 9px; font-size: 11px;
          font-weight: 600; }
  .pill.ok { background: rgba(93,211,158,.16); color: var(--good); }
  .pill.no { background: rgba(255,107,129,.16); color: var(--bad); }
  .pill.warn { background: rgba(255,183,3,.16); color: var(--warn); }
  .pill.neutral { background: rgba(148,166,196,.16); color: var(--muted); }
  tr.unmapped-row td { color: var(--bad); background: rgba(255,107,129,.07); }
  tr.defined-row td { color: var(--warn); background: rgba(255,183,3,.06); }
  tr.unmapped-row td:first-child, tr.defined-row td:first-child { font-weight: 700; }
  .hidden { display: none !important; }
  .modal { position: fixed; inset: 0; background: rgba(4,8,16,.78); display: flex;
           align-items: center; justify-content: center; padding: 24px; z-index: 10; }
  .dialog { background: var(--panel); border: 1px solid var(--line); border-radius: 14px;
            width: min(1160px, 100%); max-height: 88vh; overflow: auto; padding: 22px 24px;
            box-shadow: var(--shadow); }
  .dialog-head { display: flex; justify-content: space-between; align-items: start; gap: 16px; }
  .dialog-head h2 { word-break: break-word; }
  .close { font-size: 22px; line-height: 1; border: 0; background: transparent;
           color: var(--muted); cursor: pointer; }
  .meta-grid { display: grid; grid-template-columns: repeat(auto-fit,minmax(160px,1fr));
               gap: 10px; margin: 12px 0; }
  .meta-grid div { background: var(--panel-2); border: 1px solid var(--line);
                   border-radius: 8px; padding: 8px 11px; }
  .meta-grid span { display: block; color: var(--muted); font-size: 11px;
                    text-transform: uppercase; letter-spacing: .06em; }
  ul.tight { margin: 6px 0; padding-left: 20px; }
  footer { color: var(--muted); text-align: center; font-size: 12px; padding: 10px; }
  @media (max-width: 720px) { .wrap { padding: 14px; } header.hero { padding: 20px; } }
</style>
</head>
<body>
<div class="wrap">
  <header class="hero">
    <h1>AIXM &rarr; AGFS migration dashboard</h1>
    <div class="sub">Feature import counts, bidirectional type/attribute mapping and per-feature drill-down.</div>
    <div class="meta">
      <div>AGFS version: <code id="meta-agfs-version"></code></div>
      <div>Importer version: <code id="meta-importer-version"></code></div>
      <div>Importer last updated: <code id="meta-importer-last-updated"></code></div>
      <div>Source: <code id="meta-xml"></code></div>
      <div>AGFS schemas: <code id="meta-schemas"></code></div>
      <div>GeoPackage: <code id="meta-gpkg"></code></div>
      <div>Generated: <code id="meta-generated"></code></div>
    </div>
  </header>

  <div class="cards" id="cards"></div>

  <section class="panel">
    <h2>Imported features by AGFS type (where they came from)</h2>
    <p class="muted">Click an AGFS type to see its fields and where they came from in AIXM.</p>
    <div class="table-wrap"><table id="by-agfs"></table></div>
  </section>

  <section class="panel">
    <h2>Imported features by AIXM type (where they were mapped)</h2>
    <p class="muted">Click an AIXM type to see its attributes and where they were mapped in AGFS.</p>
    <div class="table-wrap"><table id="by-aixm"></table></div>
  </section>

  <section class="panel">
    <h2>Feature drill-down</h2>
    <p class="muted">Search by feature ID, AIXM type or AGFS type, then click a row to see every mapped attribute in both directions.</p>
    <input id="feature-search" class="search" type="search" placeholder="Search features...">
    <div class="table-wrap"><table id="features-table"></table></div>
  </section>

  <section class="panel">
    <h2>Attribute mapping (aggregate)</h2>
    <p class="muted">Occurrences and distinct values are counted over imported features. Unmapped AIXM fields and AGFS attributes are listed too.</p>
    <div class="table-wrap"><table id="mappings-table"></table></div>
  </section>

  <section class="panel">
    <h2>AIXM relationships applied to AGFS</h2>
    <p class="muted">ATM service features associated with an airspace through clientAirspace are stored in the AGFS ATMService collection and referenced by the airspace Services array.</p>
    <div id="relationships"></div>
  </section>

  <section class="panel">
    <h2>GeoPackage reverse audit</h2>
    <div id="audit"></div>
  </section>

  <section class="panel">
    <h2>Skipped AIXM features</h2>
    <div id="skipped"></div>
  </section>

  <section class="panel">
    <h2>Geometry resolution notes</h2>
    <div id="geometry"></div>
  </section>

  <footer>Self-contained HTML report &mdash; no external assets required.</footer>
</div>

<div class="modal hidden" id="modal">
  <div class="dialog">
    <div class="dialog-head">
      <h2 id="modal-title"></h2>
      <button class="close" type="button" title="Close" onclick="closeModal()">&times;</button>
    </div>
    <div id="modal-body"></div>
  </div>
</div>

<script id="report-data" type="application/json">__DATA__</script>
<script>
"use strict";
const data = JSON.parse(document.getElementById("report-data").textContent);
const $ = (selector) => document.querySelector(selector);
const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, (ch) =>
  ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch]));
const number = (value) => Number(value || 0).toLocaleString();
const empty = (rows, label) => rows.length
  ? "" : '<p class="muted">' + escapeHtml(label) + "</p>";

$("#meta-agfs-version").textContent = data.meta.agfsVersion || "";
$("#meta-importer-version").textContent = data.meta.importerVersion || "";
$("#meta-importer-last-updated").textContent = data.meta.importerLastUpdated || "";
$("#meta-xml").textContent = data.meta.xml;
$("#meta-schemas").textContent = data.meta.schemas || "";
$("#meta-gpkg").textContent = data.meta.gpkg;
$("#meta-generated").textContent = data.meta.generated;

$("#cards").innerHTML = [
  ["Imported features", data.meta.imported, "good"],
  ["AGFS types used", data.meta.agfsTypes, ""],
  ["AIXM source types", data.meta.aixmTypes, ""],
  ["Skipped features", data.meta.skipped, data.meta.skipped ? "warn" : ""],
  ["Geometry warnings", data.meta.warnings, data.meta.warnings ? "warn" : ""],
  ["Relationship warnings", data.meta.relationshipWarnings, data.meta.relationshipWarnings ? "warn" : ""],
].map(([label, value, tone]) =>
  '<div class="card ' + tone + '"><div class="value">' + number(value) +
  '</div><div class="label">' + escapeHtml(label) + "</div></div>").join("");

$("#by-agfs").innerHTML =
  "<thead><tr><th>AGFS type</th><th class='num'>Features</th><th>Imported from AIXM</th></tr></thead><tbody>" +
  (data.byAgfs.map((row) => {
    const label = "<strong>" + escapeHtml(row.type) + "</strong>";
    const cell = row.sources.length
      ? '<button class="link-btn" data-mapping data-agfs="' + escapeHtml(row.type) +
        '" data-dir="reverse">' + label + "</button>"
      : label;
    return "<tr><td>" + cell + "</td><td class='num'>" +
      number(row.total) + "</td><td>" + row.sources.map((source) =>
        '<button class="chip" data-mapping data-aixm="' + escapeHtml(source.type) +
        '" data-agfs="' + escapeHtml(row.type) + '" data-dir="forward">' + escapeHtml(source.type) +
        ": " + number(source.count) + "</button>").join("") + "</td></tr>";
  }).join("") || '<tr><td colspan="3" class="muted">None</td></tr>') + "</tbody>";

$("#by-aixm").innerHTML =
  "<thead><tr><th>AIXM type</th><th class='num'>Features</th><th>Mapped to AGFS</th></tr></thead><tbody>" +
  (data.byAixm.map((row) => {
    const primary = row.targets[0];
    const label = "<strong>" + escapeHtml(row.type) + "</strong>";
    const cell = primary
      ? '<button class="link-btn" data-mapping data-aixm="' + escapeHtml(row.type) +
        '" data-agfs="' + escapeHtml(primary.type) + '" data-dir="forward">' + label + "</button>"
      : label;
    return "<tr><td>" + cell + "</td><td class='num'>" +
      number(row.total) + "</td><td>" + row.targets.map((target) =>
        '<button class="chip" data-mapping data-aixm="' + escapeHtml(row.type) +
        '" data-agfs="' + escapeHtml(target.type) + '" data-dir="forward">' + escapeHtml(target.type) +
        ": " + number(target.count) + "</button>").join("") + "</td></tr>";
  }).join("") || '<tr><td colspan="3" class="muted">None</td></tr>') + "</tbody>";

const definedColumns = data.definedColumns || {};
const globallyMappedColumns = new Set([
  ...data.mappings.flatMap((item) => item.mapped.map((entry) => entry.to).filter(Boolean)),
  ...Object.keys(definedColumns),
]);
const isDefinedMapping = (column) => globallyMappedColumns.has(column);
const expectedPath = (column, aixmType) => {
  let path = definedColumns[column];
  if (path && typeof path === "object") {
    path = path[aixmType] || Object.values(path)[0] || null;
  }
  if (typeof path !== "string") return null;
  path = path.replace(/<Feature>/g, aixmType || "Feature");
  if (path.includes("<TimeSlice>")) {
    path = path.replace(/<TimeSlice>/g, (aixmType || "Feature") + "TimeSlice");
  }
  return path;
};

function unmappedLabel(column) {
  return globallyMappedColumns.has(column)
    ? "no AIXM source in this pair"
    : "not mapped to AIXM";
}

function featureColumnRows(feature) {
  const mapping = data.mappings.find((item) =>
    item.aixm === feature.aixm && item.agfs === feature.agfs);
  return (mapping ? mapping.columns : []).map((column) => {
    const entries = feature.attributes.filter((item) =>
      item.to === column && item.value !== null && item.value !== undefined);
    const sources = mapping ? mapping.mapped.filter((item) => item.to === column) : [];
    const count = sources.reduce((sum, item) => sum + (item.count || 0), 0);
    return {
      to: column,
      from: entries.map((item) => item.from).join(" | ") ||
        sources.map((item) => item.from).join(" | ") || null,
      value: entries.map((item) => item.value).join(" | ") || null,
      count: count,
      mapped: sources.length > 0 || isDefinedMapping(column),
      noAixmData: count === 0,
      expected: expectedPath(column, feature.aixm),
      hasValue: entries.length > 0,
    };
  });
}

function attributeRows(attributes, feature, reverse) {
  const mapping = data.mappings.find((item) =>
    item.aixm === feature.aixm && item.agfs === feature.agfs);
  const rows = (reverse ? featureColumnRows(feature) : attributes.map((item) => {
    const uses = item.to && mapping
      ? (mapping.mapped.find((entry) => entry.from === item.from && entry.to === item.to) || {}).count || 0
      : 0;
    return {
      from: item.from, to: item.to, value: item.value, count: uses,
      mapped: item.to !== null && item.to !== undefined,
      hasValue: item.value !== null && item.value !== undefined,
    };
  })).sort((a, b) => reverse
    ? String(a.to).localeCompare(String(b.to)) || String(a.from || "").localeCompare(String(b.from || ""))
    : String(a.from).localeCompare(String(b.from)));
  const head = reverse
    ? "<th>#</th><th>AGFS attribute</th><th>AIXM path</th><th>Value</th><th class='num'>Values mapped</th><th>Status</th>"
    : "<th>#</th><th>AIXM path</th><th>AGFS attribute</th><th>Value</th><th class='num'>Values mapped</th><th>Status</th>";
  const body = rows.map((row, index) => {
    const unmapped = reverse && !row.mapped;
    const noData = reverse && row.mapped && row.noAixmData;
    const status = reverse
      ? (unmapped ? unmappedLabel(row.to)
        : (noData ? "defined, no AIXM data"
          : (row.hasValue ? "mapped" : "no value for this feature")))
      : (row.mapped ? "mapped" : "unmapped");
    const tone = unmapped ? "no" : (noData ? "warn"
      : (status === "mapped" ? "ok" : "neutral"));
    const aixmCell = row.from
      ? escapeHtml(row.from)
      : (row.expected
        ? "<em title='Expected AIXM mapping'>" + escapeHtml(row.expected) + " (expected)</em>"
        : "—");
    const cells = reverse
      ? [escapeHtml(row.to), aixmCell]
      : [escapeHtml(row.from), escapeHtml(row.to || "—")];
    const rowClass = unmapped ? " class='unmapped-row'"
      : (noData ? " class='defined-row'" : "");
    return "<tr" + rowClass + "><td class='num'>" + (index + 1) +
      "</td><td>" + cells[0] + "</td><td>" + cells[1] + "</td><td>" +
      escapeHtml(row.value || "—") + "</td><td class='num'>" + number(row.count) +
      "</td><td><span class='pill " + tone + "'>" + escapeHtml(status) + "</span></td></tr>";
  }).join("");
  return "<div class='table-wrap'><table><thead><tr>" + head +
    "</tr></thead><tbody>" + (body || '<tr><td colspan="6" class="muted">None</td></tr>') +
    "</tbody></table></div>";
}

function showFeature(index) {
  const feature = data.features[index];
  if (!feature) return;
  const info = [
    ["AIXM type", feature.aixm], ["AGFS type", feature.agfs],
    ["Geometry", feature.geometry], ["Attributes", feature.attributes.length],
  ].map(([label, value]) => "<div><span>" + label + "</span>" + escapeHtml(value) + "</div>").join("");
  $("#modal-body").innerHTML = "<div class='meta-grid'>" + info + "</div>" +
    "<div class='tabs'><button class='tab active' data-dir='forward'>AIXM &rarr; AGFS</button>" +
    "<button class='tab' data-dir='reverse'>AGFS &rarr; AIXM</button></div>" +
    "<div data-panel='forward'>" + attributeRows(feature.attributes, feature, false) + "</div>" +
    "<div data-panel='reverse' class='hidden'>" + attributeRows(feature.attributes, feature, true) + "</div>";
  openModal("Feature " + feature.id);
}

function aggregateColumnRows(mapping, populatedOnly) {
  const grouped = new Map();
  mapping.mapped.forEach((entry) => {
    if (!entry.to || (populatedOnly && !entry.count)) return;
    const key = entry.to;
    const fromPath = fullAixmPath(entry.from, mapping.aixm);
    if (!grouped.has(key)) {
      grouped.set(key, {
        to: entry.to,
        froms: new Set(),
        valueCounts: {},
        count: 0,
        mapped: true,
        expected: null,
      });
    }
    const g = grouped.get(key);
    if (fromPath) g.froms.add(fromPath);
    (entry.values || []).forEach(([value, uses]) => {
      g.valueCounts[value] = (g.valueCounts[value] || 0) + (uses || 0);
    });
    g.count += entry.count || 0;
  });
  if (!populatedOnly) {
    mapping.columns.forEach((column) => {
      if (grouped.has(column)) return;
      grouped.set(column, {
        to: column,
        froms: new Set(),
        valueCounts: {},
        count: 0,
        mapped: false,
        expected: expectedPath(column, mapping.aixm),
      });
    });
  }
  const rows = [];
  grouped.forEach((g) => {
    const values = Object.entries(g.valueCounts)
      .sort((a, b) => b[1] - a[1] || String(a[0]).localeCompare(String(b[0])))
      .slice(0, 8);
    const from = [...g.froms].join(" | ") || null;
    rows.push({
      to: g.to,
      from: from,
      count: g.count,
      distinct: Object.keys(g.valueCounts).length,
      values: values,
      mapped: !!from || g.count > 0 || !!g.expected,
      noAixmData: g.count === 0 && !!g.expected,
      expected: null,
    });
  });
  return rows;
}

function fullAixmPath(path, aixmType) {
  if (!path) return null;
  // Paths that already contain a timeSlice are fully qualified from the AIXM
  // feature root (possibly a different feature that supplies the value).
  if (path.includes(" > timeSlice > ")) return path;
  if (path.startsWith(aixmType + " > ") || path === aixmType) return path;
  return aixmType + " > " + path;
}

function mappingTable(mapping, reverse) {
  const rows = reverse
    ? aggregateColumnRows(mapping, false).sort((a, b) => String(a.to).localeCompare(String(b.to)))
    : [
        ...aggregateColumnRows(mapping, true),
        ...mapping.unmapped.map((entry) => ({
          ...entry,
          from: fullAixmPath(entry.from, mapping.aixm),
          to: null,
          mapped: false,
          noAixmData: false,
        })),
      ].sort((a, b) => String(a.from || "").localeCompare(String(b.from || "")) || String(a.to || "").localeCompare(String(b.to || "")));
  const head = reverse
    ? "<th>#</th><th>AGFS attribute</th><th>AIXM path</th><th class='num'>Values mapped</th><th class='num'>Distinct values</th><th>Top values</th><th>Status</th>"
    : "<th>#</th><th>AIXM path</th><th>AGFS feature</th><th>AGFS attribute</th><th class='num'>Values mapped</th><th class='num'>Distinct values</th><th>Top values</th><th>Status</th>";
  const body = rows.map((entry, index) => {
    const values = (entry.values || []).map(([value, count]) =>
      escapeHtml(value) + " (" + number(count) + ")").join(", ") || "—";
    const unmapped = reverse ? !entry.mapped : !entry.to;
    const noData = reverse && entry.mapped && entry.noAixmData;
    const rawPath = fullAixmPath(entry.from || entry.expected, mapping.aixm);
    const aixmCell = rawPath ? escapeHtml(rawPath) : "—";
    const statusLabel = unmapped
      ? (reverse ? unmappedLabel(entry.to) : "unmapped")
      : (noData ? "defined, no AIXM data" : "mapped");
    const tone = unmapped ? "no" : (noData ? "warn" : "ok");
    const status = "<td><span class='pill " + tone + "'>" + escapeHtml(statusLabel) + "</span></td>";
    const rowClass = unmapped ? " class='unmapped-row'" : (noData ? " class='defined-row'" : "");
    const cells = reverse
      ? [escapeHtml(entry.to), aixmCell]
      : [escapeHtml(rawPath || entry.from || "—"), escapeHtml(mapping.agfs), unmapped ? "—" : escapeHtml(entry.to)];
    return "<tr" + rowClass + "><td class='num'>" + (index + 1) +
      "</td><td>" + cells.join("</td><td>") + "</td><td class='num'>" +
      number(entry.count) + "</td><td class='num'>" + number(entry.distinct) +
      "</td><td>" + values + "</td>" + status + "</tr>";
  }).join("");
  const colspan = reverse ? 7 : 8;
  return "<div class='table-wrap'><table><thead><tr>" + head +
    "</tr></thead><tbody>" + (body || '<tr><td colspan="' + colspan +
    '" class="muted">None</td></tr>') + "</tbody></table></div>";
}

function showMapping(aixm, agfs, dir) {
  const reverse = dir === "reverse";
  const onlyDir = dir === "forward" || dir === "reverse";

  if (reverse && !aixm && agfs) {
    const mappings = data.mappings.filter((item) => item.agfs === agfs);
    const aixmTypes = [...new Set(mappings.map((item) => item.aixm))].sort();
    const info = [
      ["AGFS type", agfs],
      ["AIXM types", aixmTypes.join(", ") || "—"],
      ["Features", mappings.reduce((sum, item) => sum + (item.features || 0), 0)],
    ].map(([label, value]) => "<div><span>" + label + "</span>" + escapeHtml(value) + "</div>").join("");
    const byAttr = new Map();
    mappings.forEach((mapping) => {
      aggregateColumnRows(mapping, false).forEach((row) => {
        if (!byAttr.has(row.to)) {
          byAttr.set(row.to, {
            ...row,
            froms: new Set(row.from ? row.from.split(" | ") : []),
            valueCounts: {},
            hasExpected: !!row.noAixmData,
          });
        }
        const g = byAttr.get(row.to);
        if (row.from) row.from.split(" | ").forEach((p) => g.froms.add(p));
        (row.values || []).forEach(([value, uses]) => {
          g.valueCounts[value] = (g.valueCounts[value] || 0) + (uses || 0);
        });
        g.count += row.count || 0;
        g.hasExpected = g.hasExpected || !!row.noAixmData;
      });
    });
    const rows = [...byAttr.values()].map((g) => {
      const values = Object.entries(g.valueCounts)
        .sort((a, b) => b[1] - a[1] || String(a[0]).localeCompare(String(b[0])))
        .slice(0, 8);
      return {
        to: g.to,
        from: [...g.froms].join(" | ") || null,
        count: g.count,
        distinct: Object.keys(g.valueCounts).length,
        values,
        mapped: g.froms.size > 0 || g.count > 0 || g.hasExpected,
        noAixmData: g.count === 0 && g.hasExpected,
      };
    }).sort((a, b) => String(a.to).localeCompare(String(b.to)));
    const body = rows.map((entry, index) => {
      const values = (entry.values || []).map(([value, count]) =>
        escapeHtml(value) + " (" + number(count) + ")").join(", ") || "—";
      const unmapped = !entry.mapped;
      const noData = entry.mapped && entry.noAixmData;
      const statusLabel = unmapped ? unmappedLabel(entry.to) : (noData ? "defined, no AIXM data" : "mapped");
      const tone = unmapped ? "no" : (noData ? "warn" : "ok");
      return "<tr" + (unmapped ? " class='unmapped-row'" : (noData ? " class='defined-row'" : "")) +
        "><td class='num'>" + (index + 1) + "</td><td>" + escapeHtml(entry.to) +
        "</td><td>" + (entry.from ? escapeHtml(entry.from) : "—") +
        "</td><td class='num'>" + number(entry.count) + "</td><td class='num'>" + number(entry.distinct) +
        "</td><td>" + values + "</td><td><span class='pill " + tone + "'>" + escapeHtml(statusLabel) + "</span></td></tr>";
    }).join("");
    const table = "<div class='table-wrap'><table><thead><tr>" +
      "<th>#</th><th>AGFS attribute</th><th>AIXM path</th><th class='num'>Values mapped</th><th class='num'>Distinct values</th><th>Top values</th><th>Status</th>" +
      "</tr></thead><tbody>" + (body || '<tr><td colspan="7" class="muted">None</td></tr>') + "</tbody></table></div>";
    $("#modal-body").innerHTML = "<div class='meta-grid'>" + info + "</div>" + table;
    openModal("Mapping AGFS from AIXM");
    return;
  }

  const mapping = data.mappings.find((item) => item.aixm === aixm && item.agfs === agfs);
  if (!mapping) return;
  const info = [
    ["AIXM type", aixm], ["AGFS type", agfs],
    ["Features", mapping.features],
    ["Mapped attributes", mapping.mapped.length],
    ["Unmapped AIXM fields", mapping.unmapped.length],
    ["Unmapped AGFS attributes", mapping.unmappedColumns.length],
  ].map(([label, value]) => "<div><span>" + label + "</span>" + escapeHtml(value) + "</div>").join("");
  const tabs = onlyDir
    ? "<div class='tabs'><button class='tab active' data-dir='" + dir + "'>" +
      (reverse ? "AGFS &rarr; AIXM" : "AIXM &rarr; AGFS") + "</button></div>"
    : "<div class='tabs'><button class='tab" + (reverse ? "" : " active") + "' data-dir='forward'>AIXM &rarr; AGFS</button>" +
      "<button class='tab" + (reverse ? " active" : "") + "' data-dir='reverse'>AGFS &rarr; AIXM</button></div>";
  let html = "<div class='meta-grid'>" + info + "</div>";
  if (onlyDir) {
    html += mappingTable(mapping, reverse);
  } else {
    html += tabs +
      "<div data-panel='forward'" + (reverse ? " class='hidden'" : "") + ">" + mappingTable(mapping, false) + "</div>" +
      "<div data-panel='reverse'" + (reverse ? "" : " class='hidden'") + ">" + mappingTable(mapping, true) + "</div>";
  }
  $("#modal-body").innerHTML = html;
  openModal(reverse ? "Mapping AGFS from AIXM" : ("Mapping " + aixm + " → " + agfs));
}

function openModal(title) {
  $("#modal-title").textContent = title;
  $("#modal").classList.remove("hidden");
}
function closeModal() { $("#modal").classList.add("hidden"); }
$("#modal").addEventListener("click", (event) => {
  if (event.target === $("#modal")) closeModal();
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") closeModal();
});
document.addEventListener("click", (event) => {
  const chip = event.target.closest("[data-mapping]");
  if (chip) { showMapping(chip.dataset.aixm, chip.dataset.agfs, chip.dataset.dir); return; }
  const feature = event.target.closest("[data-feature]");
  if (feature) { showFeature(Number(feature.dataset.feature)); return; }
  const tab = event.target.closest("[data-dir]");
  if (tab) {
    const reverse = tab.dataset.dir === "reverse";
    tab.parentElement.querySelectorAll("[data-dir]").forEach((button) =>
      button.classList.toggle("active", button === tab));
    $("#modal-body").querySelectorAll("[data-panel]").forEach((panel) =>
      panel.classList.toggle("hidden", (panel.dataset.panel === "reverse") !== reverse));
  }
});

const featureHead = "<thead><tr><th class='num'>#</th><th>Feature ID</th><th>AIXM type</th><th>AGFS type</th><th class='num'>Mapped attributes</th><th>Geometry</th></tr></thead><tbody>";
function renderFeatures(filter) {
  const needle = filter.trim().toLowerCase();
  const rows = data.features.map((feature, index) => ({ feature, index })).filter(({ feature }) =>
    !needle || [feature.id, feature.aixm, feature.agfs].some((value) =>
      String(value).toLowerCase().includes(needle)));
  $("#features-table").innerHTML = featureHead + (rows.map(({ feature, index }) =>
    "<tr data-feature='" + index + "'><td class='num'>" + (index + 1) +
    "</td><td>" + escapeHtml(feature.id) + "</td><td>" + escapeHtml(feature.aixm) +
    "</td><td>" + escapeHtml(feature.agfs) + "</td><td class='num'>" +
    feature.attributes.filter((a) => a.to).length + "</td><td><span class='pill " +
    (feature.geometry === "Yes" ? "ok" : "no") + "'>" + escapeHtml(feature.geometry) +
    "</span></td></tr>").join("") ||
    '<tr><td colspan="6" class="muted">No matching features</td></tr>') + "</tbody>";
}
renderFeatures("");
$("#feature-search").addEventListener("input", (event) => renderFeatures(event.target.value));

$("#mappings-table").innerHTML =
  "<thead><tr><th>AIXM type</th><th>AGFS type</th><th class='num'>Features</th><th class='num'>Mapped attributes</th><th class='num'>Unmapped AIXM fields</th><th>Detail</th></tr></thead><tbody>" +
  (data.mappings.map((mapping) =>
    "<tr><td>" + escapeHtml(mapping.aixm) + "</td><td>" + escapeHtml(mapping.agfs) +
    "</td><td class='num'>" + number(mapping.features) + "</td><td class='num'>" +
    number(mapping.mapped.length) + "</td><td class='num'>" + number(mapping.unmapped.length) +
    "</td><td><button class='btn' data-mapping data-aixm='" + escapeHtml(mapping.aixm) +
    "' data-agfs='" + escapeHtml(mapping.agfs) + "'>Open</button></td></tr>").join("") ||
   '<tr><td colspan="6" class="muted">None</td></tr>') + "</tbody>";

const audit = data.audit;
const relationships = data.relationships || { links: [], warnings: [] };
$("#relationships").innerHTML =
  "<h3>Warnings</h3>" + (relationships.warnings.length
    ? "<ul class='tight'>" + relationships.warnings.map((warning) =>
      "<li>" + escapeHtml(warning) + "</li>").join("") + "</ul>"
    : '<p class="muted">None</p>') +
  "<h3>Links</h3>" + (relationships.links.length
    ? "<div class='table-wrap'><table><thead><tr><th>AIXM service</th><th>Airspace</th><th>ATMService ID</th><th>Status</th></tr></thead><tbody>" +
      relationships.links.map((link) => {
        const airspace = (link.airspaceDesignator
          ? link.airspaceDesignator + " (" + link.airspace + ")"
          : link.airspace);
        const tone = link.status === "applied" ? "ok"
          : (link.status === "dropped" ? "warn" : "no");
        return "<tr><td>" + escapeHtml(link.service) + "</td><td>" +
          escapeHtml(airspace) + "</td><td>" + escapeHtml(link.service || "—") +
          "</td><td><span class='pill " + tone + "'>" + escapeHtml(link.status) +
          "</span></td></tr>";
      }).join("") + "</tbody></table></div>"
    : '<p class="muted">None</p>');

$("#audit").innerHTML =
  "<h3>Records per AGFS table</h3><div class='table-wrap'><table><thead><tr><th>AGFS type</th><th class='num'>Records</th></tr></thead><tbody>" +
  audit.rows.map((row) => "<tr><td>" + escapeHtml(row.table) + "</td><td class='num'>" +
    number(row.count) + "</td></tr>").join("") + "</tbody></table></div>" +
  "<h3>AGFS features with no records</h3>" + (audit.rows.filter((row) => !row.count).map((row) =>
    escapeHtml(row.table)).join(", ") || '<span class="muted">None</span>') +
  "<h3>AGFS attributes with no values</h3>" + (audit.emptyAttributes.length
    ? "<div class='table-wrap'><table><thead><tr><th>AGFS type</th><th>Attributes</th></tr></thead><tbody>" +
      audit.emptyAttributes.map((row) => "<tr><td>" + escapeHtml(row.table) +
        "</td><td>" + row.attributes.map((name) => escapeHtml(name)).join(", ") +
        "</td></tr>").join("") + "</tbody></table></div>"
    : '<p class="muted">None</p>');

$("#skipped").innerHTML = data.skipped.length
  ? "<div class='table-wrap'><table><thead><tr><th>AIXM type</th><th class='num'>Skipped</th></tr></thead><tbody>" +
    data.skipped.map((row) => "<tr><td>" + escapeHtml(row.type) + "</td><td class='num'>" +
      number(row.count) + "</td></tr>").join("") + "</tbody></table></div>"
  : '<p class="muted">None</p>';

$("#geometry").innerHTML =
  "<h3>GeoBorder curves followed through xlink</h3>" + (data.geometry.refs.length
    ? "<ul class='tight'>" + data.geometry.refs.map((ref) => "<li>" + escapeHtml(ref.href) +
      ": " + number(ref.count) + " lookup(s)</li>").join("") + "</ul>"
    : '<p class="muted">None</p>') +
  "<h3>Warnings</h3>" + (data.geometry.warnings.length
    ? "<ul class='tight'>" + data.geometry.warnings.map((warning) =>
      "<li>" + escapeHtml(warning) + "</li>").join("") + "</ul>"
    : '<p class="muted">None</p>');
</script>
</body>
</html>
"""


def render_html_report(report: MigrationReport, path: Path) -> None:
    """Write a self-contained, interactive dashboard for ``report``."""
    payload = json.dumps(report.to_payload(), indent=2, ensure_ascii=False)
    # Prevent the JSON script block from being closed by embedded markup.
    payload = payload.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(HTML_REPORT_TEMPLATE.replace("__DATA__", payload), encoding="utf-8")


def log_progress(position: int, total: int, written: int, elapsed: float) -> None:
    """Print a single, flushed progress line while features are imported."""
    percent = position / total * 100 if total else 100.0
    print(
        f"[{elapsed:7.1f}s] Processed {position:>5}/{total} AIXM features "
        f"({percent:5.1f}%) - {written} records written",
        flush=True,
    )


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


TIMESHEET_FIELDS = {
    "day",
    "daylightSavingAdjust",
    "dayTil",
    "endDate",
    "endEvent",
    "endEventInterpretation",
    "endTime",
    "endTimeRelativeEvent",
    "isExcluded",
    "startDate",
    "startEvent",
    "startEventInterpretation",
    "startTime",
    "startTimeRelativeEvent",
    "timeReference",
}
TIMESHEET_BOOLEAN_FIELDS = {"daylightSavingAdjust", "isExcluded"}
TIMESHEET_FIELD_ALIASES = {"excluded": "isExcluded"}


def timesheet_boolean(value: str) -> bool | None:
    normalized = value.strip().upper()
    if normalized in {"YES", "TRUE", "1"}:
        return True
    if normalized in {"NO", "FALSE", "0"}:
        return False
    return None


def collect_timesheets(
    element: ET.Element, containers: set[str]
) -> list[dict[str, object]]:
    """Collect ``Timesheet`` entries from schedule-bearing AIXM objects.

    AIXM attaches schedules through the ``worksBy`` association of
    ``PropertiesWithSchedule``.  For an airspace that object is
    ``AirspaceActivation``; for a unit it is ``UnitAvailability``.  Each
    ``Timesheet`` becomes one item in the AGFS ``timesheet`` array.  Only
    attributes defined by the AGFS schema are kept and AIXM YES/NO flags are
    converted to JSON booleans.
    """
    parents = {
        child: parent for parent in element.iter() for child in parent
    }
    timesheets: list[dict[str, object]] = []
    for candidate in element.iter():
        if local_name(candidate.tag) != "Timesheet":
            continue
        # The schedule may be reached through either the role name (``worksBy``)
        # or the concrete object (``UnitAvailability``).  Checking ancestors
        # visits each Timesheet once, avoiding duplicates when both are nested.
        ancestor = parents.get(candidate)
        inside_schedule = False
        while ancestor is not None:
            if local_name(ancestor.tag) in containers:
                inside_schedule = True
                break
            ancestor = parents.get(ancestor)
        if not inside_schedule:
            continue
        item: dict[str, object] = {}
        for child in candidate:
            field = TIMESHEET_FIELD_ALIASES.get(
                local_name(child.tag), local_name(child.tag)
            )
            if field not in TIMESHEET_FIELDS:
                continue
            value = scalar_text(child)
            if value is None:
                continue
            if field in TIMESHEET_BOOLEAN_FIELDS:
                boolean = timesheet_boolean(value)
                if boolean is not None:
                    item[field] = boolean
            else:
                item[field] = value
        if item:
            timesheets.append(item)
    return timesheets


def collect_unit_timesheets(element: ET.Element) -> list[dict[str, object]]:
    """Collect a unit schedule from ``UnitAvailability`` (the worksBy role)."""
    return collect_timesheets(element, {"UnitAvailability", "worksBy"})


def collect_activation_timesheets(element: ET.Element) -> list[dict[str, object]]:
    """Collect an airspace schedule from ``AirspaceActivation``."""
    return collect_timesheets(element, {"AirspaceActivation"})


def normalize_unit_values(element: ET.Element, values: dict[str, object]) -> None:
    """Populate a Unit's AGFS timesheet from its availability schedule.

    ``activation > AirspaceActivation`` is an airspace concept and must not be
    used for units; a unit's schedule is the ``worksBy`` association of its
    ``UnitAvailability`` objects.
    """
    timesheets = collect_unit_timesheets(element)
    if timesheets:
        values["timesheet"] = json.dumps(timesheets, ensure_ascii=False)


def normalize_atm_service_values(
    feature_type: str,
    element: ET.Element,
    values: dict[str, object],
    unit_names: dict[str, str] | None,
    channels: dict[str, list[str]] | None,
) -> None:
    """Populate the common AGFS ATMService properties from an AIXM Service."""
    values["serviceType"] = feature_type

    provider_ids = unique_references(
        element_reference(child)
        for child in element.iter()
        if local_name(child.tag) == "serviceProvider"
    )
    if provider_ids:
        provider_name = (unit_names or {}).get(provider_ids[0])
        if provider_name:
            values["unitName"] = provider_name

    type_code = service_type_code(element)
    if type_code:
        values["type"] = type_code

    details = service_call_sign_details(element)
    if details:
        values["callSign"] = details[0]["callSign"]
        if "language" in details[0]:
            values["language"] = details[0]["language"]

    frequencies: list[str] = []
    for child in element.iter():
        if local_name(child.tag) != "radioCommunication":
            continue
        channel_id = element_reference(child)
        resolved = (channels or {}).get(channel_id or "")
        if resolved:
            frequencies.extend(resolved)
    if frequencies:
        values["frequencies"] = json.dumps(
            unique_references(frequencies),
            ensure_ascii=False,
        )

    timesheets = collect_timesheets(
        element,
        {"ServiceOperationalStatus", "availability"},
    )
    if timesheets:
        values["timesheet"] = json.dumps(timesheets, ensure_ascii=False)


def normalize_activation_values(element: ET.Element, values: dict[str, object]) -> None:
    activity = None
    notes: list[str] = []
    contacts: list[str] = []
    for activation in element.iter():
        if local_name(activation.tag) != "AirspaceActivation":
            continue
        activation_activity = next(
            (
                scalar_text(child)
                for child in activation
                if local_name(child.tag) == "activity"
            ),
            None,
        )
        if activation_activity and activity is None:
            activity = activation_activity
        status = next(
            (
                scalar_text(child)
                for child in activation
                if local_name(child.tag) == "status"
            ),
            None,
        )
        note = " / ".join(part for part in (activation_activity, status) if part)
        if note:
            notes.append(note)
        for child in activation:
            if local_name(child.tag) != "user":
                continue
            reference = element_reference(child)
            if reference:
                contacts.append(reference)
    if activity:
        values["activation_activity"] = activity
    if notes:
        values["activation_notes"] = " | ".join(dict.fromkeys(notes))
    if contacts:
        values["activation_pointOfContact"] = " | ".join(unique_references(contacts))
    timesheets = collect_activation_timesheets(element)
    if timesheets:
        values["timesheet"] = json.dumps(timesheets, ensure_ascii=False)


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
    """Normalize Obstacle-level markings and measured dimensions."""
    marking = next(
        (
            candidate
            for candidate in element.iter()
            if local_name(candidate.tag) == "markingICAOStandard"
        ),
        None,
    )
    if marking is not None:
        value = scalar_text(marking)
        if value is not None:
            values["isMarkingICAOStandard"] = value.upper() == "YES"

    for measurement in ("length", "width", "radius"):
        value_element = next(
            (
                candidate
                for candidate in element.iter()
                if local_name(candidate.tag) == measurement
            ),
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


def normalize_apron_element_values(element: ET.Element, values: dict[str, object]) -> None:
    """Convert ApronElement availability flags to AGFS boolean properties."""
    for measurement in ("length", "width"):
        value_element = next(
            (
                candidate
                for candidate in element.iter()
                if local_name(candidate.tag) == measurement
            ),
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

    for source, destination in (
        ("groundPowerAvailability", "isGroundPowerAvailable"),
        ("dockingAvailability", "isDockingAvailable"),
        ("towingAvailability", "isTowingAvailable"),
    ):
        value = values.get(source)
        if value is None:
            continue
        boolean = timesheet_boolean(str(value))
        if boolean is not None:
            values[destination] = boolean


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


def normalize_runway_blast_pad_values(
    element: ET.Element,
    values: dict[str, object],
    runway_direction_runways: dict[str, str] | None,
    runway_airports: dict[str, str] | None,
    airport_indicators: dict[str, str] | None,
) -> None:
    """Map RunwayBlastPad.usedRunwayDirection and its aerodrome."""
    direction_id = next(
        (
            element_reference(candidate)
            for candidate in element.iter()
            if local_name(candidate.tag) == "usedRunwayDirection"
        ),
        None,
    )
    if direction_id:
        direction_id = reference_value(direction_id)
        values["usedRunwayDirection_identifier"] = direction_id
        runway_id = (
            runway_direction_runways.get(direction_id)
            if runway_direction_runways
            else None
        )
        airport_id = (
            runway_airports.get(reference_value(runway_id or ""))
            if runway_id and runway_airports
            else None
        )
        indicator = (
            airport_indicators.get(reference_value(airport_id or ""))
            if airport_id and airport_indicators
            else None
        )
        if indicator:
            values["associatedAerodrome_locationIndicatorICAO"] = indicator


def normalize_land_and_hold_short_marking_values(
    element: ET.Element,
    values: dict[str, object],
    runway_designators: dict[str, str] | None,
    taxiway_designators: dict[str, str] | None,
    runway_airports: dict[str, str] | None,
    airport_indicators: dict[str, str] | None,
) -> None:
    """Map LAHSO runway/protected-runway references and aerodrome."""
    lahso_type = next(
        (
            scalar_text(candidate)
            for candidate in element.iter()
            if local_name(candidate.tag) == "lahsoType"
        ),
        None,
    )
    if lahso_type is None:
        for candidate in element.iter():
            if local_name(candidate.tag) == "note":
                note_text = scalar_text(candidate) or ""
                type_match = re.search(r"\btype=([A-Z_]+)", note_text)
                if type_match:
                    lahso_type = type_match.group(1)
                    break
    lahso_type_mapping = {
        "RUNWAY": "RUNWAY_PROTECTION_MARKING",
    }
    if lahso_type:
        values["lahsoType"] = lahso_type_mapping.get(lahso_type, lahso_type)

    protected_runway = None
    for candidate in element.iter():
        if local_name(candidate.tag) == "note":
            note_text = scalar_text(candidate) or ""
            protected_match = re.search(
                r"protectedRunway=(urn:uuid:[0-9a-z-]+)",
                note_text,
                re.IGNORECASE,
            )
            if protected_match:
                protected_runway = protected_match.group(1)
                break

    marked_runway = next(
        (
            element_reference(candidate)
            for candidate in element.iter()
            if local_name(candidate.tag) == "markedRunway"
        ),
        None,
    )
    marked_runway = reference_value(marked_runway or "")
    if marked_runway and runway_designators:
        designator = runway_designators.get(marked_runway)
        if designator:
            values["markedRunway_designator"] = designator

    if protected_runway is None:
        protected_runway = next(
            (
                element_reference(candidate)
                for candidate in element.iter()
                if local_name(candidate.tag) == "protectedRunway"
            ),
            None,
        )
    protected_runway = reference_value(protected_runway or "")
    if protected_runway and runway_designators:
        designator = runway_designators.get(protected_runway)
        if designator:
            values["protectedRunway_designator"] = designator

    protected_taxiway = None
    for candidate in element.iter():
        if local_name(candidate.tag) == "note":
            note_text = scalar_text(candidate) or ""
            protected_match = re.search(
                r"protectedTaxiway=(urn:uuid:[0-9a-z-]+)",
                note_text,
                re.IGNORECASE,
            )
            if protected_match:
                protected_taxiway = protected_match.group(1)
                break
    if protected_taxiway is None:
        protected_taxiway = next(
            (
                element_reference(candidate)
                for candidate in element.iter()
                if local_name(candidate.tag) == "protectedTaxiway"
            ),
            None,
        )
    protected_taxiway = reference_value(protected_taxiway or "")
    if protected_taxiway and taxiway_designators:
        designator = taxiway_designators.get(protected_taxiway)
        if designator:
            values["protectedTaxiway_designator"] = designator

    runway_id = marked_runway or protected_runway
    airport_id = (
        runway_airports.get(reference_value(runway_id))
        if runway_id and runway_airports
        else None
    )
    indicator = (
        airport_indicators.get(reference_value(airport_id or ""))
        if airport_id and airport_indicators
        else None
    )
    if indicator:
        values["associatedAerodrome_locationIndicatorICAO"] = indicator


def collect_runway_protect_area_aerodrome_indicators(
    members: list[ET.Element],
    runway_direction_runways: dict[str, str],
    runway_airports: dict[str, str],
    airport_indicators: dict[str, str],
) -> dict[str, str]:
    """Index aerodrome indicators by RunwayProtectArea UUID."""
    indicators: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "RunwayProtectArea":
            continue
        area_id = reference_value(feature_identifier(feature) or "")
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        direction = next(
            (
                element_reference(candidate)
                for candidate in time_slice.iter()
                if local_name(candidate.tag) == "protectedRunwayDirection"
            ),
            None,
        )
        direction_id = reference_value(direction or "")
        runway_id = runway_direction_runways.get(direction_id)
        airport_id = runway_airports.get(reference_value(runway_id or ""))
        indicator = airport_indicators.get(reference_value(airport_id or ""))
        if area_id and indicator:
            indicators[area_id] = indicator
    return indicators


def normalize_runway_protect_area_values(
    element: ET.Element,
    values: dict[str, object],
    runway_direction_runways: dict[str, str] | None,
    runway_airports: dict[str, str] | None,
    airport_indicators: dict[str, str] | None,
) -> None:
    """Map RunwayProtectArea type, dimensions and protected direction."""
    normalize_elevated_surface_values(element, values)
    normalize_surface_characteristics_values(element, values)

    type_mapping = {
        "CWY": "CLEARWAY",
        "SWY": "STOPWAY",
        "STOPWAY": "STOPWAY",
        "RESA": "RESA",
    }
    type_element = next(
        (
            candidate
            for candidate in element.iter()
            if local_name(candidate.tag) == "type"
        ),
        None,
    )
    if type_element is not None:
        aixm_type = scalar_text(type_element)
        if aixm_type:
            values["type"] = type_mapping.get(aixm_type, aixm_type)

    for measurement in ("length", "width"):
        measurement_element = next(
            (
                candidate
                for candidate in element.iter()
                if local_name(candidate.tag) == measurement
            ),
            None,
        )
        if measurement_element is None:
            continue
        value = scalar_text(measurement_element)
        if value is not None:
            values[f"{measurement}_value"] = value
        unit = measurement_element.attrib.get("uom")
        if unit is not None:
            values[f"{measurement}_uom"] = unit

    direction = next(
        (
            element_reference(candidate)
            for candidate in element.iter()
            if local_name(candidate.tag) == "protectedRunwayDirection"
        ),
        None,
    )
    direction_id = reference_value(direction or "")
    runway_id = (
        runway_direction_runways.get(direction_id)
        if direction_id and runway_direction_runways
        else None
    )
    airport_id = (
        runway_airports.get(reference_value(runway_id or ""))
        if runway_id and runway_airports
        else None
    )
    indicator = (
        airport_indicators.get(reference_value(airport_id or ""))
        if airport_id and airport_indicators
        else None
    )
    if indicator:
        values["associatedAerodrome_locationIndicatorICAO"] = indicator


def normalize_runway_blast_pad_values(
    element: ET.Element,
    values: dict[str, object],
    runway_direction_runways: dict[str, str] | None,
    runway_airports: dict[str, str] | None,
    airport_indicators: dict[str, str] | None,
) -> None:
    """Map RunwayBlastPad usedRunwayDirection and derived aerodrome."""
    normalize_elevated_surface_values(element, values)
    direction_id = next(
        (
            element_reference(candidate)
            for candidate in element.iter()
            if local_name(candidate.tag) == "usedRunwayDirection"
        ),
        None,
    )
    if direction_id:
        direction_id = reference_value(direction_id)
        values["usedRunwayDirection_identifier"] = direction_id
        runway_id = (
            runway_direction_runways.get(direction_id)
            if runway_direction_runways
            else None
        )
        airport_id = (
            runway_airports.get(reference_value(runway_id or ""))
            if runway_id and runway_airports
            else None
        )
        indicator = (
            airport_indicators.get(reference_value(airport_id or ""))
            if airport_id and airport_indicators
            else None
        )
        if indicator:
            values["associatedAerodrome_locationIndicatorICAO"] = indicator


def normalize_runway_marking_values(
    element: ET.Element,
    values: dict[str, object],
) -> None:
    """Map AIXM ``markingLocation`` and ``markingICAOStandard`` to AGFS fields."""
    normalize_elevated_surface_values(element, values)
    time_slice = next(
        (
            candidate
            for candidate in element.iter()
            if local_name(candidate.tag) == "RunwayMarkingTimeSlice"
        ),
        element,
    )
    standard = next(
        (
            candidate
            for candidate in time_slice.iter()
            if local_name(candidate.tag) == "markingICAOStandard"
        ),
        None,
    )
    if standard is not None:
        standard_value = scalar_text(standard)
        if standard_value is not None:
            values["isMarkingICAOStandard"] = standard_value.upper() == "YES"
    location = next(
        (
            child
            for child in time_slice
            if local_name(child.tag) == "markingLocation"
        ),
        None,
    )
    if location is None:
        location = next(
            (
                candidate
                for candidate in time_slice.iter()
                if local_name(candidate.tag) == "markingLocation"
            ),
            None,
        )
    if location is None:
        return
    value = scalar_text(location)
    if value is not None:
        values["runwayMarkingType"] = value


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
    runway_direction = values.get("runwayDirection")
    if runway_direction is not None:
        values["associatedRunwayDirection"] = runway_direction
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
    for measurement in ("lengthStrip", "nominalLength", "nominalWidth", "widthStrip", "widthShoulder"):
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
    if elevation is not None:
        value = scalar_text(elevation)
        if value is not None:
            values["touchDownZoneElevation_value"] = value
        unit = elevation.attrib.get("uom")
        if unit is not None:
            values["touchDownZoneElevation_uom"] = unit

    slope = next(
        (candidate for candidate in element.iter() if local_name(candidate.tag) == "slopeTDZ"),
        None,
    )
    if slope is not None:
        value = scalar_text(slope)
        if value is not None:
            try:
                number = float(value)
            except ValueError:
                values["touchDownZoneSlope"] = value
            else:
                values["touchDownZoneSlope"] = (
                    int(number) if number.is_integer() else number
                )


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
            values["category"] = value


def normalize_elevated_point_values(
    element: ET.Element,
    values: dict[str, object],
) -> None:
    """Copy ElevatedPoint measurements into AGFS ``*_value`` / ``*_uom`` fields."""
    elevated_point = next(
        (candidate for candidate in element.iter() if local_name(candidate.tag) == "ElevatedPoint"),
        None,
    )
    if elevated_point is None:
        return
    for measurement in (
        "elevation",
        "geoidUndulation",
        "horizontalAccuracy",
        "verticalAccuracy",
    ):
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


def normalize_runway_centreline_point_values(
    element: ET.Element,
    values: dict[str, object],
    direction_runways: dict[str, str] | None = None,
) -> None:
    role = next(
        (candidate for candidate in element.iter() if local_name(candidate.tag) == "role"),
        None,
    )
    role_to_usage = {
        "THR": "LANDING_THRESHOLD_POINT",
        "DISTHR": "DISPLACED_THRESHOLD",
        "START_RUN": "START_OF_TAKE_OFF_RUN",
    }
    # AIXM calls the displaced threshold distance DTHR; AGFS spells it out.
    distance_type_aliases = {"DTHR": "DISPLACED_THRESHOLD"}
    if role is not None:
        role_value = scalar_text(role)
        if role_value in role_to_usage:
            values["usage"] = role_to_usage[role_value]

    on_runway = next(
        (
            candidate
            for candidate in element.iter()
            if local_name(candidate.tag) in {"onRunway", "isLocatedOn"}
        ),
        None,
    )
    if on_runway is not None:
        runway_direction_id = element_reference(on_runway)
        if runway_direction_id:
            runway_id = (
                direction_runways.get(runway_direction_id)
                if direction_runways
                else None
            )
            if runway_id:
                values["onRunway_identifier"] = runway_id

    records: list[dict[str, object]] = []
    for container in element.iter():
        if local_name(container.tag) != "associatedDeclaredDistance":
            continue
        for declared in container.iter():
            if local_name(declared.tag) != "RunwayDeclaredDistance":
                continue
            distance = next(
                (
                    candidate
                    for candidate in declared.iter()
                    if local_name(candidate.tag) == "distance"
                ),
                None,
            )
            if distance is None:
                continue
            value = scalar_text(distance)
            if value is None:
                continue
            record: dict[str, object] = {}
            distance_type = next(
                (
                    scalar_text(candidate)
                    for candidate in declared.iter()
                    if local_name(candidate.tag) == "type"
                ),
                None,
            )
            if distance_type:
                record["type"] = distance_type_aliases.get(
                    distance_type, distance_type
                )
            try:
                number = float(value)
            except ValueError:
                record["value"] = value
            else:
                record["value"] = int(number) if number.is_integer() else number
            unit = distance.attrib.get("uom")
            if unit:
                record["uom"] = unit
            records.append(record)
    if records:
        values["associatedDeclaredDistances"] = json.dumps(records, ensure_ascii=False)


def normalize_elevated_surface_values(element: ET.Element, values: dict[str, object]) -> None:
    surface = next(
        (candidate for candidate in element.iter() if local_name(candidate.tag) == "ElevatedSurface"),
        None,
    )
    if surface is None:
        return
    for child in surface:
        name = local_name(child.tag)
        if name in {
            "horizontalAccuracy",
            "elevation",
            "geoidUndulation",
            "verticalAccuracy",
        }:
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


def normalize_elevated_curve_values(element: ET.Element, values: dict[str, object]) -> None:
    """Copy ElevatedCurve measurements into AGFS ``*_value`` / ``*_uom`` fields."""
    curve = next(
        (candidate for candidate in element.iter() if local_name(candidate.tag) == "ElevatedCurve"),
        None,
    )
    if curve is None:
        return
    for child in curve:
        name = local_name(child.tag)
        if name not in {
            "horizontalAccuracy",
            "elevation",
            "geoidUndulation",
            "verticalAccuracy",
        }:
            continue
        value = scalar_text(child)
        if value:
            values[f"{name}_value"] = value
        unit = child.attrib.get("uom")
        if unit:
            values[f"{name}_uom"] = unit


def normalize_surface_characteristics_values(
    element: ET.Element,
    values: dict[str, object],
) -> None:
    """Copy SurfaceCharacteristics fields into the prefixed AGFS columns."""
    surface = next(
        (
            candidate
            for candidate in element.iter()
            if local_name(candidate.tag) == "SurfaceCharacteristics"
        ),
        None,
    )
    if surface is None:
        return
    for child in surface:
        name = local_name(child.tag)
        value = scalar_text(child)
        if value is not None:
            values[f"surfaceProperties_{name}"] = value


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

    elevation = None
    for projection_name in (
        "horizontalProjection_location",
        "horizontalProjection_linearExtent",
        "horizontalProjection_surfaceExtent",
    ):
        projection = next(
            (
                candidate
                for candidate in element.iter()
                if local_name(candidate.tag) == projection_name
            ),
            None,
        )
        if projection is None:
            continue
        elevation = next(
            (
                candidate
                for candidate in projection.iter()
                if local_name(candidate.tag) == "elevation"
            ),
            None,
        )
        if elevation is not None:
            break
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
    values["isLighted"] = light_element is not None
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


def normalize_nested_light_element_temporal_values(
    parent_time_slice: ET.Element,
    values: dict[str, object],
) -> None:
    """Copy temporal properties from the enclosing light-system timeSlice."""
    normalize_nested_object_temporal_values(parent_time_slice, values)


def normalize_nested_object_temporal_values(
    parent_time_slice: ET.Element,
    values: dict[str, object],
) -> None:
    """Copy temporal properties from an enclosing AIXM timeSlice."""
    normalize_temporal_values(parent_time_slice, values)

    interpretation = next(
        (
            candidate
            for candidate in parent_time_slice.iter()
            if local_name(candidate.tag) == "interpretation"
        ),
        None,
    )
    if interpretation is not None:
        value = scalar_text(interpretation)
        if value is not None:
            values["interpretation"] = value

    sequence_number = next(
        (
            candidate
            for candidate in parent_time_slice.iter()
            if local_name(candidate.tag) == "sequenceNumber"
        ),
        None,
    )
    if sequence_number is not None:
        value = scalar_text(sequence_number)
        if value is not None:
            values["lastRevision"] = value


def normalize_airspace_values(element: ET.Element, values: dict[str, object]) -> None:
    """Copy explicit AIXM fields into their AGFS destinations."""
    designator = values.get("designatorICAO")
    if designator is not None:
        values["locationIndicatorICAO"] = designator


def normalize_last_revision_values(values: dict[str, object]) -> None:
    """Use the arriving timeSlice's sequenceNumber as AGFS lastRevision."""
    sequence = values.get("sequenceNumber")
    if sequence is not None:
        values["lastRevision"] = sequence


def feature_identifier(feature: ET.Element) -> str | None:
    identifier = next(
        (scalar_text(child) for child in feature if local_name(child.tag) == "identifier"),
        None,
    )
    return identifier or feature.attrib.get(f"{{{GML}}}id")


def element_reference(element: ET.Element) -> str | None:
    """Return the feature UUID referenced by an AIXM property.

    The reference may be expressed as ``xlink:href`` (the usual shape), an
    inline feature with ``gml:identifier``, or a bare ``gml:id``.
    """
    href = element.attrib.get(f"{{{X_LINK}}}href")
    if href:
        return reference_value(href)
    identifier = next(
        (scalar_text(child) for child in element if local_name(child.tag) == "identifier"),
        None,
    )
    if identifier:
        return reference_value(identifier)
    gml_id = element.attrib.get(f"{{{GML}}}id")
    return reference_value(gml_id) if gml_id else None


def unique_references(values) -> list[str]:
    """Keep the first occurrence of each truthy reference."""
    return list(dict.fromkeys(value for value in values if value))


def collect_organisation_names(members: list[ET.Element]) -> dict[str, str]:
    """Index OrganisationAuthority names by feature UUID."""
    names: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "OrganisationAuthority":
            continue
        organisation_id = reference_value(feature_identifier(feature) or "")
        if not organisation_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        name = next(
            (
                scalar_text(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "name"
            ),
            None,
        )
        if name:
            names[organisation_id] = name
    return names


def collect_hosted_organisation_references(
    members: list[ET.Element],
    organisation_names: dict[str, str],
) -> tuple[dict[str, str], dict[str, str], list[dict[str, object]]]:
    """Resolve first hostedOrganisation for each VerticalStructure."""
    organisation_ids: dict[str, str] = {}
    organisation_names_by_obstacle: dict[str, str] = {}
    contributions: list[dict[str, object]] = []

    for feature in members:
        if local_name(feature.tag) != "VerticalStructure":
            continue
        obstacle_id = reference_value(feature_identifier(feature) or "")
        if not obstacle_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        organisation_id = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "hostedOrganisation"
            ),
            None,
        )
        if not organisation_id:
            continue
        organisation_id = reference_value(organisation_id)
        organisation_ids[obstacle_id] = organisation_id
        organisation_name = organisation_names.get(organisation_id)
        if organisation_name:
            organisation_names_by_obstacle[obstacle_id] = organisation_name
        contributions.append(
            {
                "type": "OrganisationAuthority",
                "id": organisation_id,
                "obstacle": obstacle_id,
                "organisationName": organisation_name,
            }
        )

    return organisation_ids, organisation_names_by_obstacle, contributions


def collect_unit_names(members: list[ET.Element]) -> dict[str, str]:
    """Index imported Unit names by their AIXM feature identifier."""
    names: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "Unit":
            continue
        feature_id = feature_identifier(feature)
        if not feature_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        name = next(
            (
                scalar_text(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "name"
            ),
            None,
        )
        if name:
            names[feature_id] = name
    return names


def collect_airspace_service_associations(
    members: list[ET.Element],
    available: set[str],
) -> tuple[dict[str, list[str]], list[dict[str, object]], list[str]]:
    """Resolve all ATM services linked by ``clientAirspace``.

    Search and rescue, air traffic management, air traffic control and
    information service features all become ATMService rows.  Their service
    identifiers are stored in the linked ATSAirspace or
    SpecialActivityAirspace ``Services`` array.
    """
    airspace_index: dict[str, dict[str, object]] = {}
    for feature in members:
        if local_name(feature.tag) != "Airspace":
            continue
        feature_id = feature_identifier(feature)
        if not feature_id:
            continue
        table = target_table("Airspace", available, feature)
        if table is not None:
            time_slice = next(
                (child for child in feature if local_name(child.tag) == "timeSlice"),
                feature,
            )
            designator = next(
                (
                    scalar_text(element)
                    for element in time_slice.iter()
                    if local_name(element.tag) == "designator"
                ),
                None,
            )
            airspace_index[feature_id] = {
                "table": table,
                "designator": designator,
            }

    services_by_airspace: dict[str, list[str]] = {}
    service_records: list[dict[str, object]] = []
    warnings: list[str] = []
    for feature in members:
        service_type = local_name(feature.tag)
        if service_type not in AIRSPACE_SERVICE_TYPES:
            continue
        service_id = feature_identifier(feature) or feature.attrib.get(f"{{{GML}}}id")
        if not service_id:
            warnings.append(f"{service_type} without identifier was ignored.")
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        airspace_ids = unique_references(
            element_reference(element)
            for element in time_slice.iter()
            if local_name(element.tag) == "clientAirspace"
        )
        provider_ids = unique_references(
            element_reference(element)
            for element in time_slice.iter()
            if local_name(element.tag) == "serviceProvider"
        )
        record: dict[str, object] = {
            "id": service_id,
            "type": service_type,
            "airspaces": [],
            "providers": provider_ids,
        }
        if not airspace_ids:
            continue
        for airspace_id in airspace_ids:
            info = airspace_index.get(airspace_id)
            if info is None:
                warnings.append(
                    f"{service_type} {service_id}: clientAirspace "
                    f"{airspace_id} is not an imported Airspace."
                )
                continue
            record["airspaces"].append(
                {
                    "id": airspace_id,
                    "table": info["table"],
                    "designator": info["designator"],
                }
            )
            ids = services_by_airspace.setdefault(airspace_id, [])
            if service_id not in ids:
                ids.append(service_id)
        service_records.append(record)
    return services_by_airspace, service_records, warnings


def collect_air_traffic_control_services(
    members: list[ET.Element],
    available: set[str],
) -> tuple[
    dict[str, str],
    list[dict[str, object]],
    list[dict[str, object]],
    list[str],
]:
    """Resolve AIXM AirTrafficControlService links for AGFS airspace refs.

    AIXM models an air traffic control service as its own feature, linked to an
    airspace through ``clientAirspace`` and to the providing unit through
    ``serviceProvider``. AGFS instead stores a single ``ATSUnit`` reference on
    the airspace (``ATSUnitID`` for special activity airspaces), so multiple
    services for one airspace have to collapse to one unit reference.

    Returns the selected unit per airspace, the service records used for the
    report, the individual links with their applied/dropped status and the
    relationship warnings.
    """
    airspace_index: dict[str, dict[str, object]] = {}
    for feature in members:
        if local_name(feature.tag) != "Airspace":
            continue
        feature_id = feature_identifier(feature)
        if not feature_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        designator = next(
            (
                scalar_text(child)
                for child in time_slice.iter()
                if local_name(child.tag) == "designator"
            ),
            None,
        )
        airspace_index[feature_id] = {
            "table": target_table("Airspace", available, feature),
            "designator": designator,
        }

    unit_ids = {
        feature_id
        for feature in members
        if local_name(feature.tag) == "Unit"
        for feature_id in [feature_identifier(feature)]
        if feature_id
    }
    service_records: list[dict[str, object]] = []
    candidates_by_airspace: dict[str, list[dict[str, object]]] = {}
    warnings: list[str] = []
    for feature in members:
        if local_name(feature.tag) != "AirTrafficControlService":
            continue
        service_id = feature_identifier(feature) or feature.attrib.get(f"{{{GML}}}id")
        if not service_id:
            warnings.append(
                "AirTrafficControlService without identifier was ignored."
            )
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        airspace_ids = unique_references(
            element_reference(element)
            for element in time_slice.iter()
            if local_name(element.tag) == "clientAirspace"
        )
        provider_ids = unique_references(
            element_reference(element)
            for element in time_slice.iter()
            if local_name(element.tag) == "serviceProvider"
        )
        record: dict[str, object] = {
            "id": service_id,
            "time_slice": time_slice,
            "airspaces": [],
            "providers": provider_ids,
        }
        assert isinstance(record["airspaces"], list)
        if not airspace_ids:
            warnings.append(
                f"AirTrafficControlService {service_id}: no clientAirspace "
                "reference; association dropped."
            )
        if not provider_ids:
            warnings.append(
                f"AirTrafficControlService {service_id}: no serviceProvider "
                "reference; ATSUnit could not be populated."
            )
        for provider_id in provider_ids:
            if unit_ids and provider_id not in unit_ids:
                warnings.append(
                    f"AirTrafficControlService {service_id}: serviceProvider "
                    f"{provider_id} does not match an imported Unit."
                )
        for airspace_id in airspace_ids:
            info = airspace_index.get(airspace_id)
            if info is None:
                warnings.append(
                    f"AirTrafficControlService {service_id}: clientAirspace "
                    f"{airspace_id} is not an Airspace feature in this dataset; "
                    "association dropped."
                )
                record["airspaces"].append(
                    {"id": airspace_id, "table": None, "designator": None}
                )
                continue
            table = info["table"]
            if table is None:
                warnings.append(
                    f"AirTrafficControlService {service_id}: airspace "
                    f"{info['designator'] or airspace_id} ({airspace_id}) has no "
                    "AGFS target table; association dropped."
                )
                record["airspaces"].append(
                    {
                        "id": airspace_id,
                        "table": None,
                        "designator": info["designator"],
                    }
                )
                continue
            record["airspaces"].append(
                {
                    "id": airspace_id,
                    "table": table,
                    "designator": info["designator"],
                }
            )
            for provider_id in provider_ids:
                candidates_by_airspace.setdefault(airspace_id, []).append(
                    {
                        "service": service_id,
                        "unit": provider_id,
                        "table": table,
                        "designator": info["designator"],
                    }
                )
        service_records.append(record)

    selected_units: dict[str, str] = {}
    links: list[dict[str, object]] = []
    for airspace_id, candidates in candidates_by_airspace.items():
        units = unique_references(candidate["unit"] for candidate in candidates)
        if not units:
            continue
        kept = units[0]
        selected_units[airspace_id] = kept
        designator = candidates[0]["designator"]
        if len(units) > 1:
            detail = ", ".join(
                f"{candidate['unit']} (service {candidate['service']})"
                for candidate in candidates
            )
            warnings.append(
                f"{designator or airspace_id} ({airspace_id}): multiple "
                f"AirTrafficControlService service providers ({detail}); AGFS "
                f"stores a single ATSUnit reference, kept {kept} and dropped "
                f"{len(units) - 1}."
            )
        for candidate in candidates:
            unit = candidate["unit"]
            links.append(
                {
                    "service": candidate["service"],
                    "airspace": airspace_id,
                    "airspaceDesignator": designator,
                    "table": candidate["table"],
                    "unit": unit,
                    "status": "applied" if unit == kept else "dropped",
                }
            )
    return selected_units, service_records, links, warnings


SERVICE_FREQUENCY_FIELDS = ("frequencyTransmission", "frequencyReception")
SERVICE_CALLSIGN_SOURCE = (
    "Service > call-sign > CallsignDetail "
    "+ Service > radioCommunication > RadioCommunicationChannel "
    "+ Service > type"
)


def service_callsign_source(service_type: str, time_slice: ET.Element) -> str:
    """Fully-qualified AIXM source of a Service's call sign and channels."""
    slice_type = next(
        (
            local_name(child.tag)
            for child in time_slice
            if local_name(child.tag).endswith("TimeSlice")
        ),
        f"{service_type}TimeSlice",
    )
    base = f"{service_type} > timeSlice > {slice_type}"
    return (
        f"{base} > call-sign > CallsignDetail "
        f"+ {base} > radioCommunication > RadioCommunicationChannel "
        f"+ {base} > type"
    )


def radio_communication_channels(
    members: list[ET.Element],
) -> dict[str, list[str]]:
    """Index ``RadioCommunicationChannel`` frequencies by feature UUID.

    A Service references channels through ``radioCommunication``. AGFS stores
    the callsign together with the frequencies on the unit, so the channel
    features are resolved here. Transmission and reception are both kept (and
    de-duplicated) because some channels define only one of them.
    """
    channels: dict[str, list[str]] = {}
    for feature in members:
        if local_name(feature.tag) != "RadioCommunicationChannel":
            continue
        channel_id = feature_identifier(feature)
        if not channel_id:
            continue
        frequencies: list[str] = []
        for element in feature.iter():
            if local_name(element.tag) not in SERVICE_FREQUENCY_FIELDS:
                continue
            value = scalar_text(element)
            if not value:
                continue
            uom = element.attrib.get("uom")
            frequencies.append(f"{value} {uom}" if uom else value)
        channels[channel_id] = unique_references(frequencies)
    return channels


def service_call_sign_details(time_slice: ET.Element) -> list[dict[str, str]]:
    """Return the ``callSign``/``language`` pairs declared by a Service."""
    details: list[dict[str, str]] = []
    for element in time_slice.iter():
        if local_name(element.tag) != "CallsignDetail":
            continue
        call_sign = next(
            (
                scalar_text(child)
                for child in element
                if local_name(child.tag) == "callSign"
            ),
            None,
        )
        if not call_sign:
            continue
        language = next(
            (
                scalar_text(child)
                for child in element
                if local_name(child.tag) == "language"
            ),
            None,
        )
        detail = {"callSign": call_sign}
        if language:
            detail["language"] = language
        details.append(detail)
    return details


def service_type_code(time_slice: ET.Element) -> str | None:
    """Return the AIXM ``type`` code (TWR, FIS, ...) of a Service time slice."""
    slice_element = next(
        (
            child
            for child in time_slice
            if local_name(child.tag).endswith("TimeSlice")
        ),
        time_slice,
    )
    type_element = next(
        (child for child in slice_element if local_name(child.tag) == "type"),
        None,
    )
    if type_element is None:
        return None
    return scalar_text(type_element)


def collect_unit_service_callsigns(
    members: list[ET.Element],
) -> tuple[dict[str, list[dict[str, object]]], list[dict[str, object]]]:
    """Map each Unit UUID to the call-sign records of its Services.

    Every AIXM feature whose type ends in ``Service`` is treated as a member of
    the Service superclass (``AirTrafficControlService``,
    ``SearchRescueService``, ``InformationService``, ...). Each Service links
    to its provider through ``serviceProvider``; its ``call-sign`` supplies the
    call sign/language and every ``radioCommunication`` link is resolved to the
    referenced channel's frequencies. Each record also carries the Service's
    AIXM ``type`` code (``TWR``, ``FIS``, ...), falling back to the concrete
    Service feature type when the code is absent. The resulting list is what
    AGFS stores as the ``service`` JSON string on ``ATSUnit``.

    Also returns one report contribution per Service feature so the dashboard
    can attribute those values to the concrete Service descendant type.
    """
    channels = radio_communication_channels(members)
    callsigns_by_unit: dict[str, list[dict[str, object]]] = {}
    contributions: list[dict[str, object]] = []
    for feature in members:
        service_type = local_name(feature.tag)
        if not service_type.endswith("Service"):
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        providers = unique_references(
            element_reference(element)
            for element in time_slice.iter()
            if local_name(element.tag) == "serviceProvider"
        )
        details = service_call_sign_details(time_slice)
        if not providers or not details:
            continue
        type_code = service_type_code(time_slice) or service_type
        frequencies: list[str] = []
        for element in time_slice.iter():
            if local_name(element.tag) != "radioCommunication":
                continue
            channel = channels.get(element_reference(element) or "")
            if channel:
                frequencies.extend(channel)
        frequencies = unique_references(frequencies)
        service_records: list[dict[str, object]] = []
        for provider in providers:
            records = callsigns_by_unit.setdefault(provider, [])
            for detail in details:
                record: dict[str, object] = {
                    "type": type_code,
                    "callSign": detail["callSign"],
                    "frequencies": list(frequencies),
                }
                if "language" in detail:
                    record["language"] = detail["language"]
                if record not in records:
                    records.append(record)
                if record not in service_records:
                    service_records.append(record)
        if service_records:
            contributions.append(
                {
                    "type": service_type,
                    "id": feature_identifier(feature)
                    or feature.attrib.get(f"{{{GML}}}id")
                    or service_type,
                    "providers": providers,
                    "source": service_callsign_source(service_type, time_slice),
                    "records": service_records,
                }
            )
    return callsigns_by_unit, contributions


def apply_unit_service_callsign(
    connection: sqlite3.Connection,
    table: str,
    feature_type: str,
    feature_id: str,
    values: dict[str, object],
    unit_service_callsigns: dict[str, list[dict[str, object]]] | None,
) -> str | None:
    """Write a Unit's Service callsigns into the AGFS JSON column."""
    if feature_type != "Unit" or not unit_service_callsigns:
        return None
    records = unit_service_callsigns.get(feature_id)
    if not records:
        return None
    column = "service"
    if column not in table_columns(connection, table):
        return None
    values[column] = json.dumps(records, ensure_ascii=False)
    return column


def air_traffic_control_service_mapping(
    connection: sqlite3.Connection,
    table: str,
    element: ET.Element,
) -> dict[str, str | None]:
    """Report a control service's fields without importing service attributes.

    Only the two relationship ends reach AGFS; every other AIXM field (call
    signs, radio communications, availability, routes, ...) is reported as
    unmapped because AGFS has no destination for it.
    """
    columns = table_columns(connection, table)
    unit_column = next(
        (name for name in ("ATSUnit", "ATSUnitID") if name in columns),
        None,
    )
    mapping: dict[str, str | None] = {}
    for path, _ in aixm_field_paths(element):
        if " > class > " in f" > {path} > ":
            continue
        if path.endswith(" > clientAirspace"):
            mapping[path] = "id" if "id" in columns else None
        elif path.endswith(" > serviceProvider"):
            mapping[path] = unit_column
        else:
            mapping[path] = None
    return mapping


class AixmGeometryIndex:
    """Resolve geometry properties with UUID/GML references across AIXM files."""

    def __init__(self, xml_paths: Path | list[Path]) -> None:
        paths = [xml_paths] if isinstance(xml_paths, Path) else list(xml_paths)
        self.dataset = AixmDataset()
        self.dataset.load([str(path) for path in paths])
        self.dataset.snapshot()
        self.warnings: list[str] = []
        self.geo_border_refs: dict[str, int] = {}
        self._airspace_cache: dict[str, object | None] = {}
        self._airspace_active: set[str] = set()
        self._track_curve_lookups()

    def _track_curve_lookups(self) -> None:
        """Count xlinked GeoBorder curves actually used while resolving geometry."""
        resolver = self.dataset.resolver
        original = resolver.curve_lookup

        def curve_lookup(ref):
            coords = original(ref)
            state = self.dataset.state(ref)
            if coords and state is not None and state.type == "GeoBorder":
                self.geo_border_refs[ref.href] = self.geo_border_refs.get(ref.href, 0) + 1
            return coords

        resolver.curve_lookup = curve_lookup

    def state_for(self, feature: ET.Element):
        """Feature state used for an AIXM feature element."""
        for candidate in (feature_identifier(feature), feature.attrib.get(f"{{{GML}}}id")):
            if candidate:
                key = reference_value(candidate).removeprefix("uuid.").lower()
                state = self.dataset.states.get(key)
                if state is not None:
                    return state
        return None

    def _warn(self, feature: ET.Element, issues) -> None:
        identifier = feature_identifier(feature) or feature.attrib.get(f"{{{GML}}}id")
        identifier = identifier or local_name(feature.tag)
        for issue in issues:
            message = f"{identifier}: {issue}"
            if message not in self.warnings:
                self.warnings.append(message)

    @staticmethod
    def _geometry_ids(element: ET.Element) -> set[str]:
        return {
            candidate.attrib[f"{{{GML}}}id"]
            for candidate in element.iter()
            if is_geometry(candidate) and f"{{{GML}}}id" in candidate.attrib
        }

    def geometry(self, feature: ET.Element, geometry_type: str | None, owner_state=None):
        """Build the geometry of ``feature`` from the parsed AIXM state.

        ``owner_state`` is supplied for nested elements (VerticalStructurePart,
        LightElement, ...) which are not AIXM features themselves but carry a
        geometry property of the enclosing feature.
        """
        if not geometry_type:
            return None
        state = owner_state if owner_state is not None else self.state_for(feature)
        if state is None:
            self._warn(feature, ["AIXM geometry state could not be resolved"])
            return None
        if state.type == "Airspace":
            shape = self._airspace_geometry(state.uuid)
        else:
            shapes = []
            geometry_ids = self._geometry_ids(feature)
            for _, geom, _ in iter_geometries(state.props):
                if geometry_ids and geom.gml_id not in geometry_ids:
                    continue
                resolved = self.dataset.resolver.resolve(geom)
                self._warn(feature, resolved.issues)
                converted = resolved_geometry(resolved)
                if converted is not None and not converted.is_empty:
                    shapes.append(converted)
            shape = combine_geometries(shapes)
        return geometry_for_column(shape, geometry_type)

    def _airspace_geometry(self, uuid: str):
        if uuid in self._airspace_cache:
            return self._airspace_cache[uuid]
        state = self.dataset.states.get(uuid)
        if state is None:
            return None
        if uuid in self._airspace_active:
            return None
        self._airspace_active.add(uuid)
        result = None
        try:
            components = [
                component
                for component in as_list(state.props.get("geometryComponent"))
                if isinstance(component, AixmObject)
            ]
            components.sort(key=lambda component: sequence_number(component))
            for component in components:
                props = component.props
                volume = props.get("theAirspaceVolume")
                if not isinstance(volume, AixmObject):
                    continue
                operation = props.get("operation") if isinstance(props.get("operation"), str) else "BASE"
                shape = self._volume_geometry(volume, state)
                if shape is None or shape.is_empty:
                    continue
                if result is None:
                    result = shape
                elif operation in {"BASE", "UNION"}:
                    result = result.union(shape)
                elif operation in {"SUBTR", "SUBTRACT"}:
                    result = result.difference(shape)
                elif operation in {"INTERS", "INTERSECT"}:
                    result = result.intersection(shape)
                else:
                    self.warnings.append(f"{uuid}: unsupported airspace operation {operation}")
                result = make_valid(result)
                result = polygonal_only(result)
        finally:
            self._airspace_active.discard(uuid)
        self._airspace_cache[uuid] = result
        return result

    def _volume_geometry(self, volume: AixmObject, owner_state):
        projection = volume.props.get("horizontalProjection")
        if isinstance(projection, Geom):
            resolved = self.dataset.resolver.resolve(projection)
            self._warn_state(owner_state, resolved.issues)
            return polygonal_only(resolved_geometry(resolved))
        if isinstance(projection, Ref):
            self._warn_state(owner_state, [f"unresolved surface {projection.href}"])
            return None
        dependency = volume.props.get("contributorAirspace")
        if not isinstance(dependency, AixmObject):
            return None
        reference = dependency.props.get("theAirspace")
        if isinstance(reference, Ref) and reference.kind == "uuid":
            return self._airspace_geometry(reference.key)
        return None

    def _warn_state(self, state, issues) -> None:
        for issue in issues:
            message = f"{state.uuid}: {issue}"
            if message not in self.warnings:
                self.warnings.append(message)


def sequence_number(component: AixmObject) -> int:
    try:
        return int(component.props.get("operationSequence"))
    except (TypeError, ValueError):
        return 0


def resolved_geometry(resolved):
    if resolved.kind == "point":
        points = [Point(point) for point in resolved.points]
        return points[0] if len(points) == 1 else MultiPoint(points) if points else None
    if resolved.kind == "line":
        lines = [LineString(line) for line in resolved.lines if len(line) >= 2]
        return lines[0] if len(lines) == 1 else MultiLineString(lines) if lines else None
    polygons = [
        Polygon(poly[0], poly[1:]) for poly in resolved.polygons if len(poly) and len(poly[0]) >= 4
    ]
    return polygons[0] if len(polygons) == 1 else MultiPolygon(polygons) if polygons else None


def combine_geometries(shapes):
    """Combine same-family shapes into a multi-geometry, keep mixed ones as-is."""
    shapes = [shape for shape in shapes if shape is not None and not shape.is_empty]
    if not shapes:
        return None
    if len(shapes) == 1:
        return shapes[0]
    kinds = {shape.geom_type for shape in shapes}
    if kinds <= {"Point", "MultiPoint"}:
        return MultiPoint([point for shape in shapes for point in shape_to_points(shape)])
    if kinds <= {"LineString", "MultiLineString"}:
        return MultiLineString(
            [line for shape in shapes for line in (
                shape.geoms if shape.geom_type == "MultiLineString" else [shape]
            )]
        )
    if kinds <= {"Polygon", "MultiPolygon"}:
        return MultiPolygon(
            [polygon for shape in shapes for polygon in (
                shape.geoms if shape.geom_type == "MultiPolygon" else [shape]
            )]
        )
    return GeometryCollection(shapes)


def shape_to_points(shape):
    return list(shape.geoms) if shape.geom_type == "MultiPoint" else [shape]


def polygonal_only(shape):
    """Repair and keep only polygonal parts of a resolved geometry."""
    if shape is None or shape.is_empty:
        return shape
    if not shape.is_valid:
        shape = make_valid(shape)
    if shape.geom_type in {"Polygon", "MultiPolygon"}:
        return shape
    if hasattr(shape, "geoms"):
        polygons = [item for item in shape.geoms if item.geom_type in {"Polygon", "MultiPolygon"}]
        return combine_geometries(polygons)
    return None


def geometry_for_column(shape, geometry_type: str):
    if shape is None or shape.is_empty:
        return None
    expected = geometry_type.upper()
    if expected in {"POINT", "MULTIPOINT"}:
        return point_only(shape)
    if expected in {"LINESTRING", "MULTILINESTRING"}:
        return line_only(shape)
    if expected in {"POLYGON", "MULTIPOLYGON"}:
        return polygonal_only(shape)
    return shape


def point_only(shape):
    points = collect_geometry_type(shape, {"Point"})
    return combine_geometries(points)


def line_only(shape):
    lines = collect_geometry_type(shape, {"LineString"})
    return combine_geometries(lines)


def collect_geometry_type(shape, names: set[str]) -> list:
    if shape.geom_type in names:
        return [shape]
    if hasattr(shape, "geoms"):
        return [
            item
            for child in shape.geoms
            for item in collect_geometry_type(child, names)
        ]
    return []


def make_geometry(
    feature: ET.Element,
    geometry_type: str | None,
    geometry_index: AixmGeometryIndex | None = None,
    owner_state=None,
):
    if geometry_index is None or not geometry_type:
        return None
    return geometry_index.geometry(feature, geometry_type, owner_state)


def make_polygon_from_xml_extent(extent: ET.Element) -> Polygon | None:
    """Parse an AIXM ElevatedSurface posList, including comma-decimal values."""
    pos_list = next(
        (
            candidate
            for candidate in extent.iter()
            if local_name(candidate.tag) == "posList"
        ),
        None,
    )
    text = scalar_text(pos_list) if pos_list is not None else None
    if not text:
        return None
    values = text.replace(",", ".").split()
    if len(values) < 6 or len(values) % 2:
        return None
    try:
        coordinates = [
            (float(values[index + 1]), float(values[index]))
            for index in range(0, len(values), 2)
        ]
    except ValueError:
        return None
    if len(coordinates) < 3:
        return None
    if coordinates[0] != coordinates[-1]:
        coordinates.append(coordinates[0])
    polygon = Polygon(coordinates)
    if polygon.is_empty:
        return None
    if not polygon.is_valid:
        polygon = make_valid(polygon)
    return polygon


def quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def schema_layer_name(document: dict, path: Path) -> str:
    identifier = str(document.get("$id", "")).rstrip("/").rsplit("/", 1)[-1]
    if not identifier:
        identifier = path.stem
    for suffix in (".geojson.schema.json", ".schema.json", ".geojson", ".json"):
        if identifier.lower().endswith(suffix):
            identifier = identifier[: -len(suffix)]
            break
    return identifier or path.stem


def find_schema_feature(document) -> dict | None:
    """Return the GeoJSON Feature definition inside an AGFS schema document."""
    stack = [document]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
            continue
        if not isinstance(node, dict):
            continue
        properties = node.get("properties")
        if isinstance(properties, dict) and isinstance(properties.get("geometry"), dict):
            attributes = properties.get("properties")
            if isinstance(attributes, dict) and isinstance(attributes.get("properties"), dict):
                return node
        stack.extend(node.values())
    return None


def schema_geometry_type(feature: dict) -> str | None:
    geometry = feature["properties"]["geometry"]
    if "const" in geometry:
        value = geometry["const"]
        return str(value).upper() if isinstance(value, str) else None
    type_schema = geometry.get("properties", {}).get("type", {})
    if isinstance(type_schema.get("const"), str):
        return type_schema["const"].upper()
    enum = type_schema.get("enum")
    if isinstance(enum, list) and len(enum) == 1 and isinstance(enum[0], str):
        return enum[0].upper()
    return "GEOMETRY" if geometry.get("type") == "object" else None


def flatten_schema_properties(
    properties: dict, prefix: str = ""
) -> list[str]:
    """Flatten nested schema objects as ``parent_child_grandchild`` columns."""
    columns: list[str] = []
    for name, child in properties.items():
        column = f"{prefix}_{name}" if prefix else name
        if child.get("type") == "object" and isinstance(child.get("properties"), dict):
            columns.extend(flatten_schema_properties(child["properties"], column))
        else:
            columns.append(column)
    return columns


def collect_schema_collections(
    schema_files: list[Path],
) -> tuple[dict[str, dict[str, object]], int]:
    collections: dict[str, dict[str, object]] = {}
    skipped = 0
    for path in schema_files:
        document = json.loads(path.read_text(encoding="utf-8"))
        feature = find_schema_feature(document)
        if feature is None:
            skipped += 1
            continue
        name = schema_layer_name(document, path)
        entry = collections.setdefault(
            name,
            {"columns": set(), "geometry": None, "title": "", "paths": []},
        )
        assert isinstance(entry["columns"], set)
        assert isinstance(entry["paths"], list)
        entry["columns"].update(
            flatten_schema_properties(feature["properties"]["properties"]["properties"])
        )
        entry["paths"].append(path)
        geometry = schema_geometry_type(feature)
        if geometry:
            if not entry["geometry"]:
                entry["geometry"] = geometry
            elif entry["geometry"] != geometry:
                entry["geometry"] = "GEOMETRY"
        if not entry["title"]:
            entry["title"] = str(document.get("title", ""))
    return collections, skipped


def create_geopackage_from_schemas(
    schemas_dir: Path, output: Path
) -> tuple[int, int, int]:
    """Create an empty, schema-derived GeoPackage ready for feature imports."""
    schema_files = sorted(path for path in schemas_dir.rglob("*.json") if path.is_file())
    collections, skipped = collect_schema_collections(schema_files)
    if not collections:
        raise ValueError(f"No GeoJSON Feature definitions found in {schemas_dir}")

    output.parent.mkdir(parents=True, exist_ok=True)
    output.unlink(missing_ok=True)
    last_change = datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%fZ")
    with sqlite3.connect(output) as connection:
        connection.execute(f"PRAGMA application_id = {0x47504B47}")
        connection.execute("PRAGMA user_version = 10200")
        connection.executescript(
            """
            CREATE TABLE gpkg_spatial_ref_sys (
                srs_name TEXT NOT NULL,
                srs_id INTEGER NOT NULL PRIMARY KEY,
                organization TEXT NOT NULL,
                organization_coordsys_id INTEGER NOT NULL,
                definition TEXT NOT NULL,
                description TEXT
            );
            CREATE TABLE gpkg_contents (
                table_name TEXT NOT NULL PRIMARY KEY,
                data_type TEXT NOT NULL,
                identifier TEXT UNIQUE,
                description TEXT DEFAULT '',
                last_change DATETIME NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                min_x DOUBLE,
                min_y DOUBLE,
                max_x DOUBLE,
                max_y DOUBLE,
                srs_id INTEGER,
                CONSTRAINT fk_gc_r_srs_id FOREIGN KEY (srs_id)
                    REFERENCES gpkg_spatial_ref_sys (srs_id)
            );
            CREATE TABLE gpkg_geometry_columns (
                table_name TEXT NOT NULL,
                column_name TEXT NOT NULL,
                geometry_type_name TEXT NOT NULL,
                srs_id INTEGER NOT NULL,
                z TINYINT NOT NULL,
                m TINYINT NOT NULL,
                PRIMARY KEY (table_name, column_name),
                CONSTRAINT fk_gc_tn FOREIGN KEY (table_name)
                    REFERENCES gpkg_contents (table_name),
                CONSTRAINT fk_gc_srs FOREIGN KEY (srs_id)
                    REFERENCES gpkg_spatial_ref_sys (srs_id)
            );
            CREATE TABLE gpkg_extensions (
                table_name TEXT,
                column_name TEXT,
                extension_name TEXT NOT NULL,
                definition TEXT NOT NULL,
                scope TEXT NOT NULL,
                CONSTRAINT ge_tce UNIQUE (table_name, column_name, extension_name)
            );
            CREATE TABLE schema_manifest (
                collection TEXT PRIMARY KEY,
                schema_path TEXT NOT NULL,
                geometry_type TEXT,
                title TEXT
            );
            """
        )
        connection.executemany(
            "INSERT INTO gpkg_spatial_ref_sys "
            "(srs_name, srs_id, organization, organization_coordsys_id, definition, description) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    "Undefined Cartesian SRS",
                    -1,
                    "NONE",
                    -1,
                    "undefined",
                    "undefined Cartesian coordinate reference system",
                ),
                (
                    "Undefined geographic SRS",
                    0,
                    "NONE",
                    0,
                    "undefined",
                    "undefined geographic coordinate reference system",
                ),
                (
                    "WGS 84 geodetic",
                    4326,
                    "EPSG",
                    4326,
                    'GEOGCS["WGS 84",DATUM["WGS_1984",'
                    'SPHEROID["WGS 84",6378137,298.257223563,AUTHORITY["EPSG","7030"]],'
                    'AUTHORITY["EPSG","6326"]],PRIMEM["Greenwich",0,AUTHORITY["EPSG","8901"]],'
                    'UNIT["degree",0.0174532925199433,AUTHORITY["EPSG","9122"]],'
                    'AXIS["Latitude",NORTH],AXIS["Longitude",EAST],AUTHORITY["EPSG","4326"]]',
                    "longitude/latitude coordinates in decimal degrees on the WGS 84 spheroid",
                ),
            ],
        )
        for name in sorted(collections):
            entry = collections[name]
            assert isinstance(entry["columns"], set)
            assert isinstance(entry["paths"], list)
            geometry = entry["geometry"]
            geometry_type = str(geometry) if geometry else None
            columns = sorted(
                column
                for column in entry["columns"]
                if column not in {"fid", "geom", "id"}
            )
            definitions = [
                '"fid" INTEGER PRIMARY KEY AUTOINCREMENT',
                '"id" TEXT NOT NULL',
            ]
            definitions.extend(f"{quote_identifier(column)} TEXT" for column in columns)
            if geometry_type:
                definitions.append('"geom" BLOB')
            connection.execute(
                f"CREATE TABLE {quote_identifier(name)} ({', '.join(definitions)})"
            )
            data_type = "features" if geometry_type else "attributes"
            connection.execute(
                "INSERT INTO gpkg_contents "
                "(table_name, data_type, identifier, description, last_change, srs_id) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (name, data_type, name, "", last_change, 4326 if geometry_type else None),
            )
            if geometry_type:
                connection.execute(
                    "INSERT INTO gpkg_geometry_columns "
                    "(table_name, column_name, geometry_type_name, srs_id, z, m) "
                    "VALUES (?, 'geom', ?, 4326, 0, 0)",
                    (name, geometry_type),
                )
            schema_paths = "; ".join(
                path.relative_to(schemas_dir).as_posix() for path in entry["paths"]
            )
            connection.execute(
                "INSERT INTO schema_manifest "
                "(collection, schema_path, geometry_type, title) VALUES (?, ?, ?, ?)",
                (name, schema_paths, geometry_type, entry["title"]),
            )
    return len(schema_files), len(collections), skipped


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
    old_fid = connection.execute(
        f'SELECT fid FROM "{table}" WHERE id = ?', (values["id"],)
    ).fetchone()
    connection.execute(f'DELETE FROM "{table}" WHERE id = ?', (values["id"],))
    rtree_table = None
    has_rtree = False
    if table in geometries:
        geometry_column, _, srs_id = geometries[table]
        rtree_table = f"rtree_{table}_{geometry_column}"
        has_rtree = (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (rtree_table,),
            ).fetchone()
            is not None
        )
        if old_fid is not None and has_rtree:
            connection.execute(f'DELETE FROM "{rtree_table}" WHERE id = ?', (old_fid[0],))
        row = {column: values.get(column) for column in columns if column not in {"fid", geometry_column}}
        row[geometry_column] = None
        feature_id = None
        if geometry is not None:
            feature_id = connection.execute(
                f'SELECT COALESCE(MAX(fid), 0) + 1 FROM "{table}"'
            ).fetchone()[0]
            row[geometry_column] = (
                b"GP"
                + bytes((0, 1))  # version 1, little endian, no embedded envelope
                + int(srs_id).to_bytes(4, "little", signed=True)
                + wkb.dumps(geometry, hex=False, byte_order=1)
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
    if table in geometries and geometry is not None and has_rtree:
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
    if feature_type == "GuidanceLineMarking":
        if feature is not None:
            if any(
                local_name(candidate.tag) == "ElevatedSurface"
                for candidate in feature.iter()
            ):
                table = "GuidanceLineMarkingPolygon"
                return table if table in available else None
            if any(
                local_name(candidate.tag) == "ElevatedCurve"
                for candidate in feature.iter()
            ):
                table = "GuidanceLineMarkingLine"
                return table if table in available else None
        return None
    if feature_type == "LandAndHoldShortOperationsMarking":
        table = "LandAndHoldShortOperationsMarking"
        return table if table in available else None
    if feature_type == "RunwayMarking" and feature is not None:
        if any(
            local_name(candidate.tag) == "markingLocation"
            and scalar_text(candidate) == "OTHER:LAHSO"
            for candidate in feature.iter()
        ):
            table = "LandAndHoldShortOperationsMarking"
            return table if table in available else None
    if feature_type == "RunwayBlastPad":
        table = "RunwayBlastPad"
        return table if table in available else None
    if feature_type == "ArrestingGear":
        if feature is not None:
            for candidate in feature.iter():
                name = local_name(candidate.tag)
                if name == "ElevatedSurface":
                    table = "ArrestingGearPolygon"
                    return table if table in available else None
                if name == "ElevatedCurve":
                    table = "ArrestingGearLineString"
                    return table if table in available else None
        return None
    if feature_type == "Airspace":
        type_code = airspace_type_code(feature) if feature is not None else None
        # AIXM local types use "OTHER:<local type>" (e.g. OTHER:MOA). They are
        # not ATS airspaces; keep them with the special activity airspaces so
        # their geometry is imported too.
        local_type = type_code.split(":", 1)[0] if type_code else None
        if type_code in STANDARD_AIRSPACE_TYPES:
            table = "ATSAirspace"
        elif type_code in SPECIAL_ACTIVITY_AIRSPACE_TYPES or local_type == "OTHER":
            table = "SpecialActivityAirspace"
        else:
            return None
        return table if table in available else None
    table = FEATURE_TABLES.get(feature_type, feature_type)
    return table if table in available else None


def collect_airport_indicators(members: list[ET.Element]) -> dict[str, str]:
    """Index AirportHeliport ``locationIndicatorICAO`` values by feature UUID.

    Runway and ApronElement reach their aerodrome through an
    ``associatedAirportHeliport`` reference, so the aerodrome ICAO indicator has
    to be resolved from the linked AirportHeliport feature before the row is
    written.
    """
    indicators: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "AirportHeliport":
            continue
        feature_id = reference_value(feature_identifier(feature) or "")
        if not feature_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        indicator = next(
            (
                scalar_text(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "locationIndicatorICAO"
            ),
            None,
        )
        if indicator:
            indicators[feature_id] = indicator
    return indicators


def collect_apron_references(
    members: list[ET.Element],
    airport_indicators: dict[str, str] | None = None,
) -> tuple[dict[str, str], list[dict[str, object]]]:
    """Resolve ``ApronElement > Apron > AirportHeliport`` links.

    Returns the aerodrome ICAO indicator keyed by ApronElement identifier and
    relationship contributions for the linked Apron/AirportHeliport features.
    AGFS has no collections for those two AIXM feature types, so they feed the
    ApronElement row instead of becoming rows of their own.
    """
    if airport_indicators is None:
        airport_indicators = collect_airport_indicators(members)

    apron_airports: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "Apron":
            continue
        feature_id = reference_value(feature_identifier(feature) or "")
        if not feature_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        airport_id = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "associatedAirportHeliport"
            ),
            None,
        )
        if airport_id:
            apron_airports[feature_id] = airport_id

    apron_element_aprons: dict[str, str] = {}
    apron_element_indicators: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "ApronElement":
            continue
        feature_id = reference_value(feature_identifier(feature) or "")
        if not feature_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        apron_id = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "associatedApron"
            ),
            None,
        )
        if not apron_id:
            continue
        apron_element_aprons[feature_id] = apron_id
        airport_id = apron_airports.get(apron_id)
        indicator = airport_indicators.get(airport_id) if airport_id else None
        if indicator:
            apron_element_indicators[feature_id] = indicator

    contributions: list[dict[str, object]] = []
    for apron_id in dict.fromkeys(apron_element_aprons.values()):
        contributions.append(
            {
                "type": "Apron",
                "id": apron_id,
                "values": {"associatedApron_identifier": apron_id},
                "mapping": {APRON_IDENTIFIER_SOURCE_PATH: "associatedApron_identifier"},
            }
        )
    used_airports = dict.fromkeys(
        apron_airports[apron_id]
        for apron_id in apron_element_aprons.values()
        if apron_id in apron_airports
    )
    for airport_id in used_airports:
        indicator = airport_indicators.get(airport_id)
        if not indicator:
            continue
        contributions.append(
            {
                "type": "AirportHeliport",
                "id": airport_id,
                "values": {
                    "associatedAerodrome_locationIndicatorICAO": indicator
                },
                "mapping": {
                    AIRPORT_INDICATOR_SOURCE_PATH: (
                        "associatedAerodrome_locationIndicatorICAO"
                    )
                },
            }
        )
    return apron_element_indicators, contributions


def apply_aircraft_stand_aerodrome_reference(
    feature_type: str,
    values: dict[str, object],
    apron_element_indicators: dict[str, str] | None,
) -> str | None:
    """Populate the AircraftStand aerodrome indicator from its apron element."""
    if feature_type != "AircraftStand" or not apron_element_indicators:
        return None
    apron_location = values.get("apronLocation")
    if apron_location is None:
        return None
    indicator = apron_element_indicators.get(str(apron_location))
    if not indicator:
        return None
    values["associatedAerodrome_locationIndicatorICAO"] = indicator
    return "associatedAerodrome_locationIndicatorICAO"


def apply_runway_aerodrome_reference(
    connection: sqlite3.Connection,
    table: str,
    feature_type: str,
    values: dict[str, object],
    airport_indicators: dict[str, str] | None,
) -> str | None:
    """Populate the Runway aerodrome indicator through associatedAirportHeliport."""
    if feature_type != "Runway" or not airport_indicators:
        return None
    column = "associatedAerodrome_locationIndicatorICAO"
    if column not in table_columns(connection, table):
        return None
    airport_id = values.get("associatedAirportHeliport")
    if airport_id is None:
        return None
    indicator = airport_indicators.get(reference_value(str(airport_id)))
    if not indicator:
        return None
    values[column] = indicator
    return column


def collect_runway_aerodrome_references(
    members: list[ET.Element],
    airport_indicators: dict[str, str],
) -> list[dict[str, object]]:
    """Report AirportHeliport features that supply a Runway's aerodrome indicator."""
    contributions: list[dict[str, object]] = []
    for feature in members:
        if local_name(feature.tag) != "Runway":
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        airport_id = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "associatedAirportHeliport"
            ),
            None,
        )
        indicator = airport_indicators.get(airport_id) if airport_id else None
        if not indicator:
            continue
        contributions.append(
            {
                "type": "AirportHeliport",
                "id": airport_id,
                "values": {
                    "associatedAerodrome_locationIndicatorICAO": indicator
                },
                "mapping": {
                    AIRPORT_INDICATOR_SOURCE_PATH: (
                        "associatedAerodrome_locationIndicatorICAO"
                    )
                },
            }
        )
    return contributions


def collect_runway_airports(members: list[ET.Element]) -> dict[str, str]:
    """Index each Runway's aerodrome UUID via ``associatedAirportHeliport``."""
    runway_airports: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "Runway":
            continue
        feature_id = reference_value(feature_identifier(feature) or "")
        if not feature_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        airport_id = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "associatedAirportHeliport"
            ),
            None,
        )
        if airport_id:
            runway_airports[feature_id] = airport_id
    return runway_airports


def collect_runway_element_aerodrome_indicators(
    members: list[ET.Element],
    airport_indicators: dict[str, str],
) -> dict[str, str]:
    """Resolve aerodrome indicators for RunwayElement features.

    A runway element links to its Runway through ``associatedRunway`` and the
    Runway links to its aerodrome through ``associatedAirportHeliport``. The
    resulting map is keyed by RunwayElement UUID.
    """
    if not airport_indicators:
        return {}

    runway_airports = collect_runway_airports(members)

    indicators: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "RunwayElement":
            continue
        feature_id = reference_value(feature_identifier(feature) or "")
        if not feature_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        runway_id = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "associatedRunway"
            ),
            None,
        )
        airport_id = runway_airports.get(runway_id) if runway_id else None
        indicator = airport_indicators.get(airport_id) if airport_id else None
        if indicator:
            indicators[feature_id] = indicator
    return indicators


def apply_runway_element_aerodrome_reference(
    connection: sqlite3.Connection,
    table: str,
    feature_type: str,
    feature_id: str,
    values: dict[str, object],
    runway_element_indicators: dict[str, str] | None,
) -> str | None:
    """Populate a runway element's aerodrome indicator via associatedRunway."""
    if feature_type != "RunwayElement" or not runway_element_indicators:
        return None
    column = "associatedAerodrome_locationIndicatorICAO"
    if column not in table_columns(connection, table):
        return None
    indicator = runway_element_indicators.get(reference_value(feature_id))
    if not indicator:
        return None
    values[column] = indicator
    return column


def collect_taxiway_designators(members: list[ET.Element]) -> dict[str, str]:
    """Index Taxiway designators by Taxiway UUID."""
    designators: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "Taxiway":
            continue
        feature_id = reference_value(feature_identifier(feature) or "")
        if not feature_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        designator = next(
            (
                scalar_text(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "designator"
            ),
            None,
        )
        if designator:
            designators[feature_id] = designator
    return designators


def collect_runway_designators(members: list[ET.Element]) -> dict[str, str]:
    """Index Runway designators by Runway UUID."""
    designators: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "Runway":
            continue
        feature_id = reference_value(feature_identifier(feature) or "")
        if not feature_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        designator = next(
            (
                scalar_text(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "designator"
            ),
            None,
        )
        if designator:
            designators[feature_id] = designator
    return designators


def apply_runway_direction_usedrunway_reference(
    connection: sqlite3.Connection,
    table: str,
    feature_type: str,
    values: dict[str, object],
    runway_designators: dict[str, str] | None,
) -> str | None:
    """Populate RunwayDirection.usedRunway_designator via the usedRunway link."""
    if feature_type != "RunwayDirection" or not runway_designators:
        return None
    column = "usedRunway_designator"
    if column not in table_columns(connection, table):
        return None
    runway_id = values.get("usedRunway")
    if runway_id is None:
        return None
    designator = runway_designators.get(reference_value(str(runway_id)))
    if not designator:
        return None
    values[column] = designator
    return column


def collect_marked_runways(members: list[ET.Element]) -> dict[str, str]:
    """Index each RunwayMarking's target Runway UUID via ``markedRunway``."""
    marked_runways: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "RunwayMarking":
            continue
        feature_id = reference_value(feature_identifier(feature) or "")
        if not feature_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        runway_id = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "markedRunway"
            ),
            None,
        )
        if runway_id:
            marked_runways[feature_id] = runway_id
    return marked_runways


def collect_runway_marking_designators(
    members: list[ET.Element],
    runway_designators: dict[str, str],
) -> dict[str, str]:
    """Resolve each RunwayMarking's Runway designator via ``markedRunway``."""
    if not runway_designators:
        return {}
    designators: dict[str, str] = {}
    for marking_id, runway_id in collect_marked_runways(members).items():
        designator = runway_designators.get(runway_id)
        if designator:
            designators[marking_id] = designator
    return designators


def collect_runway_marking_aerodrome_indicators(
    members: list[ET.Element],
    airport_indicators: dict[str, str],
) -> dict[str, str]:
    """Resolve aerodrome indicators for RunwayMarking features.

    A marking links to its Runway through ``markedRunway`` and the Runway links
    to its aerodrome through ``associatedAirportHeliport``. The resulting map is
    keyed by RunwayMarking UUID.
    """
    if not airport_indicators:
        return {}

    runway_airports = collect_runway_airports(members)
    indicators: dict[str, str] = {}
    for marking_id, runway_id in collect_marked_runways(members).items():
        airport_id = runway_airports.get(runway_id)
        indicator = airport_indicators.get(airport_id) if airport_id else None
        if indicator:
            indicators[marking_id] = indicator
    return indicators


def apply_runway_marking_designator_reference(
    connection: sqlite3.Connection,
    table: str,
    feature_type: str,
    feature_id: str,
    values: dict[str, object],
    runway_marking_designators: dict[str, str] | None,
) -> str | None:
    """Populate RunwayMarking.markedRunway_designator via markedRunway."""
    if feature_type != "RunwayMarking" or not runway_marking_designators:
        return None
    column = "markedRunway_designator"
    if column not in table_columns(connection, table):
        return None
    designator = runway_marking_designators.get(reference_value(feature_id))
    if not designator:
        return None
    values[column] = designator
    return column


def apply_runway_marking_aerodrome_reference(
    connection: sqlite3.Connection,
    table: str,
    feature_type: str,
    feature_id: str,
    values: dict[str, object],
    runway_marking_indicators: dict[str, str] | None,
) -> str | None:
    """Populate a runway marking's aerodrome indicator via markedRunway."""
    if feature_type != "RunwayMarking" or not runway_marking_indicators:
        return None
    column = "associatedAerodrome_locationIndicatorICAO"
    if column not in table_columns(connection, table):
        return None
    indicator = runway_marking_indicators.get(reference_value(feature_id))
    if not indicator:
        return None
    values[column] = indicator
    return column


def collect_runway_direction_centreline_points(
    members: list[ET.Element],
) -> dict[str, dict[str, str]]:
    """Map RunwayDirection UUIDs to their key RunwayCentrelinePoint UUIDs.

    Links are resolved by following RunwayCentrelinePoint.onRunway (or
    isLocatedOn) to the RunwayDirection and selecting by AIXM role:
    - threshold: role THR (preferred) or DISTHR
    - runwayEnd: role END
    - departureEndOfRunway: role START_RUN
    """
    refs: dict[str, dict[str, str]] = {}
    role_rank = {"THR": 2, "DISTHR": 1, "END": 1, "START_RUN": 1}
    role_to_field = {
        "THR": "threshold",
        "DISTHR": "threshold",
        "END": "runwayEnd",
        "START_RUN": "departureEndOfRunway",
    }
    chosen_rank: dict[tuple[str, str], int] = {}
    for feature in members:
        if local_name(feature.tag) != "RunwayCentrelinePoint":
            continue
        feature_id = reference_value(feature_identifier(feature) or "")
        if not feature_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        direction_id = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) in {"onRunway", "isLocatedOn"}
            ),
            None,
        )
        role = next(
            (
                scalar_text(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "role"
            ),
            None,
        )
        field = role_to_field.get(role or "")
        if not direction_id or not field:
            continue
        rank = role_rank.get(role or "", 0)
        key = (direction_id, field)
        if key in chosen_rank and rank <= chosen_rank[key]:
            continue
        refs.setdefault(direction_id, {})[field] = feature_id
        chosen_rank[key] = rank
    return refs


def apply_runway_direction_centreline_references(
    connection: sqlite3.Connection,
    table: str,
    feature_type: str,
    feature_id: str,
    values: dict[str, object],
    runway_direction_points: dict[str, dict[str, str]] | None,
) -> list[str]:
    """Populate RunwayDirection links to its threshold/end centreline points."""
    if feature_type != "RunwayDirection" or not runway_direction_points:
        return []
    refs = runway_direction_points.get(reference_value(feature_id))
    if not refs:
        return []
    columns = table_columns(connection, table)
    applied: list[str] = []
    for column in ("threshold", "runwayEnd", "departureEndOfRunway"):
        point_id = refs.get(column)
        if point_id and column in columns:
            values[column] = point_id
            applied.append(column)
    return applied


def record_cross_feature_provenance(
    report: MigrationReport,
    members: list[ET.Element],
    airport_indicators: dict[str, str],
    apron_element_indicators: dict[str, str],
    approach_direction_designators: dict[str, str],
    approach_aerodrome_indicators: dict[str, str],
    runway_centreline_indicators: dict[str, str],
    runway_direction_light_system_indicators: dict[str, str],
    runway_element_indicators: dict[str, str],
    runway_marking_designators: dict[str, str],
    runway_marking_indicators: dict[str, str],
    runway_direction_runways: dict[str, str],
    runway_designators: dict[str, str],
    arresting_direction_runways: dict[str, str],
    runway_airports: dict[str, str],
    guidance_indicators: dict[str, str],
    guidance_marking_indicators: dict[str, str],
    hosted_organisation_ids: dict[str, str],
    hosted_organisation_names: dict[str, str],
) -> None:
    """Record linked AIXM sources that supply derived AGFS attributes."""

    for feature in members:
        feature_type = local_name(feature.tag)
        feature_id = reference_value(feature_identifier(feature) or "")
        if not feature_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )

        if feature_type == "ArrestingGear":
            direction_id = next(
                (
                    element_reference(element)
                    for element in time_slice.iter()
                    if local_name(element.tag) in {"isUsedOn", "runwayDirection"}
                ),
                None,
            )
            agfs_table = (
                "ArrestingGearPolygon"
                if any(
                    local_name(candidate.tag) == "ElevatedSurface"
                    for candidate in feature.iter()
                )
                else "ArrestingGearLineString"
            )
            if direction_id:
                direction_id = reference_value(direction_id)
                report.record_relationship(
                    "RunwayDirection",
                    agfs_table,
                    {
                        "id": feature_id,
                        "inUsedOnRunwayDirection": direction_id,
                    },
                    {
                        "ArrestingGear > timeSlice"
                        " > ArrestingGearTimeSlice > runwayDirection":
                        "inUsedOnRunwayDirection"
                    },
                )
                runway_id = arresting_direction_runways.get(direction_id)
                runway_id = reference_value(runway_id or "")
                if runway_id:
                    airport_id = runway_airports.get(runway_id)
                    if airport_id:
                        indicator = airport_indicators.get(reference_value(airport_id))
                        if indicator:
                            report.record_relationship(
                                "AirportHeliport",
                                agfs_table,
                                {
                                    "id": feature_id,
                                    "associatedAerodrome_locationIndicatorICAO": indicator,
                                },
                                {
                                    "ArrestingGear > runwayDirection"
                                    " > RunwayDirection > usedRunway"
                                    " > Runway > associatedAirportHeliport"
                                    " > AirportHeliport > locationIndicatorICAO":
                                    "associatedAerodrome_locationIndicatorICAO"
                                },
                            )

        elif feature_type == "GuidanceLineMarking":
            indicator = guidance_marking_indicators.get(feature_id)
            if indicator:
                agfs_table = (
                    "GuidanceLineMarkingPolygon"
                    if any(
                        local_name(candidate.tag) == "ElevatedSurface"
                        for candidate in feature.iter()
                    )
                    else "GuidanceLineMarkingLine"
                )
                report.record_relationship(
                    "AirportHeliport",
                    agfs_table,
                    {
                        "id": feature_id,
                        "associatedAerodrome_locationIndicatorICAO": indicator,
                    },
                    {
                        "GuidanceLineMarking > markedGuidanceLine"
                        " > GuidanceLine > AirportHeliport"
                        " > locationIndicatorICAO":
                        "associatedAerodrome_locationIndicatorICAO"
                    },
                )

        elif feature_type == "GuidanceLine":
            indicator = guidance_indicators.get(feature_id)
            if indicator:
                connection_source = None
                for connection_name in (
                    "connectedApron",
                    "connectedTaxiway",
                    "connectedStand",
                    "connectedRunwayCentrelinePoint",
                ):
                    connection_id = next(
                        (
                            element_reference(element)
                            for element in time_slice.iter()
                            if local_name(element.tag) == connection_name
                        ),
                        None,
                    )
                    if connection_id:
                        connection_source = connection_name
                        break
                report.record_relationship(
                    "AirportHeliport",
                    "GuidanceLine",
                    {
                        "id": feature_id,
                        "associatedAerodrome_locationIndicatorICAO": indicator,
                    },
                    {
                        (
                            f"GuidanceLine > timeSlice"
                            f" > GuidanceLineTimeSlice > {connection_source}"
                            " > AirportHeliport > locationIndicatorICAO"
                            if connection_source
                            else "GuidanceLine > connected element"
                            " > AirportHeliport > locationIndicatorICAO"
                        ):
                        "associatedAerodrome_locationIndicatorICAO"
                    },
                )

        elif feature_type == "AircraftStand":
            apron_id = next(
                (
                    element_reference(element)
                    for element in time_slice.iter()
                    if local_name(element.tag) == "apronLocation"
                ),
                None,
            )
            if apron_id:
                apron_id = reference_value(apron_id)
                indicator = apron_element_indicators.get(apron_id)
                if indicator:
                    airport_id = next(
                        (
                            candidate
                            for candidate, candidate_indicator in airport_indicators.items()
                            if candidate_indicator == indicator
                        ),
                        None,
                    )
                    if airport_id:
                        report.record_relationship(
                            "AirportHeliport",
                            "AircraftStand",
                            {
                                "id": feature_id,
                                "associatedAerodrome_locationIndicatorICAO": indicator,
                            },
                            {
                                AERODROME_INDICATOR_PATH:
                                "associatedAerodrome_locationIndicatorICAO"
                            },
                        )
                report.record_relationship(
                    "ApronElement",
                    "AircraftStand",
                    {"id": feature_id, "apronElementLocation": apron_id},
                    {APRON_LOCATION_SOURCE_PATH: "apronElementLocation"},
                )

        elif feature_type == "ApproachLightingSystem":
            designator = approach_direction_designators.get(feature_id)
            if designator:
                report.record_relationship(
                    "RunwayDirection",
                    "ApproachLightingSystem",
                    {
                        "id": feature_id,
                        "servedRunwayDirection_designator": designator,
                    },
                    {
                        APPROACH_LIGHTING_SERVED_DIRECTION_SOURCE_PATH:
                        "servedRunwayDirection_designator"
                    },
                )
            indicator = approach_aerodrome_indicators.get(feature_id)
            if indicator:
                report.record_relationship(
                    "AirportHeliport",
                    "ApproachLightingSystem",
                    {
                        "id": feature_id,
                        "associatedAerodrome_locationIndicatorICAO": indicator,
                    },
                    {
                        APPROACH_LIGHTING_AERODROME_SOURCE_PATH:
                        "associatedAerodrome_locationIndicatorICAO"
                    },
                )

        elif feature_type == "RunwayCentrelinePoint":
            indicator = runway_centreline_indicators.get(feature_id)
            if indicator:
                report.record_relationship(
                    "AirportHeliport",
                    "RunwayCentrelinePoint",
                    {
                        "id": feature_id,
                        "associatedAerodrome_locationIndicatorICAO": indicator,
                    },
                    {
                        RUNWAY_CENTRELINE_AERODROME_SOURCE_PATH:
                        "associatedAerodrome_locationIndicatorICAO"
                    },
                )
            direction_id = next(
                (
                    element_reference(element)
                    for element in time_slice.iter()
                    if local_name(element.tag) in {"onRunway", "isLocatedOn"}
                ),
                None,
            )
            role = next(
                (
                    scalar_text(element)
                    for element in time_slice.iter()
                    if local_name(element.tag) == "role"
                ),
                None,
            )
            if direction_id and role:
                destination = {
                    "THR": "threshold",
                    "DISTHR": "threshold",
                    "END": "runwayEnd",
                    "START_RUN": "departureEndOfRunway",
                }.get(role)
                if destination:
                    report.record_relationship(
                        "RunwayCentrelinePoint",
                        "RunwayDirection",
                        {
                            "id": reference_value(direction_id),
                            destination: feature_id,
                        },
                        {
                            RUNWAY_CENTRELINE_ONRUNWAY_SOURCE_PATH:
                            destination
                        },
                    )

        elif feature_type == "RunwayDirectionLightSystem":
            indicator = runway_direction_light_system_indicators.get(feature_id)
            if indicator:
                report.record_relationship(
                    "AirportHeliport",
                    "RunwayDirectionLightSystem",
                    {
                        "id": feature_id,
                        "associatedAerodrome_locationIndicatorICAO": indicator,
                    },
                    {
                        RUNWAY_DIRECTION_LIGHT_SYSTEM_AERODROME_SOURCE_PATH:
                        "associatedAerodrome_locationIndicatorICAO"
                    },
                )
            direction_id = next(
                (
                    element_reference(element)
                    for element in time_slice.iter()
                    if local_name(element.tag) == "associatedRunwayDirection"
                ),
                None,
            )
            if direction_id:
                report.record_relationship(
                    "RunwayDirection",
                    "RunwayDirectionLightSystem",
                    {
                        "id": feature_id,
                        "associatedRunwayDirection": reference_value(direction_id),
                    },
                    {"associatedRunwayDirection": "associatedRunwayDirection"},
                )

        elif feature_type == "VisualGlideSlopeIndicator":
            direction_id = next(
                (
                    element_reference(element)
                    for element in time_slice.iter()
                    if local_name(element.tag) == "runwayDirection"
                ),
                None,
            )
            if direction_id:
                report.record_relationship(
                    "RunwayDirection",
                    "VisualGlideSlopeIndicator",
                    {
                        "id": feature_id,
                        "associatedRunwayDirection": reference_value(direction_id),
                    },
                    {"runwayDirection": "associatedRunwayDirection"},
                )

        elif feature_type == "RunwayDirection":
            runway_id = next(
                (
                    element_reference(element)
                    for element in time_slice.iter()
                    if local_name(element.tag) == "usedRunway"
                ),
                None,
            )
            if runway_id:
                designator = runway_designators.get(reference_value(runway_id))
                if designator:
                    report.record_relationship(
                        "Runway",
                        "RunwayDirection",
                        {
                            "id": feature_id,
                            "usedRunway_designator": designator,
                        },
                        {
                            RUNWAY_DIRECTION_USEDRUNWAY_DESIGNATOR_SOURCE_PATH:
                            "usedRunway_designator"
                        },
                    )

        elif feature_type == "RunwayElement":
            indicator = runway_element_indicators.get(feature_id)
            if indicator:
                report.record_relationship(
                    "AirportHeliport",
                    "RunwayElement",
                    {
                        "id": feature_id,
                        "associatedAerodrome_locationIndicatorICAO": indicator,
                    },
                    {
                        RUNWAY_ELEMENT_AERODROME_SOURCE_PATH:
                        "associatedAerodrome_locationIndicatorICAO"
                    },
                )
            runway_id = next(
                (
                    element_reference(element)
                    for element in time_slice.iter()
                    if local_name(element.tag) == "associatedRunway"
                ),
                None,
            )
            if runway_id:
                report.record_relationship(
                    "Runway",
                    "RunwayElement",
                    {
                        "id": feature_id,
                        "associatedRunway": reference_value(runway_id),
                    },
                    {"associatedRunway": "associatedRunway"},
                )

        elif feature_type == "RunwayMarking":
            designator = runway_marking_designators.get(feature_id)
            if designator:
                report.record_relationship(
                    "Runway",
                    "RunwayMarking",
                    {
                        "id": feature_id,
                        "markedRunway_designator": designator,
                    },
                    {
                        RUNWAY_MARKING_DESIGNATOR_SOURCE_PATH:
                        "markedRunway_designator"
                    },
                )
            indicator = runway_marking_indicators.get(feature_id)
            if indicator:
                report.record_relationship(
                    "AirportHeliport",
                    "RunwayMarking",
                    {
                        "id": feature_id,
                        "associatedAerodrome_locationIndicatorICAO": indicator,
                    },
                    {
                        RUNWAY_MARKING_AERODROME_SOURCE_PATH:
                        "associatedAerodrome_locationIndicatorICAO"
                    },
                )
            runway_id = next(
                (
                    element_reference(element)
                    for element in time_slice.iter()
                    if local_name(element.tag) == "markedRunway"
                ),
                None,
            )
            if runway_id:
                report.record_relationship(
                    "Runway",
                    "RunwayMarking",
                    {
                        "id": feature_id,
                        "markedRunway_designator":
                        runway_marking_designators.get(feature_id),
                    },
                    {"markedRunway": "markedRunway_designator"},
                )


def collect_runway_direction_runways(
    members: list[ET.Element],
) -> dict[str, str]:
    """Index the Runway UUID used by each RunwayDirection."""
    direction_runways: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "RunwayDirection":
            continue
        feature_id = reference_value(feature_identifier(feature) or "")
        if not feature_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        runway_id = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "usedRunway"
            ),
            None,
        )
        if runway_id:
            direction_runways[feature_id] = runway_id
    return direction_runways


def collect_approach_lighting_references(
    members: list[ET.Element],
    airport_indicators: dict[str, str],
) -> tuple[dict[str, str], dict[str, str]]:
    """Resolve served RunwayDirection designators and aerodromes."""
    direction_designators: dict[str, str] = {}
    direction_runways: dict[str, str] = {}

    for feature in members:
        if local_name(feature.tag) != "RunwayDirection":
            continue
        direction_id = reference_value(feature_identifier(feature) or "")
        if not direction_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        designator = next(
            (
                scalar_text(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "designator"
            ),
            None,
        )
        if designator:
            direction_designators[direction_id] = designator
        runway_id = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "usedRunway"
            ),
            None,
        )
        if runway_id:
            direction_runways[direction_id] = runway_id

    runway_airports = collect_runway_airports(members)
    served_designators: dict[str, str] = {}
    served_indicators: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "ApproachLightingSystem":
            continue
        approach_id = reference_value(feature_identifier(feature) or "")
        if not approach_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        direction_id = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "servedRunwayDirection"
            ),
            None,
        )
        if not direction_id:
            continue
        direction_id = reference_value(direction_id)
        designator = direction_designators.get(direction_id)
        if designator:
            served_designators[approach_id] = designator
        runway_id = direction_runways.get(direction_id)
        airport_id = runway_airports.get(reference_value(runway_id or ""))
        indicator = airport_indicators.get(reference_value(airport_id or ""))
        if indicator:
            served_indicators[approach_id] = indicator

    return served_designators, served_indicators


def apply_approach_lighting_references(
    connection: sqlite3.Connection,
    table: str,
    feature_type: str,
    feature_id: str,
    values: dict[str, object],
    served_direction_designators: dict[str, str] | None,
    served_aerodrome_indicators: dict[str, str] | None,
) -> tuple[str | None, str | None]:
    """Populate ApproachLightingSystem runway-direction and aerodrome fields."""
    if feature_type != "ApproachLightingSystem":
        return None, None
    columns = table_columns(connection, table)
    designator_column = None
    aerodrome_column = None
    approach_id = reference_value(feature_id)

    designator = (served_direction_designators or {}).get(approach_id)
    if designator and "servedRunwayDirection_designator" in columns:
        values["servedRunwayDirection_designator"] = designator
        designator_column = "servedRunwayDirection_designator"

    indicator = (served_aerodrome_indicators or {}).get(approach_id)
    if indicator and "associatedAerodrome_locationIndicatorICAO" in columns:
        values["associatedAerodrome_locationIndicatorICAO"] = indicator
        aerodrome_column = "associatedAerodrome_locationIndicatorICAO"

    return designator_column, aerodrome_column


def collect_guidance_line_aerodrome_indicators(
    members: list[ET.Element],
    airport_indicators: dict[str, str],
    runway_centreline_indicators: dict[str, str],
) -> dict[str, str]:
    """Resolve GuidanceLine aerodromes from every supported connection type."""
    apron_airports: dict[str, str] = {}
    taxiway_airports: dict[str, str] = {}
    apron_element_aprons: dict[str, str] = {}
    stand_apron_elements: dict[str, str] = {}

    for feature in members:
        feature_type = local_name(feature.tag)
        feature_id = reference_value(feature_identifier(feature) or "")
        if not feature_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        if feature_type == "Apron":
            airport_id = next(
                (
                    element_reference(element)
                    for element in time_slice.iter()
                    if local_name(element.tag) == "associatedAirportHeliport"
                ),
                None,
            )
            if airport_id:
                apron_airports[feature_id] = reference_value(airport_id)
        elif feature_type == "Taxiway":
            airport_id = next(
                (
                    element_reference(element)
                    for element in time_slice.iter()
                    if local_name(element.tag) == "associatedAirportHeliport"
                ),
                None,
            )
            if airport_id:
                taxiway_airports[feature_id] = reference_value(airport_id)
        elif feature_type == "ApronElement":
            apron_id = next(
                (
                    element_reference(element)
                    for element in time_slice.iter()
                    if local_name(element.tag) == "associatedApron"
                ),
                None,
            )
            if apron_id:
                apron_element_aprons[feature_id] = reference_value(apron_id)
        elif feature_type == "AircraftStand":
            apron_element_id = next(
                (
                    element_reference(element)
                    for element in time_slice.iter()
                    if local_name(element.tag) == "apronLocation"
                ),
                None,
            )
            if apron_element_id:
                stand_apron_elements[feature_id] = reference_value(apron_element_id)

    indicators: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "GuidanceLine":
            continue
        guidance_id = reference_value(feature_identifier(feature) or "")
        if not guidance_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        indicator = None
        for connection_name in (
            "connectedApron",
            "connectedTaxiway",
            "connectedStand",
            "connectedRunwayCentrelinePoint",
        ):
            connection_id = next(
                (
                    element_reference(element)
                    for element in time_slice.iter()
                    if local_name(element.tag) == connection_name
                ),
                None,
            )
            if not connection_id:
                continue
            connection_id = reference_value(connection_id)
            airport_id = None
            if connection_name == "connectedApron":
                airport_id = apron_airports.get(connection_id)
            elif connection_name == "connectedTaxiway":
                airport_id = taxiway_airports.get(connection_id)
            elif connection_name == "connectedStand":
                apron_element_id = stand_apron_elements.get(connection_id)
                apron_id = (
                    apron_element_aprons.get(apron_element_id)
                    if apron_element_id
                    else None
                )
                airport_id = apron_airports.get(apron_id) if apron_id else None
            elif connection_name == "connectedRunwayCentrelinePoint":
                indicator = runway_centreline_indicators.get(connection_id)
            if airport_id:
                indicator = airport_indicators.get(reference_value(airport_id))
            if indicator:
                break
        if indicator:
            indicators[guidance_id] = indicator
    return indicators


def collect_guidance_line_marking_aerodrome_indicators(
    members: list[ET.Element],
    guidance_indicators: dict[str, str],
) -> dict[str, str]:
    """Resolve marking aerodromes through markedGuidanceLine."""
    indicators: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "GuidanceLineMarking":
            continue
        marking_id = reference_value(feature_identifier(feature) or "")
        if not marking_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        guidance_id = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "markedGuidanceLine"
            ),
            None,
        )
        if guidance_id:
            indicator = guidance_indicators.get(reference_value(guidance_id))
            if indicator:
                indicators[marking_id] = indicator
    return indicators


def apply_guidance_line_aerodrome_reference(
    connection: sqlite3.Connection,
    table: str,
    feature_type: str,
    feature_id: str,
    values: dict[str, object],
    guidance_indicators: dict[str, str] | None,
) -> str | None:
    if feature_type != "GuidanceLine" or not guidance_indicators:
        return None
    column = "associatedAerodrome_locationIndicatorICAO"
    if column not in table_columns(connection, table):
        return None
    indicator = guidance_indicators.get(reference_value(feature_id))
    if not indicator:
        return None
    values[column] = indicator
    return column


def collect_runway_centreline_aerodrome_indicators(
    members: list[ET.Element],
    airport_indicators: dict[str, str],
) -> dict[str, str]:
    """Resolve aerodrome indicators for RunwayCentrelinePoint features.

    A centreline point links to a RunwayDirection through ``onRunway``, the
    direction links to its Runway through ``usedRunway``, and the Runway links
    to its aerodrome through ``associatedAirportHeliport``. The resulting map is
    keyed by RunwayCentrelinePoint UUID.
    """
    if not airport_indicators:
        return {}

    runway_airports = collect_runway_airports(members)

    direction_runways: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "RunwayDirection":
            continue
        feature_id = reference_value(feature_identifier(feature) or "")
        if not feature_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        runway_id = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "usedRunway"
            ),
            None,
        )
        if runway_id:
            direction_runways[feature_id] = runway_id

    indicators: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "RunwayCentrelinePoint":
            continue
        feature_id = reference_value(feature_identifier(feature) or "")
        if not feature_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        direction_id = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) in {"onRunway", "isLocatedOn"}
            ),
            None,
        )
        runway_id = direction_runways.get(direction_id) if direction_id else None
        airport_id = runway_airports.get(runway_id) if runway_id else None
        indicator = airport_indicators.get(airport_id) if airport_id else None
        if indicator:
            indicators[feature_id] = indicator
    return indicators


def apply_runway_centreline_aerodrome_reference(
    connection: sqlite3.Connection,
    table: str,
    feature_type: str,
    feature_id: str,
    values: dict[str, object],
    runway_centreline_indicators: dict[str, str] | None,
) -> str | None:
    """Populate a centreline point's aerodrome indicator via onRunway/usedRunway."""
    if feature_type != "RunwayCentrelinePoint" or not runway_centreline_indicators:
        return None
    column = "associatedAerodrome_locationIndicatorICAO"
    if column not in table_columns(connection, table):
        return None
    indicator = runway_centreline_indicators.get(reference_value(feature_id))
    if not indicator:
        return None
    values[column] = indicator
    return column


def collect_runway_direction_light_system_aerodrome_indicators(
    members: list[ET.Element],
    airport_indicators: dict[str, str],
) -> dict[str, str]:
    """Resolve aerodrome indicators for RunwayDirectionLightSystem features.

    A light system links to a RunwayDirection through ``associatedRunwayDirection``,
    the direction links to its Runway through ``usedRunway``, and the Runway links
    to its aerodrome through ``associatedAirportHeliport``. The resulting map is
    keyed by RunwayDirectionLightSystem UUID.
    """
    if not airport_indicators:
        return {}

    runway_airports = collect_runway_airports(members)

    direction_runways: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "RunwayDirection":
            continue
        feature_id = reference_value(feature_identifier(feature) or "")
        if not feature_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        runway_id = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "usedRunway"
            ),
            None,
        )
        if runway_id:
            direction_runways[feature_id] = runway_id

    indicators: dict[str, str] = {}
    for feature in members:
        if local_name(feature.tag) != "RunwayDirectionLightSystem":
            continue
        feature_id = reference_value(feature_identifier(feature) or "")
        if not feature_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        direction_id = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "associatedRunwayDirection"
            ),
            None,
        )
        runway_id = direction_runways.get(direction_id) if direction_id else None
        airport_id = runway_airports.get(runway_id) if runway_id else None
        indicator = airport_indicators.get(airport_id) if airport_id else None
        if indicator:
            indicators[feature_id] = indicator
    return indicators


def apply_runway_direction_light_system_aerodrome_reference(
    connection: sqlite3.Connection,
    table: str,
    feature_type: str,
    feature_id: str,
    values: dict[str, object],
    runway_direction_light_system_indicators: dict[str, str] | None,
) -> str | None:
    """Populate a light system's aerodrome indicator via associatedRunwayDirection."""
    if feature_type != "RunwayDirectionLightSystem" or not runway_direction_light_system_indicators:
        return None
    column = "associatedAerodrome_locationIndicatorICAO"
    if column not in table_columns(connection, table):
        return None
    indicator = runway_direction_light_system_indicators.get(reference_value(feature_id))
    if not indicator:
        return None
    values[column] = indicator
    return column


def apply_apron_element_apron_reference(
    connection: sqlite3.Connection,
    table: str,
    feature_type: str,
    values: dict[str, object],
) -> str | None:
    """Copy the AIXM ``associatedApron`` link into the AGFS identifier field."""
    if feature_type != "ApronElement" or values.get("associatedApron") is None:
        return None
    column = "associatedApron_identifier"
    if column not in table_columns(connection, table):
        return None
    values[column] = reference_value(str(values["associatedApron"]))
    return column


def apply_apron_element_aerodrome_reference(
    connection: sqlite3.Connection,
    table: str,
    feature_type: str,
    feature_id: str,
    values: dict[str, object],
    apron_element_indicators: dict[str, str] | None,
) -> str | None:
    """Populate the ApronElement aerodrome indicator through its Apron link."""
    if feature_type != "ApronElement" or not apron_element_indicators:
        return None
    column = "associatedAerodrome_locationIndicatorICAO"
    if column not in table_columns(connection, table):
        return None
    indicator = apron_element_indicators.get(reference_value(feature_id))
    if not indicator:
        return None
    values[column] = indicator
    return column


def collect_apron_supply_services(
    members: list[ET.Element],
) -> tuple[dict[str, str], list[dict[str, object]]]:
    """Resolve AirportSuppliesService fuel categories by feature UUID."""
    categories_by_service: dict[str, str] = {}
    contributions: list[dict[str, object]] = []
    for feature in members:
        if local_name(feature.tag) != "AirportSuppliesService":
            continue
        service_id = reference_value(feature_identifier(feature) or "")
        if not service_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        category = next(
            (
                scalar_text(category)
                for fuel_supply in time_slice.iter()
                if local_name(fuel_supply.tag) == "fuelSupply"
                for fuel in fuel_supply
                if local_name(fuel.tag) == "Fuel"
                for category in fuel
                if local_name(category.tag) == "category"
                and scalar_text(category) is not None
            ),
            None,
        )
        if category is None:
            continue
        categories_by_service[service_id] = category
        contributions.append(
            {
                "type": "AirportSuppliesService",
                "id": service_id,
                "values": {"fuelSupply_category": category},
                "mapping": {
                    APRON_SUPPLY_SERVICE_SOURCE_PATH: "fuelSupply_category"
                },
            }
        )
    return categories_by_service, contributions


def apply_apron_element_supply_service(
    connection: sqlite3.Connection,
    table: str,
    feature_type: str,
    time_slice: ET.Element,
    values: dict[str, object],
    categories_by_service: dict[str, str] | None,
) -> str | None:
    """Populate ApronElement fuelSupply_category through supplyService."""
    if feature_type != "ApronElement" or not categories_by_service:
        return None
    column = "fuelSupply_category"
    if column not in table_columns(connection, table):
        return None
    service_id = next(
        (
            element_reference(element)
            for element in time_slice.iter()
            if local_name(element.tag) == "supplyService"
        ),
        None,
    )
    if not service_id:
        return None
    category = categories_by_service.get(service_id)
    if category is None:
        return None
    values[column] = category
    return column


def collect_stand_marking_contexts(
    members: list[ET.Element],
    apron_element_indicators: dict[str, str],
) -> dict[str, dict[str, str]]:
    """Resolve stand designators and aerodromes for StandMarking features."""
    stand_contexts: dict[str, dict[str, str]] = {}
    stand_details: dict[str, dict[str, str]] = {}
    for feature in members:
        if local_name(feature.tag) != "AircraftStand":
            continue
        stand_id = feature_identifier(feature)
        if not stand_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        designator = next(
            (
                scalar_text(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "designator"
            ),
            None,
        )
        apron_id = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "apronLocation"
            ),
            None,
        )
        context: dict[str, str] = {}
        if designator:
            context["designator"] = designator
        if apron_id:
            indicator = apron_element_indicators.get(reference_value(apron_id))
            if indicator:
                context["associatedAerodrome_locationIndicatorICAO"] = indicator
        stand_details[stand_id] = context

    for feature in members:
        if local_name(feature.tag) != "StandMarking":
            continue
        marking_id = feature_identifier(feature)
        if not marking_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        marked_stands = unique_references(
            element_reference(element)
            for element in time_slice.iter()
            if local_name(element.tag) == "markedStand"
        )
        for stand_id in marked_stands:
            context = stand_details.get(reference_value(stand_id))
            if context:
                stand_contexts[marking_id] = dict(context)
                break
    return stand_contexts


def collect_stand_markings(
    members: list[ET.Element],
) -> tuple[dict[str, list[dict[str, object]]], list[dict[str, object]]]:
    """Index StandMarking features by the stand they mark via ``markedStand``.

    Legacy embed collector retained for backwards-compatible relationship
    indexing. StandMarking is imported as a standalone AGFS collection.
    """
    markings_by_stand: dict[str, list[dict[str, object]]] = {}
    contributions: list[dict[str, object]] = []
    for feature in members:
        if local_name(feature.tag) != "StandMarking":
            continue
        marking_id = element_reference(feature)
        if not marking_id:
            continue
        time_slice = next(
            (child for child in feature if local_name(child.tag) == "timeSlice"),
            feature,
        )
        stands = unique_references(
            element_reference(element)
            for element in time_slice.iter()
            if local_name(element.tag) == "markedStand"
        )
        if not stands:
            continue
        marking_standard = next(
            (
                scalar_text(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "markingICAOStandard"
            ),
            None,
        )
        record: dict[str, object] = {"identifier": marking_id}
        if marking_standard is not None:
            record["markingICAOStandard"] = marking_standard
        for stand in stands:
            records = markings_by_stand.setdefault(stand, [])
            if record not in records:
                records.append(record)
        contributions.append(
            {
                "type": "StandMarking",
                "id": marking_id,
                "stands": stands,
                "records": [dict(record)],
            }
        )
    return markings_by_stand, contributions


def apply_aircraft_stand_markings(
    connection: sqlite3.Connection,
    table: str,
    feature_type: str,
    feature_id: str,
    values: dict[str, object],
    stand_markings: dict[str, list[dict[str, object]]] | None,
) -> str | None:
    """Write linked StandMarking features into the AGFS JSON column."""
    if feature_type != "AircraftStand" or not stand_markings:
        return None
    records = stand_markings.get(reference_value(feature_id))
    if not records:
        return None
    column = "standMarking"
    if column not in table_columns(connection, table):
        return None
    values[column] = json.dumps(records, ensure_ascii=False)
    return column


def apply_airspace_unit_reference(
    connection: sqlite3.Connection,
    table: str,
    feature_type: str,
    feature_id: str,
    values: dict[str, object],
    airspace_units: dict[str, str] | None,
) -> str | None:
    """Copy the ATS unit selected from an AirTrafficControlService link.

    Returns the AGFS column that received the reference, if any, so the report
    can attribute the value to ``AIRSPACE_UNIT_SOURCE_PATH``.
    """
    if feature_type != "Airspace" or not airspace_units:
        return None
    unit = airspace_units.get(feature_id)
    if not unit:
        return None
    columns = table_columns(connection, table)
    column = next(
        (name for name in ("ATSUnit", "ATSUnitID") if name in columns),
        None,
    )
    if column:
        values[column] = unit
    return column


def apply_airspace_services_reference(
    connection: sqlite3.Connection,
    table: str,
    feature_type: str,
    feature_id: str,
    values: dict[str, object],
    airspace_services: dict[str, list[str]] | None,
) -> str | None:
    """Copy all associated ATM service identifiers onto an airspace."""
    if feature_type != "Airspace" or not airspace_services:
        return None
    service_ids = airspace_services.get(feature_id)
    if not service_ids:
        return None
    columns = table_columns(connection, table)
    if "Services" not in columns:
        return None
    values["Services"] = json.dumps(service_ids, ensure_ascii=False)
    return "Services"


def import_feature(
    connection: sqlite3.Connection,
    gpkg: Path,
    feature: ET.Element,
    available: set[str],
    geometries: dict[str, tuple[str, str]],
    report: MigrationReport | None = None,
    geometry_index: AixmGeometryIndex | None = None,
    owner_state=None,
    airspace_units: dict[str, str] | None = None,
    airspace_services: dict[str, list[str]] | None = None,
    unit_names: dict[str, str] | None = None,
    channels: dict[str, list[str]] | None = None,
    unit_service_callsigns: dict[str, list[dict[str, object]]] | None = None,
    apron_element_indicators: dict[str, str] | None = None,
    stand_markings: dict[str, list[dict[str, object]]] | None = None,
    stand_marking_contexts: dict[str, dict[str, str]] | None = None,
    apron_supply_services: dict[str, str] | None = None,
    airport_indicators: dict[str, str] | None = None,
    runway_centreline_indicators: dict[str, str] | None = None,
    runway_designators: dict[str, str] | None = None,
    runway_direction_points: dict[str, dict[str, str]] | None = None,
    runway_direction_runways: dict[str, str] | None = None,
    taxiway_designators: dict[str, str] | None = None,
    runway_direction_light_system_indicators: dict[str, str] | None = None,
    approach_direction_designators: dict[str, str] | None = None,
    approach_aerodrome_indicators: dict[str, str] | None = None,
    runway_element_indicators: dict[str, str] | None = None,
    runway_marking_designators: dict[str, str] | None = None,
    runway_marking_indicators: dict[str, str] | None = None,
    arresting_direction_runways: dict[str, str] | None = None,
    runway_airports: dict[str, str] | None = None,
    runway_protect_area_indicators: dict[str, str] | None = None,
    guidance_indicators: dict[str, str] | None = None,
    guidance_marking_indicators: dict[str, str] | None = None,
    hosted_organisation_ids: dict[str, str] | None = None,
    hosted_organisation_names: dict[str, str] | None = None,
) -> str | None:
    feature_type = local_name(feature.tag)
    table = target_table(feature_type, available, feature)
    if table is None:
        return None
    feature_id = feature_identifier(feature)
    if not feature_id:
        return None
    values: dict[str, object] = {"id": feature_id}
    if feature_type == "VerticalStructure":
        columns = table_columns(connection, table)
        if "identifier" in columns:
            values["identifier"] = feature_id
    time_slice = next((child for child in feature if local_name(child.tag) == "timeSlice"), feature)
    flatten(time_slice, values)
    normalize_elevated_point_values(time_slice, values)
    normalize_elevated_curve_values(time_slice, values)
    if feature_type == "ApronElement":
        normalize_apron_element_values(time_slice, values)
    if feature_type in {"ApronElement", "RunwayElement"}:
        normalize_elevated_surface_values(time_slice, values)
    if feature_type in {"ApronElement", "Runway", "RunwayElement"}:
        normalize_surface_characteristics_values(time_slice, values)
    normalize_temporal_values(time_slice, values)
    normalize_limit_values(time_slice, values)
    normalize_last_revision_values(values)
    if feature_type == "ArrestingGear":
        for measurement in ("length", "width", "distanceFromThreshold"):
            value_element = next(
                (
                    element
                    for element in time_slice.iter()
                    if local_name(element.tag) == measurement
                ),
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
        status = next(
            (
                scalar_text(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "status"
            ),
            None,
        )
        if status:
            values["lifecycleStageStatus"] = status
        direction_id = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) in {"isUsedOn", "runwayDirection"}
            ),
            None,
        )
        if direction_id:
            direction_id = reference_value(direction_id)
            values["inUsedOnRunwayDirection"] = direction_id
            runway_id = (
                arresting_direction_runways.get(direction_id)
                if arresting_direction_runways
                else None
            )
            airport_id = (
                runway_airports.get(reference_value(runway_id or ""))
                if runway_airports
                else None
            )
            indicator = (
                airport_indicators.get(reference_value(airport_id or ""))
                if airport_indicators
                else None
            )
            if indicator:
                values["associatedAerodrome_locationIndicatorICAO"] = indicator
    if feature_type == "Airspace":
        normalize_airspace_values(time_slice, values)
        # AirspaceActivation (activation/status/schedule) only applies to
        # airspaces; units use UnitAvailability instead.
        normalize_activation_values(time_slice, values)
    if feature_type == "Unit":
        normalize_unit_values(time_slice, values)
        apply_unit_service_callsign(
            connection,
            table,
            feature_type,
            feature_id,
            values,
            unit_service_callsigns,
        )
    if feature_type in AIRSPACE_SERVICE_TYPES:
        normalize_atm_service_values(
            feature_type,
            time_slice,
            values,
            unit_names,
            channels,
        )
    if feature_type == "OrganisationAuthority":
        normalize_organisation_contact(time_slice, values)
    if feature_type == "VerticalStructure":
        normalize_vertical_structure_values(time_slice, values)
        organisation_id = (
            hosted_organisation_ids.get(feature_id)
            if hosted_organisation_ids
            else None
        )
        if organisation_id:
            values["responsibleOrganisation"] = organisation_id
            organisation_name = (
                hosted_organisation_names.get(feature_id)
                if hosted_organisation_names
                else None
            )
            if organisation_name:
                values["responsibleOrganisation_name"] = organisation_name
    if feature_type == "GuidanceLineMarking":
        normalize_guidance_line_marking_values(time_slice, values)
        normalize_elevated_surface_values(time_slice, values)
        indicator = (guidance_marking_indicators or {}).get(
            reference_value(feature_id)
        )
        if indicator:
            values["associatedAerodrome_locationIndicatorICAO"] = indicator
    if feature_type == "RunwayMarking":
        if table == "LandAndHoldShortOperationsMarking":
            normalize_land_and_hold_short_marking_values(
                time_slice,
                values,
                runway_designators,
                taxiway_designators,
                runway_airports,
                airport_indicators,
            )
        else:
            normalize_runway_marking_values(time_slice, values)
    if feature_type == "LandAndHoldShortOperationsMarking":
        normalize_land_and_hold_short_marking_values(
            time_slice,
            values,
            runway_designators,
            taxiway_designators,
            runway_airports,
            airport_indicators,
        )
    if feature_type == "RunwayBlastPad":
        normalize_elevated_surface_values(time_slice, values)
        normalize_runway_blast_pad_values(
            time_slice,
            values,
            runway_direction_runways,
            runway_airports,
            airport_indicators,
        )
    if feature_type == "RunwayProtectArea":
        normalize_runway_protect_area_values(
            time_slice,
            values,
            runway_direction_runways,
            runway_airports,
            airport_indicators,
        )
    if feature_type == "RunwayProtectAreaLightSystem":
        normalize_elevated_point_values(time_slice, values)
        lighted_area = next(
            (
                element_reference(candidate)
                for candidate in time_slice.iter()
                if local_name(candidate.tag) == "lightedArea"
            ),
            None,
        )
        area_id = reference_value(lighted_area or "")
        indicator = (
            runway_protect_area_indicators.get(area_id)
            if area_id and runway_protect_area_indicators
            else None
        )
        if indicator:
            values["associatedAerodrome_locationIndicatorICAO"] = indicator
    if feature_type == "StandMarking":
        context = (stand_marking_contexts or {}).get(feature_id, {})
        if context.get("designator"):
            values["designator"] = context["designator"]
        if context.get("associatedAerodrome_locationIndicatorICAO"):
            values["associatedAerodrome_locationIndicatorICAO"] = context[
                "associatedAerodrome_locationIndicatorICAO"
            ]
        for marking_element in time_slice.iter():
            if local_name(marking_element.tag) != "MarkingElement":
                continue
            for child in marking_element:
                name = local_name(child.tag)
                if name in {"colour", "style"}:
                    value = scalar_text(child)
                    if value:
                        values[name] = value
    if feature_type == "VerticalStructure":
        organisation_id = (
            hosted_organisation_ids.get(feature_id)
            if hosted_organisation_ids
            else None
        )
        if organisation_id:
            organisation_name = hosted_organisation_names.get(feature_id)
            values: dict[str, object] = {
                "id": feature_id,
                "responsibleOrganisation": organisation_id,
            }
            if organisation_name:
                values["responsibleOrganisation_name"] = organisation_name
            mapping = {
                "VerticalStructure > timeSlice"
                " > <TimeSlice> > hostedOrganisation":
                "responsibleOrganisation",
            }
            if organisation_name:
                mapping[
                    "OrganisationAuthority > timeSlice"
                    " > OrganisationAuthorityTimeSlice > name"
                ] = "responsibleOrganisation_name"
            report.record_relationship(
                "OrganisationAuthority",
                "Obstacle",
                values,
                mapping,
            )

    elif feature_type == "AircraftStand":
        has_position = any(
            local_name(candidate.tag) == "ElevatedPoint"
            for candidate in time_slice.iter()
        )
        if not has_position:
            return None
        apron_location = values.get("apronLocation")
        if apron_location is not None:
            values["apronElementLocation"] = apron_location
    apron_element_apron_column = apply_apron_element_apron_reference(
        connection, table, feature_type, values
    )
    apron_element_aerodrome_column = apply_apron_element_aerodrome_reference(
        connection,
        table,
        feature_type,
        feature_id,
        values,
        apron_element_indicators,
    )
    apron_supply_service_column = apply_apron_element_supply_service(
        connection,
        table,
        feature_type,
        time_slice,
        values,
        apron_supply_services,
    )
    runway_aerodrome_column = apply_runway_aerodrome_reference(
        connection,
        table,
        feature_type,
        values,
        airport_indicators,
    )
    runway_centreline_aerodrome_column = (
        apply_runway_centreline_aerodrome_reference(
            connection,
            table,
            feature_type,
            feature_id,
            values,
            runway_centreline_indicators,
        )
    )
    runway_direction_light_system_aerodrome_column = (
        apply_runway_direction_light_system_aerodrome_reference(
            connection,
            table,
            feature_type,
            feature_id,
            values,
            runway_direction_light_system_indicators,
        )
    )
    runway_element_aerodrome_column = apply_runway_element_aerodrome_reference(
        connection,
        table,
        feature_type,
        feature_id,
        values,
        runway_element_indicators,
    )
    runway_marking_designator_column = apply_runway_marking_designator_reference(
        connection,
        table,
        feature_type,
        feature_id,
        values,
        runway_marking_designators,
    )
    runway_marking_aerodrome_column = apply_runway_marking_aerodrome_reference(
        connection,
        table,
        feature_type,
        feature_id,
        values,
        runway_marking_indicators,
    )
    runway_direction_usedrunway_column = apply_runway_direction_usedrunway_reference(
        connection,
        table,
        feature_type,
        values,
        runway_designators,
    )
    runway_direction_centreline_columns = apply_runway_direction_centreline_references(
        connection,
        table,
        feature_type,
        feature_id,
        values,
        runway_direction_points,
    )
    approach_direction_column = None
    approach_aerodrome_column = None
    if feature_type == "ApproachLightingSystem":
        normalize_approach_lighting_system_values(time_slice, values)
        approach_direction_column, approach_aerodrome_column = (
            apply_approach_lighting_references(
                connection,
                table,
                feature_type,
                feature_id,
                values,
                approach_direction_designators,
                approach_aerodrome_indicators,
            )
        )
    if feature_type == "VisualGlideSlopeIndicator":
        normalize_visual_glide_slope_indicator_values(time_slice, values)
    if feature_type == "Runway":
        normalize_runway_values(time_slice, values)
    if feature_type == "RunwayDirection":
        normalize_runway_direction_values(time_slice, values)
    guidance_aerodrome_column = None
    if feature_type == "GuidanceLine":
        guidance_aerodrome_column = apply_guidance_line_aerodrome_reference(
            connection,
            table,
            feature_type,
            feature_id,
            values,
            guidance_indicators,
        )
    if feature_type == "RunwayDirectionLightSystem":
        normalize_runway_direction_light_system_values(time_slice, values)
    if feature_type == "RunwayCentrelinePoint":
        normalize_runway_centreline_point_values(
            time_slice, values, runway_direction_runways
        )
    if feature_type == "RunwayElement":
        associated_runway = values.get("associatedRunway")
        if associated_runway is not None:
            columns = table_columns(connection, table)
            runway_reference_column = next(
                (
                    column
                    for column in ("associatedRunway", "associatedRunway_identifier")
                    if column in columns
                ),
                None,
            )
            if runway_reference_column:
                values[runway_reference_column] = reference_value(
                    str(associated_runway)
                )
    mapping = (
        feature_field_mapping(
            connection,
            table,
            time_slice,
            values,
            feature_type,
            path_prefix=feature_type,
        )
        if report is not None
        else {}
    )
    airspace_services_column = apply_airspace_services_reference(
        connection,
        table,
        feature_type,
        feature_id,
        values,
        airspace_services,
    )
    if airspace_services_column:
        mapping["Services"] = airspace_services_column
    if feature_type == "GuidanceLineMarking":
        marked_guidance = next(
            (
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "markedGuidanceLine"
            ),
            None,
        )
        if marked_guidance:
            mapping[
                "GuidanceLineMarking > timeSlice"
                " > GuidanceLineMarkingTimeSlice"
                " > markedGuidanceLine"
            ] = "markedGuidanceLine"
        if "associatedAerodrome_locationIndicatorICAO" in values:
            mapping[
                "GuidanceLineMarking > markedGuidanceLine"
                " > GuidanceLine > AirportHeliport"
                " > locationIndicatorICAO"
            ] = "associatedAerodrome_locationIndicatorICAO"
    if feature_type == "ArrestingGear":
        inner_slice = next(
            (
                child
                for child in time_slice
                if local_name(child.tag).endswith("TimeSlice")
            ),
            time_slice,
        )
        base = f"ArrestingGear > timeSlice > {local_name(inner_slice.tag)}"
        if "lifecycleStageStatus" in values:
            mapping[f"{base} > status"] = "lifecycleStageStatus"
        if "inUsedOnRunwayDirection" in values:
            mapping[f"{base} > runwayDirection"] = "inUsedOnRunwayDirection"
        if "associatedAerodrome_locationIndicatorICAO" in values:
            mapping[
                "ArrestingGear > isUsedOn > RunwayDirection"
                " > usedRunway > Runway"
                " > associatedAirportHeliport > AirportHeliport"
                " > locationIndicatorICAO"
            ] = "associatedAerodrome_locationIndicatorICAO"
    aerodrome_column = apply_aircraft_stand_aerodrome_reference(
        feature_type, values, apron_element_indicators
    )
    if aerodrome_column:
        mapping[AERODROME_INDICATOR_PATH] = aerodrome_column
    if apron_element_apron_column:
        # Use one stable lineage path instead of the generated path with the
        # repeated ``timeSlice`` segment.
        for source in [
            source
            for source, destination in mapping.items()
            if destination == apron_element_apron_column
        ]:
            del mapping[source]
        mapping[APRON_ELEMENT_APRON_SOURCE_PATH] = apron_element_apron_column
    if apron_element_aerodrome_column:
        for source in [
            source
            for source, destination in mapping.items()
            if destination == apron_element_aerodrome_column
        ]:
            del mapping[source]
        mapping[APRON_ELEMENT_AERODROME_SOURCE_PATH] = apron_element_aerodrome_column
    if runway_aerodrome_column:
        for source in [
            source
            for source, destination in mapping.items()
            if destination == runway_aerodrome_column
            or source.endswith(" > associatedAirportHeliport")
        ]:
            del mapping[source]
        mapping[RUNWAY_AERODROME_SOURCE_PATH] = runway_aerodrome_column
    if runway_centreline_aerodrome_column:
        for source in [
            source
            for source, destination in mapping.items()
            if destination == runway_centreline_aerodrome_column
            or source.endswith(" > onRunway")
        ]:
            del mapping[source]
        mapping[RUNWAY_CENTRELINE_AERODROME_SOURCE_PATH] = (
            runway_centreline_aerodrome_column
        )
    if runway_direction_light_system_aerodrome_column:
        for source in [
            source
            for source, destination in mapping.items()
            if destination == runway_direction_light_system_aerodrome_column
        ]:
            del mapping[source]
        mapping[RUNWAY_DIRECTION_LIGHT_SYSTEM_AERODROME_SOURCE_PATH] = (
            runway_direction_light_system_aerodrome_column
        )
    if runway_element_aerodrome_column:
        for source in [
            source
            for source, destination in mapping.items()
            if destination == runway_element_aerodrome_column
        ]:
            del mapping[source]
        mapping[RUNWAY_ELEMENT_AERODROME_SOURCE_PATH] = runway_element_aerodrome_column
    if runway_marking_designator_column:
        for source in [
            source
            for source, destination in mapping.items()
            if destination == runway_marking_designator_column
            or source.endswith(" > markedRunway")
        ]:
            del mapping[source]
        mapping[RUNWAY_MARKING_DESIGNATOR_SOURCE_PATH] = (
            runway_marking_designator_column
        )
    if runway_marking_aerodrome_column:
        for source in [
            source
            for source, destination in mapping.items()
            if destination == runway_marking_aerodrome_column
        ]:
            del mapping[source]
        mapping[RUNWAY_MARKING_AERODROME_SOURCE_PATH] = (
            runway_marking_aerodrome_column
        )
    if runway_direction_usedrunway_column:
        for source in [
            source
            for source, destination in mapping.items()
            if destination == runway_direction_usedrunway_column
            or source.endswith(" > usedRunway")
        ]:
            del mapping[source]
        mapping[RUNWAY_DIRECTION_USEDRUNWAY_DESIGNATOR_SOURCE_PATH] = (
            runway_direction_usedrunway_column
        )
    for column in runway_direction_centreline_columns:
        for source in [
            source
            for source, destination in mapping.items()
            if destination == column
        ]:
            del mapping[source]
        if column == "threshold":
            mapping[RUNWAY_DIRECTION_THRESHOLD_SOURCE_PATH] = column
        elif column == "runwayEnd":
            mapping[RUNWAY_DIRECTION_RUNWAY_END_SOURCE_PATH] = column
        elif column == "departureEndOfRunway":
            mapping[RUNWAY_DIRECTION_DEPARTURE_END_SOURCE_PATH] = column
    if feature_type == "RunwayCentrelinePoint":
        declared_distance_column = "associatedDeclaredDistances"
        if declared_distance_column in table_columns(connection, table):
            for source in [
                source
                for source in mapping
                if " > associatedDeclaredDistance" in f" > {source} > "
            ]:
                del mapping[source]
            mapping[RUNWAY_CENTRELINE_DECLARED_DISTANCE_SOURCE_PATH] = (
                declared_distance_column
            )
        on_runway_column = "onRunway_identifier"
        if on_runway_column in table_columns(connection, table):
            for source in [
                source
                for source in mapping
                if source.endswith(" > onRunway") or source.endswith(" > isLocatedOn")
            ]:
                del mapping[source]
            mapping[RUNWAY_CENTRELINE_ONRUNWAY_SOURCE_PATH] = on_runway_column
    if approach_direction_column:
        for source in [
            source
            for source, destination in mapping.items()
            if destination == approach_direction_column
        ]:
            del mapping[source]
        mapping[APPROACH_LIGHTING_SERVED_DIRECTION_SOURCE_PATH] = (
            approach_direction_column
        )
    if approach_aerodrome_column:
        mapping[APPROACH_LIGHTING_AERODROME_SOURCE_PATH] = (
            approach_aerodrome_column
        )
    if guidance_aerodrome_column:
        mapping[
            "GuidanceLine > connectedApron|connectedTaxiway"
            "|connectedStand|connectedRunwayCentrelinePoint"
            " > AirportHeliport > locationIndicatorICAO"
        ] = guidance_aerodrome_column
    if feature_type == "RunwayBlastPad" and (
        "associatedAerodrome_locationIndicatorICAO" in values
    ):
        mapping[RUNWAY_BLAST_PAD_SOURCE_PATH] = (
            "associatedAerodrome_locationIndicatorICAO"
        )
    if feature_type == "RunwayBlastPad" and "usedRunwayDirection_identifier" in values:
        mapping[
            "RunwayBlastPad > timeSlice"
            " > RunwayBlastPadTimeSlice"
            " > usedRunwayDirection"
        ] = "usedRunwayDirection_identifier"
    if apron_supply_service_column:
        mapping[APRON_SUPPLY_SERVICE_SOURCE_PATH] = apron_supply_service_column
    if feature_type == "StandMarking":
        inner_slice = next(
            (
                child
                for child in time_slice
                if local_name(child.tag).endswith("TimeSlice")
            ),
            time_slice,
        )
        base = f"StandMarking > timeSlice > {local_name(inner_slice.tag)}"
        mapping.update(
            {
                f"{base} > element > MarkingElement > colour": "colour",
                f"{base} > element > MarkingElement > style": "style",
                f"{base} > markedStand": "designator",
            }
        )
        if "associatedAerodrome_locationIndicatorICAO" in table_columns(connection, table):
            mapping[STAND_MARKING_AERODROME_SOURCE_PATH] = (
                "associatedAerodrome_locationIndicatorICAO"
            )
    if feature_type == "VerticalStructure":
        columns = table_columns(connection, table)
        if "identifier" in columns:
            for source in [
                source
                for source, destination in mapping.items()
                if destination == "identifier"
            ]:
                del mapping[source]
            mapping["VerticalStructure > identifier"] = "identifier"
    values = {key: value for key, value in values.items() if key in table_columns(connection, table)}
    values["id"] = feature_id
    geometry = make_geometry(
        feature, geometries.get(table, ("", "", 0))[1], geometry_index, owner_state
    )
    write_row(connection, gpkg, table, values, geometry, geometries)
    if report is not None:
        report.record_feature(feature_type, table, feature_id, values, mapping, geometry)
    if feature_type == "AircraftStand" and "AircraftStandExtent" in available:
        extent = next(
            (
                candidate
                for candidate in time_slice.iter()
                if local_name(candidate.tag) == "ElevatedSurface"
                and any(
                    local_name(parent.tag) == "extent"
                    for parent in time_slice.iter()
                    for child in parent
                    if child is candidate
                )
            ),
            None,
        )
        if extent is None:
            extent = next(
                (
                    candidate
                    for candidate in time_slice.iter()
                    if local_name(candidate.tag) == "ElevatedSurface"
                ),
                None,
            )
        if extent is not None:
            extent_gml_id = extent.attrib.get(f"{{{GML}}}id")
            extent_id = reference_value(extent_gml_id) if extent_gml_id else f"{feature_id}-extent"
            extent_values: dict[str, object] = {"id": extent_id}
            normalize_nested_object_temporal_values(time_slice, extent_values)
            designator = values.get("designator")
            if designator is not None:
                extent_values["designator"] = designator
            apron_location = values.get("apronElementLocation")
            if apron_location is not None:
                indicator = (
                    apron_element_indicators.get(str(apron_location))
                    if apron_element_indicators
                    else None
                )
                if indicator:
                    extent_values["associatedAerodrome_locationIndicatorICAO"] = indicator
            extent_geometry = make_geometry(
                extent,
                geometries["AircraftStandExtent"][1],
                geometry_index,
                owner_state,
            )
            if extent_geometry is None:
                extent_geometry = make_polygon_from_xml_extent(extent)
            if extent_geometry is not None:
                write_row(
                    connection,
                    gpkg,
                    "AircraftStandExtent",
                    extent_values,
                    extent_geometry,
                    geometries,
                )
                inner_slice = next(
                    (
                        child
                        for child in time_slice
                        if local_name(child.tag).endswith("TimeSlice")
                    ),
                    time_slice,
                )
                inner_slice_name = local_name(inner_slice.tag)
                base = f"AircraftStand > timeSlice > {inner_slice_name}"
                extent_mapping: dict[str, str | None] = {
                    f"{base} > extent > ElevatedSurface (gml:id)": "id",
                    f"{base} > extent > ElevatedSurface": "geom",
                    f"{base} > designator": "designator",
                    f"{base} > validTime > TimePeriod > beginPosition":
                        "startValidity",
                    f"{base} > validTime > TimePeriod > endPosition":
                        "endValidity",
                    f"{base} > featureLifetime > TimePeriod > beginPosition":
                        "startEntityLifetime",
                    f"{base} > featureLifetime > TimePeriod > endPosition":
                        "endEntityLifetime",
                    f"{base} > interpretation": "interpretation",
                    f"{base} > sequenceNumber": "lastRevision",
                }
                if "associatedAerodrome_locationIndicatorICAO" in extent_values:
                    extent_mapping[AERODROME_INDICATOR_PATH] = (
                        "associatedAerodrome_locationIndicatorICAO"
                    )
                if report is not None:
                    report.record_feature(
                        "AircraftStand",
                        "AircraftStandExtent",
                        extent_id,
                        extent_values,
                        extent_mapping,
                        extent_geometry,
                    )
    return table


def import_nested_light_elements(
    connection: sqlite3.Connection,
    gpkg: Path,
    parent_feature: ET.Element,
    time_slice: ET.Element,
    available: set[str],
    geometries: dict[str, tuple[str, str, int]],
    report: MigrationReport | None = None,
    geometry_index: AixmGeometryIndex | None = None,
    owner_state=None,
) -> int:
    if "LightElement" not in available:
        return 0
    obstacle_id = feature_identifier(parent_feature)
    if not obstacle_id:
        return 0
    imported_count = 0
    inner_time_slice = next(
        (child for child in time_slice if local_name(child.tag).endswith("TimeSlice")),
        time_slice,
    )
    parent_type = local_name(parent_feature.tag)
    parent_slice_name = local_name(inner_time_slice.tag)
    parent_base = f"{parent_type} > timeSlice > {parent_slice_name}"

    def import_one(
        light_element: ET.Element,
        light_system_id: str,
        light_system_table: str,
        path_prefix: str,
    ) -> bool:
        nonlocal imported_count
        light_id = light_element.attrib.get(f"{{{GML}}}id")
        if not light_id:
            return False
        values: dict[str, object] = {
            "id": light_id,
            "lightSystemID": light_system_id,
            "lightSystemID_type": light_system_table,
        }
        flatten(light_element, values)
        normalize_elevated_point_values(light_element, values)
        normalize_nested_light_element_temporal_values(time_slice, values)
        mapping = (
            feature_field_mapping(
                connection,
                "LightElement",
                light_element,
                values,
                "LightElement",
                path_prefix,
            )
            if report is not None
            else {}
        )
        parent_temporal_destinations = {
            "startValidity",
            "endValidity",
            "startEntityLifetime",
            "endEntityLifetime",
            "interpretation",
            "lastRevision",
        }
        for source in [
            source
            for source, destination in mapping.items()
            if destination in parent_temporal_destinations
        ]:
            del mapping[source]
        mapping.update(
            {
                f"{parent_base} > validTime > TimePeriod > beginPosition":
                    "startValidity",
                f"{parent_base} > validTime > TimePeriod > endPosition":
                    "endValidity",
                f"{parent_base} > featureLifetime > TimePeriod > beginPosition":
                    "startEntityLifetime",
                f"{parent_base} > featureLifetime > TimePeriod > endPosition":
                    "endEntityLifetime",
                f"{parent_base} > interpretation":
                    "interpretation",
                f"{parent_base} > sequenceNumber":
                    "lastRevision",
            }
        )
        if light_system_table.startswith("ObstaclePart"):
            mapping[f"{light_system_table}"] = "lightSystemID_type"
            mapping[f"{light_system_table} > id"] = "lightSystemID"
        else:
            mapping[f"{parent_type}"] = "lightSystemID_type"
            mapping[f"{parent_type} > identifier"] = "lightSystemID"
        values = {
            key: value
            for key, value in values.items()
            if key in table_columns(connection, "LightElement")
        }
        values["id"] = light_id
        values["lightSystemID"] = light_system_id
        values["lightSystemID_type"] = light_system_table
        geometry = make_geometry(
            light_element, geometries["LightElement"][1], geometry_index, owner_state
        )
        if geometry is None:
            return False
        write_row(connection, gpkg, "LightElement", values, geometry, geometries)
        if report is not None:
            report.record_feature(
                "LightElement", "LightElement", light_id, values, mapping, geometry
            )
            relationship_type = (
                light_system_table
                if light_system_table.startswith("ObstaclePart")
                else parent_type
            )
            relationship_mapping = (
                {
                    f"{light_system_table} > id": "lightSystemID",
                    f"{light_system_table}": "lightSystemID_type",
                }
                if light_system_table.startswith("ObstaclePart")
                else {
                    f"{parent_type} > identifier": "lightSystemID",
                    f"{parent_type}": "lightSystemID_type",
                }
            )
            report.record_relationship(
                relationship_type,
                "LightElement",
                {
                    "id": light_id,
                    "lightSystemID": light_system_id,
                    "lightSystemID_type": light_system_table,
                },
                relationship_mapping,
            )
        imported_count += 1
        return True

    if parent_type == "VerticalStructure":
        parts = parent_feature.findall(f".//{{{AIXM}}}VerticalStructurePart")
        for index, part in enumerate(parts, start=1):
            part_id = f"{obstacle_id}-part-{index}"
            part_table_name = part_table(part)
            if not part_table_name or part_table_name not in available:
                continue
            part_path = (
                f"VerticalStructure > timeSlice > {parent_slice_name}"
                f" > part > VerticalStructurePart"
            )
            for light_element in part.iter():
                if local_name(light_element.tag) == "LightElement":
                    import_one(
                        light_element,
                        part_id,
                        part_table_name,
                        part_path,
                    )
        return imported_count

    parent_agfs_type = target_table(parent_type, available, parent_feature)
    if not parent_agfs_type:
        return 0
    path_prefix = f"{parent_type} > timeSlice > {parent_slice_name} > element"
    for light_element in time_slice.iter():
        if local_name(light_element.tag) == "LightElement":
            import_one(
                light_element,
                obstacle_id,
                parent_agfs_type,
                path_prefix,
            )
    return imported_count


def main() -> None:
    global AIXM, MESSAGE

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--xml", type=Path, default=DEFAULT_XML)
    parser.add_argument(
        "--reference-xml",
        type=Path,
        action="append",
        default=[],
        help=(
            "Additional AIXM file used only to resolve xlinks (e.g. a separate "
            "GeoBorder dataset). May be repeated."
        ),
    )
    parser.add_argument(
        "--schemas",
        type=Path,
        default=DEFAULT_SCHEMAS_DIR,
        help="Folder with AGFS JSON schemas used to create the GeoPackage.",
    )
    parser.add_argument(
        "--agfs-version",
        default=DEFAULT_AGFS_VERSION,
        help="AGFS schema version used for the import.",
    )
    parser.add_argument(
        "--gpkg",
        type=Path,
        default=DEFAULT_OUTPUT_GPKG,
        help="Output GeoPackage that receives the imported features.",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="HTML dashboard path (default: <gpkg>.report.html).",
    )
    args = parser.parse_args()
    started = time.perf_counter()

    reference_paths = [path.resolve() for path in args.reference_xml]
    for path in reference_paths:
        if not path.is_file():
            parser.error(f"Reference AIXM file not found: {path}")

    schemas = args.schemas.resolve()
    output = args.gpkg.resolve()
    if not schemas.is_dir():
        parser.error(f"AGFS schemas folder not found: {schemas}")
    print(f"Reading AIXM source: {args.xml.resolve()}", flush=True)
    for path in reference_paths:
        print(f"Reading xlink reference: {path}", flush=True)
    print(f"Reading AGFS schemas: {schemas}", flush=True)
    schema_files, layer_count, skipped_schemas = create_geopackage_from_schemas(
        schemas, output
    )
    print(
        f"Created GeoPackage with {layer_count} AGFS collections "
        f"from {schema_files} schema files ({skipped_schemas} collection wrappers skipped).",
        flush=True,
    )

    report_path = (args.report or output.with_suffix(".report.html")).resolve()
    tree = ET.parse(args.xml)
    AIXM, MESSAGE = detect_aixm_namespaces(tree)
    print(f"Detected AIXM namespace: {AIXM}", flush=True)
    geometry_index = AixmGeometryIndex([args.xml, *reference_paths])
    report = MigrationReport(args.xml.resolve(), output, schemas, args.agfs_version)
    table_columns_by_name: dict[str, set[str]] = {}
    with sqlite3.connect(output) as connection:
        available = {row[0] for row in connection.execute("SELECT table_name FROM gpkg_contents")}
        geometries = geometry_info(connection)
        table_columns_by_name = {
            table: table_columns(connection, table) for table in available
        }
        trigger_sql = suspend_spatial_triggers(connection)
        members = [
            child
            for member in tree.findall(f".//{{{MESSAGE}}}hasMember")
            for child in member
            if child.tag.startswith(f"{{{AIXM}}}")
        ]
        total_features = len(members)
        relationship_enabled = any(
            table in available for table in ("ATSAirspace", "SpecialActivityAirspace")
        )
        unit_names = collect_unit_names(members)
        organisation_names = collect_organisation_names(members)
        (
            hosted_organisation_ids,
            hosted_organisation_names,
            hosted_organisation_contributions,
        ) = collect_hosted_organisation_references(
            members,
            organisation_names,
        )
        for feature in members:
            service_type = local_name(feature.tag)
            if service_type not in AIRSPACE_SERVICE_TYPES:
                continue
            service_id = feature_identifier(feature)
            if not service_id:
                continue
            time_slice = next(
                (
                    child
                    for child in feature
                    if local_name(child.tag) == "timeSlice"
                ),
                feature,
            )
            provider_ids = unique_references(
                element_reference(element)
                for element in time_slice.iter()
                if local_name(element.tag) == "serviceProvider"
            )
            for provider_id in provider_ids:
                unit_name = unit_names.get(provider_id)
                if not unit_name:
                    continue
                report.record_relationship(
                    "Unit",
                    "ATMService",
                    {"id": service_id, "unitName": unit_name},
                    {UNIT_NAME_SOURCE_PATH: "unitName"},
                )
        airspace_units: dict[str, str] = {}
        relationship_services: list[dict[str, object]] = []
        airspace_services: dict[str, list[str]] = {}
        if relationship_enabled:
            (
                airspace_services,
                relationship_services,
                relationship_warnings,
            ) = collect_airspace_service_associations(members, available)
            relationship_links: list[dict[str, object]] = []
            for airspace_id, service_ids in airspace_services.items():
                for service_id in service_ids:
                    relationship_links.append(
                        {
                            "service": service_id,
                            "airspace": airspace_id,
                            "status": "applied",
                        }
                    )
            report.record_relationships(relationship_links, relationship_warnings)
        unit_service_callsigns: dict[str, list[dict[str, object]]] = {}
        service_callsign_contributions: list[dict[str, object]] = []
        if "ATSUnit" in available:
            unit_service_callsigns, service_callsign_contributions = (
                collect_unit_service_callsigns(members)
            )
        unit_ids = {
            feature_id
            for feature in members
            if local_name(feature.tag) == "Unit"
            for feature_id in [feature_identifier(feature)]
            if feature_id
        }
        channels = radio_communication_channels(members)
        callsign_column = (
            "service"
            if "service" in table_columns_by_name.get("ATSUnit", set())
            else None
        )
        reported_service_callsigns = [
            contribution
            for contribution in service_callsign_contributions
            if callsign_column
            and any(provider in unit_ids for provider in contribution["providers"])
        ]
        reported_service_types = {
            str(contribution["type"]) for contribution in reported_service_callsigns
        }
        apron_element_indicators: dict[str, str] = {}
        apron_relationship_contributions: list[dict[str, object]] = []
        airport_indicators: dict[str, str] = {}
        if {
            "AircraftStand",
            "ApronElement",
            "Runway",
            "RunwayElement",
            "RunwayDirection",
            "RunwayCentrelinePoint",
            "RunwayDirectionLightSystem",
            "RunwayMarking",
            "ArrestingGear",
            "RunwayBlastPad",
            "RunwayProtectArea",
            "RunwayProtectAreaLightSystem",
        } & available:
            airport_indicators = collect_airport_indicators(members)
        approach_direction_designators: dict[str, str] = {}
        approach_aerodrome_indicators: dict[str, str] = {}
        if "ApproachLightingSystem" in available:
            (
                approach_direction_designators,
                approach_aerodrome_indicators,
            ) = collect_approach_lighting_references(
                members,
                airport_indicators,
            )
        if {"AircraftStand", "ApronElement"} & available:
            (
                apron_element_indicators,
                apron_relationship_contributions,
            ) = collect_apron_references(members, airport_indicators)
        stand_marking_contexts = (
            collect_stand_marking_contexts(members, apron_element_indicators)
            if "StandMarking" in available
            else {}
        )
        apron_element_columns = table_columns_by_name.get("ApronElement", set())
        reported_apron_relationships = [
            contribution
            for contribution in apron_relationship_contributions
            if (
                contribution["type"] == "Apron"
                and "associatedApron_identifier" in apron_element_columns
            ) or (
                contribution["type"] == "AirportHeliport"
                and "associatedAerodrome_locationIndicatorICAO" in apron_element_columns
            )
        ]
        runway_columns = table_columns_by_name.get("Runway", set())
        runway_aerodrome_column = (
            "associatedAerodrome_locationIndicatorICAO"
            if "associatedAerodrome_locationIndicatorICAO" in runway_columns
            else None
        )
        reported_runway_aerodromes = (
            collect_runway_aerodrome_references(members, airport_indicators)
            if "Runway" in available and runway_aerodrome_column
            else []
        )
        runway_centreline_indicators = (
            collect_runway_centreline_aerodrome_indicators(
                members, airport_indicators
            )
            if "RunwayCentrelinePoint" in available
            and "associatedAerodrome_locationIndicatorICAO"
            in table_columns_by_name.get("RunwayCentrelinePoint", set())
            else {}
        )
        guidance_indicators = (
            collect_guidance_line_aerodrome_indicators(
                members,
                airport_indicators,
                runway_centreline_indicators,
            )
            if "GuidanceLine" in available
            else {}
        )
        guidance_marking_indicators = (
            collect_guidance_line_marking_aerodrome_indicators(
                members,
                guidance_indicators,
            )
            if {
                "GuidanceLineMarkingLine",
                "GuidanceLineMarkingPolygon",
            } & available
            else {}
        )
        runway_direction_light_system_indicators = (
            collect_runway_direction_light_system_aerodrome_indicators(
                members, airport_indicators
            )
            if "RunwayDirectionLightSystem" in available
            and "associatedAerodrome_locationIndicatorICAO"
            in table_columns_by_name.get("RunwayDirectionLightSystem", set())
            else {}
        )
        runway_element_indicators = (
            collect_runway_element_aerodrome_indicators(members, airport_indicators)
            if "RunwayElement" in available
            and "associatedAerodrome_locationIndicatorICAO"
            in table_columns_by_name.get("RunwayElement", set())
            else {}
        )
        runway_designators = (
            collect_runway_designators(members)
            if (
                "RunwayDirection" in available
                and "usedRunway_designator"
                in table_columns_by_name.get("RunwayDirection", set())
            )
            or (
                "RunwayMarking" in available
                and "markedRunway_designator"
                in table_columns_by_name.get("RunwayMarking", set())
            )
            else {}
        )
        taxiway_designators = (
            collect_taxiway_designators(members)
            if "protectedTaxiway_designator"
            in table_columns_by_name.get(
                "LandAndHoldShortOperationsMarking", set()
            )
            else {}
        )
        runway_marking_designators = (
            collect_runway_marking_designators(members, runway_designators)
            if "RunwayMarking" in available
            and "markedRunway_designator"
            in table_columns_by_name.get("RunwayMarking", set())
            else {}
        )
        runway_marking_indicators = (
            collect_runway_marking_aerodrome_indicators(
                members, airport_indicators
            )
            if "RunwayMarking" in available
            and "associatedAerodrome_locationIndicatorICAO"
            in table_columns_by_name.get("RunwayMarking", set())
            else {}
        )
        runway_direction_points = (
            collect_runway_direction_centreline_points(members)
            if "RunwayDirection" in available
            and {"threshold", "runwayEnd", "departureEndOfRunway"}
            & table_columns_by_name.get("RunwayDirection", set())
            else {}
        )
        runway_direction_runways = (
            collect_runway_direction_runways(members)
            if "RunwayCentrelinePoint" in available
            or "RunwayBlastPad" in available
            or "RunwayProtectArea" in available
            else {}
        )
        arresting_direction_runways = (
            collect_runway_direction_runways(members)
            if {"ArrestingGearPolygon", "ArrestingGearLineString"} & available
            else {}
        )
        runway_airports = (
            collect_runway_airports(members)
            if {
                "ArrestingGearPolygon",
                "ArrestingGearLineString",
                "RunwayBlastPad",
                "RunwayMarking",
                "LandAndHoldShortOperationsMarking",
                "RunwayProtectArea",
                "RunwayProtectAreaLightSystem",
            } & available
            else {}
        )
        runway_protect_area_indicators = (
            collect_runway_protect_area_aerodrome_indicators(
                members,
                runway_direction_runways,
                runway_airports,
                airport_indicators,
            )
            if "RunwayProtectArea" in available
            and "RunwayProtectAreaLightSystem" in available
            else {}
        )
        reported_apron_ids = {
            str(contribution["id"])
            for contribution in reported_apron_relationships
            if contribution["type"] == "Apron"
        }
        reported_airport_ids = {
            str(contribution["id"])
            for contribution in reported_apron_relationships
            if contribution["type"] == "AirportHeliport"
        } | {str(contribution["id"]) for contribution in reported_runway_aerodromes}
        apron_supply_services: dict[str, str] = {}
        apron_supply_contributions: list[dict[str, object]] = []
        if "ApronElement" in available:
            apron_supply_services, apron_supply_contributions = (
                collect_apron_supply_services(members)
            )
        reported_apron_supplies = [
            contribution
            for contribution in apron_supply_contributions
            if "fuelSupply_category" in apron_element_columns
        ]
        reported_apron_supply_ids = {
            str(contribution["id"]) for contribution in reported_apron_supplies
        }
        stand_markings: dict[str, list[dict[str, object]]] = {}
        stand_marking_contributions: list[dict[str, object]] = []
        if "AircraftStand" in available:
            stand_markings, stand_marking_contributions = collect_stand_markings(members)
        aircraft_stand_ids = {
            feature_id
            for feature in members
            if local_name(feature.tag) == "AircraftStand"
            for feature_id in [feature_identifier(feature)]
            if feature_id
        }
        stand_marking_column = (
            "standMarking"
            if "standMarking" in table_columns_by_name.get("AircraftStand", set())
            else None
        )
        reported_stand_markings = [
            contribution
            for contribution in stand_marking_contributions
            if stand_marking_column
            and any(stand in aircraft_stand_ids for stand in contribution["stands"])
        ]
        reported_stand_marking_ids = {
            str(contribution["id"]) for contribution in reported_stand_markings
        }
        record_cross_feature_provenance(
            report,
            members,
            airport_indicators,
            apron_element_indicators,
            approach_direction_designators,
            approach_aerodrome_indicators,
            runway_centreline_indicators,
            runway_direction_light_system_indicators,
            runway_element_indicators,
            runway_marking_designators,
            runway_marking_indicators,
            runway_direction_runways,
            runway_designators,
            arresting_direction_runways,
            runway_airports,
            guidance_indicators,
            guidance_marking_indicators,
            hosted_organisation_ids,
            hosted_organisation_names,
        )
        print(f"Processing {total_features} AIXM features...", flush=True)
        for position, feature in enumerate(members, start=1):
            completed = position - 1
            if completed and completed % 100 == 0:
                log_progress(
                    completed,
                    total_features,
                    len(report.features),
                    time.perf_counter() - started,
                )
            feature_type = local_name(feature.tag)
            table = target_table(feature_type, available, feature)
            if table is None:
                # Service descendants, linked StandMarking features, and the
                # Apron/AirportHeliport chain behind an ApronElement are
                # reported as relationships below, not as skipped features.
                marking_id = element_reference(feature)
                feature_id = reference_value(feature_identifier(feature) or "")
                reported_as_relationship = (
                    feature_type in reported_service_types
                    or (
                        feature_type == "StandMarking"
                        and marking_id in reported_stand_marking_ids
                    )
                    or (
                        feature_type == "Apron"
                        and feature_id in reported_apron_ids
                    )
                    or (
                        feature_type == "AirportHeliport"
                        and feature_id in reported_airport_ids
                    )
                    or (
                        feature_type == "AirportSuppliesService"
                        and feature_id in reported_apron_supply_ids
                    )
                )
                if not reported_as_relationship:
                    report.record_skip(feature_type)
                continue
            owner_state = geometry_index.state_for(feature)
            imported_table = import_feature(
                connection,
                output,
                feature,
                available,
                geometries,
                report,
                geometry_index,
                owner_state,
                airspace_units,
                airspace_services,
                unit_names,
                channels,
                unit_service_callsigns,
                apron_element_indicators,
                stand_markings,
                stand_marking_contexts,
                apron_supply_services,
                airport_indicators,
                runway_centreline_indicators,
                runway_designators,
                runway_direction_points,
                runway_direction_runways,
                taxiway_designators,
                runway_direction_light_system_indicators,
                approach_direction_designators,
                approach_aerodrome_indicators,
                runway_element_indicators,
                runway_marking_designators,
                runway_marking_indicators,
                arresting_direction_runways,
                runway_airports,
                runway_protect_area_indicators,
                guidance_indicators,
            )
            if imported_table is None:
                report.record_skip(feature_type)

            time_slice = next(
                (child for child in feature if local_name(child.tag) == "timeSlice"),
                feature,
            )
            import_nested_light_elements(
                connection,
                output,
                feature,
                time_slice,
                available,
                geometries,
                report,
                geometry_index,
                owner_state,
            )

            if feature_type == "VerticalStructure":
                obstacle_id = feature_identifier(feature)
                for index, part in enumerate(
                    feature.findall(f".//{{{AIXM}}}VerticalStructurePart"), start=1
                ):
                    table = part_table(part)
                    if table not in available:
                        report.record_skip("VerticalStructurePart")
                        continue
                    part_id = f"{obstacle_id}-part-{index}"
                    values: dict[str, object] = {"id": part_id, "isPartOf": obstacle_id}
                    obstacle_name = next(
                        (
                            scalar_text(child)
                            for child in time_slice.iter()
                            if local_name(child.tag) == "name"
                        ),
                        None,
                    )
                    if obstacle_name:
                        values["obstacle_name"] = obstacle_name
                    flatten(part, values)
                    normalize_nested_object_temporal_values(time_slice, values)
                    normalize_elevated_surface_values(part, values)
                    normalize_obstacle_part_vertical_values(part, values)
                    normalize_obstacle_part_elevation(values)
                    normalize_obstacle_part_mobile(part, values)
                    normalize_obstacle_part_lighting(part, values)
                    part_mapping = feature_field_mapping(
                        connection,
                        table,
                        part,
                        values,
                        "VerticalStructurePart",
                    )
                    inner_time_slice = next(
                        (
                            child
                            for child in time_slice
                            if local_name(child.tag).endswith("TimeSlice")
                        ),
                        time_slice,
                    )
                    parent_base = (
                        "VerticalStructure > timeSlice > "
                        f"{local_name(inner_time_slice.tag)}"
                    )
                    temporal_destinations = {
                        "startValidity",
                        "endValidity",
                        "startEntityLifetime",
                        "endEntityLifetime",
                        "interpretation",
                        "lastRevision",
                    }
                    for source in [
                        source
                        for source, destination in part_mapping.items()
                        if destination in temporal_destinations
                    ]:
                        del part_mapping[source]
                    part_mapping.update(
                        {
                            f"{parent_base} > name":
                                "obstacle_name",
                            f"{parent_base} > validTime > TimePeriod > beginPosition":
                                "startValidity",
                            f"{parent_base} > validTime > TimePeriod > endPosition":
                                "endValidity",
                            f"{parent_base} > featureLifetime > TimePeriod > beginPosition":
                                "startEntityLifetime",
                            f"{parent_base} > featureLifetime > TimePeriod > endPosition":
                                "endEntityLifetime",
                            f"{parent_base} > interpretation":
                                "interpretation",
                            f"{parent_base} > sequenceNumber":
                                "lastRevision",
                        }
                    )
                    values = {
                        key: value
                        for key, value in values.items()
                        if key in table_columns(connection, table)
                    }
                    values.update({"id": part_id, "isPartOf": obstacle_id})
                    if obstacle_name:
                        values["obstacle_name"] = obstacle_name
                    geometry = make_geometry(
                        part, geometries[table][1], geometry_index, owner_state
                    )
                    if geometry is None:
                        report.record_skip("VerticalStructurePart")
                        continue
                    write_row(connection, output, table, values, geometry, geometries)
                    report.record_feature(
                        "VerticalStructurePart", table, part_id, values, part_mapping, geometry
                    )
        for contribution in reported_service_callsigns:
            records = contribution["records"]
            assert isinstance(records, list)
            values = {callsign_column: json.dumps(records, ensure_ascii=False)}
            mapping = {str(contribution["source"]): callsign_column}
            report.record_relationship(
                str(contribution["type"]), "ATSUnit", values, mapping
            )
        for contribution in reported_stand_markings:
            records = contribution["records"]
            assert isinstance(records, list)
            assert stand_marking_column is not None
            values = {stand_marking_column: json.dumps(records, ensure_ascii=False)}
            mapping = {str(contribution["source"]): stand_marking_column}
            report.record_relationship(
                str(contribution["type"]), "AircraftStand", values, mapping
            )
        for contribution in reported_apron_relationships:
            values = contribution["values"]
            mapping = contribution["mapping"]
            assert isinstance(values, dict)
            assert isinstance(mapping, dict)
            report.record_relationship(
                str(contribution["type"]), "ApronElement", values, mapping
            )
        for contribution in reported_runway_aerodromes:
            values = contribution["values"]
            mapping = contribution["mapping"]
            assert isinstance(values, dict)
            assert isinstance(mapping, dict)
            report.record_relationship(
                str(contribution["type"]), "Runway", values, mapping
            )
        for contribution in reported_apron_supplies:
            values = contribution["values"]
            mapping = contribution["mapping"]
            assert isinstance(values, dict)
            assert isinstance(mapping, dict)
            report.record_relationship(
                str(contribution["type"]), "ApronElement", values, mapping
            )
        for contribution in hosted_organisation_contributions:
            organisation_id = str(contribution["id"])
            obstacle_id = str(contribution["obstacle"])
            organisation_name = contribution["organisationName"]
            values: dict[str, object] = {
                "id": obstacle_id,
                "responsibleOrganisation": organisation_id,
            }
            if organisation_name:
                values["responsibleOrganisation_name"] = organisation_name
            mapping = {
                "VerticalStructure > timeSlice"
                " > <TimeSlice> > hostedOrganisation":
                "responsibleOrganisation",
            }
            if organisation_name:
                mapping["OrganisationAuthority > timeSlice"
                        " > OrganisationAuthorityTimeSlice > name"] = (
                    "responsibleOrganisation_name"
                )
            report.record_relationship(
                "OrganisationAuthority",
                "Obstacle",
                values,
                mapping,
            )
        if total_features == 0 or total_features % 100:
            log_progress(
                total_features,
                total_features,
                len(report.features),
                time.perf_counter() - started,
            )
        restore_spatial_triggers(connection, trigger_sql)
        connection.commit()
        reverse_row_counts, reverse_empty_attributes = reverse_audit(
            connection,
            available,
            geometries,
        )

    report.set_context(
        available,
        geometries,
        geometry_index,
        reverse_row_counts,
        reverse_empty_attributes,
        table_columns_by_name,
    )
    if "GeoBorder" in report.skipped:
        report.warnings.append(
            "GeoBorder features have no target table in this GeoPackage; "
            "they are still used as xlink targets for airspace geometry."
        )
    render_html_report(report, report_path)
    elapsed = time.perf_counter() - started
    print()
    print("Migration summary")
    print(f"  AIXM features processed : {total_features}")
    print(f"  Records written         : {len(report.features)}")
    print(f"  Features skipped        : {sum(report.skipped.values())}")
    print(f"  Elapsed time            : {elapsed:.2f}s")
    print(f"  Finished at             : {datetime.now().astimezone().isoformat(timespec='seconds')}")
    print("  Read files:")
    for path in [args.xml.resolve(), *reference_paths, schemas]:
        print(f"    - {path} ({schema_files} AGFS schema files)" if path == schemas else f"    - {path}")
    print("  Output files:")
    for path in [output, report_path]:
        print(f"    - {path}")


if __name__ == "__main__":
    main()