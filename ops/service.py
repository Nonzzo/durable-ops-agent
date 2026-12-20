"""Asks the demo service whether checkout works, as a customer would."""

import time
import urllib.error
import urllib.request

COPIES = range(1, 19)  # independent copies of the service, so experiments can run side by side


def failures(copy: int, requests: int = 10) -> int:
    url = f"http://127.0.0.1:{18080 + copy}/checkout"
    failed = 0
    for _ in range(requests):
        try:
            urllib.request.urlopen(url, timeout=2).close()
        except (urllib.error.URLError, OSError):
            failed += 1
    return failed


def sustained_failures(copy: int, steady: float = 3) -> int:
    """Failures in the first bad sample, or 0 once `steady` seconds have passed without one."""
    deadline = time.monotonic() + steady
    while True:
        failed = failures(copy)
        if failed or time.monotonic() >= deadline:
            return failed
        time.sleep(0.2)


def settles_to(copy: int, healthy: bool, steady: float = 3, timeout: float = 20) -> bool:
    """True once every request has agreed for `steady` seconds.

    One good sample is not enough: pods from the previous release still answer just after a rollout.
    """
    start = since = time.monotonic()
    while time.monotonic() - start < timeout:
        if failures(copy) != (0 if healthy else 10):
            since = time.monotonic()
        elif time.monotonic() - since >= steady:
            return True
        time.sleep(0.2)
    return False
