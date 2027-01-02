# Plan: #491, reply length follows the model
Status: approved by Bedan on 2 January 2027. Bedan's "Apply" for the patch in `agent_loop.py` came the same day.
Written against `main` `efc436cb`, by reading the code. The review of 2 January is worked in.

## Goal
Kazi can write a whole page in one reply. Today every reply is asked for with 4,096 tokens, in the main loop (`agent_loop.py:3384`) and in helpers (`:2554`).

## Non-goals
Changing the size of the turn budget, the hourly limit or the 30-minute limit. Continuing a cut-off reply by itself. New models.
**How a reply is counted does change**, see "Counting".

## Touches
| File | Change | Protected |
|---|---|---|
| `orchestration/model_catalog.py` | Each model gets `max_output`, with its source. One function gives the limit for a model; an unknown one gives 4,096 | no |
| `orchestration/llm_client.py` | Lowers the limit for each provider and model it really asks, and says in the answer which limit was used. A helper's reply can be read as a stream | no |
| `settings.py` | `AGENT_REPLY_TOKENS_MAX`, 32,000 | no |
| `orchestration/agent_loop.py` | Passes its ceiling in place of the two fixed numbers. Counts a reply once. A reply cut by our own budget pauses. Helpers read the stream | **yes**, one patch |

Protected because the numbers, the counting and the pauses are in the loop. No contract, migration or new dependency.

## The limit
**The loop gives a ceiling,** the smallest of:
1. `AGENT_REPLY_TOKENS_MAX`: 32,000 (confirmed by Bedan on 2 January 2027), about a hundred thousand characters. An operator can change it;
2. what is left of the turn's (or the helper's) budget;
3. what is left of the person's hour, when that limit is on.

**The client lowers it** to what the model allows, for each try. It has to be there: the switch to another provider, or to a model that sees pictures, happens inside the client (`create_message`, `stream_message`, `_attempts`), after the loop has given its number.

The ceiling never goes under 4,096, so a turn near its end behaves as today. If the hour cannot be read, the call is refused, as today. Helpers that run side by side each read the same hour, so together they can pass it. The promise is per call.

## Counting
Today a reply is counted twice: when it is written, and again as new input in the next call, because it was added to the messages (`_work_tokens`). At 4,096 nobody noticed. A 32,000-token page would cost about 64,000 of a turn's 100,000, and of an hour's 200,000.
**Proposed:** count it once. The next call's growth is lowered by the size of the reply that was added to the messages:
- The provider reports its thinking: output minus thinking. This is exact.
- It does not: a low estimate from the text that was added, never more than the output. A mistake then charges a little too much, never too little.

So tool results always count in full.

## When our own budget cuts the reply
With 10,000 left, a 12,000-token page is cut and nothing is saved. Today that ends the turn as "too long". But it is our limit and not the model's. So the turn says so and **pauses for more budget**, as it does when the budget runs out between calls. At the highest budget it ends and says that. The hour works the same way, with its own pause.
- **Text that you already saw stays,** in the saved reply too, marked as cut off. After "more budget" Kazi goes on from there.
- **A cut tool call is dropped.** It did nothing, and is written again after "more budget". Today the reply joins the messages before the loop looks at why it stopped. So the cut call has to be taken out before the pause is saved, or the provider can refuse the next request.

If the model's own limit or the 32,000 was the smallest, the turn ends as "too long", as today.

