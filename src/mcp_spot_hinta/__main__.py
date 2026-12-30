"""Allow ``python3 -m mcp_spot_hinta``."""

from .server import main

if __name__ == "__main__":
    raise SystemExit(main())
