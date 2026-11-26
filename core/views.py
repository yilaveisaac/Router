import hashlib
import json
import logging
import time
from functools import wraps

from django.conf import settings
from django.core.cache import cache
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_POST

from API.route_plotter import ServiceBusy, geocode, get_route, reverse_geocode

logger = logging.getLogger(__name__)

ROUTE_CACHE_SECONDS = 60 * 60   # how long a computed route is reused
MAX_TEXT = 200                  # longest place name / label we accept


# ---------------------------------------------------------------- helpers

def client_ip(request):
    """
    The visitor's IP for rate limiting.
    Behind nginx, every request arrives from nginx's own address, so set
    RATE_LIMIT_TRUST_X_FORWARDED_FOR = True in settings AND make nginx overwrite the
    header (proxy_set_header X-Forwarded-For $remote_addr;). Never enable the setting
    when the app is reachable directly, because the header could then be forged.
    """
    if getattr(settings, "RATE_LIMIT_TRUST_X_FORWARDED_FOR", False):
        forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "unknown")


def rate_limit(scope, limit, window=60):
    """Allow at most `limit` calls per `window` seconds per IP (fixed window, cache-backed)."""
    def decorator(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            bucket = int(time.time() // window)
            key = f"rl:{scope}:{client_ip(request)}:{bucket}"
            cache.add(key, 0, timeout=window)
            try:
                count = cache.incr(key)
            except ValueError:  # key expired between add and incr
                cache.set(key, 1, timeout=window)
                count = 1
            if count > limit:
                response = JsonResponse(
                    {"error": "Too many requests. Please wait a minute and try again."},
                    status=429,
                )
                response["Retry-After"] = str(window)
                return response
            return view(request, *args, **kwargs)
        return wrapper
    return decorator


def _clean_text(value):
    """Return a stripped string, or raise ValueError if it isn't a sensible one."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Expected text")
    value = value.strip()
    if len(value) > MAX_TEXT:
        raise ValueError("Text too long")
    return value


def _normalise(text):
    return " ".join(text.casefold().split())


# ---------------------------------------------------------------- pages

@ensure_csrf_cookie
def index(request):
    # The page has no <form {% csrf_token %}> (requests go through fetch), so Django
    # would never set the csrftoken cookie for a first-time visitor and every POST
    # to the API would fail with 403. This decorator sets the cookie.
    return render(request, "index.html")


# ---------------------------------------------------------------- API

@require_POST
@csrf_protect
@rate_limit("route", limit=20)
def get_route_api(request):
    # Start point is EITHER the browser's coordinates (origin_lat/origin_lng, optionally
    # with origin_label) OR typed text (origin_text) when location is unavailable.
    try:
        payload = json.loads(request.body)
        destination = _clean_text(payload.get("destination"))
        origin_text = _clean_text(payload.get("origin_text"))
        origin_label = _clean_text(payload.get("origin_label")) or "Your location"
        if not origin_text:
            origin_lat = float(payload["origin_lat"])
            origin_lng = float(payload["origin_lng"])
    except (KeyError, ValueError, TypeError, AttributeError, json.JSONDecodeError):
        return JsonResponse(
            {"error": "Invalid request. Provide a destination and a starting point."},
            status=400,
        )

    if not destination:
        return JsonResponse({"error": "Please enter a destination."}, status=400)

    try:
        origin_matched = None
        if origin_text:
            o_lon, o_lat, origin_matched = geocode(origin_text)
            origin_coords = (o_lat, o_lon)
            origin_label = origin_text
            origin_key = _normalise(origin_text)
        else:
            origin_coords = (origin_lat, origin_lng)
            origin_key = f"{origin_lat:.4f},{origin_lng:.4f}"  # about 11 m precision

        digest = hashlib.sha256(f"{origin_key}|{_normalise(destination)}".encode()).hexdigest()
        cache_key = f"route:{digest}"

        data = cache.get(cache_key)
        if data is None:
            data = get_route(origin_coords, destination)
            cache.set(cache_key, data, ROUTE_CACHE_SECONDS)

        # Visitor-specific fields are added AFTER the cache, so they are never shared.
        data = {**data, "origin_label": origin_label, "origin_matched": origin_matched}
    except ServiceBusy as e:
        return JsonResponse({"error": str(e)}, status=503)
    except ValueError as e:
        # Known, user-facing failure: place not found, no route, bad coordinates
        return JsonResponse({"error": str(e)}, status=404)
    except Exception:
        logger.exception("Route lookup failed for destination=%s", destination)
        return JsonResponse(
            {"error": "Something went wrong finding that route. Please try again."},
            status=500,
        )

    return JsonResponse(data)


@require_POST
@csrf_protect
@rate_limit("locate", limit=20)
def locate_api(request):
    # POST + JSON body so precise coordinates never appear in URLs or access logs.
    try:
        payload = json.loads(request.body)
        lat = float(payload["lat"])
        lng = float(payload["lng"])
    except (KeyError, ValueError, TypeError, AttributeError, json.JSONDecodeError):
        return JsonResponse({"error": "Provide lat and lng."}, status=400)

    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return JsonResponse({"error": "Coordinates out of range."}, status=400)

    try:
        # Rounded so nearby fixes share a cache entry
        label = reverse_geocode(round(lat, 4), round(lng, 4))
    except ServiceBusy as e:
        return JsonResponse({"error": str(e)}, status=503)

    return JsonResponse({"label": label})  # label may be None; the page then keeps "Location found"


# ---------------------------------------------------------------- guides

# The slug is also the template file name in templates/guides/.
GUIDES = [
    {
        "slug": "how-distance-and-travel-time-are-calculated",
        "title": "How distance and travel time are calculated, and why they differ from Google Maps",
        "summary": "What happens between typing a destination and seeing a route, and how far to trust the numbers.",
    },
    {
        "slug": "estimate-fuel-cost-for-a-road-trip",
        "title": "How to estimate fuel cost for a road trip",
        "summary": "A simple formula, a worked example and the extras that push costs up.",
    },
    {
        "slug": "distances-between-nigerian-cities",
        "title": "Distances and driving times between major Nigerian cities",
        "summary": "Road distances and free-flow driving times for popular intercity routes.",
    },
    {
        "slug": "location-not-detected-fix",
        "title": "Location not detected? How to allow location access in your browser",
        "summary": "Fix permission and device settings, and learn how live location works.",
    },
    {
        "slug": "road-trip-planning-checklist",
        "title": "A road trip planning checklist for long drives",
        "summary": "What to check, carry and plan before you set off.",
    },
]


def guides_index(request):
    return render(request, "guides/index.html", {"guides": GUIDES})


def guide_detail(request, slug):
    guide = next((g for g in GUIDES if g["slug"] == slug), None)
    if guide is None:
        raise Http404("Guide not found")
    others = [g for g in GUIDES if g["slug"] != slug]
    return render(request, f"guides/{slug}.html", {"guide": guide, "guides": others})