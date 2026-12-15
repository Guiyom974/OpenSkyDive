# Critique log: plan version 1 to version 2

Three agents reviewed version 1 independently on 2026-12-15, each with one lens. "Changed" means accepted in a
different form than proposed.

## Accuracy

| # | Finding | Outcome |
| --- | --- | --- |
| A1 | Menus, dropdowns and dialogs are separate windows and would be invisible | Accepted: snapshot covers owned and popup windows |
| A2 | Asking for confirmation can close the menu being used | Accepted: bar never takes focus; yes by voice or talk key + Enter |
| A3 | Accessibility calls can hang when a dialog opens | Accepted: worker thread with deadline; timeout means "unknown" |
| A4 | "Did it work" was vague; d1 could confirm false success | Accepted: before/after comparison in code; d1 may only veto |
| A5 | Evaluate the planner on recorded real screens, 95% per step | Changed: 60 simulated cases to choose the model, then live tasks. 95% was not reached; see PLAN section 2 |
| A6 | `set_text` can wipe a document | Accepted: `write` with add or replace; replacing a filled document asks |
| A7 | Clicking a switch that is already on turns it off | Changed: state is shown to the planner. A separate `set_state` action was left out to keep the list short |
| A8 | 60 elements may hide the needed one; add `find` | Changed: goal words, focus, menus and dialogs rank first and the cut is shown. No `find` action yet |
| A9 | Element numbers go stale | Accepted: re-resolve and compare before acting; history uses names |
| A10 | No loop limits | Accepted: section 5.3 |
| A11 | Bringing a window to the front can fail silently | Accepted: verify, retry once, report |
| A12 | Risk must be judged on the real target, including the focused one for Enter | Accepted |
| A13 | Moving windows between different scaling factors | Accepted: restore, move, refit, maximise again, check |
| A14 | Walking the element tree one call at a time is slow | Accepted: one cached query |
| A15 | Tests did not count confident wrong clicks | Accepted: R5 now limits them to 2% |

## Everyday use

| # | Finding | Outcome |
| --- | --- | --- |
| U1 | The talk key was not specified and would trip the guard | Accepted: Right Ctrl, exempt from takeover, configurable |
| U2 | Speaking during a task was undefined | Accepted: pause, silence speech, fixed stop/yes/no words |
| U3 | Any mouse twitch would stop the agent | Accepted: 15 px threshold, resume after 1.5 s |
| U4 | Accessibility steps could continue while the user works elsewhere | Rejected for v1: they can still move focus. Everything waits for the user |
| U5 | The guard should be its own process | Accepted |
| U6 | Keep the microphone open to catch the first syllable | Changed: decided by measuring how long opening takes. An always-open microphone is a poor fit for a privacy product |
| U7 | Match app names loosely and show the transcript | Accepted |
| U8 | Budget every stage; snapshot while the user is speaking | Changed: budgets in R1 and R2; snapshot takes tens of milliseconds, so no early one |
| U9 | Bar position, states, no focus, hidden from captures | Accepted |
| U10 | Add `open_file`, `open_url`, custom instructions, administrator detection | Accepted except `open_file`, which is listed as later |
| U11 | Load order and a "free GPU" command | Changed: models load in parallel in about 7 s; quitting frees the memory |
| U12 | Build a thin working slice early | Accepted: milestone in build step 3 |
| U13 | One-command setup | Accepted: `setup.bat`, `OpenSkyDive.bat` |

## Security

| # | Finding | Outcome |
| --- | --- | --- |
| S1 | Unknown actions were allowed by default | Accepted: unknown asks. Simple apps and buttons the user named are exempt, otherwise every click would ask |
| S2 | Keys and typing were not judged by where they land | Accepted |
| S3 | The agent could click its own Yes button | Accepted: own windows are excluded everywhere; yes needs physical input |
| S4 | A confirmation could show planner wording or go stale | Accepted |
| S5 | Screen text could forge prompt structure | Accepted: cleaning and quoting |
| S6 | Clicks by sight bypassed the rules | Accepted: judged on the element really at that point |
| S7 | Text typed into web, mail or chat can leak data | Accepted: asks unless the user said those words |
| S8 | Accessibility actions skipped the stop check | Accepted: one gate for every side effect |
| S9 | The guard could die unnoticed; keys could stay pressed | Accepted: heartbeat; keys released on abort. A second stop channel through `RegisterHotKey` was added |
| S10 | `open_app` could run arbitrary commands | Accepted: only entries of the Windows app list, no arguments |
| S11 | Port could be taken by another program | Accepted: the listener must be our child process |
| S12 | Downloader gaps: empty hashes, unlisted archives, unchecked engine files | Accepted |
| S13 | Logs could hold private text | Accepted: lengths instead of text, 14 days |
| S14 | Bans from the study were missing | Accepted: refused tier |
| S15 | Grants and limits per task | Accepted |
