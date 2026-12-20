---
core: patch
---
Sanitize surrounding and unpaired double quotes when reading or merging Windows `PATH` entries in `harness.core.user_env`, preventing quoted registry entries containing semicolons (such as `"%JAVA_HOME%\bin;%JAVA_HOME%\jre\bin;"`) from turning into unclosed quotes that break `exec.LookPath` in child processes.
