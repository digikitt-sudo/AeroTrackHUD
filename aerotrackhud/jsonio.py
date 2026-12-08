"""Atomic JSON artifacts — one tiny helper shared by every writer in the package.

The API server POLLS these files (manifest/sources/gps_track/highlights/config/field/job) while the
analysis worker rewrites them during a re-run. Plain open(path, "w") truncates first, so a poll that
lands mid-write reads a half-written file and crashes with JSONDecodeError (observed: GET /api/runs
500'd exactly this way). Writing to a temp file in the SAME directory + os.replace (atomic rename)
means every reader sees either the complete old or the complete new document — never a torn one.
"""

import json
import os
import tempfile


def write_json(path: str, doc) -> str:
    """Serialize `doc` to `path` atomically; returns path for call-site convenience."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".json-tmp-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path
