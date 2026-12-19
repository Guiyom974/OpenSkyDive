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
| Hold **Right Alt** | Record speech; live words appear in a lighter colour as you speak; release to run (configurable `talk_key` in `config.toml`: e.g. `f9`, `right ctrl`) |
| Tap **Right Alt** | Open the typed request bar |
| Move mouse >= 15 px or press a physical key | Immediately pause injected input; resumes after 1.5 s of idle |
| Press **Esc** | Silence speech and clear annotations and numbers; press **Esc** twice (within 0.6 s) to cancel the active task and clear any queued requests, or to stop watching if no task is running |
| Speak while OpenSkyDive talks | Stops OpenSkyDive's voice at once (barge-in, echo-gated against its own playback; `barge_in = true`) |
| Speak during a task | A correction such as "no, type good morning instead" interrupts and changes the task; any other request is queued (up to three, shown on the bar as `Next: ...`). Say "cancel the next one" to drop it |
| Right-click the bar, or the tray icon > **Hands-free listening** | Optional (off by default, or say "hands-free mode"). Listens for the wake word (`openskydive` by default) using Silero VAD on CPU, keeps a lit microphone indicator on the bar while listening, and keeps listening for `listen_window_s` seconds after an answer. Strict questions still need a physical click or **talk key + Enter** |
| Tray menu > **Start with Windows** | Start at sign-in, without a console window; off by default |
| Confirmation prompt | Standard actions: click **Yes**, press **talk key + Enter**, or say "yes". Strict actions (sending, unknown web/mail clicks, non-user text): physical click or **talk key + Enter** only. Only input that begins after the question appears counts: a talk key or an Enter held from before, a key pressed ahead, a click sent by a program, or a real click, scroll or release somewhere else is ignored (a slow press on **Yes** still counts when you let go on it); `openskydive do` also drops what was typed into the console before its question |
| Windows asks you something (UAC, sign-in) | OpenSkyDive sends nothing and the bar says "Windows is asking you something; I'll wait". It goes on when you have answered, and the bar shows the step again; after 5 minutes the step gives up. Esc twice stops it |
| Right-click the bar, or the tray icon > **Pause confirmations…** | Enter hours, minutes and seconds (up to 23 h 59 min 59 s). Until then, ordinary questions are answered yes without being shown and logged as `"waived": true` in the step log. Deleting, replacing text, running commands, starting programs, moving files, and every strict question (sending, mail, messages, publishing, addresses you did not say, scheduled runs) still ask; refusals stay refused. The same entry then reads **Resume confirmations (paused until 14:32)**; a pause also ends when you quit |
| Right-click the bar, or the tray icon > **Chat with the brain** | A window for talking with the brain on Strata (needs `brain = "strata"`). Replies stream in; **Stop** ends one, **New chat** forgets the conversation, **Hide** or Esc hides the window and keeps it. The chat only talks: the model cannot see or use the screen from it. The conversation stays in memory until you quit and is never saved; screen captures leave the window out |
| Right-click the bar, or the tray icon > **History…** | Browse past tasks grouped Today / Yesterday / Earlier with search, plain-word steps (English or French), five-clock timings (hear, plan, act, react, check), **Run again**, read-only **Replay** (on saved 480 px pictures when enabled), **Delete this task**, and **Delete all history** |
| Right-click the bar, or the tray icon > **Settings…** | Change Voice (talk key, voice, speech speed, microphone with level meter and **Test**), Look (theme, bar size, action speed), Models (brain, line-up, loaded status), Safety (blocked windows, default pause length, coding agents and their pictures, and the owner-only secret box), Remote (paired phones on the home network, QR pairing and unpair all), People (your name, contacts), Helpers, and Privacy (retention, step pictures, learning from tasks, Windows notifications, wipe, forget learned ways, first-run setup, update check). Validated changes back up `config.toml` to `config.toml.bak` and apply live where possible, or tell you when a restart is needed |
| Tray menu > **Check for updates** | Manual check against GitHub releases (10 s timeout, system proxies, `User-Agent: OpenSkyDive/<version>` only; never downloads or installs) |
| Right-click the bar, or the tray icon > **Mode: Act / Preview / Guide** | **Act** carries requests out (the default). **Preview** shows every step on the screen as numbered marks, changes nothing, and waits for "go ahead" or "no". **Guide** points at one control at a time and lets you click it. The mode lasts until you change it or quit, and the bar shows it above every message |
| Right-click the bar, or the tray icon > **Background mode** | Optional (off by default, or say "background mode" / "in the background, ..." / set `background = "when-possible"`). Pattern actions (Invoke, Toggle, SelectionItem, ExpandCollapse, Value, RangeValue, Scroll, and Win32 window moves/arranges) run without taking your mouse, caret, or focus; steps that need the foreground wait 2 s for idle, ask "May I take the screen for a moment?", act, and restore focus afterwards |
| Right-click the bar, or the tray icon > **Scope…** | Choose **Everywhere**, one program with an open window, or one screen. OpenSkyDive then sees only that program's windows or that screen and refuses steps elsewhere ("I am limited to Excel; say 'you may use everything' to lift it"). Arrow keys move between the choices, Enter takes one, Esc leaves it as it was. Lasts until you change it or quit |
| Say "go ahead" or "no" after a preview | "Go ahead" (also "yes", "do it", "vas-y") carries the shown steps out; "no" (also "never mind", Esc twice) forgets them and takes the marks away. Any other request also leaves the preview behind |
| Say "forget how you did that", or right-click the bar or the tray icon > **Forget how the last task was done** | Forgets the way the last request was done, so that it is planned afresh next time ("oublie comment tu as fait ça" in French). Settings > Privacy > **Forget learned ways** forgets them all |
| Say "I'm stuck" while Guide points at something | It looks at the screen again and points once more, perhaps at another control; the guide goes on ("je suis bloqué" in French) |
| While a task runs | A thin frame in the theme's accent marks the screen in use, and before every click a ring glides to the target and rests there for a moment (`action_speed`: 400 ms "deliberate", 250 ms "balanced", 120 ms "fast"). Neither takes clicks or the keyboard, and screenshots, including the assistant's own, leave both out |
| A coding agent works through OpenSkyDive (`openskydive mcp`) | The bar says "Claude Code is working in Excel" and shows each step, with the frame around the screen in use. The agent's questions name it ("Claude Code asks: ...") and only you can answer them: no tool lets an agent answer. What it types into apps that can send, the addresses it opens and the helpers it names are strict questions, and a pause of confirmations never covers them. Esc twice, "stop the agent" ("arrête l'agent") or a request of your own ("Claude Code is working. Stop it?") stops it at once; it is told "stopped by the user" and must wait before it drives again. "Which agent is working?" ("quel agent travaille ?") tells who drives |

