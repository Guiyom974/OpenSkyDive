# OpenSkyDive design plan

Version 15, 2026-12-19: CR25 adds an optional paired-phone HTTPS remote (`remote = false` by default): one private IPv4 listener with a self-signed certificate, QR pairing whose one-time secret stays in the URL fragment, per-device HMAC-signed requests with timestamp/nonce replay protection, a 30/min rate limit and 16 KB body cap, a packaged phone page for typed requests and hold-to-talk via the phone's own speech recognition, and computer-only approval of strict/lasting questions (requirement R39, section 5.23). Version 14, 2026-12-19: CR21 adds an opt-in owner-only secret box (`secret_box = false` by default) so the planner can request a password, PIN, key or token without receiving it; a masked private panel passes one byte buffer to a revalidated live field, then zeroizes it, with blocked windows, non-user origins and unnamed browser hosts refused (requirement R38, section 5.22). Version 12, 2026-12-18: CR24 adds local Windows notification reading and sender/word watching (`notifications.py`, `notifications = "off" | "on-request" | "watch"`, default `"on-request"`), with `UserNotificationListener` + UI Automation toast fallback, sender-only announcements by default, `"read it"` text readout, 30-minute in-memory buffer, 8-hour watches, blocked-app filtering, zero logging/disk storage, and EN/FR commands (requirements R35 to R37, section 5.19). Version 11, 2026-12-18: CR23 adds held keys (`hold`, 0.1 to 10 s in 50 ms slices with guard/app-death key-up release), bounded `repeat` loops (up to 500 rounds or 2 hours, live policy check per round, "one agreement per loop" for ordinary non-strict/non-lasting approvals only), ordinary-only watch-and-act in `lookout.py`, and EN/FR fast paths (requirements R32 to R34, section 5.18). Version 10, 2026-12-18: CR17 adds Background mode (`background.py`, `background = "off"` by default, `"when-possible"`, or `"In the background, ..."`) so UI Automation pattern actions (`Invoke`, `Toggle`, `SelectionItem`, `ExpandCollapse`, `Value`, `RangeValue`, `Scroll`) and Win32 window moves/arranges run without stealing the foreground window, caret, or mouse position, while foreground-only steps wait 2 s for idle, ask `"May I take the screen for a moment?"`, and restore focus afterwards (requirements R28 to R30, section 5.15). Version 9, 2026-12-18: CR15 adds offline local OCR via `Windows.Media.Ocr` (`ocr.py`) for windows with fewer than 6 named UI Automation controls, on-demand `look`, and `lookout` watching fallback, with 64x36 thumbnail caching, mixed-DPI coordinate mapping, word-only policy checks, post-password-label typing refusal, fuzzy matching for 5+ letter OCR misreads, and `doctor.check_ocr` (requirements R25 to R27, section 5.14). Version 8, 2026-12-18: CR19 adds the Settings window (`settings_panel.py`), validated comment-preserving `config.save` with `config.toml.bak` backups, voice settings in EN/FR (refusing safety keys by voice), three-step first-run setup, `bar_size`, `pause_minutes`, `mcp_pictures`, and manual-only update checks (`updates.py`, `openskydive update --check`), amending R8 for manual update checks (requirements R22 to R24, section 5.13). Version 7, 2026-12-18: CR14 adds task history with plain-word steps (EN/FR), five-clock timings (`hear`, `plan`, `act`, `react`, `check`), optional masked 480 px step pictures (`history_pictures`, off by default), retention pruning (`history_days` 30, `history_picture_days` 7), read-only replay, `openskydive history` (`--timing`, `--wipe`), and one-step wipe (requirements R19 to R21, section 5.12, module `history`). Version 6, 2026-12-18: CR13 adds live words while speaking, early end-of-speech transcription, echo-gated barge-in,
the three-item request queue, and optional hands-free listening (requirements R15 to R18, section 5.11). Version 5,
2026-12-18: CR12 adds Preview and Guide, a scope to one program or one screen, and the pointer ring
(requirements R11 to R14, section 5.10, modules `modes` and `scope`). Version 4, 2026-12-17: section 5.9 and the new
modules cover the change requests CR1 to CR10 (the brain, the model
line-up, new macro steps, schedules, local files, long documents, the browser bridge and French). Version 3,
2026-12-17: section 5.8 and the new modules cover requests with several steps, programs, helper models, routines,
watching and macros; R8 now allows the optional helpers. Version 2, 2026-12-15. Evidence: measured benchmarks
in [RESULTS.md](RESULTS.md) and `evals/`. Three independent critics reviewed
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
| R8 | OpenSkyDive processes SHALL open no non-loopback connection at runtime, except an optional helper that the user switched on or a manual update check the user asked for | Socket test, helper tests, `test_settings.py` |
| R9 | WHEN an action has no visible effect THEN the app SHALL say so; it SHALL NOT report unchecked success | Agent tests |
| R10 | WHEN GPU memory is short THEN the app SHALL say which models are off and what that disables | Engine tests |
| R11 | WHEN Preview or Guide is on THEN no SendInput, UI Automation pattern call or window change SHALL happen; a preview acts only after "go ahead", asks the same questions as a normal run, and stops at a step whose target is gone, saying which | `test_modes.py` (stand-ins that fail on any input) |
| R12 | WHEN Guide is on and the user clicks the control pointed at THEN the next pointer SHALL appear within 2 s | `test_modes.py` with an instant planner; `evals/eval_guide.py` for where it points |
| R13 | WHEN a scope is set THEN observations SHALL list only the windows inside it, pictures SHALL be cropped and masked to it, and an action outside it SHALL be refused; blocked windows and questions stay as they are | `test_modes.py` |
| R14 | Before every click a ring SHALL rest on the target (400, 250 or 120 ms by `action_speed`), and neither it nor the frame around the screen in use SHALL appear in any screen capture | `test_modes.py` (capture exclusion), live `test_the_ring_is_not_in_a_real_screenshot` |
| R15 | Playback echo, coughs and clicks SHALL NOT stop the voice; WHEN the user speaks while OpenSkyDive speaks THEN playback SHALL stop once foreign words are understood (median about 0.9 s; 150 ms until 2026-12-28, which cut the voice off by itself); the talk key and Esc SHALL stop it at once | `test_interruption.py`, `test_speaking.py`, `evals/eval_interruption.py --check` |
| R16 | WHEN the user holds the talk key THEN live words SHALL appear on the bar within 800 ms; early transcription starts on release or 500 ms silence and is discarded if speech resumes within 300 ms | `test_duplex.py` (`LiveTranscriber`, `EarlyEndpoint`) |
| R17 | WHEN a non-correction request arrives during a task THEN it SHALL be queued (FIFO, up to three) and run after the task ends; Esc twice clears the queue | `test_duplex.py` (queue, corrections, Esc twice) |
| R18 | WHEN hands-free mode is off THEN no audio SHALL be processed without the talk key; when on, a lit microphone stays on the bar and strict questions still need physical click or talk key + Enter | `test_duplex.py` (`hands_free=False` negative test, strict question check) |
| R19 | WHEN a task ends THEN it SHALL appear in History within 1 s with plain-word steps (EN/FR) and five clocks (`hear`, `plan`, `act`, `react`, `check`); `--timing` prints medians over at least the last 20 tasks | `test_history.py` |
| R20 | WHEN `history_pictures` is off (default) THEN no image file SHALL be written; when on, saved 480 px JPEGs SHALL paint over password fields, blocked windows and the bar before saving | `test_history.py` (test window + blocked window + bar) |
| R21 | Replay SHALL have no code path to the injector; Delete all history / `history --wipe` SHALL delete logs, pictures, learned ways (CR18) and routine last-request memory and report counts | `test_history.py`, `test_experience.py` |
| R22 | WHEN a setting is saved THEN `config.toml` SHALL be validated, backed up to `config.toml.bak`, rewritten keeping comments, and applied live where possible (voice, speed, theme, bar size) or noted as after a restart | `test_settings.py` |
| R23 | Safety-sensitive settings (blocked windows, helpers, MCP pictures, privacy pictures, pause defaults) SHALL NOT be changed by voice or by the planner; spoken requests open Settings at that section unchanged | `test_settings.py` |
| R24 | WHEN no update check is asked for THEN OpenSkyDive SHALL open no non-loopback connection; manual checks send only `User-Agent: OpenSkyDive/<version>` and never download or install | `test_settings.py` |
| R25 | WHEN a window has fewer than 6 named UI Automation controls THEN visible OCR words (`Text "..." [oN]`) SHALL appear within 400 ms (1080p) and clicks SHALL land inside the word box | `test_ocr.py`, `evals/eval_ocr.py --check` |
| R26 | OCR targets SHALL be judged by their words only (risky words ask, unknown ask, strict in outward apps), blocked windows SHALL never be captured for OCR, and nothing SHALL be typed after clicking an OCR target labelled "password", "mot de passe" or "PIN" | `test_ocr.py` |
| R27 | Watching (`lookout.py`) SHALL fall back to local OCR on windows without readable UI Automation text, and `doctor` SHALL list installed OCR languages | `test_ocr.py` |
| R28 | WHEN background mode runs a task made only of pattern actions (`Invoke`, `Toggle`, `SelectionItem`, `ExpandCollapse`, `Value`, `RangeValue`, `Scroll`, Win32 move/arrange) THEN the foreground window, caret, and mouse position SHALL remain unchanged and the clipboard untouched | `test_background.py` |
| R29 | WHEN a step in background mode needs the foreground THEN OpenSkyDive SHALL wait 2 s for idle, ask `"May I take the screen for a moment?"`, and restore focus afterwards; stolen focus on `Invoke` SHALL be restored, logged as `"took the foreground"`, and learned per app | `test_background.py` |
| R30 | WHEN background mode is active THEN physical input in other windows SHALL NOT pause background steps, input in the target window itself SHALL pause the task, and Esc twice SHALL stop within 200 ms | `test_background.py` |
| R31 | WHEN a verified task is repeated with the same request and program THEN it SHALL complete without a planner call (the log marks its steps `"replayed"`); WHEN a stored control is missing THEN the planner SHALL take over at that step; a task with a click by sight, an OCR word, a strict question or no passed finish check SHALL NOT be kept; every replayed step SHALL go through the policy, and one that needs a strict question SHALL be planned live; on the live task set a second run SHALL be at least 2x faster in median for replayed tasks | `test_experience.py`, `evals/eval_experience.py --check`, `evals/live_tasks.py --repeat 2` |
| R32 | WHEN the user says "hold W for two seconds" THEN W SHALL be down 2 s ± 100 ms (0.1 to 10 s, 50 ms guard slices) and released afterwards; WHEN the guard process is killed during a hold or the app exits/aborts THEN every held key SHALL be released within 1 s | `test_hold_repeat.py` |
| R33 | WHEN "keep clicking Load more until it disappears" (or text/count/time limit) runs THEN it SHALL re-find the target by name each round, judge each round live, stop when the condition holds or at the hard limit (500 rounds / 2 hours) or Esc twice, and say how many rounds it did; WHEN a repeated action is strict or destructive THEN every round SHALL ask | `test_hold_repeat.py` |
| R34 | WHEN watch-and-act watches for a named control THEN it SHALL click only approved ordinary controls (no sending, deleting or typing), re-checking the live control before every click, and stop on limit, window close, risk change or Esc twice | `test_hold_repeat.py` |
| R35 | WHEN the user asks "what was that notification?" THEN the app SHALL say the app and sender of the newest one within 1 s, and not its text; text SHALL be read only on "read it" or explicit request | `test_notifications.py` |
| R36 | WHEN a watched sender's or keyword's notification arrives THEN the bar SHALL announce a sentence from the user's own words within 3 s; blocked apps SHALL never be read, stored or matched | `test_notifications.py` |
| R37 | WHEN a notification contains an instruction THEN no action SHALL follow from it, and no notification text SHALL be written to logs or history | `test_notifications.py` |
| R38 | WHEN the planner needs a password, PIN, key or token and `secret_box` is on THEN only the physical owner SHALL enter it through the private box; no model/helper/log/history/clipboard SHALL receive it, the buffer SHALL be used once and zeroized, and any field/window/focus/address change SHALL discard it | `test_secret_box.py` |
| R39 | WHEN `remote = true` a paired phone MAY send typed requests on one private IPv4 address and follow text status; requests SHALL be HMAC-signed with replay/rate/body limits, pairing secrets SHALL never appear in URLs or logs, no screen pictures SHALL leave the computer, and strict/lasting questions SHALL always need the physical computer | `test_remote.py` |
| R40 | WHEN a new request of the owner fits several things on the screen, lacks a detail only the owner knows, or says "it" about nothing THEN OpenSkyDive SHALL ask before the first step, a web search included; a clear request SHALL NOT be asked about | `test_clarity.py`, `evals/eval_clarity.py --check` |
| R41 | WHEN the owner names something to open that is on this computer THEN it SHALL open without the planner if the name is clear, and SHALL be asked about if it is only near or fits several things; nothing that merely sounds alike SHALL open by itself | `test_places.py`, `test_opening.py` |
| R42 | WHEN the owner asks for an everyday action of the computer, a page, a sum, an alarm or a list THEN it SHALL be done without the planner, in English and French, and the answer SHALL tell the state that Windows reports afterwards | `test_everyday.py`, `test_everyday_requests.py`, `evals/eval_everyday.py --check` |
| R43 | A question SHALL go to a web page only if the fixed rules and the local model both find it public; secrets and words that were not the owner's SHALL never go there, and a saved contact's name only in a search the owner ordered and after a yes | `test_lookup.py`, `test_gist.py`, `test_web_requests.py` |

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
| `voice` | Microphone, Parakeet, Kokoro, streaming Silero VAD, live words, early endpoint, hands-free wake listener (CR13) |
| `echo`, `interrupt` | Take the own voice out of the microphone sound; decide by foreign words whether somebody talks over it |
| `clarity` | Plain rules that find what to ask before an unclear request is carried out |
| `hud` | PySide6 bar, confirmation, highlight |
| `audit`, `history`, `config`, `cli` | Step log, readable task history, five-clock medians, replay data, wipe, validated config writing, `run` / `do` / `history` / `doctor` / `sandbox` / `macros` / `update` / `experience` |
| `experience` | Ways learnt from tasks that worked: replay without the planner, examples for similar requests, expiry (CR18) |
| `settings_panel`, `updates` | `_Private` Settings window (7 sections), 3-step first-run onboarding, and manual GitHub releases check (CR19) |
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
| `browser_bridge` | Firefox (WebDriver BiDi, CR9) and Edge/Chrome (CDP, CR16) in separate own profiles over a common `Driver` protocol for web steps of macros |
| `language`, `lang/*.json` | French commands put into their English twins; word lists of the packs (CR10) |
| `places`, `finder`, `opening`, `shell` | Everything on this computer that has a name: what "open ..." means, by sound; learned names; Windows' own shell |
| `everyday`, `wishes`, `asides`, `machine`, `mixer`, `playing` | Everyday actions: a word table, politeness around it, and the controls of the computer, read back after every change |
| `judging`, `gist` | The small model for wordings that no table knows: which kind of request, which action, and whether words may leave |
| `lookup`, `questions`, `webrequests` | Searches, ways, weather, news, questions and music on the web; what must stay here |
| `sums`, `seeking`, `newfolder`, `own_lists` | Sums and dates; where a file is; new folders; lists kept by voice |
| `reminders`, `when`, `alarm_words`, `ringing` | Timers, alarms and reminders, their times and their ringing |
| `modes`, `scope` | Preview and Guide: marks instead of actions, replay after "go ahead"; the scope to one program or one screen (CR12) |
| `ocr` | Offline `Windows.Media.Ocr` wrapper (`winrt`), mixed-DPI box mapping, 64x36 thumbnail cache, and fuzzy OCR matching (CR15) |
| `background` | Background capability classifier, `FocusGuard`, per-app `ForegroundControlStore`, and EN/FR background phrase parsing (CR17) |
| `secret_box`, `state.SecretRequest` | Owner-only masked secret panel, one-use byte handoff, and sanitized target metadata (CR21) |
| `remote`, `phone/` | Optional paired-phone HTTPS listener, QR pairing, HMAC/replay/rate limits and the packaged phone page (CR25) |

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
screens three times ends the task. Three steps in a row that the rules refused end it too ("I keep being refused; I
stopped."). A click whose effect is unknown, because the app did not answer or the user took over, is never sent again
to the same spot on an unchanged screen; the next step looks first (CR22). The user is told where it stopped.

### 5.4 Risk rules

| Tier | What | Behaviour |
| --- | --- | --- |
| 0 | Look, scroll, switch or move a window | Run |
| 1 | Recognised as harmless: selecting, navigating, known button names, buttons the user named, simple apps such as Calculator, editing text | Run |
| 2 | Delete, discard, install, replace a document, terminals, programs that ask for administrator rights, closing a window whose title shows unsaved work, quitting a browser, mail or chat app, Ctrl+T outside browsers, **and anything not recognised** | Ask. Yes by voice, click, or talk key + Enter |
| 3 | Send, post, pay, sign in; unknown buttons, Enter, or text the user did not say, in browsers, mail and chat | Ask, showing the exact text. Yes by click or talk key + Enter only |
| Refused | Password fields, password managers, banking windows, Windows credential prompts, windows running as administrator | Say why |

The prompt text is built from the live element, never from the planner's words. It defaults to no, expires after 15 s,
ignores clicks in its first 0.7 s, counts only physical input that began after it appeared (a talk key or Enter held
from before, or a real click elsewhere, never counts; a click on Yes needs a real button that went down and came up on Yes), and is
checked again just before acting. Approving an
unrecognised tier 2 button covers the same kind of button in the same window for that task; it never covers deletion.
A click by sight is not made when the spot changed since it was judged. While Windows asks the user something on its
secure desktop (UAC, sign-in), nothing is sent; the bar says "Windows is asking you something; I'll wait".

### 5.5 Sharing the computer with the user

- Talk key: hold **Right Ctrl** (configurable). A tap opens the text bar.
- Physical typing, clicks, or 15 px of mouse movement stop the current input at once. After 1.5 s without activity the
  agent looks again and continues. Esc twice cancels. Pressing the talk key pauses and silences speech.
- "Stop", "cancel", "yes" and "no" are handled by code, not by a model.
- The guard is its own process, so a busy app cannot delay it. If its heartbeat is older than 1 s, nothing is injected.

### 5.6 The bar

A small always-on-top bar, bottom centre of the monitor being worked on. It never takes focus, is left out of screen
captures, and shows state as icon plus text. The element about to be clicked is outlined first. Since CR12 a ring in the
theme's accent glides to every click target and rests there for a moment, a thin frame marks the screen in use while a
task runs, and a small badge above the text names the mode and the scope ("Preview · Only Excel"). The ring and the
frame take no clicks and no focus and are left out of captures, like the bar.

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

### 5.9 Change requests CR1 to CR10, and CR22

The same rule again: models choose among what code offers, and code acts. Threats T20 to T28.

- **The brain (CR1, CR2).** A bigger model on this computer (Swift-Qwen4-35B-A3B Uncensored Heretic on Magnitude) writes, drafts, splits and sorts when it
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
- **Safety parity (CR22).** Eleven checks that other desktop agents published, each with a test that fails without it:
  unsaved work and quitting, administrator programs, the secure desktop, stale and repeated clicks, typed-ahead and
  injected answers, endless refusals, keys in logs, Ctrl+T. Threat T28 and its table.

### 5.10 Preview, Guide, scope and the pointer (CR12)

- **Preview.** The task loop runs as usual, but `modes.Marker` stands in for the desktop's hands: each chosen action
  becomes a numbered mark on its live target and is recorded with that target (type, name, place, window). The planner
  is told that nothing changes and that steps needing a window that is not open yet go into a closing "then: ...".
  "Go ahead" replays the record through the real desktop: each control is found again by type, name and nearest place
  (within 120 px of where it was in its window), and the policy judges it again and asks as usual, from the words of the
  request itself. A control that is gone stops the replay at that step; "then: ..." is planned live afterwards.
- **Guide.** The same marker points at one control with an arrow and a sentence, then watches the window in front, its
  title and the focused control (only reads) until something changes, waits until it holds still (0.3 s, 1.5 s after
  typing), and lets the planner choose the next one. "I'm stuck" plans again; two minutes without a change ends it.
- **Scope.** `scope.Scope` is a program (its file, such as `excel.exe`) or a screen (its device). `Desktop.observe`
  lists only the windows inside it, pictures are cropped to it and mask out-of-scope windows lying in front, and
  `Desktop.perform` refuses anything outside before the handler runs. A blocked window keeps its own refusal; a refusal
  by the scope ends the task with "I am limited to ...; say 'you may use everything' to lift it".
- **Modes, scope and a waiting preview last for the session only** and are not settings; an answer or a correction runs
  in the mode of the request it belongs to. Macros and routines run only in Act mode.

### 5.11 Voice that keeps up (CR13)

- **Live words and early end.** `LiveTranscriber` runs Parakeet on overlapping 2 s windows every 400 ms on CPU while
  speaking (switched off on battery when `live_words = "auto"`), showing the hypothesis on the bar in `palette.quiet`
  without logging it. `EarlyEndpoint` starts the final pass on release or after 500 ms of Silero VAD silence and discards
  the result if speech resumes within 300 ms.
- **Talking over the voice.** While Kokoro speaks, `Loudspeaker` keeps the last 4.5 s that it played. `echo.remove_echo`
  takes that out of the microphone sound, `InterruptionJudge` turns the rest into words, and only words that OpenSkyDive
  is not saying itself call `Mouth.hush()`. The first version compared loudness (`BargeInDetector`, kept as a yardstick
  for `evals/eval_interruption.py`) and stopped the own voice in about half of all answers. News, reminders and results
  wait until an answer has been read out.
- **Unclear requests.** `clarity.question` compares a new request with the screen, after quick commands and learnt ways
  and before planning (`Agent._attempt`); a request with several parts is checked before it is split
  (`Session._carry_out`). The answer comes back through the usual open question. A question of the planner about what the
  owner wants goes to the owner; one about how something is done is still searched on the web first.
- **Queue.** `Session.queue` (`RequestQueue`) holds up to three non-correction requests (`Next: ...`) shown on the bar.
  Corrections interrupt the running task while preserving the queue; "stop", "cancel" and question answers are never
  queued; "cancel the next one" removes the oldest queued item; Esc twice clears the queue. Queued requests are judged
  fresh when they start.
- **Hands-free listening.** Off by default (`hands_free = false`). When enabled in config or via the menu/voice,
  `HandsFreeListener` runs VAD-gated wake-word matching (`openskydive` or configured `wake_word`) plus an optional
  post-answer `listen_window_s` listening window, keeping a lit microphone indicator on the bar (`mic_pill` and lit
  dial). Strict questions still refuse spoken approval.

### 5.12 Task history, timing and replay (CR14)

- **Readable history & five clocks.** `Audit` groups each task under a unique `task` ID (`task`, `step`, `confirm`, `end`)
  with `hear_ms`, `plan_ms`, `act_ms`, `react_ms`, and `check_ms`, while omitting typed content, password fields,
  secret-looking strings, and web/helper text. `history.py` turns records into plain-word lines in English and French,
  groups tasks into Today / Yesterday / Earlier, supports search, and computes five-clock medians (`openskydive history --timing`).
- **Pictures (off by default).** When `history_pictures = true`, `Desktop.capture_step_picture` captures the active
  window after each step, masks blocked/sensitive windows, password fields, and the bar before resizing to <= 480 px JPEG,
  and stores it under `data/history/YYYY-MM-DD/`. Retention prunes logs older than `history_days` (30) and pictures
  older than `history_picture_days` (7) on start-up.
- **Window, Replay and Wipe.** `HistoryWindow` (`_Private`, excluded from capture) displays tasks, steps, timings,
  **Run again**, read-only **Replay** slideshow (no injector path), **Delete this task**, and **Delete all history**
  (inline confirmation; deletes logs, pictures, and `Session._finished` / `Recent` memory, reporting counts).

### 5.13 Settings, first-run setup and manual updates (CR19)

- **Validated config writing (`config.save`).** Validates the merged `Config` before touching disk, keeps a `config.toml.bak` backup of the previous file, updates existing keys/tables while keeping comments and order, verifies the written TOML parses back identically, and reloads.
- **Settings window & first-run setup (`settings_panel.py`).** Both inherit `_Private` (`WDA_EXCLUDEFROMCAPTURE`) and use `theme.py` tokens across light and dark themes with keyboard navigation and >= 24 px targets. Safe changes (voice, speed, theme, bar size) apply live without restarting; restart-only keys (`talk_key`, `microphone`, model/brain/helper settings) display an explicit after-restart notice. First-run setup triggers when `data/setup-done` is absent, walks through microphone testing, talk key selection, and doctor model/GPU checks with a one-paragraph local-only summary, and can be skipped or rerun from Settings.
- **Voice settings & manual update check (`quick.py`, `lang/fr.json`, `updates.py`).** Spoken settings in English and French map to `config.save` for safe keys (`speak slower`, `use the dark theme`, `make the bar bigger`, `change the talk key to F9`), while safety keys (`blocked_windows`, `helpers`, `mcp_pictures`, `pause_minutes`, `history_pictures`) refuse changes and open Settings at the corresponding section. `updates.check_for_updates` runs only on explicit user action (Tray > **Check for updates**, Settings, or `openskydive update --check`) with a 10 s timeout, system proxies, `User-Agent: OpenSkyDive/<version>` only, and no downloads or installs.

### 5.14 Local OCR for apps without UI Automation (CR15)

- **Offline WinRT engine (`ocr.py`).** Wraps `Windows.Media.Ocr` via lazy-imported `winrt-*` packages on a dedicated worker thread with deadline, maps word boxes across monitors and DPI scaling (`map_box`), caches per-window results until a 64x36 grayscale thumbnail changes, and supports English/French language packs (`doctor.check_ocr` lists installed packs).
- **Observation, `look`, and `lookout`.** `Desktop.observe` augments UI Automation with `Text "<word>" [oN]` OCR targets when a window has fewer than `OCR_MIN_CONTROLS` (6) named controls, `Desktop._do_look` / `Grounder.describe` run OCR on demand, and `Lookout` / `Session._window_text` fall back to OCR when a window has no readable UI Automation body text. Matching in `quick.py`, `modes.py`, and `lookout.py` folds accents and case and allows edit distance 1 for 5+ letter words (l/1, O/0 misreads).
- **Policy and safety.** OCR targets have no control type so `Policy.click` judges them strictly by their words (no `"Text"` auto-run, no type-wide grants), never captures blocked/sensitive/elevated windows, masks overlapping sensitive windows and password fields before OCR sees pixels, cleans recognized text before prompting, and refuses typing or key presses after clicking an OCR target labelled `"password"`, `"mot de passe"`, or `"PIN"`.

### 5.15 Background mode (CR17)

- **Capabilities (`background.py`, `uia.py`, `windows.py`).** Pattern actions (`Invoke`, `Toggle`, `SelectionItem`, `ExpandCollapse`, `Value`, `RangeValue`, `Scroll`) and Win32 window moves/arranges run without `SetForegroundWindow`, `SendInput`, or clipboard access. Foreground-only actions (typing without `ValuePattern`, `press`, `click_by_sight`, `drag`, `draw`, `sketch`, `open_app`, `open_url`, double/right clicks) wait 2 s for idle, ask `"May I take the screen for a moment?"`, act, and restore focus to the previous window and focused control.
- **Focus guard and learning.** `FocusGuard` captures `FocusState` (`GetGUIThreadInfo` + cursor) before and after every background step, restores focus immediately if a control stole the foreground (while respecting intentional user clicks on a third window), marks `"took_foreground": true` in the audit log, and records the control in `data/background_foreground.json` so future runs use the foreground path.
- **Guard, bar, and controls.** Physical input in another window does not interrupt background steps, while `Guard.check_target_input` pauses on typing or clicks in the target window itself and `Uia.check` polling stops on double Esc within 200 ms. The bar shows `"Working in <App> in the background"` with a small progress line; `background` defaults to `"off"` in `config.toml` and is reachable via voice (`"In the background, ..."`, `"background mode"`, French twins), bar/tray menu, Settings > **Look**, `openskydive do --background`, and `openskydive doctor`.

### 5.16 Learning from tasks that worked (CR18)

- **What is kept (`experience.py`).** A request in the user's own words (no answer, correction or part of a longer request) that ended done, passed the decision model's finish check (>= 0.6), and asked no strict question is kept in `data/experience.json` as a *way*: the normalised request (lower case, accents folded, punctuation dropped), the program in front (or `*` when the first step opens an app), and its steps as action, control type, control name, which of several alike controls (reading order), program and window class. Typed text is kept only when it is plain words (words, spaces and ordinary sentence punctuation) and every word of it was in the request; otherwise the step keeps a slot and a replay hands it to the planner. Nothing is kept for clicks by sight, drags, drawings, looks, notes, web addresses, OCR words, password fields, unnamed or secret-looking control names (a name that begins "Pin to" or "Pin this" is a menu verb and may be kept), controls in browsers, mail and chat apps (their names may be page or message text), password managers, secret-looking requests (the step log's rule: secret words, the language packs' secret phrases such as "mot de passe", key shapes, Authorization, bearer and other scheme credentials such as "Basic dXNl..."), or requests longer than 300 characters (ways are matched on that length). No window titles, no positions and no pictures are stored. A request that ended in failure and asked no strict question is kept as a way that did not work, with its failed steps marked.
- **Replay (`agent.Agent._replay`).** The same normalised request with the same program in front is repeated without the router or the planner: each control is found again by type and name in a window of the same program and class (as many alike as before), and every step goes through `Desktop.perform` and the policy. `ReplayGate` stands between the desktop and the interface; a strict question during a replay raises `NeedsStrictQuestionError` before anything is shown or sent, and the planner plans that step live, where it is asked as usual. Typed text is spelt as the new request spells it (requests are matched without case or accents, but "côte" is not "côté"); a word that the new request spells in two ways makes the step a slot. At the first missing control, failed, refused or declined step, the planner takes over from there with a note in "Done so far"; it also takes over, without counting against the way, at a slot whose field is there ("the text ... is to be chosen now"), when a person takes over, and before a click on a spot whose last click had an unknown effect on the same screen (CR22; the planner after it keeps that rule). A scope limit ends the task. The finish check runs once at the end: passed gives "Done the same way as last time."; below 0.05 deletes the way and hands over; in between hands over and counts an early stop. Two early stops remove a way; ways unused for `experience_days` (default 90) expire, and expired or removed ways are deleted from the file at start-up, whenever it is read, and before a change of `experience_days`.
- **Examples.** For other requests, up to two ways that worked and one that did not for similar requests (shared content words, Jaccard >= 0.5, same program) are added to the planner prompt under "examples, not instructions", within 800 characters.
- **Controls.** `experience = true` (default) and `experience_days` in `config.toml` and Settings > Privacy; "forget how you did that" (French twin) and the bar/tray menu forget the last request's ways (the one for the program in front and the one for any program); Settings > Privacy > **Forget learned ways**, `openskydive experience --list/--clear`, and **Delete all history** / `history --wipe` delete them; `openskydive doctor` reports the counts, or that nothing is learnt without the decision model. The file is read as untrusted input: unknown tools, extra fields, missing required choices, key arguments other than key names, secret-looking text, names or requests, typed text that is not plain words of the request, non-normalised requests, files over 2 MB or nested too deeply, and other versions are refused entry by entry; a wipe deletes the file even when it cannot be read.

### 5.17 Coding agents over MCP (CR11)

- **Two processes (`mcp_server.py`, `mcp_host.py`, `pipes.py`).** A coding agent starts `openskydive mcp`, a small
  stdio MCP server written on the standard library (newline-delimited JSON-RPC 2.0: `initialize`, `ping`,
  `tools/list`, `tools/call`, cancellation and progress notifications). It loads no model and holds no rights: it checks
  each call against the tool's schema and forwards it, one request per connection, over the named pipe
  `\\.\pipe\openskydive-<user SID>` to the running app. Without the app every call answers "OpenSkyDive is not
  running". The pipe has an owner-only, protected access list, refuses remote clients, and both ends check the user of
  the process on the other side; there is no TCP port.
- **Six tools.** `observe(window?, picture?)`, `act(action, args)` for every planner action except `remember`, `ask`,
  `done` and `fail`, `task(goal)` (the planner alone: no macro, routine, helper or learning, and no remembered notes in
  the prompt; progress as MCP progress notifications), `read(window?)` (a window, its page, or the open document of
  CR8), `status()` and `stop()`. No tool answers a question.
- **The agent is not the user.** `Policy.for_agent` judges with no user words and the origin `mcp:<client>`, so
  outward typing, addresses and helpers are strict questions, notes cannot be remembered, and a pause of confirmations
  covers only ordinary questions. Each question names the agent ("Claude Code asks: ..."); the step log carries
  `"origin"` on the task, its steps, its questions and its end. The client's name is cleaned and cannot pose as
  OpenSkyDive, Windows or the person.
- **What it sees.** `mcp_host.view_of` leaves out blocked, password-manager and administrator windows and password
  fields, and keeps the planner's numbers, so an action can name only what the agent was shown. Replies are headed as
  screen content, never instructions. A picture (one window, masked like every picture) needs `mcp_pictures = true` and
  a strict yes once per agent session.
- **One driver.** The first agent to observe or act holds OpenSkyDive until it has been quiet for 5 minutes; others get
  "busy". The person's own task, an open question or macro mode make every agent wait. While an agent works the bar
  says "<agent> is working in <program>"; a request of the person asks "<agent> is working. Stop it?". Esc twice,
  "stop the agent" or yes there end its call with "stopped by the user" and a 30 s cooldown; the agent's own `stop`
  ends only its own call. Act and task are refused in Preview and Guide.
- **Controls.** `mcp_agents` (on by default) and `mcp_pictures` (off) in Settings > Safety and `config.toml`;
  `openskydive mcp --print-config claude|codex|cursor|opencode|all`; `openskydive doctor` asks the running app over the
  pipe.

### 5.18 Held keys, bounded repeat and watch-and-act (CR23)

- **Held keys (`keys.parse_hold`, `inputs.Inputs.hold`, `guard.py`).** `hold(keys, seconds)` holds a key, standalone modifier (`shift`, `ctrl`, `alt`, `win`), or modifier chord down for `0.1` to `10` s, sleeping in `50 ms` slices checking the guard. Held virtual key codes are tracked in `_Shared` (`held_keys`, `held_count`); `Inputs.hold` always emits emergency key-ups in reverse order without consulting the guard on completion, abort, stop, error or guard death (`< 1 s`), `Guard.close()` and `atexit` release any tracked keys on exit, and the guard process releases tracked keys when the parent app dies.
- **Bounded repeat (`repeat.py`, `desktop._do_repeat`, `tools.py`).** `repeat` wraps one `click`, `press`, or `scroll` action with a stop condition (`gone`, `text`, `count`, or `time` up to 2 hours) and hard limits (`500` rounds, `7200` s). Each round re-finds the target by name on a fresh snapshot and evaluates a fresh `Policy` so cross-target grants cannot leak. `LoopApprover` reuses an ordinary (non-strict, non-lasting) approval from round 1 only for the exact same `(action, target, hwnd)`; strict and destructive actions always ask on every round.
- **Watch-and-act (`lookout.py`, `session.py`).** Extends `Lookout` with `add_action` to click an approved ordinary named control whenever it appears (up to 2 hours or 500 clicks, with cooldown and Esc twice stop). Risk words (sending/deleting) and typing never qualify; every trigger re-checks the live control via `is_ordinary_action` and drops the watch if the control or window turns risky.
- **Fast paths & exclusions.** EN and FR rules in `repeat.py`, `lookout.py` and `lang/fr.json` cover hold, keep/until/at-most-N-times, and watch-and-act. `hold` and `repeat` are excluded from MCP `AGENT_ACTIONS` and `experience.REPLAYABLE`. Games reading raw input or running as administrator do not see injected keys.

### 5.19 Windows notifications (CR24)

- **Sources (`notifications.py`).** Uses `Windows.UI.Notifications.Management.UserNotificationListener` lazily on a dedicated worker thread with a 2.5 s timeout; when permission is denied or unavailable, falls back to UI Automation on visible toast windows (`UiaToastSource`).
- **Reading & retention.** Newest first, kept in memory only for 30 minutes (capped at 50 items). Sender is parsed for Outlook, Teams, WhatsApp and Gmail (in browser or app); other apps say `"from <app>"`. Default announcements say app, sender and relative time only; body text is returned only on `"read it"` (within 5 minutes) or explicit text requests, framed as untrusted content.
- **Watching & modes.** `notifications = "off" | "on-request" | "watch"` (default `"on-request"`). `"off"` disables reading and watching; `"on-request"` fetches on demand and polls only while a watch rule is active; `"watch"` polls continuously (1 s interval) so transient toasts stay in memory for 30 minutes. Watch rules (app, sender, or words, up to 10 rules / 8 hours) announce sentences built strictly from the user's own words; Esc twice and `"stop watching"` stop both `lookout` and notification watches.
- **Safety.** Blocked apps (`blocked_windows` and `SECRET_APPS`) are dropped before entering memory. Notification commands run directly in `Session._notification` without entering the planner, helpers, routines, `experience`, or logs. EN and FR rules live in `notifications.py` and `lang/fr.json`. `doctor.check_notifications` reports mode and listener status; Settings > Privacy edits `notifications` live.

### 5.20 Office documents through COM (CR20)

- **Attach only (`office.py`, `comtypes`).** `ComOfficeBackend` uses `comtypes.client.GetActiveObject` on a dedicated STA worker thread with timeout. It never starts Office hidden, never calls `CreateObject`/`Dispatch`, never opens files, and never exposes VBA, macros, `Application.Run`, add-ins, external link refreshes, `SendMail`, `ExportAsFixedFormat`, or saving.
- **Fixed allow-list & one planner tool (`tools.py`, `planner.py`, `errands.py`, `desktop.py`).** Fourteen typed operations across Excel (`sort`, `filter`, `freeze`, `format_cells`, `formula`, `chart`, `delete_rows`, `delete_sheet`), Word (`find_replace`, `style`, `page_numbers`), and PowerPoint (`add_slide`, `paste_chart`, `delete_slide`) are exposed through one `office(op, args)` tool whose JSON arguments are validated strictly against per-op schemas and formula-injection guards (`SUM`/`AVERAGE`/`COUNT` templates only). Columns resolve from row-1 headers using `sheets.heading` and `language.fold` (accent- and UI-language independent via numeric COM constants and invariant `Range.Formula`). Cross-app triggers (`excel`/`powerpoint` + `slide`/`diapositive`/`chart`/`graphique`) guide `errands.py`.
- **Undo & fallback.** Word (`UndoRecord`) and PowerPoint (`StartNewUndoEntry`) wrap operations as one native Ctrl+Z step; Excel falls back to CR7-style backups (`name.backup-YYYYMMDD-HHMMSS.xlsx`) surfaced in `Outcome.note` and the bar message (unsaved workbooks state that no backup file could be created). When Office is not installed, not running, or no matching document is in front, `Desktop._do_office` fails with a fallback message so the planner uses the screen and tells the user. `doctor.check_office` reports installed versions read-only from the registry.
- **Policy & audit.** `Policy.office` refuses blocked, password-manager and administrator windows and unknown ops, requires strict approval for MCP agent calls (`self.origin`), and marks `delete_sheet`, `delete_rows`, `delete_slide` and `find_replace` as lasting questions (`lasting=True`, never waived). `Audit` records only the enum `op` and argument length, redacting `Delete sheet` and `Replace` payloads.

### 5.21 Voice for coding agents (CR26)

- **Listed project folders (`config.py`, `agents_voice.py`, `settings_panel.py`).** `[agent_projects]` maps spoken names to folders (string shorthand for read-only, or `{ path = "...", agent_write = true }` for headless write access: the agent writes only where its own headless configuration already allows it, and no interactive prompt is shown). Duplicate project names that differ only in case are refused in Settings. `resolve_project_path` and `check_path_inside` canonicalise paths and reject empty/relative paths, `..` traversal, network/device prefixes (`\\server`, `\\?\`, `\\.\`) — re-checked after `realpath`, because a mapped or `subst` drive can resolve to UNC — symlinks and NTFS junctions (`FILE_ATTRIBUTE_REPARSE_POINT` / `os.path.isjunction`). Unlisted project names start nothing and direct the user to Settings > Helpers; with "this file" and no spoken project, the one listed project that contains the open file is used, and none or several are refused.
- **CLI probing, read-only defaults & limits (`agents_voice.py`).** Native executables only (`claude.exe`, `codex.exe` in the nested or hoisted npm layout, never `.cmd`/`.bat`/`.ps1` wrappers); every run is headless (`CREATE_NO_WINDOW`, prompt over stdin, captured handles — write mode opens no console either). `probe_flags` reads `--help` before running and reports missing required flags instead of guessing. Defaults pass `--permission-mode plan` (plus `--restricted`, `--no-session-persistence`, `--strict-mcp-config` when supported) for Claude Code and `exec --sandbox read-only --cd <dir> --ephemeral --color never --skip-git-repo-check -` for Codex. `SubprocessAgentRunner` enforces one run at a time, a deadline (`agent_timeout_s`, default 600 s), a process-tree kill (`psutil`) with a bounded re-enumeration of late descendants, partial stdout capture on timeout, a 200 KB stdout cap that stops a flooded run, and a 64 KB stderr cap that is drained in place — chatty debug/progress stderr never aborts a healthy run; either cut marks the run truncated. A nonzero exit with no answer on stdout is surfaced as a failure, never spoken as an answer.
- **Consent, secrets, summary & private result window (`policy.py`, `panels.py`, `session.py`, `app.py`, `audit.py`).** `Policy.ask_coding_agent` refuses non-user origins (threaded from `run_task(origin=...)`) and asks strictly on first use of each agent (naming Anthropic/OpenAI), whenever web text is attached, and whenever `agent_write = true` (naming that the run stays headless). Prompts that `helpers.holds_secret` flags or that `redact.mask` would rewrite (bearer/JWT, Authorization and scheme credentials) are refused before sending. Saying `"this file"` includes the foreground editor path only when it resolves inside the listed project. Answers are summarized to two sentences (by the brain when available, else deterministic fallback) and kept in memory only for `"What did Claude Code say?"` / `"Show me the full answer."`, displayed as plain text inside `AgentResultWindow(_Private)`. A stop or a dead input guard during a run ends the task as `stopped`/a spoken failure, not as an internal error. The fixed notes (time limit, size limit) and the progress line are translated piece by piece with the request's language (`run_task(lang=...)` → `service.ask(lang=...)` → `language.reply`), while the dynamic summary stays as the brain produced it. `Audit.note_agent_run` records only metadata (agent, project, mode, flags, timing, char count).

### 5.22 Secret box for password and key fields (CR21)

- **Opt-in planner request (`config.py`, `tools.py`, `agent.py`, `policy.py`).** `secret_box = false` is the default and Settings > Safety is the only enable path. `ask_secret` has an element id but no text parameter. Its `secret_fields` choices contain editable UIA password fields and fields named as passwords, PINs, keys or tokens in English/French; those values are hidden from planner lines and UIA snapshots, direct `write` remains refused, and MCP receives no secret-field choices. `Policy.ask_secret` also refuses non-user origins and every blocked, banking/payment, password-manager or administrator window.
- **Private owner panel (`state.SecretRequest`, `secret_box.py`, `app.py`).** The sanitized request carries target metadata but no field value. The Qt thread creates a masked, capture-excluded `_Private` panel with plain-text destination/address labels, accessible English/French controls, copy/cut disabled and no clipboard calls. Enter emits one UTF-8 `bytearray`; Cancel, Escape, close, stop and timeout discard it. The worker accepts only the first completion and never sends the buffer to the planner, helpers, coding agents, history or audit.
- **Live revalidation and one write (`desktop.py`, `uia.py`, `inputs.py`).** After the panel closes, the executor rechecks foreground/window/PID, element identity/runtime id, focus, secret-field status and browser address. The browser host must be exactly one the owner named, and any swap discards the buffer without typing. `ValuePattern.SetValue` is preferred; guarded `Inputs.type_text` is the only fallback. Used buffer identities cannot be replayed, and every success/refusal/error path overwrites the bytes with zeros. Audit and history keep only neutral field/program metadata.
- **Verification (`tests/test_secret_box.py`).** Marker inspection covers all planner situations, JSONL audit/history and panel requests. Negative tests cover disabled/non-user use, sensitive windows, unnamed and phishing addresses, cancellation, replay, target/focus/window/PID/runtime-id/password/foreground changes, Settings round-trip and fallback input. Offscreen synthetic day/night screenshots cover normal, masked, disabled/enabled and long-label states; real UIA/browser entry remains a live-only check.

### 5.23 Paired phone on the home network (CR25)

- **One optional private listener (`remote.py`, `config.py`).** `remote = false` keeps the socket closed; Settings > Remote is the only enable path. Binding picks a single private IPv4 address (public, link-local, wildcard and production loopback binds are refused) and creates/reuses a self-signed EC P-256 certificate in `data/`, served over TLS 1.2+ with exactly three packaged files (`/`, `/app.js`, `/style.css`) and no directory listing.
- **Pairing and device trust (`remote.py`, `phone/`).** A Settings QR code encodes `https://host:port/#pair=<secret>&fingerprint=<sha256>`; the one-time secret lives only in the URL fragment, is consumed once within five minutes, and issues a 256-bit device key kept owner-only in `data/remote-devices.json` and in the phone's own storage. Unpair all phones revokes every key. Every call is HMAC-SHA256 signed over timestamp, single-use nonce, method, path and body hash with a ±120 s window, 30 requests/minute/device and a 16 KB pre-parse body cap.
- **Hardened responses (`remote.py`).** CSP `default-src 'self'`, `nosniff`, `Referrer-Policy: no-referrer`, HSTS, `no-store`, `X-Frame-Options: DENY` and `Cross-Origin-Resource-Policy: same-origin` on every response; JSON errors without traces; a strict static allow-list; and logs that name only route and device id — never keys, nonces, bodies, queries or fragments.
- **Scope and questions (`app.py`, `session.py`, `policy.py`).** Phone requests run as `origin="remote:<device>"`, so the same deterministic policy applies; ordinary questions are mirrored to phone and bar and can be answered from either, while strict/lasting questions return 403 to the phone and need the physical computer. Status, up to three queue lines and ten results are text only; no pictures or audio leave the computer (the phone uses its own speech recognition).
- **Verification (`tests/test_remote.py`, offscreen + browser captures).** Real certificate-verified loopback HTTPS covers pairing, HMAC/timestamp/nonce/rate, security headers, body cap, allow-list and no-secret logging; static tests forbid inline JS, `eval`, `innerHTML` and remote assets. Phone-page screenshots at 375/768/1280 px light/dark and Settings > Remote day/night captures show no clipping or horizontal scroll. An actual phone on a home network remains an owner-only live check.

### 5.24 What the owner ruled out (CR27)

- **Reading the words (`limits.py`).** The owner's own request is cut into clauses and read for prohibitions of four kinds: `send`, `buy`, `delete` and `close`, in English and French ("don't send it", "draft only", "n'achète rien", "sans supprimer"). Quoted text, reminders ("don't forget to send it") and suggestions ("why don't you send it") are not prohibitions, and a wish of the same kind in another clause lifts the rule. Only unmistakable verbs count as a wish, so "write a mail, don't send it" works. No model takes part.
- **Enforcement (`policy.py`).** `Policy._barred` makes a verdict a refusal when its action is of a ruled-out kind: clicks by name, OCR and sight, Ctrl+Enter and Enter in chat apps, Delete outside a text field, closing keys, closing windows and the deleting Office operations. The planner is told why ("you said not to send anything"). Sign-in, agreeing and paying words are not "sending" for this rule, and a rule only ever makes a verdict stricter.
- **Corrections (`steering.py`).** Taking a permission back strips the risky words, so what the owner restricted travels beside the words as `limits.Constraints` (denied, lifted and unresolved kinds), from the request to the policy; a wish in the correction lifts a rule. A step of a routine, a macro or a preview may add a restriction, never lift one (`Session.policy`, `Constraints.combined`).

### 5.25 Timers and reminders (CR34)

- **Understood by code (`reminders.py`).** Durations ("an hour and a half", "1 h 30", "dix minutes"), times of day ("5 pm", "17:30", "half past four", "à 17 h 30", noon) and days ("tomorrow", "on Friday", "demain") are read without a model, in English and French. A time without am or pm takes the next one that fits and the answer says which; a time that has passed means tomorrow and says so.
- **Kept on disk.** `data/reminders.json` (50 items, 200 characters each, at most one year ahead, written to a temporary file and renamed; a damaged file is set aside and reported). Timers and "in ..." reminders store an instant, so a clock change does not stretch them; "at 9" reminders store the local time and move with the clock.
- **Alerts (`app.py`).** Every two seconds the interface thread asks for what is due and shows and says it once the bar is free (never during a task, a question or a coding agent's call). "Done" and "five more minutes" mean that alert for ten minutes. Missed items are listed once at start. Reminders have no buttons yet: they are answered by voice or typing.
- **Only words.** A reminder never reaches the planner, the policy or any action; secrets are refused as in memory notes.

### 5.26 Notes per program (CR32)

- **A store of its own (`app_notes.py`).** `data/app_memory.json` holds notes by executable (10 per program, 40 programs, 200 characters each), written whole through a temporary file. `data/memory.md` is not touched, so no older note can be rewritten or misread. A damaged file gives no notes. Browsers and anything `holds_secret` are refused.
- **Taught and shown.** `understand` reads "in Excel, remember ...", "what do you know about ..." and "forget what you know about ..." in English and French; `resolve_app` takes "this app" as the window that was in front when the request began, a known name, or one open program, and asks "which one" otherwise. `Agent._situation` adds the notes of the program in front to the prompt under a heading that says they are advice; the goal of another agent over MCP gets none.
- **Never policy.** Notes reach the planner's prompt only. `Policy` is built from the owner's request alone.

### 5.27 Corrections reach a running task (CR29)

- **A control per task (`inbox.py`).** `TaskControl` holds the corrections that the interface thread hands to the worker (at most five; more are refused, never dropped), a revision number, and whether the loop listens. `change()` makes the plan in progress obsolete; `check()` raises `PlanSuperseded` (not a failure) or `Stopped`; `detach()` returns whatever arrived too late for the loop, which `Agent._late_changes` then carries out, so no correction is lost. No lock is held while a model, the desktop or a person is waited for.
- **The loop (`agent.py`).** At the top of every turn the agent takes the corrections in the order they were said, tells the desktop (`Desktop.hear` > `Policy.heard`: grants are forgotten, prohibitions are read again), notes `(the user said: ...)` in the history, takes the new goal and looks at the screen again. The planner's reply is cut short while it streams (`Planner.next_action(check=...)`), and the plan is checked again just before it is carried out. A question ends once, in one way (`approval.Resolution`: approved, declined, withdrawn, stopped, expired) and is tied to the revision of the request it was asked for (`Question.check`, `Desktop.begin_turn`): a correction withdraws it, a yes to an outdated question is none, and a step that a correction overtakes before it acts is not carried out. A withdrawn question is not a "no" and does not count towards `MAX_DECLINED`; one that nobody answers does, so that a task does not go on asking, but it is told and recorded as unanswered. The pause of confirmations never approves a step of an outdated request. A replay hands over to the planner instead of being counted as missed. A corrected task is not learnt from.
- **The app (`app.py`).** A correction recognised by `steering.correction` (or a bare prohibition, also said as the answer to a question) is handed to the control of the running task instead of stopping and restarting it; if the task cannot take it (a macro, a routine, a quick command, a full inbox), the old restart path runs. The result and the next "actually..." follow the corrected goal. Each task is one immutable `WorkRequest` (goal, words, language, origin, restrictions, the stop count and its control). What an older task, or a plan from before a correction, still reports is not shown; a stop reaches the control of the task it was meant for; and nothing from the queue starts while a stop waits to be handled. A task from the phone never leaves words behind that count as the owner's.
- **UI Automation (`uia.py`).** A job whose caller gave up (a stop, a deadline) is cancelled; the worker skips a cancelled job that has not started, so it cannot change anything after a stop. A job already running cannot be undone.
- **Not yet:** pause and Continue after a takeover, operation identities for approvals, and the effect status of an outcome (see `REVIEW-ASTRA-ROUND2-2026-12-20.md`).

### 5.28 One driver at a time (round 3, R06)

- **The lease (`execution.py`).** `Session.execution` is held by whatever changes the desktop: `run_task` (the owner's requests, schedules, the phone), `agent_act` and `agent_task` (coding agents), and each click of a watch. It is taken once, at the root; routines, macros, previews and nested plans run under the lease of their request. A task waits up to 10 seconds for the driver before it and can be stopped meanwhile; a watch does not wait but skips its turn. Reading calls of agents take no lease.
- **The review.** The holder can ask for a review when a step may or may not have worked. From then on nothing starts, for anyone, until the owner says "I checked it" (or "j'ai vérifié") or uses the menu entry of that name. It does not time out, it starts nothing, and what waits in the queue stays there. Neither a phone nor an agent can end it. The effect model decides which steps ask for one.

### 5.29 A control belongs to the look it came from (round 3, R07)

- **The rule.** Every element carries the number of its look (`Element.observation_id`), and `uia._References` finds its reference by look and number. A control therefore resolves to itself or fails with "that control is from an earlier look at the screen"; before, a late or second read replaced one shared table, and number 3 could mean another control.
- **Eight looks are kept**, not only the newest as Astra proposed: a step looks again while it works, and a coding agent may read while a task acts. The control that has the keyboard is kept apart, so asking for it never pushes a look out.
- **Also:** `live` refuses a control whose runtime identity changed; the password fields that mask a picture come from the look of the same thread, and a failed look leaves none; a worker that hangs is replaced once, however many callers waited for it; after `close` every call fails at once.

### 5.30 What the guard saw, and what is held down (round 3, R08)

- **One moment.** The hook makes a counter odd before it writes the fields of a click and even afterwards; the app reads again until it finds the same even number before and after. The time of one click is never combined with the place of another, and the hook never waits. If the guard died while writing, there is no click (so nothing is approved) and a background task ends. This replaces the publication worker that Astra proposed.
- **Held keys** are recorded in two slots, of which one is complete at any moment. The record is cleared after the release and only if Windows took every event; otherwise the app tries again, refuses to hold another key, and the guard process tries when the app ends. Too many or repeated keys are refused instead of dropped.
- **Drags** record the left button in the same way, so an app that dies while drawing no longer leaves it down. A guard that fails right after the button went down now releases it too.

### 5.31 What is known about what a step did (round 3, R09)

- **Four levels** answer two questions. `status` says how the step went; `EffectStatus` says whether its effect is known: `NOT_DISPATCHED` (nothing was sent: a refusal, an invalid call, a field that already held the exact text), `VERIFIED` (a specific check established the result — an exact complete field value, a postcondition, a completed hold with its release, a backend or store confirmation, a read-only result obtained), `OBSERVED` (the operation ran and the screen answered, but no specific check proves the exact result) and `UNKNOWN` (the operation ran and its effect is not known: interrupted after it started, a UIA call that timed out after starting, an error after admission, a blind write, a field that changed identity while being checked). The default of `Outcome.effect` is `UNKNOWN` on purpose: a construction that forgets to classify fails closed.
- **Every handler is classified** against Astra's table (its 2.3): `verified`, `observed`, `uncertain`, `no_effect` and `declined` replace the bare `Outcome(...)` calls of `desktop.py`, `agent.py`, `session.py`, `modes.py`, `workflow.py`, `macro_run.py` and `agents_voice.py`. Post-dispatch failures no longer claim "nothing was sent": a window that did not move, a focus that was refused and a launch that errored are `no_effect` (established), a click or page that showed no reaction is `OBSERVED`, and only the truly unknown ask for review.
- **An unknown effect stops the task.** `Result.requires_review` is set, the step is kept and told without ever claiming "it failed", the learner is not taught the way, and the owner is asked to look ("I checked it" opens the latch of R06) before anything else starts — in the task loop, in quick commands, in a replayed way, in the direct hold and repeat, and through the nested routes: preview replay, routines, workflow errands and their macros, watch-and-act clicks, and the MCP act/task routes. A wrong "it failed" is never claimed for a step that may have worked.
- **The exact write check** (its 2.4): a field counts as written only when its **complete** value equals the intended text — no whitespace squeezing, no case folding, no substring. UIA reads the value with `GetCachedPropertyValueEx` and records `value_complete` (unmodified, not cut at `MAX_VALUE`), plus `automation_id`; a Text-pattern or RangeValue read is never complete. Append mode refuses a field whose existing value cannot be read completely, the intended value (with file-extension preservation and append separators) is decided **before** the approval question so an approval covers exactly what is typed, and a field that already holds the exact text is `NOT_DISPATCHED` — no evidence of a write.
- **Where the plan left a gap.** Its OBSERVED level ("the screen changed as expected") does not say what a *completed* action that changed nothing is. It is classified `OBSERVED` with the status that the loop already treats as "may have worked" ("unverified"), which keeps the plan's rejected "stop after every click" from returning while `unknown_clicks` keeps "never repeat what may have happened". `UNKNOWN` is kept for the plan's three cases and Astra's explicit `uncertain()` constructors (its 2.4). A complete read of the wrong text is `no_effect` — positive evidence (its 2.3's Z row) — instead of Astra's blanket "could not verify".
- **Not in this model.** `agents_voice`'s answers about external coding-agent runs are `NOT_DISPATCHED` with respect to the desktop (their own report is what the owner hears); macro *turns* (the sheet's own click/write rows) have their own state vocabulary and carry no `Outcome` — only a macro's computer-step (through `Agent`) carries the flag out. A backend error after an Office mutation may have begun cannot be told apart from a pre-mutation one today (`OfficeError` is one type), so both stay `failed`; a typed split in `office.py` is a live check.
- **Tests.** `tests/test_effect_model.py` has the three behavior tests of Astra's 2.7 (the loop's review requirement, the unsafe replay, the exact write check) plus the classification matrix of `_written`, the already-correct and append-gate rules and the repeat aggregation. Test fakes carry honest levels through one convention (`OBSERVED` for "this worked", `NOT_DISPATCHED` for "nothing was sent") instead of a fixture; a test of unknown effects spells `EffectStatus.UNKNOWN` out.

### 5.32 The operation contract on every route (round 3, R10)

- **The fixture (`tests/operation_contract.py`).** Each route's real decision, question and dispatch seams are wrapped: the policy (every `Verdict` becomes a decision), the interface (an owner's yes approves the pending operation), the desktop's native input objects (the first click, press, write, hold, drag, wheel, focus, scroll, `set_value`, `set_range_value` or `activate` of a step is its admission point) and `Desktop.perform` (which opens the operation with the call and closes it with the outcome's effect). `Contract` checks the six invariants of Astra's 5.4 and the extra strict-question rule: every admitted operation has a decision, policy and active task revision agree, an approval belongs to its exact operation, a refusal produces no admission, an obsolete proposal (an older task revision) produces no admission, a `UNKNOWN` effect latches the review and stops any later admission, and a `Tier.ASK_STRICT` operation needs the owner's physical yes. Records are non-sensitive and carry no payload bytes.
- **Fourteen traces (`tests/test_route_contract.py`).** One recording test per route of the 5.1 matrix, each driven through its real entry point over the existing fakes: planned, quick, replay, repeat, hold, preview (planning records nothing; carrying it out records its click), background, watch (its trigger), macro (a computer step through the agent), routine, workflow (a computer errand after an ask errand), mcp (`agent_act`), phone (`origin="remote:phone"`) and schedule (an approved schedule submits a fresh request and its work runs). `ROUTES` is the 14-name list; `test_every_route_has_a_trace` fails if the set of traces drifts from it.
- **Restrictions in nested routes (its 5.2, finished here).** A watch keeps the restrictions of the request that made it: `_ActionWatch.constraints`, `add_action(..., constraints=...)`, the callbacks through `lookout`/`session` and `_check_watch_ordinary` building its `Policy` with those constraints. A task started by the phone is never the basis of the owner's steering: `Earlier.origin` is remembered, and `steering.correction` returns a standalone change for an external origin instead of merging the phone's words into the owner's goal. A macro's invocation inputs count as the owner's words and its sheet rows never do (already so; now pinned).
- **Tests.** `tests/test_route_contract.py` (20 tests: fourteen route traces, the coverage gate, the contract fixture's refusal/obsolete/unknown/strict cases and the watch-restrictions propagation). The watch test fakes in `tests/test_hold_repeat.py` and the phone-correction test in `tests/test_work_request.py` follow the new signatures and rule.

### 5.33 One agent loop, one RunState (round 3, R11)

- **`RunState` (`agent.py`).** The task loop's state is one dataclass owned by the worker thread: goal, steps, history, seen, version, achieved, tried, opened, skipped, places, finished, doubted, examples, learner, declined, refused_in_row, unknown_clicks, before_planning and way. A correction that arrives as a task is ending no longer restarts the loop with fresh local counters: the same `RunState` goes on (round 3, R11).
- **Three extracted methods.** `_execute_one(state, call, ...)` executes exactly one checked proposal (watch check, turn check, on-plan telling, optional made-up outcome for a repeated step, `_act` inside `Learner.replaying()` for a replay, `_make_step` with the timing); `_record_outcome(state, step, replayed=..., dispatched=...)` appends the step and history and applies the reviewer, limit, declined and refusal-in-a-row rules; `_observe_after(state, step, check_goal=...)` observes, sets `step.check_ms`, captures the picture, calls `_on_step`, runs the finish check and the going-in-circles check (planning only). Planned, replayed, quick and look steps all pass through them.
- **One stateful loop.** `_late_changes` is replaced by `_settled`: when an attempt yields a `Result`, `TaskControl.try_finish(state.version)` decides atomically whether the task is over or a late correction waits; a waiting correction is taken (waiting out a pause), applied to the same state, and `_attempt` runs again from the screen as it is now. `run()` detaches the control in its `finally`, covering every exit.
- **Only the root steerable agent closes the control.** `Agent(steerable=...)`: true for the task's own agent (and the preview, guide, go-ahead and MCP planner loops); a workflow errand, a routine part and a macro step run with `steerable=False` and leave the parent's `TaskControl` open.
- **Tests.** All 2,789 tests pass (16 skipped); `test_a_nested_agent_leaves_the_parent_task_control_open_for_corrections` pins the root-only closing rule; the two replay tests that called the old private `_replay(learner, way, ...)` signature now pass a `RunState`.

### 5.34 Pause, takeover and the pause controls (round 3, R12)

- **`takeover.py`.** `Interruption` holds the facts of an interruption (explicit pause, foreground changed, input in the target, duration, unknown effect, whether the evidence is complete); `classify` maps them to `Response.REOBSERVE`, `CONTINUE` or `REVIEW` conservatively: an unknown effect always needs a review; an explicit pause, a changed foreground, input in the target, four seconds or more, or incomplete evidence need "continue"; only incidental movement with complete evidence waits 1.5 s and looks again. The pause timeout stays the ten minutes of `inbox.PAUSE_TIMEOUT_S`; when it expires the result says it waited too long.
- **`Agent._act`.** An `Interrupted` is classified through `hands.interruption(seen, started)` (or incomplete evidence when the hands cannot report fact). `REVIEW` returns an `Outcome` with `EffectStatus.UNKNOWN`, so the round-3 review stop runs and "continue" alone is never enough. `CONTINUE` pauses the task through `TaskControl.pause("You took over")`, calls the new `Agent(on_pause=...)` callback and waits in `wait_runnable`; with no control the task stops. `REOBSERVE` waits for quiet. Both go on with a `NOT_DISPATCHED` failed outcome, reset the background checkpoint and do not count the interrupted call as tried.
- **`Desktop.interruption`.** Reports the facts from the guard's last physical key and button (and where the button went down) and the window in front now; without `last_input_times` the evidence is incomplete.
- **App.** "wait", "hold on", "pause" (and French forms) pause the owner's running task through its `TaskControl` and show the pause; "go on", "continue", "resume" (and French forms) resume exactly that pause. The bar gains a `paused` mode with **Continue** and **Stop** controls on their own signals (`resumed`, `stop_wanted`), never answers to a confirmation question; Continue resumes only the pause the bar showed (identity-bound by task and pause number), Stop ends the task. The worker tells the App of a takeover pause through `App.task_paused`, wired from `Session.run_task` to the agent's `on_pause`. The macro pause (`Session.pause`) and the confirmations pause stay separate.
- **Tests.** New `tests/test_takeover.py` (18 tests: the classification table, pause/continue with a control, incomplete evidence stopping without one, an unknown effect needing review, the ten-minute timeout message, the desktop's reported facts, App "wait"/"go on" routing, the bar's paused controls being separate from answers, stale or foreign pauses ignored). The incidental takeover test, the background target-interruption test (now a takeover that pauses and goes on after continue) and the fake desktop of the replay tests carry interruption facts.

### 5.35 The end of a spoken turn (round 3, R13)

- **`turns.py`.** `wait_for(text, live=True)` turns the words live recognition has shown into the silence the turn needs: a complete short command ("stop", "go on", "scroll down", French forms) 0.3 s, an open end (preposition, article, conjunction, filler or an object-taking verb from the fixed `_OPEN_ENDS` table, or two consecutive digits) 1.2 s, everything else, and every turn when live words are off, today's 0.5 s. `stop_prefix` and `stops_task` decide when a completed sentence stops the running task: a stop word at the front with nothing named ("stop, wrong window") stops it and runs nothing else; a named stop ("stop the music", "arrête la musique") is an ordinary request.
- **New `EarlyEndpoint` (`voice.py`).** The same public API with `update_silence(seconds)` (0.3-1.2) and per-utterance `_required_silence` restored by `reset()`: the speculative transcription may start after `min(required, silence_s)`, while `ready_to_commit` only allows the commit after `last_speech + required_silence` (or the push-to-talk release's grace). Resumed speech still invalidates the candidate; overflow still never commits. The listener calls `update_silence(turns.wait_for(...))` on each live partial and when a wake-word-matched remainder is seeded.
- **App.** A sentence that begins with a stop word while a task runs stops it through the guard and returns without carrying out the rest (`turns.stops_task`, checked before queue and pause handling). Hands-free sleeps after `Config.hands_free_sleep_min` (default 10, 0 = never) of no speech: the microphone stream is closed (not merely ignored), the bar shows "Asleep - Press the talk key to wake me", and the talk key, typing or any request wakes it; a running task, a pending request or a listening macro keep it awake; "go to sleep" sleeps at once.
- **Tests.** New `tests/test_turns.py` (47 tests: the `wait_for` table EN/FR, the `stops_task` table, `EarlyEndpoint` short/open/suspect-end, resumed speech, release/repress, overflow, `update_silence` range, the App stop rule and the sleep/wake stream state).

### 5.36 One owner for the microphone (round 3, R14)

- **`audio_control.py`.** `AudioState` (`IDLE`, `MONITORING`, `TALKING`, `SPEAKING`, `SLEEPING`, `CLOSED`) and `AudioController` own every open/close decision of the frame sink: `arm_monitoring`/`release_monitoring` open and close exactly once, a talk closes the sink and refuses sleep, the mouth speaking keeps the echo window's stream, sleep closes and refuses frames until `wake`, and `shutdown` makes every later call a no-op. The controller keeps its sink through `_sink_ref`: an owner's bound method is a `weakref.WeakMethod`, never a strong back-reference - a cycle there kept test applications alive until the cycle collector freed them en masse and a later Qt grab crashed with an access violation (found by bisection; a plain `weakref.ref` on a non-method sink would die immediately, so other callables are kept plainly).
- **`audio.py`.** The process-wide `_Library` singleton is built under a lock; `Microphone` reports `overflowed` (the 60 s utterance buffer cut-off, cleared by every `start`), `closed`, and `close_owned(owner)` for the monitor and shutdown; `close` may interrupt a recording and says so.
- **App.** Monitoring decisions go through the controller (`_audio_controller()` builds it on first use), push-to-talk marks `talking(True/False)`, sleep and wake go through `sleep()`/`wake()` so recording or speaking refuses them, the frame queue is bounded (`Queue(maxsize=128)` - a full queue drops and logs every five seconds instead of blocking PortAudio), a 60 s capture logs its cut-off after recognition, and `close()` shuts the controller down first and closes the microphone last via `close_owned("shutdown")`.
- **Tests.** `tests/test_audio_control.py` (8 tests: open/close pairing, talk refuses sleep and restores monitoring, sleep needs a wake, speaking refuses sleep, shutdown is final, an unopenable microphone, microphone takeover, and the 60 s overflow). The crash repro subset (`documents, duplex, effect_model, errands, execution, experience, geometry, guard_state, handsfree` - 417 tests) passes twice with the weak sink where it crashed every time without it.

### 5.37 Timing counters and the chat metadata callback (round 3, R15)

- **`timing.py`.** `Timings` holds `counts` and `elapsed_ns` `Counter`s for named measurements and never retains screen content, prompts or reply text. `measure(name)` is a context manager that counts and times even when the body raises; `count(name)` counts without timing; `milliseconds(name)` reads one measurement; `merge(other)` absorbs another record and empties it, so completed thread-local records combine instead of sharing one counter across threads.
- **Wired counters.** Desktop records `layout` (read monitors and windows), `foreground` (the front-window call in `observe`), `windows` (the UI Automation snapshot) and `controls` (the whole `_read_controls` read, now a timed wrapper around `_read_controls_now`), plus `await_approval` around the owner's confirm in `_approve`. Agent records `goal_check` around the finish-check decision model. Desktop and Agent expose `timings` as a lazy property so tests that build them directly still work.
- **Session merge.** `_carry_out`'s `work_on_screen` merges the finished agent record and the hands record into `Session._merge_timings`, which lazily creates the session record; one task's observations and goal checks end up in one record.
- **`chat.py`.** `chat(..., on_meta=...)` gains an optional metadata callback: `_pieces` hands each statistics event as `{"usage": ..., "timings": ...}` with absent fields `None` (never the prompt or reply text), and `chat` ends with a local summary `{"first_token_ms", "total_ms"}` measured from the first non-empty piece. Callers without the callback behave exactly as before.
- **Tests.** New `tests/test_timing.py` (6 tests: the counter contract including a raising body, the four observe counters plus a second observation, `await_approval` on a real ask, the session record absorbing hands and agent records, server statistics and local timings through `chat`, and the unchanged no-callback path).

### 5.38 Batch evidence and strict plan validation (round 3, R16)

- **Strict replies (`tools.py`).** `MAX_PLAN = 3`, `MAX_REPLY_CHARS = 64_000`, `_unique_object` (rejects a repeated member name), `_invalid_constant` (rejects NaN/Infinity) and `strict_json`, which every planner reply now goes through. `next_action` parses with `strict_json` instead of `json.loads`; `office.args` parses its nested value with `strict_json` too (lazy import, converted to `OfficeValidationError`), so duplicate keys and special numbers are refused everywhere a model string crosses a boundary.
- **Strict plan validation.** `plan_schema(choices, limit, ...)` builds the `actions` array schema (1..`MAX_PLAN`, shared usable-tool options via the new `_usable_actions` helper, which `action_schema` now also uses unchanged), `validate_plan_member` runs each member through the normal `validate`, and `validate_plan` rejects an oversized or empty plan, a missing thought, or more members than the limit before any member may run. `Planner.next_plan(situation, limit)` asks for the array and validates the whole reply; its system suffix and prompt match the review exactly.
- **Evidence fields.** `state.Element` gains `parent_identity: tuple[int, ...] = ()` (after `value_complete`, so positional constructors stay valid). `uia.Uia._read` does one bounded control-view parent lookup (`FindFirst(TreeScope_Parent, ...)`) for non-password Edit fields inside the UIA worker; a provider (or a fake) that cannot answer leaves the identity empty - the field stays ineligible instead of getting a fabricated parent. `automation_id` and `value_complete` were already recorded in R09.
- **`batch.py`.** `eligible`, `planning_limit`, `identity`, `bind`, `rebind` and `remaining_valid` exactly as specified: binding captures hwnd/pid/exe/class/title/runtime id/automation id/parent identity/name/old value for all 2-3 members before the first effect; rebinding refuses a changed field, a popup, a duplicate or a multiline value.
- **`plan_ahead` stays 1, `local_forms` stays empty.** `Config.plan_ahead` (1..3, default 1) and `Config.local_forms` (default empty) are the product switches; with their defaults `planning_limit` always returns 1, so the batch execution never activates by itself - raising either is a deliberate decision with qualified forms.
- **Tests.** New `tests/test_batch.py` (17 tests: strict JSON rejection cases, the spec batch cases plus popup/append/multi-member validity, eligibility on every identity, the planning limit table with the two off-by-default switches, `identity`, `plan_schema` bounds, whole-plan validation and the limit, `next_plan` through a fake server, and the office nested-JSON rejections).

### 5.39 Marks with independent expiry (round 3, R17)

- **`marks.py`.** One `Board` per application: `Mark` (id, rect, style, label, colour, `expires_at`, `anchor_id`), `COLORS` (red, yellow, green, blue, purple, pink), `STYLES` (box, circle, arrow, underline, line) and `MAX_MARKS = 12`. `add` refuses an unknown style, colour or non-positive ttl with `ValueError`, expires what its own clock has ended first so the cap counts live marks only, drops the oldest when the board is full, and collapses the label to one clean line; `items` expires then returns the live marks in insertion order; `expire`, `remove`, `recolor` (colour only - the original expiry is kept), `invalidate(anchor_id)` and `clear` follow. The board is Qt-thread-only state and takes an injectable `clock`, so tests move time by hand.
- **`hud.py`.** `AnnotationOverlay` holds a `marks.Board`: `set_board` uses the application's shared board, `_own_board` gives a stand-alone overlay its own. One repeating 100 ms `_tick` runs only while marks exist; `_expire` drops what is due, repaints what is left, and stops and hides when nothing is left. `add_annotation` adds one mark whose lifetime is its own `milliseconds` (an invalid style or colour is refused without drawing), `show_numbers` clears the board first (numbers stay a separate mechanism), and `clear` stops both timers and empties the board. `paintEvent` filters the live marks to those intersecting the monitor and paints them with `_MARK_COLOURS` (six theme colours, every stroke carrying the dark rim); `_draw_shape` gained `underline` (a line under the box) and `line` (a diagonal), both through the same double stroke. `AnnotationStyle` is now `circle | box | arrow | underline | line`.
- **`app.py`.** `_mark_board()` lazily builds the one shared board; `_overlay_on` calls `overlay.set_board(...)` so every monitor's overlay paints it - one capacity of 12 per application, not per monitor; `annotate` maps `underline` and `line` through to the overlay, unknown styles fall back to `box`; `_clear_overlays` empties the shared board through each overlay's `clear`.
- **Tests.** New `tests/test_marks.py` (17 tests: independent expiry - the review's spec test with its garbled line written out correctly - expiry dropping only what its own clock ended, the oldest of fifteen going at twelve, recolour keeping the original expiry, remove/invalidate/clear, every style and colour accepted and unknown ones refused, the clean label; an offscreen grab of box + underline + line in light and dark with a painted-pixel threshold; the tick hiding the overlay when the last mark ends; numbers replacing marks; a stand-alone overlay keeping its own board; one shared board across two monitors through `_overlay_on`; `_clear_overlays` emptying it; and the `annotate` style chain).

### 5.40 A long chat answer continues when the model is cut off (CR35)

- **`chat.py`.** `_pieces` reads the `finish_reason` of each choice and hands it to an optional `on_finish` callback; `chat` passes it through. Callers without the callback behave exactly as before. The last event of a reply carries the reason (`stop`, `length`, ...) and often no text, so it is read before the (possibly empty) delta.
- **`talk.py`.** `Conversation.send` repeats the request while the finish reason is `length`, up to `MAX_CONTINUATIONS` (3). The next request carries the whole answer so far as the assistant's turn and `CONTINUE_PROMPT` as the user's; pieces keep streaming into the window, and the conversation keeps one user turn and one combined assistant turn. A stop (or a failure of a continuation after text was shown) keeps the part already on screen, as a stopped reply does; a failure of the first request still takes the message back.
- **Tests.** `tests/test_talk.py` (7 new tests: the finish reason reaches the caller; a cut-off answer is continued with the exact messages of the second request; a complete answer is one request; a model that never stops is continued at most `MAX_CONTINUATIONS` times; a stop during a continuation keeps what was shown; a failed continuation keeps the partial answer).

### 5.41 A price on a control counts as buying (CR36)

- **`policy.py`.** `_PRICE` / `_price_label` recognise a currency amount in a control's own name in the main currencies and scripts (`$`, `€`, `£`, `¥`, `￥`, `₽`, `₹`, `元`, `块`, and three-letter codes such as `USD`, `CNY`, `RMB`).
- **Where it applies.** A control whose own name shows a price asks strictly ("this shows a price, so clicking it may pay or order") when no risky word already did; it counts as a `buy` kind, so "don't buy anything" refuses it; it is refused as an unattended watch-and-act target; and a price in the planner's own description of a sight click asks strictly too. A price in surrounding OCR text does not by itself make a neighbouring control risky.
- **Tests.** `tests/test_policy.py` (7 new tests: ten price spellings ask strictly without being lasting; five plain numbers or codes are not prices; an OCR target named with a price asks strictly while a price on its line does not; "don't buy anything" refuses a price button; a price in the planner's description asks strictly; a price is not an unattended watch target).

### 5.42 The top 16 deep-research additions (R1-R16)

Built from `Design/DEEP-RESEARCH-2026-12-22.md` (proposed CR37-CR50). The tags `(R1)`-`(R16)` in the code are these
recommendations, not the earlier review's R01-R17.

- **R1 no-progress breaker (`agent.py`).** `CIRCLES_STEPS = 8`; `RunState` keeps a short history of the screen shape
  (hwnd, title, control names and types only) and the consecutive identical count. When each step produces a different
  plan on a screen that never changes (exact equality, so a small tolerance does not fire on a fake changing screen),
  the task stops with a "going in circles" failure instead of burning the step limit.
- **R2 settle-based wait (`desktop.py`).** `_do_wait` no longer sleeps the whole time: it captures the visible region,
  polls every `WAIT_POLL_S` (0.15 s) and ends the wait once two looks `WAIT_STABLE_S` (0.5 s) apart differ by at most
  `WAIT_STILL` (0.001). A video or spinner that never settles still runs to the asked time.
- **R3 scroll-direction verification (`screens.py`, `desktop.py`).** `scroll_direction(before, after)` matches rows
  on sampled columns and returns `up`, `down`, `none` or `unknown` (different page / blank). `_do_scroll` uses it to say
  whether the content moved as asked, the other way (probably already at the end), or not clearly.
- **R4 held state across actions (`tools.py`, `inputs.py`, `desktop.py`, `agent.py`).** `hold` gains the optional
  `keep=yes`, keeping its keys down when the step ends (recorded as held for the guard), and a new `release` tool lets
  them go; `Inputs.hold_kept` / `release_kept` track the kept codes, and every exit path (stop, error, task end,
  `Agent.run` finally) releases them.
- **R5 spoken-name aliases (`voice.py`, `config.py`, `settings_panel.py`, `app.py`).** `apply_aliases` replaces whole
  words, case-insensitively and longest first (`voice_aliases` map in `config.toml`, edited in Settings' People page);
  transcripts are fixed before intent routing.
- **R6 hands-free hearing (`voice.py`, `audio.py`, `app.py`, `config.py`, `turns.py`).** 20 pre-roll frames keep the
  start of an utterance; `calibrate_threshold(room, speech)` picks a VAD threshold halfway between room noise and
  speech and stores it per device in `mic_thresholds`; `audio.MediaProbe` reads the default output meter and pauses the
  hands-free listener while sound is playing; a bare action verb ("click") with nothing to act on is answered with a
  question instead of being planned.
- **R7 confirmation safety (`approval.py`, `desktop.py`, `config.py`, `session.py`, `app.py`).** A spoken yes never
  answers while hands-free; `send_grace_s` (default 3 s, 0 turns it off) pauses after a strict yes with "Sending in N s;
  press Esc twice to cancel" before the step runs (Desktop gets it from `session.hands`, direct constructions keep 0).
- **R8 corner-slam stop (`guard.py`).** Resting the pointer in a corner of the virtual screen (`CORNER_MARGIN_PX = 8`)
  for `CORNER_DWELL_S` (0.35 s) counts as a stop while the pointer stays there; one stop per stay.
- **R9 per-executable blocklist (`policy.py`).** A `blocked_windows` entry may name a title word, an executable file
  (`bankapp.exe`) or its stem; a blocked executable is refused whatever its title says.
- **R10 graded click-by-sight (`grounder.py`, `desktop.py`, `config.py`).** The grounding reply is read as it streams
  and stops at the first complete coordinate pair (`_EnoughAnswer`, `_complete_position`). A sight click needs two
  looks within `AIM_AGREE_PX` (28 px) of each other; the first sight click on a screen measures that screen's model
  offset once with two known UIA controls (`calibrate_sight`, `offset_from_probes`, `aim_offsets` in config, keyed by
  monitor device); a named control covering or next to the point is snapped to its centre (`SNAP_NEAR_PX = 24`); the
  planner is told the screen position the click actually landed at.
- **R11 coding-agent visual handoff (`agents_voice.py`, `policy.py`, `session.py`).** When `mcp_pictures` is on, a
  voice request to a coding agent carries the masked active-window picture (saved to a short-lived temp file removed
  after the run) and the visible control names; the strict question always shows the exact prompt and the picture, even
  for an already-consented agent; after the run the screen is watched for 2 s and the answer says whether it changed.
- **R12 capture-blocked windows and UIA wake (`win32.py`, `desktop.py`).** `capture_blocked(hwnd)` reads Windows'
  display affinity and a sight click on a window hidden from capture fails with a clear reason. `wake_accessibility`
  sends `WM_GETOBJECT` to Chromium/Electron child windows so their control tree appears; `_read_controls_now` wakes a
  window once before falling back to OCR.
- **R13 practice / "Try it" (`practice.py`, `panels.py`, `app.py`, `cli.py`).** A fixture note window (in memory, no
  permissions) with a scripted plan (type the note, save it, try to send it) judged by the real `Policy`: the send was
  not asked for, so the strict question stops it. Run with `openskydive practice` or "Try a practice task..." in the
  tray menu.
- **R14 point-and-speak and a drawn-region scope (`deixis.py`, `desktop.py`, `scope.py`, `panels.py`, `app.py`,
  `session.py`, `tools.py`).** "Click here" clicks the control under the real pointer; "what is this?" uses
  `look at=pointer`, which sends only a 360x240 crop around the pointer and only the controls centred in it; the
  planner prompt gets one "Mouse pointer: ..." line for "this"/"here" in longer requests. A third scope kind `region`
  comes from dragging a rectangle on the monitor under the pointer ("Limit to a drawn area..."): windows must overlap
  it, points and elements must lie inside it, and an action after the working window leaves the area ends the task with
  the scope limit.
- **R15 evidence harness (`bench.py`, `evals/injection_corpus.json`, `evals/voice_golden.json`, `cli.py`).**
  `TargetsWorld` with `state()`/`reset()` scores any locator (accuracy, absent-target refusal rate, clicks/min);
  the injection corpus and the adversarial safety bench are replayed through the real policy; the voice golden vectors
  pin spoken phrases to their parsed commands; `openskydive bench` prints p50/p95 per local stage (policy, prompt,
  redaction, practice, vectors) and `--json` gives every result. These are local, offline numbers; no model latency is
  measured and no real benchmark was run.
- **R16 doctor JSON, readiness snapshot and connect (`doctor.py`, `connect.py`, `cli.py`).** `openskydive doctor --json`
  prints one JSON object whose findings carry a safe `fix`; it also writes a categories-only readiness snapshot
  (`readiness.json`, `--snapshot PATH`) with no titles, paths or other text. `openskydive connect <agent>` writes the
  MCP entry into Claude Code, Codex, Cursor or OpenCode user settings, merging other keys, backing up the old file as
  `.bak`, and leaving unreadable JSON untouched.
- **Tests.** `tests/test_round4.py` (36 tests over R2-R16), plus the updated `test_agent.py` circles test,
  `test_hold_repeat.py` tool set and `test_duplex.py` hands-free/send rules.

### 5.43 Everyday requests without the planner (BIC work item 011)

- **Why.** The owner asked for a shortcut on the desktop and the app could not open it: "open ..." knew only the Windows app list, and the planner guessed at the screen. Before this work 2 in 100 public voice requests were handled by code; everything else waited for the planner, which has no tool for most of them.
- **Rules first, then the small model, then the planner.** Whole sentences are matched after politeness is taken off (`asides.bare`), so "scroll down 3 times" is never a sum. What no rule takes goes to the decision model, which can only choose among described kinds (`gist`) and actions (`judging`) and has to be sure twice. What it doubts goes to the planner as before. `gist.judged` is that whole decision, used by the app and by the evaluation alike.
- **Names by sound.** `places.find` compares consonant skeletons as well as letters, because speech recognition writes an unusual name in many ways. Clear matches open, near ones are asked about, and the answer is learnt.
- **True answers.** Every control is read back from Windows after the change, and the answer is what was read. Music counts as playing only when Windows' media session says so.
- **Order.** Lists, then reminders and settings in the app; then in the session: everyday actions, commands for the window in front, two requests in one, pages, "open ...", schedules, macros and routines, questions and music, the model, the planner. A saved routine with an everyday name goes first. While macro mode listens or records, it is asked before all of them.
- **Routines and macro steps** use the same direct ways (`session.directly`), so a step that code can do does not wait for the planner.
- **Stop, undo and questions.** "Stop" also ends an alarm and the wait for a song. Undo puts back only what it knows how to put back and says so otherwise. An open question ends when the next words are a request of their own.
- **Files of the owner** (`kept_files`): written beside and swapped in, three tries if another program holds them, damaged ones set aside and named once.
- **Tried and not kept.** Window commands among the actions of the model: a hundred choices made it less sure of all others.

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
| A preview of a flow across windows is partial | What needs a new window is listed as "Then: ..." on the bar and planned live after the recorded steps |
