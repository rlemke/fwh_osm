"""OSM route extraction for various transport modes.

Extracts routes and related infrastructure from OSM PBF files for:
- bicycle: Cycle routes, cycleways, bike infrastructure
- hiking: Hiking/walking trails, footpaths
- train: Railway lines, stations
- bus: Bus routes, stops
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path

from facetwork.runtime.storage import get_storage_backend

from ..shared._output import ensure_dir, finalize_output_file, resolve_output_dir, uri_stem

_storage = get_storage_backend()

log = logging.getLogger(__name__)

import importlib.util

HAS_OSMIUM = importlib.util.find_spec("osmium") is not None


class RouteType(Enum):
    """Supported route types."""

    BICYCLE = "bicycle"
    HIKING = "hiking"
    TRAIN = "train"
    BUS = "bus"
    PUBLIC_TRANSPORT = "public_transport"

    @classmethod
    def from_string(cls, value: str) -> RouteType:
        """Parse a route type string (case-insensitive)."""
        normalized = value.lower().strip()
        aliases = {
            "bicycle": cls.BICYCLE,
            "bike": cls.BICYCLE,
            "cycling": cls.BICYCLE,
            "cycle": cls.BICYCLE,
            "hiking": cls.HIKING,
            "hike": cls.HIKING,
            "walking": cls.HIKING,
            "foot": cls.HIKING,
            "trail": cls.HIKING,
            "train": cls.TRAIN,
            "rail": cls.TRAIN,
            "railway": cls.TRAIN,
            "bus": cls.BUS,
            "public_transport": cls.PUBLIC_TRANSPORT,
            "transit": cls.PUBLIC_TRANSPORT,
            "pt": cls.PUBLIC_TRANSPORT,
        }
        if normalized in aliases:
            return aliases[normalized]
        raise ValueError(f"Unknown route type: {value}")


# OSM tag configurations for each route type
ROUTE_TAGS = {
    RouteType.BICYCLE: {
        "routes": {
            "route": ["bicycle", "mtb"],
        },
        "ways": {
            "highway": ["cycleway"],
            "cycleway": [
                "lane",
                "track",
                "opposite",
                "opposite_lane",
                "opposite_track",
                "shared_lane",
            ],
            "bicycle": ["designated", "yes"],
        },
        "infrastructure": {
            "amenity": ["bicycle_parking", "bicycle_rental", "bicycle_repair_station"],
            "shop": ["bicycle"],
        },
        "network_key": "network",
        "network_values": ["icn", "ncn", "rcn", "lcn"],  # International/National/Regional/Local
    },
    RouteType.HIKING: {
        "routes": {
            "route": ["hiking", "foot", "walking"],
        },
        "ways": {
            "highway": ["path", "footway", "pedestrian", "track"],
            "foot": ["designated", "yes"],
            "sac_scale": [
                "hiking",
                "mountain_hiking",
                "demanding_mountain_hiking",
                "alpine_hiking",
                "demanding_alpine_hiking",
                "difficult_alpine_hiking",
            ],
        },
        "infrastructure": {
            "amenity": ["shelter", "drinking_water"],
            "tourism": ["alpine_hut", "wilderness_hut", "viewpoint", "picnic_site", "camp_site"],
            "information": ["guidepost", "map", "board"],
        },
        "network_key": "network",
        "network_values": [
            "iwn",
            "nwn",
            "rwn",
            "lwn",
        ],  # International/National/Regional/Local Walking
    },
    RouteType.TRAIN: {
        "routes": {
            "route": ["train", "railway", "light_rail", "subway", "tram"],
        },
        "ways": {
            "railway": ["rail", "light_rail", "subway", "tram", "narrow_gauge"],
        },
        "infrastructure": {
            "railway": ["station", "halt", "tram_stop", "subway_entrance"],
            "public_transport": ["station", "stop_position", "platform"],
        },
        "network_key": "network",
        "network_values": [],
    },
    RouteType.BUS: {
        "routes": {
            "route": ["bus", "trolleybus"],
        },
        "ways": {
            "highway": ["bus_guideway"],
            "bus": ["designated"],
        },
        "infrastructure": {
            "amenity": ["bus_station"],
            "highway": ["bus_stop"],
            "public_transport": ["stop_position", "platform", "station"],
        },
        "network_key": "network",
        "network_values": [],
    },
    RouteType.PUBLIC_TRANSPORT: {
        "routes": {
            "route": [
                "train",
                "railway",
                "light_rail",
                "subway",
                "tram",
                "bus",
                "trolleybus",
                "ferry",
            ],
        },
        "ways": {
            "railway": ["rail", "light_rail", "subway", "tram"],
            "highway": ["bus_guideway"],
        },
        "infrastructure": {
            "railway": ["station", "halt", "tram_stop"],
            "amenity": ["bus_station", "ferry_terminal"],
            "highway": ["bus_stop"],
            "public_transport": ["station", "stop_position", "platform"],
        },
        "network_key": "network",
        "network_values": [],
    },
}


@dataclass
class RouteFeatures:
    """Result of a route extraction operation."""

    output_path: str
    feature_count: int
    route_type: str
    network_level: str
    include_infrastructure: bool
    format: str = "GeoJSON"
    extraction_date: str = ""


@dataclass
class RouteStats:
    """Statistics for extracted routes."""

    route_count: int
    total_length_km: float
    infrastructure_count: int
    route_type: str


def _tag_match(tags: dict, spec: dict) -> bool:
    """True when any `key: [values]` pair in *spec* matches *tags*."""
    return any(tags.get(k) in vals for k, vals in spec.items())


def extract_routes(
    pbf_path: str | Path,
    route_type: str | RouteType = "bicycle",
    network: str = "*",
    include_infrastructure: bool = True,
    output_path: str | Path | None = None,
    heartbeat: callable | None = None,
    task_uuid: str = "",
) -> RouteFeatures:
    """Extract routes of one transport mode from a PBF as GeoJSON.

    Two passes over the file. The first reads route relations whose `route`
    tag is one of the mode's values (`ROUTE_TAGS[...]["routes"]`) and records
    their member ways. The second, with node locations, writes:

    - `feature_type: "way"`: a LineString for every way that is a member of a
      matching relation, or whose own tags match the mode's way tags
      (`cycleway`, `sac_scale`, `railway=rail`, ...);
    - `feature_type: "route"`: one MultiLineString per matching relation, built
      from its member ways, carrying the relation's tags;
    - `feature_type: "infrastructure"`: a Point for each matching node
      (bicycle parking, shelters, stations...), when *include_infrastructure*.

    Every feature carries `route_types: [<mode>]`, which is what
    :func:`filter_routes_by_type` and :func:`calculate_route_stats` read.
    *network* (e.g. `"ncn"`, `"rwn"`) keeps only relations with that
    `network` tag and their member ways; tag-matched ways and infrastructure
    belong to no network and are dropped when a network is given.
    """
    import tempfile

    import osmium
    from facetwork.config import get_temp_dir
    from facetwork.runtime.storage import localize
    from shapely import wkb as shapely_wkb
    from shapely.geometry import mapping as shapely_mapping

    from ..shared.geojson_writer import GeoJSONStreamWriter

    rt = route_type if isinstance(route_type, RouteType) else RouteType.from_string(route_type)
    config = ROUTE_TAGS[rt]
    route_values = set(config["routes"]["route"])
    way_spec = config["ways"]
    infra_spec = config["infrastructure"]
    network_filter = None if network in ("", "*") else network.lower()

    pbf_path = str(pbf_path)
    if output_path is None:
        out_dir = resolve_output_dir("osm-routes")
        output_path_str = f"{out_dir}/{uri_stem(pbf_path)}_routes_{rt.value}.geojson"
    else:
        output_path_str = str(output_path)
    ensure_dir(output_path_str)
    local_pbf = localize(pbf_path)

    class _Relations(osmium.SimpleHandler):
        def __init__(self) -> None:
            super().__init__()
            self.rels: dict[int, dict] = {}
            self.member_of: dict[int, list[int]] = {}

        def relation(self, r) -> None:
            tags = {t.k: t.v for t in r.tags}
            if tags.get("type") not in ("route", "superroute"):
                return
            if tags.get("route") not in route_values:
                return
            if network_filter and tags.get("network", "").lower() != network_filter:
                return
            self.rels[r.id] = tags
            for m in r.members:
                if m.type == "w":
                    self.member_of.setdefault(m.ref, []).append(r.id)

    rel_pass = _Relations()
    rel_pass.apply_file(local_pbf)
    wkbfab = osmium.geom.WKBFactory()

    class _Features(osmium.SimpleHandler):
        def __init__(self, writer) -> None:
            super().__init__()
            self.writer = writer
            self.count = 0
            self.rel_lines: dict[int, list] = {}

        def _emit(self, feature: dict) -> None:
            self.writer.write_feature(feature)
            self.count += 1
            if heartbeat and self.count % 5000 == 0:
                heartbeat()

        def node(self, n) -> None:
            if not include_infrastructure or network_filter:
                return
            tags = {t.k: t.v for t in n.tags}
            if not tags or not _tag_match(tags, infra_spec):
                return
            props = dict(tags)
            props.update(osm_id=n.id, feature_type="infrastructure", route_types=[rt.value])
            self._emit(
                {
                    "type": "Feature",
                    "properties": props,
                    "geometry": {"type": "Point", "coordinates": [n.location.lon, n.location.lat]},
                }
            )

        def way(self, w) -> None:
            rels = rel_pass.member_of.get(w.id)
            tags = {t.k: t.v for t in w.tags}
            if not rels and (network_filter or not _tag_match(tags, way_spec)):
                return
            try:
                geom = shapely_mapping(shapely_wkb.loads(wkbfab.create_linestring(w), hex=True))
            except Exception:
                return  # incomplete geometry (nodes outside the extract)
            props = dict(tags)
            props.update(osm_id=w.id, feature_type="way", route_types=[rt.value])
            if rels:
                props["route_relations"] = rels
                net = rel_pass.rels[rels[0]].get("network")
                if net and "network" not in props:
                    props["network"] = net
                for rid in rels:
                    self.rel_lines.setdefault(rid, []).append(geom["coordinates"])
            self._emit({"type": "Feature", "properties": props, "geometry": geom})

    tmp_fd, tmp_path = tempfile.mkstemp(suffix=".geojson", dir=get_temp_dir())
    os.close(tmp_fd)
    try:
        with GeoJSONStreamWriter(tmp_path) as writer:
            feats = _Features(writer)
            feats.apply_file(local_pbf, locations=True, idx="flex_mem")
            for rid, tags in rel_pass.rels.items():
                lines = feats.rel_lines.get(rid)
                if not lines:
                    continue  # no member way inside this extract
                props = dict(tags)
                props.update(osm_id=rid, feature_type="route", route_types=[rt.value])
                feats._emit(
                    {
                        "type": "Feature",
                        "properties": props,
                        "geometry": {"type": "MultiLineString", "coordinates": lines},
                    }
                )
        finalize_output_file(tmp_path, output_path_str)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise

    return RouteFeatures(
        output_path=output_path_str,
        feature_count=feats.count,
        route_type=rt.value,
        network_level=network,
        include_infrastructure=include_infrastructure,
        extraction_date=datetime.now(UTC).isoformat(),
    )


def filter_routes_by_type(
    input_path: str | Path,
    route_type: str | RouteType,
    network: str = "*",
    output_path: str | Path | None = None,
    heartbeat: callable | None = None,
    task_uuid: str = "",
) -> RouteFeatures:
    """Filter already-extracted GeoJSON by route type.

    Args:
        input_path: Path to input GeoJSON file
        route_type: Type of route to filter for
        network: Network level filter
        output_path: Path to output GeoJSON file
        heartbeat: Optional callback to signal progress during long operations

    Returns:
        RouteFeatures with output path and statistics
    """

    input_path = str(input_path)
    if output_path is None:
        suffix = f"_{route_type}" if isinstance(route_type, str) else f"_{route_type.value}"
        stem = uri_stem(input_path)
        import posixpath

        _dir = posixpath.dirname(input_path)
        output_path = f"{_dir}/{stem}{suffix}.geojson"
    output_path = str(output_path)

    # Parse route type
    if isinstance(route_type, str):
        route_type = RouteType.from_string(route_type)

    # Stream features one at a time to avoid loading multi-GB files into memory.
    # Write to a local temp file first, then move to the final path — this avoids
    # VirtioFS write stalls that block the GIL and kill server heartbeats.
    import tempfile

    from facetwork.runtime.storage import localize

    from ..shared.geojson_writer import GeoJSONStreamWriter, iter_geojson_features

    local_path = localize(input_path)

    network_filter = network if network != "*" else None

    from facetwork.config import get_temp_dir

    tmp_fd, tmp_path = tempfile.mkstemp(suffix=".geojson", dir=get_temp_dir())
    os.close(tmp_fd)

    try:
        with GeoJSONStreamWriter(tmp_path) as writer:
            for feature in iter_geojson_features(local_path, heartbeat):
                props = feature.get("properties", {})

                # Check route type — features use 'route_types' (plural array)
                feature_route_types = props.get("route_types", [])
                if route_type.value not in feature_route_types:
                    # Also check OSM route tag
                    route_tag = props.get("route", "")
                    config = ROUTE_TAGS.get(route_type, {})
                    route_values = config.get("routes", {}).get("route", [])
                    if route_tag not in route_values:
                        continue

                # Check network
                if network_filter:
                    if props.get("network", "").lower() != network_filter.lower():
                        continue

                writer.write_feature(feature)

        # Move the completed output to the final path
        finalize_output_file(tmp_path, output_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise

    return RouteFeatures(
        output_path=str(output_path),
        feature_count=writer.feature_count,
        route_type=route_type.value,
        network_level=network,
        include_infrastructure=False,
        extraction_date=datetime.now(UTC).isoformat(),
    )


def calculate_route_stats(
    input_path: str | Path,
    heartbeat: callable | None = None,
    task_uuid: str = "",
) -> RouteStats:
    """Calculate statistics for extracted routes.

    Args:
        input_path: Path to GeoJSON file with routes
        heartbeat: Optional callback to signal progress during long operations

    Returns:
        RouteStats with counts and total length
    """
    from facetwork.runtime.storage import localize

    from ..shared.geojson_writer import iter_geojson_features

    input_path = str(input_path)
    local_path = localize(input_path)

    route_count = 0
    infra_count = 0
    total_length = 0.0
    route_type = ""

    for feature in iter_geojson_features(local_path, heartbeat):
        props = feature.get("properties", {})
        feature_type = props.get("feature_type", "")

        if not route_type:
            rts = props.get("route_types", [])
            route_type = rts[0] if rts else ""

        if feature_type == "route":
            route_count += 1
        elif feature_type == "infrastructure":
            infra_count += 1
        elif feature_type == "way":
            # Calculate length for LineString geometries
            geometry = feature.get("geometry")
            if geometry and geometry.get("type") == "LineString":
                coords = geometry.get("coordinates", [])
                for i in range(len(coords) - 1):
                    total_length += _haversine_distance(
                        coords[i][1], coords[i][0], coords[i + 1][1], coords[i + 1][0]
                    )

    return RouteStats(
        route_count=route_count,
        total_length_km=total_length,
        infrastructure_count=infra_count,
        route_type=route_type,
    )


def _haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate distance between two points in kilometers using Haversine formula."""
    import math

    R = 6371  # Earth's radius in km

    lat1_rad = math.radians(lat1)
    lat2_rad = math.radians(lat2)
    delta_lat = math.radians(lat2 - lat1)
    delta_lon = math.radians(lon2 - lon1)

    a = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(delta_lon / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

    return R * c
