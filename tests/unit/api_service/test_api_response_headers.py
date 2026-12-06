"""Response middleware adds only headers something reads.

MoonLadderStudios/MoonMind#5500: every response used to carry
``X-Debug-Stream``/``X-Debug-ContentType`` and a random ``X-Request-ID`` that
nothing logged or read. Routers still read an inbound ``X-Request-ID`` as an
idempotency key; their own tests cover that.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from api_service.main import app


def test_responses_carry_no_debug_or_generated_request_id_headers():
    # No lifespan: these paths need no startup state.
    client = TestClient(app)
    responses = [
        client.get("/", follow_redirects=False),
        client.get("/openapi.json"),
        client.get("/no-such-route"),
    ]

    assert [response.status_code for response in responses] == [307, 200, 404]
    for response in responses:
        names = {name.lower() for name in response.headers}
        assert not {name for name in names if name.startswith("x-debug-")}
        assert "x-request-id" not in names
