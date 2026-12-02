"""
Centralized constants, code mappings, and lookup helpers for Hamburg ALKIS
geodata analysis, TABULA building typology classification, and synthetic
district generation.
"""

import copy
import logging
import math
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd

# Configure module-level logger
_log = logging.getLogger(__name__)


# ==============================================================================
# 1. CRS, SPATIAL DEFAULTS & DATA SOURCE METADATA
# ==============================================================================

CRS_METRIC: str = "EPSG:25832"                        # ETRS89 / UTM zone 32N (Hamburg standard)
CRS_WGS84: str = "EPSG:4326"                          # WGS84 geographic lon/lat
CRS_WEB_MERCATOR: str = "EPSG:3857"                   # Web Mercator for contextily basemaps

# Default synthetic grid placement settings (in EPSG:25832)
GRID_ORIGIN: Tuple[float, float] = (565000.0, 5935000.0)  # Metric (Easting, Northing) origin in meters
GRID_SPACING_X: float = 45.0                              # Horizontal grid spacing in meters
GRID_SPACING_Y: float = 40.0                              # Vertical grid spacing in meters
CRS: str = CRS_METRIC                                     # Default project CRS alias

ALKIS_DATA_SOURCE_ATTRIBUTION: str = (
    "Freie und Hansestadt Hamburg, Landesbetrieb Geoinformation und Vermessung (LGV), "
    "dl-de/by-2-0(https://www.govdata.de/dl-de/by-2-0), "
    "URL=https://metaver.de/trefferanzeige?docuuid=DC71F8A1-7A8C-488C-AC99-23776FA7775E"
)
quelle: str = ALKIS_DATA_SOURCE_ATTRIBUTION               # Backward-compatible attribution alias


# ==============================================================================
# 2. ALKIS BUILDING FUNCTION CODES (Gebäudefunktionen)
# ==============================================================================

ALKIS_USAGE_MAPPING: Dict[int, str] = {
    # Residential (Wohngebäude)
    1000: "Wohngebäude",
    1010: "Wohnhaus",
    1020: "Wohnheim / Mehrfamilienhaus",
    # Mixed-Use (Gemischt genutzte Gebäude)
    1100: "Gemischt genutztes Gebäude mit Wohnen",
    1110: "Wohngebäude mit Gemeinbedarf",
    1120: "Wohngebäude mit Handel und Dienstleistungen",
    1130: "Wohngebäude mit Gewerbe und Industrie",
    1210: "Land- und forstwirtschaftliches Wohngebäude",
    1220: "Wohn- und Betriebsgebäude",
    2310: "Gebäude für Handel und Dienstleistung mit Wohnen",
    2320: "Gebäude für Gewerbe und Industrie mit Wohnen",
    # Commercial / Industrial (Gewerbe- und Industriegebäude)
    2010: "Gebäude für Handel und Dienstleistungen",
    2020: "Bürogebäude",
    2050: "Geschäftsgebäude",
    2053: "Kaufhaus",
    2060: "Messehalle",
    2110: "Gebäude für Gewerbe und Industrie",
    2112: "Produktionsgebäude",
    2113: "Industriegebäude",
    2120: "Werkstatt",
    2130: "Tankstelle",
    2131: "Waschstraße / Waschhalle",
    2140: "Gebäude für Vorratshaltung",
    2150: "Speditionsgebäude",
    2160: "Forschungsgebäude",
    2213: "Heizwerk",
    # Auxiliary / Parking / Infrastructure (Nebengebäude)
    2463: "Garage",
    2465: "Tiefgarage",
    2500: "Gebäude zur Versorgung",
    2720: "Schuppen / Wirtschaftsgebäude",
}
usage_mapping: Dict[int, str] = ALKIS_USAGE_MAPPING       # Backward-compatible mapping alias

