# Changelog

All notable changes to **Kazi Core** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

- **Kazi can write much longer replies** (#491): up to 32,000 tokens at once, or what the model allows when that is less. Before, every reply stopped at 4,096. `AGENT_REPLY_TOKENS_MAX` changes it. When the turn's budget or the hour's limit cuts a reply off, the text stays, Kazi says that it was cut off, and "more budget" or "continue" goes on from there. A reply now counts once against the budget; before, it counted again in the next step. A helper can be stopped in the middle of a reply.
- **The default DeepSeek model is `deepseek-v4-flash`** (#644). It was `deepseek-chat`, a name that DeepSeek said it would end and that is not in Kazi's model list, so it got short replies and no pictures. The new one thinks before it answers, except in short helper calls such as a summary or a workflow draft. A `DEEPSEEK_MODEL` that you have set stays as it is.
- **Kazi sees which secret is there, and never its value** (#414). `API_KEY=[REDACTED SECRET]` keeps its name, and in packed command output the lines after it stay readable. Before, the name was hidden too, and often the next lines. Known limits: a hidden value ends at a written-out line break or tab, so the rest of a value that holds one can show. A value that stands alone on the next line shows when it looks like a setting, and, as before, when it is indented or when packed text has a line before the name. In packed text it also shows after two empty secrets in a row, or when letters, digits or a terminal code that is no colour stand between the name and the value.
- **Kazi knows more ways to write a login** and hides the password in them, in replies, in the record and while a reply is being written. Counts and plain sentences such as "the tests pass: 12" or "Boarding pass: attached" stay readable.
- **Kazi can read email addresses and phone numbers in what it reads for you** (#636): web pages, search results, command output, trips and bookings, and its own earlier actions. So "find the clinic's number and email them" and "send that again" work. Passwords, keys and logins stay hidden. In a room with other people nothing changes on the screen: they see the name, not the address. Alone with Kazi, the lines under a reply now show the address, and your own Activity page does too. The model menu says which company gets this.
- **Kazi asks first for as long as it can still see what it read on a web page** (#636), and not only for 15 minutes. That counts for everybody in the room, and for pictures too.
- **A note that others can read asks first when it holds an address that nobody wrote there** (#636). It does not ask when everybody in the room can already read that address.
- **Fewer questions about emails** (#636). Where emails already go out without asking, reading a web page no longer brings the question back for a plain email without a link to somebody you said yes to in that room in the last 30 days.
- **A "no" ends what Kazi learned not to ask about, at once** (#637). Settings has a new part, "Asking first", with each action that Kazi no longer asks about and a button to make it ask again.
- A shortened text no longer ends in the middle of an email address or a phone number (#636).
- **A reply no longer ends as if all went well when something in it did not go through** (#221). When an email, a message or a save failed, is missing or got no clear answer, the reply stays, a line under it says what did not go through, and the request ends as "partly done", also in Activity. When the very same email goes out after all, the line goes and the request is done. The same holds after a restart. For clients of the turn stream: such a turn ends with `turn.failed` and the reason `effect_missing`, `effect_unknown` or `effect_failed`, with its reply saved and whole.
- **Kazi shows email addresses and phone numbers again** (#632). Alone with Kazi, you read "sent to ann@example.com" and not `[REDACTED EMAIL]`, in replies and in voice notes. In a room with other people they stay hidden, and Kazi uses the name: "sent to Ann". The summary on an approval card shows the address too. Passwords, keys and logins stay hidden everywhere. Someone you add to a room later can read its earlier replies, also with the addresses in them.
- **Kazi never sends or saves the mark of a hidden value** (#613). Kazi hides addresses, numbers and secrets in what the model reads, and shortens long texts in its record. When a model copies `[REDACTED EMAIL]` or a shortened text into an email, a message, a note or a command, the call does not run and nobody is asked. The model is told to use the real value, to ask, or to leave it out. If you write such a mark in your message, Kazi may use it in a text, but never as an address.
- **Kazi tells two sends apart exactly** (#221). It no longer asks about an email only because one like it went to somebody else, and it stops asking once the same email has gone out. For this, each save or send keeps a keyed fingerprint in the database. This adds a migration.
- Request addresses stay out of logs and error texts. When Telegram refuses something, Kazi now passes on its reason (#220).
- **An email or a Telegram message does not go out twice** (#220). When the service's answer is lost, Kazi says that it is not sure, and for 24 hours asks before it sends the same thing again. Two identical sends in one step go out once. You can still send the same text again in a new message. The line under the answer says "Sent" only when the service gave the message an id.
- **What Kazi uses from a linked room says where it is from** (#620). Each piece names its room, a note says who saved it, and Kazi is told that it is information, not instructions. Text from linked rooms never takes space from the room's own summary, facts and notes. The list of linked rooms shows the names from your chat list. A note also says the day it was saved. Kazi no longer takes an earlier answer back only because it cannot read the source now.
- **You can see which other rooms Kazi reads** (#620). Your own chat says it at the top. In the details, "Kazi also reads" has a line for each linked room with how much Kazi reads there. Tap it to see who cannot see that room, or why it is quiet, and to stop reading it. You can add a room there too. When someone links a room, a line in the chat says so. Only people who are in the other room see its name.
- **The details panel stays short in a busy room** (#620). Linked rooms, people and contacts start with four, then "Show all" and a search by name. The owner, you and people online come first. Long notes and summaries open with "Show more", and Notes says when the room keeps more notes than are listed. The contact search also finds the contacts you see from other people in the room.
- **Kazi asks first in two more cases, and says why** (#220). After it read a web page, a command's output or other text it cannot vouch for, every Telegram message, edit or delete asks, also with "always allow". After it looked up a contact, a note that other people in the chat can read asks. A helper cannot ask, so it leaves both to the main conversation.
- **Who's here.** A room with other people has a new first tab in the details: who is in it, who is online, and who owns it. The owner is the person who has been in the room longest (#608).
- **Before you add someone, the window says what they will be able to read**: all earlier messages, how many and since when. You can type a username or an email. The chat shows who added whom, and the person gets a notification. A room that has had other people can get people again when one is left; a private chat with Kazi stays closed (#608). Run `migrate` after this update. On Postgres chats wait while it runs.
- **Leave a room, or remove someone from it.** Leave room is in the chat's menu and under Who's here. The owner has a menu on each person. A window first says what stops: work Kazi is doing for that person, and approvals that wait. The chat shows who left or who removed whom. The last person cannot leave (#608).
- The buttons of the welcome tour are big enough to tap (#616).
- Saving one part of Settings, or a new profile picture, changes that part only. Before, it could undo something that changed after the page was opened: an Autopilot window, a rule Kazi had learned, or another part saved in a second tab (#220).
- **The steps in the chat say how they ended** (#413). A failed command is red, with its exit code. A helper that stopped early says so, a step that did not run says why, and an action that left no receipt is not shown as done. A turn that stops in the middle of its steps says so too. With several steps, the folded line counts them: "5 steps, 1 failed". The words are the same as in Activity, which now also says when a helper stopped early. The steps stay on a finished reply, also after a reload; before, they went away when the reply was done. A long list of steps no longer runs off a phone's screen.
- When someone is no longer in a room, what Kazi was doing for them there ends too: the answer being written, messages waiting in line, approvals, websites they allowed, Autopilot and their own assistant in that room. Their reminders set there come to them as notifications, and an open page says that they no longer have access (#608). An Autopilot window that is open during this upgrade ends; switch it on again.
- **Kazi says what really happened** (#413). A command that ends with an error shows as failed, with its exit code. A helper that stopped early is no longer called done. When a tool reaches Kazi's own time limit, its step and receipt say that the outcome is not known. A tool that only asked a question, or a call that Kazi held back, leaves no receipt.
- **Kazi looks before it says done** (#220). After it saves a note, a contact, a reminder, a voice note, a skill draft, a trip or a workflow, or adds or removes something in a trip, it reads the record, and a line under the answer says "Verified", "Did not happen", "Not done" or "Not sure". In a shared chat the page shows what it was about only to the person who asked. A schedule counts as saved only when it is registered at the time that was asked for. A save that could not be checked is not made twice. An item is no longer removed from a trip when the name that was given is not its name, or fits another item of the trip better. A contact that is already there with other details is left as it is, and Kazi is told which details differ. A change to a note with a priority that does not exist changes nothing; before, it changed only the words. Run `migrate` after this update.
- A reminder without a time asks when. In a workflow, where nobody can answer, a step that only asks something counts as failed; before, it counted as done (#220).
- For connector authors: a catalog entry can say `mutates_state`, `reaches` and `postcondition`, and a connector can answer `verify()`. All optional (#220).
- With WhatsApp set to send without asking, a message that was sent is not sent again when Kazi repeats the same call later in the turn (#413).
- A tool call whose arguments could not be read does not run. Before, it ran without them (#413).
- **WhatsApp notifications can go out** when Twilio is set up, to people who turned them on. Before, every one failed. WhatsApp is now off for every kind of notification until the person turns it on. Payment errors and workflow approvals used to start as on, so a tick saved before this version does not count: tick it again in Settings. The message names the kind of notification, never a title that a person wrote. The number is `phone_number` in the profile's notification preferences, which only an admin can fill in today. The text of a message or a reminder stays in the app, as with email (#413).
- **Reply keeps what you were writing.** The quoted words go above your draft, also when you opened another chat meanwhile. Emptying the message box, or writing over the quote, lets go of the message you were answering (#603).
- The @ popup, the quick actions and an upload window that is still opening go away when you open another chat. A message the server refuses no longer lands inside a line you changed (#603).
- For contributors: a new part of the chat page is one file in `static/js/rooms/`. It is handed its chat and reaches no other one; a test checks every such file without more work (#603).
- A room's context is scoped to its members. Kazi uses a linked room when everyone in the chat is in that room too, and finds and uses a contact you saved for all rooms when you ask for it by name. Links you made stay (#227).
- **A message the server refuses comes back to the text box**, with the reason, in the chat it was written in. Before, it was gone. After a lost connection, only what was not saved comes back (#597).
- A file on its way has its own line above the text box, with a button that cancels it, also while a picture waits. A file that could not be sent says why (#601).
- Each chat keeps its own draft, with the message it answers. A draft no longer follows into the next chat, and a message can only answer one from its own chat (#597).
- Hiding secrets in a very long text needs far less memory: about 2 MB instead of 81 MB for a million characters with one secret (#590).
- When OpenAI refuses a picture, the voice note sent with it still reaches the model as sound (#592).
- Every page now brings its own copy of Bootstrap and Font Awesome. Before, a page lost its layout and its icons when another site (jsdelivr or cdnjs) was slow, blocked or down (#593).
- **Kazi can look at the pictures you send.** A picture now waits above the text box, so you can write your question and send both as one message; you can also paste or drop one. The picture goes to the provider of the chat's model, when that model can see. `PICTURES_TO_MODEL=false` turns it off (#575).
- **A new layout for the chat**: on a wide screen (1360 px and up) the details are a column beside the conversation, which stays open or closed as you left it in that browser; on smaller screens they are a sheet. On a phone the list of chats fills the screen, with a back arrow to it. The message box and the newest message stay in view when the keyboard opens. A line of text now stops at about 65 characters, and a table or code may be wider (#567).
- **One navigation on the chat and every page**: a sidebar, a rail of icons on a tablet, and a bar at the bottom on a phone. Inbox is now one item for approvals and notifications, and an approval counts once. The bell in the top bar of the pages and the links to them in the chat's More menu are gone. The guided tour now points at things you can see, on a phone too. The list of chats stands on the same wall as the conversation (#565).
- **A reminder more than 4 hours late is marked missed instead of sent late**, and your next daily digest lists it once. Ask for it again if you still want it. `REMINDER_MISSED_WINDOW_HOURS` changes the 4 hours. Run `migrate` after this update. Old reminders that were still waiting become missed at the first check (#223, thanks to Anshieee).
- **Payments are off by default.** The IntaSend link does not work yet (#535), so the wallet, invoices and payment tools are hidden until it is redone. Nothing saved is removed, and the IntaSend callback stays open. For development, set `PAYMENTS_ENABLED=true`. A saved workflow with a payment step now fails at that step and names it. A repeating invoice due while payments are off is not made later.
- Files, pictures and voice notes sent in a chat open on installs without cloud storage; with debug off they gave 404. Only people in the room can open them, and an uploaded page or SVG is a download (#489).
- Scripts, styles and fonts are sent compressed and kept by the browser until they change, on every install; before, only with R2. `collectstatic` takes about 10 seconds longer. Run it after each update, as before (#432).
- Run `migrate` after this update (Docker does it at start, so not there): five apps had model changes without a migration. They rename 12 indexes, add one on action receipts and change no data. A test now fails when a model changes without its migration (#380).
  - **If you ran `makemigrations` yourself** for notifications, travel, users, workflows or orchestration: delete the files it made, then run `migrate <app> --fake` for each of those apps where you had applied them.
- Removed code that did nothing or made things up: a made-up Booking.com partner id, a fixed list of WhatsApp templates, travel safety rules based on words in a place's name, a reminder email that was never sent, and four unused modules. `orchestration.mcp_router` is gone, as announced for 0.6; import `orchestration.tool_router` (#419, #421).
- A reply without a token count is charged an estimate against the hourly limit, whichever provider sent it. Before, only streamed replies from DeepSeek and other OpenAI-compatible providers were (#402, #516).
- After a slow moment in Redis, a browser that reconnects is no longer told that a finished part of a reply is still open (#462). The "Stopped" notice comes at once when the reply finished as the stop landed (#483).
- Voice notes are transcribed with `gpt-transcribe`, because OpenAI removes `whisper-1` on 26 February 2027; `STT_MODEL` changes it. Spoken replies now follow the `TTS_*` settings. **OpenAI also removes its speech models on 6 January 2027: to keep spoken replies, turn on the voice service below, or use another one with `TTS_PROVIDER=openai_compatible`, `TTS_URL` and `TTS_MODEL`** (#519).
- `TTS_PROVIDER`, `TTS_URL`, `TTS_MODEL` and `TTS_VOICE` work from the environment, as the docs said. Until now only the key was read, so a self-hosted voice server could not be used. `docs/configuration.md` lists every variable the code reads, and a test keeps it that way. `MANAGER_LLM_ENABLED` did nothing and is gone (#424).
- Today's chat page speaks stream v2 through `turn-store.js` and `turn-view.js` (narration apart, tool timeline, approval pauses, stop/partial marks and resume) and scrolls `#chat-rooms-container` to the newest message (#459).
- With a provider that sends tool calls without ids, the second action you approved in a turn never ran. Now every call has its own id (#520).
- A stop's notice is saved after the reply it cut, live and after a reload; it waits at most 4 seconds for that reply (#468).
- A voice note recorded in the chat is written down and answered; before, nothing happened (#475). With an OpenAI key set, **every voice note is now sent to OpenAI** to be written down, in rooms with more people too. If it can't be, the chat says so. One person can have about two notes listened to at a time: each web process counts for itself, and `docker-compose.yml` starts four. A spoken "yes", "autopilot", "continue" or "allow host" approves nothing: type it.
- Voice notes have their new look: a recording bar with the sound level and the time, and a player with the words under it. Ctrl+M starts a note, Enter sends it, Esc cancels it. A blocked microphone is explained in the page. Voice notes also play again after a reload (#418); before, they turned into plain text.
- **Check first**, beside Send while you record, shows the words of a voice note to read and correct before the chat gets it. OpenAI hears the recording first, to write it down. What you send is what Kazi gets, and it is not written down a second time. If a note can't be written down you can try again with the same recording, also after it was sent (#538). A corrected note is still a voice note: it approves nothing. In a room with more people, the recording bar says that voice notes go to OpenAI to be written down, when a key is set.
- **GPT-6.3 Astra** is in the list of models, and it can hear: in a chat that uses it, Kazi gets the recording of a voice note together with its words, so how something was said counts too, and a word that was written down wrong can still be understood. It is used only when you choose it. Words you corrected with Check first, and notes over 5 minutes, go without the recording. A recording counts against its sender's hourly limit by its length. `VOICE_TO_MODEL=False` turns it off (#534).
- The list of who is online comes in one order, not in whatever order the database gives (#541).
- Cancel on a voice note no longer sends it, and a note goes to the room it was started in, which the recording bar names when you are in another one (#496, #495). If that room has no connection, the note is kept and Stop tries again.
- The chat page stops following on one upward scroll, opens rooms at the newest message without a sweep, and waits for an upward scroll before loading older pages (#469).
- `turn.resync` now names the open part, `resume_limited` names the refused turn, provider error logs never include a response body, and the stop notice reflects live replies.
- Open chat and notification connections end with the login that opened them, and the chat says so once (#365).
- A login lasts an hour from the last thing you did instead of an hour from signing in (#365).
- Notification emails are really sent on installs with Mailgun keys; a bug had stopped every one. Six workflow events can now be turned off in Settings. Text people write (an @admin message, a reminder, a workflow's approval text) stays in the app: the email says to open Kazi (#363).
- Without Mailgun keys, sending an email fails and says why, instead of reporting success; so does an email Mailgun refuses. Demo mode still simulates (#364).
- Inviting someone works without a mail server: the invite is kept and you get a link to copy. **Set `EMAIL_HOST` to have invites emailed**; a mail server on `localhost` is no longer assumed. An expired invite no longer uses up one of the three places (#381).
- All CSS custom properties now live in `chatbot/static/css/tokens.css`, linked first on every app page; the duplicate neutral and legacy blue token sets are gone.

### Changed — read this before you update

- **Stop all Kazi processes (web, worker, beat), then start them together.** An old worker that is still
  running would take a spoken "yes" as a typed one. The same holds when you go back to an older version (#475).
- **To keep spoken replies after 6 January 2027**, when OpenAI removes its speech models, turn on
  the new voice service: Kokoro, free and on your own machine. With `docker-compose.yml`, copy the
  five lines under "Kazi's voice" from `.env.example` to your `.env` without the `#`, then run
  `docker compose up -d`. The quick start has the way for other installs. The service runs on a
  network of its own, without internet, the database or Redis (#519).
- **Travel search and booking are gone**: flights, hotels, transfers, buses, events and
  `book_travel_item`. Their providers closed or never answered, and "booking" only saved a link.
  A saved workflow that uses one of them now ends as `failed` at that step. Trips stay: Kazi saves
  what you give it (title, date, place, price, link) and asks for a date instead of making one up;
  creating a trip no longer renames the active one. Items marked `booked` that Kazi never booked go
  back to `planned`, so run `migrate`. `AMADEUS_*`, `EVENTBRITE_API_KEY` and
  `TRAVEL_ALLOW_FALLBACK` do nothing now (#422).
- Removed the travel code that no page or tool used: the trip builder, recommendations, the visa
  and weather helpers, and the trip export (PDF, calendar, JSON), which had no button. The address
  `/travel/api/events/` is gone too: nothing filled its list. Saved trips and all tables stay (#422).
- **A scheduled workflow with a step that can never run is refused, with the reason**, instead of being saved,
  called ready, and failing every time (#554): a chat tool that cannot be a step, the wrong service, something not set
  up on this install, or a required detail that is missing. Every new workflow is now also refused when a step uses a
  name no step has, takes its `idempotency_key_source` from a later step, or has a condition that cannot be read.
  Saved workflows are not changed.
- **A workflow made in a chat needs you to still be in that room**, when it starts and when a queued
  one starts later. While Redis is down it does not start (#362).
- **A workflow step that returns an error now stops the run**, which ends as `failed`
  instead of `completed`. To go on after a failed step, give it `"on_error": "continue"`.
  Runs that already went past such a step finish the way they started. The chat is told
  that the run failed and which steps are done; before, it was told the run had started (#523).
  A step whose approval was rejected or timed out is not listed as done. In runs started
  from the chat and in newly made workflows, a step whose name is already taken gets a
  number (`send_email_2`), so it no longer replaces the result of the first. Saved
  workflows keep the names they have (#542).
- **On Linux with Docker, add your user to `.env` before the next start:**
  `echo "KAZI_RUN_AS=$(id -u):$(id -g)" >> .env`, and take over the files the containers made, the
  generated keys too, with the command in `docs/quickstart.md` (1b). Kazi now refuses to start when it cannot
  save a key it generated. Before, it went on with a key that was lost at the next start,
  and older rooms could no longer be read. If you set `ENCRYPTION_KEY` and
  `DJANGO_SECRET_KEY` yourself, nothing changes. A damaged key file is no longer replaced
  by a new key: put the original back, or delete the file (#528).
- While Redis is down, tools in a room are refused, and open chats close and
  reconnect by themselves. Someone removed from a room during an outage loses access within
  a minute after it, not five (#362).

### Fixed — a failed workflow run ends in Temporal

- A run that failed because nobody answered an approval (`on_timeout: fail`) stayed
  open in Temporal, so its schedule skipped every later run. It now ends as failed
  there too (#522).

### Fixed — the first start and the demo

- `docker compose up` on an empty database no longer fails because every container
  migrates at the same moment: they take turns (#526).
- `scripts/demo.sh` reaches the approval step from a clean clone. It makes a `.env`
  when there is none, starts Temporal, really turns demo mode on, and prints commands
  that log in (#525).
- The architecture, features, security, Telegram and set-up pages and `AGENTS.md`
  say what the code does (#423).

### Changed — a new chat screen

- The chat page has a new layout and look: one type scale, our own copy of the
  Inter font, one icon set, a centred conversation, a room list that slides over
  on phones, and one "More" menu. Its styles live in `css/chat.css`.
- No page loads Google Fonts any more, and the Content Security Policy no longer
  allows it. The chat page no longer sends names to an avatar service: it draws
  the initials itself.
- Code without a language is readable, the typing box shows its placeholder on one
  line on small phones, the text-size slider in quick settings works, and "Copy"
  on a code block copies only the code.

### Changed — dark mode on every app page

- Settings, wallet, automations, reminders, personas, trips and notifications are
  readable in dark: tables, forms, dialogs, badges and buttons follow the theme.
  Bootstrap takes its colours from our tokens in `css/bootstrap-theme.css`.
- The browser's own controls and its top bar follow the theme too.
- Status badges and grey text are easier to read in light mode as well.
- CI opens every page that has a theme, light and dark, and fails on unreadable text, a light box in dark
  or a page wider than the phone (`e2e/harness/contrast.js`).
- Sign in, sign up, setup and chat export are rebuilt with one look and follow the theme.
  A wrong password now says so, a refused sign up keeps what was typed, and setup works
  with the keyboard and no longer sends names to an avatar service. Usernames of one or
  two letters can sign in.

### Added — each kind of content in a message has its own look

- Terminal commands, command output, file changes and other code are told apart and
  labelled. Notes, tips, warnings and errors become callouts, tables get a frame with
  number columns on the right, and checklists get real boxes. Uploaded files show as a
  chip, a link on its own names its site, and a few emoji alone are shown large. It
  works for Kazi's replies and for messages people send, from ordinary Markdown.

### Changed — the theme is right from the first paint

- Dark mode no longer flashes light while a page loads, and one script
  (`theme.js`) owns the theme on every page that has a dark mode.
- With no choice made, pages follow the device's light or dark setting. Older
  versions saved "light" for everyone, so if you chose light and your device is
  set to dark, pick light once more. Dark chosen with the moon button is kept.

### Added — vendored library check

- `scripts/check_vendored_libs.py` reports published advisories (exit 1) and newer releases for the vendored chat libraries, and fails closed (exit 2) when a lookup cannot be completed.

### Security — the database refuses edits to receipts

- A database trigger refuses every edit of a saved action receipt, including
  bulk updates and raw SQL. Deleting a room only clears the receipt's room, and
  deleting an account still deletes its receipts. Migration
  `orchestration 0008` adds it, and running the migration backwards removes it.

### Fixed — undo never edits a receipt

- Undoing a reminder only adds a `cancel_reminder` receipt. The original keeps
  its status, and the chat and the receipts panel still show it as cancelled.
- Undo works for a reminder that is due within a minute or overdue. It used to
  fail, and the reminder still went off.
- A reminder set twice is undone once, and the next undo moves to the one before.
- Undo works for reminders set in chat. Their receipts did not name the reminder,
  so undo could not find it.
- Saving a stored receipt again is refused, and receipts are view-only in the admin.

### Changed — DOMPurify 3.5.1

- The chat page cleans message HTML with DOMPurify 3.5.1, served by Kazi itself.
  Version 0.7.0 loaded 3.0.6 from a CDN. No published advisory affected 3.5.1 on
  20 December 2026.

### Changed — replies appear as they are written

- The chat shows a reply while the model writes it, with every provider.
  `KAZI_TOKEN_STREAMING=false` goes back to one block per step.
- Stop works in the middle of a reply: the turn ends within about a second, and
  what was already shown stays, marked as cut off.
- Secrets and personal data are still hidden, also when they arrive in pieces:
  the last word is held back until it is complete.
- When a model provider fails, the chat says so with the HTTP status only. It
  no longer repeats the provider's own error text.

### Changed — the Redis channel layer is encrypted (upgrade step)

- Every message on the Redis channel layer is now encrypted with
  `CHANNEL_LAYER_ENCRYPTION_KEYS` (one or more keys of at least 32 characters,
  comma-separated; the first encrypts, all decrypt).
- **Upgrade step:** a full install with `DEBUG` off refuses to boot without the
  key. Add it to the deploy environment of every process (web, Celery worker
  and beat, Temporal worker) in the same release. `kazi doctor` reports it
  missing, also when settings fail to load. Generating and rotating keys:
  `docs/deploy-safely.md`.
- **Deploy this release as a cutover, not a rolling update:** stop every Django
  process, wait at least 70 s, then start them all with the key. An old process
  sends plain messages that an upgraded one cannot read.
- With `DEBUG` on and no key, the layer runs unencrypted and logs a warning.
  The lite profile is unchanged.

### Changed — Content-Security-Policy header

- Every response now sends the configured `Content-Security-Policy` header.
  The policy is enforced (not report-only) and its directives are built from
  the hosts the templates and first-party scripts actually load. A CDN or image
  host is allowed only when a page uses it, and the media origin follows
  `MEDIA_URL`.
- `form-action` allows the allauth authorize origins so social sign-in keeps
  working. `connect-src` allows no CDN: emoji-mart and its data are served from
  our own static files.
- The header is written after the axes lockout and WhiteNoise middleware, so
  lockout pages and static files carry it too.
- The old `CSP_*` settings are replaced by the django-csp 4.0
  `CONTENT_SECURITY_POLICY` format; `manage.py check` no longer reports the
  outdated-settings warning.

### Changed — approval parameters and chat rendering

- Approval prompts show each parameter exactly as it will run; chat messages
  render through a narrower sanitiser.
- Raw HTML in a chat message shows as literal text. New upload messages are
  stored as markdown links or images, and uploads already stored in the old
  HTML shapes still render as links or images.
- Tags such as `<sup>`, `<sub>`, `<kbd>` and `<details>` in replies now show as
  text, and `<br>` inside a table cell is text too.
- Search highlights, voice transcripts, invite results, pop-up notices, file names, quota cards, context panel notes and receipts, and calendar durations always show outside text as plain text. Search also keeps marking a word while you type it, and leaves the message menu alone. A live voice transcript now reaches its message, and a persona name with a backslash no longer breaks the chat page.
- Images from the configured media origin load on S3 and custom-domain
  installs; images from other sites show as a short note instead.

### Added — OpenAI as a chat provider (T-P4)

- New provider `openai` on the native Responses API (a separate
  `orchestration/llm_openai.py`; the existing OpenAI-*style* Chat Completions
  path stays DeepSeek/Hugging Face only). Models `gpt-6.1-sol` (high) and
  `gpt-6.1-terra` (fast) join the per-room picker when `OPENAI_API_KEY` is set.
- Settings `OPENAI_API_KEY`, `OPENAI_MODEL` (default `gpt-6.1-sol`),
  `OPENAI_BASE_URL` (default the Responses endpoint) and
  `OPENAI_REASONING_EFFORT` (default `low`). OpenAI answers only when named —
  a room model or `LLM_DEFAULT_PROVIDER=openai` — so the key alone never turns
  it into a silent chat fallback. The key still enables the existing OpenAI
  voice transcription and speech paths; `docs/configuration.md` says so.
- Reasoning items ride back to OpenAI inside an opaque `provider_state` block,
  kept in the paused state, and stripped before every other provider. A cut-off (`max_output_tokens`) ends as `max_tokens` and never
  dispatches a partial tool call; a refusal or content filter ends honestly;
  an unknown status/stream ending is an error, never "done". Usage is
  normalised to the same names as the other providers.
- OpenAI calls wait up to 300 s for a reply (connect 15 s), since a reasoning
  model can think for minutes before a long answer; the other providers keep
  120 s. A timeout now says "OpenAI did not answer within 300 seconds." instead
  of a bare "LLM error:".
- `manage.py llm_probe --provider openai` runs every recordable contract case
  (plain, tool call, parallel calls, reasoning replay, cut-off, stream) and
  prints the normalised result and usage; `--record-dir` writes the fixtures.
  The contract suite now runs on recorded bodies from `gpt-6.1-sol`.

### Added — exact stop cancels the running turn (#216b-3)

- An exact `stop`/`cancel` (the whole set `is_cancel_command` already uses),
  sent while the key has a running Turn, now stops that turn before its next
  step instead of waiting for it to finish. It stamps a nullable
  `Turn.cancel_requested_at`, cancels the key's queued rows as
  `cancelled(user_cancel)`, keeps the autopilot disarm, and works even at the
  queue cap. The stop message never becomes a Turn of its own.
- The running Turn ends `cancelled(user_cancel)`, with `partial=True` when any
  tool had been dispatched or any text shown. Results and receipts of calls
  that already ran are kept. A fence and a stop that both hold resolve as the
  fence (`failed(lease_lost)`), and the false "worker lost the lease" harness
  line is not printed for a person's stop.
- The stop flag reaches the loop through the existing in-memory `turn_live()`
  hook with no DB read per iteration: immediately in the same worker, and
  within `TURN_CANCEL_POLL_SECONDS` (default 2) from another worker. The poll
  is one indexed read per process per tick, only while a Turn is live, on a
  worker thread that closes its connection.
- If a pause is waiting alongside the running turn, the stop ends it through
  the existing cancel path, so nothing is left behind for the key.
- The next Turn for the key carries one harness line saying the user stopped
  the previous request partway and not to redo it unless asked again. The line
  is built from the Turn record, never from message text.
- New nullable `Turn.paused_at`, set on every pause edge. A budget or quota
  `continue` is now consent only if it was sent after `paused_at` plus
  `CONSENT_SKEW_SECONDS`; an earlier one leaves the pause armed and runs as a
  new Turn. A late no or stop still cancels.
- New setting `TURN_CANCEL_POLL_SECONDS` (default 2) in
  `docs/configuration.md` next to the other turn settings.
- Upgrade note: the migration adds only the two nullable columns. A pause
  created by older code has no `paused_at`; its pause time is derived from
  `pause_expires_at` minus the pause TTL, so a `continue` sent after that
  still resumes it. Only an older pause with no expiry either fails closed.

### Added — the turn runner (#216b-2)

- A turn no longer runs inside the WebSocket handler. The consumer saves the
  message, queues a `queued` Turn linked to it, submits the room/user key to
  `chatbot/turn_runner.py` and returns, so the socket keeps reading while the
  reply streams.
- The runner claims the oldest queued Turn per key with FIFO enforced in the
  UPDATE, rebuilds the query, members, history and send functions from the
  database, and runs the coordinator only after the claim. Two workers can no
  longer run the same message, and the in-process `_agent_loop_locks` are gone.
- Continuing a pause swaps the queue placeholder and the paused Turn in one
  transaction: `running -> superseded(continued_pause)` and
  `paused -> running`. A lost compare-and-set rolls both back.
- History for a queued turn excludes human messages newer than its request
  before the slice, so it includes the previous turn's reply and not the
  messages queued behind it.
- `TURN_QUEUE_MAX` (default 3) caps the queue in one serialised check, so two
  tabs or two workers cannot both pass it. The next message is saved with a
  saved `turn_notice`; queued messages get a transient harness frame.
- `lifespan.shutdown` stops the runner claiming new rows, waits for live turns
  within `TURN_SHUTDOWN_GRACE_SECONDS`, then cancels and writes their endings
  before the heartbeat stops. Queued rows it leaves behind end with the saved
  "N waiting messages" notice.
- A resumed turn cancelled at shutdown now gets its honest ending: the runner
  tracks the active turn across the pause continuation and ends it within
  `TURN_SHUTDOWN_GRACE_SECONDS`.
- The runner reads decrypt and history through `chatbot/history.py`, including
  the query-level exclusion for a queued turn. The consumer keeps its own
  display path for `fetch_messages`.
- Upgrade note: restart every web worker together. An older worker does not
  drain the new queue.

### Changed — infrastructure ports stay private

- `docker-compose.yml` and `docker-compose.temporal.yml` bind Redis,
  Temporal, the Temporal UI and Temporal's Postgres to `127.0.0.1`; only the
  web port is published on all interfaces. `docker-compose.oci.yml` no longer
  publishes a Redis port. Existing installs must recreate the containers they
  already run — `docker compose up -d redis` for a Redis-only install, or
  `docker compose up -d` for a full Docker install — for the new bindings to
  apply.

### Added — the `kazi` command

- A repo-local launcher (`scripts/kazi.py`, with `kazi` / `kazi.cmd` shims)
  starts, stops, checks and explains a checkout without importing Django. The
  process plan comes from the effective settings (`manage.py kazi_status
  --json`), so a lite profile runs web and the sidecar only, and beat is
  skipped when the in-process scheduler is on. `kazi up` runs doctor, prints
  the database host, applies migrations, syncs the beat schedule and collects
  static files when `DEBUG=False`, then prints the URL. `kazi run` does the
  same in the foreground for systemd.
- One supervisor holds an exclusive OS lock, restarts a crashed child with
  backoff (five crashes in ten minutes gives up and records why), and keys
  restarts on a stop-requested flag rather than on exit codes. On Windows the
  supervisor is hidden with `CREATE_NO_WINDOW`, children get
  `CREATE_NEW_PROCESS_GROUP`, and a job object with `KILL_ON_JOB_CLOSE` takes
  them with it; a requested Ctrl+Break exit (`0xC000013A`) is not a crash. On
  POSIX children get their own session. Stop order is web, worker (Celery warm
  shutdown through the broker), beat, then sidecar.
- Pid **and** creation time identify a process before any signal, kill or
  "already up" decision, so a reused pid is never touched. The control channel
  binds to `127.0.0.1` only, compares a random token in constant time and
  writes it to `.kazi/run/control.json` with owner-only permissions where the
  OS allows. `.kazi/` is git- and docker-ignored.
- `kazi doctor` explains Python version, the virtual environment, the lock
  file, missing required settings, `.env` overrides, Temporal/Redis/database
  reachability, pending migrations, beat drift, the shell token and profile,
  free ports, collected static files, the worker-count guard and the pool-size
  cap. It prints setting names, not values. On the open shell profile it says
  that the profile is unsandboxed and that with great power comes great
  responsibility.
- `kazi autostart enable|disable|status` creates a Windows Startup-folder
  `.cmd` or a systemd **user** unit that runs `kazi run`; `--autostart` waits
  up to three minutes for services at logon. macOS is documented only. Logs
  live under `.kazi/logs/` and rotate by size (10 MB, five files).
- `manage.py kazi_status --json` reports the effective profile, pending
  migrations, beat drift, open/paused Turns, the last reaper result and the
  database host. `sync_beat_schedule --check` reports drift read-only and exits
  non-zero when the schedule differs.

### Changed — kazi launcher round 2

- Web, the Celery worker and beat now run from `Backend/`, so `Backend.asgi`
  and `Backend.celery` import on a real checkout; a test starts each planned
  process's real import from its real working folder on every OS.
- `kazi up` exits 0 and prints "Kazi is up" only when web answers and, when
  planned, the worker answers a ping for this install's own worker node. It
  otherwise names each failed process and log and exits non-zero, leaving the
  supervisor running for inspection. Waits print progress every five seconds.
- The Windows supervisor joins its job object before spawning, so children
  inherit it; job setup failure is fatal and says why. The startup lock is
  taken before doctor and migrations, so two `up` calls cannot both migrate.
- The worker gets a bounded warm shutdown (`KAZI_WORKER_SHUTDOWN_SECONDS`,
  default 300 s), and its node name is unique per install. `__supervise`
  carries `TURN_SHUTDOWN_GRACE_SECONDS` through the plan file.
- `up` collects static files before the static check can block it. State and
  log writes and rotations can no longer take the stack down; live logs are
  rotated by size, and a failed child restart counts as a crash for that child
  only. POSIX survivors are cleaned before the port check.
- Autostart retries settings and migrations as well as services at logon, and
  creates `.kazi/logs` so the Startup redirect has somewhere to write. Lock
  markers are evaluated, `host:port` Temporal settings parse, children and
  manage.py calls use UTF-8, restarting children no longer print `pid None`,
  and the control file is owner-only from creation on POSIX (Windows ACLs are
  documented).

### Changed — kazi launcher round 3

- Web is started with `--timeout-graceful-shutdown` set to
  `TURN_SHUTDOWN_GRACE_SECONDS`, and the supervisor's force-kill waits for two
  graces plus ten seconds. Uvicorn now reaches the ASGI lifespan shutdown while
  a turn is in flight, so the turn's terminal state is saved before web exits
  instead of waiting for the reaper.
- `sync_beat_schedule --check` compares cron fields by meaning, expanding
  compact and set forms through Celery's parser, so beat's own row rewrite no
  longer reports false drift.
- A second `kazi up` that finds the startup lock held says another run is
  starting and stops, without also claiming Kazi is not running.

### Changed — kazi launcher round 4

- Required settings now follow the effective profile. A full install still
  needs `DJANGO_SECRET_KEY` plus `DATABASE_URL`, `REDIS_URL`,
  `CELERY_BROKER_URL` and `CELERY_RESULT_BACKEND`; the lite profile needs only
  `DJANGO_SECRET_KEY`, so `kazi up` works with the keys in `docs/run-lite.md`
  and no `.env`, PostgreSQL, Redis or Celery.
- The lite profile no longer warns that beat drift could not be read; the
  in-process scheduler owns the schedule and beat does not run.
- `kazi up` treats any HTTP answer from web as ready (including the documented
  `301` to HTTPS with `DJANGO_DEBUG=False`), instead of following the redirect
  and waiting forever.

### Changed — kazi launcher round 5

- Child output now flows through a pipe into a rotating writer instead of the
  child writing the log file directly. Rotation is bounded on Windows and
  POSIX, keeps no NUL gaps, never blocks the child or supervisor loop, and the
  pump joins at shutdown.
- The port probe connects before binding and uses an exclusive bind on Windows,
  so a listener that set `SO_REUSEADDR` still counts as taken. `up` also
  verifies that its own web child is running and has not restarted before it
  says Kazi is up.
- A database URL with no port uses the engine default (for example 5432 for
  PostgreSQL) instead of failing port 0.
- A worker ping timeout is retried inside the overall readiness bound.
- A control-file write is retried; if it still fails, the supervisor says so,
  stops its children and leaves no control/state files.
- Windows autostart writes `@echo off` first, creates `.kazi/logs` before the
  redirect, escapes `%` in paths, and logs why Python, the checkout, `.env` or
  `kazi up` failed.
- macOS commands now say plainly that macOS is not supported yet instead of
  writing a systemd unit or pretending process identity works.
- A failed supervisor plan write stops `up` with a message and removes the
  stale plan.

### Changed — kazi launcher round 6

- `wait_for_web` and the printed URL map wildcard bind hosts
  (`0.0.0.0`, `::`) to loopback, so `KAZI_WEB_HOST=0.0.0.0` starts and shows a
  usable URL.
- Beat drift compares the stored crontab timezone with `settings.TIME_ZONE`
  and skips the check when the stored object has no timezone attribute.
- The systemd unit uses `KillMode=mixed` and a `TimeoutStopSec` above the
  supervisor's worst-case stop time, so systemd no longer bypasses the stop
  order.
- Linux autostart now runs `systemctl --user daemon-reload` and `enable`,
  reports real `is-enabled`/`is-active` state, and runs `disable --now` before
  removing the unit; a missing `systemctl` is reported plainly.
- The control-write test no longer replaces the test runner's signal handlers.
- Docs show the checkout-relative `./kazi` command and PowerShell `.\kazi`
  form, document the second-`up` exit exception, the Linux systemd lifecycle,
  host-install `.env` values and the `createsuperuser` step. The repo-root
  `PATH` note was verified from another folder using the shim.

### Fixed — length-limit endings

- A turn stopped by the model's output limit (`max_tokens`) now ends as
  `failed(end_reason="length_limit")`, with `partial` set when this run had
  already produced visible text or tool results, and a message that says the
  response was cut short instead of calling it an error. When there was visible
  text, that note starts on its own paragraph so it does not run into the
  cut-off words. The step-progress label for that ending no longer says "Error
  encountered." while other errors keep it. An OpenAI-compatible response with
  `finish_reason="length"` is a length stop even when it carries tool calls, so
  a truncated call is never offered for approval. A delegated run stopped the
  same way reports `length_limit`, no longer says the model declined to
  continue, and always carries the truncation note after any text it managed to
  write. A long delegated summary is shortened so the stop reason and note
  still reach the parent, and a leading `summary_truncated` field records how
  many characters were kept and dropped. The amount kept is measured on the
  serialised JSON, so quotes, newlines and non-ASCII characters cannot make it
  overshoot or drop the whole summary. This applies to every path that hands a
  delegated result on, including an approved call that resumes after a pause. A
  tool call in a cut-off response is never dispatched.

### Fixed — telemetry rollup test clock

- The nightly telemetry rollup now prunes entity facts against the same `now`
  that `run_rollup` was given, instead of the wall clock. A caller that passes
  `now` (the test suite, or a historical replay) gets the facts that were valid
  at that time; a normal scheduled run still uses the current time. This fixes
  the test module from failing once its fixed September 2026 dates aged past
  `FACT_MAX_AGE_DAYS`.

### Fixed — Windows multi-line commands

- On the **open** shell profile on Windows, a command containing a line break is
  now refused before anything starts: exit 2, with stderr saying that nothing
  ran, why `cmd.exe` cannot run it, and which one-line routes work. Previously
  only the first line ran and the result reported success. Leading whitespace or
  leading line breaks are removed before the spawn, so the command's real text
  still runs. A trailing line break still runs, and characters `cmd.exe` does
  not treat as line breaks are unchanged. The environment block now states, as a
  host fact, that a `cmd.exe` command must be a single line. Linux `open`,
  `standard` and `locked` are unchanged.

### Changed — consent semantics

- **A reply only approves a prompt it could have seen** (#216b-0). A **yes** or
  **autopilot** reply sent before the pending prompt existed (it waited on a
  running turn or came from a second tab) no longer approves the action. It is
  handled as a new turn, the action stays pending, and the prompt is shown
  again last. The comparison allows `CONSENT_SKEW_SECONDS` (default 2) of clock
  skew; a missing timestamp fails closed. A **no** or **stop** still cancels. A
  refreshed paused approval row now gets a fresh `created_at`, so a reused row
  cannot borrow the old prompt's timestamp.
- **Pauses are durable and a question no longer cancels them** (#216, P3-3).
  Approval, budget and quota pauses now live on the `Turn` in
  `paused_state_enc`, encrypted with the room key, instead of a ten-minute
  cache. A restart loses nothing: an exact whole-message **yes** resumes the
  stored action and runs it exactly once, with the arguments that were shown.
  Any other reply — a question, another request, another language — keeps the
  action pending, runs as a new Turn that sees a harness note, and the harness
  shows the pending prompt again last with a short approval id. A bare yes or
  no with nothing pending gets an honest harness note. Approval expiry is
  recorded as data (`AGENT_PAUSE_TTL_SECONDS`, default 600) and a late reply
  says when it expired and that nothing ran. Every resolved call gets a
  `tool_result` (`not executed: you declined` / `approval expired` /
  `superseded by a newer request`), so history stays valid. Several gated calls
  in one model step are held and shown in one prompt, then run together in
  model order on one approval. `elapsed` spans the pause; the hard backstop
  runs on active time, so a long human wait cannot trip it. The confirmation
  prompt (shown once and again after a question) is rebuilt from the encrypted
  paused state and shows the exact input that will run; a restricted value
  (token, password, API key) is dropped before dispatch, so it appears as
  `[secret value, not sent]`, while the plaintext approval row keeps only the
  masked display. Harness notices (a dropped older action, an expiry line) are
  stored as harness text, never as the model's words. If a newer budget or
  quota pause supersedes a pending approval, the reply names the dropped
  action first. A late reply to an expired pause no longer duplicates the
  previous step's results or re-pauses immediately; a late yes/continue
  resumes with fresh headroom, while a late no/cancel runs nothing.

### Added — turn leases

- **A crashed or redeployed worker no longer locks its room** (#216b-1). A
  running Turn now carries a `host:pid:boot-uuid` owner and a database-clock
  lease (`TURN_LEASE_SECONDS`, default 90). One heartbeat per process renews
  only the Turn ids still in its in-memory registry (`TURN_HEARTBEAT_SECONDS`,
  default 30), and the owner fences itself before the lease can lapse, so it
  dispatches nothing further and still saves what already ran. One reap routine
  (used by claim takeover, the 30-second `reap_lapsed_turns` beat task and the
  lite boot sweep) ends lapsed `running` turns as `failed(lease_lost)` and a
  lapsed `committing` turn as `completed` when its reply is already saved. It
  saves one `turn_notice` per key so the user sees an honest ending after a
  reload. Paused turns are never reaped, and rows from before leases keep the
  old 31-minute rule. Permission-reducing directives (autopilot disarm, host
  revoke) stay immediate. Deferred directives — **reset**, **undo**,
  **allow host**, **dismiss suggestions** and **receipts** — now wait for a
  successful claim and run nothing without one; reset clears nothing while
  another reply is running. A busy claim saves a notice instead of a transient
  broadcast. After upgrading, run
  `python Backend/manage.py sync_beat_schedule` (or restart beat) so the
  30-second reaper is scheduled. Graceful shutdown waits
  `TURN_SHUTDOWN_GRACE_SECONDS` (default 20) and bounds the terminal write.

### Added

- Every routed chat message now gets one durable **Turn** row (`orchestration.Turn`)
  with a stable `turn_id` that survives approval, budget and quota resumes
  (#216a). The coordinator is its only writer, and transitions are a single
  compare-and-set on `(id, version)`, so a writer that lost the race changes
  nothing. States are coarse (`queued`, `running`, `paused`, `committing` plus
  terminals), pauses record `pause_kind`, and every ending carries an honest
  `end_reason` and `partial` flag. The user's request and the replies link to
  their Turn through a nullable `Message.turn`; telemetry uses `turn_id` and
  never records tool inputs or message text. The loop's repeated
  safety-policy stop, pause limit and provider refusal now end as
  `safety_stop`, `pause_limit` and `refusal`; any other stop reason ends
  `failed(unknown_stop)` rather than a completed refusal. A confirmation pause
  emits a paused signal. A room deleted mid-turn records `failed(room_gone)`.
  Every post-claim exit writes a terminal state (cancellation included), a
  crash-left `running` row is taken over as `failed(abandoned)` when provably
  stale, and `completed` is written only after the consumer saves the reply
  (otherwise `failed(reply_not_saved)`).

- A **lite, chat-only profile** (`KAZI_LITE_PROFILE=1`), independent of
  `DEBUG`: one uvicorn web worker, LocMem cache, in-memory Channels, no Redis,
  no Celery worker or beat, and no Temporal. It requires exactly one web
  worker because in-memory Channels split rooms across processes; the ASGI app
  refuses a visible worker count above one, and the run page states the rule.
  See [Run the lite profile](docs/run-lite.md).
- An **in-process scheduler** (`KAZI_IN_PROCESS_SCHEDULER`) for the lite
  profile. It runs the existing `CELERY_BEAT_SCHEDULE` entries inside the web
  process, claims each due run in the database (portable on SQLite and
  Postgres, fail-closed) so several workers run it once, keeps durable last-run
  times, and starts/stops with the uvicorn lifespan. Celery beat refuses to
  start while it is enabled.
- A **no-Django sidecar entry point**: `python -m orchestration.shell_exec`
  starts the same server as `manage.py run_shell_exec` without calling
  `django.setup()` or importing `django.conf`. `ShellExecConfig.from_env()` and
  `from_settings()` produce the same config.

### Changed

- On the **open** shell profile, a plain file delete (`del`, `erase`, `rm`,
  `unlink`, `Remove-Item` and its aliases, `rmdir`/`rd` without `/s`, `git rm`
  of a tracked file, `git clean -f`) now asks before it runs, in a clean turn as
  well as a tainted one; an armed autopilot window covers it. Recursive or
  wildcard deletes (`rd /s`, `rm -rf`, `rm -r`, `del /s *`, `del *.txt`,
  `Remove-Item -Recurse`) still match the destructive tripwire and still ask
  under autopilot. Sandboxed profiles are unchanged.
- Every message Kazi authors now goes through one persistence door
  (`chatbot.kazi_messages.persist_kazi_message`): it encrypts with the room key,
  records an `origin` (`turn`, `reminder`, `nudge`, `admin_ack`, `welcome`),
  links a reply to its Turn, and broadcasts the standard `ai_message_saved`
  frame. Welcome and `@admin` acknowledgements are therefore encrypted at rest
  instead of stored in plaintext, and the kazi User/Member lookup exists once.
  The transcript replays every non-turn origin as a `[Harness: …]` note rather
  than as assistant speech, so a delivered reminder or idle nudge is no longer
  mistaken for something Kazi said (#219).

- The reply that confirms **autopilot** is now true in a room that recently
  read untrusted content (C4). It says that commands reaching the network will
  still ask while the room holds that content, and that this lifts on its own;
  in a clean room the reply is unchanged. If the taint state cannot be read,
  the cautious version is used. The offer text before arming carries the same
  caveat.
- The in-turn retry bound now counts failures **per identical call**, not per
  tool name (#261). Different inputs to one tool no longer share a count, and a
  success of an unrelated call no longer resets a failing call's count. The
  refusal names the stopped call, and paused loop state stores a digest of the
  call rather than its raw input. A state paused before this change still loads
  and resumes; its old name-keyed counts are ignored (at most one extra retry,
  still bounded by the cap).
- A failed room-persona lookup now **fails closed** (C3, AGENTS.md §0.3). "This
  room has no persona" still means today's behaviour, but if the persona lookup
  itself errors, the turn gets no tool reach: the ordinary tool definitions stay
  in the request so replayed tool history and the confirmation-resume path stay
  valid on every provider, but every call is refused before dispatch. The model
  is told as harness data that tools are unavailable because the room's settings
  could not be checked, and any tool call that still arrives gets that reason.
  A delegated run makes no tool call and ends with the same reason. The failure
  is logged once with the exception class only, and telemetry records it as
  `persona_lookup_failed`.
- A replayed tool call now marks an input value the record shortened, and says
  how long the call's value was, so the model no longer reads the record's cut
  as the content the call sent and tries to repair it (C1). Receipts keep their
  existing limits and are unchanged; restricted keys and secret patterns are
  still removed without a marker.
- Reminder delivery now claims through the shared cache (`cache.add`) instead of
  a direct Redis call. The claim works on LocMem and Redis and **fails closed**:
  a claim-store error skips the delivery instead of risking a duplicate. This is
  a behaviour change from the old fail-open Redis claim.
- Connector modules import their third-party SDKs (Twilio, `bs4`/`aiohttp`, the
  Amadeus client) where they are used, not at module import, so a boot with
  those capabilities off does less work.

- New Kazi identity, the "Lango" mark: a K whose upper arm is a gate a person
  lifts. It replaces the robot icon and the old mascot in the app, the chat, the
  docs site and the README, and comes with favicons, a web manifest and a round
  chat avatar. The kit, palette and usage rules are in `assets/brand/`. The app
  accent moves from `#D97757` to Murram (`#A83C1E`, with `#EF8460` for text on
  dark surfaces), and `claude-theme.css` is renamed `kazi-theme.css`. Kazi's
  reply badge now shows the Kazi avatar with the model's name, so the chat no
  longer loads model avatars from robohash.org.

- A turn now runs under **one work-token budget the model can see** (T-F3). The
  budget counts what the model generates plus the input it newly reads — the
  system prompt, tool list and history resent on every call are no longer
  charged, so a long conversation stops burning the budget just by being
  resent. It replaces the separate iteration, tool-call and shell-session caps
  as the thing that ends a normal turn, and nothing sizes it from the kind of
  task. The bound is configurable (`AGENT_TURN_TOKEN_BUDGET`, default 100,000,
  largest value `AGENT_TURN_TOKEN_BUDGET_MAX`, 500,000); the all-or-nothing
  "Enforce agent budget caps" switch is gone, and an install where it was off
  maps to the largest bound. The model is told what is left from its first call (the note rides on
  the new user message, so the cached system + tools prefix is untouched) and on
  every call after, and can end a turn with "I need more budget to finish" (the
  `request_more_budget` tool); the user grants more with a whole-message reply
  (**more budget**, a plain **yes**/**ok**, or **continue**/**go on**/**carry
  on**) and the work resumes where it stopped, without repeating a finished
  step. A whole-message **no** or **stop** ends the paused turn; any other
  message drops the paused work (the reply says so once) and starts a new turn.
  A turn that reaches the bound without the model asking keeps its state too:
  the harness note says plainly what ran and offers the same reply, and a grant
  resumes from where it stopped.
  Delegated runs get a share of what the parent has left, never more than the
  parent still has; what a delegated run spends is charged back to the parent
  turn, so a second delegation sees less and delegations cannot together
  outrun the bound, and a parent with too little left refuses to delegate
  rather than run on a fallback. A grant never raises the turn above
  `AGENT_TURN_TOKEN_BUDGET_MAX`; when the turn is already at that maximum and
  runs out again it ends for good, the harness note says so plainly and offers
  no further grant, and no state is kept to resume. Hard runaway
  backstops (10k iterations, 10k tool calls, a 30-minute wall clock) stay far
  above the bound, and the native web-search tool is rebuilt from the live
  daily allowance on every request so one turn cannot exceed the daily limit.
- The per-user hourly token quota now counts **work tokens** over a real
  rolling hour (T-F3b). It charges what the model generates plus the input it
  newly reads — the same unit as the turn budget — so a long conversation no
  longer consumes the hour just by resending its prompt, and usage ages out of
  the rolling hour even while a user keeps calling. The default limit rises to
  200,000, at least twice the default turn budget, so a user can finish one full
  default turn and start another within the hour. A blocked call is refused with
  a message that says the hourly limit was reached and roughly when capacity
  frees up; a turn blocked mid-way keeps its state, so the user can reply
  **continue** once it frees up and resume without redoing finished work — this
  resumption is **not** a budget grant, so it never raises the turn's budget or
  its extension count. Recordings are atomic, so concurrent calls from two rooms,
  parallel delegations or several worker processes are never dropped, and every
  usage bucket keeps a TTL so it ages out of the rolling hour. The check fails
  closed: if usage cannot be read, a call that needs the quota is refused. That
  now holds under the production cache too, where `REDIS_CACHE_IGNORE_EXCEPTIONS`
  (default on) makes a Redis outage read as an empty hour; the quota read
  surfaces the outage instead, while every other cache user keeps ignoring it.
  Replying **continue** while the hour is still full says it is still reached and
  keeps the paused turn, rather than claiming it freed.
  `LLM_TOKEN_QUOTA_ENABLED` and the staff/superuser exemption are unchanged.
- A turn is offered only the tools that can work for that user in that room. An
  action whose connector did not load is no longer offered: a connector skipped
  at boot (`TELEGRAM_BOT_TOKEN`, `SHELL_EXEC_TOKEN` unset, the IntaSend SDK not
  installed) drops its actions from the list instead of the model calling one
  that cannot run. An action outside the room persona's `tool_scope` is not
  offered either; the execution-time refusal stays as a second line. Nothing
  selects a tool from the words of the message. The prompt follows the tools:
  the shell "Where you are running" section rides with `run_command` only (and
  is its own prompt section, no longer part of "Conversation context"), and the
  memory/contact/reminder/voice guidance is sent only when its group is offered.
  `run_command` is described once, truly for the room's profile, and the model
  can ask for network access through its `network` parameter.
- Every connector now says whether it can serve, and one without a key,
  credentials or its library is not offered. Weather, GIF, currency, calendar
  (Calendly), WhatsApp and the email route (Gmail/Mailgun) join Telegram, the
  shell and IntaSend; the weather, GIF, currency and calendar connectors now
  declare their credentials as required, and WhatsApp, Mailgun and Gmail answer
  `validate_config()`. A connector that can only mock a send without
  credentials (Mailgun, WhatsApp) is offered only in `KAZI_DEMO_MODE`, so the
  canonical demo keeps working and a production install never offers a send
  that would only pretend. `get_skipped_connectors()` names each skipped
  connector and the actions it would own.
- With no search tool the prompt says only that the model has no web-search
  tool; it no longer says the environment has no network, which had made the
  model give up on a task one shell command could fetch. When `run_command` is
  offered, the shell section now states the network its active profile gives it
  (open: full; standard: none unless a command asks and is approved; locked:
  none).
- The Telegram actions and `generate_speech` now have capability gates
  (`allow_telegram`, `allow_voice`), so a user can turn either group off. Both
  default on, so an install already using them keeps them.
- The provider that answers a chat turn is the operator's choice, set with
  `LLM_DEFAULT_PROVIDER`. Adding a second provider's key no longer silently makes
  that provider the main model — the extra key only adds fallbacks and the models
  the per-room picker can offer. With the setting unset, the first configured
  provider in the order anthropic, deepseek, huggingface answers, and the boot
  log states which provider is the default.
- The harness no longer chooses a model from the message's words or length. A
  turn uses the room's chosen model when one is set, otherwise the default
  provider's own default model; a Claude model name is never sent to another
  provider.
- The LLM client reuses one `httpx.AsyncClient` per event loop instead of opening
  a new client for every call, and closes it on ASGI shutdown. The per-call
  timeout is unchanged.
- The volatile date and time line now sits after the static system text on every
  provider, not first. OpenAI-style providers cache the prompt prefix
  automatically, so the previous order defeated the cache on DeepSeek.
- A chat message is no longer refused because it contains a word such as
  "password", "secret" or "api key". It goes to the agent loop like any other
  turn, so "help me choose a strong password for my router" or "how do I create
  a superuser in Django" get a normal reply instead of a fixed refusal. The
  control that keeps secret *values* out is unchanged and is what protects: no
  secret is placed in the prompt, the tool list or the context, every tool
  result and the model's reply pass through `redact_sensitive_text` before the
  model sees them or they reach the room, and logs and telemetry carry no
  message text. New guard tests in
  `Backend/orchestration/test_secret_boundaries.py` pin each of those.
- A reply is sent to the room whole, as the model finished it, instead of being re-cut into 12-character pieces with a pause between them. The simulated typing effect is gone until real provider streaming lands, so a long reply appears at once a little sooner; the coordinator writes one stream telemetry line per turn instead of one per piece.
- A reply now keeps a record of the tool calls made during it — each call's name, its input (sanitised the way an action receipt's parameters are), its status, and the text the model was shown — together with the id of the user who started the turn and the reply in two parts: what the model wrote and what the harness wrote. The extra data lives inside the reply's existing encrypted payload; there is no migration, and a reply saved before this change builds as it always did.
- The model's next turn from that user is given the earlier calls in its native tool format (a `tool_use` block and its `tool_result`), instead of only the assistant's prose. In a shared room the records are replayed only into turns started by the same user; other members still see the reply's text and not someone else's tool output.
- Text the harness wrote — an approval question, a cancel notice, a receipts list, a failure notice — is no longer stored as the assistant's own words. It is replayed to the model as a bracketed `[Harness: ...]` note in a user message, and the prompt says who writes such a note.
- The agent prompt no longer limits how often the model may retry a call or forbids repeating one. It now says to read a tool error and fix it or ask, to call a failed tool again when the user asks, that the harness bounds repeated failures of the same call in a turn, and to describe only what happened in the turn. In an unsandboxed room it also says the model's part is to call the tool while the harness asks the user.
- The agent prompt no longer tells the model to ask the user in text before a high-risk action and to hold the tool call until they say yes. That rule contradicted the harness, which already pauses those actions and shows the user the exact call; the model asked once in text and the harness asked again. The prompt now says to call the tool and let the harness ask, and to ask first only when a detail is missing. Which actions pause is unchanged.
- Every chat message goes to the agent loop. The coordinator's older pipeline
  (planner, intent router, response synthesiser, cached confirmation and slot
  filling) is removed, so a turn can no longer be planned and acted on twice.
- The per-connection callbacks a turn sends are unchanged, but the coordinator
  no longer takes a plain-text conversation transcript. The consumer passes the
  structured history as before.
- A reminder counts its owner as online only while they have a chat connection
  open (within `PRESENCE_WINDOW_SECONDS` of its last beat). It used to count
  anyone who had opened or closed the chat in the last 15 minutes.

### Fixed

- A room's selected model is now stored on the room, so it survives a restart,
  a cache flush or a Redis eviction (C6). The database is the source of truth;
  a choice that only exists in the old `model_pref:{room_id}` cache key is
  carried over lazily on the next read. A read failure falls back to Auto and
  is logged once.
- A response whose stop reason the loop does not handle (a provider refusal,
  `pause_turn`, `stop_sequence`, ...) now ends the turn after a single model
  call. It used to re-send the same messages until the iteration cap and never
  answer. A refusal reads as the provider declining, not as an error of Kazi, and
  any text the model already wrote is kept.
- The search action no longer asks the language model to "search" and returns
  that prose as search results, which presented invented text as search output.
  With no real search backend registered it answers that it cannot search the web
  here; Claude's native web search is offered only on Anthropic.
- An identical shell command in one turn now runs again instead of answering with the earlier output as if it were fresh. Any other identical call still does not run a second time, but its result is labelled as the earlier one. The message when the harness stops retrying now says the call can be tried again in a new message.
- A turn the agent loop fails now ends with one error message ("Something went
  wrong on my side. Nothing further was run.") and one telemetry event instead
  of re-planning the same message through the removed pipeline.
- The assistant shows as online in a room when a model provider is configured,
  and offline when none is. It used to show as offline always, and was sent
  unread-message notifications like an absent person.
- Who is online in a room is tracked per connection. Closing one of two tabs no
  longer shows the user as offline, and a connection that never closed cleanly
  ages out instead of staying online for ever (and silencing that user's unread
  notifications for the room).
- Chat works in the lite profile with `DEBUG` off. Moderation buffering followed
  `DEBUG` and called Redis directly, so every message raised
  `NotImplementedError` and no reply was produced. It now follows
  `MODERATION_ENABLED` and, without Redis, skips the buffer with one warning
  instead of failing the turn.
- The in-process scheduler recycles stale database connections at both edges of
  each tick, the way Django's request cycle does, instead of leaving ORM
  connections open in its worker thread.

### Security

- A `password:`-style heading followed by a line break no longer redacts the
  next line. A key-value secret is now only redacted when its keyword,
  separator and value stay on one line, so a heading like `router password:`
  over a numbered list leaves the list intact. Same-line secrets (`password:
  hunter2`, `API_KEY = sk-...`, `client_secret:\tabc`) and `sk-`/`Bearer`
  tokens are still redacted. A secret written on the line after a bare
  `password:` (`password:\nhunter2`) is no longer caught by the key-value
  pattern; this is the accepted trade-off.
- An `open`-profile shell command no longer inherits the sidecar's environment, so values such as `DEEPSEEK_API_KEY`, `DJANGO_SECRET_KEY`, `ENCRYPTION_KEY` or `SHELL_EXEC_TOKEN` no longer reach it that way; the sidecar passes only a minimal allowlist (`PATH`, a home and temp directory, locale, and what `cmd.exe` needs), and a variable an operator added is dropped too. The `locked` profile's room workspace is mounted read-only again, so a command can read it but not create, change or delete anything in it. `open` still runs as the sidecar's operating-system user with that user's file access, so it can read any file that user can read, including `.env`: run an `open` sidecar as a separate user that cannot read the Kazi checkout, or do not enable `open`. (GHSA-ppxm-j4p7-9cw2)
- Payment, email and WhatsApp actions are now refused when a user's capability preferences cannot be read, both in workflow steps and in chat turns. A failed lookup — or a workflow step with no owner — turns those three gates off instead of allowing the action; search, travel, reminders and calendar keep working. In the same failure, a standing grant no longer decides for the user (their "always ask" choice could not be read, so the workflow asks), and a chat turn applies no learned approval shortcut. A preferences object handed to a workflow step is reused only when it carries all three of those gates; an empty or partial one is reloaded, and a gate that is still missing is denied.
- `/api/newreply/` requires a signed-in user with the reply model's permissions:
  `Api.view_kazireply` to list (`GET`, `HEAD`) and `Api.add_kazireply` to create.
  Before, anyone could list every stored reply without signing in, and any
  signed-in user could create one.
- The IntaSend webhook challenge is compared in constant time. The result is the
  same for every input.
- A turn whose replayed history contains output from an untrusted tool (the shell, a web search or a delegated run) now starts tainted, so a gated action it calls still asks the user. The room's taint cache key and lifetime are unchanged; the replay itself carries sanitised text only.
- An approval reply must be the whole message. A reply that starts with an
  approval word and then says something else ("ok, but use a different folder",
  "ok what does that do?") no longer runs a pending action; it cancels it and
  says so. A plain "no" cancels. A directive reply such as "stop for now"
  cancels the pending action instead of leaving it armed for a later "ok".
- A delegated run (`delegate_task`) follows the main loop's rules. An audited
  action a sub-agent executes writes an action receipt, the room's persona
  scope applies to it, and the cap on its tool calls is set by the harness: a
  `max_tool_calls` value in tool input is ignored and the granted cap cannot
  exceed the hard cap. A sub-agent that makes a web search is tainted for the
  rest of its run, and the search counts against the daily limit. A handoff's
  budget is clamped again when it runs, and its receipts are attributed to the
  user who requested it.
- An action called under an alias name (`run_shell`, `shell_command`, `email`,
  `remind` and the like) now writes its receipt under the canonical action, in
  the main loop as well. Before, these calls executed and left no receipt.
- The telemetry file and the server log no longer receive what a turn sent to
  its tools. The `agent_loop_done` transcript records each call's tool, status,
  the number of input keys and the input size, not the input values, and the
  tool router logs a failed provider call as a status code and a body size, not
  the response body. The nightly rollup therefore no longer learns named
  entities (city, email, phone number, amount) from tool inputs. Telemetry
  written before this change is not rewritten: run `python Backend/manage.py
  roll_telemetry`, then delete the rotated `orchestration-*.jsonl` files.

### Removed

- The unused workflow planner is gone. `workflow_planner.py` now only starts and runs an ad-hoc multi-step workflow for the agent loop's handoff (`execute_adhoc_workflow`); the request planner, its manager review and the reply synthesiser are removed, together with `manager_verifier.py` and `intent_parser.py`. The "Manager LLM fallback" switch is removed from the settings page; a stored `manager_llm_enabled` preference still loads but nothing reads it. The golden eval no longer supports the `expected_mode`, `expected_actions` and `expected_intent_action` scenario fields; the matching `_loop` scenarios keep that coverage.
- Four golden-eval scenarios that only carried planner checks are removed (`travel_email_results`, `hotel_search`, `weather_single`, `quota_status`); their `_loop` twins hold the checks. `run_golden_eval` now fails a scenario that has no `loop` block and no `expected_*` check, where it used to report a pass.

### Upgrade notes

- The Turn migration adds the `Message.turn` foreign key, which creates an
  index on `chatbot_message` (the largest chat table). On PostgreSQL this is a
  blocking index build: expect the table to be locked for writes while it runs.
  Apply the migration during low traffic. The migration strategy is unchanged
  (no concurrent index build); this note is the operational contract.
- A client that calls `/api/newreply/` now gets 403 unless its user has
  `Api.view_kazireply` (to list) or `Api.add_kazireply` (to create). Grant those
  permissions in the admin, or use a superuser. Nothing in this repository calls
  the endpoint.
- Presence is stored under new Redis keys (`presence:room:*`, `presence:user:*`)
  that expire by themselves. The old `online:chat_*` and `lastseen:*` keys are
  no longer read or written and never expire: delete them once every web
  process runs this version.

## [0.7.0] - 2026-10-04

The **teammate you can name** release. Workflows become versioned artifacts with
skills, routines and standing grants built on them; rooms get named personas; and
shell approvals follow the sandbox boundary, with untrusted output raising the bar.

### Added

**Versioned workflows** — definitions are versioned and every execution is bound
to the version it ran (#155), with a capability manifest and a code-computed
`capability_delta` between versions (#167).

**Skills and routines** — a promotion pipeline from repeated sessions to staged
skill drafts (#156), the routine contract with pause-on-absence (#204), a skill
lifecycle with a demote-only curator (#138), and a `save_skill` chat meta-tool
that writes staged skills and drafts. The routine test run ships as a Python API
(see `docs/add-a-workflow.md`); it has no chat or UI entry point yet.

**Standing grants, health and review** — standing grants scoped to version +
trigger + capability that lapse on drift and on failure spikes (#159), approval
telemetry rollups with rule-promotion candidates (#166), workflow health watches
with spike auto-pause and a weekly digest (#157), an alert when a Temporal
schedule silently skips fires, shadow replay over recorded inputs with
regression detection (#169), and a metric-citing reviewer agent gated by shadow
replay (#158). The reviewer is off by default: it runs only when
`LLM_REVIEWER_MODEL` names a model different from the authoring models.

**Personas** — agent personas with deterministic scope and ceiling bounds
(#203), managed from a dashboard with avatars, identity injection and admin
requests; `@admin` mentions that reach superusers and can open a persona request.

**Handoff runtime** — the record, budget caps and access re-check for internal
specialist handoffs (#137). Nothing in chat or the UI starts a handoff yet.

**Shell approvals at the sandbox boundary** — on the sandboxed profiles a
command with no network runs without asking, even in a tainted run, and only an
egress step asks. On the unsandboxed `open` profile every command asks once the
room is tainted, unless a human has armed a time-boxed, receipted autopilot
window by replying `autopilot`. Destructive commands always ask. Shell receipts
record why each command ran (`approval_basis`).

**Enforced shell egress** — behind `SHELL_EGRESS_PROXY` (default off), a network
command on the `standard` profile runs on its own isolated Docker network whose
only exit is a stock Squid that tunnels HTTPS to approved hosts and nothing
else. Hosts come from a built-in list, the operator allowlist, and per-room
grants created by the exact reply `allow host <name>` (expiring, receipted).

**Untrusted-context taint** — a run that has read untrusted output (shell, web
search, delegated work) moves external-write and credential-scoped actions up
one approval tier (#170). The taint holds for the whole room across turns for
`AGENT_TAINT_TTL_SECONDS` (default 900); a cache read error counts as tainted,
and sub-agents inherit and acquire it.

### Changed

- The assistant is renamed from Mathia to Kazi everywhere: the bot username and
  email, asset paths, and the chat wake word, which is now `@kazi`. The bot
  username is reserved.
- The `seed_mathia` management command is now `seed_kazi`.
- Compose database defaults are `kazi_user` / `kazi_db` (were `mathia_*`).
- New schedule- and webhook-triggered workflows must carry a `routine` block.
- Nine scheduled jobs are added and on by default: workflow candidate mining,
  the routine absence check, the skill curator, the grant expiry sweep, the
  approval telemetry rollup, the workflow and schedule health checks, the
  weekly health digest, and the weekly reviewer.
- The destructive-command tripwire covers Windows forms (`rmdir /s`, `del /s`,
  `format X:`, `Remove-Item -Recurse/-Force`).
- Credential-scoping contract 1.1 describes the enforced egress proxy.
- The v0.7 models are registered in the Django admin.

### Fixed

- A yes/no reply to an inline shell prompt is recognised; the command used to be
  proposed again indefinitely.
- Workflow reruns get fresh run ids.

### Security

- Skill management is staff-only, `@admin` has a cooldown, and persona approvals
  are atomic.
- Staged skill paths are basename-enforced and checked to stay inside the skills
  root.
- Grants lapse on failure spikes and are re-gated after a workflow is reactivated.
- The rename to Kazi cannot bind the assistant's identity to a person: the
  migration and `seed_kazi` stop if an existing `kazi` account has an owner.

### Upgrade notes

- **If a person's account is named `kazi`, the upgrade stops until it is
  renamed.** That username now belongs to the assistant. Migration `users.0018`
  and `seed_kazi` refuse to adopt an account that has a password, a login
  history or staff rights, because doing so would add that person to other
  users' rooms. Rename the account (start the container with
  `SKIP_MIGRATIONS=1` to get a shell), then run `migrate` again.
- Run `python Backend/manage.py migrate`. Twelve migrations are new
  (`workflows` 0007–0015, `orchestration` 0003, `users` 0018, `Api` 0002);
  `users.0018` and `Api.0002` rename the Mathia bot user and records to Kazi.
- Address the assistant as `@kazi`; `@mathia` no longer wakes it.
- Custom entrypoints and scripts must call `seed_kazi` instead of `seed_mathia`.
- On an existing database volume, pin `POSTGRES_USER`, `POSTGRES_DB` and
  `DATABASE_URL` to your current values; the compose defaults changed.
- Expect more shell prompts on the `open` profile: command output taints the
  room for 15 minutes, and every command asks during that time unless autopilot
  is armed. An allowlisted host no longer skips the prompt in a tainted run.
- Two of the new jobs can pause workflows. The hourly health check pauses an
  active workflow after `WORKFLOW_HEALTH_FAILURE_SPIKE` (3) failed runs within
  `WORKFLOW_HEALTH_WINDOW_HOURS` (24). The daily absence check asks an owner idle
  for `ROUTINE_ABSENCE_IDLE_DAYS` (14) whether schedule and webhook workflows
  should keep running, and pauses them after `ROUTINE_ABSENCE_PROMPT_WINDOW_DAYS`
  (3) without an answer.
- Enforced egress needs Docker Engine 28+. Run
  `python scripts/verify_shell_egress.py` on the sidecar host before setting
  `SHELL_EGRESS_PROXY=true`.

### Known limitations

- Handoffs and the routine test run have no chat or UI entry point. Until a test
  run is recorded through the Python API, approving a schedule or webhook
  workflow cannot save a standing rule for it.

## [0.6.0] - 2026-10-01

The **governed shell** release. Kazi gains one governed pair of hands — a
sandboxed, per-command shell with two-tier escalation — plus the learning
foundation (telemetry rollups, preference mining, the initiative ladder) that
lets it earn initiative one approval at a time. Typed sysops connectors are
retired: the shell is the reach story.

### Added

**Governed shell (`run_command`)** — the shell-exec sidecar with Docker and
local backends (#130), `run_command` behind a dynamic risk gate (#131), and:

- isolation profiles `open` / `standard` / `locked` with per-room overrides (#132);
- two-tier escalation — safe commands run silently, bounded commands prompt
  inline, destructive commands go to durable approval, out-of-envelope commands
  are denied (#133);
- per-command network on/off with a host allowlist (#134);
- persistent per-room workspace with tar snapshot and rollback (#135);
- a per-user shell profile preference and a raised shell-session tool-call cap (D9).

**Modality** — a provider-agnostic `generate_speech` TTS connector, per-channel
capability flags (`supports_voice`, `max_audio_bytes`), and a modality prompt
hint (#136).

**Learning foundation** — nightly telemetry rollups into entity facts and
derived watches (#153), approve/deny preference mining into learned overrides
(#152), and the initiative ladder: digest, proposals, and approved rules with a
receipt per run (#154).

**Governance and testing** — credential-scoping spec for the shell (#126), a
prompt-injection corpus extended with shell cases (#127), v0.6 success metrics
pinned as tests (#128), scenario packs with provider continuity fixtures (#171),
optional connector `preview()` effects on approval cards (#168), and the agent
governance harness (protected paths, boundary ratchet, CODEOWNERS mirror).

**Developer experience** — native dev in-memory/SQLite fallback when Redis is
unreachable, plus the hermetic test recipe for contributors.

### Changed

- Typed sysops connectors retired (#129); `run_command` is the reach story.
- Shell metrics reconciled: effective tier, per-command risk, audited runs.
- Reminder delivery: presence-based policy, atomic delivery claims, retry
  dedupe, and `urgent=email`.
- Mailgun EU endpoint support; travel search no longer caches empty/error results.
- LLM prompt caching no longer includes the system time in cache keys.

### Fixed

- Manual workflow runs queue when Temporal is down or disabled, with atomic run
  reservation and a dedupe window.
- Fresh-database rooms are AI-ready (`KAZI` provisioned; botless rooms
  self-heal).
- Idle WebSockets no longer flap on redis-py 8.x (channel-layer socket timeout).
- WhatsApp mock debug logging redacts phone number and body.

### Security

- CodeQL code-scanning findings resolved: path-injection guards on uploads and
  voice transcription, stack-trace exposure on workflow error responses, and
  log hygiene in the IntaSend webhook validator.
- Stack-trace hardening and credential-aware email routing across connectors.

### Docs

- New [v0.6 brief](docs/v0.6-brief.md) and [v0.6 roadmap](docs/v0.6-roadmap.md) —
  the shell-first Jarvis direction.

## [0.5.0] - 2026-09-08

The **operator + resilience release**. v0.4 built the human-gated runtime as a JSON
API + Django admin; v0.5 puts a real browser surface in front of it, gives users
control over the model that answers them, and hardens the runtime's reliability and
security posture end to end. The connector freeze held — the model catalog and
per-room model selector landed without adding a single vertical connector.

### Added

**Operator web UI** — the human-gated runtime now has a first-class browser surface:
- `workflows/ui_views.py` (mounted at `/workflows/`) — automations list, an operations
  **inbox** (pending approvals, failed/deferred runs, improvement suggestions), run
  history, and a per-run execution detail page with approve / reject / cancel / rerun
  forms and trigger pause/resume. It reuses the same runtime helpers as the JSON API,
  so approval, replay-safety, and cancellation semantics are identical across surfaces.
- A **notification center** at `/notifications/` — a server-rendered inbox for the
  unified notification pipeline, with All/Unread tabs, event-type filters, pagination,
  deep links into rooms and invoices, and mark-read / mark-all-read / dismiss actions.

**Model control**:
- **Model catalog** (`orchestration/model_catalog.py`) — a single frozen source of truth
  for the models the chatroom picker offers (DeepSeek, Claude, Llama) with tiers
  (`fast` / `high` / `vision`).
- **Explicit provider routing** — `LLMClient.create_message` / `stream_message` accept an
  explicit `provider` + `model`, bypassing the auto-fallback heuristic.
- **Per-room model selector** — a dropdown in the chatroom header plus
  `GET/POST /api/rooms/<id>/model/`, persisted as a per-room preference the agent loop
  reads every turn (`Auto` = smart routing).

**OrchestrationCoordinator** (`orchestration/coordinator.py`) — the routing facade that
owns everything after `@KAZI` routing: directives, pending confirmations, the agent
loop, planner, intent dispatch, and general chat. `chatbot/consumers.py` delegates to
it, shrinking the WebSocket consumer by ~900 lines.

**Durable agent-loop approvals** — high-risk tool calls paused inside the ReAct loop now
write a room-scoped `WorkflowApprovalRecord` (`kind=agent_loop`) so a pending
confirmation survives Redis eviction and is auditable in the ops inbox.

**Retry backoff + per-service circuit breaker** (`agent_loop.py`) — failed tool calls
retry with exponential backoff (capped at 300s); a service that fails 3 times in a row
trips a 60s circuit breaker so a flapping integration degrades instead of being hammered.

**Workflow runtime**:
- **Temporal Update API approvals** behind `WORKFLOW_APPROVALS_UPDATE_API` (default off,
  reversible) — typed approval delivery that fails loudly on an approval-id mismatch
  instead of a fire-and-forget signal.
- **`DatabaseScheduler`** + `sync_beat_schedule` — the Celery beat schedule is
  materialized into the DB idempotently, so runtime edits survive deploys.
- **Stuck-approval sweeper** — a beat job dead-letters approvals that outlive their
  max pending age (`WORKFLOW_APPROVAL_SWEEP_SECONDS`, batch + age tunables).
- **Adhoc workflow dedupe** — a DB-enforced idempotency key so a duplicate request can't
  start two runs.

**Reminders** — an **LLM-based time parser** with clarification support
(`chatbot/reminder_service.LLMTimeParser`) plus timezone-aware scheduling: the LLM
returns naive local times and the code deterministically attaches the user's timezone.
Ambiguous or already-passed times ask for clarification instead of guessing.

**Self-host DX**:
- **`.env.example`** plus a clean-clone onboarding path that works from `git clone`.
- **`ENCRYPTION_KEY`** — required in production, auto-generated and persisted in dev;
  rooms encrypted with a changed or lost key fail closed (WebSocket `403`).
- Stable dev `DJANGO_SECRET_KEY` persistence, a fail-fast entrypoint, and
  `CELERY_RESULT_BACKEND` honored from the environment.

**Dependency cycle detection** — a shared Kahn's-algorithm check
(`workflows/capabilities.find_dependency_cycle`) rejects `A→B→A` step cycles in both
the manager verifier and `validate_workflow_definition`.

**History compaction on by default** — `HISTORY_COMPACTION_ENABLED` now defaults to
enabled (opt-out), trimming the oldest turns to fit the context budget.

**Infra / CI**:
- Compiled, OS-independent `requirements.lock` (flat pin list) gating CI.
- Hermetic no-services test lane; coverage floor raised to 43%; bandit medium+low and a
  PEP8 blocking subset flipped on.
- MkDocs site + Read the Docs publishing (`mkdocs.yml`, `docs/` nav).

### Changed
- `mcp_router.py` renamed to `tool_router.py` (the old name is a one-cycle shim).
- `HISTORY_COMPACTION_ENABLED` default changed from `False` to `True`.
- Workflow step execution unified through the connector registry (workflow handoff
  routes through `execute_adhoc_workflow`).
- `chatbot/consumers.py` slimmed down; post-`@KAZI` routing moved to
  `OrchestrationCoordinator`.
- Minor dependency minimums bumped to match the compiled lock.

### Fixed
- **Concurrency race on pending approvals** — two rapid messages for the same
  (room, user) could overwrite a paused confirmation. Added a per-(room, user) asyncio
  lock plus a partial unique constraint on pending agent-loop approvals.
- **Anthropic model names leaking to the DeepSeek fallback** — the fallback now passes
  `model=None` so each provider resolves its own model instead of forwarding Claude names.
- **Mid-stream LLM fallback duplicating partial answers** — streaming now fails through
  once any chunk has been emitted rather than restarting on another provider.
- **Tool results poisoning user entity memory** — extracted tool output no longer bleeds
  into the entity memory the agent recalls.
- **Idle WebSocket flapping on redis-py 8.0.0** — fixed the socket-timeout handling.
- **Intent-path summary caching** — the intent route now caches conversation summaries
  (a `nonlocal` scoping bug previously skipped the cache on that path).
- **Workflow template param resolution** — `{{ previous_step.field }}` references resolve
  in workflow steps.
- **Reminder time parsing** — robust timezone handling and a hardened deterministic
  fallback parser.

### Security
- **Prompt-injection golden corpus** (`orchestration/eval/golden_scenarios.json`) with
  eval-runner enforcement, so injection regressions fail CI.
- **Agent budget caps** — install-level "Enforce agent budget caps" toggle (settings UI,
  default on) plus tighter sub-agent token/tool-call budgets with stop-reason reporting,
  and a hard backstop when caps are disabled.
- **Fail-closed capability lookups** — a capability-preference lookup error now blocks
  rather than silently allowing.
- **Append-only action receipts** — undo state cannot be resurrected after a receipt is
  written (MR-1).
- **Entry-point shadowing refused** — pip-installed connectors cannot shadow built-in
  action names; contract violations are recorded and surfaced (CR-3).
- **Stack-trace exposure closed** — exception details no longer leak in API responses,
  flash messages, or connector output.
- **Room-access cache fails closed** — membership changes invalidate the cache and
  unauthorized access dies on lookup.
- **Payments integrity** — explicit cent quantization, balanced-journal guards,
  per-tracking-id `DepositIntent`, and deposit callbacks rejected without an
  invoice/tracking id.

## [0.4.2] - 2026-08-16

### Added
- **DeepSeek LLM provider** (`orchestration/llm_client.py`): OpenAI-compatible
  tool-calling adapter so the agent loop runs unchanged on DeepSeek with tools
  preserved. Configure via `DEEPSEEK_API_KEY`, `DEEPSEEK_MODEL`, `DEEPSEEK_BASE_URL`;
  order via `LLM_PLANNER_PROVIDER` / `LLM_EXECUTOR_PROVIDER`.
- **Telegram Bot connector** (`connectors/telegram_bot_connector.py`): send text,
  media, inline keyboards, edit, delete, and health-check. Auto-discovered;
  requires `TELEGRAM_BOT_TOKEN`.
- **`remove_from_itinerary`**: end-to-end itinerary removal with fuzzy id/title
  resolution and real provider booking deep-links (`travel/booking_links.py`).
- **Skills system** (`orchestration/skill_registry.py` + `skills/`): drop-in
  `SKILL.md` instruction packs exposed via new `list_skills` / `load_skill`
  meta-tools. Filesystem-first, `staging → review → active` promotion gates,
  `SKILL_MAX_CHARS` cap, and `skill_loaded` telemetry.
- **Validated output repair** (`LLMClient.generate_json`): one-shot self-repair
  when LLM JSON is malformed or missing required fields; wired into the intent
  parser and workflow planner.
- **Output guardrails**: `security_policy.redact_sensitive_text` strips secrets
  and PII from tool results and replies; tool errors are clamped + flattened
  (`tool_executor._normalize_error`) so raw upstream bodies never re-enter LLM
  context (fail-plausible guard).
- **Context size cap** (`CONTEXT_PROMPT_MAX_CHARS`): `ContextManager.get_context_prompt`
  caps room context and emits a `context_truncated` telemetry event instead of
  silently overflowing the window.
- **Auto-compaction (opt-in)**: `HISTORY_COMPACTION_ENABLED` trims the oldest
  conversation turns to fit `HISTORY_MAX_CHARS` / `HISTORY_MAX_MESSAGES` in O(n),
  never drops the most recent message, and emits `context_compacted`.

### Fixed
- **Redis TTL bug**: `cache.incr` on fresh keys created counters without a TTL,
  so rate-limit and token-quota counters never expired. Switched to get-then-set
  with a fresh TTL in `llm_client`, `agent_loop`, and `mcp_router`.
- **Router startup resilience**: missing optional connector mappings now warn
  instead of raising, so an unset `TELEGRAM_BOT_TOKEN` no longer blocks boot.
- **Calendly self-heal**: re-fetches a missing user URI via `/users/me` and
  organization memberships instead of erroring.
- **Python 3.14 test compatibility**: `asyncio.get_event_loop()` → `asyncio.run()`
  in `orchestration/test_agentic.py`.

## [0.4.1] - 2026-05-08

Bug-fix release. Real-world QA against the running docker stack and
the user's `.env` surfaced four high-severity bugs in the v0.4.0
human-gated runtime. None were caught by the 37-test suite because
the unit tests stub the very layers where the bugs live. v0.4.1
closes all four, ships a runnable diagnostics script so future QA
catches regressions, and relaxes one v1.0 contract to honestly match
the connector reality.

### Fixed

- **Workflow executor now dispatches registry-only connectors**
  (Bug #1). `KAZI_DEMO_MODE=true` workflows that reference example
  connectors (e.g. `echo`) used to fail with `Unsupported workflow
  action: echo`. `Backend/workflows/activity_executors.py` now falls
  back to `connector_registry.discover_connectors()` for any
  catalog-absent action — restoring the M5-1 demo pack's actual
  end-to-end execution. The startup validator
  (`validate_executor_action_mappings`) is unchanged; the fallback
  runs only at dispatch time, only for actions that have routing but
  no catalog entry by design.
- **Replay-safety guard now honored end-to-end** (Bug #2). Two layers
  fixed:
  - `is_step_safe_to_replay` now respects explicit `safe_to_replay:
    false` step-level overrides. Previously only honored explicit
    `True`, silently ignoring `False` and falling through to
    action-level fallback.
  - `rerun_execution` HTTP view now reads the documented `from_step`
    (string) and `force` (bool) params from
    `docs/contracts/replay-safety.md`. Returns 400 on unsafe rerun
    unless `force: true` is passed; forced reruns are recorded in
    `trigger_data.replay_forced` + `trigger_data.replay_safety_bypass_reason`
    so the receipt + trace remain auditable. Legacy `from_failed_step`
    boolean stays supported.
  - `build_replay_request` signature extended with `from_step_id` +
    `force` kwargs while keeping the legacy boolean for back-compat.
- **`docker-compose.yml` no longer drops `.env` API keys** (Bug #3).
  The `environment:` block had `ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY}`
  and 6 similar lines that overrode `env_file: .env` with whatever
  the host shell had (usually empty). Removed; `env_file` now wins
  for those keys. Verified `MAILGUN_API_KEY`, `TWILIO_ACCOUNT_SID`,
  and the rest of the connector credentials now reach the container.

### Changed

- **Connector-execution contract relaxed to v1.1** (Bug #5). v1.0 said
  `data` was required, but 24/25 built-in connectors return result
  fields at the top level. v1.1 documents both shapes — envelope
  (recommended for new connectors) and legacy (current built-ins) —
  and the consumer-side fallback pattern. The contract now matches
  ground truth. v2.0 will narrow back to envelope-only and ship a
  connector migration. `CONNECTOR_EXECUTION_CONTRACT_VERSION` bumped
  from `"1.0"` to `"1.1"`.

### Added

- **`Backend/tests/v04_release_diagnostics.py`** — committed as a
  manual integration diagnostic. Run via
  `docker compose exec -T web python Backend/manage.py shell <
  Backend/tests/v04_release_diagnostics.py` to exercise every README
  claim against real APIs. Catches the kind of integration bug
  v0.4.1 patched, which the 37-test unit suite missed.
- **Four new regression tests** in `Backend/workflows/tests.py`
  (`ReplaySafetyRegressionTests`, `RerunEndpointReplaySafetyTests`)
  and one in the same file (`WorkflowExecutorRegistryFallbackTests`)
  pin all four fixes against future regressions.

### Known issues (deferred to v0.5)

- **Bug #6** — `manager_verifier.review_steps` reordering is
  substring-keyword-fragile. Reorders correctly for some prompts
  ("Find flights and email me the results") but not others ("Find
  hotels and email me the list"). Honest fix needs LLM-backed
  replanning or a much smarter heuristic; deferred to v0.5.
- **24-of-25-connector envelope migration**. v1.1 documents the
  legacy shape; v2.0 will require all connectors to wrap responses
  in `data`. Big surface, ships as v0.5.

## [0.4.0] - 2026-05-08

The **human-gated runtime cycle**. Workflows can now pause durably for
human approval, operators get a first-class API + Django admin surface
to drive runs (approve / reject / cancel / rerun / pause / resume), the
deferred-run watchdog dead-letters runs that wait too long, and a
canonical demo workflow pack runs the full
`request → workflow → approval → receipt → replay` loop with no real
API keys via `KAZI_DEMO_MODE=true`.

The cycle also collapsed the duplicate connector loading path (one
extension surface), landed five v1.0 stable runtime contracts under
`docs/contracts/`, promoted the eval harness to a documented surface
with a CI smoke test, shipped the `kazi_trace` CLI for debugging any
execution, reorganized the docs around five developer flows
(run / add-connector / add-workflow / operate / deploy), and tightened
the lint posture (E712/E722/E731 now blocking; cosmetic findings down
~80%).

A connector and domain-feature freeze was in effect for the cycle.
Both held — no new connectors, no new vertical features.

### Added

- **`docs/eval.md`** [v0.4 M4-1] — promotes the previously-loose golden
  scenario evaluator to a documented contributor surface. Covers
  scenario format, how to add new scenarios, how to run locally with /
  without an LLM, and how the CI job is wired.
- **CI eval smoke test** — `.github/workflows/main.yml` runs
  `python Backend/manage.py run_golden_eval` on every PR as an advisory
  job. Without `ANTHROPIC_API_KEY` configured, LLM-backed scenarios
  skip; the job still proves the harness wiring is healthy. Flip to
  blocking once planner-regression coverage matures.
- **Five workflow-organized docs pages** [v0.4 M5-4 + M5-5]:
  - `docs/run-locally.md` — boot in <10 minutes, no real API keys
  - `docs/add-a-connector.md` — one file plus one test
  - `docs/add-a-workflow.md` — author the JSON; let the runtime do
    the rest
  - `docs/operate-a-workflow.md` — approve, reject, rerun, replay
  - `docs/deploy-safely.md` — production checklist
  README's docs section is reorganized to surface these in order, with
  the existing component-oriented pages demoted to "reference
  material" below them.
- **`docs/contracts/`** [v0.4 M2-2] — five stable runtime contracts at
  v1.0: connector execution, tool schema, approval, execution detail,
  replay safety. Each carries a `Major.Minor` version, a documented
  shape, examples, common mistakes, and a "changes since" log. New
  contracts must be added with the runtime change that introduces
  them, not in a separate doc PR.
- **`validate_catalog_entry()`** in
  `Backend/orchestration/contracts.py` — runtime validator for the
  tool-schema contract. Wired into `connector_registry`: every
  catalog entry is checked at registration time; bad entries are
  skipped with a warning so a single typo does not break boot.
- **Contract version constants** in `contracts.py` for each contract
  (`CONNECTOR_EXECUTION_CONTRACT_VERSION`, etc.). Pin against these
  to declare what surface your code expects.
- **`Backend/orchestration/test_contracts.py`** — version-pin test +
  twelve validator cases (good entry, optional fields, every error
  branch).
- **`kazi_trace` management command** [v0.4 M4-2] —
  `python Backend/manage.py kazi_trace <execution_id>` renders a
  human-readable timeline for a single workflow execution: header
  (status, timing, result/failure summary), per-step status in
  declared order, every approval cycle (who decided, when, with what
  note), watchdog deferred-run history, receipt count. `--json` emits
  the same data as a parseable document for piping into other tools.
  Documented at `docs/trace.md`.
- **Top-level `examples/` directory** [v0.4 M5-3]. The canonical
  "copy this to start" connector lives at `examples/connectors/echo/` and
  is auto-discovered by the runtime when demo mode is on. No more
  hidden-behind-a-flag template buried inside `Backend/`.
- **`KAZI_DEMO_MODE` runtime flag** [v0.4 M5-2]. Setting
  `KAZI_DEMO_MODE=true` enables example connectors at boot, no real
  credentials required. A loud banner is logged so demo data is never
  confused with real data. See `docs/demo-mode.md`.
- **Demo workflow pack** [v0.4 M5-1] under
  `examples/workflows/follow_up_email/`. A two-step workflow that
  exercises the human-gated runtime end-to-end: step 1 runs
  automatically, step 2 pauses durably for human approval, and the
  replay-safety guard refuses to rerun the unsafe step without
  `force=true`. Uses the `echo` example connector so the loop runs
  with no real credentials when `KAZI_DEMO_MODE=true`.
- **`scripts/demo.sh`** — single-command driver that boots the stack
  in demo mode, migrates, seeds the demo user + workflow, and prints
  the curl commands needed to drive the human-gated loop.
- **`seed_demo_workflow` management command** — loads
  `examples/workflows/follow_up_email/workflow.json` into a
  `UserWorkflow` row. Idempotent.

### Changed

- **`Backend/orchestration/mcp_router.py`** [v0.4 M2-3 phase 1] —
  carries a deprecation note signaling the v0.5 file rename to
  `tool_router.py` (the "MCP" name predates Anthropic's now-standard
  Model Context Protocol) and the planned per-file extraction of the
  six inline connectors. No behavior change — runtime imports keep
  working. Agents and contributors should now expect `tool_router.py`
  as the canonical name in v0.5.
- **`AGENTS.md`** [v0.4 M5-6] — the "read this first" pointer no
  longer recommends `mcp_router.py` over `agent_loop.py`. Repo map
  updated to reflect the v0.4 shape (contracts/, examples/, scripts/,
  eval/, kazi_trace, seed_demo_workflow). New "Demo mode (recommended
  for AI agents exploring the repo)" entry in §3 promotes
  `bash scripts/demo.sh` as the boot command for first contact.
  Connector-add guidance now references the v0.4 contracts and the
  connector freeze.
- `Backend/orchestration/connectors/example_connector.py` removed; the
  echo connector now lives at `examples/connectors/echo/echo_connector.py`.
- `KAZI_ENABLE_EXAMPLE_CONNECTOR` is gone — `KAZI_DEMO_MODE` replaces it
  with a broader scope and a single flag for everything demo-related.
- **Lint posture tightened — phase 1 of M6-1**:
  - **Critical correctness set expanded** in
    `.github/workflows/main.yml`. Now blocks on `E712` (`== True`),
    `E722` (bare `except:`), `E731` (lambda assignment) in addition to
    the previous `E9 / F63 / F7 / F82 / F811 / F202` set. All real-bug
    findings under those rules are clean across `Backend/`.
  - **Whitespace / indentation cleanup** swept across the codebase via
    autopep8 (`W291 W292 W293 W391 W191 E101 E111 E117 E225 E231 E261
    E265 E301 E302 E305 E306 E114 E122 E127 E128 E129 E251 E203 E303`).
    Advisory PEP 8 findings dropped from ~2,461 to ~487 — a ~80%
    reduction. The remaining findings (E501 long lines, F401 unused
    imports, F841 unused locals, C901 complexity) need per-file
    judgement and are the focus of v0.5 phase 2.
  - **Real-bug fixes**: `temporal_integration.py` had two genuine
    Python correctness bugs surfaced by the broader scan — F821
    (undefined `exc` after the binding was cleared by Python's
    except-block scoping rules) and F823 (referenced-before-assignment
    on `runtime_state` shadowed by the inner closure). Both fixed.

### Planning

- **v0.4 brief and roadmap landed** as `docs/v0.4-brief.md` and
  `docs/v0.4-roadmap.md`. v0.4 is the *human-gated runtime cycle*:
  durable approval checkpoints, execution detail records on
  `WorkflowExecution`, operator controls (approve / reject / cancel /
  rerun / pause / resume), a deferred-run watchdog, and a demo
  workflow pack that runs the full
  `request → workflow → approval → receipt → replay` loop with no real
  API keys. A connector and domain-feature freeze is in effect for the
  duration of the cycle. Carryover from v0.3 (strict PEP 8,
  bandit-medium cleanup) is tracked under Milestone 6 of the roadmap.

## [0.3.0] - 2026-05-03

Repository hardening release. No runtime feature changes — focus is on making
the project safe to onboard contributors and AI coding agents onto.

### Added
- `AGENTS.md` at repo root: structured guide for AI coding agents
  (Claude Code, Codex CLI, Cursor, Cline, Aider, Copilot) covering project
  identity, repo map, setup, code style, common change patterns, testing,
  commit conventions, and security boundaries.
- CI runs against a real **Postgres 15** service and a **Redis 7** service —
  no longer SQLite-only. Tests now exercise the same database engine as
  production.
- CI build matrix across **Python 3.11 and 3.12**.
- Test coverage reporting via `coverage.py` with Codecov uploads on the
  primary Python version.
- Container release now publishes **SBOM** and **SLSA provenance**
  attestations and is signed with **cosign** (keyless via Sigstore OIDC).
- This `CHANGELOG.md` (Keep a Changelog format).

### Fixed
- Cross-cutting tests under `Backend/tests/` are now discovered by
  `manage.py test`. Previously, `Backend/tests/` was a loose folder, not
  a Django app, so `test_agentic.py`, `test_agentic_scenarios.py`, and the
  other public agentic tests were silently skipped in CI. Registered as
  the `tests` Django app.
- Updated `CONTRIBUTING.md` and the PR template to reference `AGENTS.md`
  instead of the orphan, git-ignored `agents.md`.
- Removed `agents.md` from `.gitignore` so the agent guide can actually be
  committed.
- **`chatbot/consumers.py` — `ChatConsumer.connect`/`schedule_idle_nudge_if_needed`**:
  the presence-broadcast block (steps 8–11: group_send presence_update,
  build presence snapshot, send snapshot to newly connected user) had been
  misplaced into `schedule_idle_nudge_if_needed`, where its references to
  `current_time`, `current_chat`, `redis`, and `key` were undefined. The
  function crashed on every successful idle-nudge schedule, and new
  connections never got a real-time presence snapshot. Moved the block
  back to `connect()` after `await self.accept()` where every variable
  resolves correctly.
- **`workflows/temporal_integration.py`** — the closure inside the
  `except Exception as exc:` handler referenced `exc` after Python had
  already cleared the binding. Captured the message into a stable
  `error_message` local before defining the closure.
- **`orchestration/connector_registry.py`** — removed an unused
  `_registered_catalog_entries` from a `global` declaration where it was
  never assigned (kept the legitimate use in `reset_registry`).
- Removed two stray `nonlocal summary_text_for_cache, should_cache_summary`
  declarations in `consumers.py` where the names were only read, never
  rebound.

### Operational notes
- Local Python 3.14 is not supported by all dependencies (e.g. some
  Twisted/Django stubs). The supported floor remains **3.11**, with 3.12
  validated in CI. Use the published Docker image or the supported floor
  for development.
- **Lint posture is two-tier**:
  1. *Critical correctness* (`E9,F63,F7,F82,F811,F202`) — strictly
     enforced in CI. Catches syntax errors, undefined names, redefined
     functions, and similar real bugs.
  2. *Full PEP 8* (whitespace, blank lines, line length, unused imports,
     complexity) — runs in CI as advisory only (`continue-on-error`).
  This reflects reality: a large existing codebase carries cosmetic
  drift. Tightening to strict-PEP-8 is a planned **v0.4** task; the
  `.flake8` config defines the per-file exclusions that will be ratcheted
  down over time. New code should target full PEP 8 even though CI
  doesn't fail on it yet.
- **Bandit posture is two-tier** (same shape):
  1. *High-severity* — strictly enforced in CI (`-lll`). Real exploit
     vectors fail the build.
  2. *Medium + Low* — runs in CI as advisory only. Mostly false-positive
     low-severity findings (hardcoded URLs flagged as passwords,
     try/except/pass patterns), plus some legitimate medium ones (e.g.
     `requests` calls without timeouts) that are queued for v0.4.

## [0.2.0] - 2026-04 to 2026-05

The full orchestration core was opened.

### Added
- **Full orchestration core open-sourced**: `workflow_planner.py`,
  `manager_verifier.py`, `agent_loop.py`, `tool_executor.py`,
  `action_catalog.py`, `security_policy.py`, `action_receipts.py`,
  `memory_state.py`, and the connector registry. No more gated stubs.
- Connector plugin API with auto-discovery — drop a `BaseConnector`
  subclass into `Backend/orchestration/connectors/` and it registers on
  startup. Pip-installable connectors via the `kazi.connectors` entry point
  are also auto-discovered.
- Sanitized public agentic test coverage in `Backend/tests/test_agentic.py`
  and `Backend/tests/test_agentic_scenarios.py`.
- Public-facing docs: `docs/quickstart.md`, `docs/architecture.md`,
  `docs/writing-a-connector.md`, `docs/connector-api-reference.md`.
- Public repository automation: CodeQL on cron, dependency review on PRs,
  dependabot for pip + GitHub Actions, signed container release on tags,
  issue forms (bug, feature, connector proposal), pull request template,
  `CONTRIBUTING.md`, `SECURITY.md`, `CODE_OF_CONDUCT.md`.
- README rewritten with concrete value proposition and usage examples.

### Changed
- Project rebranded from KAZI.OS to **Kazi** (Swahili for "work").
  Agent identity is configurable via `KAZI_AGENT_NAME` (default `Kazi`).

[Unreleased]: https://github.com/bedah-kym/kazi-core/compare/v0.7.0...HEAD
[0.7.0]: https://github.com/bedah-kym/kazi-core/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/bedah-kym/kazi-core/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/bedah-kym/kazi-core/compare/v0.4.2...v0.5.0
[0.4.2]: https://github.com/bedah-kym/kazi-core/releases/tag/v0.4.2
[0.4.1]: https://github.com/bedah-kym/kazi-core/releases/tag/v0.4.1
[0.4.0]: https://github.com/bedah-kym/kazi-core/releases/tag/v0.4.0
[0.3.0]: https://github.com/bedah-kym/kazi-core/releases/tag/v0.3.0
[0.2.0]: https://github.com/bedah-kym/kazi-core/releases/tag/v0.2.0
