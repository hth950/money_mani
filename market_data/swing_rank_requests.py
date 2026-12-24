"""Pacing and per-venue error recovery for KIS turnover checks."""
import time

import requests

from market_data.swing_prices import KIS_COOLDOWN_SECONDS, transport_failure


def paced(request, *args):
    """Credit time already spent on the request toward bulk quote spacing."""
    started = time.monotonic()
    result = request(*args)
    time.sleep(max(0., 1.05 - (time.monotonic() - started)))
    return result


class BoardRequests:
    """Allow a single transport retry across the board, including its final comparison."""

    def __init__(self):
        self.recovered = None

    def __call__(self, read, *args, stage="rank"):
        try:
            return read(*args)
        except requests.RequestException as exc:
            reason = transport_failure(exc)
            if self.recovered is not None or reason not in ("provider_connection_failed", "provider_5xx"):
                raise
        # Wait for the shared quotation client's cooldown, then repeat only
        # the interrupted read. Never mask a second failure or a mismatch.
        time.sleep(KIS_COOLDOWN_SECONDS + 1)
        result = read(*args)
        self.recovered = {"reason": reason, "stage": stage}
        return result
