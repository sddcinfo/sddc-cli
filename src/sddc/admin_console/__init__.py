"""GB10 admin console: an always-on host web service (sddc gb10 admin).

A gated web layer over the CLIs that already control the appliance (autosre,
sddc k3s/imagegen/gb10, meeting-scribe, sddc ppt). Runs as a host
``systemctl --user`` FastAPI service so it survives k3s being down.
"""

from __future__ import annotations
