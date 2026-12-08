#!/usr/bin/env python3
"""AeroTrackHUD web service entrypoint.

Usage:
    python serve.py            # binds host + port from aerotrackhud.json (see aerotrackhud.example.json)

Serves the React SPA + JSON API + Range-streamable media from one port, plain HTTP.
"""

import uvicorn

from aerotrackhud.settings import load_settings

if __name__ == "__main__":
    s = load_settings()
    print(f"AeroTrackHUD web service on http://{s['host']}:{s['port']}")
    uvicorn.run("aerotrackhud.server:app", host=s["host"], port=int(s["port"]), log_level="info")
