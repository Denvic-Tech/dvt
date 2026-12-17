import re
from pathlib import Path


def test_mcp_route_proxies_to_gateway_without_ai_mcp_placeholders() -> None:
    caddyfile = (
        Path(__file__).resolve().parents[4] / "services" / "proxy" / "Caddyfile"
    ).read_text(encoding="utf-8")

    assert not re.search(r"\{\$[A-Z_]*AI_MCP[A-Z_]*(:[^}]*)?\}", caddyfile)
    mcp_block = re.search(
        r"@mcp path /mcp /mcp/\*\s*handle @mcp \{(.*?)\n    \}", caddyfile, re.S
    )
    assert mcp_block is not None
    assert "reverse_proxy {$GATEWAY_HOST}:{$GATEWAY_PORT}" in mcp_block.group(1)
