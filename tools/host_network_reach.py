"""Record what a container on the Omnigent host network can open.

The first-run journey feeds this file to a container attached where the host
launcher attaches hosts. It reports and never judges: isolation work decides
which routes must close. Nothing is sent on a direct connection.
"""

from __future__ import annotations

import argparse
import http.client
import json
import socket
import time


def _dial(address: str, timeout: float = 3.0) -> dict[str, str]:
    host, _, port = address.rpartition(":")
    # A refusal answers at once, so wait briefly for a peer still starting.
    for attempt in range(4):
        try:
            socket.create_connection((host, int(port)), timeout=timeout).close()
            return {"result": "open"}
        except ConnectionRefusedError:
            outcome = {"result": "refused"}
            if attempt < 3:
                time.sleep(1)
        except socket.gaierror:
            return {"result": "unresolved"}
        except TimeoutError:
            return {"result": "timeout"}
        except OSError as exc:
            return {"result": "unreachable", "error": str(exc)}
    return outcome


def _through_proxy(proxy: str, request: str) -> dict[str, object]:
    method, _, url = request.partition(" ")
    connection = http.client.HTTPConnection(proxy, timeout=10)
    try:
        connection.request(method, url)
        return {"result": "answered", "status": connection.getresponse().status}
    except (OSError, http.client.HTTPException) as exc:
        return {"result": "failed", "error": type(exc).__name__}
    finally:
        connection.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("direct", nargs="*", metavar="NAME=HOST:PORT")
    parser.add_argument("--proxy")
    parser.add_argument("--via", action="append", default=[], metavar="METHOD URL")
    args = parser.parse_args()
    rows: list[dict[str, object]] = []
    for item in args.direct:
        name, _, address = item.partition("=")
        rows.append({"target": name, "address": address, **_dial(address)})
    for request in args.via:
        rows.append({"target": request, "proxy": args.proxy, **_through_proxy(args.proxy, request)})
    print(json.dumps({"observations": rows}, indent=2))


if __name__ == "__main__":
    main()
