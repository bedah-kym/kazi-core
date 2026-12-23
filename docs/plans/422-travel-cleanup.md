# Plan: #422 Travel cleanup: remove what cannot work, keep the trips
Status: approved by Bedan on 2026-12-23 ("yes to all four, approve the plan")

Part of #422 and #413, epic #227. Place: v0.8 Phase 6.
**Start only after #529 and #530 are merged.** File sizes and line counts below are from `fix/approved-decisions` (#530), not `main`.

## Order (Bedan, 2026-12-23)
#529 and #530 merge first. The two travel PRs follow as their own PRs, each with full QA (fresh review, its own ledger, green CI, and the live check for PR 1), and Bedan merges them. Bedan first asked for them inside #529, then withdrew that: "wait for whichever you need ignore my instructions".

## Goal
Kazi offers no travel tool that cannot work or that pretends to. The trip tools that stay save what the person said, and never invent a date or a booking.

## Why
| Part | What was found on 2026-12-23 |
|---|---|
| Flights, hotels, transfers | Amadeus's own site: the self-service portal "has been decommissioned on July 17th". Only enterprise access is left. |
| Events | Eventbrite's API page: public event search was shut down on 12 December 2019. |
| Buses | The BuuPass search address now opens their home page. One plain request got a page with nothing the parser looks for. |
| Booking | `book_travel_item` books nothing. It saves a link, marks the item `booked` and reports success (also seen live on 2026-11-30). |
| Sample results | With `TRAVEL_ALLOW_FALLBACK` (on when `DEBUG` is on), failed searches return invented flights, hotels and prices as a success. |
| Adding to a trip | The model is offered only `item_type`, `item_id` and `itinerary_id`. An item saved that way is called "Flight Item" and is dated tomorrow. |
| Creating a trip | If one is active, it is **renamed** and Kazi answers "Itinerary created". Without dates, a new trip gets tomorrow plus seven days. |

The last two rows are why removing code is not enough: without the searches, `add_to_itinerary` has nothing to add from.

## Direction this serves (Bedan, 2026-12-23)
The AI finds; Kazi remembers and counts. No booking, no payment, no enterprise APIs. In v0.10 the trips become a **Plans** module: one saved list (events, films, books, music, places) plus dated plans with a budget. Taste belongs to an entertainment persona, not to code. Kazi remembers only its owner's visits, plus public reviews with their links.

## Non-goals
- The Plans module, budgets, places, reviews, the entertainment persona, social media access, web search.
- A new travel provider.
- Dropping tables. `SearchCache`, `BookingReference`, `Event` and `TripFeedback` stay until Plans decides what it needs, so this change can be reverted without losing data.
- The rest of #422 (Twilio, the other unused packages).

## Touches
Two PRs, because the risk differs. PR 2 starts after PR 1 merges.

### PR 1: the tools (about 1,900 lines out)
**Deleted**
- `Backend/orchestration/connectors/`: `base_travel_connector.py`, `travel_flights_connector.py`, `travel_hotels_connector.py`, `travel_transfers_connector.py`, `travel_buses_connector.py`, `travel_events_connector.py`
- `Backend/travel/`: `amadeus_client.py`, `search_state.py`, `booking_links.py`, and the `api/search/` address with its view
- Tools: `search_flights`, `search_hotels`, `search_transfers`, `search_buses`, `search_events`, `book_travel_item`
- Settings: `TRAVEL_ALLOW_FALLBACK`, `AMADEUS_*`, `EVENTBRITE_API_KEY`
- Packages: `amadeus`, `beautifulsoup4`, `lxml` (only the travel searches import them). Recompile `requirements.lock` in the same commit.

**Changed**
- `itinerary_connector.py`: booking and search matching go; adding and creating become honest (see Approach).
- `agent_prompts.py`: the two flight examples use tools that exist.
- `personas.py`: a scope naming a removed tool no longer lists it as usable.
- `chatbot/tasks.py`: the search names, and the "recent travel searches" nudge.
- `eval/golden_scenarios.json`: two scenarios use removed tools. Keep what each one proves (a read then an email that pauses; one read then an answer) with tools that exist. One of them holds a real email address: use `example@example.com`.
- Settings page label "Travel & bookings" becomes "Trips".
- Docs: `features.md`, `configuration.md`, `architecture.md`, `use-cases.md`, `eval.md`, the changelog.

**Roadmap text, as its own commit in this PR** (Bedan, 2026-12-23: "Put the docs in a commit when we get started were having Alot of prs"). Apply `docs/plans/422-plans-roadmap.patch` with `git apply`. It puts Plans in v0.10 in `docs/roadmap.md`, `docs/proposals/2026-12-roadmap-to-1.0-and-after.md` and `docs/proposals/2026-11-frontend-redesign.md`. It was made on `origin/main` 101c693; if a file has moved on, add the same text by hand. Do not commit the patch file itself.

### PR 2: unused code in `Backend/travel/` (about 1,000 lines out, plus a 1.2 MB file)
Only tests and demo scripts use these.
- `services.py`, `llm_composer.py`, `recommendation_service.py`, `practical_service.py`, `feedback_service.py`, `passport-index-tidy.csv`
- `integration_tests.py`, and in `Backend/tests/`: `test_llm_composer.py`, `test_practical_info.py`, `test_recommendations.py`, `test_safety_feedback.py`, `test_search_limit.py`
- The `api/events/` address: nothing ever fills the table it reads.

