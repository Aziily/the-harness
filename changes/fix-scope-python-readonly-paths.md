---
agent: patch
---

Allow AST-verified read-only and import-only foreign folder references (such as `sys.path.insert`/`append`, read-only `open`/`Path.read_text`/`exists`/`os.listdir`, and import-only `PYTHONPATH`) inside `python -c` commands that perform local workspace or temp writes, while keeping strict fail-closed Axiom 2 cross-place write refusal and fixing escaped-backslash path normalization in the foreign-folder scan.