WOHNGEBAEUDE_CODES: Set[int] = {1000, 1010, 1020}         # Residential ALKIS codes
MISCHGEBAEUDE_CODES: Set[int] = {
    1100,
    1110,
    1120,
    1130,
    1210,
    1220,
    2310,
    2320,
}                                                         # Mixed-use ALKIS codes
GEWERBEGEBAEUDE_CODES: Set[int] = {
    2010,
    2020,
    2050,
    2053,
    2060,
    2110,
    2112,
    2113,
    2120,
    2130,
    2131,
    2140,
    2150,
    2160,
    2213,
}                                                         # Commercial and industrial ALKIS codes
AUXILIARY_CODES: Set[int] = {2463, 2465, 2500, 2720}      # Auxiliary / garage ALKIS codes

COLOR_MAP: Dict[str, str] = {
    "Wohngebäude": "tab:green",
    "Mischgebäude": "tab:blue",
    "Gewerbegebäude": "tab:red",
    "Nebengebäude": "tab:orange",
    "Sonstige": "tab:gray",
}


# ==============================================================================
# 3. ALKIS ROOF FORMS (Dachform) & CONSTRUCTION TYPES (Bauweise)
# ==============================================================================

ALKIS_DACHFORM_CODES: Dict[float, str] = {
    1000.0: "Flachdach",
    2100.0: "Satteldach",
    2200.0: "Walmdach",
    2300.0: "Krüppelwalmdach",
    2400.0: "Mansardendach",
    3100.0: "Zeltdach",
    3200.0: "Kegeldach",
    3300.0: "Kuppeldach",
    3400.0: "Sheddach",
    3500.0: "Bogenspitzdach",
    4000.0: "Pultdach",
    5000.0: "Mischdachform",
    9999.0: "Sonstiges",
}

ALKIS_BAUWEISE_CODES: Dict[float, str] = {
    1000.0: "Offene Bauweise (Freistehendes Einzelgebäude)",
    1100.0: "Freistehendes Einzelgebäude",
    1200.0: "Doppelhaushälfte",
    2000.0: "Geschlossene Bauweise (Reihenhaus / Blockrand / Massivbau)",
    2100.0: "Reihenhaus",
    2200.0: "Gruppenhaus",
    4000.0: "Offene Halle",
}


# ==============================================================================
# 4. TABULA BUILDING AGE CLASSES (Baualtersklassen A - L)
# ==============================================================================

TABULA_CLASSES: Dict[str, Dict[str, Any]] = {
    "A": {
        "era": "<= 1859",
        "year": 1850,
        "min_year": -float("inf"),
        "max_year": 1859,
        "range": (1800, 1859),
    },
    "B": {
        "era": "1860 - 1918",
        "year": 1900,
        "min_year": 1860,
        "max_year": 1918,
        "range": (1860, 1918),
    },
    "C": {
        "era": "1919 - 1948",
        "year": 1930,
        "min_year": 1919,
        "max_year": 1948,
        "range": (1919, 1948),
    },
    "D": {
        "era": "1949 - 1957",
        "year": 1954,
        "min_year": 1949,
        "max_year": 1957,
        "range": (1949, 1957),
    },
    "E": {
        "era": "1958 - 1968",
        "year": 1963,
        "min_year": 1958,
        "max_year": 1968,
        "range": (1958, 1968),
    },
    "F": {
        "era": "1969 - 1978",
        "year": 1973,
        "min_year": 1969,
        "max_year": 1978,
        "range": (1969, 1978),
    },
    "G": {
        "era": "1979 - 1983",
        "year": 1981,
        "min_year": 1979,
        "max_year": 1983,
        "range": (1979, 1983),
    },
    "H": {
        "era": "1984 - 1994",
        "year": 1989,
        "min_year": 1984,
        "max_year": 1994,
        "range": (1984, 1994),
    },
    "I": {
        "era": "1995 - 2001",
        "year": 1998,
        "min_year": 1995,
        "max_year": 2001,
        "range": (1995, 2001),
    },
    "J": {
        "era": "2002 - 2009",
        "year": 2005,
        "min_year": 2002,
        "max_year": 2009,
        "range": (2002, 2009),
    },
    "K": {
        "era": "2010 - 2015",
        "year": 2012,
        "min_year": 2010,
        "max_year": 2015,
        "range": (2010, 2015),
    },
    "L": {
        "era": ">= 2016",
        "year": 2019,
        "min_year": 2016,
        "max_year": float("inf"),
        "range": (2016, 2026),
    },
}

