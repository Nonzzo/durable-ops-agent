"""Sends an alert and waits for the outcome."""

import argparse
import asyncio

from durable.client import connect, start_incident
from durable.models import Alert


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--service", default="shop-1")
    args = parser.parse_args()
    handle = await start_incident(await connect(), Alert(service=args.service))
    print(f"watch: http://127.0.0.1:8233/namespaces/default/workflows/{handle.id}/{handle.first_execution_run_id or ''}")
    outcome = await handle.result()
    print(f"{outcome.status}: {outcome.detail}")


if __name__ == "__main__":
    asyncio.run(main())
