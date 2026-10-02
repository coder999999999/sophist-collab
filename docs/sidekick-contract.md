# Sidekick v3 — frozen backend ⇄ UI contract

The brain agent implements this; the UI agent builds against it (demo
mode first). If you must change it, change this file in the same
commit and say so in your final report. Everything is JSON. REST is
under `/api`. Events arrive on the existing `/ws/events` WebSocket as
`{"topic": "<topic>", "data": {...}}` (unchanged envelope).

Timestamps are ISO-8601 UTC strings. IDs are opaque strings.

## Enumerations

- `Mode`: `unknown | casual | debate | interview_candidate | interview_interviewer | meeting | support`
- `PlayKind`: `fact | check | ask | point | counter | steelman | scaffold | remind | explain | catchup`
- `Action` (tap-to-work): `lookup | fact_check | respond | explain | catch_up`
- `Chattiness`: `quiet | normal | chatty` (default `normal`; replaces verbosity + argue mode)
- `ProviderId`: `ollama | openai | openrouter`
- `Lane`: `fast | deep`
- `Vote`: `up | down | pin | dismiss`

## Events (server → UI)

### `transcript.utterance` (existing, one field added)
```json
{"id":"u1","speaker_label":"Speaker_A","display_name":"Alice","text":"we tested rollback on staging","timestamp":"…","source":"loopback|mic|bot","is_user":false}
```
`is_user` is true for the mic stream and for the bot's `self_user_id`.

### `transcript.partial` (added in wave 2, WP7)
Live, provisional text while someone is still talking. Replaced by the final
`transcript.utterance`; never quoted by plays.
```json
{"stream":"loopback|mic|bot","text":"so what if we do a five percent can","is_user":false,"ts":"…"}
```
An empty `text` means the partial for that stream ended (clear the live line).

### `collab.topic`
Published by the fast lane every round that produced output.
```json
{"topic":"Whether to ship the Atlas migration this sprint","mode":"debate","mode_confidence":0.82,"mode_source":"auto|user",
 "tone":"dry","tone_confidence":0.7,"tone_source":"auto|user",
 "beat_break":false,"catchup":["Speaker A: \"we tested rollback on staging\"","Speaker B: \"staging traffic isn't realistic\""],
 "gist":["Speaker A: rollback was tested on staging","Speaker B: says staging traffic isn't realistic"],
 "open_question":"Speaker B: is staging traffic realistic enough?",
 "speakers":{"Speaker A":"Discord_123","Speaker B":"SPEAKER_01"},
 "anchor_utterance_id":"u7","latency_ms":1310,"ts":"…"}
```
`catchup` is verbatim quotes; `gist` is 0-3 short summary points (≤ 110 chars) for the headline ticker. Both use the brain's pseudonyms ("You", "Speaker A"…); `speakers` maps each pseudonym to a `speaker_label` so the UI can show real names. Real names never reach a model.
`open_question` is one unanswered question from the buffer (≤ 90 chars, same pseudonyms as `gist`) or null; the UI hides the row when it is null or absent.
`tone` is how the room is talking (`straight | playful | dry | sharp`), detected each round with the same hysteresis as `mode`; `tone_source` is `user` when `goal.tone_override` pins it. Every play (fast and deep) is written in that register. Added 2026-09-29.
`beat_break: true` means a topic shift happened at `anchor_utterance_id`; the UI draws a topic divider before that utterance.

