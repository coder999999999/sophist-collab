# Privacy policy template for your Sophist Collab Discord bot

Discord's Developer Terms require every bot to "provide and adhere to a
privacy policy" that says what data it collects and how people can ask
for it to be deleted. With Sophist Collab you register your **own** bot
application, so the policy is yours to publish.

How to use this:

1. Copy the policy below and fill in the `[brackets]`.
2. Publish it somewhere with a stable URL (a GitHub gist or a page on
   your site works).
3. Paste that URL into the Developer Portal: your application →
   **General Information** → **Privacy Policy URL**.
4. Keep it true. If you change `recording.retention_days`, turn on
   result posting, or use a cloud model, update the policy.

This template is a starting point, not legal advice.

---

## [Bot name] privacy policy

*Last updated: [date]*

[Bot name] is a private instance of Sophist Collab, an open-source
note-taking tool, run by [your name or handle] ("I") on my own computer
for the [server name] Discord server. It is not a public bot or a
commercial service.

**When it listens.** The bot only joins a voice channel when I ask it
to. When it joins, it posts a notice in the channel. While it's
transcribing, its nickname starts with `[TRANSCRIBING]`. If you don't
want to be transcribed, say so and I'll stop it, or leave the channel.

**What it collects.**
- Voice audio from the channel, received from Discord. It's turned into
  text on my computer and not saved.
- The transcript of what's said, with Discord user IDs and display names
  to show who said what.
- Short-lived voice embeddings used to tell speakers apart. They're held
  in memory and discarded when transcription stops.

**Where it's kept and for how long.** Transcripts are saved on my
computer for [30] days and then deleted automatically. They aren't
shared with anyone, sold, or used to train AI models.

**What leaves my computer.**
- [Keep one of these two and delete the other.]
- *Local-only:* Nothing. The AI runs on my own computer.
- *Cloud model:* Recent transcript text (not audio) is sent to
  [OpenRouter / OpenAI] to generate notes, with speakers labelled
  "Speaker A", "Speaker B" and so on. [Provider]'s privacy policy
  applies: [link].
- Short search queries made from the conversation may be sent to
  Wikipedia [and DuckDuckGo / Brave Search] to look things up.
- [If result posting is on:] Notes may be posted to #[channel] in this
  server.

**Deleting your data.** Ask me on Discord ([your handle]) or at
[contact], and I'll delete the transcripts that include you within
[7] days.

**Contact.** [your handle / email]
