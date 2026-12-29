# Results and limits

What was measured, how, and where OpenSkyDive still falls short.

## Tasks

Splitting requests into steps (`evals/eval_errands.py`), 16 December 2026: 17 of 20 and 18 of 20 new requests right on the first run, in about 0.3 seconds each. Both sets were used for improvements afterwards, so these first numbers are the honest ones. A French set, written before its first run (17 December 2026): 12 of 12 with Holo and 12 of 12 with the brain.

Times from single runs on the same day: news and mail draft 10 seconds, a question answered from Wikipedia 6 seconds, a small script with Claude 48 seconds, a web page with Claude about 3 minutes.

Task benchmark (`evals/live_tasks.py --set new`): 18 short tasks in everyday Windows apps and a test window, results checked by code, two monitors, both GPU models, 15 December 2026, before the drawing features were added.

| | Result |
| --- | --- |
| First run, tasks never seen before | 12 of 18 correct |
| After improving the app on these same tasks | 18 of 18 correct, none wrongly reported as done |
| Median time per task | 3.6 s |
| Median time to the first decision | 925 ms |

Expect something closer to the first row on tasks of your own.

On 24 December 2026 the picture work was spread over several processor cores with identical output. Old and new code taking turns in one process, random-noise pictures, 24-thread laptop, no model running:

| Local work | Before | After |
| --- | --- | --- |
| Preparing a 2560x1600 screen for the model | 116.5 ms | 54.3 ms |
| Preparing a 4K screen for the model | 187.5 ms | 66.8 ms |
| Measuring what changed (2560x1600) | 40.0 ms | 21.4 ms |
| Checking which way a page scrolled (2560x1600) | 47.9 ms | 38.5 ms |

The laptop's speed varies about twofold between runs, so only figures measured side by side compare. A step also waits for the model, which these numbers leave out.

On 28 December 2026 a live test failed: the app chose yellow and the Fill tool for a drawn fish but never clicked the fish. Replayed with the real models on a frame of that recording, the vision model pointed inside the fish, and the second look refused it, because a close look at the middle of a large outline shows blank paper:

| Second look at the spot (0.5 is needed) | Close look | Whole shape in view |
| --- | --- | --- |
| "the fish", inside the fish | 0.29 | 0.98 |
| "the water", inside the fish | not measured | 0.07 |
| "the water", just below the waves | 0.72 | 0.97 |

With the new action, the planning model answered "color the fish yellow and the water blue" with fill fish yellow, fill water blue, done. This was a replay with a made-up list of Paint's buttons; the whole task has not been repeated on a real desktop yet.

For parts that touch a thing, the second look has to be sure (0.8). On the recorded fish and on a house and a boat drawn for the test:

| Marked part | Asked for | Score |
| --- | --- | --- |
| fin; strip under it | "the fish" | 0.89; 0.96 |
| eye | "the fish" | 0.95, so details inside a shape are left out by their position instead |
| roof; wall | "the house" | 0.95; 0.99 |
| wall | "the roof" | 0.004 |
| door | "the wall" | 0.71 |
| sail | "the boat" | 0.03, so the sail keeps its colour |

Closing gaps was tried on the recorded drawing with parts of the lines rubbed out: small and wide gaps, three at once, a missing piece of the tail, of the fin and of the head were all closed, in 0.4 to 2.2 seconds.

These are single measurements on a few pictures, not a benchmark.

On 28 and 29 December 2026 two complaints of the owner were measured: the voice stopped in the middle of an answer although nobody had spoken, and unclear requests were guessed at.

Talking over the voice (`evals/eval_interruption.py --check`): made-up rooms, the real voice and speech recognition, sentences not used while building. No real microphone or loudspeaker was involved.

| | Before | After |
| --- | --- | --- |
| Voice cut off by itself, nobody spoke | 54 to 56 of 64 answers | 0 of 64 |
| Voice cut off by coughs and key clicks | 16 of 16 | 0 of 16 |
| Somebody really talks over it: noticed | 23 of 36 | 35 of 36 |

It now takes a median of 0.86 seconds until the voice stops, and 1.70 seconds in nine of ten cases.

Unclear requests (`evals/eval_clarity.py`): made-up screens, the real local models, nothing carried out. "Asked" means before every step. The held-out requests were scored once and not used for improvements:

