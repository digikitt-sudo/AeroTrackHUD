"""Machine-local service settings — ONE JSON file at the repo root, gitignored.

The library picker browses media_dir (your footage folders); host/port are what serve.py binds.
Copy aerotrackhud.example.json to aerotrackhud.json and edit for your machine. This project has
no secrets by design (LAN trust model, no auth) — if one ever does, it belongs here too, never in
tracked code. Absent file = defaults: no library root (upload-only), 0.0.0.0 on port 8000.
"""

import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "aerotrackhud.json")

DEFAULTS = {
    "media_dir": None,   # footage library root the picker groups by folder; None = upload-only mode
    "host": "0.0.0.0",   # bind address for serve.py (LAN-reachable by default)
    "port": 8000,        # bind port
}


def load_settings() -> dict:
    """DEFAULTS overlaid with aerotrackhud.json when present; unknown keys ignored on purpose."""
    s = dict(DEFAULTS)
    if os.path.exists(PATH):
        with open(PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        for k in DEFAULTS:
            if k in data:
                s[k] = data[k]
    return s
