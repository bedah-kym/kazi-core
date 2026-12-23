# Roadmap

Here's where Kazi is, and where it's going — without the vaporware.

## Shipped: v0.6 — shell-first Jarvis

The governed shell shipped: `run_command` through the sandbox sidecar
(isolation profiles `open`/`standard`/`locked`, per-command network + host
allowlist), two-tier escalation (inline confirm / durable approval), persistent
workspace with tar snapshot + rollback, provider-agnostic TTS, and the learning
foundation that earns initiative one approval at a time (telemetry rollups,
preference mining, the initiative ladder). Typed connectors are retired; the
shell is the reach story. Read
[`v0.6-brief.md`](v0.6-brief.md) and [`v0.6-roadmap.md`](v0.6-roadmap.md);
the epic is [issue #139](https://github.com/bedah-kym/kazi-core/issues/139).

## Shipped: v0.7 — the teammate you can name

Shipped in 0.7.0: the learning foundation became product primitives. Skills
(a six-part contract, drafted from repeated work), routines (owner, inputs,
no-data policy, test run, pause-on-absence), per-rule standing grants that lapse
on drift, named personas, and the runtime for internal specialist handoffs —
all on top of versioned workflow definitions. Shell approvals now follow the
sandbox boundary, with an opt-in enforced egress proxy. Read
[`v0.7-brief.md`](v0.7-brief.md); the epic was
[issue #160](https://github.com/bedah-kym/kazi-core/issues/160).

## In flight: v0.8 — turns that own the truth

A persisted turn state machine, a typed stream protocol, and a verification
layer, so "done" is decided by the record and not by the narration. Read the
[proposal](https://github.com/bedah-kym/kazi-core/blob/main/docs/proposals/2026-10-turn-state-and-verification.md); the epic is
[issue #227](https://github.com/bedah-kym/kazi-core/issues/227).

## Next: v0.9 — runs on your box and reaches you

A guided setup, a doctor and a first-run flow; workflows strong enough for Kazi to run
its own development loop; and Telegram, with a coach persona. Self-hosters also get a
"keep this room local" switch that never falls back to a cloud model. Read the
[setup proposal](https://github.com/bedah-kym/kazi-core/blob/main/docs/proposals/2026-12-setup-and-packaging.md).

## Then: v0.10 — one shell, every device

The rest of the frontend redesign: every page in one layout for phone and desktop, search,
live sub-agent threads, and drafts you approve before they replace your copy. Each feature
gets its final design together with its backend, so the new chat arrives in v0.8. Travel
becomes Plans: one saved list of events, films, books, music and places, and dated plans with
a budget. An entertainment persona that suggests a few things worth your time follows. Read the
[redesign proposal](https://github.com/bedah-kym/kazi-core/blob/main/docs/proposals/2026-11-frontend-redesign.md).

## v1.0 and after

v1.0 is the stable release; its criteria are still being written. After it comes a record of
who or what wrote each passage of a document, then a log that shows tampering, then richer
editing. Features for organisations come last.

## Why we publish it

Early access means breaking changes are possible before v1.0. The honest way to
handle that is to show you the plan and let you see what's real. If a milestone
stalls, the roadmap says so.

## See also

- [v0.7 brief](v0.7-brief.md) / [v0.6 brief](v0.6-brief.md) — the *why* behind the last two cycles
- [Changelog](https://github.com/bedah-kym/kazi-core/blob/main/CHANGELOG.md) — what actually shipped
- [GitHub issues](https://github.com/bedah-kym/kazi-core/issues) — where the work happens
