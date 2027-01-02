"""Explicit, synthetic-only entry points. No user-selected paths or URLs."""

import argparse
import asyncio
import os
import signal
import time
from pathlib import Path
from uuid import uuid4

import httpx
import uvicorn

from .api import create_app
from .profile import open_profile
from .schema import Decision, Envelope
from .tracker import Tracker, tracker_app
from .worker import n8n, run_worker

DOCKER = os.environ.get("FOREWIT_DEMO_DOCKER") == "1"
STATE = Path("/state") if DOCKER else Path("out/demo")
RECEIVER = Path("/receiver") if DOCKER else Path("out/receiver")
HOST = "0.0.0.0" if DOCKER else "127.0.0.1"


def smoke() -> None:
    """Only for a new, disposable Compose stack. Send one explicitly synthetic change."""
    if not DOCKER:
        raise SystemExit("Use smoke inside the disposable Compose stack.")
    with httpx.Client(base_url="http://api:8000", trust_env=False) as client:
        assert client.get("/health").json() == {"status": "synthetic"}
        assert "Apply and share" in client.get("/").raise_for_status().text
        page = client.get("/snapshot").raise_for_status().json()
        assert not page["read_only"] and not page["history"]
        changes = page["offers"]
        assert len(changes) == 2
        preview = next(item for item in changes if item["patch"]["task"] == "budget")
        assert preview["local_targets"]["after"] == "2027-01-08"
        body = {"preview": preview, "command_id": str(uuid4()), "share": True}
        assert client.post("/apply", json=body).raise_for_status().json()["state"] == "queued"
        client.post("/apply", json=body).raise_for_status()
        assert client.post("/apply", json=dict(body, command_id=str(uuid4()))).status_code == 409
        for _ in range(60):
            delivered = Decision.model_validate(
                client.get("/deliveries").raise_for_status().json()[0]
            )
            if delivered.state == "delivered":
                assert delivered.event_id
                repeat = Envelope(
                    event_id=delivered.event_id,
                    destination="synthetic-tracker",
                    patch=delivered.preview.patch,
                    applied_revision=delivered.revision,
                )
                assert asyncio.run(n8n(repeat)).result == "duplicate"
                assert client.get("http://tracker:8001/count").json() == 1
                print("Two webhook deliveries, one approved budget change on the tracker.")
                return
            time.sleep(1)
        raise SystemExit("No receipt within the smoke test timeout.")


async def run(role: str) -> None:
    if role == "tracker":
        app = tracker_app(Tracker(RECEIVER))
        await uvicorn.Server(uvicorn.Config(app, host=HOST, port=8001, access_log=False)).serve()
        return
    async with open_profile(
        STATE,
        create=role == "seed",
        restore=role == "restore",
        authority=Path("/authority") if DOCKER else None,
    ) as profile:
        if role == "worker":
            stop = asyncio.Event()
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
            await run_worker(profile, stop)
        elif role == "api":
            config = uvicorn.Config(create_app(profile), host=HOST, port=8000, access_log=False)
            await uvicorn.Server(config).serve()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=["api", "seed", "worker", "tracker", "restore", "smoke"])
    role = parser.parse_args().role
    if role == "smoke":
        smoke()
    else:
        asyncio.run(run(role))


if __name__ == "__main__":
    main()