| | Without the rules | With them |
| --- | --- | --- |
| Unclear requests asked about, development set | 0 of 32 | 30 of 32 |
| Clear requests held up, development set | 0 of 61 | 0 of 61 |
| Unclear requests asked about, held-out set | 3 of 29 | 25 of 29 |
| Clear requests held up, held-out set | 1 of 56 | 1 of 56 |

The two missed development requests ("remind me", "remind me about the contract") never reach the agent in the app: the reminders ask "When?" themselves. The rules take about a millisecond.

## Everyday requests

On 29 December 2026 the owner reported that the app could not open a shortcut on the desktop. Looking further, most everyday requests had no code at all: they waited for the planner, which has no tool for the volume, the weather or an alarm. The tables count requests that are understood and handed to the right action without the planner. Nothing was carried out on a real desktop: this measures understanding, and the actions were tested with stand-ins.

**Requests written by others.** [MASSIVE 1.1](https://github.com/alexa/massive) has requests to voice assistants in many languages. The words and limits were chosen on its training and development parts. The test part stayed sealed until the code was final, and was scored once, on 30 December 2026:

| | Requests for this app | Right | To the planner | Wrong | Private words to a web page | Previous version: taken at all |
| --- | --- | --- | --- | --- | --- | --- |
| English | 1,616 | 1,208 (74.8%) | 401 | 7 | 0 | 16, right or wrong |
| French | 1,616 | 1,126 (69.7%) | 476 | 12 | 2 | 6, right or wrong |

| The 1,358 others in each language | Left to the planner | Taken, and it fits | Wrong | To a web page although of a private kind |
| --- | --- | --- | --- | --- |
| English | 1,136 | 189 | 16 | 17 |
| French | 1,146 | 171 | 19 | 22 |

- "For this app" are 33 kinds of request: weather, news, facts, sums, music, volume, alarms, lists and so on. The 26 others are mail, calendar, orders, social media, lamps and the like, which belong to the planner or to no computer.
- On the first 400 sentences of each development part it was right in 78.4% and 74.6% of the cases, so the development numbers were flattered by four to five points. The numbers in the table are the ones to trust.
- Whatever is not understood goes to the planner as before. It is not lost, but slower and less certain.
- "To a web page although of a private kind" counts by the label of the data set. Many of these are public all the same ("is it Friday"). About a dozen of the 41 in both languages were not: "am I free at four pm" in French, or a new tweet. **After the scoring, a fixed rule was added** that keeps questions about the owner's own time, posts and mailboxes on the computer. It was written from made-up sentences; on the 4,066 development sentences it stops 57 private ones and no public one. The test part was not scored again, so the table shows the version without this rule.
- A wrong action is mostly a near one: "power off", meant for a socket, asks whether to shut the computer down.
- The data set also has fragments that nobody could act on ("google", "none", "remove a list"). They are counted all the same.
- The median time was 104 ms in English and 107 ms in French.

**Phrases made up for this project,** in English and French, `evals/eval_everyday.py --check`, rules and the small model together, after the rule above was added:

| | Actions right | To the planner | Wrong action | Near-misses taken for an action |
| --- | --- | --- | --- | --- |
| Before this work, all sets | 0 of 620 | 619 | 1 | 1 of 480 |
| Development sets (`dev_a`, `dev_b`) | 404 of 420 | 16 | 0 | 0 of 220 |
| Near-misses only, such as "the dark mode of my essay" | - | - | - | 0 of 200 |
| `blind`, first sight, scored once | 166 of 200 | 33 | 1 | 1 of 60 |
| `blind`, after the last improvements | 183 of 200 | 17 | 0 | 0 of 60 |

15 of the 260 sentences in `blind` also were in a development set, so its first score is slightly flattered.

**Names.** 138 spoken requests to open something with an unusual name, written down by the real speech recognition from a synthetic voice: 112 found the right thing, 15 were asked about with the right thing among the answers, 11 were not found, none was wrong.

## Known limits

- Everyday requests in long or unusual sentences may still go to the planner, which is slower and less certain; of public requests to voice assistants, 25% in English and 29% in French do. Lamps, thermostats, calls and orders are beyond it.
- A private question that sounds like a public one can still reach a search page ("latest events" for somebody's own calendar). How often is counted under [Everyday requests](#everyday-requests).
- An alarm rings only while the computer is awake and the app is running. "Every day except tomorrow" is refused with a reason: only days of the week can be left out.
- "Undo that" takes back one thing, the last one. A note about a program cannot be taken back, and the app says so.
- It does not notice every unclear request: 4 of 29 new ones slipped through, such as "add this song to the playlist" with several playlists. It compares words with names, so a thing that is described in other words is left to the planner, which picks one.
- The voice cannot tell you from somebody else in the room: another person or a TV can stop it.
- **It can say "done" when the result is wrong.** For a drawing it checks that the planned lines are on the sheet, not that the picture looks right. Look at the result.
- Drawings come from a library, so every cat looks like the same cat. It cannot copy a photo or a style.
- "Undo that" takes back the last line of a drawing, not all of it.
- Colours are chosen by their English names; in Paint in another language the drawing keeps the current colour, and the app says so. Colouring a drawn thing does nothing there and says so.
- Watching compares words; it does not judge whether something is finished. In a browser the watched tab must stay in front of its window, and the window must not be minimized.
- A routine stops at the first request that fails or needs an answer; after a "no" to one of its parts it goes on with the next.
- Drafts of macros by the small model can be wrong: 5 of 8 new descriptions were right on the first run. Read the summary and say "test it" before you save.
- Corrections, numbers, routines, macros and watching are understood in English and French only; other languages go to the models, which is slower. Macro descriptions in French are drafted well by the brain (9 of 10 French test cases) but less well by Holo alone (5 of 10).
- Long or unfamiliar workflows can get stuck. A task pauses at 20 steps to ask whether to carry on for 20 more (up to a hard cap of 60 steps) and stops earlier if it goes in circles.
- A preview of a task that opens windows or dialogs is only partial: what needs the new window is listed as "Then: ..." and planned only once it is there. In Guide, the next pointer comes once the screen has held still for 0.3 s (1.5 s after typing), has been read, and the planner has chosen (about 0.7 s per step); how well Guide points has an eval (`uv run python evals/eval_guide.py`, ten cases in Settings and Paint) that has not been run yet.
- From Google News it reads headlines, sources and times, not the articles.
- A draft is handed to Gmail inside a web address, so its text also ends up in your browser history.
- "The program works" means that its last check in the sandbox passed. The model wrote that check too, so try the program before you rely on it.
- MiMo Flash finished a photo renaming script here but not a tic tac toe page.
- Schedules only ask; they never run anything unattended.
- Hands-free wake-word detection uses local Silero VAD + Parakeet on CPU (no extra downloaded wake-word model); live words (`live_words = "auto"`) switch off automatically on battery.
- Windows running as administrator cannot be controlled when OpenSkyDive runs as a normal user (by design). Games that read raw input or run as administrator will not see injected keys (including held keys).

## Demo: drawing in Paint

| "Draw a sailboat on the water" | "Draw a house with a door, two windows and a sun" |
| --- | --- |
| ![A sailboat with two sails and a flag on blue waves in Microsoft Paint](media/01-sailboat.png) | ![A brown house with a door, two windows and a green ground line under a yellow sun](media/02-house-and-sun.png) |

More spoken requests from the same test: a cat next to a Christmas tree, a big whale and three small fish, a lighthouse by the sea with two sailboats, and a dinosaur under a rainbow, followed by "Now draw a rocket", which went into the free space.

![Four drawings made in Paint: cat and tree, whale and fish, lighthouse and boats, rocket and dinosaur with a rainbow](media/03-more-drawings.png)

### How it draws

In the first version the model had to invent every coordinate. A plain house worked, a sailboat became a heap of lines. Small models know what belongs in a picture, but not where a line has to go, so the work is now split:

1. Holo names the things, their number, size, place and colour. Its answer is limited to a fixed form.
2. Code looks up each thing in a library of 343 line drawings and does the layout: sizes, spacing, ground or water line, and room around what is already on the sheet.
3. The app chooses the brush and the colours in Paint, draws with the real mouse pointer, and goes on where it stopped if you take the mouse for a moment.
4. Afterwards it follows every planned line on the screen. Less than 90% there counts as failed.

A thing that is not in the library is improvised by the model. That rarely looks right, and the app says so.

### How well it works

| Check, 16 December 2026 | Result |
| --- | --- |
| Pictures planned from requests never tried before, first run, judged by eye | 30 of 36 right |
| The ten pictures requested by voice in real Paint, after the app was improved on such requests | 10 of 10 right, 6 to 17 seconds each |

The six misses were things drawn twice, boats in the sky, a whale as small as a fish, and improvised things nobody would recognise. The first three kinds are fixed. The requests are in `evals/sketch_cases.json` (sets `final` and `spoken`).

About the captures: the voice was synthetic and fed in where the microphone normally is; recognition, planning, mouse and bar are the real app. Only Holo was running, because there was not enough free GPU memory for d1-2B. Paint's account photo is covered.

## Speed of the local work

Every step also needs local work around the models: reading the screen, building the prompt, checking the result. Measured on 23 December 2026 with `evals/bench_hot_paths.py`, before and after a round of optimization, on made-up data and without any model:

| Stage | Before | After |
| --- | --- | --- |
| Checking that a drawing is really there (1600x1000) | 345.7 ms | 56.7 ms |
| Reading a window with 400 controls | 52.8 ms | 27.2 ms |
| Checking which way a page scrolled (2560x1600) | 33.5 ms | 16.8 ms |
| Building the text for one planning step | 3.08 ms | 0.47 ms |
| 20 s of hands-free listening with live words | 106.7 ms | 13.9 ms |

The results of each stage are the same as before; `tests/test_hot_paths.py` compares them with the old formulas. These numbers leave out the time of the planner model, so they do not say how much shorter a whole task gets: that has not been measured.

The next spoken sentence is now made while the current one plays. The pause that used to be there was as long as the voice model needed for a sentence.

A second optimization round (CR53 & CR54, 27 December 2026) cut redundant work across prompts, drawing checks, scroll checks, audio capture, SSL context reuse, store caching, and single-pass window enumeration while keeping R10's two-look sight check intact. Measured on the same laptop with `evals/bench_hot_paths.py --runs 20` (no model running):

| Stage | Before (CR53/54) | After (CR53/54) |
| --- | --- | --- |
| Building the text for one planning step | 2.009 ms | 0.863 ms (2.3x) |
| Building the action grammar schema | 0.042 ms | 0.016 ms (2.6x) |
| Describing a screen change | 0.220 ms | 0.029 ms (7.6x) |
| Preparing a 2560x1600 screen for the model | 45.784 ms | 42.425 ms |
| Preparing a 4K screen for the model | 61.578 ms | 57.214 ms |
| Checking which way a page scrolled (2560x1600) | 38.052 ms | 15.461 ms (2.5x) |
| Checking that a drawing is really there (1600x1000) | 134.263 ms | 39.916 ms (3.4x) |
| 20 s of hands-free listening with live words | 17.380 ms | 5.852 ms (3.0x) |
| Silence between sentences (p95) | 0.587 ms | 0.085 ms (6.9x) |

Six new regression stages were added to `evals/bench_hot_paths.py` in the same run: `prompt: KV prefix shared share` (0.053 ms, asserting >=70% shared prefix across consecutive steps), `uia: beyond=True (no missing words)` (48.424 ms, skipping the offscreen walk), `speech: BargeInDetector 100 frames` (21.094 ms), `http: 5x local_client SSL reuse` (0.396 ms), `store: ExperienceStore 200-way cache hit` (1.234 ms), and `windows: single-pass observe enumeration` (0.062 ms). `changed_fraction` moved from 22.162 ms to 26.699 ms after removing nested thread-pool submission to prevent concurrent pool-starvation deadlocks.

## What the bench covers

**What `openskydive bench` measures, and what it does not.** The bench is offline and deterministic: p50/p95 cover only local work (policy decisions, prompt building, redaction, command parsing, the practice task), and the targets world is synthetic ground truth with a reference locator. As of 27 December 2026 (CR58), `openskydive bench` passes 8/8 synthetic targets (3/3 absent refused), 9/9 prompt-injection fixtures, 16/16 adversarial safety bench checks, 20/20 voice golden vectors (including multilingual stops and French dangling verbs), and 4/4 watcher-judgment fixtures. No model latency or model accuracy is measured there; numbers quoted from the deep-research reports are what those projects report, not measurements of OpenSkyDive. With `mcp_pictures` on, a voice request to a coding agent also carries the masked active-window picture and the visible control names; the strict question shows the exact prompt and picture, and the screen is watched for 2 s after the run.
