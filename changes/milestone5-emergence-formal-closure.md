---
core: patch
agent: minor
---
Replace hardcoded settlement delays, static idle thresholds, 1-second loop polling, and version-whitelisted tree upgrades with event-driven settlement (`1/lambda*` dynamic horizon), a six-source zero-polling wake loop, and contract-driven behavioral-equivalence Behavior Tree migration.