### `collab.play`
```json
{"id":"p12","kind":"fact","title":"Stripe webhook bug is ticket #4421, closed last Friday",
 "body":"Longer text shown when expanded (may be empty).","quote":"the stripe webhook bug","anchor_utterance_id":"u8",
 "source":"notes|web|wikipedia|model","url":"https://… or local path or null","verdict":"supports|contradicts|unclear|null",
 "origin":"auto|tap","request_id":"r3 or null","lane":"fast|deep","provider":"ollama","model":"qwen2.5:14b-instruct-q4_K_M",
 "latency_ms":4800,"cost_usd":0.0,"parent_id":"p9 or null",
 "speakers":{"Speaker A":"Discord_123"},"ts":"…"}
```
- `title` and `body` may name speakers by pseudonym ("Speaker A"); `speakers` is the same pseudonym → `speaker_label` map as on `collab.topic`, so the UI can show real names.
- `title` ≤ 90 chars, one line (≤ 160 for the sayable kinds below). `quote` is an exact substring of a real utterance (server-verified) or empty for `catchup` and a topic-level `scaffold`.
- For `ask`, `point`, `counter` and `steelman`, `title` is a line the user could say out loud as-is (first person, no "You could" preamble) and `body` is one short reason it helps now, or empty. The UI shows the line in quotes with the reason under it.
- For `scaffold` (a `respond` action), `title` names what to respond to (the line, or the thread when chiming in on the topic) and `body` is three newline-separated lines the user could say, each a different angle.
- For `catchup` kind, `body` is newline-separated bullets and `anchor_utterance_id` is the latest utterance.
- For `answer` kind (a `followup` action), `parent_id` is the card the question was about, `title` is the question and `body` is the answer (first line is the headline). The UI threads it under its parent instead of showing it in the stream.

### `brain.act_state`
Progress for a tap action.
```json
{"request_id":"r3","action":"respond","anchor_utterance_id":"u9","state":"running|done|error","message":"Looking up \"5% canary\" on the web…","ts":"…"}
```

### `brain.call`
One per LLM call (ledger row).
```json
{"id":"c41","lane":"fast","action":"round|lookup|fact_check|respond|explain|catch_up|followup","provider":"ollama","model":"…",
 "input_tokens":1480,"output_tokens":142,"ttft_ms":null,"total_ms":1310,"cost_usd":0.0,"ok":true,"error":null,"ts":"…"}
```
`lane` is `fast`, `deep`, or `gate` (WP11: the Jev decision gate, `action:"gate"`,
`provider:"typesafe"`, output tokens free). A gated round that finds nothing
to write has a `gate` row and no `fast` row.

### `brain.gate`
One per Jev gate call (WP11), for the dev console's Gate tab: every score
behind the decision and what the fast lane did with it. Kept in a ring of
100 (`GET /api/brain/gate`); cleared on a new capture session.
```json
{"ts":"…","ok":true,"error":null,"total_ms":163,"cost_usd":0.000013,"model":"jev-1.13.0",
 "new_lines":[{"id":"u12","speaker":"Speaker B","is_user":false,"text":"…"}],"questions":9,
 "mode":{"choice":"meeting","confidence":0.95},"mode_applied":"meeting",
 "beat_break":{"score":0.05,"threshold":0.6,"gap_ok":true,"first_topic":false},
 "terms":[{"line_id":"u12","term":"Postgres 16","score":0.92,"passed":true}],
 "claims":[{"line_id":"u12","score":0.3,"passed":false}],"lookup_threshold":0.5,"source":"web",
 "plays":[{"kind":"counter","line_id":"u12","score":0.81,"allowed":false,"passed":false}],"play_threshold":0.6,
 "picked":{"lookups":["u12"],"source":"web","play":null},
 "wrote":["lookup"],"outcome":"text"}
```
`outcome` is `skipped` (nothing to write, no text call), `text` (`wrote`
names why: `topic`, `lookup`, `play`, `refresh`) or `fallback` (Jev failed;
the round ran ungated; only `ts`…`questions` are present). `mode` is null
when the user set the mode. `allowed:false` marks a play kind the gate's
mode doesn't permit. Speakers are the brain's pseudonyms.

### `collab.goal_changed`
```json
{"text":"1:1 with my manager","mode_override":null,"chattiness":"normal","tone_override":null}
```

### `brain.settings_changed`
Same payload as `GET /api/brain/settings`.

### `capture.state`
Existing, plus `"app"`: the exe name while listening to just one app (`"Discord.exe"`), else null. `device_name` is then the app's name (`"Discord"`).

### Existing and unchanged
`speaker.renamed`, `speaker.merged`, `speaker.confidence_update`, `error`, `discord.state`, `discord_bot.*`, dev-console topics.

### Removed
`collab.summary`, `collab.lookup`, `collab.suggestion`.

## REST

