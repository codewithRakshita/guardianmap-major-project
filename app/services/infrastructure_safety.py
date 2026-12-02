import asyncio
import time
from math import radians, sin, cos, sqrt, atan2

import httpx

# ==========================================================
# DYUTA - INFRASTRUCTURE-BASED ROUTE SAFETY EVIDENCE
# ==========================================================
# OpenStreetMap data is evidence of mapped locations only.
# It does not prove that a facility is open, staffed, or safe.

OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]

# Keep the whole infrastructure lookup bounded. The previous 15-second
# timeout was applied to each endpoint, and each route was assessed in turn.
REQUEST_TIMEOUT = 3.0
TOTAL_FETCH_TIMEOUT = 4.5
CACHE_TTL_SECONDS = 600
MAX_CACHE_ENTRIES = 100

_cache: dict[str, tuple[float, list]] = {}
_cache_lock = asyncio.Lock()


def haversine_km(lat1, lon1, lat2, lon2):
    earth_radius_km = 6371.0
    lat1, lon1, lat2, lon2 = map(radians, [lat1, lon1, lat2, lon2])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = sin(dlat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlon / 2) ** 2
    return earth_radius_km * 2 * atan2(sqrt(a), sqrt(1 - a))


def point_to_segment_km(point, start, end):
    lat, lon = point
    lat1, lon1 = start
    lat2, lon2 = end
    reference_lat = radians((lat + lat1 + lat2) / 3)
    km_per_degree_lat = 111.32
    km_per_degree_lon = 111.32 * cos(reference_lat)

    px, py = lon * km_per_degree_lon, lat * km_per_degree_lat
    ax, ay = lon1 * km_per_degree_lon, lat1 * km_per_degree_lat
    bx, by = lon2 * km_per_degree_lon, lat2 * km_per_degree_lat
    dx, dy = bx - ax, by - ay
    length_squared = dx * dx + dy * dy

    if length_squared == 0:
        return haversine_km(lat, lon, lat1, lon1)

    t = ((px - ax) * dx + (py - ay) * dy) / length_squared
    t = max(0.0, min(1.0, t))
    closest_x = ax + t * dx
    closest_y = ay + t * dy
    return sqrt((px - closest_x) ** 2 + (py - closest_y) ** 2)


def distance_to_route_km(route_points, latitude, longitude):
    """Minimum distance from a location to route geometry."""
    if not route_points:
        return None

    point = (latitude, longitude)
    if len(route_points) == 1:
        return haversine_km(latitude, longitude, route_points[0][0], route_points[0][1])

    return round(min(
        point_to_segment_km(point, route_points[i], route_points[i + 1])
        for i in range(len(route_points) - 1)
    ), 3)


async def get_cached(key):
    async with _cache_lock:
        entry = _cache.get(key)
        if not entry:
            return None
        timestamp, data = entry
        if time.monotonic() - timestamp > CACHE_TTL_SECONDS:
            _cache.pop(key, None)
            return None
        return data


async def set_cached(key, data):
    async with _cache_lock:
        if len(_cache) >= MAX_CACHE_ENTRIES:
            oldest_key = min(_cache, key=lambda item: _cache[item][0])
            _cache.pop(oldest_key, None)
        _cache[key] = (time.monotonic(), data)


def build_overpass_query(route_points):
    latitudes = [point[0] for point in route_points]
    longitudes = [point[1] for point in route_points]
    padding = 0.008
    south, west = min(latitudes) - padding, min(longitudes) - padding
    north, east = max(latitudes) + padding, max(longitudes) + padding
    bbox = f"{south},{west},{north},{east}"

    return f"""[out:json][timeout:4];
    (
      node[\"amenity\"~\"^(police|hospital|fire_station|clinic|pharmacy)$\"]({bbox});
      way[\"amenity\"~\"^(police|hospital|fire_station|clinic|pharmacy)$\"]({bbox});
      relation[\"amenity\"~\"^(police|hospital|fire_station|clinic|pharmacy)$\"]({bbox});
      node[\"emergency\"=\"ambulance_station\"]({bbox});
      way[\"emergency\"=\"ambulance_station\"]({bbox});
      node[\"shop\"]({bbox});
      node[\"amenity\"~\"^(restaurant|cafe|school|community_centre)$\"]({bbox});
    );
    out center;"""


async def fetch_overpass_data(query):
    """Try Overpass endpoints, but cap total waiting time."""
    headers = {"User-Agent": "DYUTA-WomenSafetyResearchProject/1.0"}
    timeout = httpx.Timeout(REQUEST_TIMEOUT, connect=1.5)

    async def try_endpoints():
        async with httpx.AsyncClient(timeout=timeout, headers=headers) as client:
            for endpoint in OVERPASS_URLS:
                try:
                    response = await client.post(endpoint, data={"data": query})
                    response.raise_for_status()
                    payload = response.json()
                    elements = payload.get("elements", []) if isinstance(payload, dict) else None
                    if isinstance(elements, list):
                        return elements
                except (httpx.HTTPError, ValueError, asyncio.TimeoutError):
                    continue
        return None

    try:
        return await asyncio.wait_for(try_endpoints(), timeout=TOTAL_FETCH_TIMEOUT)
    except (asyncio.TimeoutError, httpx.HTTPError):
        return None


