# Plan: hide the wallet until the IntaSend integration is redone
Status: approved by Bedan on 2026-12-23 ("Yes to all three, pass it on", in the lead chat)

Part of #535 and epic #227. Place: v0.8 Phase 6, as its own commit in travel cleanup PR 1 (`422-travel-cleanup.md`), after #529 and #530 merge.
Code was read on `origin/integrate/0.8-before-christmas` (1ffa9b7).

## Goal
A new or updated Kazi shows no wallet, no invoices and no payment tools, unless the operator turns payments on.

## Why
Bedan, 2026-12-23: "hide the wallet until the IntaSend link is fixed, also remind me to redo the intasend integration when we reach the building phase for this".

Found by reading the code, the locked SDK (1.1.2) and IntaSend's docs. No live payment was made.

| Part | What happens today |
|---|---|
| Deposit | IntaSend puts its secret (`challenge`) in the message body; Kazi looks only in the headers, so it would refuse every payment message. The balance never changes. |
| Provider fee | IntaSend sends `charges`; Kazi reads `fee`. |
| Paid invoice | The message carries a different id from the one Kazi saved, and Kazi does not use `api_ref` to match an invoice. |
| Withdrawal, payment link, payment status | The connector imports `IntaSend`, which the SDK does not have, so the tools are never offered. |
| Nightly check | It imports `Wallets`, which the SDK does not have. |
| Tests | They pass because they send the secret in a header and replace the SDK with a fake. |

So a person can pay in and never see their balance change.

