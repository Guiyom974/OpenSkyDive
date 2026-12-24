# Everyday jobs

Some requests need more than clicking: finding the right file, asking before something is lost, and checking the result. OpenSkyDive carries these out as **jobs**. A job is written in code; the model only points at things in a text ("this is the price"), and what it points at must stand there word for word.

Say the sentence, or something close to it. Jobs understand English best and French only in part.

## What every job does

1. **Settles what is unclear first.** Several files, two Thursdays, three people called Marek: it asks, with a numbered list. Answer by voice or by typing: "2", "the first one", "the 31st". You have five minutes.
2. **Keeps a way back.** A changed file gets a backup beside it. Moved and renamed files go on a list: say "undo the sorting" or "undo the renaming".
3. **Checks the result.** The answer lists what was checked. If a check fails, the job says so and does not call itself done.
4. **Asks at the point of no return.** Deleting, sending, posting and typing your details need a yes at the bar. For everything that leaves the computer only a real click or key counts, not a spoken yes.
5. **Can be started again.** Nobody is entered twice and nothing is saved twice.

A job runs only in the normal mode, not in Preview or Guide. If your request asks for more than the job does ("... and email it to Anna"), it goes the usual way instead, so that nothing is silently left out.

## Documents and Office

| Say | What happens | Good to know |
| --- | --- | --- |
| "Take last month's sales from the CSV in Downloads and make a chart in PowerPoint" | Totals by category on a new slide with an editable chart; the total is added up a second time from the file | The CSV is read directly, not through Excel, because Excel changes dates and long numbers while opening it. Different currencies are not added up |
| "Compare these two contracts and list what changed" | A new Word document with every clause added, removed, reworded or renumbered; every quote is looked up in its file | Select both files in File Explorer first. Page numbers for PDFs, sections for Word files. A scan without text is named, not read |
| "Clean up this spreadsheet: remove duplicates, fix the dates, sort by client" | Backup, a question before rows go, dates as 2026-12-24, whole rows sorted, rows counted afterwards | 03/04 is marked, not guessed. A workbook with charts, pivot tables, pictures or formulas that point at single rows is left alone |
| "Turn my meeting notes into minutes and save them as a PDF" | Decisions, and actions with owner and date, in a PDF that is opened and read again | An owner that the notes do not name becomes "no owner named". The layout is built in |
| "Fill in this form with the details from my CV" | The fields that the CV answers word for word are filled in and read back | It never submits. Salary, consent, passport, bank and similar fields are left to you |

## Mail and calendar

These use Gmail and Google Calendar in your own browser, where you are signed in.

| Say | What happens | Good to know |
| --- | --- | --- |
| "Reply to Marek that Thursday works, and put it in my calendar" | Finds the mail, works out the date, looks for conflicts, shows recipient and text, sends after your yes, enters the event and reads it back | Without a yes the reply stays a draft and there is no event |
| "Save all invoices from this month's mail into one folder" | Saves the attachments as "2026-12-03 Acme 120.00 EUR.pdf", each file once | Opening a mail marks it as read. Doubtful mails and missing files are listed |
| "Find a slot next week for a one-hour call with Anna and draft the invitation" | Three free slots, then a filled-in invitation with a Meet link | It looks from 9:00 to 17:30 on weekdays, in your calendar only. Nothing is saved or sent |
| "Summarise my unread mail and tell me what needs an answer today" | Urgent, can wait, for information, with sender and deadline | It reads the list (sender, subject, first words), so that your mails stay unread. A deadline further down in a mail is not seen |

## The web

| Say | What happens | Good to know |
| --- | --- | --- |
| "Find three hotels in Lisbon under 150 euros for 12 to 15 January and put them in a table" | Opens each hotel on Booking, reads the full price for your dates, writes an Excel table | The limit is meant per night, taxes included. Ads are skipped. It asks for missing dates, guests and currency |
| "Put the same groceries as last week in the basket, but don't buy" | Reads the old order, shows the products, adds what is missing, compares the basket | The checkout is refused for the whole job, whatever you or the page say |
| "Look up what changed in the new version of this software and tell me if it affects us" | Compares your version with the maker's release notes, breaking changes first, with the source | You confirm the page, and say what you use the program for |
| "Check these 50 links and mark the broken ones in the sheet" | Every row gets a result; failures are tried twice | Exact codes such as 404 need the [OpenSkyDive browser](GUIDE.md#routines-macros-and-schedules); otherwise the page itself is judged. At most 200 links |

## Files and the laptop

| Say | What happens | Good to know |
| --- | --- | --- |
| "Sort my Downloads folder by type and delete old installers" | Shows the plan, moves the files, then asks separately about installers older than 30 days | Deleted means the Recycle Bin. Files in use stay |
| "Rename these holiday photos by date and place, but show me first" | Shows "IMG_1.jpg -> 2026-08-14 Lisbon 01.jpg" and waits for "go ahead" | The place is looked up on this computer. HEIC and raw photos cannot be read |
| "Set my laptop up for a presentation" | Do Not Disturb, second screen, no sleep, slides on the right screen | Afterwards say "the presentation is over" and everything is put back |
| "My printer isn't working, fix it" | Status, default printer, stuck documents, print service, test page | Windows asks you for the administrator permission. Only you can say whether the paper came out |

## Across apps and over time

| Say | What happens | Good to know |
| --- | --- | --- |
| "When the build finishes, tell the team in chat and open the report" | Watches the window in front without the mouse, then shows you the message with the real result | Nothing is posted if it is not sure that the right channel is open |
| "Copy the new customers from this website into our CRM" | Reads every page of the list, searches the CRM first, shows one record as a sample, checks each record | It asks for the two addresses of your CRM once. If it is interrupted, say the same again |
| "Every Friday at 4, make the weekly report from these three files" | Builds it once now, tests it on last week's files, saves it with its schedule | When it is due, it asks first. A file that is missing or old is reported, never replaced by the last one |

## What it keeps

In `data/jobs/`: the undo lists and the notes of unfinished jobs (deleted after 30 days), the addresses of your CRM, the saved reports, and the settings from before a presentation. The notes of the CRM job hold fingerprints, not names.

The list of places comes from [GeoNames](https://www.geonames.org/), used under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) and shortened to 31,844 towns (`scripts/build_places.py`).

## How far this is tested

Every sentence above has tests that carry it out on made-up files, pages and devices, including what must not happen. Gmail, Google Calendar, Booking, shops, CRMs, the slide show and the printer were not tried for real: they can look different from the stand-ins. [The checklist](../evals/JOBS-CHECKLIST.md) goes through them one by one, with nothing at stake.