def get_element_coordinates(element):
    if element.get("type") == "node":
        lat, lon = element.get("lat"), element.get("lon")
    else:
        center = element.get("center") or {}
        lat, lon = center.get("lat"), center.get("lon")
    if lat is None or lon is None:
        return None
    try:
        return float(lat), float(lon)
    except (TypeError, ValueError):
        return None


def classify_facility(tags):
    amenity = tags.get("amenity")
    emergency = tags.get("emergency")
    if amenity == "police":
        return "police_station"
    if amenity == "hospital":
        return "hospital"
    if amenity == "fire_station":
        return "fire_station"
    if emergency == "ambulance_station":
        return "ambulance_station"
    if amenity == "clinic":
        return "clinic"
    if amenity == "pharmacy":
        return "pharmacy"
    if tags.get("shop"):
        return "mapped_shop"
    if amenity in ("restaurant", "cafe", "school", "community_centre"):
        return "mapped_public_place"
    return None


def normalize_elements(elements):
    facilities, seen = [], set()
    for element in elements:
        tags = element.get("tags") or {}
        category = classify_facility(tags)
        coordinates = get_element_coordinates(element)
        if not category or not coordinates:
            continue
        element_id = (element.get("type"), element.get("id"))
        if element_id in seen:
            continue
        seen.add(element_id)
        latitude, longitude = coordinates
        facilities.append({
            "osm_type": element.get("type"),
            "osm_id": element.get("id"),
            "name": tags.get("name") or "Unnamed mapped location",
            "category": category,
            "latitude": latitude,
            "longitude": longitude,
            "opening_hours": tags.get("opening_hours"),
            "source": "OpenStreetMap",
        })
    return facilities


def unavailable_result(reason="The mapping service may be unavailable or timed out."):
    return {
        "available": False,
        "coverage": "unavailable",
        "facilities": [],
        "summary": "OpenStreetMap infrastructure data could not be retrieved.",
        "limitations": [
            reason,
            "No conclusion about actual infrastructure can be made.",
            "Missing data must not be interpreted as evidence that a route is safe.",
        ],
    }


async def assess_route_infrastructure(route_points):
    """Assess mapped facilities within 1 km of a route; never imply a guarantee."""
    if not route_points or len(route_points) < 2:
        return {
            "available": False,
            "coverage": "unavailable",
            "facilities": [],
            "summary": "Insufficient route geometry for infrastructure analysis.",
            "limitations": ["A valid route geometry was not available."],
        }

    try:
        normalized_points = [(float(point[0]), float(point[1])) for point in route_points]
    except (TypeError, ValueError, IndexError):
        return {
            "available": False,
            "coverage": "unavailable",
            "facilities": [],
            "summary": "Invalid route coordinates.",
            "limitations": ["Route coordinates could not be processed."],
        }

    cache_key = ":".join(str(round(value, 3)) for value in (
        min(p[0] for p in normalized_points),
        max(p[0] for p in normalized_points),
        min(p[1] for p in normalized_points),
        max(p[1] for p in normalized_points),
    ))

    elements = await get_cached(cache_key)
    if elements is None:
        query = build_overpass_query(normalized_points)
        started = time.perf_counter()
        elements = await fetch_overpass_data(query)
        print(f"[DYUTA PERFORMANCE] OSM infrastructure lookup: {time.perf_counter() - started:.3f} seconds")
        if elements is None:
            return unavailable_result()
        await set_cached(cache_key, elements)

    facilities = normalize_elements(elements)
    relevant = []
    for facility in facilities:
        distance = distance_to_route_km(
            normalized_points, facility["latitude"], facility["longitude"]
        )
        if distance is not None and distance <= 1.0:
            relevant.append({**facility, "distance_to_route_km": distance})
    relevant.sort(key=lambda item: item["distance_to_route_km"])

    categories = {
        name: [item for item in relevant if item["category"] == name]
        for name in (
            "police_station", "hospital", "fire_station", "ambulance_station",
            "clinic", "pharmacy", "mapped_shop", "mapped_public_place",
        )
    }

    def nearest_distance(category):
        items = categories[category]
        return items[0]["distance_to_route_km"] if items else None

    return {
        "available": True,
        "coverage": "mapped_data_available",
        "source": "OpenStreetMap",
        "facilities": relevant,
        "facility_counts": {category: len(items) for category, items in categories.items()},
        "nearest_police_station_km": nearest_distance("police_station"),
        "nearest_hospital_km": nearest_distance("hospital"),
        "nearest_fire_station_km": nearest_distance("fire_station"),
        "nearest_ambulance_station_km": nearest_distance("ambulance_station"),
        "mapped_public_access_points": len(categories["mapped_shop"]) + len(categories["mapped_public_place"]),
        "summary": (
            "Mapped infrastructure was retrieved. Distances indicate proximity to mapped locations, "
            "not current availability or operational status."
        ),
        "limitations": [
            "OpenStreetMap coverage may be incomplete or outdated.",
            "Mapped police stations do not indicate live police patrols.",
            "Mapped hospitals and pharmacies are not confirmed open.",
            "Mapped shops and public places are not confirmed occupied.",
            "No mapped facility does not prove that none exists.",
        ],
    }
