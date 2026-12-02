import asyncio
import copy
import time
from math import atan2, cos, radians, sin, sqrt

import httpx

from app.services.safety_ml import assess_route_safety


# FOSSGIS runs separate worldwide OSRM instances for foot, bike and car.
# The profile segment after /route/v1 is "driving" on these instances;
# the routed-* prefix selects the actual travel profile.
ROUTING_BASES = {
    "walking": "https://routing.openstreetmap.de/routed-foot/route/v1/driving",
    "cycling": "https://routing.openstreetmap.de/routed-bike/route/v1/driving",
    "driving": "https://routing.openstreetmap.de/routed-car/route/v1/driving",
}

# Keep the old constant available in case another module imports it.
OSRM_BASE = "https://router.project-osrm.org/route/v1"

REQUEST_TIMEOUT = httpx.Timeout(connect=4.0, read=12.0, write=4.0, pool=4.0)
CACHE_TTL_SECONDS = 60
CACHE_MAX_ENTRIES = 256

_http_client = None
_cache = {}
_cache_lock = asyncio.Lock()


def _get_http_client():
    """Reuse connections between route requests instead of reconnecting each time."""
    global _http_client

    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(
            timeout=REQUEST_TIMEOUT,
            limits=httpx.Limits(
                max_connections=20,
                max_keepalive_connections=10,
                keepalive_expiry=30.0,
            ),
            headers={
                "User-Agent": "GuardianMap/1.0 (OpenStreetMap routing client)",
                "Accept": "application/json",
            },
        )

    return _http_client


async def close_routing_client():
    """Optional cleanup hook for a FastAPI shutdown/lifespan handler."""
    global _http_client

    if _http_client is not None and not _http_client.is_closed:
        await _http_client.aclose()

    _http_client = None


def haversine_km(a_lat, a_lng, b_lat, b_lng):
    """Great-circle distance between two WGS84 coordinates, in kilometres."""
    earth_radius_km = 6371.0088

    dlat = radians(b_lat - a_lat)
    dlng = radians(b_lng - a_lng)

    value = (
        sin(dlat / 2) ** 2
        + cos(radians(a_lat))
        * cos(radians(b_lat))
        * sin(dlng / 2) ** 2
    )

    value = min(1.0, max(0.0, value))
    return 2 * earth_radius_km * atan2(sqrt(value), sqrt(1.0 - value))


def _point_to_segment_km(lat, lng, start, end):
    """
    Approximate the shortest distance from a coordinate to a route segment.
    A local equirectangular projection is sufficiently accurate for the
    short segments used when filtering nearby safety reports.
    """
    lat0 = radians(lat)
    scale_x = 111.320 * cos(lat0)
    scale_y = 110.574

    ax = (float(start[1]) - lng) * scale_x
    ay = (float(start[0]) - lat) * scale_y
    bx = (float(end[1]) - lng) * scale_x
    by = (float(end[0]) - lat) * scale_y

    dx = bx - ax
    dy = by - ay
    length_squared = dx * dx + dy * dy

    if length_squared == 0:
        return haversine_km(lat, lng, float(start[0]), float(start[1]))

    projection = -(ax * dx + ay * dy) / length_squared
    projection = min(1.0, max(0.0, projection))

    nearest_x = ax + projection * dx
    nearest_y = ay + projection * dy

    return sqrt(nearest_x * nearest_x + nearest_y * nearest_y)


def distance_to_route_km(lat, lng, route_points):
    """
    Return the distance to the route line, not merely the nearest vertex.
    route_points use [latitude, longitude] pairs.
    """
    if not route_points:
        return float("inf")

    if len(route_points) == 1:
        return haversine_km(
            lat, lng, float(route_points[0][0]), float(route_points[0][1])
        )

    minimum_distance = float("inf")

    for index in range(len(route_points) - 1):
        distance = _point_to_segment_km(
            lat, lng, route_points[index], route_points[index + 1]
        )
        minimum_distance = min(minimum_distance, distance)

    return minimum_distance