# Subset A-J for legacy TABULA tools that only index up to class J
TABULA_MFH_CLASSES: Dict[str, Dict[str, Any]] = {
    k: {"era": v["era"], "year": v["year"]}
    for k, v in TABULA_CLASSES.items()
    if k in {"A", "B", "C", "D", "E", "F", "G", "H", "I", "J"}
}

# Ordered list of (label, min_year, max_year) tuples
TABULA_EPOCHS: List[Tuple[str, float, float]] = [
    (label, meta["min_year"], meta["max_year"])
    for label, meta in TABULA_CLASSES.items()
]


# ==============================================================================
# 5. REFURBISHMENT / RETROFIT LEVELS (Sanierungszustände)
# ==============================================================================

RETROFIT_LEVELS: List[int] = [0, 1, 2]                    # Numeric retrofit state codes

RETROFIT_LABELS: Dict[int, Dict[str, str]] = {
    0: {
        "name_de": "Unsanierter Zustand (Bestand)",
        "name_en": "Existing State (No Refurbishment)",
        "tabula_variant": "1",
    },
    1: {
        "name_de": "Konventionelle Sanierung (EnEV / Standard)",
        "name_en": "Usual Refurbishment",
        "tabula_variant": "2",
    },
    2: {
        "name_de": "Ambitionierte Sanierung (Passivhaus / Effizienzhaus)",
        "name_en": "Advanced Refurbishment",
        "tabula_variant": "3",
    },
}


# ==============================================================================
# 6. TABULA ARCHETYPES & DEFAULT GEOMETRY / VERTICAL PARAMETERS
# ==============================================================================

RESIDENTIAL_TABULA_ARCHETYPES: Set[str] = {"SFH", "TH", "MFH", "AB", "HH"}
NON_RESIDENTIAL_ARCHETYPES: Set[str] = {"MIXED", "COMM", "AUX", "OTHER"}
ALL_ARCHETYPES: Set[str] = RESIDENTIAL_TABULA_ARCHETYPES | NON_RESIDENTIAL_ARCHETYPES

# Footprint area thresholds (m2) for 2D residential archetype classification
ARCHETYPE_AREA_THRESHOLDS: Dict[str, float] = {
    "aux_max_area": 35.0,                                 # Max footprint area in m2 for AUX
    "sfh_max_area": 180.0,                                # Max footprint area in m2 for SFH/TH
    "mfh_max_area": 600.0,                                # Max footprint area in m2 for MFH
    "ab_max_area": 1500.0,                                # Max footprint area in m2 for AB
    "adjacency_buffer_m": 0.25,                           # Shared-wall detection buffer in meters
}

