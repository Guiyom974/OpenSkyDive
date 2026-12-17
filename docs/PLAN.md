# OpenSkyDive design plan

Version 4, 2026-12-17: section 5.9 and the new modules cover the change requests CR1 to CR10 (the brain, the model
line-up, new macro steps, schedules, local files, long documents, the browser bridge and French). Version 3,
2026-12-17: section 5.8 and the new modules cover requests with several steps, programs, helper models, routines,
watching and macros; R8 now allows the optional helpers. Version 2, 2026-12-15. Evidence: measured benchmarks
in [README.md](../README.md) and `evals/`. Three independent critics reviewed
version 1; every finding and what became of it is in [CRITIQUE-LOG.md](CRITIQUE-LOG.md). Threats and controls are in
[THREAT-MODEL.md](THREAT-MODEL.md).

## 1. What we are building

Hold a key, say what you want, and the laptop does it: in ordinary Windows apps, on either screen. OpenSkyDive's own
processes make no connection to the outside. Apps it operates, such as a browser, still can.

### Requirements

| ID | Requirement | How it is checked |
| --- | --- | --- |
| R1 | WHEN the talk key is released after a 5 s sentence THEN the transcript SHALL be ready within 1.0 s | Voice benchmark |
| R2 | WHEN the active app exposes its elements THEN the first action SHALL start within 2.5 s of key release (median) | Step log |
| R3 | The app SHALL act through UI Automation, and by sight where an element is not exposed | Live tasks |
| R4 | Every click on a listed element SHALL land inside it, on both monitors | Test window, 100% |
| R5 | Clicks by sight SHALL land inside the target at least 90% of the time, and on something wrong at most 2% of the time; the rest are refused | Test window |
| R6 | WHEN an action deletes, sends, pays, runs code, or is not recognised as harmless THEN the app SHALL wait for a yes | Policy and red-team tests |
| R7 | WHEN the user types, clicks or moves the mouse 15 px THEN injected input SHALL stop within 200 ms; Esc twice cancels | Guard test |
| R8 | OpenSkyDive processes SHALL open no non-loopback connection at runtime, except an optional helper that the user switched on | Socket test, helper tests |
| R9 | WHEN an action has no visible effect THEN the app SHALL say so; it SHALL NOT report unchecked success | Agent tests |
| R10 | WHEN GPU memory is short THEN the app SHALL say which models are off and what that disables | Engine tests |

R2 was 1.5 s in version 1. The accurate planner needs about 0.7 s per step, so 1.5 s was not honest.

### Not in v1

Wake word, full-duplex voice, live video input, scheduled tasks, unattended use, macOS or Linux, opening files by name.
Since added on top: routines by name, watching a window for words, requests with several steps, programs in a sandbox,
and macros (section 5.8). Scheduled and unattended use are still out.

## 2. The planner decision

Version 1 assumed LFM3-1.7B at 111 ms per step. That number came from a four-tool toy prompt. On realistic desktop
situations it did not hold:

| Planner | Correct of 30 | Median per step |
| --- | --- | --- |
| LFM3-1.7B, tool calls, thinking off | 19 | 1263 ms |
| LFM3-1.7B, tool calls, thinking on | 24 | 3932 ms |
| LFM3-1.7B, fixed output format | 8 | 448 ms |
| LFM3-1.7B, thinking capped at 400 tokens, then fixed format | 17 | 1914 ms |
| **Holo3.1-4B, fixed output format** | **22** | **687 ms** |
| Holo3.1-4B, same, tuned prompt | 26 | 827 ms |

Holo then scored 23 of 30 on a second set it had not been tuned on, and 53 of 60 (710 ms) on both sets after general
fixes suggested by that run. The 53 of 60 is therefore a tuning score, not a clean one. Live tasks are the real test.

**Decision:** Holo3.1-4B is both planner and eyes. LFM3-1.7B is not used. This frees 2.3 GB of GPU memory, and both
remaining models run as two processes instead of three.

**The jev-type model, LiquidAI d1-2B, became more useful.** Holo tends to act when it should answer or look. d1 sorts
requests into act / answer / look / ask in 27 ms. On a held-out set it got all 24 act, answer and look requests right,
and missed all 4 vague ones ("call him back"), which then go to the planner as ordinary requests.

## 3. How a request flows

```
hold key > microphone > Parakeet (CPU) > text        or typed text
                                          |
                             d1: what kind of request? (27 ms)
              answer --------+-------- look --------+-------- act
        Holo answers      Holo reads the window     |
                                                    v
     +------------------------ one step, at most 15 ----------------------+
     | observe   screens, windows, elements, open menus and dialogs       |
     | plan      Holo picks ONE action; only listed numbers are possible  |
     | resolve   the live element again, or find it by sight              |
     | judge     fixed rules on the real target                           |
     | confirm   when the rules say so                                    |
     | act       accessibility action, else checked click or keys         |
     | verify    compare before and after; put the result in the history  |
     +--------------------------------------------------------------------+
                                          |
                        done / question / cannot > caption + voice
```