| Method + path | Body | Response |
|---|---|---|
| `GET /api/state` | | existing, plus `"topic"`: latest `collab.topic` or null, `"topics"`: this session's topic list (below), `"capture"`: capture state |
| `GET /api/collab/topic` | | latest `collab.topic` payload or `{}` |
| `GET /api/collab/topics` | | `{"topics":[{"topic","ts","anchor_utterance_id","beat_break"}…]}` oldest first, one entry per subject this capture session (≤ 50, in memory, cleared on a new session). A beat break with new text adds an entry; new text without one (the opening draft being corrected) rewrites the last entry and keeps its `ts`. `web/static/js/logic/topics.js` applies the same rule to live `collab.topic` events |
| `GET /api/collab/plays?limit=50` | | `{"plays":[collab.play…]}` newest last, ring buffer for reconnect |
| `GET /api/collab/utterances?limit=300` | | `{"utterances":[transcript.utterance…]}` newest last, ring buffer for reconnect |
| `GET /api/collab/goal` | | `{"text","mode_override","chattiness","tone_override"}` |
| `PUT /api/collab/goal` | any subset of `{"text":str, "mode_override":Mode\|null, "chattiness":Chattiness, "tone_override":Tone\|null}` | the full goal |
| `POST /api/brain/act` | `{"action":Action, "anchor_utterance_id":str\|null, "text":str\|null, "play_id":str\|null}` | `202 {"request_id":"r3"}`; results arrive as `brain.act_state` + `collab.play` with `origin:"tap"`. `followup` needs `play_id` (the card) and `text` (the question) and yields an `answer` play with `parent_id`. `respond` with neither `anchor_utterance_id` nor `text` chimes in on the current topic: a `scaffold` with an empty `quote`, anchored to the latest utterance. Other actions (except `catch_up`) need one of the two (400 otherwise) |
| `POST /api/collab/feedback` | `{"play_id":str, "vote":Vote}` | `204` |
| `GET /api/brain/settings` | | see below |
| `PUT /api/brain/settings` | any subset of `{"fast":{"provider","model"}, "deep":{"provider","model"}, "cloud_transcript_consent":bool, "jev":{"enabled":bool}}` | settings, or `400 {"detail":"<one actionable sentence>"}` |
| `GET /api/collab/lookups` | | `{"sources":[{"id":"notes"\|"wikipedia"\|"web","label","hint","enabled":bool,"available":bool,"reason":str\|null}], "notes":{"path":str\|null,"state":"off"\|"waiting"\|"indexing"\|"ready"\|"empty"\|"failed","files","passages","error"}, "lookup_budget_per_minute":int, "glossary":[str]}` |
| `PUT /api/collab/lookups` | any subset of `{"sources":[…], "notes_path":str\|null, "lookup_budget_per_minute":1–60, "glossary":[str]}` | the snapshot, or `400` with an actionable `detail` (folder not found, notes without a folder…). Applies live; picking a folder turns notes on and starts indexing |
| `GET /api/privacy` | | `{"recording_enabled", "retention_days", "dir", "sessions":{"count","oldest","newest","bytes"}, "recording_now"}` |
| `PUT /api/privacy` | `{"recording_enabled"?:bool, "retention_days"?:0–3650}` | the snapshot. Off closes the open session now; on starts with the next call |
| `POST /api/privacy/forget` | | `{"deleted","failed","kept_current", …snapshot}`: deletes every saved session except the one being written |
| `POST /api/privacy/open-folder` | | `204`; opens the sessions folder in File Explorer |
| `GET /api/settings/schema` | | `{"groups":[{"id","label","fields":[{"path","label","help","type":"bool"\|"int"\|"float"\|"str"\|"choice","choices","nullable","min","max","default","value","live","saved","restart_pending"}]}], "restart_pending":[path], "saved_to":str\|null}`. Generated from `settings_schema.SETTINGS` + the config models |
| `PATCH /api/settings` | `{"set":{path:value}, "reset":[path]}` | the schema. Validated whole by the config models (`400` names the setting and the rule). `live` fields apply at once; the rest are saved and marked `restart_pending`. `reset` drops the override so config.yaml applies |
| `GET /api/keys` | | `{"keys":[{"name":"OPENROUTER_API_KEY","label","used_for","url","source":"saved"\|"env"\|null,"hint":"…7f2c"\|null}]}`. Never returns a key |
| `PUT /api/keys/{name}` | `{"value":str}` | the entry plus `"verified":true\|null` (null: couldn't reach the service). Checked with the service first; `400` with an actionable `detail` when it rejects the key. Saved to Windows Credential Manager as `Sophist/{name}`; publishes `brain.settings_changed` |
| `DELETE /api/keys/{name}` | | the entry (may fall back to the env var); publishes `brain.settings_changed` |
| `GET /api/brain/ledger` | | see below |
| `GET /api/brain/gate?limit=50` | | `{"decisions":[brain.gate…]}`, oldest first, at most 100 |
| `GET /api/capture/apps` | | `{"supported":bool, "reason":str\|null, "apps":[{"exe","name","pid","active"}]}`: apps with an audio session now, playing first. `reason` says why one-app capture is off (old Windows, helper missing) |
| `POST /api/capture/start` | existing, plus `"app":str\|null` (exe name) | existing; `400` with an actionable `detail` when that app isn't running. On Windows too old for it, starts on everything and publishes an `error` |
| `GET /api/devices`, `POST /api/capture/stop`, `/api/speakers*` | | existing |

An accepted `PUT /api/brain/settings` (and a `PUT /api/collab/goal` that changes `text` or `chattiness`, and any change through `PUT /api/collab/lookups` or `PUT /api/privacy`) is saved to `config/settings.yaml`, which `load_config` lays over `config/config.yaml` at the next start. Only the changed keys are written. `mode_override` and `tone_override` are per conversation and are not saved. If the write fails, the change still applies and an `error` event (`source: "settings"`) says it won't survive a restart.

`GET /api/brain/settings`:
```json
{"fast":{"provider":"ollama","model":"qwen2.5:3b-instruct"},
 "deep":{"provider":"ollama","model":"qwen2.5:14b-instruct-q4_K_M"},
 "cloud_transcript_consent":false,
 "providers":[
   {"id":"ollama","label":"Local (Ollama)","cloud":false,"available":true,"reason":null,"models":["qwen2.5:14b-instruct-q4_K_M","qwen2.5:3b-instruct","llama3.1:8b-instruct-q4_K_M"]},
   {"id":"openai","label":"OpenAI","cloud":true,"available":false,"reason":"Set the OPENAI_API_KEY environment variable and restart.","models":["gpt-5.4-mini","gpt-5.6-luna"]},
   {"id":"openrouter","label":"OpenRouter","cloud":true,"available":false,"reason":"Set the OPENROUTER_API_KEY environment variable and restart.","models":["anthropic/claude-haiku-4.5","google/gemini-3.5-flash-lite","deepseek/deepseek-v4-flash"]}
 ],
 "jev":{"enabled":false,"available":true,"reason":null,"model":"jev-1.13.0","label":"TypeSafe Jev","cloud":true}}
```
`jev` is the WP11 feature switch. Turning it on needs consent and
`TYPESAFE_API_KEY` (400 otherwise); withdrawing consent turns it off.
`models` for cloud providers are suggestions; any model string is accepted. A cloud provider with a key but without consent is `available:true` and choosing it without consent returns 400 `"Tick 'send transcript text to cloud models' first."`.

`GET /api/brain/ledger`:
```json
{"totals":{"calls":44,"cost_usd":0.04},
 "lanes":{"fast":{"provider":"ollama","model":"…","calls":41,"p50_ms":1300,"p95_ms":2100,"cost_usd":0.0},
          "deep":{"provider":"ollama","model":"…","calls":3,"p50_ms":4800,"p95_ms":6200,"cost_usd":0.0},
          "gate":{"provider":"typesafe","model":"jev-1.13.0","calls":40,"p50_ms":180,"p95_ms":230,"cost_usd":0.001}},
 "recent":[brain.call…]}
```

## Session wrap (added with `feat/wrap-awards`)

Spec: `docs/superpowers/specs/2026-09-29-session-wrap-highlights-design.md`.

### `collab.wrap`
Published when capture goes from `listening` to `stopped`, only if the
session lasted ≥ 10 min and ≥ 2 people spoke. A second event for the same
session may follow (`complete: true`) once the model has picked "the line
everyone picked up"; the UI replaces the card in place.
```json
{"session_started":"…","session_ended":"…","duration_s":6720,"topics":4,
 "highlights":[
   {"kind":"most_words","speaker_label":"L_sam","display_name":"Sam","is_user":false,
    "value":4812,"seconds":null,"quote":null,"utterance_id":null,"ts":null},
   {"kind":"best_question","speaker_label":"L_jo","display_name":"Jo","is_user":false,
    "value":480,"seconds":470,"quote":"Wait, why does the bus even matter?","utterance_id":"u212","ts":"…"}
 ],
 "disagreement":{"a":{"speaker_label","display_name","is_user"},"b":{…},"turns":14,"topic":"Pineapple on pizza",
   "good_sport":{"speaker_label","display_name","is_user","phrase":"fair point","count":3} | null,
   "receipts":{"speaker_label","display_name","is_user","source":"wikipedia"} | null,
   "peacemaker":{"speaker_label","display_name","is_user"} | null} | null,
 "complete":false}
```
- `kind`: `line_picked_up | best_question | most_words | longest_turn | topic_starter | most_questions | sparked_lookups | icebreaker | numbers | actually | last_word`, in display order, at most 5, one per person.
- `value`: echoes (`line_picked_up`), answer words (`best_question`), words (`most_words`, `longest_turn`), count (the rest), gap seconds (`icebreaker`), 0 (`last_word`).
- `seconds`: turn length (`longest_turn`), time until the last answer (`best_question`), the gap (`icebreaker`); otherwise null.
- `quote`: verbatim text of a real utterance (cut at a word boundary with "…" past 140 chars) or null.

### `GET /api/collab/wrap`
Latest `collab.wrap` payload, or `{}` (none yet, or a new session started).

### `collab.prizes`
Live prize holders during the call, shown as tiny icons by names. Published
when a prize is first won or changes hands (`changed` lists those kinds;
the UI pops confetti for them), and otherwise every 15 lines so hover
counts stay current (`changed: []`). A tie keeps the prize with its
holder. Cleared when a new session starts.
```json
{"prizes":[{"kind":"most_words","key":"L_sam","speaker_label":"L_sam","display_name":"Sam","is_user":false,
            "value":1204,"seconds":null,"quote":null,"utterance_id":null,"ts":null}],
 "changed":["most_words"],"utterance_id":"u88"}
```
`kind` is any `collab.wrap` kind except `last_word` and `line_picked_up`. `key` is `"__user__"` for the user, else the `speaker_label` (the UI's beat speaker key). Same thresholds as the wrap.

### `GET /api/collab/prizes`
Latest `collab.prizes` payload; `{"prizes":[],"changed":[],"utterance_id":null}` before any prize.

## Line tags (added with `feat/line-tags`)

Spec: `docs/superpowers/specs/2026-10-02-line-tags-design.md`.

### `collab.line_tags`
New tags on transcript lines, published when a tagging round finds any, and with `tags: []` when the level changes.
```json
{"level":"fun","tags":[{"utterance_id":"u12","tag":"sarcastic","quote":"on a Friday"}]}
```
- `level`: `off | fun | all`. `fun` allows `joking | sarcastic`; `all` adds `excited | worried | frustrated | unsure`.
- `quote`: the words of that line that earned the tag, copied exactly.
- At most one tag per line. The UI shows only tags its current level allows.

### `GET /api/collab/line_tags`
`{"enabled":bool,"level":"off"|"fun"|"all","levels":["off","fun","all"],"tags":[…every tag this session…]}`. `enabled:false` (config `collab.line_tags.enabled`) means the feature is switched off: hide the choice, expect no events.

### `PUT /api/collab/line_tags`
`{"level":"off"|"fun"|"all"}` → the snapshot above. `400` on an unknown level, `409` when the feature is switched off. Saved to `config/settings.yaml` as `collab.line_tags.level`.
