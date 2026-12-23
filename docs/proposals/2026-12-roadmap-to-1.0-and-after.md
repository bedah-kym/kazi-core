# Proposal: the road to 1.0, and what comes after it

**Date:** 2026-12-19. **Status:** the six choices in §1 are decided by Bedan (2026-12-19). Everything else is the lead's
proposal. The v0.9, v0.10 and v1.0 milestones exist on GitHub, and the missing v0.8 issues are filed.

**Sources**
- Bedan's decisions, 2026-12-19, on attribution and safe AI use.
- The three Dec 6 reports ("Kazi Core endgame pitch", "Artifacts & Workspace", "Beyond Office"): **the PDFs were not
  available.** This uses Bedan's summary and two pages made from the reports. Re-check §3 and §5 when the PDFs arrive.
- Sub-agent threads: the mockup (only its approval-pause screen was opened) and the spec (read in full), both on #398.
- GitHub and vendor pages, read 2026-12-19.

**Rules (Bedan):** the 0.8 personas stand. Individuals and small self-hosters first, then scale. All of this is post-1.0,
except nuggets that help self-hosters now without bloating the releases before 1.0.

## 1. Decided (Bedan, 2026-12-19)

| # | Decision |
|---|---|
| 1 | Nuggets N1 to N4 go before 1.0, placed as in §2 |
| 2 | v0.9 splits. **v0.9:** setup, the dev loop, Telegram, the coach. **v0.10:** the frontend redesign, N3, and #398 |
| 3 | v0.8 is trimmed: T-F7 (money caps), T-C4 (workflow hands in chat), F-80 (search index), #398 and #400 move out |
| 4 | "Unknown means confidential" applies only once a local model is set up |
| 5 | On a one-person install, "two sign-offs" means the owner's sign-off plus a 24-hour wait, recorded as one person |
| 6 | **UI ships with its backend** (Bedan, 2026-12-22; replaces the split by kind of 2026-12-19). Each feature gets its final UI in the same phase as its backend, and nothing gets UI before its backend exists. Chat is first, in v0.8. The rest of the redesign stays in v0.10 |

