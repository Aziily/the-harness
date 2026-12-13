# Matrix

Connect a Matrix account to Ghost Bot for plain-text messages in explicitly selected,
joined, unencrypted rooms. Use a dedicated account and join the rooms before connecting it.

```sh
the-harness install ./packages/matrix --link --yes
```

In the channel settings, select **Matrix** and enter the HTTPS homeserver URL, the account's
Matrix user ID, its access token, and the comma-separated room IDs (starting with `!`).
Only the owning Harness identity may enter the channel space. Messages from the Matrix account
itself are ignored. All new plain-text messages in selected rooms can wake the agent.

For a standalone space, provide `MATRIX_HOMESERVER`, `MATRIX_USER_ID`, and
`MATRIX_ACCESS_TOKEN` in the environment:

```sh
python -m harness.space.serve matrix --rooms '!room:example.org' --owner 'ed25519:YOUR_IDENTITY' --data ./matrix-state
```

The local record stores the sync cursor and recent messages. The first sync establishes a
baseline without replaying old messages. The space skips encrypted rooms and attachments.
If the server truncates a sync timeline, the channel processes the events it received and
does not fetch older history. It uses the Matrix [Client-Server API](https://spec.matrix.org/latest/client-server-api/).

```sh
python -m unittest discover -s packages/matrix/tests -v
```
