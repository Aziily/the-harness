---
agent: patch
---

- Fix three overnight autonomous runtime spin/stall bugs:
  - Avoid calling `.complete()` on ACP `AgentChoice` handles in `_invoke_blank_model` (preferring configured `review_model`, never closing borrowed `MAIN` model handles, and catching exceptions safely), always advance `last_blank_episode_id` in `maintain_from_settled_episodes`, and apply deterministic objective wake-verdict feedback (`valuable`/`wasted`) to dynamics weights when no blank API model is configured.
  - Clear `Learning.state["unconsolidated_turns"]` via `Learning.mark_turns_consolidated()` after clean `builtin.update_memory` completions so `memory_consolidation` does not re-trigger every 300s.
  - Initialize per-agent `WorldEngine` baseline watermarks on startup agent sync, advance peer watermarks for native-ASP room/agent updates in `_on_world_rule_event`, and advance actor watermarks on `record_folder_files` / `record_quality_check` in `_ingest_world_event`.