**Where the trimmed items land (lead's proposal):** #398 goes to v0.10 by decision 2. F-80 joins it there, because the search
screens need it. T-F7, T-C4 and #400 go to v0.9. Only searching old message text (FU-43) waits for that index. "What did I
decline last month?" doesn't: the approval records already hold the action, outcome and date, so the v0.9 lookup tool
(§2) answers it. The coach and earned permissions don't need F-80 either; they read their own tables and the approval
records.

## 2. Nuggets before 1.0

| ID | Nugget | Why a self-hoster wants it | Release | Seeds |
|---|---|---|---|---|
| N1 | **Origin record on each artifact version.** T-G3 needs a table and append-only versions anyway. Add: made by (person, Kazi, or which sub-agent), turn, the model that actually answered, source tool calls, SHA-256 of the bytes | "Which model made this, and from what?" | v0.8, in T-G3's first migration | Attribution, registry |
| N1b | **"Did Kazi make this file?"** Drop a file in; get the matching version or "no match, unknown" | Finds the record for a file that left Kazi | v0.9 | Fingerprint lookup |
| N2 | **"Keep this room local".** A room switch: only the local provider may be used | Private work on your own box, cheap cloud elsewhere | v0.9, after setup step 28 | Routing by data class |
| N3 | **Draft, then approve.** Kazi's edit is a new version; the approved one moves only when the user says so. Text diff and restore | Kazi can't overwrite your good copy | v0.10, with the artifact cards | Review and merge |
| N4 | **Agent commits name their record** (model, task, approver, as Git trailers). Dependency, CI, auth and secret changes wait for a person | The dev loop needs it from day one | v0.9, with setup steps 25–26 | Signed commits, held changes |

**Rules they must keep**
- **N1:** deleting a room or turn must not silently delete the record. Today `TurnToolCall` cascades from `Turn`, and
  `ActionReceipt` from the user, so N1 can't rely on those links alone.
- **N1b:** matches exact bytes only. Re-saving a file breaks the match, and the page says so. No match is never reported as
  "made by a human".
- **N2:** fails closed. If the local model is down, the turn says so; it never falls back to the cloud. The rule also covers
  transcription, native web search, the reviewer and sub-agents.
- **N3:** approval is a button on the artifact, not a new yes-prompt during a turn.

**Also in v0.9 (Bedan, 2026-12-19): look up past approvals and actions.** A small read-only tool, built with FU-16
("recent actions"), over the approval records and action receipts. It filters by date, tool and outcome, and returns only
the asking user's own rows. Results are capped, and every answer says which period it covers and whether rows were left
out, so a partial list is never passed off as everything. It needs no word index. The tool catalog is a protected file,
so it needs a plan first.

N1 covers whole files. Per-passage labels need an editor that sees typing and pasting, so they come after 1.0.

## 3. Where every piece fits

### The attribution decisions

| Piece | Fits | Notes |
|---|---|---|
| Per-passage attribution | J1 | "Typed" and "pasted" are reported by the browser. The record means "entered in Kazi's editor", not proof of a human |
| Export fingerprints | N1b, then J1 per passage | |
| Signed, hash-chained log | J2 | After the security claims audit (T-H10) |
| Hardware keys, outside timestamp | J2, optional | A solo install starts with a software key, and says what that doesn't prove |
| Split retention | Designed in J1, built in J2 | A plain hash of a short passage can be guessed. Use a keyed hash, and delete the key with the content |
| Taint tracking | Mostly exists; reviewed in T-H10 and the coach work | No new system |
| Task scope check | J3 | Persona scope (#319) is the start |
| Routing by data class | N2, then J3 | Decision 4 |
| Source checks with a receipt | J3 | The idea of #220 and #221, applied to documents |
| Signed agent commits, held changes | N4; signatures in J2 | |
| Guard is plain code, AI only advises | Already the rule (S6, S7) | |
| Two sign-offs on guard changes | One-person form (decision 5) with N4; two named people in J5 | |
| Expiring grants | Exist today | Standing grants can already expire, and lapse when the workflow changes. Not organisation-only |
| Misuse recorded, never-list, oversight, break-glass, red team | J5 | Organisations only |

### The three reports (from summaries)

| Piece | Fits | Notes |
|---|---|---|
| Personal engineering environment, one owner | v0.9 and v0.10 | Mostly planned already |
| Artifact registry | T-G3 + N1 | One table, not a new service |
| Sandboxed app preview | T-G3 for one file with no network; J4 for built apps | T-G3's separate-origin rule stands |
| Agent edits as drafts, compare, merge | N3 for text; J4 for sheets and boards | |
| Project home | J4 | Room groups (F-47) cover part of it |
| Office, whiteboard and notebook editing | J4, one at a time | Until then, files are made in the sandbox and downloaded |

### Sub-agent threads (#398), v0.10

They need the shell, the chat layout (F-40), the turn renderer (F-41) and the approval card (F-44). File the screens as F-49.
Voice approvals come after F-89. Settle three things in the plan first:
1. **A waiting sub outlives its turn.** The spec lets a sub wait 24 hours while Kazi sums up. v0.8 gives a turn one terminal
   outcome, so the waiting request needs its own saved record (T-D4's durable pauses), not an open turn.
2. **"Allow for this session"** should reuse standing grants, not add a second permission store (lead's note on #398).
3. **Opening a web page** is shown asking for approval in the mockup. Reads don't need a new prompt; check this against
   today's policy before building it.

### Plans (today's travel module), v0.10

Bedan's direction, 2026-12-23: the AI finds, Kazi remembers and counts. No booking, no payments and no travel company
contracts. Before adding a part, ask whether a smarter model next year would make it useless. If so, leave it to the model.

| Part | What it does |
|---|---|
| Saved list | Events, films, books, music and places in one list. Each has a source link, the date it was last checked, "want / doing / done" and your rating. Unknown details stay blank |
| Plans | Items from the list with a date, who is coming, and a budget: planned against spent, added up in code. Clashing dates are shown |
| Visits | Where you went, how often and what you spent. Only the owner's own visits, which they can see, correct and delete. Public reviews are kept with their links |
| Entertainment persona | Knows your taste from your ratings and suggests a few things, never a feed. It can ask the social media persona for buzz, and sends the question, not your history |

**Rules it must keep**
- A post is a claim. An event stays "not confirmed" until a second source or the user confirms it.
- Text from a post or page is data, never an instruction.
- The list takes items from anywhere, a pasted link included, so it is useful before any persona can browse social media.

**Order**
1. v0.8, Phase 6: the travel cleanup (#422) removes the dead searches and the pretend booking, and makes the trip tools honest.
2. The module and its final screen (F-54) ship together, by decision 6.
3. The persona comes last. It needs a persona that can pass a task to another (#319), and web access. Neither has a release yet.
   If they are late, the module ships without it.

Not estimated yet, and not counted in §7.

### After 1.0, in order (lead's proposal)

| Stage | What | Done when |
|---|---|---|
| J1 | Per-passage attribution in a text editor, tried on Bedan's own work first | A month of real documents, every passage labelled or "unknown" |
| J2 | Tamper-evident log: chain, keys, optional timestamp, split retention | A test catches any edited or deleted entry |
| J3 | Data labels, task scope, source-check receipts | A confidential source can't reach a cloud model by any path |
| J4 | Workspace: one editing engine, then the next | Bedan uses it weekly instead of another tool |
| J5 | Organisation mode | A real organisation asks. Kenya's Data Protection Act 2019 is researched first |

## 4. Nothing here changes

The personas, the turn record, "no AI judge", "no new approval prompts", and T-G3's separate origin for artifacts.

## 5. Engines, checked against first-party sources

| Engine | Checked | For Kazi |
|---|---|---|
| Univer | Core is Apache-2.0. Collaboration, history and Office import/export are separately licensed and commercial; the freemium version has watermarks and limits ([README](https://github.com/dream-num/univer)) | The free part doesn't open or save .xlsx by itself |
| ONLYOFFICE Docs Community | AGPL v3; asks for 4 GB RAM and 40 GB disk ([install](https://helpcenter.onlyoffice.com/docs/installation/docs-community-install-docker.aspx)). The Automation API is paid ([docs](https://api.onlyoffice.com/docs/docs-api/usage-api/automation-api/)) | Too heavy for a small VPS. At most an optional add-on |
| Open Artifacts (`openartifactsai`) | Apache-2.0, Node 22.18+, created 2026-11-17, nearly all commits by one person ([repo](https://github.com/openartifactsai/open-artifacts)) | Learn from it; too young to depend on. Several projects share the name, so confirm which one the report means |
| Excalidraw, React Flow | Both MIT, both need React ([Excalidraw](https://github.com/excalidraw/excalidraw), [React Flow](https://github.com/xyflow/xyflow)) | Break the redesign's "no framework" rule unless shipped prebuilt inside the sandboxed frame |
| Tiptap | Core is MIT and needs no framework ([README](https://github.com/ueberdosis/tiptap)). Collaboration, comments and version history are listed as paid ([docs](https://tiptap.dev/docs)) | Likely editor for J1; Kazi keeps its own history |
| marimo | Apache-2.0. Its sandbox isolates packages, not files or network ([docs](https://docs.marimo.io/guides/package_management/sandboxes/)). Can run in the browser, 2 GB limit ([docs](https://docs.marimo.io/guides/wasm/)) | Never run server-side outside Kazi's sandbox |
| C2PA | The 2.5 contents list PDF (A.4) and unstructured text (A.8) ([spec](https://spec.c2pa.org/specifications/specifications/2.5/specs/C2PA_Specification.html)); those sections weren't read | Read them before J2 invents an export format |

No engine was run. Not checked: the reports' own claims, Univer's prices, ONLYOFFICE Community's connection limit.
**Recommendation:** pick no engine before 1.0. Trial ONLYOFFICE and Univer on real files when J4 starts.

## 6. Issue counts

| Release | Issues on GitHub, 2026-12-19 | Planned but not filed |
|---|---|---|
| v0.8 | **50 open** (49 plus epic #227); 9 closed | Some setup steps, which sit under #382, and the final screens that come with each feature |
| v0.9 | **3 open** (#382, #400, #401) | Dev loop, Telegram bridge, about 11 coach PRs, N1b, N2, N4, the lookup tool (FU-16), T-F7 and T-C4 |
| v0.10 | **1 open** (#398) | The redesign without the chat pieces, which moved to v0.8 on 2026-12-22, N3, F-49, F-80, and Plans (added 2026-12-23) |
| v1.0 | **0** | Undefined until T-H11 (#429) |

Issue counts are not effort: one issue can take one PR or twenty.

## 7. Timeline range

**Pace.** Dec 16–18 had **8** merges, not 7: #391, #392, #395, #396, #397, #399, #405, #408. Three days is too short to plan
from. Counting code PRs only: about 11 a week over the last four weeks, about 10 over the last 14, and 5 in the slowest
stretch (Oct 26 to Nov 29).

**Work left** is the lead's estimate, not a measurement. It was made before decision 6, and hasn't been redone since.

| Release | PRs left (baseline, before decision 6) | Likely finish (baseline) | Confidence |
|---|---|---|---|
| v0.8, trimmed | 76–116 (86–132 before the trim) | Mid Feb to end Mar 2027 | Medium-low |
| v0.9 | 35–55 | Mid Mar to mid May 2027 | Low |
| v0.10 | 49–74 | Mid Apr to mid Jul 2027 | Low |
| v1.0 | 30–60, a placeholder | May to Aug 2027 | Very low until T-H11 defines it |

**Changed 2026-12-22 by decision 6 (rough, not measured).** About 20 to 28 PRs move from v0.10 to v0.8: 15 to 20 for chat now,
and 5 to 8 later with their backend items. That is about 2 to 3 more weeks for v0.8, taken off v0.10. The total is unchanged. Read the
table's v0.8 and v0.10 rows with that shift; the finish dates have not been recalculated.

"Likely" assumes 8.5 to 10 code PRs a week, one release after another, with no long breaks. At the slowest pace, v0.8 alone
runs to about the end of May.

## 8. Still open

1. Add the three PDFs, then re-check §3 and §5.
2. Define v1.0 (T-H11, #429) early. No date after v0.10 means much without it.