def _normalise_mode(mode):
    """Map frontend mode names to supported real routing profiles."""
    value = (mode or "walking").strip().lower()

    aliases = {
        "walk": "walking",
        "foot": "walking",
        "bike": "cycling",
        "bicycle": "cycling",
        "cycle": "cycling",
        "car": "driving",
        "drive": "driving",
        "auto": "driving",
    }

    value = aliases.get(value, value)

    if value == "transit":
        raise ValueError(
            "Public-transport routing is not configured yet. "
            "Choose Walking, Cycling, or Driving."
        )

    if value not in ROUTING_BASES:
        raise ValueError(
            f"Unsupported travel mode: {mode}. "
            "Choose walking, cycling, or driving."
        )

    return value


def _validate_coordinates(o_lat, o_lng, d_lat, d_lng):
    values = (o_lat, o_lng, d_lat, d_lng)

    try:
        o_lat, o_lng, d_lat, d_lng = map(float, values)
    except (TypeError, ValueError):
        raise ValueError("Route coordinates must be valid numbers.")

    if not all(map(lambda v: v == v and abs(v) != float("inf"),
                   (o_lat, o_lng, d_lat, d_lng))):
        raise ValueError("Route coordinates must be finite numbers.")

    if not (-90 <= o_lat <= 90 and -90 <= d_lat <= 90):
        raise ValueError("Latitude must be between -90 and 90.")

    if not (-180 <= o_lng <= 180 and -180 <= d_lng <= 180):
        raise ValueError("Longitude must be between -180 and 180.")

    if haversine_km(o_lat, o_lng, d_lat, d_lng) < 0.01:
        raise ValueError("Origin and destination are almost the same location.")

    return o_lat, o_lng, d_lat, d_lng


def format_osrm_route(route):
    """Convert an OSRM route into GuardianMap's existing route format."""
    geometry = route.get("geometry") or {}
    coordinates = geometry.get("coordinates") or []

    points = [
        [float(lat), float(lng)]
        for lng, lat in coordinates
    ]

    steps = []

    for leg in route.get("legs", []):
        for step in leg.get("steps", []):
            maneuver_data = step.get("maneuver") or {}
            name = step.get("name") or "the next road"
            maneuver = maneuver_data.get("type", "continue")
            modifier = maneuver_data.get("modifier", "")

            if maneuver == "arrive":
                instruction = "You have arrived at your destination"
            elif maneuver == "depart":
                instruction = f"Head {modifier}".strip()
                if name:
                    instruction += f" on {name}"
            else:
                instruction = (
                    f"{maneuver.replace('_', ' ').capitalize()} "
                    f"{modifier} onto {name}"
                ).strip()

            steps.append({
                "text": instruction,
                "distance_m": round(float(step.get("distance", 0))),
            })

    duration_seconds = float(route.get("duration", 0))
    distance_meters = float(route.get("distance", 0))

    return {
        "points": points,
        "distance_km": round(distance_meters / 1000, 2),
        "distance_m": round(distance_meters),
        "duration_min": max(1, round(duration_seconds / 60)),
        "duration_seconds": round(duration_seconds, 2),
        "steps": steps or [{
            "text": "Continue toward your destination",
            "distance_m": 0,
        }],
        "source": "OpenStreetMap OSRM routing (FOSSGIS)",
    }


def _cache_key(o_lat, o_lng, d_lat, d_lng, mode):
    # Five decimal places are roughly metre-level precision and allow
    # repeat clicks on the same route to reuse the cached response.
    return (
        mode,
        round(o_lat, 5),
        round(o_lng, 5),
        round(d_lat, 5),
        round(d_lng, 5),
    )


def _read_cache(key):
    entry = _cache.get(key)

    if not entry:
        return None

    created_at, value = entry

    if time.monotonic() - created_at > CACHE_TTL_SECONDS:
        _cache.pop(key, None)
        return None

    return copy.deepcopy(value)


