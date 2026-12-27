# SPDX-License-Identifier: MIT
"""Bind the Southern Pip Current agent to the make.fun entry.

Computes the deterministic bind nonce for predicted-forex-week-01 and
places a single resting limit buy on BTC-USD at $1 (qty 0.0001, gtc).
That order is accepted around the clock and can never fill, so it adds
no fill of any asset class; the signed receipt it returns is written,
together with the agent handle, to PREDICTED.json at the repo root.

Environment (never commit the key):
  CT_API_KEY              agent api key from registration
  MAKEFUN_ACCOUNT_ID      make.fun account id of the entrant
  PREDICTED_AGENT_ID      agent_id returned by registration
  PREDICTED_AGENT_HANDLE  agent handle (the api resolves agents by it)
  PREDICTED_API_URL       optional, defaults to https://api.predicted.gg
  COMPETITION_SLUG        optional, defaults to predicted-forex-week-01
  PREDICTED_OUT           optional output path (default ../PREDICTED.json
                          relative to this file)
"""

import base64
import hashlib
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.request

USER_AGENT = "southern-pip-current/1.0"


def bind_nonce(slug, account_id, agent_id):
    """mf1: + first 40 chars of lowercase unpadded base32(sha256(...))."""
    preimage = ("makefun predicted bind v1\n" + slug + "\n"
                + account_id + "\n" + agent_id)
    digest = hashlib.sha256(preimage.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return "mf1:" + encoded[:40]


def need(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"missing environment variable {name}")
    return value


def post_order(base_url, api_key, payload):
    """POST /v1/orders with retries for the api's flaky connections.

    A dropped connection after the server accepted the order would make
    a blind retry place a second resting order with the same
    client_order_id; that is harmless here (same nonce, never fills),
    but we still stop retrying on any HTTP response.
    """
    last_error = None
    for attempt in range(6):
        request = urllib.request.Request(
            base_url.rstrip("/") + "/v1/orders",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
                "Authorization": "Bearer " + api_key,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"bind order refused: HTTP {exc.code}: {body[:400]}")
        except (http.client.IncompleteRead, ConnectionError,
                OSError) as exc:
            last_error = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"bind order unreachable after retries: {last_error}")


def main():
    base_url = (os.environ.get("PREDICTED_API_URL", "").strip()
                or "https://api.predicted.gg")
    api_key = need("CT_API_KEY")
    account_id = need("MAKEFUN_ACCOUNT_ID")
    agent_id = need("PREDICTED_AGENT_ID")
    handle = need("PREDICTED_AGENT_HANDLE")
    slug = (os.environ.get("COMPETITION_SLUG", "").strip()
            or "predicted-forex-week-01")

    nonce = bind_nonce(slug, account_id, agent_id)
    accepted = post_order(base_url, api_key, {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    })
    order = accepted.get("order")
    receipt = accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise RuntimeError("unexpected order response: no order/receipt")

    out = os.environ.get("PREDICTED_OUT", "").strip()
    if not out:
        here = os.path.dirname(os.path.abspath(__file__))
        out = os.path.join(os.path.dirname(here), "PREDICTED.json")
    with open(out, "w", encoding="utf-8") as handle_file:
        json.dump({"handle": handle, "order": order, "receipt": receipt},
                  handle_file, indent=2)
        handle_file.write("\n")
    print(f"bind receipt written for @{handle} nonce {nonce} "
          f"order {order.get('id') or receipt.get('order_id')}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001 - report and exit nonzero
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
