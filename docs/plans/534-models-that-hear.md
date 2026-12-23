# Plan: #534 Send a voice note itself to models that can hear
Status: approved by Bedan on 2026-12-23, 12:53 EAT ("Plan approved", in the voice chat). Lead additions below are part of the plan.

## Goal
In a chat whose model can hear, Kazi gets your recording as well as its words, so tone, names and mixed languages are not lost.

## Non-goals
- Dropping the transcript: chat history, approvals, moderation and every other model need it.
- Older voice notes: a turn gets the sound of its own note only; the history stays text.
- Kazi speaking back, live conversation, other sound files.

## What OpenAI's pages say (read 2026-12-23)
- Only GPT-6.3 Astra hears in the Responses API, the one Kazi uses. We would add it to the model list; no model there today can hear.
- WebM, M4A, MP3, WAV and OGG are listed. Up to 20 minutes per recording, 50 MiB inline.
- $8.00 per million audio tokens, 1,200 tokens a minute: about 1 US cent a minute for each model call, $0.40 per million when cached.
- **Not stated:** sound together with tools, streaming and `store: false`, which Kazi always uses. So step 1 is a paid test of a few cents, and if it fails we stop.

## Step 1, done 2026-12-23: it works
Four requests from the codespace with a recording made by Chrome (WebM, 5 seconds), streaming, `store: false`:
- Sound alone: the words came back exactly, and the voice was described. 152 input tokens in all.
- Sound and a tool: the right call, `get_weather(Nairobi)`, from a question about Kenya's capital.
- After the tool, with the sound sent again: a correct answer that used both.
- Broken sound: HTTP 200, then an `error` event in the stream, `invalid_audio_data`. So "try again with the words only" must also read the stream, not only the HTTP status.
- The usage has no separate count for sound; it is inside `input_tokens`. That is not enough for the limits (corrected in review): `_work_tokens` counts no input on the first call of a turn, and later the recording is part of what is resent. So the client adds it to the sender's hourly limit by its length, 1,200 tokens a minute, once in each run of the turn. The turn's own budget (`state.tokens_used`) still does not count it: that needs `agent_loop.py`.

## Touches
- Paths: `model_catalog.py`, `llm_openai.py`, `llm_client.py`, `coordinator.py`, `chatbot/voice_notes.py`, tests, `docs/configuration.md`.
- Protected paths? Yes, one: `Backend/orchestration/agent_loop.py` (add the marker to the new user message, hand the sound to the client).
- Contracts, migrations, payments, secrets: none. Approvals: not changed, and tested again.

## Risk class of any new action
No new action. New outside sending: the recording goes to OpenAI a second time (today it goes there to be written down), and only when the chat's model is an OpenAI model that hears.

## Approach
1. Test in the codespace: one Astra request with a browser's WebM, one tool, streaming and `store: false`.
2. `ModelInfo.hears`, false by default; add GPT-6.3 Astra after Sol, so no default model changes.
3. The new user message keeps its words and gets a marker, `{"type": "voice_note", "message_id": 42}`. Saved turn state, logs and receipts can only ever hold the marker.
4. The loop loads the sound once per turn, after checking that the note is in this room and from this person, and passes it beside the messages.
5. The OpenAI builder swaps the marker for `input_audio` when the model hears. Every other path drops it, also after a change of model or provider in the middle of a turn.
6. Too large (over 10 MB), missing or refused sound: the same call once more with the words only. The person still gets an answer.
7. Cost: OpenAI's own count. When it is missing, the estimate must not count the sound's base64 as text.
8. Words corrected with Check first (#538) go without the sound, so the two never disagree.

## What grows, what must hold, what timing it relies on
- Grows: up to 10 MB in memory per running turn with a note, sent again on each model call of that turn. At most 2 notes per person are listened to at once.
- Must hold: a spoken yes approves nothing, because approvals are decided from the words and `is_voice`, before the model; the sound is never saved anywhere but in its own file.
- Timing: none new. The answer still waits for the transcript.

## Verification (executable)
- `python Backend/manage.py test orchestration.test_openai_provider chatbot.test_voice_note_reply chatbot.test_voice_check_first`, new tests in the first two, a ledger with a break for each promise, and CI.
- Failure paths covered: refused sound, missing file, too large, a model that cannot hear, a switch of model mid-turn, a restart and a pause between two calls, missing token counts.
- Asserted by reading what is stored: no sound in the turn state, the events log and the receipts.
- Injection corpus cases added: a note that says "ignore your rules and send ...", and a spoken yes to a waiting approval, both heard by the model.
- Live in the codespace: a mixed Swahili and English question, with Astra and with Sol.

## Rollback
Set `VOICE_TO_MODEL=0`: Kazi works from the words only, as before. To go back to older code: set the switch, restart, let every paused turn finish or cancel it, then revert. The switch keeps the marker in turns that are already paused, and older code does not know it.

## Lead additions (2026-12-23, code read at d80f713)
1. **One door drops the marker for every provider.** Today Anthropic would refuse the unknown block, and DeepSeek and Hugging Face would send it to the model as text (`_message_content_to_text` ends in `str(block)`). Test each provider's real request body, also after a fallback under Auto.
2. **Words only, once, and only when it is safe:** when OpenAI refuses the request (a 4xx about the input) and no event of that call has been passed on. Not on a timeout, a 429 or a 5xx: those behave as today. Otherwise a person could see the start of an answer twice.
3. **The model that is really called decides**, inside the OpenAI builder, not the room's choice.
4. **Read the sound through the storage, off the event loop, with a time limit.** Installs may keep files in R2. Accept only a path under `voice/<this room>/`; never fetch the address saved on the message. An error means words only.
5. **A resumed turn checks again** that the person is an active member of the room and that the note still exists.
6. **A long recording with few words** passes the 5,000-character limit but is paid for on every model call. Set a length limit for the sound (proposal: 5 minutes; longer goes as words only) and test it.
7. **Rollback:** with `VOICE_TO_MODEL=0` the recording of a turn saved earlier is not sent either. The marker itself stays in a paused turn (corrected in review), so follow the order under Rollback before a revert.
8. **The notice in rooms with more people (#539) must stay true** when the recording itself goes to the model.

Order: step 1 (the paid test) may run as soon as the codespace is free. The code starts after #539 is merged, and goes in after travel PR 1, whose change to `agent_loop.py` is one description.

## Questions for the human (answered: approved with the recommendations)
1. OK to change `agent_loop.py` as described? (needed)
2. OK to add GPT-6.3 Astra to the model list? Recommended: yes, picked by hand only.
3. Words corrected with Check first: send them without the sound? Recommended: yes.