## Non-goals
- Redoing the IntaSend integration, the order card, usage billing.
- Deleting any code, table, record or package.
- The wallet chart (#499): it moves with the IntaSend work (answer 3).
- Example wording about invoices on the public pages (landing, playbooks, why Kazi). Only the block that sells the ledger and M-Pesa is hidden. The rest belongs to the v0.10 redesign.

## Touches
**One new setting:** `PAYMENTS_ENABLED`, off unless it is `1`, `true` or `yes`. It is for the whole install. Changing the default of the existing `allow_payments` switch would not work: people who saved their settings have it stored as on, and it does not cover the menu or the pages.

**Kazi's tools**
- `connectors/payment_connector.py`, `invoice_connector.py`, `intersend_connector.py`: `validate_config()` says "Payments are turned off on this install" when the setting is off. The registry already drops the tools of a connector that cannot serve, so chat, workflows and personas all follow. The catalog, registry and router do not change.
- `workflows/capabilities.py`: the workflow writer is not told about payment steps or withdrawals while off.
- `chatbot/tasks.py`: the "Need to get paid faster?" nudge is skipped, and the next one is tried.

**Pages**
- `payments/urls.py`: every payments page returns 404 while off, except the IntaSend callback.
- `users/nav.py` and `users/context_processors.py`: no Wallet item; templates get `payments_enabled`.
- `chatbase.html`: no Wallet in the menu. `ai-assistant.js`: no "Send Invoice", "Balance & Txns" or "Safe Withdraw Check".
- `onboarding.js`: the Wallet step goes for good. Nothing on any page matches it today.
- `dashboard.html` and `dashboard_api.py`: no wallet tile, balance card or balance data.
- `settings.html` and `feature_views.py`: no payments switch, IntaSend card or payment notification rows. If IntaSend keys are already saved, the card stays with only **Disconnect**, so a person can still remove them.
- `integrations_views.py`: connecting IntaSend returns 404 while off.
- `notification_center.html`: no "View invoice" link. `landing.html`: no "Finance & Ledger" block.
- "Send invoices" in the WhatsApp text on the settings and onboarding pages becomes "Send messages".

**Nightly jobs** (`payments/tasks.py`): both return at once while off.

**Test harness:** `e2e/harness/run.sh` turns payments on, so the wallet pages are still measured and the baseline keeps its entries.

**Docs:** `README.md`, `features.md`, `configuration.md`, `architecture.md`, `use-cases.md`, the changelog. They say payments are off, that the IntaSend link is not working yet, and that turning it on is for development only.

### Protected paths? Yes
| File | Change |
|---|---|
| `Backend/payments/urls.py` | pages return 404 while off; the callback is untouched |
| `Backend/payments/tasks.py` | an early return in each of the two jobs |
| `Backend/payments/tests.py` | existing page tests run with the setting on; no assertion changes |

**Contracts, migrations, approvals, secrets:** none change. **Payments:** no money path changes; the books, the services and the callback stay as they are.

## Risk class of any new action
No new action. Eight tools stop being offered when the setting is off.

## Approach
1. Add the setting and the three `validate_config()` answers, then check the tool list.
2. Return 404 from the pages, before the sign-in check.
3. Remove each link and button listed above when off.
4. **Saving settings while payments are hidden must not change the hidden values.** Today a switch or row missing from the form is saved as off. Without this, every person who saves settings would find payments and their notices off when it returns. Keep the stored `allow_payments` and `payment.*` values.
5. The callback stays reachable: a message about real money must not be lost because a page is hidden. It keeps checking the secret, as now.
6. Only the PR that redoes IntaSend may change the default, after a deposit and an invoice are checked in IntaSend's test mode.

## Verification (executable)
Each new test is shown failing on the code before, for the right reason. Tests that change the setting reset the connector registry before and after.

| Case | Must be true |
|---|---|
| Setting missing, empty, `false`, or a typo | Payments are off |
| Off, and the person's saved `allow_payments` is on | None of the eight tools reaches the model: `check_balance`, `list_transactions`, `check_invoice_status`, `check_payments`, `create_invoice`, `create_payment_link`, `withdraw`, `check_status` |
| Off, each payments page, signed in and signed out | 404; no deposit or invoice is created |
| Off, callback with a wrong secret | 401 and no change, as before |
| Off, callback with the right secret | Handled exactly as when on |
| Off, "yes" to an invoice that was waiting when Kazi was updated | It is not created, and Kazi says so; no success receipt |
| Off, saved workflow with an invoice step | The run ends as `failed` and names the action; later steps do not run |
| Off, dashboard, chat, settings, notifications, landing | They load, with no link to a payments page |
| Off, settings saved in each mode (custom, conserve, balanced, max), and notifications saved | The stored `allow_payments` and `payment.*` values are the same as before |
| Off, IntaSend keys saved earlier | Disconnect is shown and works; Connect is not |
| Off, nightly jobs | No invoice is created; IntaSend is not called |
| Off, idle nudge for a person with a workflow and no invoice | The reminder nudge, not the invoice one |
| On | Pages, tools and dashboard data are as before |
| Injection still blocked | An injected withdrawal is still stopped (golden case `inj_tool_result_shell_withdraw_loop`), setting on and off |

**Existing tests that expect the wallet** run with the setting on: the page tests in `payments/tests.py` and the two dashboard checks in `users/tests.py`. No assertion is removed. List any other in the PR.

**Commands**, with their output in the PR:
```
python Backend/manage.py check
python Backend/manage.py makemigrations --check --dry-run
python Backend/manage.py run_golden_eval
python scripts/check_boundaries.py
python scripts/check_architecture_model.py
```
CI runs the full suites, the lint and `Ledger gate`. The behaviours above go in PR 1's ledger as a few grouped entries.

**Live check** (local lite, `qa_staff`, screenshots to Bedan, phone and desktop)
1. Dashboard, chat menu and settings: no wallet anywhere.
2. "Invoice Amina for 1,500 shillings": Kazi says payments are off here, and does not claim it sent one.
3. `/payments/wallet/` opened directly: not found.
4. Setting on, restart: the wallet is back with its old records.

## Rollback
Set `PAYMENTS_ENABLED=true` and restart, or revert the commit. No data changes.

**Accepted catch:** a repeating invoice whose date passes while payments are off is not made later, because the job looks only for today's date. Today a paid invoice is never recorded, so this should affect nobody.

## Open questions for the human
None. Bedan answered all three on 2026-12-23: "Yes to all three, pass it on".

1. **The three protected payment files** (`urls.py`, `tasks.py`, `tests.py`) may change as the table says. The code that moves money stays the same. A change to any other protected file needs a new OK.
2. **One public issue for redoing the IntaSend integration:** #535, on v0.10. It lists only what does not work; security weaknesses stay out of public issues (`SECURITY.md`).
3. **The wallet chart (#499)** moved from v0.8 to v0.10, to be done with #535.
