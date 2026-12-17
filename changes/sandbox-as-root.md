---
core: patch
---
Programs start in the Linux sandbox when The Harness runs as root; before, the kernel stopped with `mount: not found`. With `HOME=/`, as in some containers, the sandbox now hides the directories it should; before, it hid none of them.
