"""Run: python3 -m unittest discover -s scripts"""

import copy
import datetime as dt
import threading
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import contributions
from brand import THEMES
from contributions import LOGIN_RE, DataError, fetch, merge, parse_calendar
from render_sequencer import LEFT, STEP, TOP, levels, render
from test_header import resting_transforms


def payload(start=dt.date(2025, 10, 12), days=371, count=lambda i: i % 7):
    weeks, week = [], []
    for i in range(days):
        week.append({"date": (start + dt.timedelta(days=i)).isoformat(), "contributionCount": count(i)})
        if len(week) == 7:
            weeks.append({"contributionDays": week})
            week = []
    if week:
        weeks.append({"contributionDays": week})
    return {"data": {"user": {"contributionsCollection": {"contributionCalendar": {"weeks": weeks}}}}}


def first_day(p):
    return p["data"]["user"]["contributionsCollection"]["contributionCalendar"]["weeks"][0]["contributionDays"][0]


class ParseCalendar(unittest.TestCase):
    def test_valid(self):
        days = parse_calendar(payload(), "a")
        self.assertEqual(len(days), 371)

    def test_rejects_graphql_errors(self):
        p = payload()
        p["errors"] = [{"message": "nope"}]
        with self.assertRaises(DataError):
            parse_calendar(p, "a")

    def test_rejects_missing_user(self):
        with self.assertRaises(DataError):
            parse_calendar({"data": {"user": None}}, "a")

    def test_rejects_bad_values(self):
        for bad in (-1, 1.5, "3", True, None, 10**9):
            p = copy.deepcopy(payload())
            first_day(p)["contributionCount"] = bad
            with self.subTest(bad=bad), self.assertRaises(DataError):
                parse_calendar(p, "a")

    def test_rejects_bad_dates(self):
        for bad in ("2025-13-01", "2025-1-1", "<script>", None):
            p = copy.deepcopy(payload())
            first_day(p)["date"] = bad
            with self.subTest(bad=bad), self.assertRaises(DataError):
                parse_calendar(p, "a")

    def test_rejects_duplicate_dates(self):
        p = payload()
        weeks = p["data"]["user"]["contributionsCollection"]["contributionCalendar"]["weeks"]
        weeks[1]["contributionDays"][0]["date"] = weeks[0]["contributionDays"][0]["date"]
        with self.assertRaises(DataError):
            parse_calendar(p, "a")

    def test_rejects_truncated_calendar(self):
        with self.assertRaises(DataError):
            parse_calendar(payload(days=30), "a")

    def test_rejects_a_missing_day(self):
        # Merging would zero-fill the hole and silently lose that day.
        p = payload()
        del p["data"]["user"]["contributionsCollection"]["contributionCalendar"]["weeks"][10]["contributionDays"][3]
        with self.assertRaises(DataError):
            parse_calendar(p, "a")


class Logins(unittest.TestCase):
    def test_login_pattern(self):
        for ok in ("jacob7choi-xyz", "jacobjax7choi", "a"):
            self.assertTrue(LOGIN_RE.fullmatch(ok), ok)
        for bad in ("-a", "a-", "a--b", "a b", "a/../b", "x" * 40, ""):
            self.assertFalse(LOGIN_RE.fullmatch(bad), bad)


class Fetch(unittest.TestCase):
    """fetch() against a local server standing in for api.github.com."""

    def serve(self, status, headers=(), body=b"{}"):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                seen.append((self.path, self.headers.get("Authorization")))
                # Only the first request gets the scripted answer, so a client
                # that follows a redirect succeeds instead of looping.
                first = len(seen) == 1
                self.send_response(status if first else 200)
                for name, value in headers if first else ():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = answer

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        api = mock.patch.object(contributions, "API", f"http://127.0.0.1:{server.server_port}/graphql")
        api.start()
        self.addCleanup(api.stop)
        return seen

    def test_returns_the_decoded_body(self):
        seen = self.serve(200, body=b'{"data": 1}')
        self.assertEqual(fetch("a", "token"), {"data": 1})
        self.assertEqual(seen, [("/graphql", "bearer token")])

    def test_a_redirect_never_receives_the_token(self):
        seen = self.serve(302, headers=[("Location", "/elsewhere")])
        with self.assertRaises(urllib.error.HTTPError) as caught:
            fetch("a", "token")
        caught.exception.close()
        self.assertEqual([path for path, _ in seen], ["/graphql"])

    def test_rejects_an_oversized_response(self):
        self.serve(200, body=b'{"data": 1}')
        with mock.patch.object(contributions, "MAX_BYTES", 5), self.assertRaises(DataError):
            fetch("a", "token")