## Facts
- DeepSeek: 384K, context 1M ([pricing](https://api-docs.deepseek.com/quick_start/pricing)). Its [API page](https://api-docs.deepseek.com/api/create-chat-completion) gives one range and lists both models under it. Thinking is on by default. It does not say whether thinking counts in the limit.
- Anthropic: 128K for Sonnet 4.6 and 64K for Haiku 4.5, as read by the lead. Checked again in the PR.
- OpenAI: 128,000 for Sol, Astra and Terra ([model page](https://developers.openai.com/api/docs/models/gpt-6.1-sol), one per model; read on 2 January 2027). Thinking counts in its limit, and it reports the thinking.
- Anthropic and DeepSeek were read again on 2 January 2027: the numbers above are right. DeepSeek reports its thinking too. Its two old flash names are now answered by the newest Flash model.
- A cut-off reply already runs none of its tool calls (`llm_client.py`, "a length stop even if it carries tool calls"). So half a file is never written. A test pins it.

## The risk: time
Calls give up after some time without data: a whole reply after 120 seconds (OpenAI 300), a stream from DeepSeek after 60. A streamed reply keeps sending data. Helpers wait for the whole reply in one piece. The lead read that DeepSeek sends empty lines meanwhile, which may hide the problem there, and that Anthropic advises against a large limit without streaming.
So helpers read the stream through `ModelStep`, with the same lease check as the main loop, and can be stopped mid-reply.
- A stream that breaks after its first piece does not move to another provider. A helper does today. Nobody has seen a helper's pieces, so it may still move on.
- With `KAZI_TOKEN_STREAMING` off, the main loop also waits for the whole reply. It then keeps 4,096.
- The 30-minute limit is checked only between calls. At 32,000 tokens a model must write 18 a second to stay inside it.

## What must hold
| # | Promise | Test, shown failing first |
|---|---|---|
| 1 | A known model gets its own limit, an unknown one 4,096 | The request body that leaves, for each provider, streamed and not |
| 2 | After a switch to another provider, or to a model that sees pictures, the limit is the new model's | The first provider fails; read the second request. The same with a picture |
| 3 | A turn cannot overspend by a long reply | 10,000 left: the request asks for 10,000. Also in a helper |
| 4 | Nor can the hour, per call | The same, with the hour nearly full, and with the cache down |
| 5 | A cut-off file write changes nothing, and the turn says it was cut off | A cut-off `tool_use` through the real loop: no tool runs |
| 6 | A long helper reply does not time out while data comes | A real local server that sends slowly for longer than the (shortened) limit |
| 7 | A reply is counted once, and tool results in full | A long reply, a tool result, a second call. Thinking reported: the sum is exact. Not reported: never under the true sum, and under today's double count |
| 8 | If our budget or the hour cut the reply, the turn says so and can go on | 10,000 left and a longer page: a budget pause; "more budget" goes on and the page is written. The same for the hour. At the highest budget: an honest end. Through a real pause and resume, once with a cut answer (the shown text is still in the saved reply) and once with a cut tool call (the next request holds no call without a result) |
| 9 | A helper can be stopped mid-reply, and still moves to another provider when its stream breaks | Both, through the real helper |

Grows: one reply, to 32,000 tokens. Timing: the 120 seconds without data.

## Verification
In the codespace or CI. Live: ask for a long landing page, in the main chat and through a helper, on DeepSeek and one other model. Write down tokens, seconds and cost. Then ask the model how it went.
Security: no gate, approval or redaction changes. More text per reply goes through the same redaction.

## Rollback
Set `AGENT_REPLY_TOKENS_MAX=4096`. Every reply is then as short as today. Counting once and the budget pause stay until the PR is reverted.

## Size and order
About 250 lines without tests. One protected patch.

## As built (2 January 2027)
Branch `feat/491-reply-length`, from `efc436cb`. Five things differ from the text above:
1. **The client applies the hour, not the loop.** It reads the hour before every call anyway, so this saves a second read and keeps the protected patch smaller. The loop gives the smaller of 32,000 and what is left of the budget. The answer says whose limit was used: `reply_limit: {tokens, by}`.
2. **The small rules are in a new open file,** `orchestration/reply_length.py`, as with `ask_first.py`. The patch in `agent_loop.py` only calls them.
3. **A cut reply does not pause by itself.** It is charged for its whole limit, so the check before the next call finds the budget or the hour used up. That existing check pauses the turn, or ends it at the highest budget. No second copy of the pause code.
4. **Of a cut reply only its text is sent back.** So OpenAI's hidden state and a web search of Anthropic's from that one reply are gone, and the model may search again.
5. **A helper's reply that another provider wrote again counts in full.** The client sends a `restart` event, and `ModelStep` adds what the first provider wrote and searched to the final count.

Found on the way, and fixed in the same PR as #644: `DEEPSEEK_MODEL` is `deepseek-chat` when nobody sets it. DeepSeek announced the end of that name for 24 July 2026. It is not in the catalog, so it would keep 4,096.

**Earlier tests and ledgers.** Five older tests pinned the double count of a reply; each is 2 to 5 tokens lower now. One OpenAI test expects the count of thinking too. `test_a_sub_agent_still_answers_whole` said that a helper's reply is not streamed: it is read as a stream now, so the test checks that the main turn gets the whole reply and the person sees no piece. Ledgers 396, 399, 458 and 589: ten mutations moved to where the same code is now, with the same rules and tests, and each is caught.
