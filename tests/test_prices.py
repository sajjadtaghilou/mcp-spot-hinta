"""Unit tests for parsing, config, all-in maths and slot selection.

No network: the HTTP layer is replaced with a fake opener and price data
comes from tests/fixtures/.
"""

import io
import json
import sys
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mcp_spot_hinta.prices import (  # noqa: E402
    Config,
    PriceDataError,
    PriceSlot,
    SpotHintaClient,
    aggregate_hourly,
    all_in_c,
    cheapest_block,
    cheapest_slots,
    parse_slots,
)

FIXTURE = Path(__file__).parent / "fixtures" / "today_and_day_forward.json"
HELSINKI = ZoneInfo("Europe/Helsinki")


def fixture_slots(config=None):
    payload = json.loads(FIXTURE.read_text())
    return parse_slots(payload, config or Config())


class ConfigTest(unittest.TestCase):
    def test_defaults(self):
        cfg = Config.from_env({})
        self.assertEqual(cfg.region, "FI")
        self.assertEqual(cfg.resolution_minutes, 15)
        self.assertEqual((cfg.night_start_hour, cfg.night_end_hour), (22, 7))
        self.assertAlmostEqual(cfg.tax_c_per_kwh, 2.917875)

    def test_env_overrides_and_comma_decimals(self):
        cfg = Config.from_env(
            {
                "SPOT_HINTA_MARGIN_C": "0,35",
                "SPOT_HINTA_TRANSFER_DAY_C": "4.53",
                "SPOT_HINTA_TRANSFER_NIGHT_C": "2.76",
                "SPOT_HINTA_REGION": "se3",
                "SPOT_HINTA_RESOLUTION_MINUTES": "60",
            }
        )
        self.assertAlmostEqual(cfg.margin_c_per_kwh, 0.35)
        self.assertAlmostEqual(cfg.transfer_day_c_per_kwh, 4.53)
        self.assertEqual(cfg.region, "SE3")
        self.assertEqual(cfg.resolution_minutes, 60)

    def test_invalid_env_values_fail_fast(self):
        for env in (
            {"SPOT_HINTA_MARGIN_C": "cheap"},
            {"SPOT_HINTA_RESOLUTION_MINUTES": "30"},
            {"SPOT_HINTA_NIGHT_START_HOUR": "24"},
            {"SPOT_HINTA_TIMEZONE": "Not/AZone"},
        ):
            with self.subTest(env=env), self.assertRaises(PriceDataError):
                Config.from_env(env)

    def test_night_window_wraps_midnight(self):
        cfg = Config()  # night 22:00-07:00
        cases = {21: False, 22: True, 23: True, 0: True, 6: True, 7: False, 12: False}
        for hour, expected in cases.items():
            dt = datetime(2026, 12, 23, hour, 30, tzinfo=HELSINKI)
            self.assertEqual(cfg.is_night(dt), expected, f"hour {hour}")


class ParsingTest(unittest.TestCase):
    def test_fixture_parses_hourly_slots(self):
        slots = fixture_slots()
        self.assertEqual(len(slots), 48)
        self.assertTrue(all(s.minutes == 60 for s in slots))
        evening = slots[18]
        self.assertEqual(evening.start.hour, 18)
        self.assertEqual(evening.rank, 24)  # most expensive hour today
        self.assertAlmostEqual(evening.spot_with_tax_c, 28.112)

    def test_defensive_parsing_variants(self):
        payload = {
            "data": [
                # string numbers, lowercase keys, missing PriceWithTax
                {"rank": "2", "datetime": "2026-12-23T10:00:00+02:00",
                 "pricenotax": "0,10"},
                # missing rank and PriceNoTax, negative price
                {"DateTime": "2026-12-23T10:15:00+02:00", "PriceWithTax": -0.01255},
                {"DateTime": "2026-12-23T10:30:00+02:00",
                 "PriceNoTax": 0.05, "PriceWithTax": 0.06275, "Rank": 1},
                {"nonsense": True},  # skipped, not fatal
            ]
        }
        slots = parse_slots(payload, Config())
        self.assertEqual(len(slots), 3)
        self.assertTrue(all(s.minutes == 15 for s in slots))
        self.assertAlmostEqual(slots[0].spot_with_tax_c, 10 * 1.255)  # derived
        self.assertAlmostEqual(slots[1].spot_no_tax_c, -1.0)  # derived
        self.assertEqual(slots[1].rank, 1)  # computed: cheapest of the day

    def test_unusable_payload_raises(self):
        for payload in ([], [{"x": 1}], "nope", 42):
            with self.subTest(payload=payload), self.assertRaises(PriceDataError):
                parse_slots(payload, Config())


