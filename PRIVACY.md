# Privacy

Sophist Collab is software you run on your own PC. There's no Sophist
account, server, analytics or telemetry. **The developers never receive
anything**: no audio, no transcripts, no usage data.

This page says what the app keeps on your PC, what can leave it, and how
to delete it. For what you owe the people on your calls, read
[docs/recording-and-consent.md](docs/recording-and-consent.md).

## Stays on your PC

| What | Where | How long |
|---|---|---|
| Call audio | Memory only, while it's transcribed | Seconds. Not written to disk unless you turn on `recording.audio`. |
| Audio clips (off by default) | `sessions/<timestamp>/audio/` | Only with `recording.audio: true`, for testing speech recognition. Same 30-day deletion as transcripts. |
| Voice embeddings (who's speaking) | Memory only | Until you stop listening. Never written to disk or sent anywhere. |
| Transcripts, notes, lookups, feedback votes | `sessions/<timestamp>/` | 30 days by default (`recording.retention_days`), then deleted automatically |
| LLM call log (dev console) | Memory only | Last 200 calls, until you quit |
| Bench reports (`sophist bench`) | `bench/` | Until you delete them. They can quote session transcripts. |

Transcripts include the names Discord shows for people when the Discord
integration is on. `sessions/` and `bench/` are gitignored so they don't
end up in a commit.

**Delete everything now:** stop Sophist, then run

```
uv run sophist forget
```

To stop saving sessions entirely, set `recording.enabled: false`.

## Can leave your PC

Nothing below happens unless you turn it on or it's on by default as
noted.

- **Cloud models (off by default).** If you turn on *Send transcript
  text to cloud models* and set an API key, recent transcript text goes
  to the provider you picked (OpenRouter or OpenAI). Never audio.
  Speakers are labelled `You`, `Speaker A`, `Speaker B`, never by
  Discord name or a name you typed, though names *said out loud* are
  part of the text.
  - *OpenRouter:* every request sends `data_collection: deny`, so it's
    only routed to hosts whose policy is not to store or train on
    prompts. OpenRouter doesn't store prompts itself unless you opt into
    logging in your OpenRouter account.
  - *OpenAI:* API data isn't used for training by default; OpenAI keeps
    it up to 30 days for abuse monitoring unless your organisation has
    zero data retention.
  - These are the providers' policies, not something Sophist can
    enforce. Read theirs.
- **Lookups (Wikipedia on by default).** When the brain looks something
  up, a short search query goes to Wikipedia, and with the web source on,
  to Brave Search (if you set a key) or DuckDuckGo, whose top result
  pages are then fetched. Queries are built from the conversation, so they can
  contain words people said. Set `collab.sources: ["notes"]` to keep
  lookups offline.
- **Discord bot (off by default).** The bot receives voice audio from
  Discord's servers so it can transcribe it here. It posts a public
  notice when it joins and, if you turn it on, can post notes to a text
  channel. Discord's own privacy policy covers what Discord keeps.
- **LAN access (off by default).** The web UI listens on `127.0.0.1`. If
  you change `server.host` to `0.0.0.0`, anyone on your network who can
  reach the port can read the live transcript. Set `server.auth_token`.

## Your Discord bot's privacy policy

If you run the Discord bot, it's your own Discord application, and
Discord's developer terms require you to publish a privacy policy for
it. Start from [docs/discord-bot-privacy.md](docs/discord-bot-privacy.md).

## No warranty

Sophist Collab is provided under the [MIT License](LICENSE), "as is",
without warranty of any kind. AI-generated summaries, lookups and
suggestions can be wrong.
