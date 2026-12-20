---
core: patch
external-agents: patch
app: patch
---
### Consolidate `ExternalAgent` and `preview.py` onto `harness.sdk.ProcessTree` (#829 Phase 2)

- Attach `harness.sdk.ProcessTree` to `ExternalAgent` (`packages/external-agents/harness_external_agents/agents.py`) with POSIX `start_new_session=True`, `_run()`/`close()` cancellation race protection, and post-exit orphan process-tree cleanup so Windows `.cmd` wrappers cannot leave `node.exe` or other descendants alive.
- Remove the duplicated `_WinJobObject` ctypes wrapper and `_terminate_process_tree` implementation from `packages/app/harness_app/preview.py`, reusing `harness.sdk.ProcessTree` in `ManagedPreviewService`.
- Reap exited POSIX leader processes during `ProcessTree.terminate(force=False)` polling in `src/harness/core/procs.py` so graceful process-group termination returns promptly without waiting out the full grace window on zombies.
