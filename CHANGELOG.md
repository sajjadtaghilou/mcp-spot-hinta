# Changelog

## 0.1.0 — 2026-12-23

- Initial release.
- Zero-dependency MCP server over stdio (protocol versions
  2024-11-05 – 2025-11-25) exposing Finnish spot electricity prices
  from api.spot-hinta.fi.
- Tools: `get_current_price`, `get_cheapest_hours`,
  `get_price_schedule`, `should_i_run_now`.
- All-in price calculation (spot + margin + day/night grid transfer +
  electricity tax), configurable via environment variables.
- Hourly and 15-minute slots, polite in-memory caching, `--check` and
  `--tools` CLI helpers.