class MergeAndRender(unittest.TestCase):
    def test_merge_sums_shared_days_and_keeps_edge_days(self):
        a = {dt.date(2026, 1, 1): 2, dt.date(2026, 1, 2): 1}
        b = {dt.date(2026, 1, 2): 3, dt.date(2026, 1, 3): 4}
        self.assertEqual(
            merge([a, b]),
            [(dt.date(2026, 1, 1), 2), (dt.date(2026, 1, 2), 4), (dt.date(2026, 1, 3), 4)],
        )

    def test_merge_tolerates_a_one_day_edge_offset(self):
        a = parse_calendar(payload(start=dt.date(2025, 10, 12)), "a")
        b = parse_calendar(payload(start=dt.date(2025, 10, 13)), "b")
        self.assertEqual(len(merge([a, b])), 372)

    def test_merge_refuses_a_two_day_offset_at_either_end(self):
        a = parse_calendar(payload(start=dt.date(2025, 10, 12), days=371), "a")
        late_start = parse_calendar(payload(start=dt.date(2025, 10, 14), days=369), "b")
        early_end = parse_calendar(payload(start=dt.date(2025, 10, 12), days=369), "b")
        for name, b in (("start", late_start), ("end", early_end)):
            with self.subTest(end=name), self.assertRaises(DataError):
                merge([a, b])

    def test_merge_refuses_calendars_from_different_years(self):
        a = parse_calendar(payload(start=dt.date(2024, 10, 13)), "a")
        b = parse_calendar(payload(start=dt.date(2025, 10, 12)), "b")
        with self.assertRaises(DataError):
            merge([a, b])

    def test_render_is_wellformed_static_svg(self):
        days = merge([parse_calendar(payload(), "a"), parse_calendar(payload(count=lambda i: 0), "b")])
        for theme in ("dark", "light"):
            svg = render(days, theme)
            root = ET.fromstring(svg)  # raises if not well-formed XML
            self.assertTrue(root.tag.endswith("svg"))
            lowered = svg.lower()
            for forbidden in ("<script", "javascript:", "onload", "<foreignobject", "http://", "https://"):
                # The only URL allowed is the SVG namespace declaration.
                hits = lowered.replace('xmlns="http://www.w3.org/2000/svg"', "").count(forbidden)
                self.assertEqual(hits, 0, forbidden)

    def test_resting_frame_needs_no_animation(self):
        svg = render(merge([parse_calendar(payload(), "a")]), "dark")
        self.assertEqual(resting_transforms(svg), [])

    def test_grid_has_one_cell_per_day(self):
        days = merge([parse_calendar(payload(), "a")])
        root = ET.fromstring(render(days, "dark"))
        ns = "{http://www.w3.org/2000/svg}"
        # Day cells are the 14px rects without a class. Legend swatches are
        # 10px, and the flash/ring overlays carry class="f" or class="r".
        cells = [r for r in root.iter(f"{ns}rect") if r.get("width") == "14" and not r.get("class")]
        self.assertEqual(len(cells), len(days))

    def test_each_day_sits_in_its_week_and_weekday(self):
        # Calendars start on a Sunday; a one-day edge offset between accounts
        # can make the merged range start on a Saturday.
        for start in (dt.date(2025, 10, 12), dt.date(2025, 10, 11)):
            days = merge([parse_calendar(payload(start=start), "a")])
            first_sunday = start - dt.timedelta(days=start.isoweekday() % 7)
            want = []
            for d, _ in days:
                week, weekday = divmod((d - first_sunday).days, 7)
                want.append((LEFT + week * STEP, TOP + weekday * STEP))
            root = ET.fromstring(render(days, "dark"))
            rects = root.iter("{http://www.w3.org/2000/svg}rect")
            got = [(int(r.get("x")), int(r.get("y"))) for r in rects if r.get("width") == "14" and not r.get("class")]
            with self.subTest(start=start):
                self.assertEqual(got, want)

    def test_reduced_motion_stops_every_animation(self):
        svg = render(merge([parse_calendar(payload(), "a")]), "dark")
        self.assertIn("@media (prefers-reduced-motion:reduce){.f,.r,.ph{animation:none}}", svg)

    def test_labels_cover_both_ends_and_every_weekday(self):
        days = merge([parse_calendar(payload(), "a")])
        root = ET.fromstring(render(days, "dark"))
        texts = [t.text for t in root.iter("{http://www.w3.org/2000/svg}text")]
        months = [t for t in texts if t in {d.strftime("%b") for d, _ in days}]
        self.assertEqual(months[0], days[0][0].strftime("%b"))
        self.assertEqual(months[-1], days[-1][0].strftime("%b"))
        for name in ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Less", "More"):
            self.assertIn(name, texts)

    def test_partial_first_month_keeps_its_label(self):
        # The window CI actually received on 2026-10-18 (UTC): 365 days from
        # Sun 2025-10-19, so October owns only two columns before November.
        days = merge([parse_calendar(payload(start=dt.date(2025, 10, 19), days=365), "a")])
        root = ET.fromstring(render(days, "dark"))
        texts = [t.text for t in root.iter("{http://www.w3.org/2000/svg}text")]
        self.assertEqual(texts.count("Oct"), 2)

    def test_headline_is_the_merged_total(self):
        a = parse_calendar(payload(count=lambda i: 2), "a")
        b = parse_calendar(payload(count=lambda i: 1), "b")
        days = merge([a, b])
        total = sum(c for _, c in days)
        self.assertEqual(total, 3 * 371)
        self.assertIn(f"{total:,} contributions in the last year", render(days, "dark"))

    def test_footer_spells_out_the_date_range(self):
        days = merge([parse_calendar(payload(), "a")])
        self.assertIn(">Oct 2025 to Oct 2026 · Personal + Work Accounts<", render(days, "dark"))

    def test_every_square_is_outlined_and_labels_use_the_ink_colour(self):
        days = merge([parse_calendar(payload(), "a")])
        for theme, outline in (("dark", "#6e7681"), ("light", THEMES["light"]["ink"])):
            svg = render(days, theme)
            with self.subTest(theme=theme):
                self.assertIn(f'<g stroke="{outline}" stroke-width="1">', svg)
                self.assertIn(f'font-size="11" fill="{THEMES[theme]["ink"]}">', svg)
                # Faint cells must not fade their outline along with their fill.
                self.assertNotIn(' opacity="0.32"', svg)

    def test_levels_are_bounded_and_monotone(self):
        self.assertEqual(levels([0, 0, 0]), [0, 0, 0])
        lv = levels([0, 1, 2, 3, 4, 5, 6, 7, 8, 100])
        self.assertEqual(lv[0], 0)
        self.assertEqual(lv[-1], 4)
        self.assertTrue(all(1 <= x <= 4 for x in lv[1:]))
        self.assertEqual(lv[1:], sorted(lv[1:]))

    def test_render_handles_all_zero_year(self):
        days = merge([parse_calendar(payload(count=lambda i: 0), "a")])
        ET.fromstring(render(days, "dark"))

    def test_render_is_deterministic(self):
        days = merge([parse_calendar(payload(), "a")])
        self.assertEqual(render(days, "dark"), render(days, "dark"))


if __name__ == "__main__":
    unittest.main()
