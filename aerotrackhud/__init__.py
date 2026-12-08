"""AeroTrackHUD — burn the pilot's GPS track log into their footage as a 3D HUD.

Pipeline: probe sources -> align the ForeFlight track log to the camera clock (auto first, then the
pilot fine-tunes live in the browser) -> render the identical HUD burned-in master + interactive web
mirror -> cut deterministic takeoff/landing/cruise highlights from the master.
"""

__version__ = "1.0.0"
