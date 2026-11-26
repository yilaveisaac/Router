"""
Run with:  python manage.py test core.test_views
Assumes the URLs /, /api/route/ and /api/locate/ exist as set up earlier.
"""
import json
from unittest.mock import patch

from django.core.cache import cache
from django.test import Client, SimpleTestCase, override_settings

from API.route_plotter import ServiceBusy

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}

ROUTE = {
    "coordinates": [[6.5, 3.4], [7.38, 3.9]],
    "destination_label": "Ibadan",
    "destination_matched": "Ibadan, Oyo, Nigeria",
    "distance_m": 123456.7,
    "duration_s": 5400.0,
    "straight_line_m": 110000.0,
    "warnings": [],
}


def post(client, url, payload, **extra):
    return client.post(url, data=json.dumps(payload), content_type="application/json", **extra)


@override_settings(CACHES=LOCMEM)
class ApiTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()

    # ---- CSRF ----
    def test_first_visit_gets_a_csrf_cookie_and_posts_then_work(self):
        browser = Client(enforce_csrf_checks=True)
        self.assertIn("csrftoken", browser.get("/").cookies)
        token = browser.cookies["csrftoken"].value
        with patch("core.views.get_route", return_value=dict(ROUTE)):
            ok = post(browser, "/api/route/", {"origin_lat": 6.5, "origin_lng": 3.4, "destination": "Ibadan"},
                      HTTP_X_CSRFTOKEN=token)
            no_token = post(browser, "/api/route/", {"origin_lat": 6.5, "origin_lng": 3.4, "destination": "Ibadan"})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(no_token.status_code, 403)

    # ---- typed starting point ----
    def test_typed_start_is_geocoded_and_labelled(self):
        with patch("core.views.geocode", return_value=(3.4, 6.5, "Lagos, Nigeria")), \
             patch("core.views.get_route", return_value=dict(ROUTE)) as gr:
            r = post(self.client, "/api/route/", {"origin_text": "Lagos", "destination": "Ibadan"})
        body = r.json()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(body["origin_label"], "Lagos")
        self.assertEqual(body["origin_matched"], "Lagos, Nigeria")
        self.assertEqual(gr.call_args[0][0], (6.5, 3.4))      # (lat, lon)

    def test_gps_start_uses_label_from_page(self):
        with patch("core.views.get_route", return_value=dict(ROUTE)):
            r = post(self.client, "/api/route/", {"origin_lat": 6.5, "origin_lng": 3.4,
                                                  "origin_label": "Allen Avenue, Ikeja", "destination": "Ibadan"})
        self.assertEqual(r.json()["origin_label"], "Allen Avenue, Ikeja")
        self.assertIsNone(r.json()["origin_matched"])

    # ---- caching ----
    def test_identical_requests_are_computed_once(self):
        with patch("core.views.get_route", return_value=dict(ROUTE)) as gr:
            for _ in range(3):
                post(self.client, "/api/route/", {"origin_lat": 6.5, "origin_lng": 3.4, "destination": " IBADAN "})
        self.assertEqual(gr.call_count, 1)

    def test_visitor_labels_are_not_shared_through_the_cache(self):
        with patch("core.views.get_route", return_value=dict(ROUTE)):
            a = post(self.client, "/api/route/", {"origin_lat": 6.5, "origin_lng": 3.4,
                                                  "origin_label": "Visitor A place", "destination": "Ibadan"})
            b = post(self.client, "/api/route/", {"origin_lat": 6.5, "origin_lng": 3.4,
                                                  "origin_label": "Visitor B place", "destination": "Ibadan"})
        self.assertEqual(a.json()["origin_label"], "Visitor A place")
        self.assertEqual(b.json()["origin_label"], "Visitor B place")

    # ---- rate limiting ----
    def test_route_is_rate_limited_per_ip(self):
        payload = {"origin_lat": 6.5, "origin_lng": 3.4, "destination": "Ibadan"}
        with patch("core.views.get_route", return_value=dict(ROUTE)):
            codes = [post(self.client, "/api/route/", payload).status_code for _ in range(21)]
            other_ip = post(self.client, "/api/route/", payload, REMOTE_ADDR="10.9.9.9").status_code
        self.assertEqual(codes[:20], [200] * 20)
        self.assertEqual(codes[20], 429)
        self.assertEqual(other_ip, 200)

    @override_settings(RATE_LIMIT_TRUST_X_FORWARDED_FOR=True)
    def test_forwarded_header_used_only_when_trusted(self):
        payload = {"origin_lat": 6.5, "origin_lng": 3.4, "destination": "Ibadan"}
        with patch("core.views.get_route", return_value=dict(ROUTE)):
            for _ in range(21):
                last = post(self.client, "/api/route/", payload, HTTP_X_FORWARDED_FOR="1.2.3.4, 10.0.0.1")
            other = post(self.client, "/api/route/", payload, HTTP_X_FORWARDED_FOR="5.6.7.8")
        self.assertEqual(last.status_code, 429)
        self.assertEqual(other.status_code, 200)

    # ---- errors ----
    def test_busy_geocoder_returns_503(self):
        with patch("core.views.get_route", side_effect=ServiceBusy("busy")):
            r = post(self.client, "/api/route/", {"origin_lat": 6.5, "origin_lng": 3.4, "destination": "Ibadan"})
        self.assertEqual(r.status_code, 503)

    def test_bad_payloads_return_400(self):
        for payload in [{}, {"destination": "Ibadan"}, {"destination": 5, "origin_lat": 1, "origin_lng": 1},
                        {"destination": "x" * 500, "origin_lat": 1, "origin_lng": 1},
                        {"destination": "", "origin_lat": 1, "origin_lng": 1}]:
            self.assertEqual(post(self.client, "/api/route/", payload).status_code, 400, payload)

    def test_nan_coordinates_are_rejected(self):
        r = self.client.post("/api/route/", data='{"destination": "Ibadan", "origin_lat": NaN, "origin_lng": 3.4}',
                             content_type="application/json")
        self.assertIn(r.status_code, (400, 404))

    # ---- locate ----
    def test_locate_returns_label_or_none(self):
        with patch("core.views.reverse_geocode", return_value="Ikeja, Lagos"):
            self.assertEqual(post(self.client, "/api/locate/", {"lat": 6.6, "lng": 3.35}).json(), {"label": "Ikeja, Lagos"})
        with patch("core.views.reverse_geocode", return_value=None):
            self.assertEqual(post(self.client, "/api/locate/", {"lat": 6.6, "lng": 3.35}).json(), {"label": None})

    def test_locate_rejects_out_of_range_and_get(self):
        self.assertEqual(post(self.client, "/api/locate/", {"lat": 95, "lng": 3}).status_code, 400)
        self.assertEqual(self.client.get("/api/locate/").status_code, 405)