# Tailor Assist (Chrome + Edge extension)

Fills job applications from your own profile and drafts free-text answers with a local model. It **does not submit**
unless you turn on **Submit for me** in Options.
One code base (Manifest V3) works in both Chrome and Edge.

## Install (once, in each browser)
1. Chrome: open `chrome://extensions`. Edge: open `edge://extensions`.
2. Turn on **Developer mode**, click **Load unpacked**, and choose this `extension` folder.
3. Start the local server (see below), then open the extension's **Options** and paste the access token.

## Run the local server
```
<venv>\Scripts\python scripts\run_server.py            # stub model (no RAM needed; free-text drafts are placeholders)
<venv>\Scripts\python scripts\run_server.py --model ollama   # real drafts from local Qwen3-8B (needs ~6 GB free RAM)
```
It listens on `127.0.0.1:8765` only. The token is in `<data_dir>\server_token.txt` (or add `--show-token`).

## Use
On a Greenhouse, Lever or Workday application page a small panel appears. Click **Fill this page**.
- Green outline: filled from your profile. Amber: model draft to review and edit. Red: needs you.
- Work authorization, sponsorship, EEO/demographics, salary, legal attestations, IDs, passwords and CAPTCHAs are
  never filled, only flagged. You answer them and click Submit yourself.
- A sound and a notification tell you when something needs you (it repeats each minute until you click on the page).
  Upload your own clips (30 seconds max) in Options.
- On any other careers page, click the toolbar icon, then **Fill this page**.

## What it can and cannot do
It can type into text fields, choose dropdown options, tick checkboxes and radios, and attach your resume PDF.
It never clicks Submit or Apply unless you turn on Submit for me; `tests/test_extension_static.py` and the end-to-end
tests enforce this. Going to the next step is built in and always on: on every site it presses the form's own Next /
Continue / Save and Continue button after filling a step, waits while a required question needs you (or presses on
after 45 quiet seconds so the site shows what is missing), and stops at the Review page (never on school job boards,
whose Continue sends your documents). Pause stops it on one site; "Stop: stay on this step" keeps you on one step. It also fills custom dropdowns, Workday's
multi-step forms and boxes inside web components (SmartRecruiters), and attaches the tailored resume and cover letter.

## Submit for me (optional, off by default)
In Options, "Submit applications for me when everything is filled" makes Tailor press the page's Submit button at the
end of an application it filled, after a 10-second countdown with a Stop button and a notification. It still stops for
you when a required question is empty (it never ticks "I certify" boxes), when the page has a CAPTCHA, a password box or
an error, when it drafted written answers (unless you also allow that), on school job boards, and past your daily
limit. Options lists what it submitted.

## Every careers site (optional)
"Run on every careers site" in Options lets the panel work on any company's own site (Chrome asks once). There it only
appears on pages that look like an application form.