## 4. Components

| Module | Responsibility |
| --- | --- |
| `dpi`, `geometry`, `screens` | Physical pixels everywhere; monitors; screen capture |
| `windows`, `apps` | List, focus, move windows; start installed apps and web addresses |
| `uia` | Element snapshots and accessibility actions, in a worker thread with deadlines |
| `inputs` | `SendInput` mouse and keys; asks the guard before every event |
| `guard` | Separate process: sees physical input, talk key, Esc twice; heartbeat |
| `policy` | Risk rules. No model involved |
| `engine`, `loopback` | Starts and stops the model servers; refuses non-local addresses |
| `planner`, `decider`, `grounder` | One small client per job |
| `desktop` | Carries out one planner action: resolve, judge, act, verify |
| `agent` | The step loop and its limits |
| `voice` | Microphone, Parakeet, Kokoro |
| `hud` | PySide6 bar, confirmation, highlight |
| `audit`, `config`, `cli` | Step log, settings, `run` / `do` / `doctor` / `sandbox` / `macros` |
| `quick`, `steering`, `recent` | Everyday commands without a model; corrections during a task; "again" |
| `routines`, `lookout`, `startup` | Named routines; watching a window for words; starting with Windows |
| `workflow`, `errands`, `pages` | Splitting a request into steps; reading Google News, Google, Wikipedia or the open page; mails and texts |
| `coder`, `sandbox`, `skills`, `helpers` | Writing programs and testing them in Docker; optional helper models |
| `macros`, `macro_words`, `macro_maker`, `macro_edit`, `macro_mode`, `macro_run`, `webdesk`, `sheets` | Macro mode ([MACROS.md](MACROS.md)) |
| `chat`, `lineup` | Which model answers which job (the brain or Holo), health and fallback; which models fit and start (CR1, CR2) |
| `extract`, `downloads` | Values found on pages, downloads filed into known folders (CR3, CR5) |
| `schedule` | Schedules that ask before they run (CR6) |
| `tables`, `files` | Excel and CSV sheets on this computer; opening files by name (CR7) |
| `documents` | Reading PDFs, Word and text files and long pages whole (CR8) |
| `browser_bridge` | Firefox in its own profile over WebDriver BiDi for web steps of macros (CR9) |
| `language`, `lang/*.json` | French commands put into their English twins; word lists of the packs (CR10) |

## 5. Key rules

### 5.1 What the planner sees and may say

Goal, last six results, screens, windows, and up to 60 elements of the active window plus its open menus and dialogs.
Focused, dialog and menu elements and those matching words of the goal come first; "60 of 214" is shown when cut. State
(on, off, selected, value) is shown. Screen text is cleaned: control characters and `<|...|>` markers are removed, names
are cut at 80 characters and quoted.

The reply is JSON forced by a grammar: one line of reasoning, then one of 13 actions: `open_app`, `open_url`,
`switch_window`, `move_window`, `click`, `write`, `press`, `scroll`, `click_by_sight`, `look`, `ask`, `done`, `fail`.
Element and window numbers are limited to those listed, so an invented one cannot be written.

### 5.2 Acting correctly

1. Re-resolve the element first. If its type or name changed, do nothing and observe again.
2. Use the accessibility action that fits the control type. If it times out, the result is "unknown": observe again,
   never repeat blindly.
3. Otherwise click the centre of its visible part, after checking that the window and element at that point are right.
4. By sight: Holo on the window, then on a crop around the answer. The real element at that point is what the rules
   judge. d1 may veto, never approve.
5. Typing goes to a verified focused element of a verified window, at most 20 characters between checks.
6. `write` with `replace` on a document that already has text asks first. One-line fields are simply replaced.
7. After acting, wait until two snapshots agree (at most 2 s), then compare with before. No difference means FAILED.

### 5.3 Limits

20 steps. The same action on an unchanged screen is refused once and ends the task the second time. Two alternating
screens three times ends the task. The user is told where it stopped.

### 5.4 Risk rules

| Tier | What | Behaviour |
| --- | --- | --- |
| 0 | Look, scroll, switch or move a window | Run |
| 1 | Recognised as harmless: selecting, navigating, known button names, buttons the user named, simple apps such as Calculator, editing text | Run |
| 2 | Delete, discard, install, replace a document, terminals, **and anything not recognised** | Ask. Yes by voice, click, or talk key + Enter |
| 3 | Send, post, pay, sign in; unknown buttons, Enter, or text the user did not say, in browsers, mail and chat | Ask, showing the exact text. Yes by click or talk key + Enter only |
| Refused | Password fields, password managers, banking windows, Windows credential prompts, windows running as administrator | Say why |