# Archetype-specific defaults (Storeys, Roof, Bauweise, Solar PV scaling)
ARCHETYPE_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "SFH": {
        "label_de": "Einfamilienhaus",
        "label_en": "Single-Family House",
        "anzahlDerOberirdischenGeschosse": 2.0,
        "anzahlDerUnterirdischenGeschosse": 1.0,
        "dachform": 2100.0,
        "dachart": ALKIS_DACHFORM_CODES[2100.0],
        "bauweise": 1000.0,
        "hochhaus": 0.0,
        "default_gebaeudefunktion": 1010,
        "pv_roof_ratio": 0.20,
        "eignung": "Sehr gut geeignet",
    },
    "TH": {
        "label_de": "Reihenhaus",
        "label_en": "Terraced House",
        "anzahlDerOberirdischenGeschosse": 2.0,
        "anzahlDerUnterirdischenGeschosse": 1.0,
        "dachform": 2100.0,
        "dachart": ALKIS_DACHFORM_CODES[2100.0],
        "bauweise": 2000.0,
        "hochhaus": 0.0,
        "default_gebaeudefunktion": 1010,
        "pv_roof_ratio": 0.18,
        "eignung": "Gut geeignet",
    },
    "MFH": {
        "label_de": "Mehrfamilienhaus",
        "label_en": "Multi-Family House",
        "anzahlDerOberirdischenGeschosse": 4.0,
        "anzahlDerUnterirdischenGeschosse": 1.0,
        "dachform": 1000.0,
        "dachart": ALKIS_DACHFORM_CODES[1000.0],
        "bauweise": 2000.0,
        "hochhaus": 0.0,
        "default_gebaeudefunktion": 1020,
        "pv_roof_ratio": 0.15,
        "eignung": "Sehr gut geeignet",
    },
    "AB": {
        "label_de": "Großes Mehrfamilienhaus / Wohnblock",
        "label_en": "Apartment Block",
        "anzahlDerOberirdischenGeschosse": 6.0,
        "anzahlDerUnterirdischenGeschosse": 1.0,
        "dachform": 1000.0,
        "dachart": ALKIS_DACHFORM_CODES[1000.0],
        "bauweise": 2000.0,
        "hochhaus": 0.0,
        "default_gebaeudefunktion": 1020,
        "pv_roof_ratio": 0.18,
        "eignung": "Sehr gut geeignet",
    },
    "HH": {
        "label_de": "Hochhaus",
        "label_en": "High-Rise Building",
        "anzahlDerOberirdischenGeschosse": 12.0,
        "anzahlDerUnterirdischenGeschosse": 2.0,
        "dachform": 1000.0,
        "dachart": ALKIS_DACHFORM_CODES[1000.0],
        "bauweise": 1000.0,
        "hochhaus": 1.0,
        "default_gebaeudefunktion": 1020,
        "pv_roof_ratio": 0.12,
        "eignung": "Gut geeignet",
    },
    "MIXED": {
        "label_de": "Mischgebäude",
        "label_en": "Mixed-Use Building",
        "anzahlDerOberirdischenGeschosse": 4.0,
        "anzahlDerUnterirdischenGeschosse": 1.0,
        "dachform": 1000.0,
        "dachart": ALKIS_DACHFORM_CODES[1000.0],
        "bauweise": 2000.0,
        "hochhaus": 0.0,
        "default_gebaeudefunktion": 1100,
        "pv_roof_ratio": 0.15,
        "eignung": "Sehr gut geeignet",
    },
    "COMM": {
        "label_de": "Gewerbegebäude",
        "label_en": "Commercial Building",
        "anzahlDerOberirdischenGeschosse": 3.0,
        "anzahlDerUnterirdischenGeschosse": 1.0,
        "dachform": 1000.0,
        "dachart": ALKIS_DACHFORM_CODES[1000.0],
        "bauweise": 1000.0,
        "hochhaus": 0.0,
        "default_gebaeudefunktion": 2020,
        "pv_roof_ratio": 0.25,
        "eignung": "Sehr gut geeignet",
    },
    "AUX": {
        "label_de": "Nebengebäude / Garage",
        "label_en": "Auxiliary Building",
        "anzahlDerOberirdischenGeschosse": 1.0,
        "anzahlDerUnterirdischenGeschosse": 0.0,
        "dachform": 1000.0,
        "dachart": ALKIS_DACHFORM_CODES[1000.0],
        "bauweise": 1000.0,
        "hochhaus": 0.0,
        "default_gebaeudefunktion": 2463,
        "pv_roof_ratio": 0.0,
        "eignung": "Ungeeignet",
    },
    "OTHER": {
        "label_de": "Sonstiges Gebäude",
        "label_en": "Other Building",
        "anzahlDerOberirdischenGeschosse": 2.0,
        "anzahlDerUnterirdischenGeschosse": 0.0,
        "dachform": 1000.0,
        "dachart": ALKIS_DACHFORM_CODES[1000.0],
        "bauweise": 1000.0,
        "hochhaus": 0.0,
        "default_gebaeudefunktion": 1010,
        "pv_roof_ratio": 0.10,
        "eignung": "Bedingt geeignet",
    },
}

