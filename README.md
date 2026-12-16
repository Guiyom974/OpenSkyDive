# OpenSkyDive

Speak or type what you want done on your Windows laptop, and OpenSkyDive operates your apps locally on every monitor. Speech recognition, planning, vision and the voice all run on your own CPU and GPU; model calls that are not to this machine are refused in code.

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

## Quick start

1. Run `setup.bat` (installs dependencies with `uv sync`, downloads and SHA-256-verifies the models and `llama.cpp` engine into `models/`, and runs `openskydive doctor`).
2. Start the app by double-clicking `OpenSkyDive.bat` (or running `uv run openskydive run`).

## Controls

| Input | Action |
| --- | --- |
| Hold **Right Alt** | Record speech; release to transcribe and run (configurable `talk_key` in `config.toml`: e.g. `f9`, `right ctrl`) |
| Tap **Right Alt** | Open the typed request bar |
| Move mouse >= 15 px or press a physical key | Immediately pause injected input; resumes after 1.5 s of idle |
| Press **Esc** | Silence speech and clear screen annotations; press **Esc** twice (within 0.6 s) to cancel the active task |
| Confirmation prompt | Standard actions: click **Yes**, press **talk key + Enter**, or say "yes". Strict actions (sending, unknown web/mail clicks, non-user text): physical click or **talk key + Enter** only |

## Capabilities

- **Desktop & web control**: Open apps (`open_app`) or web addresses (`open_url`), focus/move/tile windows across mixed-DPI monitors, click UI Automation controls or visual targets (`click_by_sight`), type text, press shortcuts, scroll, and wait briefly for slow apps (`wait`).
- **Pictures**: Draw things and whole scenes in colour in MS Paint (`sketch`), such as "a lighthouse by the sea with two sailboats".
- **Exact shapes & mouse drag**: Draw lines, rectangles, triangles, polylines, polygons, circles, ellipses, and arcs (`draw`), or drag sliders and items (`drag`), with continuous guard checks and automatic mouse-button release on abort.
- **Everyday commands without the model**: "scroll down", "undo that", "open Paint", "maximize the window" and similar are recognised by code and start at once. The same safety rules apply.
- **"Show me" on-screen annotations**: Highlight UI targets with click-through circles, boxes, arrows, and labels (`annotate` / `clear_annotations`) excluded from screen captures.
- **Persistent local memory**: Save non-secret user preferences locally in `data/memory.md` (`remember`), inspect or clear them via the tray menu or `openskydive memory --clear`.

## CLI commands

Run from the project folder (the one with `pyproject.toml`):

```powershell
uv run openskydive run                 # start the floating bar and listen for the talk key (default)
uv run openskydive do "open Notepad"   # carry out one or more typed tasks in order
uv run openskydive do --no-questions "check calculator"  # decline all confirmation prompts automatically
uv run openskydive doctor              # check models, GPU memory, microphone, screens, guard, and rights
uv run openskydive memory              # inspect saved local preferences (--clear to erase)
```

`OpenSkyDive.bat` forwards any command-line arguments (for example `OpenSkyDive.bat doctor`), or launches `openskydive run` with no arguments.

## Configuration

Copy `config.example.toml` to `config.toml` to change `talk_key`, `speak`, `voice`, `speech_speed`, `action_speed` (`"deliberate"`, `"balanced"`, or `"fast"`), `microphone`, `theme`, `use_decision_model`, `blocked_windows`, or per-app `[tips]`.

Copy `instructions.example.md` to `instructions.md` to add standing preferences for the planner.

Both files are optional and ignored by git.

## Safety and privacy

- **Loopback-only runtime**: All model HTTP calls go through `openskydive.loopback.local_client`, which rejects any non-loopback address (including `localhost` hostname resolution), disables proxies, disables redirects, and attaches a per-run random API key via environment variables. `llama-server` is started with `LLAMA_ARG_OFFLINE=1` and bound inside a Windows job object.
- **Deterministic policy**: `openskydive.policy.Policy` judges the live target reported by Windows UI Automation (never planner-supplied wording). Password fields, password managers, banking/payment titles, and elevated (admin) windows are refused. Sending, deleting, terminals, and unknown controls ask first.
- **Process-isolated input guard**: A dedicated guard process watches low-level keyboard/mouse hooks with a 100 ms heartbeat; if the guard stalls (> 1 s) or dies, all input injection stops.
- **Verified downloads**: `scripts/fetch_models.py` checks byte sizes and SHA-256 digests against `models.lock.json` and verifies unpacked `llama.cpp` binaries one by one.
- **Sensitive-window visual masking**: Visible password managers, blocked banking/payment titles, and elevated windows are masked with dark rectangles before frames reach the vision model.
- **No content on disk**: Screenshots and audio live in memory only. Daily step logs in `data/log/` record timings and string lengths instead of text, and prune entries older than 14 days. Optional remembered preferences in `data/memory.md` are policy-gated (secrets and untrusted screen text are refused/asked) and can be cleared anytime.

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
- Long or unfamiliar workflows can get stuck. A task ends after 20 steps at the latest and says where it stopped.
- No wake word, full-duplex voice, scheduled tasks, or opening arbitrary files by name.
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

Last full run, 16 December 2026: 380 unit tests passed; 29 live and model tests passed, and the two-monitor test was skipped because only one screen was connected.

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
- Other open assistants in the same spirit: [localdive](https://github.com/EschatiaLabs/localdive), [opensky](https://github.com/Abhishek764/opensky), [openskydive by wr-web](https://github.com/wr-web/openskydive), and for macOS [freefall](https://github.com/walidboulanouar/freefall). The idea to handle simple commands without a model comes from the second and third. No code was taken from them.

OpenSkyDive is an independent project and is not affiliated with or endorsed by OpenAI.