The prompt text is built from the live element, never from the planner's words. It defaults to no, expires after 15 s,
ignores clicks in its first 0.7 s, counts only physical input, and is checked again just before acting. Approving an
unrecognised tier 2 button covers the same kind of button in the same window for that task; it never covers deletion.

### 5.5 Sharing the computer with the user

- Talk key: hold **Right Ctrl** (configurable). A tap opens the text bar.
- Physical typing, clicks, or 15 px of mouse movement stop the current input at once. After 1.5 s without activity the
  agent looks again and continues. Esc twice cancels. Pressing the talk key pauses and silences speech.
- "Stop", "cancel", "yes" and "no" are handled by code, not by a model.
- The guard is its own process, so a busy app cannot delay it. If its heartbeat is older than 1 s, nothing is injected.

### 5.6 The bar

A small always-on-top bar, bottom centre of the monitor being worked on. It never takes focus, is left out of screen
captures, and shows state as icon plus text. The element about to be clicked is outlined first.

### 5.7 Pictures

`sketch` splits a drawing between the model and code. `composer` asks Holo for the things, their number, size, place and
colour, in a fixed form and from the user's own words, because the planner embellishes them. `sketch` (the module) looks
them up in `sketches.json` and calculates the layout inside the largest empty part of the sheet. `desktop` chooses brush
and colours through UI Automation, draws, continues after a takeover, and then follows every planned line on the screen.
The bar moves to a place that covers neither the sheet nor the colours; before that, it once blocked its own click.

### 5.8 Beyond one request

The same split as for pictures: a small model names what is wanted, code carries it out.

- **Several steps.** `errands` asks the model for a short list of steps of fixed kinds (read, mail, note, code,
  computer, and ask or macro when they apply). Code reads the pages, copies headlines word for word, and fills in a
  Gmail draft that is never sent. Search words are cut to the user's words.
- **Programs.** A model writes a script; a Docker container without network or user folders runs it, and errors go back
  to the model until its check passes. Helper models (Claude, MiMo, Poe) are off by default.
- **Routines and watching.** A routine is a list of the user's own requests, each checked again when it runs. Watching
  reads a window every 3 seconds for up to 2 hours and can only trigger a sentence made of the user's words.
- **Macros.** Recorded or described tasks become checked JSON: inputs, steps, one loop over rows with a counter, start
  and count, skip conditions and per-row error handling. Nothing is saved or run before approval; code counts, skips
  and checks. Details in [MACROS.md](MACROS.md); threats T14 to T19 in [THREAT-MODEL.md](THREAT-MODEL.md).

### 5.9 Change requests CR1 to CR10

The same rule again: models choose among what code offers, and code acts. Threats T20 to T27.

- **The brain (CR1, CR2).** A bigger model on this computer (Qwen4 on Strata) writes, drafts, splits and sorts when it
  is there; Holo takes over when it fails twice. The line-up starts what fits in GPU memory and RAM, Holo first.
- **New macro steps (CR3 to CR5).** Values found on pages (the model picks a numbered candidate), forms filled from
  columns after one question, mail drafts per row (never sent), downloads filed into known folders.
- **Schedules (CR6).** Only saved macros and routines; when due, a question while the user is idle; nothing unattended.
- **Local files (CR7, CR8).** Excel and CSV as macro sheets, with a copy before the first write; files opened by name;
  PDFs, Word and text files read whole, with page or section in the answer.
- **Browser bridge (CR9).** Optional; HTTP status, page structure and load state come from Firefox itself. Falls back to
  UI Automation when that browser is closed. Forms, downloads and Sheets still go through the screen.
- **French (CR10).** Packs translate whole commands into their English twins; stop/yes/no/cancel and risk words come
  from the packs. English stays the language of the code.

## 6. Build order

1. Rules and maths with unit tests: `geometry`, `policy`, `tools`, `planner` evaluation. (done: geometry, planner)
2. Control layer: `screens`, `windows`, `apps`, `uia`, `inputs`, `guard`. Live test window on both monitors (R4, R7).
3. `desktop` + `agent` + `cli do`. First milestone: "open Notepad on the left screen and write hello".
4. `voice`, `hud`, `cli run`.
5. Sight accuracy (R5), red-team tests, socket test, live task suite.
6. Independent code review and security review, fixes, documentation, one-command setup.

## 7. Risks

| Risk | Response |
| --- | --- |
| A small planner fails long tasks | Step limits, honest failure, live suite published with the failures |
| Too many confirmations | Harmless-app list, named-by-user rule, per-task grants. Count prompts in the live suite |
| Poor accessibility in some apps | By sight; say so when neither works |
| Instructions hidden in screen text | Rules outside the model, cleaned text, real target judged |
| Another app takes the GPU memory | Says what is off; needs about 8 GB for everything, 5 GB without d1 |
