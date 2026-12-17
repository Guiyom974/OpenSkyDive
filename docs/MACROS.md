# Macro mode

A macro is a task with several steps that you describe or show once, check, save under a name, and call later with other inputs: "Run the sheet link checker macro for the first 15 rows."

- [Using it](#using-it)
- [How a macro is stored](#how-a-macro-is-stored)
- [How macros reach the conversation](#how-macros-reach-the-conversation)
- [Safety](#safety)
- [Limits](#limits)
- [Files](#files)
- [More things to use it for](#more-things-to-use-it-for)

## Using it

### 1. Describe or record

| You say | What happens |
| --- | --- |
| "Enter macro mode" | The next request is taken as the description of a macro |
| "Create a macro called sheet link checker that goes through the rows of this sheet, ..." | The same in one go |
| "Record a macro called shop search" | Every request is carried out as usual and noted, until you say "stop recording" |
| "Forget the last step" | While recording: leaves the last request out. It does not undo it on the screen |

Addresses, sheets, the first row and the number of rows become inputs. What you named in the description becomes their usual value, so you can leave them out later. In a recording, web addresses and texts that were typed into a field become inputs too.

For a Google Sheet, give its address, or open it and say "this sheet". It is read once so that the steps use the real column names.

### 2. Check and change

The bar shows the whole macro: inputs, numbered steps, conditions and loops. Nothing is saved until you say so.

```text
"sheet link checker"
Visits each website in the sheet
Inputs:
  [sheet] sheet, usually docs.google.com/spreadsheets/d/1AbCdEfGhIjK..., tab 0
  [first row] number, usually 2
  [rows] number, asked each time
Steps:
  1. For each row of [sheet], from row [first row], [rows] rows:
      Skip it when [Status] is not empty
      If one fails: note it and go on
      2. Open [Website] and wait until it has loaded
      3. Click the first result link
      4. Write "done" into the column Status of this row
```

| You say | What happens |
| --- | --- |
| "Delete step 3", "move step 4 before step 2", "swap 2 and 3" | Reorders or removes |
| "Change step 3 to click the link About", "add a step after 2: wait 5 seconds" | Changes or adds |
| "Skip rows where the status is done", "don't skip any rows" | Sets the condition |
| "Stop when a row fails", "go on when a row fails" | Sets what an error does |
| "Repeat steps 1 to 3 for every row", "repeat step 2 five times" | Puts steps into a loop |
| "Use 20 rows by default", "always ask for the sheet", "make "lamp" an input called product" | Changes the inputs |
| "The column Link is called Website" | Corrects a column name |
| "Test it for 3 rows" | Preview: reads the sheet and lists what would happen, without clicking or writing |
| "Undo", "show it again" | Takes back the last change, or shows the macro again |
| "Save it", "save it as link checker", "save it and run it for 5 rows" | Approves the macro |
| "Cancel" | Leaves without saving. "Reopen the draft" brings it back until the app is closed |

Anything else goes to the local model, which changes the steps as you asked; the result is shown again.

### 3. Run

| You say | What happens |
| --- | --- |
| "Run the sheet link checker macro for the first 15 rows" | Runs rows 2 to 16 |
| "... from row 20", "... on this sheet", "... for https://..." | Sets other inputs |
| "Do a dry run of sheet link checker for 3 rows" | Preview only |
| "Run sheet link checker for 5 rows, then draft a mail to Marek about the result" | One step of a longer request |
| "What macros do I have?", "show the macro ...", "edit the macro ...", "delete the macro ..." | Manages them |

Inputs without a usual value are asked for one by one. If part of a request cannot be matched to an input, the macro does not start and says which words it did not understand.

While it runs:

- **Pause**: "pause" and "continue", or "Pause or continue the macro" in the tray menu. It stops between two steps.
- **Cancel**: Esc twice.
- **Mouse or keyboard**: touching them holds the macro until you have let go for 1.5 seconds. The step is then tried again.

At the end it says how many rows were done, skipped or failed, with the reason for each failure. It reads the sheet once more and compares it with what it wrote.

On the command line:

```powershell
uv run openskydive macros                        # list
uv run openskydive macros sheet_link_checker     # steps and input schema
uv run openskydive do "run the sheet link checker macro for the first 15 rows"
```

## How a macro is stored

Each macro is one file, `data/macros/<name>.json`. It holds data only: no code and no screen positions. The models in `macros.py` check it whenever it is loaded, also after you edited it by hand. A file that does not pass is left out, and the log says why.

```json
{
  "format": 1,
  "name": "sheet_link_checker",
  "description": "Visits each website in the sheet",
  "inputs": [
    {"name": "sheet", "type": "sheet", "description": "", "default": "https://docs.google.com/spreadsheets/d/.../edit?gid=0#gid=0"},
    {"name": "first_row", "type": "number", "description": "", "default": 2},
    {"name": "rows", "type": "number", "description": "", "default": null}
  ],
  "steps": [
    {
      "do": "loop",
      "sheet": "{sheet}",
      "start": "{first_row}",
      "count": "{rows}",
      "skip_when": {"value": "{row.Status}", "test": "is not empty", "than": ""},
      "on_error": "continue",
      "steps": [
        {"do": "open_page", "address": "{row.Website}"},
        {"do": "click_result", "name": ""},
        {"do": "set_cell", "column": "Status", "value": "done"}
      ]
    }
  ]
}
```

**Inputs** have a `type`: `text`, `number`, `address` or `sheet`. Without a `default` they are required.

**Steps**

| `do` | Fields | Meaning |
| --- | --- | --- |
| `open_page` | `address` | Opens a web address and waits until it has loaded |
| `click_result` | `name` | Clicks the link with this name, or the first result if it is empty. Ads are skipped |
| `wait` | `seconds` or `text` | Waits some seconds, until the page shows a text, or until the page is still |
| `write` | `field`, `text`, `mode` | Puts a text into a field (`replace` or `add`) |
| `set_cell` | `column`, `value` | Writes into the current row of the sheet |
| `request` | `text` | Anything else in plain words, carried out by the agent |
| `if` | `when`, `then`, `otherwise` | Does some steps only if a condition is met |
| `loop` | `sheet`, `start`, `count`, `skip_when`, `on_error`, `steps` | Repeats steps for rows, or a number of times if `sheet` is empty |

**Conditions** compare two texts: `is`, `is not`, `contains`, `does not contain`, `is empty`, `is not empty`. Capital letters and extra spaces do not count.

**Placeholders**

| Placeholder | Value | Where |
| --- | --- | --- |
| `{rows}`, `{sheet}`, ... | An input | Everywhere |
| `{index}` | The counter of the loop: 1, 2, 3, ... | Inside a loop |
| `{row}` | The number of the current row: `start + index - 1` | Inside a loop |
| `{row.Website}`, `{row.b}` | A column by its name or letter | Inside a loop over a sheet |
| `{page.title}`, `{page.address}` | The page in front | Conditions and `set_cell` |
| `{page.text}` | The text of the page in front | Conditions only |

## How macros reach the conversation

```text
request -> MacroMode: is it about a macro, or is a draft being made?
             yes -> describe, review, save, list, or run
             no  -> routines -> several steps? -> agent
                                     |
                                     +-> a step can be a saved macro
```

There are two ways in, and neither needs a restart after saving:

1. **By name, without a model.** `macro_words.understand` finds the saved names in the request, also if speech recognition joined or split the words. `macro_words.arguments` matches the rest to the inputs.
2. **As a tool for the model.** If a longer request mentions a saved macro, the model that splits requests into steps gets one more kind of step, `macro`, limited to the names that were mentioned. The inputs go through the same matching as above.

`Macro.input_schema()` returns the inputs as a JSON schema, so a macro can also be offered to any other model as a tool.

The model drafts and never decides the order of events. It fills in a fixed form with the steps. Code reads from your words what repeats, how often, from where, what to skip and when to stop, and drops steps and texts that your words do not support. When a macro runs, code does the counting, skipping, error handling and checking.

## Safety

- **Nothing is saved or run before you approve it.** A draft can only be previewed.
- **What a sheet or a page says is never an order.** Only your request, the steps you approved and the inputs count as your words. The text of a page cannot get into a request, an address, a field or the limits of a loop; a macro that tries this is refused when it is loaded.
- **One question for all addresses.** Before the first page, you are asked once whether the addresses from the sheet may be opened. Addresses inside your own network are refused.
- **The usual rules stay.** Sending, deleting, paying, password fields and blocked windows are treated as they are everywhere else. A macro gives no extra rights.
- **It stops by itself** after three failures in a row, when the sheet changes under it, or when a page asks whether you are a robot.
- **Only its own tabs are closed.**
- **Secrets are not saved.** A macro that contains something like a password or a card number is refused.
- The log notes row numbers, results and times, not contents.

Each row is visited once. Use it on lists that you are allowed to check this way. Clicking search results again and again to push a ranking or traffic breaks the rules of search engines, and macro mode is not made for that.

## Limits

- Up to 25 steps, 500 turns and 100 macros. Loops cannot be nested, and a condition compares one pair of texts.
- The sheet needs the names of its columns in row 1, and the browser must be signed in if the sheet is private. Google Sheets only, no Excel files yet.
- The small model makes mistakes in drafts: 5 of 8 new descriptions were right on the first run (`evals/eval_macros.py`). Read the summary, and test it on a few rows.
- "The first result" is the first link in the main part of the page that is neither an ad nor navigation. On unusual pages that can be another one than you expect; naming the link is safer.
- A page that answers "not found" in a normal layout looks like any other page. Add a condition on `{page.title}` if that matters.
- Macros are understood in English only.

## Files

| File | Part |
| --- | --- |
| `macros.py` | The format, its checks, the summary, and the folder of saved macros |
| `macro_words.py` | Understands commands, inputs, changes, conditions and repetitions, without a model |
| `macro_maker.py` | Drafts from a description or a recording, and checks the draft against your words |
| `macro_edit.py` | Changes to a draft |
| `macro_mode.py` | The conversation: describing, recording, reviewing, saving, asking for inputs |
| `macro_run.py` | Runs a macro: counter, limits, skipping, errors, pause, preview, final check |
| `webdesk.py` | Pages, links, tabs and cells in the browser |
| `sheets.py` | Addresses and tables of Google Sheets |

## More things to use it for

| Task | Works today | What would help |
| --- | --- | --- |
| **Check links**: open every address in a list and note the title or the final address of the page | Yes, with `{page.title}` and `{page.address}` | - |
| **Look for a word on many pages**: "sold out", "we are hiring", your company's name | Yes: `if` on `{page.text}`, then `set_cell` | - |
| **Compare prices or stock** in a list of product pages | Only for fixed words | A step that reads one value from a page into a column: the model proposes it, code accepts it only if it stands on the page word for word |
| **Type rows into a web form**, such as contacts into a CRM | Yes, but every row asks before a text from the sheet is typed | One question for the whole run, showing the fields and the first rows, as there is for addresses |
| **Draft a mail for each row**, with the name and the matter from the sheet | Partly: the mail step works in requests, not yet inside a loop | A `draft_mail` step. Sending stays with you |
| **Weekly report**: open five fixed pages and collect what they say in Notepad | Partly: one topic works as a normal request without a macro | A `note` step that collects texts from all turns |
| **Download invoices** from a portal, one per month | Partly: signing in stays with you | A `download` step that waits for the file and gives it a name |
