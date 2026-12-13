---
name: folder_triage
description: Count document, data, image, and other paths in a watched-folder change event.
---

Use this skill with a `folder.changed` Behavior Tree trigger scoped to a watched folder.
It groups the paths in `event.data.files` by extension and returns counts in the skill
outcome. It works on the event alone and needs no filesystem access.
