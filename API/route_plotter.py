import os
import time
import logging
from functools import lru_cache

import requests
from django.core.cache import cache
from geopy.distance import geodesic
from geopy.geocoders import Nominatim

logger = logging.getLogger(__name__)

# Nominatim's usage policy requires a real, identifying User-Agent.
# Replace the contact part with your own app name and email.
_USER_AGENT = "geo-router-app (contact: YOUR_EMAIL_HERE)"
_geolocator = Nominatim(user_agent=_USER_AGENT)

# Point this at your own OSRM instance in production (set in the environment).
# The public demo server is for light, non-commercial use only.
OSRM_BASE_URL = os.environ.get("OSRM_BASE_URL", "https://router.project-osrm.org").rstrip("/")

# If a point is further than this from the nearest road, tell the user.
SNAP_WARNING_M = 500


class ServiceBusy(Exception):
    """The geocoding service is busy; the caller should tell the user to retry shortly."""


def _nominatim_wait(max_wait=8.0):
    """
    Nominatim's public service allows about 1 request per second. Take a one-second
    slot from the shared Django cache before every real network call, and wait
    (up to max_wait seconds) if another request already holds it.

    Note: this only coordinates across gunicorn workers if your CACHES backend is
    shared between processes (Redis, file-based or database cache). The default
    in-memory cache is per process.
    """
    deadline = time.monotonic() + max_wait
    while not cache.add("nominatim-slot", 1, timeout=1):
        if time.monotonic() > deadline:
            raise ServiceBusy("The location service is busy. Please try again in a moment.")
        time.sleep(0.1)


def geocode(location):
    """Return (lon, lat, matched_address). Lookups are cached by normalised text."""
    return _geocode_cached(" ".join(location.casefold().split()))


@lru_cache(maxsize=512)
def _geocode_cached(normalised_location):
    # Failures raise, and lru_cache does not cache exceptions, so a bad lookup is retried next time.
    _nominatim_wait()
    result = _geolocator.geocode(normalised_location, timeout=10)
    if not result:
        raise ValueError(f"Could not find location: {normalised_location}")
    return (result.longitude, result.latitude, result.address)


def reverse_geocode(lat, lon):
    """
    Short, readable label for coordinates, or None if it can't be worked out.
    ServiceBusy is passed through so the caller can answer 503.
    Failures are NOT cached (previously a single failure was cached as the answer).
    """
    try:
        return _reverse_cached(lat, lon)
    except ServiceBusy:
        raise
    except Exception:
        logger.warning("Reverse geocoding failed", exc_info=True)
        return None


@lru_cache(maxsize=512)
def _reverse_cached(lat, lon):
    _nominatim_wait()
    result = _geolocator.reverse((lat, lon), timeout=10, addressdetails=True)
    if not result:
        return None
    addr = result.raw.get("address", {})
    street = addr.get("road") or addr.get("neighbourhood") or addr.get("suburb")
    city = addr.get("city") or addr.get("town") or addr.get("village") or addr.get("county")
    state = addr.get("state")
    parts = [x for x in (street, city, state) if x]
    return ", ".join(parts) if parts else result.address


def _fmt_m(metres):
    return f"{metres / 1000:.1f} km" if metres >= 1000 else f"{round(metres)} m"


def get_route(origin_coords, destination_name):
    """
    origin_coords: (lat, lon). From the browser's location, or geocoded from typed text.
    destination_name: free-text place name, geocoded via Nominatim.

    Distances are returned in metres and durations in seconds (the units OSRM
    uses). Converting to km, miles or minutes is left to the caller.

    The result does not contain anything specific to one visitor (such as a
    label for their start point), so the view can cache it and share it.
    """
    origin_lat, origin_lon = origin_coords
    if not (-90 <= origin_lat <= 90 and -180 <= origin_lon <= 180):
        raise ValueError("Your location coordinates are not valid.")

    dest_lon, dest_lat, dest_address = geocode(destination_name)

    # OSRM expects longitude,latitude order.
    url = (
        f"{OSRM_BASE_URL}/route/v1/driving/"
        f"{origin_lon},{origin_lat};{dest_lon},{dest_lat}"
        "?overview=full&geometries=geojson"
    )
    response = requests.get(url, headers={"User-Agent": _USER_AGENT}, timeout=15)
    response.raise_for_status()
    route_json = response.json()

    if route_json.get("code") != "Ok" or not route_json.get("routes"):
        raise ValueError("No route could be found between these points.")

    route = route_json["routes"][0]
    # OSRM's GeoJSON geometry is [lon, lat] per point. Leaflet wants [lat, lon].
    coordinates = [[lat, lon] for lon, lat in route["geometry"]["coordinates"]]

    distance_m = route["distance"]  # metres
    duration_s = route["duration"]  # seconds

    # OSRM snaps each input point to the nearest road and reports how far it moved.
    warnings = []
    snaps = [w.get("distance", 0) for w in route_json.get("waypoints", [])]
    if len(snaps) == 2:
        if snaps[0] > SNAP_WARNING_M:
            warnings.append(
                f"The start is about {_fmt_m(snaps[0])} from the nearest road, "
                "so the route starts from the nearest road."
            )
        if snaps[1] > SNAP_WARNING_M:
            warnings.append(
                f"The destination is about {_fmt_m(snaps[1])} from the nearest road, "
                "so the route ends at the nearest road."
            )

    # Sanity check: a driving route should not be meaningfully shorter than the
    # straight line between the points (allowing for the snapping above).
    straight_line_m = geodesic((origin_lat, origin_lon), (dest_lat, dest_lon)).meters
    if distance_m + sum(snaps) < straight_line_m * 0.99:
        logger.warning(
            "Route shorter than straight line: route=%.0fm straight=%.0fm dest=%s",
            distance_m, straight_line_m, destination_name,
        )

    return {
        "coordinates": coordinates,
        "destination_label": destination_name,
        "destination_matched": dest_address,
        "distance_m": round(distance_m, 1),
        "duration_s": round(duration_s, 1),
        "straight_line_m": round(straight_line_m, 1),
        "warnings": warnings,
    }