import re
from pathlib import Path

RELAY = Path(__file__).resolve().parents[2] / "infra" / "relay"


def test_exactly_one_route_skips_the_authorizer_and_it_is_health() -> None:
    texts = [path.read_text("utf-8") for path in sorted(RELAY.glob("*.tf"))]
    assert sum(len(re.findall(r'authorization_type\s*=\s*"NONE"', t)) for t in texts) == 1
    blocks = [
        block
        for t in texts
        for block in t.split("\nresource ")
        if block.startswith('"aws_apigatewayv2_route"')
    ]
    open_routes = [b for b in blocks if re.search(r'authorization_type\s*=\s*"NONE"', b)]
    assert len(open_routes) == 1
    assert re.search(r'route_key\s*=\s*"GET /health"', open_routes[0])
    assert 'authorization_type   = "JWT"' in "".join(blocks)
