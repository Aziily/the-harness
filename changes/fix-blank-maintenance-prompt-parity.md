---
agent: patch
---

- Unify blank-model maintenance, counterexample split, and settlement prompts onto neutral stateless JSON-transformation framing with a shared minimal system prompt (`BLANK_MODEL_SYSTEM_PROMPT`), and stop prepending redundant `[tree_outline]` JSON walls or truncating self-contained `[maintenance_task]` prompts at 3,600 characters so coding-agent ACP backends (such as Claude Code) do not misclassify maintenance passes as prompt injection.