## Capabilities

- **Desktop & web control**: Open apps (`open_app`) or web addresses (`open_url`), focus/move/tile windows across mixed-DPI monitors, click UI Automation controls or visual targets (`click_by_sight`), type text, press shortcuts, scroll, and wait briefly for slow apps (`wait`).
- **Pictures**: Draw things and whole scenes in colour in MS Paint (`sketch`), such as "a lighthouse by the sea with two sailboats".
- **Exact shapes & mouse drag**: Draw lines, rectangles, triangles, polylines, polygons, circles, ellipses, and arcs (`draw`), or drag sliders and items (`drag`), with continuous guard checks and automatic mouse-button release on abort.
- **Everyday commands without the model**: "scroll down", "undo that", "open Paint", "close this tab", "maximize the window" and similar are recognised by code and start at once. So are web sites: "open LinkedIn in a new tab", "go to the BBC website", "open bbc.co.uk" open the page in a new tab of your default browser ("LinkedIn" becomes linkedin.com; a name of two words, or a bare "open LinkedIn", goes to the planner, because it may be an app). So is "click Save" when exactly one control has that name. "Again" and "a little more" repeat the last one. The same safety rules apply.
- **Numbers on the screen**: "Show numbers" puts a number on everything that can be clicked; then say "click 7". They go after 30 seconds or with the next action. A number that is gone is never guessed.
- **Routines**: "When I say good night, minimize everything", or "save the last two requests as a routine called morning". Say the name to run it. Also: "list my routines", "delete the routine morning". They are kept in `data/routines.json`.
- **Macros**: "Enter macro mode", then describe or show a task with several steps, such as going through the rows of a Google Sheet. OpenSkyDive writes the steps down, with inputs, loops and conditions. You check and change them, and save them under a name. Later: "Run the sheet link checker macro for the first 15 rows." With preview, pause and cancel. See [docs/MACROS.md](docs/MACROS.md).
- **Files by name**: "Open the budget spreadsheet", "open the PDF I downloaded yesterday", "show me the holiday photos", "open report.docx". OpenSkyDive looks in Documents, Desktop and Downloads (and the folders in `macro_folders`); names and dates are kept in memory only, for ten minutes. One clear match opens with its usual program; otherwise you get up to five with their folder and date, and say "open 2". "Open Excel" still opens the program. Programs and scripts are never opened this way.
- **Excel and CSV in macros**: a macro's sheet can be a file on this computer instead of a Google Sheet, such as `links.xlsx`, `Documents/links.xlsx#Links` (one tab) or `links.csv`. Rows are read and written without the browser. Before the first write a copy of the file is kept beside it (`links.backup-<time>.xlsx`); a file that is open in Excel is not written; a file that someone changes during the run stops it. Formulas in other cells stay, but charts, pictures and pivot tables may be lost when the file is written back; the copy still has them. Only `.xlsx` and `.csv`: files with macros (`.xlsm`) and old `.xls` are refused.
- **Excel, Word and PowerPoint through their object model**: When an Office document is in front, OpenSkyDive uses a fixed, allow-listed set of COM operations (`office(op, args)` via `comtypes` and `GetActiveObject`; never starts Office hidden, never opens files, no VBA/macros/`Application.Run`/`SendMail`/`Save`). Excel: sort, filter, freeze panes, format cells, template formulas (`SUM`, `AVERAGE`, `COUNT`), charts, delete rows, delete sheet. Word: find-and-replace, styles/formatting, page numbers. PowerPoint: add slide, paste chart from Excel, delete slide. Columns are resolved from row-1 headers (accent- and case-insensitive, UI-language independent). Word and PowerPoint wrap each edit as one native Ctrl+Z step; Excel saves a backup beside the workbook (`name.backup-<time>.xlsx`) and names it on the bar. Deleting rows, sheets or slides and whole-document find-and-replace always ask a lasting confirmation question that a pause cannot skip. When Office is not installed or no document is in front, it falls back to the screen and says so. `openskydive doctor` reports installed Office versions.
- **Schedules**: "Every Monday at 9, run the price checker macro", "every weekday at 8:30 run the routine good morning", "on the 1st of every month at 9 run the invoices macro", "when I unlock the computer, run the routine good morning", "each time a PDF lands in Downloads, run the invoice filer macro". Only saved macros and routines can be scheduled. When one is due and you have not typed or moved the mouse for 5 seconds, the bar asks "Run ... now?"; only a click on Yes starts it, as if you had just said it. Nothing runs unattended. A run that fell due while OpenSkyDive was closed is reported, not run (after sleep, up to one hour late still counts). Schedules expire after six months: "renew schedule ...". Also: "list my schedules", "pause all schedules", "resume schedules", "delete the schedule ...". They are kept in `data/schedule.json`.
- **French**: everyday commands, corrections, numbers, routines, macros, schedules and watching also work in French, without the model, exactly like their English twins: "Fais défiler vers le bas", "ferme cet onglet", "clique sur sept", "lance la macro vérificateur de liens pour les quinze premières lignes", "tous les lundis à 9 h, lance la macro prix", "préviens-moi quand la page dit expédié", "non, n'envoie pas". "Arrête", "stop", "oui", "non" and "annule" are understood by code, as in English. The bar shows what you said; short answers such as "C'est fait." come back in French, and the models answer in the language you used. Accents do not matter in names ("vérificateur" = "verificateur"). French button words such as "Envoyer", "Supprimer" or "Passer la commande" ask first, like their English twins; that list has not yet been checked by a native speaker. A French request that matches no command goes to the models as it is. The French words live in `src/openskydive/lang/fr.json`.
- **Browser bridge for macros** (`browser_bridge = "own-profile"`, off by default; `bridge_browser = "auto"`, `"firefox"`, `"edge"`, or `"chrome"`): web steps of macros go through "the OpenSkyDive browser", Firefox (WebDriver BiDi), Microsoft Edge or Google Chrome (Chrome DevTools Protocol) in a profile of its own (`data/browser-profile`, `data/browser-profile-edge`, or `data/browser-profile-chrome`) that OpenSkyDive controls over its loopback automation port on this computer. `"auto"` picks Firefox if its CR9 profile already exists, then Edge, then Chrome, and falls back to Firefox if neither Edge nor Chrome is installed. A page that answers "404" or "500" fails its row with that code, "the first result" skips ads by the page's own markers, and waiting ends when the page has loaded instead of when it looks still. OpenSkyDive asks once per start before it opens that browser; sign in there once to the sites you automate. Its profile keeps no passwords and sync is off. Clicks are still judged by the same safety rules, and if you close that browser the next step goes on in your normal browser and says so. Firefox 129+ (tested with 162) or Edge/Chrome 109+ is needed (live Chromium check still pending). Typing into forms, downloads and Google Sheets still go through the screen.
- **Long documents**: "Summarize this PDF in five points", "when does the contract that is open end?", "what does this document say about pets?". The open PDF, Word (`.docx`) or text file is read whole, from the file itself, if it is in Documents, Desktop, Downloads or a folder in `macro_folders`; a long web page is read whole from the browser. What fits the model is given as it is; a longer document is summarized part by part first, and the parts that share the most words with the question are added word for word. The answer names the page or section it comes from, such as "(page 4)". Scanned PDFs without text cannot be read and say so. With the brain (`brain = "strata"`) about five times as much text fits at once.
- **Watching**: "Tell me when the page says order shipped" (or "tell me when the remote desktop says Finished"). It reads the window every 3 seconds while you work in another one, for up to 2 hours, falling back to local Windows OCR when an app has no readable UI Automation text. Also: "when ... disappears", "when the page changes", "stop watching". You can also watch for an ordinary button to appear and click it automatically after approving once ("every time a 'Skip ad' button shows up in this tab, click it, for the next 20 minutes"); sending, deleting and typing never qualify, and each trigger re-checks the live control.
- **Windows notifications**: Ask "What was that notification?", "Read my last three notifications", or watch with "Tell me when a mail from Marek arrives" / "Tell me when the download finishes" (and French equivalents such as "Quelle était cette notification ?", "Lis mes trois dernières notifications", "Préviens-moi quand un mail de Marek arrive", "Lis-la"). Announcements give app, sender and time only by default; say "read it" (or "what does that notification say?") to hear the text, framed as content and never instructions. Uses `UserNotificationListener` with UI Automation fallback on visible toasts, keeps notifications in memory only for 30 minutes (up to 50 items), drops blocked and password-manager apps, watches for up to 8 hours, and never logs or stores notification text on disk. Controlled by `notifications = "off" | "on-request" | "watch"` (default `"on-request"`) in `config.toml` and Settings > **Privacy**.
- **Held keys and "keep going until"**: "Hold W for two seconds", "keep clicking Load more until it disappears", "press Next until the page says Finished, at most 30 times", and French equivalents ("maintiens W pendant deux secondes", "continue à cliquer sur Charger plus jusqu'à ce qu'il disparaisse", "appuie sur Suivant jusqu'à ce que la page dise Terminé, au plus 30 fois", "chaque fois qu'un bouton Passer l'annonce apparaît dans cet onglet, clique dessus pendant les 20 prochaines minutes"). Held keys last 0.1 to 10 s, check the guard every 50 ms, and are always released on completion, stop, error, exit, or guard/app death. (Holding a modifier across separate click calls, such as "hold shift and click the three files", is not supported yet because each hold releases before returning.) Repeat loops re-find the target by name each round, judge every round live, cap at 500 rounds or 2 hours, and stop on Esc twice; ordinary (non-strict, non-lasting) approvals apply once per loop for the exact same action, target, window, title and question, while strict (sending), destructive and foreground-handoff questions always ask on every round. Watch-and-act requires a non-waivable confirmation, refuses sending/consent/deleting/closing targets (including "Accept cookies", since "accept" is treated as a consent risk word), and inside browsers, mail and chat apps only allows known safe buttons such as "Skip ad", "Dismiss", "Not now", "Next" or "Load more".
- **Apps without UI Automation (local OCR)**: In Electron apps without accessibility, canvas tools, games and remote desktop windows (fewer than 6 named UI Automation controls, or on demand via `look`), OpenSkyDive reads visible text locally via offline `Windows.Media.Ocr` (cached per window until a 64x36 thumbnail changes), lists words as `Text "Export" [o12]`, clicks their box centre (with accent/case folding and edit distance 1 for 5+ letter OCR misreads), judges OCR clicks strictly by their words (risky words like "Delete" ask; unknown words ask, strictly in browsers/mail/chat), never types after clicking an OCR label matching "password", "mot de passe" or "PIN", and never captures blocked windows. `openskydive doctor` lists installed Windows OCR language packs.
- **Requests with several steps**: "Look at the news about AI on Google News, then draft a mail to Marek about it". It reads Google News, Google, Wikipedia or the page that is open, and turns what it found into an answer, a Gmail draft or a text in Notepad. Other steps are done on the screen as usual.
- **Small programs**: "Write a script that finds duplicate files". A model writes it, a sandbox without network or access to your files runs it, and errors go back to the model until the check passes. The result is put into `data/workshop/` and the folder is opened.
- **"Show me" on-screen annotations**: Highlight UI targets with click-through circles, boxes, arrows, and labels (`annotate` / `clear_annotations`) excluded from screen captures.
- **Preview first**: "Show me first how you would rename these files" plans as usual but marks each step on its live target instead of doing it: a numbered ring on a button, a box with the text on a field, an arrow for keys and scrolling. The bar lists the steps; say "go ahead" or "no". Going ahead finds every control again by its name and place, and asks the same questions as a normal request: agreeing to a preview never approves a step that asks. If a control is gone by then, it stops at that step and says which one. Steps that need a window that is not open yet (a dialog, another app) are listed as "Then: ..." and planned live after the others. Say "preview mode" to preview every request, "act mode" to go back. A preview waits ten minutes at most.
- **Guide**: "Where do I turn on dark mode?", "guide me through adding a printer", "show me how to change the screen brightness". OpenSkyDive points at the next control with an arrow and a short sentence ("Click Personalization"), waits until you have used it, then points at the next one. It never clicks or types itself. "I'm stuck" points again from the screen as it is; after two minutes without a change it stops. "Guide mode" makes every request a guided one. Macros and routines run only in Act mode.
- **Scope**: "Only work in Excel", "stay in this window", "stay on this screen", "only on the left screen"; "you may use everything" lifts it. In French: "travaille seulement dans Excel", "reste sur cet écran", "tu peux tout utiliser". While a scope is set, OpenSkyDive lists only those windows, crops and masks its pictures to them, and refuses anything elsewhere. Blocked windows and every question stay as they are: a scope only ever narrows what is allowed. Under a program scope, pages, mail drafts and Notepad notes do not open (they would open in another program); under a screen scope, a window that a task opens is moved onto that screen.
- **Persistent local memory**: Save non-secret user preferences locally in `data/memory.md` (`remember`), inspect or clear them via the tray menu or `openskydive memory --clear`.
- **Settings, spoken settings, first-run setup & update check**: Open **Settings…** from the bar or tray menu (or say "open settings") to edit Voice, Look, Models, Safety, People, Helpers, and Privacy with live validation, automatic `config.toml.bak` backups, and immediate apply for voice, speed, theme, and bar size. Safe voice commands such as "speak slower", "stop talking out loud", "use the dark theme", "make the bar bigger", and "change the talk key to F9" (plus French equivalents like "parle moins vite", "ouvre les paramètres") update `config.toml`; safety settings ("add Notepad to blocked windows", helpers, MCP pictures, the secret box, privacy pictures) cannot be changed by voice and open the Settings window at that section instead. First start offers a three-step setup (microphone test, talk key, models/GPU check + local privacy summary; skippable and repeatable from Settings). Updates are checked only manually via Tray > **Check for updates** or `openskydive update --check`.
- **Task history, timing and replay**: Right-click the bar (or tray icon) > **History…** shows past tasks grouped Today / Yesterday / Earlier with search, plain-word steps in English or French, five-clock timings (`hear`, `plan`, `act`, `react`, `check`), **Run again**, read-only **Replay** (using optional 480 px JPEGs when `history_pictures = true`), **Delete this task**, and **Delete all history**.
- **Learning from tasks that worked**: The second time you say "turn on dark mode in Settings" with the same program in front, it is done the same way as the first time without the planner, in about a second, and the bar says "Done the same way as last time." A way is kept only when the task ended done, passed the finish check of the decision model (`use_decision_model = true`), found every control by its type and name (no click by sight, no word read by OCR, no drag or drawing) and asked no strict question. Each control is found again by its type and name in a window of the same program; every step is judged by the safety rules as usual, and a step that would need a strict question is planned live instead. At the first control that is missing the planner takes over from that step, told what was already done; the finish check still runs at the end, and a way that does not reach the goal is deleted. Similar requests in the same program get up to two ways that worked and one that did not as examples for the planner. Ways unused for `experience_days` (default 90) or that stopped early twice are forgotten: deleted from the file at start-up and whenever it is read. They are kept in `data/experience.json` (plain JSON: your request in lower case, the program, and the steps as action, control type, control name and window class; typed text only when it was your own plain words, typed again as you spell them the next time; no pictures, no window titles, nothing from web pages, mail or chat; nothing from requests or controls that look like a secret, in English or French, or from requests longer than 300 characters). Say "forget how you did that", use Settings > Privacy, or `openskydive experience --clear`; **Delete all history** deletes them too. Turn it off with `experience = false`.
- **Coding agents (MCP)**: Claude Code, Codex, Cursor or OpenCode can use OpenSkyDive's eyes and hands through `openskydive mcp`, a local MCP server over stdin and stdout with six tools: `observe` (windows and controls, optionally of another window, and with `mcp_pictures = true` one picture of that window after you agree once per session), `act` (one action, judged like a step of the planner), `task` (a whole goal for the planner, with progress notifications and the step log), `read` (a window, page or open document), `status` and `stop`. `uv run openskydive mcp --print-config claude` prints the entry for `.mcp.json` (also `codex`, `cursor`, `opencode`, `all`). The app must be running with coding agents on: otherwise every call answers that OpenSkyDive is not running, is still loading or has coding agents switched off, and no model starts. Esc twice, "stop" or the tray's Stop also stops an agent between its calls; it must then ask you before it goes on. One agent drives at a time; another gets "busy", and your own requests come first. Switch it off in Settings > Safety (`mcp_agents = false`).
- **A voice for coding agents**: Say `"Ask Claude Code why the tests fail in the billing project"`, `"Have Codex explain what this file does"` (with a file open, the listed project that contains it is used when you name none), `"Ask Claude Code in the billing project, why do the tests fail"`, `"What did Claude Code say?"`, or `"Show me the full answer."` (plus French equivalents like `"Demande à Claude Code pourquoi les tests échouent dans le projet billing"`, `"Qu'a dit Claude Code ?"`, `"Montre-moi la réponse complète"`). Only folders listed under `[agent_projects]` in `config.toml` or Settings > **Helpers** can be used; unlisted names ask you to add it in Settings. Runs default to read-only (`--permission-mode plan` and `--restricted` for Claude Code, `--sandbox read-only` for Codex); per-project `agent_write = true` drops those restrictions, but the run stays headless: the agent writes only where its own headless configuration already allows it, and **no interactive permission prompt is shown** (no console window is opened either). First use of each agent asks strictly naming its provider (Anthropic/OpenAI), secrets (including bearer/JWT and Authorization/scheme credentials that redaction would mask) are refused before sending, prompts stay on stdin, required flags are checked via `--help`, one run happens at a time, time limit defaults to 10 minutes (`agent_timeout_s = 600`), stdout is capped at 200 KB (a flood stops the run) while stderr is kept to 64 KB (a flood is drained and never stops a healthy run; either cut marks the answer as truncated), partial answers are shown on timeout inside a private plain-text window (**Last coding agent answer…** in the bar/tray menu), and a nonzero exit with no answer on stdout is reported as a failure, not spoken as an answer. `openskydive agents` lists the projects, write modes and installed CLI availability.
- **Secret box** (off by default; `secret_box = true` or Settings > Safety): when a sign-in needs a password, PIN, key or token, the planner can ask for a small private panel instead of receiving the value. Only the person at the computer can open or answer it. The box shows the real field, app and browser address; Enter uses the value once, and Cancel types nothing. Values travel only as a mutable byte buffer from the panel to the live UI Automation target, then are overwritten: never to a model, coding agent, helper, log, history or the clipboard. Immediately before writing, OpenSkyDive rechecks the window, PID, element identity, focus, secret-field status and browser address; any change discards the value. Banking/payment, password-manager, administrator and blocked windows stay refused, and a browser host you did not name is refused. UIA `ValuePattern` is preferred, with the normal guarded input as fallback.
- **Paired phone on the home network** (off by default; `remote = true` or Settings > Remote): OpenSkyDive can listen on one private IPv4 address with a self-signed HTTPS certificate and let a paired phone send typed requests and follow progress from its browser. Pairing uses a QR code whose one-time secret and certificate fingerprint live only in the URL fragment; after pairing the phone keeps a device key in its own storage and every request is signed with a timestamp and single-use nonce, limited to 30 per minute and 16 KB. Only text, bar status, the queue and results are shown — never screen pictures. Questions the phone may answer appear there and on the computer; strict and lasting questions always need an answer at the computer. Unpair all phones in Settings > Remote revokes every device. No cloud relay is involved and no listener is opened unless you enable it.
- **Background mode**: Say `"In the background, fill in the form in Settings"`, toggle **Background mode** in the bar/tray menu (or `"background mode"` / `"mode arrière-plan"`, or `"en arrière-plan, ..."` for one request), or set `background = "when-possible"` in `config.toml` / Settings > **Look**. Actions supported by UI Automation patterns (`Invoke`, `Toggle`, `SelectionItem`, `ExpandCollapse`, `Value`, `RangeValue`, `Scroll`) and Win32 window moves/arranging run without stealing the foreground window, caret, or mouse position and never touch the clipboard; steps that require the foreground (typing without `ValuePattern`, key presses, drags, drawing, clicks by sight) wait 2 s for idle, ask `"May I take the screen for a moment?"`, act, and give focus back. Your typing/mouse activity in another window does not pause background steps (Esc twice still stops within 200 ms, and input inside the target window pauses it). Controls that steal focus on `Invoke` are restored immediately, logged as `"took the foreground"`, and learned per app as foreground-only.

