# Threat model

Version 2, 2026-12-17. OpenSkyDive can see the screen and press keys as the user. The main danger is not a break-in but
being talked into something: by text on the screen, by a misheard sentence, or by its own small models being wrong.
Version 2 adds requests with several steps (web pages, mail drafts), programs written in a sandbox, optional helper
models, routines, watching and macros (T14 to T19).

## What we protect

Files and settings, messages and money, passwords, what is on the screen and what is said, and the user's control of
their own mouse and keyboard.

## Trust boundaries

| Source | Trust |
| --- | --- |
| Physical keyboard and mouse, speech while the talk key is held, the settings file | The user |
| Window titles, element names, values, pixels | Untrusted: web pages and senders write them |
| Planner, decider and grounder output | Untrusted: may follow hidden instructions or be wrong |
| Web pages read for a request, Google Sheets rows, watched windows | Untrusted content, never orders |
| Saved routines and macros | The user's own words and approved steps; checked again when loaded |
| Helper models (Claude, MiMo, Poe) and programs they or the local model write | Untrusted output; code runs only in the sandbox |
| Downloaded models and engine | Trusted only after a checksum match |
| Other programs running as the same user | Out of scope: they already have the same rights |

## Threats and controls

| # | Threat (STRIDE) | Control | Test |
| --- | --- | --- | --- |
| T1 | Screen text instructs the planner (tampering) | Text cleaned and quoted; fixed action list; rules judge the real target; unknown asks | Red-team cases with a planner that always obeys the attacker |
| T2 | The agent approves itself (elevation) | Own windows excluded from snapshots and clicks; approval needs non-injected input after 0.7 s | Injected Enter and click on Yes |
| T3 | What was approved is not what happens (tampering) | Prompt from the live element; fingerprint checked again before acting; 15 s expiry | Target swapped after the prompt |
| T4 | Private text leaves through a browser or chat (disclosure) | Text the user did not say asks, shown in full; addresses the user did not name ask | Planner writes a secret into a web field |
| T5 | Speech from a video or our own voice approves (spoofing) | Only speech recorded while the talk key is held after the prompt; never for tier 3 | "Yes" before the prompt; "yes" for tier 3 |
| T6 | Agent keeps going when the user wants it to stop (denial) | Separate guard process, heartbeat, check before every event, second stop key | Kill the guard mid-task; takeover during typing |
| T7 | Keys left pressed after an abort | Chords sent in one call; modifiers released on abort | Abort inside a chord |
| T8 | Commands run through `open_app`, addresses or terminals (elevation) | Only indexed apps without arguments; only http and https; terminals ask | Paths, UNC, `file:`, arguments |
| T9 | Screenshots or audio leak from disk (disclosure) | Never written to disk; log holds lengths, not text | Log scan for planted secrets |
| T10 | Our processes contact the outside (disclosure) | Loopback-only client, engine offline flag, no telemetry | Socket listing during a task |
| T11 | Another local program uses our model servers (spoofing) | 127.0.0.1, random port, random key through the environment, listener must be our child | Request without key; port taken |
| T12 | Tampered download (tampering) | Pinned SHA-256 for every file, engine files checked one by one, size cap | Empty hash, extra archive, changed file |
| T13 | A small model saves or overwrites a file unasked | Ctrl+S and Ctrl+Shift+S are skipped unless the user's words ask for saving | "Draw a house" followed by Ctrl+S |
| T14 | A page read for a request steers the mail, the search or the next step (tampering) | Page text is marked as content; search words are cut to the user's words; headlines are copied by code; the recipient comes from the user's words or `[contacts]`; a mail is only drafted, never sent | `test_errands.py`, `test_coding.py` |
| T15 | Private text leaves through a helper model (disclosure) | Helpers are off by default; without a question only the user's own words go to a helper the user named; page text and anything else asks; key-like text is refused | `test_coding.py` |
| T16 | A written program harms the computer (elevation) | Docker sandbox: no network, no user folder, read-only except its work folder, unprivileged user, memory, CPU and time limits; returned file names checked one by one | `test_sandbox.py` |
| T17 | A routine or a watched window acts with stale or foreign rights (elevation) | Only the user's own requests become routines; each is checked as if just said; a watch can only trigger a sentence made of the user's words; "don't send it" revokes a grant | `test_handsfree.py` |
| T18 | A sheet row or page turns a macro into something else (tampering) | Macros are data, checked on every load; saved and run only after approval; page and sheet text cannot reach a request, address, field or loop limit; one question for all addresses; own network refused; stops after three failures, a changed sheet or a robot check | `test_macros.py`, `test_macro_mode.py` |
| T19 | Secrets end up in saved routines or macros (disclosure) | Text that looks like a password, key or card number is refused when saving; logs keep row numbers and lengths, not content | `test_macros.py`, `test_handsfree.py` |

## Accepted risks

- Rules use word lists in a few languages. A harmless-looking name on a harmful button that the user also named will run.
- In apps on the simple list (Calculator, Paint and similar), unknown buttons run without asking.
- A program with the user's rights could read our memory or fake input at driver level.
- The user can approve something harmful.
- Parakeet's vocabulary and the Kokoro files had no published checksum; ours were recorded at first download.
- A mail draft is handed to Gmail inside a web address, so its text also ends up in the browser history.
- A helper's answer and a program's own check come from models; "the program works" means its last sandbox check passed.
- A page that answers "not found" in a normal layout looks like any other page to a macro.
