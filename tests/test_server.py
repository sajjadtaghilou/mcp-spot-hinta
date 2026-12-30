"""Protocol and tool tests: JSON-RPC handshake, schemas, tool calls.

Everything runs against the fixture data with a frozen clock
(2026-12-23 18:30 Europe/Helsinki, the most expensive hour of the day),
so no network is needed.
"""

import io
import json
import sys
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mcp_spot_hinta.prices import Config, PriceService, parse_slots  # noqa: E402
from mcp_spot_hinta.server import MCPServer  # noqa: E402
from mcp_spot_hinta.tools import Tools  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "today_and_day_forward.json"
NOW = datetime(2026, 12, 23, 18, 30, tzinfo=ZoneInfo("Europe/Helsinki"))


def make_server(now=NOW, payload=None, config=None):
    config = config or Config()
    payload = json.loads(FIXTURE.read_text()) if payload is None else payload
    service = PriceService(
        config=config,
        fetch=lambda: parse_slots(payload, config),
        now=lambda: now,
    )
    return MCPServer(Tools(service))


def call(server, name, arguments=None, request_id=7):
    return server.handle(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        }
    )


class HandshakeTest(unittest.TestCase):
    def setUp(self):
        self.server = make_server()

    def test_initialize_echoes_supported_version(self):
        for version in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
            with self.subTest(version=version):
                response = self.server.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": version,
                            "capabilities": {},
                            "clientInfo": {"name": "test", "version": "0"},
                        },
                    }
                )
                result = response["result"]
                self.assertEqual(result["protocolVersion"], version)
                self.assertIn("tools", result["capabilities"])
                self.assertEqual(result["serverInfo"]["name"], "mcp-spot-hinta")

    def test_initialize_unknown_version_offers_latest(self):
        response = self.server.handle(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "1999-01-01"}}
        )
        self.assertEqual(response["result"]["protocolVersion"], "2025-11-25")

    def test_notifications_get_no_reply_and_ping_works(self):
        self.assertIsNone(
            self.server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        )
        self.assertEqual(
            self.server.handle({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
            {"jsonrpc": "2.0", "id": 2, "result": {}},
        )

    def test_unknown_method_and_tool_are_protocol_errors(self):
        response = self.server.handle(
            {"jsonrpc": "2.0", "id": 3, "method": "resources/list"}
        )
        self.assertEqual(response["error"]["code"], -32601)
        response = call(self.server, "make_coffee")
        self.assertEqual(response["error"]["code"], -32602)

    def test_bad_arguments_are_protocol_errors(self):
        for name, args in (
            ("get_cheapest_hours", {"hours": 99}),
            ("get_cheapest_hours", {"contiguous": "yes"}),
            ("get_price_schedule", {"day": "yesterday"}),
            ("get_price_schedule", {"resolution_minutes": 30}),
            ("should_i_run_now", {"duration_hours": "two"}),
        ):
            with self.subTest(name=name, args=args):
                self.assertEqual(call(self.server, name, args)["error"]["code"], -32602)

    def test_serve_loop_framing_and_parse_error_recovery(self):
        stdin = io.StringIO(
            "\n".join(
                [
                    '{"jsonrpc":"2.0","id":1,"method":"initialize",'
                    '"params":{"protocolVersion":"2025-06-18"}}',
                    '{"jsonrpc":"2.0","method":"notifications/initialized"}',
                    "this is not json",
                    '{"jsonrpc":"2.0","id":2,"method":"ping"}',
                    "",
                ]
            )
        )
        stdout = io.StringIO()
        self.assertEqual(self.server.serve(stdin, stdout), 0)
        lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual([line["id"] for line in lines], [1, None, 2])
        self.assertEqual(lines[1]["error"]["code"], -32700)


class ToolsListTest(unittest.TestCase):
    def test_tool_schemas_are_well_formed(self):
        server = make_server()
        response = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = response["result"]["tools"]
        self.assertEqual(
            [t["name"] for t in tools],
            [
                "get_current_price",
                "get_cheapest_hours",
                "get_price_schedule",
                "should_i_run_now",
            ],
        )
        for tool in tools:
            schema = tool["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertTrue(tool["description"])
            for required in schema.get("required", []):
                self.assertIn(required, schema["properties"])
            self.assertTrue(tool["annotations"]["readOnlyHint"])


class ToolCallTest(unittest.TestCase):
    def setUp(self):
        self.server = make_server()

    def structured(self, name, arguments=None):
        response = call(self.server, name, arguments)
        self.assertNotIn("error", response, response)
        result = response["result"]
        self.assertFalse(result["isError"], result)
        # text content and structuredContent carry the same payload
        self.assertEqual(json.loads(result["content"][0]["text"]),
                         result["structuredContent"])
        return result["structuredContent"]

    def test_get_current_price(self):
        data = self.structured("get_current_price")
        self.assertEqual(data["rank_today"], 24)
        self.assertEqual(data["slots_today"], 24)
        self.assertEqual(data["assessment"], "expensive")
        breakdown = data["breakdown_c_per_kwh"]
        self.assertAlmostEqual(breakdown["spot_with_tax"], 28.112)
        self.assertEqual(breakdown["transfer_period"], "day")
        self.assertAlmostEqual(
            breakdown["all_in"],
            breakdown["spot_with_tax"] + breakdown["margin"]
            + breakdown["transfer"] + breakdown["electricity_tax"],
            places=3,
        )
        self.assertIn("33.93 c/kWh all-in", data["summary"])

    def test_get_cheapest_hours_contiguous_block(self):
        data = self.structured(
            "get_cheapest_hours", {"hours": 3, "contiguous": True}
        )
        self.assertTrue(data["window_start"].startswith("2026-12-24T02:00"))
        self.assertTrue(data["window_end"].startswith("2026-12-24T05:00"))
        self.assertEqual(len(data["slots"]), 3)
        self.assertTrue(data["includes_tomorrow"])

    def test_get_cheapest_hours_defaults_and_today_only(self):
        data = self.structured("get_cheapest_hours")
        self.assertEqual(data["requested_hours"], 6)
        self.assertEqual(len(data["slots"]), 6)
        today_only = self.structured(
            "get_cheapest_hours", {"hours": 2, "include_tomorrow": False}
        )
        self.assertTrue(
            all(s["start"].startswith("2026-12-23") for s in today_only["slots"])
        )

    def test_get_price_schedule_today_and_tomorrow(self):
        today = self.structured("get_price_schedule")
        self.assertTrue(today["available"])
        self.assertEqual(len(today["slots"]), 24)
        self.assertLess(
            today["all_in_min_c_per_kwh"], today["all_in_avg_c_per_kwh"]
        )
        self.assertLess(
            today["all_in_avg_c_per_kwh"], today["all_in_max_c_per_kwh"]
        )
        tomorrow = self.structured("get_price_schedule", {"day": "tomorrow"})
        self.assertEqual(tomorrow["date"], "2026-12-24")
        self.assertLess(
            tomorrow["all_in_avg_c_per_kwh"], today["all_in_avg_c_per_kwh"]
        )

    def test_tomorrow_not_yet_published_is_a_friendly_result(self):
        payload = json.loads(FIXTURE.read_text())[:24]  # today only
        server = make_server(payload=payload)
        response = call(server, "get_price_schedule", {"day": "tomorrow"})
        data = response["result"]["structuredContent"]
        self.assertFalse(data["available"])
        self.assertIn("14:00", data["summary"])

    def test_should_i_run_now_waits_during_the_evening_peak(self):
        data = self.structured(
            "should_i_run_now",
            {"duration_hours": 2, "energy_kwh": 1.5, "appliance": "the dishwasher"},
        )
        self.assertEqual(data["recommendation"], "wait")
        self.assertGreater(data["saving_c_per_kwh_by_waiting"], 10)
        self.assertGreater(data["cost_now_eur"], data["cost_at_cheapest_eur"])
        self.assertIn("dishwasher", data["summary"])

    def test_should_i_run_now_at_a_cheap_hour(self):
        cheap_now = datetime(2026, 12, 24, 3, 5, tzinfo=ZoneInfo("Europe/Helsinki"))
        server = make_server(now=cheap_now)
        response = call(server, "should_i_run_now", {"duration_hours": 2})
        data = response["result"]["structuredContent"]
        self.assertEqual(data["recommendation"], "run_now")

    def test_upstream_failure_is_an_iserror_result_not_a_crash(self):
        def broken_fetch():
            from mcp_spot_hinta.prices import PriceDataError

            raise PriceDataError("Could not fetch prices.")

        service = PriceService(config=Config(), fetch=broken_fetch, now=lambda: NOW)
        server = MCPServer(Tools(service))
        response = call(server, "get_current_price")
        self.assertTrue(response["result"]["isError"])
        self.assertIn("Could not fetch", response["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
