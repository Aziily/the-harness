---
agent: patch
---

- Fix blank-model maintenance predicate matching and solidification for real LLM outputs: expose `trigger_data` in settled episode summaries, support subset matching when a list event field (such as `tags`) is matched against a list predicate in `_match_value`, generate descriptive non-colliding fallback `node_name`s when omitted, and clarify `trigger_data`/`contains` matching and required `node_name` in the blank maintenance prompt.