# Base static MFH template for backward compatibility with synth_building_data.ipynb
BASE_MFH_CONFIG: Dict[str, Any] = {
    "width_m": 20.0,                                      # Default footprint width in meters
    "depth_m": 15.0,                                      # Default footprint depth in meters
    "grundflaeche_uom": "m2",                             # Unit of measurement for footprint area
    "anzahlDerOberirdischenGeschosse": ARCHETYPE_DEFAULTS["MFH"]["anzahlDerOberirdischenGeschosse"],
    "anzahlDerUnterirdischenGeschosse": ARCHETYPE_DEFAULTS["MFH"]["anzahlDerUnterirdischenGeschosse"],
    "dachform": ARCHETYPE_DEFAULTS["MFH"]["dachform"],
    "dachart": ARCHETYPE_DEFAULTS["MFH"]["dachart"],
    "bauweise": ARCHETYPE_DEFAULTS["MFH"]["bauweise"],
    "hochhaus": ARCHETYPE_DEFAULTS["MFH"]["hochhaus"],
    "identifier": np.nan,                                 # Feature UUID/ALKIS identifier placeholder
    "gebaeudefunktion": ARCHETYPE_DEFAULTS["MFH"]["default_gebaeudefunktion"],
    "building": "MFH",
    "building_type": "MFH",
    "art": "MFH",
    "advStandardModell": "DLKM",
    "beginnt": "2026-01-01T00:00:00",                     # ISO 8601 timestamp string
    "solar_pvarea_value": 45.0,                           # Default usable PV roof area in m2
    "solar_power_value": 9.0,                             # Default installed PV capacity in kWp
    "eignung": ARCHETYPE_DEFAULTS["MFH"]["eignung"],
}

# Required GeoDataFrame columns for gis_preprocessor / districtgenerator compatibility
REQUIRED_GDF_COLUMNS: Set[str] = {
    "name",
    "identifier",
    "beginnt",
    "advStandardModell",
    "gebaeudefunktion",
    "building",
    "building_type",
    "art",
    "anzahlDerOberirdischenGeschosse",
    "anzahlDerUnterirdischenGeschosse",
    "dachform",
    "dachart",
    "bauweise",
    "hochhaus",
    "weitereGebaeudefunktion",
    "grundflaeche",
    "grundflaeche_uom",
    "baujahr",
    "retrofit",
    "tabula_class",
    "tabula_era",
    "eignung",
    "solar_power_value",
    "solar_pvarea_value",
    "geometry",
}

# Minimum required GeoDataFrame columns for district profiling and synthetic generation
MINIMUM_GDF_COLUMNS: Set[str] = {
    "identifier",
    "gebaeudefunktion",
    "grundflaeche",
    "grundflaeche_uom",
    "baujahr",
    "geometry",
}


# ==============================================================================
# 7. SHARED LOOKUP & CLASSIFICATION FUNCTIONS
# ==============================================================================

# ------------------ Public Functions ------------------

def classify_building_type(
    code: Any,
    include_auxiliary: bool = False,
    unknown_label: str = "UNKNOWN",
) -> str:
    """
    Map an ALKIS gebaeudefunktion code to a coarse German building category string.

    Params:
        code: Numeric or string ALKIS building function code (or NaN/None)
        include_auxiliary: Whether to map AUXILIARY_CODES to 'Nebengebäude'
        unknown_label: Fallback label returned when code is missing or unmapped
    Returns:
        Coarse category string ('Wohngebäude', 'Mischgebäude', 'Gewerbegebäude',
        'Nebengebäude', or unknown_label)
    Raises:
        ValueError: If include_auxiliary is not a bool or unknown_label is not a non-empty string
    """
    # Check input params
    if not isinstance(include_auxiliary, bool):
        _log.error("Invalid include_auxiliary flag: must be a boolean.")
        raise ValueError("include_auxiliary must be a boolean.")

    if unknown_label is None or not isinstance(unknown_label, str) or len(unknown_label.strip()) == 0:
        _log.error("Invalid unknown_label: must be a non-empty string.")
        raise ValueError("unknown_label must be a non-empty string.")

    # Coerce raw code to integer via helper
    parsed_code = _coerce_numeric_int(code)
    if parsed_code is None:
        return unknown_label

    # Match against coarse ALKIS code sets
    if parsed_code in WOHNGEBAEUDE_CODES:
        return "Wohngebäude"
    if parsed_code in MISCHGEBAEUDE_CODES:
        return "Mischgebäude"
    if parsed_code in GEWERBEGEBAEUDE_CODES:
        return "Gewerbegebäude"
    if include_auxiliary and parsed_code in AUXILIARY_CODES:
        return "Nebengebäude"

    return unknown_label


