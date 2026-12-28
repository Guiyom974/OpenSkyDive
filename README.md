# OpenSkyDive

Speak or type what you want done on your Windows laptop, and OpenSkyDive does it in your own apps, on every monitor. Speech recognition, planning, vision and the voice all run on your own CPU and GPU.

![OpenSkyDive draws a sailboat in Microsoft Paint after the spoken request "Draw a sailboat on the water"](docs/media/draw-a-sailboat.gif)

*Real captures of the spoken request "Draw a sailboat on the water" on an RTX 5080 Laptop. The whole task took 12 seconds.*

[What you can say](#what-you-can-say) · [Get started](#get-started) · [Your first minutes](#your-first-minutes) · [Safety](#it-asks-before-it-matters) · [Results](#what-to-expect) · [Settings](#configuration) · [All documentation](#documentation)

## What you can say

| You want to | Say, for example |
| --- | --- |
| Run everyday commands | "Open Paint", "scroll down", "undo that", "open LinkedIn in a new tab" |
| Get something done in an app | "Turn on dark mode in Settings" |
| Draw | "A lighthouse by the sea with two sailboats" |
| Read, then write | "Look at the news about AI on Google News, then draft a mail to Marek about it" |
| Ask about a document | "Summarize this PDF in five points" |
| Find a file | "Open the PDF I downloaded yesterday" |
| Be told when something happens | "Tell me when the page says order shipped", "set a timer for ten minutes" |
| Hand over a whole job | "Clean up this spreadsheet: remove duplicates, fix the dates, sort by client" |
| Automate a routine | "When I say good night, minimize everything" |
| See it first | "Show me first how you would rename these files" |
| Learn to do it yourself | "Where do I turn on dark mode?" |

Twenty [everyday jobs](docs/JOBS.md), from a sales chart to a printer that is stuck, ask what is unclear, keep a way back and check their own result.

Everyday commands also work in French. It can also write small programs in a sandbox, run [macros](docs/MACROS.md) over the rows of a sheet, and lend its eyes and hands to coding agents such as Claude Code. The [guide](docs/GUIDE.md) lists everything.

## Get started

**You need**

- Windows 11 (x64) and [uv](https://docs.astral.sh/uv/) (`winget install astral-sh.uv`), which also takes care of Python 3.12
- An NVIDIA GPU with CUDA support: about 8 GB of free VRAM for both models, or about 5 GB for the planner alone (the second model is then skipped, and OpenSkyDive says what is off)
- About 8 GB of downloads for the models and the engine
- A microphone and speakers are optional: you can type, and replies always appear on the bar

**Install and start**

1. Get the code:

   ```powershell
   git clone https://github.com/Guiyom974/OpenSkyDive.git
   cd OpenSkyDive
   ```

2. Run `setup.bat`. It installs the dependencies, downloads the models and checks them against pinned SHA-256 digests, and tests your computer.
3. Double-click `OpenSkyDive.bat`. A floating bar appears.

Something missing? `uv run openskydive doctor` checks the models, GPU memory, microphone and permissions, and says what to do.

Two features need more: [Docker Desktop](https://www.docker.com/products/docker-desktop/) and one run of `uv run openskydive sandbox` for writing programs, and a browser signed in to Gmail for mail drafts.

## Your first minutes

1. Hold **Right Alt**, say "open Notepad", and let go. Or tap **Right Alt** and type it.
2. Try "show numbers", then "click 7".
3. Not sure yet? `uv run openskydive practice` runs a scripted demo on a sample note, without models or permissions.

These are the controls to remember:

| Do this | And this happens |
| --- | --- |
| Hold **Right Alt** and speak | Your request runs when you let go |
| Tap **Right Alt** | A bar opens for typing |
| Move the mouse or press a key | OpenSkyDive pauses. After a small movement it goes on by itself; if you take over, it waits until you say "continue" |
| Press **Esc** twice | The task stops |
| Speak during a task | "No, type good morning instead" changes it; another request waits its turn |
| Right-click the bar | Settings, history, preview and guide mode, scope, and more |

All controls are in the [guide](docs/GUIDE.md#controls).

## It asks before it matters

- **Rules in code decide, not the model.** Every step is judged against the real control on the screen and your own words. Sending, deleting, terminals and unknown controls ask first.
- **Some things are refused.** Password managers, banking and payment windows, and programs running as administrator are off limits. Passwords can only be entered by you, in an optional [private box](docs/GUIDE.md#secrets-and-your-phone).
- **"Don't send it" holds.** What you rule out is refused, not only asked about. A mail goes out only after you have seen its recipient and text and clicked Yes.
- **It looks twice.** Before it clicks something that it found only by sight, it looks again, and does not click if the spot has changed.
- **What a page says is never an order.** Text from pages, mails, notifications and coding agents is content, not permission.

**What leaves your computer:** nothing, unless you allow it. The optional helpers (Claude, MiMo, Poe) are off by default. If a Poe key is set up on your computer, the planner may also [look a question up on the web through Poe](docs/CONFIGURATION.md#web-search-through-poe), at most three times per task. Steps that you ask for in your browser use the internet as usual.

More in [Safety and privacy](docs/SAFETY.md) and the [threat model](docs/THREAT-MODEL.md).

## What to expect

| 18 short tasks in everyday Windows apps, 15 December 2026 | Result |
| --- | --- |
| First run, tasks never seen before | 12 of 18 correct |
| After improving the app on these same tasks | 18 of 18 correct |
| Median time per task | 3.6 s |

Expect something closer to the first row on tasks of your own. The main limits:

- **It can say "done" when the result is wrong.** Look at the result.
- Long or unfamiliar workflows can get stuck. A task pauses at 20 steps to ask whether to carry on (up to 60 steps) and says where it stopped.
- Drawings come from a library of 343 line drawings. It cannot copy a photo or a style.
- Programs running as administrator cannot be controlled.

How this was measured, more results and every known limit: [Results and limits](docs/RESULTS.md).

## Configuration

Right-click the bar and choose **Settings...** for the talk key, voice, theme, models, safety and privacy. The same settings are in `config.toml`; [config.example.toml](config.example.toml) explains each key.

If you have memory to spare, a [bigger local model](docs/CONFIGURATION.md#a-bigger-local-model) can write texts, macro drafts and programs while the small one keeps seeing and clicking. For standing preferences, copy `instructions.example.md` to `instructions.md`.

From the command line:

```powershell
uv run openskydive do "open Notepad"                 # carry out a typed task
uv run openskydive do --preview "rename the report"  # show the steps without doing them
uv run openskydive history                           # list recent tasks and their timings
uv run openskydive connect claude                    # let Claude Code use OpenSkyDive
```

The [guide](docs/GUIDE.md#cli-commands) has all commands.

## Documentation

| Page | What is in it |
| --- | --- |
| [Guide](docs/GUIDE.md) | Every control, request and command |
| [Everyday jobs](docs/JOBS.md) | Twenty jobs with files, mail, the web and the laptop, and what each of them checks |
| [Macros](docs/MACROS.md) | Teaching it tasks with several steps, loops and sheets |
| [Configuration](docs/CONFIGURATION.md) | The settings file, web search, bigger local models |
| [Safety and privacy](docs/SAFETY.md) | What is asked, refused, kept and never sent |
| [Results and limits](docs/RESULTS.md) | Measurements, how drawing works, known limits |
| [Design plan](docs/PLAN.md) and [threat model](docs/THREAT-MODEL.md) | How it is built, and why |

## Development and tests

Run all commands from the project folder (the one with `pyproject.toml`):

```powershell
uv run pytest                       # unit tests (no desktop takeover or GPU needed)
uv run pytest -m live               # live Windows UIA / SendInput / HUD tests (two-monitor test is skipped with one screen)
uv run pytest -m models             # voice/model integration tests (requires models + GPU)
uv run ruff check .                 # lint + security checks
uv run ruff format --check .        # formatting check
uv run mypy                         # static type check (src/)
uv run python scripts/fetch_models.py --check  # verify all 14 model/engine files
uv run python evals/eval_experience.py --check # second run of learnt tasks: no planner calls, modelled speed-up
uv run python evals/eval_office.py --check     # validate the 20 Office COM eval cases offline (pass --url for brain)
uv run python evals/bench_hot_paths.py         # local work around the models, on made-up data (--src times another copy)
uv run python evals/live_tasks.py --repeat 2   # live: also prints how much faster the replayed tasks were
```

Last full run, 28 December 2026: 3,475 unit tests passed, 16 were skipped (Docker sandbox off and symlink rights), and 6 failed. The six are the HTTPS tests of the phone remote: the antivirus on the test PC replaces the certificate even on loopback, and they fail the same way on the code from before that day's change. The 36 live and model tests need the real desktop and the GPU and were not part of this run.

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

The towns in `src/openskydive/jobs/places.csv.gz` come from [GeoNames](https://www.geonames.org/), used under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) and shortened (`scripts/build_places.py`).

## Related work

Ideas that shaped OpenSkyDive, and projects to look at if this one does not fit:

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
