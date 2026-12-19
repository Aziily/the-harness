---
agent: patch
---

Prevent `world.peer_observed` telemetry on private folder places from setting `others=True` and downgrading subsequent private project wakes to `authority="other"` (`exec=none`), and stop leaking unconnected foreign folder peer observations into `MAIN`.