def classify_tabula_archetype(
    code: Any,
    area_m2: Any,
    touching_neighbors: int = 0,
    thresholds: Optional[Dict[str, float]] = None,
) -> str:
    """
    Classify a building into its TABULA archetype ('SFH', 'TH', 'MFH', 'AB', 'HH', 'MIXED', 'COMM', 'AUX', 'OTHER').

    Params:
        code: ALKIS gebaeudefunktion code (int, float, or numeric string)
        area_m2: Building footprint area in square meters (must be > 0)
        touching_neighbors: Number of adjacent touching building footprints (must be >= 0)
        thresholds: Optional custom dictionary of area thresholds (defaults to ARCHETYPE_AREA_THRESHOLDS)
    Returns:
        TABULA archetype identifier string
    Raises:
        ValueError: If area_m2 is non-positive, touching_neighbors is negative, or thresholds are invalid
    """
    # Check input params
    parsed_area = _coerce_positive_float(area_m2)
    if parsed_area is None:
        _log.error(f"Invalid area_m2 '{area_m2}': must be a finite positive number.")
        raise ValueError("area_m2 must be a finite positive number.")

    if (
        touching_neighbors is None
        or isinstance(touching_neighbors, bool)
        or not isinstance(touching_neighbors, (int, np.integer))
        or int(touching_neighbors) < 0
    ):
        _log.error(f"Invalid touching_neighbors '{touching_neighbors}': must be a non-negative integer.")
        raise ValueError("touching_neighbors must be a non-negative integer.")

    active_thresholds = ARCHETYPE_AREA_THRESHOLDS if thresholds is None else thresholds
    if not isinstance(active_thresholds, dict):
        _log.error("Invalid thresholds: must be a dictionary of area bounds.")
        raise ValueError("thresholds must be a dictionary.")

    for req_key in ("aux_max_area", "sfh_max_area", "mfh_max_area", "ab_max_area"):
        if req_key not in active_thresholds or float(active_thresholds[req_key]) <= 0:
            _log.error(f"Missing or non-positive threshold key '{req_key}'.")
            raise ValueError(f"Threshold '{req_key}' must be a positive number.")

    # Determine coarse usage category
    coarse = classify_building_type(code, include_auxiliary=True, unknown_label="UNKNOWN")

    # Handle non-residential categories
    if coarse == "Nebengebäude" or (
        coarse == "UNKNOWN" and parsed_area < float(active_thresholds["aux_max_area"])
    ):
        return "AUX"
    if coarse == "Mischgebäude":
        return "MIXED"
    if coarse == "Gewerbegebäude":
        return "COMM"
    if coarse != "Wohngebäude":
        return "OTHER"

    # Classify residential buildings by footprint area and shared-wall adjacency
    if parsed_area < float(active_thresholds["sfh_max_area"]):
        return "TH" if int(touching_neighbors) >= 2 else "SFH"
    if parsed_area < float(active_thresholds["mfh_max_area"]):
        return "MFH"
    if parsed_area < float(active_thresholds["ab_max_area"]):
        return "AB"
    return "HH"


def map_tabula_epoch(
    year: Any,
    unknown_label: str = "UNKNOWN",
) -> str:
    """
    Map a numeric construction year (Baujahr) to its German TABULA epoch ('A' through 'L').

    Params:
        year: Numeric or string construction year (or NaN/None)
        unknown_label: Fallback label returned when year is missing or invalid
    Returns:
        TABULA epoch label ('A' through 'L') or unknown_label
    Raises:
        ValueError: If unknown_label is None, not a string, or empty
    """
    # Check input params
    if unknown_label is None or not isinstance(unknown_label, str) or len(unknown_label.strip()) == 0:
        _log.error("Invalid unknown_label: must be a non-empty string.")
        raise ValueError("unknown_label must be a non-empty string.")

    # Coerce raw construction year to rounded integer via helper
    parsed_year = _coerce_numeric_int(year, round_float=True)
    if parsed_year is None:
        return unknown_label

    # Locate matching TABULA age band
    for label, start, end in TABULA_EPOCHS:
        if start <= parsed_year <= end:
            return label

    return unknown_label