## CLI commands

Run from the project folder (the one with `pyproject.toml`):

```powershell
uv run openskydive run                 # start the floating bar and listen for the talk key (default)
uv run openskydive do "open Notepad"   # carry out one or more typed tasks in order
uv run openskydive do --no-questions "check calculator"  # decline all confirmation prompts automatically
uv run openskydive do --preview "rename the report" "go ahead"  # show the steps first, then carry them out
uv run openskydive do --only excel "add up column B"  # look and act only in Excel (or --only "left screen")
uv run openskydive do --background "turn on night light in Settings"  # run UIA pattern steps without taking focus
uv run openskydive history             # list recent tasks, plain-word steps, and five-clock timings
uv run openskydive history --timing    # print median ms per clock for the last 20 (or --last N) tasks
uv run openskydive history --wipe      # delete all task logs, saved step pictures and learned ways
uv run openskydive experience --list   # list the ways learnt from tasks that worked (and some that did not)
uv run openskydive experience --clear  # forget every learned way
uv run openskydive update --check      # check GitHub releases once for a newer version (never downloads or installs)
uv run openskydive doctor              # check models, GPU memory, microphone, voice settings, screens, guard, rights, Windows prompts, capture exclusion, OCR languages, Office, notifications, coding agents
uv run openskydive mcp                 # MCP server for coding agents over stdin and stdout (the app must run)
uv run openskydive mcp --print-config claude  # print the entry for claude, codex, cursor, opencode or all
uv run openskydive agents              # list [agent_projects], write modes, and CLI availability
uv run openskydive sandbox             # build the sandbox for programs (needs Docker and, once, the internet)
uv run openskydive macros              # list the saved macros; add a name to see its steps and inputs
uv run openskydive memory              # inspect saved local preferences (--clear to erase)
```

