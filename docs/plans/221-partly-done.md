# Plan: #221 a turn ends as its record says (second of two parts)
Status: approved by Bedan on 2027-01-01. The contract and the agent loop change only after an "Apply" of their own.

## Goal
When a save or a send in a turn did not land, the reply stays and the turn ends as "partly done", with a line for what did not go through. The record decides it, never Kazi's words.

## Non-goals
- No reading of Kazi's reply, no second model and no new question to the person.
- How a call is checked does not change (`effects.py`).
- Not caught: a wrong word about an earlier turn. The turn that says it made no call, so there is nothing to compare.

## The rule (`orchestration/endings.py`)
| A call that did not land | Is made up for by |
|---|---|
| Any, also one that got no clear answer | A later call with the same full input that landed |
| One that the tool refuses because it names nothing: an email without a recipient, a note without words | The next call of its kind that landed |
| A note or a skill that failed or is missing | A later try under the same words, when none of them is cut or hidden; the last try counts |

What is left ends the turn as `failed`, `partial`, with the worst of `effect_missing`, `effect_unknown` and `effect_failed`. Reading, commands and calls that never ran do not count.

## Who ends a turn
Four paths can: the normal ending, the cleanup after a restart, the runner's own ending and the coordinator's ending at a shutdown. All four ask the same function. A run that was never paused knows its own calls, so it needs no read. A resumed turn and the cleanup read the rows once; when they cannot, the turn stays as it is and the cleanup tries again.

## What changes for a reader of the ending
- The page: no "Reply cut off" and no Retry for these three reasons. The line for an earlier try goes when the server says that a later one made up for it (`settled`); the page no longer guesses that from the words. This also holds for a row from before a question.
- Activity: "partly done" instead of "did not finish".
- The cleanup: no "I stopped partway" when the reply is there. A stop notice that waits for the reply is released.
- Nothing starts a turn again because it says `failed`.

## Also here
A turn that waited is told to use names when someone joined the room meanwhile, unless it was told before (left over from #632). The flaky comparison of #624 is fixed in a commit of its own.

## Left as it is
A "no" on the approval card still ends the turn as `cancelled`. An earlier send in it that failed keeps its own line.

## Tests
`orchestration/test_endings.py` reads each case twice, as the run knows it and as the rows show it. `chatbot/test_partly_done.py` drives the real consumer, loop, tools and rows, and each of the four paths. The ledger breaks one line per promise.

## Rollback
Revert. No data changes.