def get_tabula_metadata(tabula_class: str) -> Dict[str, Any]:
    """
    Return a deep copy of the era string, representative year, and bounds for a TABULA class ('A'..'L').

    Params:
        tabula_class: Single-letter TABULA age class identifier ('A' through 'L')
    Returns:
        Dictionary containing 'era', 'year', 'min_year', 'max_year', and 'range'
    Raises:
        ValueError: If tabula_class is None, not a string, empty, or not in TABULA_CLASSES
    """
    # Check input params
    if tabula_class is None or not isinstance(tabula_class, str) or len(tabula_class.strip()) == 0:
        _log.error("Invalid tabula_class: must be a non-empty string.")
        raise ValueError("tabula_class must be a non-empty string.")

    clean_key = tabula_class.strip().upper()
    if clean_key not in TABULA_CLASSES:
        valid = ", ".join(TABULA_CLASSES.keys())
        _log.error(f"Invalid TABULA class '{tabula_class}'. Expected one of: [{valid}]")
        raise ValueError(f"Invalid TABULA class '{tabula_class}'. Expected one of: [{valid}]")

    # Return a deep copy so callers cannot mutate module-level constants
    return copy.deepcopy(TABULA_CLASSES[clean_key])


def get_archetype_defaults(archetype: str) -> Dict[str, Any]:
    """
    Return a copy of the default vertical, roof, and solar parameters for a TABULA archetype.

    Params:
        archetype: Archetype identifier string (e.g., 'SFH', 'TH', 'MFH', 'AB', 'HH', 'MIXED', 'COMM', 'AUX', 'OTHER')
    Returns:
        Dictionary of default building parameters (falls back to 'OTHER' if unknown code is given)
    Raises:
        ValueError: If archetype is None, not a string, or empty
    """
    # Check input params
    if archetype is None or not isinstance(archetype, str) or len(archetype.strip()) == 0:
        _log.error("Invalid archetype: must be a non-empty string.")
        raise ValueError("archetype must be a non-empty string.")

    clean_key = archetype.strip().upper()
    target_defaults = ARCHETYPE_DEFAULTS.get(clean_key, ARCHETYPE_DEFAULTS["OTHER"])

    # Return a deep copy to prevent external mutation of ARCHETYPE_DEFAULTS
    return copy.deepcopy(target_defaults)


# ------------------ Helper Functions ------------------

# ------ numeric coercion helpers ------

def _coerce_numeric_int(
    value: Any,
    round_float: bool = False,
) -> Optional[int]:
    """
    Safely coerce an arbitrary scalar value to a Python integer, returning None on failure.

    Params:
        value: Input scalar value (int, float, numeric string, or NaN/None)
        round_float: Whether to round floating-point values before integer conversion
    Returns:
        Coerced integer or None if value is missing, boolean, non-finite, or unparseable
    Raises:
        None
    """
    # Check input params
    if value is None or isinstance(value, bool):
        return None

    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        return None

    try:
        numeric_val = float(value)
        if not math.isfinite(numeric_val):
            return None
        if round_float:
            return int(round(numeric_val))
        return int(numeric_val)
    except (ValueError, TypeError, OverflowError):
        return None


def _coerce_positive_float(value: Any) -> Optional[float]:
    """
    Safely coerce an arbitrary scalar value to a positive finite float, returning None on failure.

    Params:
        value: Input scalar value (int, float, or numeric string)
    Returns:
        Positive float or None if value is missing, boolean, non-finite, or <= 0
    Raises:
        None
    """
    # Check input params
    if value is None or isinstance(value, bool):
        return None

    try:
        if pd.isna(value):
            return None
        numeric_val = float(value)
        if not math.isfinite(numeric_val) or numeric_val <= 0.0:
            return None
        return numeric_val
    except (ValueError, TypeError, OverflowError):
        return None