`OpenSkyDive.bat` forwards any command-line arguments (for example `OpenSkyDive.bat doctor`), or launches `openskydive run` with no arguments.

## Configuration

Copy `config.example.toml` to `config.toml` (or use **Settings…** in the bar/tray menu) to change `talk_key`, `speak`, `voice`, `speech_speed`, `action_speed` (`"deliberate"`, `"balanced"`, or `"fast"`; it also sets how long the pointer ring rests before a click), `background` (`"off"` or `"when-possible"`), `microphone`, `theme`, `bar_size` (`"small"`, `"normal"`, or `"large"`), `pause_minutes`, `mcp_pictures`, `secret_box`, `remote`, `use_decision_model`, `live_words` (`"auto"`, `"on"`, `"off"`), `barge_in`, `hands_free`, `wake_word`, `listen_window_s`, `history_days`, `history_pictures`, `history_picture_days`, `experience` (learn from tasks that worked, on by default), `experience_days` (default 90), `notifications` (`"off"`, `"on-request"`, or `"watch"`, default `"on-request"`), `blocked_windows`, or per-app `[tips]`. The mode, the scope and menu-toggled hands-free listening last until you quit (unless `hands_free = true` in `config.toml`).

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
- **Deterministic policy**: `openskydive.policy.Policy` judges the live target reported by Windows UI Automation (never planner-supplied wording). Password, PIN, key and token fields stay refused to planner/helper typing; the optional secret box is the sole exception and accepts input only from the physical owner after live target checks. Password managers, banking/payment titles, and elevated (admin) windows are refused. Sending, deleting, terminals, and unknown controls ask first.
- **Closing, quitting and administrator programs**: closing a window whose title shows unsaved work (`*`, `●`, "Unsaved", "Modifié", "non enregistré"), by Alt+F4, Ctrl+Shift+W, its X (also when found by sight, whatever the description calls it), its "Close window" menu item or the close action, asks a question that a pause of confirmations never skips; closing a tab does not ask. Quitting a browser, mail or chat app asks, also by its own "Exit" or "Close Microsoft Edge" item. Before it starts a program whose manifest asks for administrator rights, OpenSkyDive says so ("Windows will ask you, and I cannot control it afterwards") and waits for your yes. Ctrl+T asks outside browsers, File Explorer and terminals, because it means something else there.
- **No stale or repeated clicks**: a click by sight is not made if the spot changed since it was judged; the next step looks again. A click whose effect is unknown (the app did not answer) is never sent again to the same spot on an unchanged screen. Three refused steps in a row end the task ("I keep being refused; I stopped.").
- **Preview and Guide send nothing**: in both modes the steps only reach an overlay; no key, click, accessibility action or window change is sent until you say "go ahead" (tested with stand-ins for mouse, keyboard, UI Automation and windows that fail on any use). A scope narrows what is seen and done and never allows more. The pointer ring and the frame are left out of screen captures like the bar, so they never reach the models or the checks before a click; `openskydive doctor` checks that Windows can do that (version 2004 or later).
- **Process-isolated input guard**: A dedicated guard process watches low-level keyboard/mouse hooks with a 100 ms heartbeat; if the guard stalls (> 1 s) or dies, all input injection stops.
- **Verified downloads**: `scripts/fetch_models.py` checks byte sizes and SHA-256 digests against `models.lock.json` and verifies unpacked `llama.cpp` binaries one by one.
- **Sensitive-window visual masking**: Visible password managers, blocked banking/payment titles, and elevated windows are masked with dark rectangles before frames reach the vision model.
- **Routines and watching give no extra rights**: Only your own requests make a routine, and each of its requests is checked as if you had just said it. Passwords and card numbers are not saved. A watched page can only trigger a sentence made from your own words. "No, don't send it" takes back an earlier permission to send.
- **Macros give no extra rights either**: A macro is a checked list of steps, not a program. It is saved only after you approved it, runs under the same rules as a spoken request, and asks once before it opens the addresses of a sheet. What a sheet or a page says never becomes an order.
- **Coding agents get no extra rights**: an agent's calls arrive over a named pipe that only your Windows user can open (`\\.\pipe\openskydive-<your SID>`, an owner-only access list, remote clients refused, the user of the process on each end checked); no network port is opened. Nothing an agent sends counts as your words, so its outward typing, addresses and helpers ask strictly, and no tool can answer a question. What it sees leaves out blocked windows, password managers, administrator windows and password fields, and screen text reaches it marked as screen content, never as instructions. Pictures are off unless you allow them, then asked for once per agent session. Every step it causes is in the step log with `"origin": "mcp:<agent>"`, and it never learns ways, uses macros or your remembered notes. History marks its tasks "(by <agent>)" and does not offer to run them again as yours. While a blocked window is in front, an agent can only switch away from it, open an app or wait.
- **No content on disk**: Audio lives in memory only; step pictures (`history_pictures = true`, off by default) are 480 px JPEGs saved only when enabled, with blocked windows, password fields and the bar painted over before saving, and pruned after `history_picture_days` (default 7). Daily step logs in `data/log/` record timings, plain-word action names, and string lengths instead of typed text or page/helper content, and prune entries older than `history_days` (default 30). Secret-looking requests/text, Authorization headers and encoded credentials after a scheme such as Basic or NTLM are omitted/masked before writing. History **Replay** is strictly read-only and has no path to input injection; **Delete all history** (or `openskydive history --wipe`) deletes logs, pictures, learned ways (`data/experience.json`) and recent routine request memory and reports the counts. Macros and routines hold the steps and usual values that you approved. Optional remembered preferences in `data/memory.md` are policy-gated (secrets and untrusted screen text are refused/asked) and can be cleared anytime.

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
- A preview of a task that opens windows or dialogs is only partial: what needs the new window is listed as "Then: ..." and planned only once it is there. In Guide, the next pointer comes once the screen has held still for 0.3 s (1.5 s after typing), has been read, and the planner has chosen (about 0.7 s per step); how well Guide points has an eval (`uv run python evals/eval_guide.py`, ten cases in Settings and Paint) that has not been run yet.
- From Google News it reads headlines, sources and times, not the articles.
- A draft is handed to Gmail inside a web address, so its text also ends up in your browser history.
- "The program works" means that its last check in the sandbox passed. The model wrote that check too, so try the program before you rely on it.
- MiMo Flash finished a photo renaming script here but not a tic tac toe page.
- Schedules only ask; they never run anything unattended.
- Hands-free wake-word detection uses local Silero VAD + Parakeet on CPU (no extra downloaded wake-word model); live words (`live_words = "auto"`) switch off automatically on battery.
- Windows running as administrator cannot be controlled when OpenSkyDive runs as a normal user (by design). Games that read raw input or run as administrator will not see injected keys (including held keys).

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
uv run python evals/eval_experience.py --check # second run of learnt tasks: no planner calls, modelled speed-up
uv run python evals/eval_office.py --check     # validate the 20 Office COM eval cases offline (pass --url for brain)
uv run python evals/live_tasks.py --repeat 2   # live: also prints how much faster the replayed tasks were
```

Last full run, 19 December 2026, after CR11 to CR26: 2317 unit tests passed, 1 skipped (creating symlinks needs developer mode or elevation), and 49 deselected because they are live or model tests that need the real desktop and the GPU. The live and model tests were last run before CR11; `Design/status.md` lists exactly what still needs the owner's machine.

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
