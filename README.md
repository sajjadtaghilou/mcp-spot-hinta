# mcp-spot-hinta ⚡

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
[![Dependencies: none](https://img.shields.io/badge/dependencies-none-brightgreen)](#why-zero-dependencies)
[![MCP: stdio](https://img.shields.io/badge/MCP-stdio-purple)](https://modelcontextprotocol.io/)
[![License: MIT](https://img.shields.io/badge/license-MIT-yellow)](LICENSE)

**Ask your AI assistant when to run the dishwasher.**

`mcp-spot-hinta` is a tiny [Model Context Protocol](https://modelcontextprotocol.io/)
server that gives Claude, Copilot and other MCP-capable assistants live
Finnish spot electricity prices — not just the raw spot price, but the
**all-in price you actually pay** (spot + contract margin + grid transfer
+ electricity tax), in c/kWh.

> *"Should I run the dishwasher now, or wait?"*
> *"Wait: running the dishwasher for 2 h now averages 32.30 c/kWh all-in,
> but starting Thu 02:00 averages 6.39 c/kWh — saving 25.91 c/kWh."*

- 🇫🇮 Data from the free, keyless [api.spot-hinta.fi](https://spot-hinta.fi/)
  (Nord Pool day-ahead prices; tomorrow's appear ~14:00 Finnish time)
- 🕐 Hourly **and** 15-minute slots, handled automatically
- 🌙 Day/night grid transfer (default night window 22:00–07:00)
- 📦 **Zero dependencies** — Python 3.10+ standard library only
- 🔒 No API key, no account, no telemetry; the only network call is to
  api.spot-hinta.fi, cached politely (the API allows ~1 request/minute)

## Quickstart (< 1 minute)

```sh
git clone https://github.com/sajjadtaghilou/mcp-spot-hinta.git
cd mcp-spot-hinta
python3 -m pip install .        # or: pipx install .  /  uv tool install .
mcp-spot-hinta --check          # smoke test: prints the current all-in price
```

No install at all also works — the package is pure standard library:

```sh
PYTHONPATH=src python3 -m mcp_spot_hinta --check
```

Then point your assistant at it (pick one):

### Claude Desktop

Add to `claude_desktop_config.json`
(Settings → Developer → Edit Config), then restart Claude:

```json
{
  "mcpServers": {
    "spot-hinta": {
      "command": "mcp-spot-hinta",
      "env": {
        "SPOT_HINTA_MARGIN_C": "0.40",
        "SPOT_HINTA_TRANSFER_DAY_C": "4.53",
        "SPOT_HINTA_TRANSFER_NIGHT_C": "2.76"
      }
    }
  }
}
```

### Claude Code

```sh
claude mcp add spot-hinta \
  --env SPOT_HINTA_MARGIN_C=0.40 \
  --env SPOT_HINTA_TRANSFER_DAY_C=4.53 \
  --env SPOT_HINTA_TRANSFER_NIGHT_C=2.76 \
  -- mcp-spot-hinta
```

### VS Code / Copilot

Create `.vscode/mcp.json` in your workspace (or use
**MCP: Add Server** from the Command Palette):

```json
{
  "servers": {
    "spot-hinta": {
      "type": "stdio",
      "command": "mcp-spot-hinta",
      "env": {
        "SPOT_HINTA_MARGIN_C": "0.40",
        "SPOT_HINTA_TRANSFER_DAY_C": "4.53",
        "SPOT_HINTA_TRANSFER_NIGHT_C": "2.76"
      }
    }
  }
}
```

Not installed? Replace `"command": "mcp-spot-hinta"` with
`"command": "uvx", "args": ["--from", "/path/to/mcp-spot-hinta", "mcp-spot-hinta"]`,
or run it straight from the checkout with
`"command": "python3", "args": ["-m", "mcp_spot_hinta"]` and
`"env": { "PYTHONPATH": "/path/to/mcp-spot-hinta/src" }`.

## Try asking

- *"What does electricity cost right now, all-in?"*
- *"When are the cheapest 4 hours to charge the car tonight?"*
  (asks for one contiguous block)
- *"Should I run the sauna now or later? It heats for about 1.5 hours."*
- *"Show me tomorrow's price schedule. When is it cheapest?"*
- *"I'm doing laundry sometime before tomorrow morning — plan it around
  the cheapest hours."*

## Tools

| Tool | What it answers | Arguments |
| --- | --- | --- |
| `get_current_price` | Spot + all-in price now, rank among today's slots (1 = cheapest), today's min/max/avg | — |
| `get_cheapest_hours` | Cheapest upcoming slots by all-in price, optionally one uninterrupted block | `hours` (default 6), `contiguous`, `include_tomorrow` |
| `get_price_schedule` | A whole day's slots with min/max/avg and cheapest/most expensive slot | `day` (`today`/`tomorrow`), `resolution_minutes` (15/60) |
| `should_i_run_now` | Run now vs. wait for the cheapest block, with the saving in c/kWh and € | `duration_hours`, `energy_kwh`, `appliance` |

Every tool returns a one-line `summary` plus structured fields, e.g.
`get_current_price` during an expensive evening hour:

```json
{
  "summary": "Electricity now costs 33.93 c/kWh all-in (spot 28.11 c/kWh incl. VAT), rank 24 of 24 slots today — expensive.",
  "assessment": "expensive",
  "rank_today": 24,
  "slots_today": 24,
  "breakdown_c_per_kwh": {
    "spot_with_tax": 28.112,
    "margin": 0.4,
    "transfer": 2.5,
    "transfer_period": "day",
    "electricity_tax": 2.917875,
    "all_in": 33.9299
  }
}
```

*(Illustrative output with the default settings below.)*

## Configuration

All prices are **c/kWh including VAT**, exactly as printed on a Finnish
electricity bill — copy them straight from your bill, no conversion.
The all-in price is:

```
all-in = spot (incl. VAT) + margin + transfer (day or night) + electricity tax
```

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `SPOT_HINTA_MARGIN_C` | `0.40` | Your spot contract's margin (example value — set your own) |
| `SPOT_HINTA_TRANSFER_DAY_C` | `2.50` | Grid transfer, day rate (example — set your operator's) |
| `SPOT_HINTA_TRANSFER_NIGHT_C` | `1.50` | Grid transfer, night rate (example) |
| `SPOT_HINTA_TAX_C` | `2.917875` | Electricity tax class I incl. security-of-supply fee and 25.5 % VAT (since 1 Apr 2026) |
| `SPOT_HINTA_NIGHT_START_HOUR` | `22` | Night transfer starts (local hour) |
| `SPOT_HINTA_NIGHT_END_HOUR` | `7` | Night transfer ends (local hour) |
| `SPOT_HINTA_REGION` | `FI` | Bidding zone: `FI`, `SE1`–`SE4`, `NO1`–`NO5`, `DK1`–`DK2`, `EE`, `LV`, `LT` |
| `SPOT_HINTA_RESOLUTION_MINUTES` | `15` | Slot length to fetch: `15` or `60` |
| `SPOT_HINTA_TIMEZONE` | `Europe/Helsinki` | IANA timezone for day/night and "today" |
| `SPOT_HINTA_VAT_RATE` | `0.255` | Only used if the API omits the with-tax price |
| `SPOT_HINTA_CACHE_SECONDS` | `300` | In-memory cache; please keep ≥ 60 (API rate limit) |
| `SPOT_HINTA_TIMEOUT_SECONDS` | `10` | HTTP timeout |
| `SPOT_HINTA_API_BASE` | `https://api.spot-hinta.fi` | API base URL override |

> ⚠️ The margin and transfer defaults are **illustrative examples**, not
> your contract. Set the three `*_C` values from your own bill for
> all-in prices you can trust. If your transfer tariff has no day/night
> split, set both rates to the same value.

## Why zero dependencies?

This server needs four JSON-RPC methods over stdio (`initialize`, `ping`,
`tools/list`, `tools/call`). That surface is small and stable across MCP
revisions 2024-11-05 → 2025-11-25, so it is implemented directly on the
standard library instead of pulling in the official SDK and its
dependency tree. The result:

- install is one step with nothing to resolve, pin or audit;
- it runs anywhere Python 3.10+ runs, including a bare checkout;
- there is no SDK version skew to break your assistant's config.

The trade-off is deliberate: no HTTP transport, resources or prompts —
just tools over stdio, which is all a local price lookup needs.

## Development

```sh
python3 -m unittest discover -s tests -v   # no network needed
mcp-spot-hinta --tools                     # print the tool definitions
```

Tests cover the JSON-RPC handshake and framing, tool schemas, all-in
maths (including the 22:00/07:00 transfer boundaries), cheapest-slot and
cheapest-block selection, 15-minute → hourly aggregation, defensive
parsing of the API payload, and caching — all against fixtures with a
mocked fetch.

## Notes & limitations

- Tomorrow's prices are published around **14:00 Europe/Helsinki**;
  before that, tools search today only and say so.
- Prices are day-ahead market prices; your bill also has fixed monthly
  fees, which are not per-kWh and therefore not included.
- Not affiliated with spot-hinta.fi or Nord Pool. Be kind to the free
  API: the built-in cache exists for a reason.

## License

[MIT](LICENSE) © 2026 [Sajjad Taghilou](https://sajjadtaghilou.com) —
senior software engineer in Espoo, Finland. More at
[sajjadtaghilou.com](https://sajjadtaghilou.com).
