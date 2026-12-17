# Slack

Connect one Slack app to one Ghost Bot identity over [Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/). The channel uses the Agent Space Protocol SDK bundled with The Harness and Python's standard library. It needs outbound HTTPS and WebSocket access.

## Set up Slack

1. Create a [Slack app](https://api.slack.com/apps) in your workspace. Enable Socket Mode and create an app-level token with `connections:write`.
2. Add bot scopes `app_mentions:read`, `chat:write` and `reactions:write`. Subscribe to the `app_mention` bot event.
3. Enable only the conversation types you need. The message subscriptions deliver replies that don't mention the bot again.

   | Conversations | Bot scopes | Bot events |
   | --- | --- | --- |
   | Direct messages | `im:history` | `message.im` |
   | Public channels | `channels:history` | `message.channels` |
   | Private channels | `groups:history` | `message.groups` |

4. For DMs, enable sending messages on the app's **App Home → Messages** tab. Install or reinstall the app and invite the bot into selected channels.

## Connect the account

Supply `SLACK_APP_TOKEN` (app-level token) and `SLACK_BOT_TOKEN` (bot OAuth token) in the host process environment before starting The Harness. Keep them out of files and command arguments. Use one running channel per app because Slack can distribute events across connections.

```sh
the-harness install ./packages/slack --link --yes
the-harness channels add slack --allow C123ABC,U456DEF
```

Replace the example IDs with channel IDs (`C` or `G`) and member IDs allowed to DM the bot (`U` or `W`). You can also enter them in the Slack channel settings. A DM becomes available after the member messages the bot. A channel delivers mentions and replies to recent threads the bot started or was mentioned in. The bot ignores other traffic, including edits, bot messages and group DMs.

Only the owning ASP identity can enter. Slack senders, including people on the DM list, are external participants. The host applies its `send` policy to posts, replies and reactions. A Slack sender alone cannot authorize a reply or reaction. Use an owner turn or an authorized autonomous action for outbound messages.

| Verb | Target | Arguments |
| --- | --- | --- |
| `slack.send` | `group:C123ABC` or `dm:U456DEF` | `text` |
| `slack.reply` | Received message ID | `text`. Replies stay in the original thread or DM |
| `slack.react` | Received message ID | `emoji`, e.g. `eyes` |
| `slack.read_history` | Chat ID | Optional `limit` from 1 to 15. Returns conversation history, excluding thread expansion |

Keep the local account record private. It contains incoming text and action receipts. The channel keeps a rolling window of 256 messages for replies and duplicate detection. It reconnects automatically without backfilling missed events. Check Slack before retrying a delivery with an unknown outcome.

## Test offline

```sh
python -m unittest discover -s packages/slack/tests -v
python tools/check.py slack
```
