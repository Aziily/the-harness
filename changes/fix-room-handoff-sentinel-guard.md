---
agent: patch
---

- Extend Gate 4 negative safety sentinels, recursive AST structural guards, and solidification prompts to block dispatch leaves from suppressing private-workspace `room.handoff` deliveries (including field-constrained, wildcard, and double-negated forms) or owner-scheduled `calendar.due` alerts across places and kinds (while keeping Plane-2 `context_assembly` `inject` leaves, explicit `by="agent"` calendar leaves, and pre-existing disabled leaves intact).
