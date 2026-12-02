import json


def generate_boot_payload(page: str) -> str:
    """JSON for the dashboard boot element; the client routes from the URL."""
    return json.dumps({"page": page, "apiBase": "/api"}, separators=(",", ":"))
