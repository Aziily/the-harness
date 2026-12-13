# Folder Triage Skill

Keep a count of documents, data files, images, and other paths reported by a watched
folder. The skill classifies by extension using the paths in the change event.
The counts describe that batch of changes, including reported removals, and appear
in the skill outcome. The skill needs no access to file contents.

From the repository root, install the skill and promote it after its self-test:

```sh
the-harness skills add examples/folder-triage-skill
the-harness agent adopt --test
```

In the identity's Behavior Tree, add this leaf before `unhandled_world` and replace
`inbox` with your watched folder's place ID:

```json
{
  "name": "triage_inbox_changes",
  "about": "Count changed paths by file type",
  "when": {"event": "folder.changed", "place": "inbox"},
  "do": {"skill": "folder_triage"}
}
```

The repository's offline test runs the installation, self-test, and dispatch:

```sh
PYTHONPATH=src:packages/agent:tests python -m unittest test_starter_examples
```