class AllInTest(unittest.TestCase):
    def test_day_and_night_transfer(self):
        cfg = Config(margin_c_per_kwh=0.4, transfer_day_c_per_kwh=4.53,
                     transfer_night_c_per_kwh=2.76, tax_c_per_kwh=2.917875)
        day = PriceSlot(datetime(2026, 12, 23, 18, tzinfo=HELSINKI), 60, 22.4, 28.112, 24)
        night = PriceSlot(datetime(2026, 12, 23, 23, tzinfo=HELSINKI), 60, 3.3, 4.1415, 6)
        self.assertAlmostEqual(all_in_c(day, cfg), 28.112 + 0.4 + 4.53 + 2.917875)
        self.assertAlmostEqual(all_in_c(night, cfg), 4.1415 + 0.4 + 2.76 + 2.917875)


class SelectionTest(unittest.TestCase):
    def setUp(self):
        self.cfg = Config()
        self.slots = fixture_slots(self.cfg)
        self.evening = [s for s in self.slots if s.start.day == 23 and s.start.hour >= 18]
        self.upcoming = self.evening + [s for s in self.slots if s.start.day == 24]

    def test_cheapest_slots_are_chronological(self):
        chosen = cheapest_slots(self.upcoming, 4, self.cfg)
        # 01:00-04:00 on 24 Dec, returned in time order (not price order)
        self.assertEqual([s.start.hour for s in chosen], [1, 2, 3, 4])
        self.assertTrue(all(s.start.day == 24 for s in chosen))

    def test_cheapest_block_is_contiguous_and_cheap(self):
        block = cheapest_block(self.upcoming, 3, self.cfg)
        self.assertEqual(len(block), 3)
        self.assertTrue(all(b.start == a.end for a, b in zip(block, block[1:])))
        # the small hours of 24 Dec beat everything on the 23rd evening
        self.assertTrue(all(s.start.day == 24 for s in block))
        self.assertLess(block[0].start.hour, 6)

    def test_aggregate_15_minute_slots_to_hourly(self):
        base = datetime(2026, 12, 23, 10, tzinfo=HELSINKI)
        quarters = [
            PriceSlot(base.replace(minute=m), 15, p, p * 1.255, r)
            for m, p, r in [(0, 4.0, 9), (15, 6.0, 12), (30, 8.0, 15), (45, 10.0, 18)]
        ]
        hourly = aggregate_hourly(quarters, self.cfg)
        self.assertEqual(len(hourly), 1)
        self.assertEqual(hourly[0].minutes, 60)
        self.assertAlmostEqual(hourly[0].spot_no_tax_c, 7.0)
        self.assertEqual(hourly[0].rank, 9)


class ClientTest(unittest.TestCase):
    def test_fetch_url_cache_and_parsing(self):
        calls = []

        class FakeResponse(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.close()

        def opener(request, timeout):
            calls.append((request.full_url, timeout))
            return FakeResponse(FIXTURE.read_bytes())

        now = [1000.0]
        client = SpotHintaClient(
            Config(cache_seconds=300), opener=opener, clock=lambda: now[0]
        )
        self.assertEqual(len(client.fetch()), 48)
        self.assertEqual(len(client.fetch()), 48)  # served from cache
        self.assertEqual(len(calls), 1)
        self.assertIn("api.spot-hinta.fi/TodayAndDayForward", calls[0][0])
        self.assertIn("region=FI", calls[0][0])
        self.assertIn("priceResolution=15", calls[0][0])
        now[0] += 301
        client.fetch()  # cache expired
        self.assertEqual(len(calls), 2)

    def test_network_failure_is_a_clean_error(self):
        def opener(request, timeout):
            raise OSError("no route to host")

        client = SpotHintaClient(Config(), opener=opener)
        with self.assertRaises(PriceDataError):
            client.fetch()


if __name__ == "__main__":
    unittest.main()