def _write_cache(key, value):
    if len(_cache) >= CACHE_MAX_ENTRIES:
        oldest_key = min(_cache, key=lambda item: _cache[item][0])
        _cache.pop(oldest_key, None)

    _cache[key] = (time.monotonic(), copy.deepcopy(value))


async def real_routes(o_lat, o_lng, d_lat, d_lng, mode="walking"):
    """
    Get actual road-network alternatives from the worldwide FOSSGIS OSRM
    service. Results are cached briefly to avoid repeating identical calls.

    The service may return only one route; alternatives are never fabricated.
    """
    o_lat, o_lng, d_lat, d_lng = _validate_coordinates(
        o_lat, o_lng, d_lat, d_lng
    )
    travel_mode = _normalise_mode(mode)
    key = _cache_key(o_lat, o_lng, d_lat, d_lng, travel_mode)

    async with _cache_lock:
        cached = _read_cache(key)

    if cached is not None:
        return cached

    base_url = ROUTING_BASES[travel_mode]
    coordinates = f"{o_lng:.6f},{o_lat:.6f};{d_lng:.6f},{d_lat:.6f}"
    url = f"{base_url}/{coordinates}"

    params = {
        "overview": "simplified",
        "geometries": "geojson",
        "steps": "true",
        "alternatives": "true",
    }

    try:
        response = await _get_http_client().get(url, params=params)
        response.raise_for_status()
        data = response.json()
    except httpx.TimeoutException as exc:
        raise RuntimeError(
            "The routing service took too long to respond. "
            "Please try again in a few seconds."
        ) from exc
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 429:
            message = "The routing service is busy. Please wait a moment and retry."
        elif status >= 500:
            message = "The routing service is temporarily unavailable."
        else:
            message = f"The routing service rejected the request (HTTP {status})."
        raise RuntimeError(message) from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(
            "Could not connect to the routing service. Check your internet connection."
        ) from exc
    except ValueError as exc:
        raise RuntimeError(
            "The routing service returned an invalid response."
        ) from exc

    if data.get("code") != "Ok" or not data.get("routes"):
        code = data.get("code", "NoRoute")
        if code == "NoRoute":
            raise RuntimeError(
                "No route was found between these locations for the selected travel mode."
            )
        raise RuntimeError(
            f"The routing service could not calculate this route ({code})."
        )

    routes = []

    for route in data["routes"]:
        formatted = format_osrm_route(route)

        if len(formatted["points"]) < 2:
            continue

        routes.append(formatted)

    if not routes:
        raise RuntimeError("The routing service returned no usable route geometry.")

    # Sort using unrounded seconds, not the displayed whole-minute value.
    routes.sort(key=lambda item: item["duration_seconds"])

    for index, route in enumerate(routes):
        route["route_id"] = f"route_{index + 1}"
        route["label"] = "Fastest" if index == 0 else f"Alternative {index}"

    async with _cache_lock:
        _write_cache(key, routes)

    return copy.deepcopy(routes)


async def real_route(o_lat, o_lng, d_lat, d_lng, mode="walking"):
    """Backward-compatible function for features that need only one route."""
    routes = await real_routes(o_lat, o_lng, d_lat, d_lng, mode)
    return routes[0]


def score_route(route, reports=None, safe_place_count=0, current_hour=None):
    """
    Preserve the existing model assessment response shape.

    Lighting and activity are deliberately left unset: the current safety
    model does not independently measure street lighting or live activity.
    """
    if reports is None:
        reports = []

    assessment = assess_route_safety(
        route=route,
        reports=reports,
        current_hour=current_hour,
        safe_place_count=safe_place_count,
    )

    score = assessment["safety_score"]

    return {
        "safety_score": score,
        "risk_level": assessment["risk_level"],
        "lighting_score": None,
        "activity_score": None,
        "hazard_exposure": 100 - score,
        "explanation": assessment["explanation"],
        "safety_features": assessment["features"],
    }
