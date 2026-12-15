# OpenSkyDive

Speak or type what you want done on your Windows laptop, and OpenSkyDive operates your apps locally on every monitor. Speech recognition, planning, vision and the voice all run on your own CPU and GPU; model calls that are not to this machine are refused in code.

![OpenSkyDive draws a house in Microsoft Paint after the spoken request "Draw a house"](docs/media/draw-a-house.gif)

*Real captures of the spoken request "Draw a house" in Microsoft Paint on an RTX 5080 Laptop. Seven captured frames, not shown in real time.*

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
- **Canvas drawing & mouse drag**: Draw lines, rectangles, triangles, polylines, polygons, circles, ellipses, and arcs in canvas apps such as MS Paint (`draw`), or drag sliders and items (`drag`), with continuous guard checks and automatic mouse-button release on abort.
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

## Demo: drawing a house in Paint

Two spoken requests, "Open Paint and maximize it" and "Draw a house". Holo plans the shapes, and the app draws them with the real mouse pointer. The bar moves out of the way of the canvas while it works.

| While drawing | Finished |
| --- | --- |
| ![The bar at the top says "Drawing on the canvas" while the roof is half drawn](docs/media/01-drawing.png) | ![The finished house with the bar reporting that it is done](docs/media/02-house-done.png) |

A harder request, "Draw a house with a door, two windows and a sun in the sky", gives a recognisable but clumsy result: extra windows, and a sun that overlaps the roof. An earlier try at this request got stuck and said so.

![A wide house with a flat roof, five openings and a sun cut off at the top](docs/media/03-detailed-house.png)

How these were made, on 16 December 2026:

- The voice was synthetic and fed in where the microphone normally is. Recognition, planning, mouse and bar are the real app.
- Only Holo was running; there was not enough free GPU memory for d1-2B.
- The plain house took 4 to 8 seconds and came out recognisable in 3 of 3 runs on a blank sheet. A fourth run failed because Paint was still set to white: it drew white on white and said it was done. The check that let this through has since been tightened.
- Paint's account photo is covered in the pictures.
- The planner's prompt contains a house as its drawing example, so this is a familiar task. "Draw a sailboat on the water", which is not in the prompt, failed: it drew lines and boxes, opened the Save dialog unasked, and said it was done.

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

- **It can say "done" when the result is wrong.** The app checks that something changed on screen, not that a drawing looks right. Look at the result.
- Free-form drawing beyond a few simple shapes is unreliable.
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

Last full run, 16 December 2026: 292 unit tests passed; 29 live and model tests passed, and the two-monitor test was skipped because only one screen was connected.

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

OpenSkyDive is an independent project and is not affiliated with or endorsed by OpenAI.
