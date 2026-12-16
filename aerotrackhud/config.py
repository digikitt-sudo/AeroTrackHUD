"""Per-run config.json handling — the single source of truth both CLI and web read.

The whole product is: align the pilot's GPS track log to the footage clock, float the HUD live over
the full footage in the browser, and (once the alignment is confirmed) burn it into takeoff/landing/
cruise highlights. What a run needs from the PILOT is only the camera-clock offset (None = auto-align
it yourself; persisting one unlocks burning) plus the trail windows + zoom and — on runs with raw masters —
the perspective PiP look direction, zoom, canvas aspect and cross-source time sync: nothing else. Field
elevation is NOT configured anymore: the same cached OurAirports lookup that supplies runway geometry
(field.json) carries the airport elevation, so AGL grounds itself with zero pilot input.
"""

import dataclasses
import json
import os

from .jsonio import write_json


@dataclasses.dataclass
class RunConfig:
    """Per-run configuration, persisted as <run_dir>/config.json."""

    gps_offset_s: float | None = (
        None  # camera clock error vs true (GPS) time, seconds; POSITIVE when the camera's clock ran FAST.
        # None = not set by the pilot -> the pipeline AUTO-ALIGNS (cross-correlating footage motion energy
        # against ground speed over a wide lag search) and discloses its estimate + confidence. The web app
        # re-aligns LIVE from raw_t + any new estimate; Apply persists the final value here and re-analyzes.
    )
    tail_s: float = 180.0  # seconds of flown track the HUD keeps BEHIND the marker (pilot-adjustable, live)
    head_s: float = 60.0   # seconds of future path the HUD shows AHEAD of the marker (pilot-adjustable, live)
    zoom: float = 1.0      # panel view scale multiplier on BOTH px/m scales (cross-track + altitude);
                           # 1.0 = design default; pilot-adjustable, live in the browser like the rest
    pip_yaw_deg: float = 0.0    # perspective PiP look direction, degrees RIGHT of the nose (body-fixed —
                                # only meaningful when the run carries raw .insv masters; 0/0 = straight ahead)
    pip_pitch_deg: float = 0.0  # ...and degrees UP of the horizon along the body axis
    pip_zoom: float = 1.0       # perspective PiP zoom multiplier on BOTH axes (1.0 = design FOV as built)
    pip_aspect: float = 1.0     # perspective canvas aspect ratio w/h — the pilot picks 1 / 4:3 / 16:9 and the
                                # view widens at the SAME focal, exactly like swapping a lens housing
    pip_sync_s: float = 0.0     # fine time adjust between the two video sources (seconds): overlap content
                                # must land at the same instant on both decoded tracks — the pilot nudges this
                                # until shared features move in step across the seam
    pip_mount_roll_deg: float = 0.0  # lens B storage-frame roll about its own axis (degrees) — footage CANNOT
                                # measure it (the lenses share only a ~0.2° band; see virtcam's docstring), so
                                # it is pilot-set: rotates the stored aft basis right/down via mount_basis()
    pip_mount_mirrored: bool = False  # lens B stored left-right flipped? negates its right vector (the other
                                # unmeasurable degree of freedom — chirality); both knobs apply identically in
                                # the burn (overlay) and the browser shader, so live preview == burned clips


def save_run_config(run_dir: str, cfg: RunConfig) -> str:
    return write_json(os.path.join(run_dir, "config.json"), dataclasses.asdict(cfg))


def load_run_config(run_dir: str) -> RunConfig:
    """Load <run_dir>/config.json; fall back to defaults when absent. Unknown keys (older configs)
    are ignored on purpose — a run recorded under an earlier schema still loads."""
    path = os.path.join(run_dir, "config.json")
    if not os.path.exists(path):
        return RunConfig()
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    fields = {f.name for f in dataclasses.fields(RunConfig)}
    return RunConfig(**{k: v for k, v in data.items() if k in fields})