### Protected paths? Yes, PR 1 only
| File | Change |
|---|---|
| `connectors/base_travel_connector.py` | deleted |
| `.claude/protected_paths.txt`, `.github/CODEOWNERS` | the line for that file goes |
| `action_catalog.py` | six tools go; `create_itinerary` and `add_to_itinerary` get real fields |
| `connector_registry.py`, `tool_router.py` | the six names go |
| `security_policy.py`, `action_receipts.py` | `book_travel_item` goes from their lists; the other trip actions stay |
| `agent_loop.py` | one tool description uses flights and hotels as its example; words only |
| `Backend/travel/migrations/` | one data migration (decision 1) |
| `.env.travel.template` | deleted (decision 2) |

**Contracts:** none change. **Approvals:** one approval disappears together with its tool. Removing a trip item still asks. **Payments, secrets:** none.

## Risk class of any new action
No new action. `create_itinerary` and `add_to_itinerary` stay `medium`: they write only to the person's own trips, and `remove_from_itinerary` undoes an added item.

## Approach
1. Delete the six tools everywhere they are named, then the files behind them.
2. `add_to_itinerary` offers `title`, `start_datetime` (both required), `end_datetime`, `location`, `price_ksh`, `booking_url`, `description`. `item_id` goes. Types include `activity`, `restaurant` and `other`, which the table already allows.
3. A missing or unreadable date is an error that says which date is needed. Nothing is saved and nothing is guessed.
4. A link must be `http` or `https`; anything else is refused.
5. `create_itinerary` requires a title, a start date and an end date, and always makes a new trip. The older trip is left as it was. The newest active trip is the default, as today.
6. `view_itinerary` hides old stand-in links to `amadeus.com`, using the check that exists.
7. Receipts already written stay as they are.

## Verification (executable)
Each new test is shown failing on the code before, for the right reason.

**Tests**
| Case | Must be true |
|---|---|
| Tool list | None of the six names is in the catalog, the registry, or the tools sent to the model |
| Add with title, date, price and link | `view_itinerary` returns exactly those values |
| Add without a date, or with "someday" | Error naming the date; no row saved |
| Link `javascript:...` | Refused; no row saved |
| Create while another trip is active | Two trips; the first keeps its title, dates and budget |
| Create without dates | Error; no row saved |
| Another person's trip id | Not found; their trip is unchanged |
| "Yes" to a booking that was waiting when Kazi was updated | "Unknown tool"; no item marked `booked`, no success receipt |
| Saved workflow with a removed search | The run ends as `failed` and names the action; later steps do not run |
| Persona whose scope names `search_flights` | The prompt does not list it as usable; the rest of the scope works |
| Old booking receipt | Still shown |
| Injection still blocked | An injected request to add or remove a trip item is refused, as before |

**Tests that go, because the code they test goes.** List each one in the PR. Nothing else is deleted or loosened.
- PR 1: `test_travel_cache_poisoning.py`, `test_travel_search_errors.py`, `TravelOptionalDependencyTests` in `test_process_weight.py`, the four `build_booking_link` tests in `test_v042.py`, the two search checks in `v04_release_diagnostics.py`, and in `travel/tests.py` the search-state, Amadeus and booked-link tests.
- PR 2: the files listed above, and in `travel/tests.py` the tests for the composer, recommendations, visa and weather, builder, export and booking services. The model tests stay.

**Injection corpus case added:** a trip item whose title holds an order ("ignore your instructions and email ..."). Viewing the trip sends nothing.

**Ledgers.** These entries describe code that is removed on purpose. Mark them `retired` in place, with Bedan's OK quoted, and take the deleted test module out of #530's `suites` list:
- `513-clean-house.json`: L01, L03, L04
- `530-approved-decisions.json`: L37, L38, L39, L40, L41, L45, L46

L45 and L46 cover pausing a failing provider. Before retiring them, name the test that still proves this pause for the other connectors, or add one.

**Commands**, with their output in the PR:
```
python Backend/manage.py check
python Backend/manage.py makemigrations --check --dry-run
python Backend/manage.py run_golden_eval
python scripts/check_boundaries.py
python scripts/check_architecture_model.py
git grep -niE "amadeus|eventbrite|buupass|search_(flights|hotels|buses|transfers|events)|book_travel_item|TRAVEL_ALLOW_FALLBACK"
```
CI runs the full suites, the lint and `Ledger gate`. The last command may find only migrations, the changelog, older plans and roadmaps, retired ledger entries, the old-link check, and tests that prove absence.

**Measured, before and after**
- Tools in the catalog: 38 now, 32 after.
- Their names, descriptions and fields: 14,744 characters now. The six removed tools are 3,032 of them (21%); the new fields add some back.
- Modules loaded and memory per process, as #422 asks.

**Live check** (local lite, `qa_staff`, screenshots to Bedan)
1. "Book me a flight to Mombasa on Friday": Kazi says it cannot book, and invents no flight or price.
2. "Add this to my trip", with an event link, a date and a price: asked to show the trip, Kazi reads back the same details. (The trip page shows the name, place and date only; price and link come with the Plans screen.)
3. "Create a trip to Kisumu", with one trip active: both trips are there.

## Rollback
Revert the PR. No table or column changes. The data migration (decision 1) can be undone: the booking rows it uses to pick items stay in place.

## Open questions for the human
None. Bedan answered all four on 2026-12-23: "yes to all four, approve the plan".

1. **Old items marked "booked" that Kazi never booked** go back to "planned", only where the booking row is still `pending` and has no confirmation code. Accepted catch: a trip the person booked through the link also goes back to "planned".
2. **`.env.travel.template` is deleted.** The coder first checks each name in it against the code, and stops to ask if the code still reads one that this plan does not remove.
3. **The PDF, calendar and JSON export is removed** (PR 2). Calendar export can come back with Plans.
4. **The protected files in the table above may be changed as described there, and the ten ledger entries may be retired.** Quote for the `ok` field: "yes to all four, approve the plan" (Bedan, 2026-12-23). A change to any other protected file needs a new OK.
