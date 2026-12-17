# OpenSkyDive

Speak or type what you want done on your Windows laptop, and OpenSkyDive operates your apps locally on every monitor. Speech recognition, planning, vision and the voice all run on your own CPU and GPU. Nothing goes to another model unless you switch on an optional helper (Claude, MiMo or Poe) in the settings.

![OpenSkyDive draws a sailboat in Microsoft Paint after the spoken request "Draw a sailboat on the water"](docs/media/draw-a-sailboat.gif)

*Real captures of the spoken request "Draw a sailboat on the water" in Microsoft Paint on an RTX 5080 Laptop. Twelve captured frames; the whole task took 12 seconds.*

## Requirements

- Windows 11 (x64)
- Python 3.12 (managed automatically by `uv`)
- [uv](https://docs.astral.sh/uv/) (`winget install astral-sh.uv`)
- NVIDIA GPU with CUDA support:
  - ~8 GB free VRAM to run both **Holo3.1-4B** (planner and vision) and **LiquidAI d1-2B** (request router / finish check)
  - ~5 GB free VRAM to run **Holo3.1-4B** alone (if VRAM is tighter, d1-2B is skipped automatically and OpenSkyDive explains what is off)
- Microphone (optional; typed requests work without one) and speakers (optional; replies are always shown on the bar)
- Only for writing programs: Docker Desktop, and `uv run openskydive sandbox` once to build the sandbox
- Only for mail drafts: a browser that is signed in to Gmail

## Quick start

1. Run `setup.bat` (installs dependencies with `uv sync`, downloads and SHA-256-verifies the models and `llama.cpp` engine into `models/`, and runs `openskydive doctor`).
2. Start the app by double-clicking `OpenSkyDive.bat` (or running `uv run openskydive run`).

## Controls

| Input | Action |
| --- | --- |
| Hold **Right Alt** | Record speech; release to transcribe and run (configurable `talk_key` in `config.toml`: e.g. `f9`, `right ctrl`) |
| Tap **Right Alt** | Open the typed request bar |
| Move mouse >= 15 px or press a physical key | Immediately pause injected input; resumes after 1.5 s of idle |
| Press **Esc** | Silence speech and clear annotations and numbers; press **Esc** twice (within 0.6 s) to cancel the active task, or to stop watching if no task is running |
| Speak during a task | A correction such as "no, type good morning instead" changes the task; any other request replaces it |
| Tray menu > **Start with Windows** | Start at sign-in, without a console window; off by default |
| Confirmation prompt | Standard actions: click **Yes**, press **talk key + Enter**, or say "yes". Strict actions (sending, unknown web/mail clicks, non-user text): physical click or **talk key + Enter** only |

## Capabilities

- **Desktop & web control**: Open apps (`open_app`) or web addresses (`open_url`), focus/move/tile windows across mixed-DPI monitors, click UI Automation controls or visual targets (`click_by_sight`), type text, press shortcuts, scroll, and wait briefly for slow apps (`wait`).
- **Pictures**: Draw things and whole scenes in colour in MS Paint (`sketch`), such as "a lighthouse by the sea with two sailboats".
- **Exact shapes & mouse drag**: Draw lines, rectangles, triangles, polylines, polygons, circles, ellipses, and arcs (`draw`), or drag sliders and items (`drag`), with continuous guard checks and automatic mouse-button release on abort.
- **Everyday commands without the model**: "scroll down", "undo that", "open Paint", "close this tab", "maximize the window" and similar are recognised by code and start at once. So is "click Save" when exactly one control has that name. "Again" and "a little more" repeat the last one. The same safety rules apply.
- **Numbers on the screen**: "Show numbers" puts a number on everything that can be clicked; then say "click 7". They go after 30 seconds or with the next action. A number that is gone is never guessed.
- **Routines**: "When I say good night, minimize everything", or "save the last two requests as a routine called morning". Say the name to run it. Also: "list my routines", "delete the routine morning". They are kept in `data/routines.json`.
- **Macros**: "Enter macro mode", then describe or show a task with several steps, such as going through the rows of a Google Sheet. OpenSkyDive writes the steps down, with inputs, loops and conditions. You check and change them, and save them under a name. Later: "Run the sheet link checker macro for the first 15 rows." With preview, pause and cancel. See [docs/MACROS.md](docs/MACROS.md).
- **Files by name**: "Open the budget spreadsheet", "open the PDF I downloaded yesterday", "show me the holiday photos", "open report.docx". OpenSkyDive looks in Documents, Desktop and Downloads (and the folders in `macro_folders`); names and dates are kept in memory only, for ten minutes. One clear match opens with its usual program; otherwise you get up to five with their folder and date, and say "open 2". "Open Excel" still opens the program. Programs and scripts are never opened this way.
- **Excel and CSV in macros**: a macro's sheet can be a file on this computer instead of a Google Sheet, such as `links.xlsx`, `Documents/links.xlsx#Links` (one tab) or `links.csv`. Rows are read and written without the browser. Before the first write a copy of the file is kept beside it (`links.backup-<time>.xlsx`); a file that is open in Excel is not written; a file that someone changes during the run stops it. Formulas in other cells stay, but charts, pictures and pivot tables may be lost when the file is written back; the copy still has them. Only `.xlsx` and `.csv`: files with macros (`.xlsm`) and old `.xls` are refused.
- **Schedules**: "Every Monday at 9, run the price checker macro", "every weekday at 8:30 run the routine good morning", "on the 1st of every month at 9 run the invoices macro", "when I unlock the computer, run the routine good morning", "each time a PDF lands in Downloads, run the invoice filer macro". Only saved macros and routines can be scheduled. When one is due and you have not typed or moved the mouse for 5 seconds, the bar asks "Run ... now?"; only a click on Yes starts it, as if you had just said it. Nothing runs unattended. A run that fell due while OpenSkyDive was closed is reported, not run (after sleep, up to one hour late still counts). Schedules expire after six months: "renew schedule ...". Also: "list my schedules", "pause all schedules", "resume schedules", "delete the schedule ...". They are kept in `data/schedule.json`.
- **French**: everyday commands, corrections, numbers, routines, macros, schedules and watching also work in French, without the model, exactly like their English twins: "Fais défiler vers le bas", "ferme cet onglet", "clique sur sept", "lance la macro vérificateur de liens pour les quinze premières lignes", "tous les lundis à 9 h, lance la macro prix", "préviens-moi quand la page dit expédié", "non, n'envoie pas". "Arrête", "stop", "oui", "non" and "annule" are understood by code, as in English. The bar shows what you said; short answers such as "C'est fait." come back in French, and the models answer in the language you used. Accents do not matter in names ("vérificateur" = "verificateur"). French button words such as "Envoyer", "Supprimer" or "Passer la commande" ask first, like their English twins; that list has not yet been checked by a native speaker. A French request that matches no command goes to the models as it is. The French words live in `src/openskydive/lang/fr.json`.
- **Browser bridge for macros** (`browser_bridge = "own-profile"`, off by default): web steps of macros go through "the OpenSkyDive browser", Firefox in a profile of its own that OpenSkyDive controls over its automation port on this computer. A page that answers "404" or "500" fails its row with that code, "the first result" skips ads by the page's own markers, and waiting ends when the page has loaded instead of when it looks still. OpenSkyDive asks once per start before it opens that browser; sign in there once to the sites you automate. Its profile keeps no passwords. Clicks are still judged by the same safety rules, and if you close that browser the next step goes on in your normal browser and says so. Firefox 129 or later is needed (tested with 162). Typing into forms, downloads and Google Sheets still go through the screen.
- **Long documents**: "Summarize this PDF in five points", "when does the contract that is open end?", "what does this document say about pets?". The open PDF, Word (`.docx`) or text file is read whole, from the file itself, if it is in Documents, Desktop, Downloads or a folder in `macro_folders`; a long web page is read whole from the browser. What fits the model is given as it is; a longer document is summarized part by part first, and the parts that share the most words with the question are added word for word. The answer names the page or section it comes from, such as "(page 4)". Scanned PDFs without text cannot be read and say so. With the brain (`brain = "strata"`) about five times as much text fits at once.
- **Watching**: "Tell me when the page says order shipped". It reads the window every 3 seconds while you work in another one, for up to 2 hours. Also: "when ... disappears", "when the page changes", "stop watching".
- **Requests with several steps**: "Look at the news about AI on Google News, then draft a mail to Marek about it". It reads Google News, Google, Wikipedia or the page that is open, and turns what it found into an answer, a Gmail draft or a text in Notepad. Other steps are done on the screen as usual.
- **Small programs**: "Write a script that finds duplicate files". A model writes it, a sandbox without network or access to your files runs it, and errors go back to the model until the check passes. The result is put into `data/workshop/` and the folder is opened.
- **"Show me" on-screen annotations**: Highlight UI targets with click-through circles, boxes, arrows, and labels (`annotate` / `clear_annotations`) excluded from screen captures.
- **Persistent local memory**: Save non-secret user preferences locally in `data/memory.md` (`remember`), inspect or clear them via the tray menu or `openskydive memory --clear`.

## CLI commands

Run from the project folder (the one with `pyproject.toml`):

```powershell
uv run openskydive run                 # start the floating bar and listen for the talk key (default)
uv run openskydive do "open Notepad"   # carry out one or more typed tasks in order
uv run openskydive do --no-questions "check calculator"  # decline all confirmation prompts automatically
uv run openskydive doctor              # check models, GPU memory, microphone, screens, guard, and rights
uv run openskydive sandbox             # build the sandbox for programs (needs Docker and, once, the internet)
uv run openskydive macros              # list the saved macros; add a name to see its steps and inputs
uv run openskydive memory              # inspect saved local preferences (--clear to erase)
```

`OpenSkyDive.bat` forwards any command-line arguments (for example `OpenSkyDive.bat doctor`), or launches `openskydive run` with no arguments.

## Configuration

Copy `config.example.toml` to `config.toml` to change `talk_key`, `speak`, `voice`, `speech_speed`, `action_speed` (`"deliberate"`, `"balanced"`, or `"fast"`), `microphone`, `theme`, `use_decision_model`, `blocked_windows`, or per-app `[tips]`.

For mails, `your_name` signs them and `[contacts]` links the names that you say to addresses. For programs and questions to other models there are `helpers`, `coder` and `skills`; see below.

**A bigger local model (optional).** With `brain = "strata"`, texts, macro drafts, request splitting and local programs go to a bigger model on this computer, such as Qwen4-35B-A3B served by [Strata](https://github.com/Niko1221/Strata) at `brain_url`. Holo keeps seeing and clicking. Nothing leaves the computer: the address must be `127.0.0.1` or `[::1]`. If the bigger model stops answering, Holo takes over and the app says so once; it is tried again a minute later. `openskydive doctor` shows which model answers, and the step log records which model served each job. Measured on 17 December 2026 with Swift-Qwen4-35B-A3B Heretic UD-IQ4_XS beside Holo: macro drafts 10 of 10 and 8 of 8 new descriptions (Holo: 6 of 8), request splitting 10 of 10 and 19 of 20, French requests 12 of 12 and macro drafts 8 of 10, about 1.4 s and 0.8 s per draft and split (Holo: 0.8 s and 0.3 s), about 125 tokens a second. For that speed, run Swift with the base Qwen4 draft head (`mtp-rt-blk40`, Q4_K) and 3 drafted tokens: Swift's own Q5_K draft head was about a third slower on this RTX 5080 Laptop, with the same answers. Run the evals against it with `--brain http://127.0.0.1:8080`.

**Which models fit together.** Holo comes first, then the brain, then d1-2B: the brain gains more per gigabyte. When d1-2B does not fit beside the brain, the brain also sorts requests into act, answer, look and ask (27 of 28 on the held-out set, d1-2B 24 of 28, but about 0.45 s instead of 27 ms); it never judges pictures, so it can never veto a click by sight. With `brain_start = "auto"` the app starts Strata itself after Holo (about 30 s) and stops it when it closes; a Strata server that was already running is used and never stopped. Every 30 seconds the app reads the free RAM and says once when less than 3 GB of RAM or 4 GB of commit is left; it never stops anything by itself. `openskydive doctor` shows free GPU memory and RAM and the line-up, or the `--vram-reserve-mib` to give a Strata server that you start yourself so that Holo still fits.

Copy `instructions.example.md` to `instructions.md` to add standing preferences for the planner.

Both files are optional and ignored by git.

## Several steps, mails and programs

The local model only names the steps, such as "read Google News about AI" and "mail to Marek". Code opens the pages, copies the headlines word for word, and fills in Gmail.

- **A mail is never sent.** The draft stays open for you to check and send. If Gmail knows several addresses for a name, the list stays open and you click the right one.
- **Other models are off by default.** List them in `config.toml` to use them:

| Helper | What it needs | Where the text goes |
| --- | --- | --- |
| `claude` | Claude Code, signed in | Anthropic |
| `mimo` | the MiMo command line program, signed in | Xiaomi |
| `poe` | a key in `.poe.env` in your user folder | Poe; every request has a limit in points |

- `coder` sets who writes programs. The local model manages short scripts but not web pages. Name another one to use it once: "... with MiMo".
- `skills` lists folders with Claude Code skills. The model sees their names and descriptions and can ask for the text; say "use the frontend design skill" to hand one over at once.
- Text goes to a helper without a question only if you named the helper and the text is your own words. Anything else asks first, above all text from web pages. Texts that contain something like a key are refused.
- Claude and MiMo are started without any tools, in an empty folder, and only return text. What they write runs in the sandbox and nowhere else.

## Safety and privacy

- **Local by default**: All calls to the local models go through `openskydive.loopback.local_client`, which rejects any non-loopback address (including `localhost` hostname resolution), disables proxies, disables redirects, and attaches a per-run random API key via environment variables. `llama-server` is started with `LLAMA_ARG_OFFLINE=1` and bound inside a Windows job object. Only the optional helpers (`openskydive.helpers`) contact other models, and none is on by default.
- **Sandbox for programs**: A Docker container without network, without any folder of yours, read-only except for its work folder, as an ordinary user without special rights, limited in memory, processor and time. File names that come out are checked one by one.
- **Pages are content, not orders**: What a page says is marked as content for the model. Permissions, the search words and the recipient of a mail are checked against your own words.
- **Deterministic policy**: `openskydive.policy.Policy` judges the live target reported by Windows UI Automation (never planner-supplied wording). Password fields, password managers, banking/payment titles, and elevated (admin) windows are refused. Sending, deleting, terminals, and unknown controls ask first.
- **Process-isolated input guard**: A dedicated guard process watches low-level keyboard/mouse hooks with a 100 ms heartbeat; if the guard stalls (> 1 s) or dies, all input injection stops.
- **Verified downloads**: `scripts/fetch_models.py` checks byte sizes and SHA-256 digests against `models.lock.json` and verifies unpacked `llama.cpp` binaries one by one.
- **Sensitive-window visual masking**: Visible password managers, blocked banking/payment titles, and elevated windows are masked with dark rectangles before frames reach the vision model.
- **Routines and watching give no extra rights**: Only your own requests make a routine, and each of its requests is checked as if you had just said it. Passwords and card numbers are not saved. A watched page can only trigger a sentence made from your own words. "No, don't send it" takes back an earlier permission to send.
- **Macros give no extra rights either**: A macro is a checked list of steps, not a program. It is saved only after you approved it, runs under the same rules as a spoken request, and asks once before it opens the addresses of a sheet. What a sheet or a page says never becomes an order.
- **No content on disk**: Screenshots and audio live in memory only. Daily step logs in `data/log/` record timings and string lengths instead of text, and prune entries older than 14 days. Macros and routines hold the steps and usual values that you approved. Optional remembered preferences in `data/memory.md` are policy-gated (secrets and untrusted screen text are refused/asked) and can be cleared anytime.

The design and its reasons are in [docs/PLAN.md](docs/PLAN.md); threats and their controls, with the tests that check them, in [docs/THREAT-MODEL.md](docs/THREAT-MODEL.md).

## Demo: drawing in Paint

| "Draw a sailboat on the water" | "Draw a house with a door, two windows and a sun" |
| --- | --- |
| ![A sailboat with two sails and a flag on blue waves in Microsoft Paint](docs/media/01-sailboat.png) | ![A brown house with a door, two windows and a green ground line under a yellow sun](docs/media/02-house-and-sun.png) |

More spoken requests from the same test: a cat next to a Christmas tree, a big whale and three small fish, a lighthouse by the sea with two sailboats, and a dinosaur under a rainbow, followed by "Now draw a rocket", which went into the free space.

![Four drawings made in Paint: cat and tree, whale and fish, lighthouse and boats, rocket and dinosaur with a rainbow](docs/media/03-more-drawings.png)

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

## Measured performance and current limits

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

Known limits:

- **It can say "done" when the result is wrong.** For a drawing it checks that the planned lines are on the sheet, not that the picture looks right. Look at the result.
- Drawings come from a library, so every cat looks like the same cat. It cannot copy a photo or a style.
- "Undo that" takes back the last line of a drawing, not all of it.
- Colours are chosen by their English names; in Paint in another language the drawing keeps the current colour, and the app says so.
- Watching compares words; it does not judge whether something is finished. In a browser the watched tab must stay in front of its window, and the window must not be minimized.
- A routine stops at the first request that fails or needs an answer.
- Drafts of macros by the small model can be wrong: 5 of 8 new descriptions were right on the first run. Read the summary and say "test it" before you save.
- Corrections, numbers, routines, macros and watching are understood in English and French only; other languages go to the models, which is slower. Macro descriptions in French are drafted well by the brain (9 of 10 French test cases) but less well by Holo alone (5 of 10).
- Long or unfamiliar workflows can get stuck. A task ends after 20 steps at the latest and says where it stopped.
- From Google News it reads headlines, sources and times, not the articles.
- A draft is handed to Gmail inside a web address, so its text also ends up in your browser history.
- "The program works" means that its last check in the sandbox passed. The model wrote that check too, so try the program before you rely on it.
- MiMo Flash finished a photo renaming script here but not a tic tac toe page.
- No wake word or full-duplex voice. Schedules only ask; they never run anything unattended.
- Windows running as administrator cannot be controlled when OpenSkyDive runs as a normal user (by design).

## Development and tests

Run all commands from the project folder:

```powershell
uv run pytest                       # unit tests (no desktop takeover or GPU needed)
uv run pytest -m live               # live Windows UIA / SendInput / HUD tests (two-monitor test is skipped with one screen)
uv run pytest -m models             # voice/model integration tests (requires models + GPU)
uv run ruff check .                 # lint + security checks
uv run ruff format --check .        # formatting check
uv run mypy                         # static type check (src/)
uv run python scripts/fetch_models.py --check  # verify all 14 model/engine files
```

Last full run, 17 December 2026, after CR1 to CR10 and the switch to Swift-Qwen4: 1178 unit tests passed, and the live test of the browser bridge (a headless Firefox against a test server on this computer) passed. The other live and model tests were last run before CR1 to CR10, on 831 unit tests: 29 passed, and the two-monitor test was skipped because only one screen was connected.

## Models and licences

The code is under the [MIT licence](LICENSE). Setup downloads these separately, each under its own licence:

| Part | Model | Licence |
| --- | --- | --- |
| Planner and vision | Holo3.1-4B (GGUF) | Apache-2.0 |
| Request router and finish check | LiquidAI d1-2B | LFM Open License v1.0 (check its terms before commercial use) |
| Speech to text | Parakeet TDT 0.6B v3 | CC-BY-4.0 |
| Voice detection | Silero VAD | MIT |
| Text to speech | Kokoro-82M | Apache-2.0 |
| Engine | llama.cpp | MIT |

Most of the line drawings in `src/openskydive/sketches.json` come from [The Quick, Draw! Dataset](https://github.com/googlecreativelab/quickdraw-dataset) by Google, used under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). They were picked by hand, smoothed and scaled (`scripts/make_sketches.py`); the rest were made for this project.

## Related work

Ideas that shaped this version, and projects to look at if this one does not fit:

- [SketchAgent](https://arxiv.org/abs/2411.17673): a language model that draws stroke by stroke on a grid. It relies on a large cloud model; trying the same with a 4B model is what failed here.
- [From Imperative to Declarative](https://arxiv.org/abs/2510.04607): let the model say what it wants and code carry out the steps on the screen.
- [OSWorld-Human](https://arxiv.org/abs/2506.16042): most of the waiting time of computer-use agents is spent on model calls, so everyday commands skip them here.
- Other open assistants in the same spirit, and the ideas that came from them. No code was taken.
  - [opensky by saadkamal](https://github.com/saadkamal/opensky): numbered controls, named routines, "again"
  - [OpenSkydive by nafisfaysal](https://github.com/nafisfaysal/OpenSkydive): exact names before any model
  - [altitude](https://github.com/carbongotfound/altitude): "tell me when the page says ...", corrections during a task
  - [localdive](https://github.com/EschatiaLabs/localdive): corrections during a task, starting with Windows
  - [opendive](https://github.com/BOT-HARI-01/opendive): numbered controls
  - [freefall](https://github.com/walidboulanouar/freefall): "a little more"
  - [opensky by Abhishek764](https://github.com/Abhishek764/opensky) and [openskydive by wr-web](https://github.com/wr-web/openskydive): simple commands without a model

OpenSkyDive is an independent project and is not affiliated with or endorsed by OpenAI.
