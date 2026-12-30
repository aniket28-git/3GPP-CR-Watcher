# 3GPP CR watcher (v1)

A weekly job that tells the team which 3GPP CRs changed on the specs we own.
v1 covers milestones M1 to M3 of the plan. It **fetches** the CR list for each watched spec, **stores** it in SQLite, **diffs** it against last week and writes an **HTML digest**: one section per spec, categories F/B/C first, status changes highlighted and linked to the WG and TSG documents.

Plan: https://claude.ai/artifact/KW8LmgGuDyhCTah8x1UgHp

---

## Important: the data source changed in M1

The plan assumed per-spec pages like `https://www.3gpp.org/DynaReport/24501-CRs.htm`.
M1 checked this (2 Dec 2026). That page format exists only for a few specs (21.102 works). **All nine watchlist specs return "Sorry, no informations about this document are available".**

v1 therefore reads the **3GPP portal CR list**, which is public, needs no login, and holds richer data:

```
https://portal.3gpp.org/ChangeRequests.aspx?q=1&specnumber=38.331&release=193,194,195,196&pageindex=0
```

* `release=193,194,195,196` = Rel-18 … Rel-21 (the portal numbers releases as Rel-N → 175+N)
* 200 rows per page, newest first; `pageindex` pages through the rest
* Per row: spec, CR #, rev, category, impacted version, target release, title, WG TDoc + status + meeting + source, TSG TDoc + status + meeting + source, new version, work items, remarks

Size today (Rel-18+): 24.501 ≈ 27 pages, 38.331 ≈ 12, 24.301 ≈ 10, the rest 1–4. That is about 60 pages per weekly run, roughly 1 MB each, so a run takes **3–5 minutes**. Pages are cached for 12 h in `data/cache`.

---

## Quick start (Windows work laptop)

You need **Python 3.11 or newer** ([python.org](https://www.python.org/downloads/); tick *Add python.exe to PATH*).

1. Unzip `cr-watcher.zip` anywhere, e.g. `C:\tools\cr-watcher`.
2. Double-click **`setup.bat`** (or run it in a terminal). It creates `.venv` and installs the libraries.
   * Behind a proxy? First run `set HTTPS_PROXY=http://proxy.company:8080` in the same terminal, then `setup.bat`.
3. **`run_tests.bat`**: 82 tests on saved 3GPP pages. No network needed.
   **`docs\demo-snapshot.html`** walks through the whole flow with real captured output; open it in a browser.
   **`demo.bat`** runs M1–M3 offline on the same pages and opens the digest. It writes only to `demo\out\`.
4. If 3gpp.org needs a proxy, set `proxy:` in `config.yaml`.
5. Then, in a terminal in that folder:

```bat
.venv\Scripts\python -m cr_watcher fetch       & rem M1: CR count per spec (no database)
.venv\Scripts\python -m cr_watcher backfill    & rem baseline: store today's state, no events
run_weekly.bat                                  & rem every week: fetch + diff + digest
schedule_weekly.bat                             & rem register Monday 09:00 in Task Scheduler
```

Open `reports\latest.html` in a browser to read the digest.

> The first `run` after `backfill` normally shows few or no changes. The digest only becomes interesting a week later, or right after a TSG plenary.

---

## Web UI

Double-click **`start_ui.bat`**. Your browser opens **http://127.0.0.1:8765/**, which only this laptop can reach. Keep the black window open while you use it.

| Screen | What you can do |
|---|---|
| **Dashboard** | See the last run, changes per spec and the latest changes. Use **Run now** (or **Create baseline** the first time) with a live progress bar and log; the page updates itself when the run ends. **Rebuild baseline** is for after a release-range change. |
| **Digests** | Every run, newest first. Open or download each weekly digest. |
| **Search CRs** | Filter all stored CRs by text (title, WI, TDoc, source, CR #), spec, release, category, WG status and TSG status. Click a CR for all its revisions and its change history. |
| **Settings** | Edit specs, releases, categories, proxy, digest folder and politeness delay. Saves to `config.yaml`, so the CLI and the weekly task use the same values. The **Maintenance** panel runs the one-off steps (see below). |

**`demo_ui.bat`** opens the same UI in **demo mode**, using saved pages with no network. It writes only to `demo\out\`. Click **Create baseline**, pick **Demo week 2** as the source, then click **Run now**.

Notes:
* The UI and `run_weekly.bat` share one database. The scheduled task keeps running whether the UI is open or not.
* Only one run at a time; a second click while a run is going is refused.
* Every form carries a security token, and requests addressed to any other host name are refused. A web page in your browser therefore cannot start runs or change settings behind your back.
* `start_ui.bat --port 9000` uses another port. `--no-browser` skips opening a tab.
* **Team web page (later):** `--host 0.0.0.0` makes it reachable from the network. Before sharing it, put it behind a production server (e.g. `waitress`) and add sign-in. That is the next step and is not done yet.

## Tags: generation, layer, feature (Phase 6)

Every CR is tagged automatically, with no AI:

| Tag | Decided by | Values |
|---|---|---|
| Generation | Spec number (38 → NR, 36 → LTE, 25 → 3G, 44/45 → 2G, 24.501 → NR, 24.301 → LTE), plus **multi-RAT** when the work item or title mentions EN-DC, MR-DC, inter-RAT, E-UTRA (in an NR spec), NR (in an LTE spec) or SRVCC | NR, LTE, multi-RAT, 3G, 2G, 6G |
| Layer | Spec number | PHY, MAC, RLC, PDCP, RRC, NAS, Stage 2 |
| Feature | Patterns on work item + title | NTN, IoT NTN, NB-IoT, LTE-M, RedCap, AI/ML, XR, LP-WUS, Sidelink, Positioning, Ambient IoT, SON/MDT, MIMO, Mobility |

Where you see them:

- **Search CRs:** Generation, Layer and Feature filters, and clickable tag chips on every row.
- **CR page:** its tags, plus **Related CRs**: other CRs with the same work item at the same meeting, across specs.
- **Digest:** tag chips, a filter bar (generation, layer, feature; needs a browser, not a mail client), and a **Feature bundles** section that lists work items with CRs in two or more specs in this run.

Rules live in `cr_watcher/tags.py` (`DEFAULT_RULES`). To change a group, copy it into `config.yaml` under `tag_rules:` (an example is at the end of the file), then run `python -m cr_watcher retag`. It re-tags everything in seconds, without downloading. Tags you add by hand later (source `manual`) are never overwritten.

## Cover sheets (Phase 7)

Every `run` now also reads the cover sheet of each **new CR and new revision**: reason for change, summary of change, consequences if not approved, clauses affected, other specs affected (Y/N and the listed CRs), impact analysis and date. They appear under each new CR in the digest and on the CR page in the web UI. Status changes do not trigger a download.

How it works (`cr_watcher/enrich.py`):

1. The portal's `DownloadTDoc.aspx?contributionUid=R2-2509476` link returns a small HTML page whose JavaScript redirects to the real zip on `www.3gpp.org/ftp/...`. The tool follows that redirect itself, only to 3gpp.org hosts, and waits `request_delay_s` (2 s) between requests.
2. Zips are cached for good in `data\cache\tdocs\` (TDocs never change), so a CR is downloaded once.
3. The `.docx` inside is opened with python-docx. The cover table is found by its row labels and read label by label. Text is taken from every `<w:t>` element, because some forms keep values in Word content controls that python-docx's `cell.text` skips. RAN CRs put an "Impact analysis" block at the end of "Summary of change"; it is split off into its own field.
4. Legacy `.doc` files are converted with LibreOffice (`soffice --headless`) if it is installed (on PATH, in `C:\Program Files\LibreOffice`, or `soffice_path:` in config). Without it, the CR is stored as `not available` with the reason. None of the 16 TDocs checked on 3 Dec 2026 was a `.doc`, so LibreOffice is optional.
5. One bad document never stops the run. Each CR gets a status in the `cr_cover` table: `ok`, `partial` (reason or summary empty), `not available` (nothing readable: no WG TDoc, `.doc` without LibreOffice, not a CR form) or `error` (download or parse failed). The digest has a yellow box listing every CR whose cover sheet was not fully read, with the reason. `error` rows are retried on the next run.

To fill in cover sheets for CRs stored **before** Phase 7 (newest first, about 2 s each):

```
.venv\Scripts\python -m cr_watcher covers                 # 50 most recent CRs without one
.venv\Scripts\python -m cr_watcher covers --limit 300     # more
.venv\Scripts\python -m cr_watcher --specs 38.331 covers  # one spec
.venv\Scripts\python -m cr_watcher covers --retry         # also retry 'not available' (e.g. after installing LibreOffice)
.venv\Scripts\python -m cr_watcher covers --reparse       # re-read stored ones from the cache after a parser fix (no network)
```

First live check (3 Dec 2026, 100 newest CRs): 91 read fully. Of the other nine, five were forms the author left blank (stored as `partial`), one was a DRM-encrypted upload (`not available`), two had lost their "Reason for change:" label cell (now handled), and one FTP file name contained a `+` that the server refused (the tool now also tries `%2B` and the name without `+`).

Set `enrich_covers: false` in `config.yaml` to switch the step off.

## AI summary and impact per layer (Phase 8)

After the cover sheets, each run asks an LLM about every new CR or new revision that has a readable cover sheet:
- a 2–3 line plain summary;
- an impact rating per UE layer (PHY, MAC, RLC, PDCP, RRC, NAS: High / Medium / Low / None), each with a one-line reason;
- a suggested action;
- an effort guess (S / M / L) and a confidence.

These values are always shown with the label **"AI · check the CR"**: purple boxes in the digest, and a card on the CR page.

**What is sent:** only public 3GPP data: the cover sheet, spec, title, category, release, work item and tags. The prompt also carries `team_profile` and `impact_rubric` from `config.yaml`. Nothing is sent for a CR without a readable cover sheet.

**Setup (personal PC, Anthropic):** put the key in an environment variable once. Never put it in `config.yaml`.

```
setx ANTHROPIC_API_KEY "sk-ant-..."
```

Then open a **new** Command Prompt, because `setx` only affects new windows. The defaults in `config.yaml` are `provider: anthropic` and `model: claude-sonnet-5-5`. Without a key, runs still work and the digest simply has no AI boxes.

**Office PC / company gateway:** any endpoint that speaks the OpenAI chat-completions API works:

```yaml
llm:
  provider: openai_compatible
  endpoint: https://<gateway>/v1/chat/completions
  model: <model name on the gateway>
  api_key_env: <variable that holds the gateway key>
```

**Caching:** each CR revision is summarised once. It is asked again only when its cover sheet, the team profile, the rubric or the prompt version (`PROMPT_VERSION` in `summarize.py`) changes. A bad answer (not the required JSON) is retried once with the error. After that the CR shows **"AI unavailable"** with the reason and is retried on the next run. One CR never stops the run.

**Overrides:** on the CR page, a lead can correct any layer rating, the action or the effort, with their name and an optional comment. Corrections are stored in `cr_override` and are never touched by runs. The newest correction wins over the AI value everywhere, and is marked ✎ with the lead's name. A correction belongs to one CR revision; a new revision starts fresh.

**For CRs stored before Phase 8, and for the review check** ("you and a team lead check 20 summaries; agree with ≥ 16 impact ratings"):

```
.venv\Scripts\python -m cr_watcher summarize               # 20 newest CRs with a cover sheet
.venv\Scripts\python -m cr_watcher summarize --limit 50
.venv\Scripts\python -m cr_watcher summarize --force       # ask again even if cached
```

Then open each CR in the web UI (`start_ui.bat` → Search CRs) and correct what you disagree with. If more than 4 of 20 need a correction, tune `team_profile` or `impact_rubric` in `config.yaml` and run `summarize` again: the changed prompt re-summarises automatically.

## Owners, routing and pre-filter (Phase 9)

Every changed CR gets **one owning module lead** and possibly other leads to notify. CRs that cannot concern the product are **pre-filtered**: they are shown dimmed with the reason, never hidden. Two files next to `config.yaml` drive this. Both are **placeholders**: replace the leads, emails and product facts with your team's real ones.

* **`owners.yaml`** lists the modules (lead, work email, optional `about`), the routing rules and a fallback module. Rules are tried in this order:
  1. clause rules (`spec` + `clauses: "5.3.5*"`, matched against the cover sheet's "Clauses affected");
  2. feature rules (Phase 6 tags, e.g. `NTN`);
  3. work-item rules (`wi: "NR_NTN*"`);
  4. spec rules (`spec: "38.32?"`).

  Within one kind, the first match in the file wins. Only the winning rule's `notify` list is used. If nothing matches, the LLM (when configured) suggests a module. The suggestion is marked as an "AI suggestion – please confirm"; otherwise the CR goes to the fallback.
* **`product.yaml`** sets the generations the product has, a `features` map (`"Rel-19"`, `"undecided"` or `"no"`; only `no` pre-filters), and `prefilter` rules. Each rule has one condition (`category`, `ai_all_layers`, `generation` or `feature`) and a `reason`.

Both files are validated. An unknown module, a bad email, a duplicate rule or a clause rule without a spec gives a clear error naming the rule. With a broken file, the run still finishes, routing is skipped, and the error shows in the log and on the Settings page.

**In the UI:**
* **CR page → "Owner and routing":** shows who and why (which rule). You can
  * **Reassign** it to another module;
  * **Confirm** an AI or fallback owner;
  * **Restore** a pre-filtered CR with one click.

  These are stored as overrides with your name and comment. They win on every later run and also for later revisions of the same CR.
* **Settings → Routing:** both files, read-only, plus **"Test a CR"**. Enter a spec and CR number (or what-if clauses, features or work item) to see which rule fires, the full list of rules checked, and the pre-filter result.
* **Search CRs:** filter by **Owner** (reassignments included) and **Pre-filtered**.

**When it runs:** every `run` routes the week's new and revised CRs and **re-routes all CRs routed before**, so an edited `owners.yaml` takes effect on the next run. Manual reassignments are kept. To route CRs stored before Phase 9:

```
.venv\Scripts\python -m cr_watcher route                # 200 newest CRs with a cover sheet
.venv\Scripts\python -m cr_watcher route --no-ai        # rules only, never ask the LLM
```

Done-check from the plan: on one week of live data, at least 85 % of CRs should reach the right lead without a manual reassignment. Count the reassigned ones on the CR pages, or with SQL: `SELECT COUNT(DISTINCT spec||cr_no) FROM cr_override WHERE field='owner'`.

## Lead emails, decisions and My queue (Phase 10)

**Emails run in preview mode: nothing is sent.** After every run the emails are written to `reports\outbox\run<N>\`:
- `.html` to view in a browser, or on the UI's **Outbox** page;
- `.eml` to open in Outlook.

Real sending needs `mail.mode: smtp` plus a service mailbox and the company relay. That code path exists and is tested against a fake SMTP server, but it stays off.

What is built after each run:

| Email | To | Content |
|---|---|---|
| Weekly | each lead with new CRs or revisions this run | only their CRs: **High** first (AI summary and 4 decision links), then Medium and not yet rated (not-yet-rated ones also get decision links), then a count of Low and pre-filtered |
| High impact | the owner, cc the leads to notify | one per High CR, the same day |
| Reminder | each lead | CRs still undecided `reminder_days` (7) after they were first emailed; each CR revision is reminded **once** |
| Owner | `mail.owner_email` | open items per team, plus what was sent |

**Decisions.** There are four: Already implemented (code reference), Needs implementation (target SW release), Not applicable (reason), Monitor (revisit date). Each extra field is optional. A decision is recorded in one of three ways:
* **On the CR page** (Decision card). "Recorded from: a lead's email reply" is for **reply mode** (`mail.decision_mode: reply`), where emails ask leads to reply with ALREADY, NEEDS, NA or MONITOR and you record the answer.
* **From a decision link** in the email (`decision_mode: links`). The link carries a signed, single-use token, valid for 30 days. The secret is the `CRW_TOKEN_SECRET` environment variable, or else `data\.token_secret`, created once. The link opens a short confirm page with one button, so mail link-scanners that "click" every link cannot record a decision. Leads can only use links once the UI is hosted where they can reach it (`mail.base_url`, Phase 13). Until then use reply mode.
* **In bulk from My queue.**

A new revision of a decided CR **reopens** it: it is back in the queue with "Reopened: rev 1 was decided … by …".

**My queue** (`/queue/<module>`) shows:
- counts: to decide, pre-filtered, decided this week, and routing accuracy (the share of the rules' CRs nobody reassigned);
- tabs and filter chips (High, Reopened, generation, feature);
- the CR table sorted by impact, then approved-at-plenary, then newest;
- bulk actions: Not applicable, Monitor, reassign, and **confirm all pre-filtered**;
- **Export to Excel**.

The CR page has the Decision card and a **Timeline** (seen, routed, reassigned, emailed, reminded, decided). The dashboard lists **open items per team**.

Rebuild the emails of a run without fetching, e.g. after editing `owners.yaml`:

```
.venv\Scripts\python -m cr_watcher emails              # latest run
.venv\Scripts\python -m cr_watcher emails --run-id 7
```

## Weekly overview: "This week" (Phase 11)

One block answers "what happened this week, per generation and per layer, and how far are the teams with their decisions". It appears in three places:
- the **This week** page (`/overview`, with links to older runs);
- the **top of the HTML digest**;
- the **top of the tool owner's email**.

It contains:
* **Headline:** CR changes this run, High-impact count for our stack, pre-filtered count, how many the AI rated, and the plenary the run follows (the most frequent TSG meeting per TSG, e.g. "after RAN#114, CT#114").
* **Generation × layer matrix:**
  - rows: 5G NR, 4G LTE, multi-RAT, 3G, 2G, 6G;
  - columns: PHY, MAC, RLC, PDCP, RRC, NAS, Stage 2.

  Each cell shows the count and the High count, and links to Search filtered by run, generation and layer. A CR tagged NR + multi-RAT counts in both rows. Until 6G spec numbers exist, the 6G row says "No CRs yet".
* **AI narrative per generation:** 3–5 bullets, built **only** from this run's per-CR AI summaries and tags (Phase 8), never from raw documents. Every bullet must cite CR numbers from its input; a bullet that cites an unknown CR, or none, is **dropped**, so every bullet links to real CRs of the week. Generations with no AI-summarised CR are left out. Results are cached per run and prompt version.
* **Feature bundles** with their owners, and **decision progress per team**: to decide, High, overdue, decided, pre-filtered. Overdue means undecided and first emailed at least `reminder_days` ago.

Rebuild the narrative of a run, e.g. after adding API credit:

```
.venv\Scripts\python -m cr_watcher narrative            # latest run
.venv\Scripts\python -m cr_watcher narrative --run-id 7 --force
```

## Discussions: who said what (Phase 12)

Each CR page has a **Discussion** section:
- **who proposed it**: exact, from the portal;
- the **revision history**: exact, from the stored revisions plus the meeting's TDoc list (`Is revision of`, `Revised to`, Secretary remarks);
- an **AI summary**: who supported, who raised concerns and why, what changed between revisions, and the outcome.

**Every AI claim names its source passage** (`[P1]`), and the passages are listed under it with their document and paragraph. Where the meeting documents say nothing, the card says **"No recorded discussion"**; it never shows invented positions. A High CR's line in the lead email adds a one-line headline, e.g. "Concern from Xiaomi; not pursued".

**Where the passages come from:** for each WG meeting of a CR's revisions, the tool finds the meeting's FTP folder through the portal redirect of one of its TDocs. It then downloads and caches, in `data\cache\meetings\<meeting>\` (re-listed every 3 days while a meeting is fresh):
- the **chair notes**: `Inbox/Chairs_Notes`;
- the **meeting report**: the newest version of each file in `Report/`;
- the **TDoc list**: `Tdoclist/*.xlsx`.

A passage is each paragraph that mentions one of the CR's TDoc numbers, plus up to 4 following paragraphs (decision, comments). It stops where the next contribution starts.

* **Spike (4 Dec 2026):** RAN2#136 chair notes and reports mention 84 % of our CR TDocs (80 of 81 CRs); the CT1#164 report mentions 100 %. Email-discussion summaries are mostly Rel-20/6G work, so they are not fetched separately.
* **LLM step:** the LLM sees **only** the passages. A claim whose passage id is not in the input is dropped, and nothing is sent when there are no passages.
* **Without an LLM, or with no API credit,** the card shows the passages and the exact revision history ("passages only"). The AI summary is added on the next run once a key works.

```
.venv\Scripts\python -m cr_watcher discussions              # newest 30 CR revisions
.venv\Scripts\python -m cr_watcher discussions --limit 100 --no-ai
```

Set `discussions: false` in `config.yaml` to switch the step off.

## Downloads from the UI (Phase 12.11)

Everything that can be downloaded has a download icon:

- **CR page → Revisions and Cover sheet:** each WG and TSG TDoc has **Word** (the .docx or .doc inside the zip) and **zip**. Discussion → Revision history has a zip icon per TDoc.
- **Search CRs:** an icon next to each WG TDoc (Word) and TSG TDoc (zip).
- **Dashboard and Digests:** **Download** saves the digest as an HTML file. Inside a digest opened in the UI, the zip links also go through the tool.
- **My queue:** **Export to Excel**.
- **Outbox:** each preview email as **html**, and as **eml**, which opens in Outlook.

The portal's own download link sends the browser to the 3GPP file server, which refuses some file names (for example a `+` in the name gives "403 Forbidden"). That is why TDoc downloads did not work from the UI. They now go through the tool, which already handles those names: it uses the copy in `data/cache/tdocs` when there is one (instant for every CR whose cover sheet was read), otherwise it downloads the zip once and keeps it there. If a TDoc cannot be fetched, a page says why, with a link to open it on the portal.

## Look and Settings page (Phase 12.10)

The web UI has a left sidebar grouped by what you do: **Daily work** (Dashboard, This week, My queue, Search CRs), **Tracking** (Releases, Digests, Impact) and **Admin** (Outbox, Settings). Each page opens with a dark header naming the page. On a narrow window or a phone the sidebar becomes a bar along the top. The fonts (IBM Plex Sans, under the SIL Open Font License) are bundled in `cr_watcher/web/static/fonts`, so the look is the same offline and behind the office proxy.

**Settings** now starts with four status tiles: whether AI summaries are on (and why not), whether lead emails are preview files or sent by SMTP, whether the routing files are valid, and how many CRs are stored. A menu on the left jumps to each section. Watched specs show as chips grouped by series (NAS, NR, LTE, other): click × to remove one, or type a number and press Add, then **Save settings**. Category pills choose which CR categories are listed first. Maintenance steps are grouped by what they do, and the routing files are folded away until you open them.

Saving from the page rewrites `config.yaml` without its comments, so the previous file is kept next to it as `config.yaml.bak`. After updating, restart `start_ui.bat` and press Ctrl+F5 in the browser once.

## Release readiness (Phase 12.9)

**Releases** in the menu answers "what does each SW release still have to carry from 3GPP?".

* **Planning a CR for a release:** decide it **Needs implementation** and type the target SW release (for example `R25.1`) in the detail box. It then appears under that release.
* **Statuses:**

  | Status | Meaning |
  |---|---|
  | **done** | the decision was changed to **Already implemented** (the code reference is shown) |
  | **open** | still to do; "new revision" or "revisit due" is noted when it applies |
  | **overdue** | open, and the release's due date has passed |
  | **dropped** | later decided **Not applicable** |

* **Each release** shows a progress bar, counts, and a **Mark implemented** button on every open CR. The button opens the CR page's decision box.
* **Approved at plenary, not decided yet** lists the CRs that are already in the 3GPP specs but that no lead has looked at. This is the compliance gap.

Add your releases and due dates to `config.yaml` to show them in that order and get "overdue" marks:

```yaml
sw_releases:
  R25.1: 2027-03-31
  R25.2: 2027-06-30
```

Releases typed by leads but missing from the list are still shown, just without a date. CRs planned without a release name are grouped under "No target release given".

## Search inside the changes (Phase 12.8)

**Search CRs** has a second text box, **Words in the changes**. It finds CRs by the exact text they change, not just by their title. For example `T304`, `RRCReconfiguration` or `PDCP SN gap` lists every stored CR whose tracked changes contain those words, together with the first matching paragraph, its clause and the hit highlighted.

**Look in** chooses where to match:

| Option | Matches |
|---|---|
| **inserted or deleted text** (default) | words the CR adds or removes |
| **inserted text** / **deleted text** | only one side |
| **anywhere in a changed paragraph** | also the unchanged words around a change |

It combines with all other filters (spec, owner, feature, …). Matching ignores case. It works on CRs whose text changes have been read (Phase 12.4).

## Monitor revisit dates (Phase 12.7)

A **Monitor** decision can carry a revisit date (for example `2027-02-20`, after the next meeting). On that date the CR comes back:

* **My queue:** it reappears under "To decide" with an orange "Revisit due" note (who chose Monitor, when, and their comment). The **Revisit due** chip filters to these CRs.
* **CR page:** it says "Revisit date reached". Decide again, or choose Monitor with a new date to keep watching.
* **Email:** the lead gets one "Revisit" email per revisit date. It is sent by a small **daily task** (`run_revisits.bat`, 09:30, no download) and also by the weekly run. Choosing Monitor again with a new date sends a new email when that date comes.
* **Without a scheduled task:** use **Settings → Maintenance → Send revisit reminders**, or `python -m cr_watcher revisits`.

**After updating, run `schedule_weekly.bat` once more.** It now registers the daily task as well as the Monday run.

## Impact page (Phase 12.6)

**Impact** in the menu shows what the tool has done, counted from its own database:

| Area | What it shows |
|---|---|
| **Coverage** | specs watched, CRs tracked, weekly runs, changes detected |
| **Reading** | cover sheets read, CRs with text changes extracted, meeting discussions found, AI summaries |
| **Routing** | CRs routed, by rule, AI or fallback, pre-filtered, and **routed right first time** (CRs no lead had to reassign) |
| **Decisions** | decided, open, waiting more than 7 days, **median days from "seen" to "decided"**, decisions per week (last 8 weeks), current decision per CR |
| **Runs** | changes found per weekly run |

Only one number is an estimate: **reading time done by the tool** = cover sheets read × the minutes per CR you type in (default 10, between 1 and 240). The page says so next to it. All counts are per CR, not per revision.

## Deciding from the queue (Phase 12.5)

In **My queue**, every CR in the "To decide" tab has four buttons: **Implemented**, **Needs impl.**, **N/A** and **Monitor**. One click records the decision with the name from the "Your name" box (remembered in the browser), and the row turns green. No page reload is needed.

Keyboard shortcuts (not while typing in a field):

| Key | Does |
|---|---|
| `J` / `K` (or ↓ / ↑) | next / previous CR |
| `1` `2` `3` `4` | Already implemented / Needs implementation / Not applicable / Monitor |
| `X` | tick the row for a bulk action |
| `Enter` | open the CR page |

The rules are the same as on the CR page: a name is required, a "Monitor" revisit date must be a real date, and only CRs in this queue can be decided here. To add a code reference, a target release or a comment, open the CR page.

## What changes in the spec (Phase 12.4)

The CR page shows the **exact text the CR changes**, grouped by clause, like a code diff: <ins>inserted</ins> and ~~deleted~~ words with a little unchanged text around them. It comes word for word from the author's Word "track changes" in the CR's TDoc, not from the AI.

* The changes are read together with the cover sheet, from the same downloaded file, and stored in the `cr_changes` table.
* For CRs whose cover sheet was read before this phase, click **Settings → Maintenance → Re-read cached cover sheets**. It works from the downloaded files, with no network.
* A CR written without track changes says so; very large CRs show the first 150 changed paragraphs.
* Heading styles are recognised by name, so documents from a Word set to another language (style ids such as `4` or `berschrift3`) still group by clause.

## Maintenance buttons (Phase 12.1)

**Settings → Maintenance** runs the same one-off steps as the command-line commands, so day to day you only need `start_ui.bat`. The weekly run already does all of this for new CRs. These buttons are for CRs stored before a phase existed, or for after you edit a file.

| Button | Same as | Options |
|---|---|---|
| Read cover sheets | `covers` | Newest N (default 50), also retry "not available" |
| Re-read cached cover sheets | `covers --reparse` | (no downloads; also fills in the text changes) |
| AI summaries | `summarize` | Newest N (default 20) |
| Re-route | `route` | Newest N (default 200), no AI |
| Read meeting notes | `discussions` | Newest N (default 30), no AI |
| Rebuild overview narrative | `narrative --force` | latest weekly run |
| Rebuild emails | `emails` | latest weekly run |
| Re-tag all CRs | `retag` | (no downloads) |

* Each button starts a background job with the same progress box as **Run now**. Only one job runs at a time, so a second click while anything is running is refused.
* When the AI cannot run (no key, no credit), the result box says so in yellow. Steps with a **no AI** tick box still do their non-AI work.
* The "Not read yet", "Not routed yet" and "No AI summary yet" notes on a CR page link straight to the matching button.
* Still outside the UI, on purpose: `setup.bat` (installs what the UI needs), `start_ui.bat` (starts it), `schedule_weekly.bat` (changes Windows Task Scheduler) and `run_tests.bat` (developer check).

## What each milestone looks like

### M1: `python -m cr_watcher fetch`

Downloads and parses every page and prints the CR count per spec. Nothing is stored. Output from the saved fixtures (`--offline tests/fixtures`, page 0 only, trimmed to a few rows):

```
Spec       Pages  CR rows   Portal  Newest CR
------------------------------------------------------------------------------
24.501      1/27        6     5271  CR 7297 rev 1 (Rel-20) General section for MO-SMS2ERC con
24.301      1/10        5     1971  CR 4776 rev - (Rel-20) Adding the missing Iu mode in deri
38.331      1/12        6     2261  CR 5950 rev 1 (Rel-18) Clarification on validity duration
...
```

On the network you will see `27/27`, `12/12` and so on, and `CR rows` close to the `Portal` column. It is slightly lower if a row is listed twice: duplicate keys are dropped and logged.

### M2: `backfill`, then `run`

From `demo.bat`, which uses `--config demo\config.yaml` so your real database is untouched:

```
> python -m cr_watcher --offline tests/fixtures backfill
Baseline stored (run #1): 50 CR revisions for 9 specs in ...\data\cr.db

> python -m cr_watcher --offline tests/fixtures/week2 run
Run #2: 4 events
  24.501  CR 7296   rev 1  status_change   WG: postponed -> agreed
  38.331  CR 5947   rev 4  revised
  38.331  CR 5950   rev 1  status_change   TSG: - -> approved
  38.331  CR 5951   rev -  new
Digest: ...\reports\cr-digest-2026-12-02-run2.html
```

`tests/fixtures/week2` is the real week-1 pages plus four known edits (see `tools/make_week2_fixtures.py`). The test `tests/test_store.py` checks that exactly these four events are logged, and none on a repeat run.

### M3: the HTML digest

`reports/latest.html`, with an example in `docs/sample-digest.html`:

* a summary table: new CRs / new revisions / status changes per spec
* one section per spec in config order; categories F, B, C first, then by change type and newest CR
* status changes highlighted in yellow with `WG: postponed → agreed` / `TSG: – → approved`
* links: CR number → portal CR details; WG/TSG TDoc → TDoc page, plus a `[zip]` download link
* a red box at the top if any spec failed to fetch, so missing data is never silent

---

## Commands

| Command | What it does |
|---|---|
| `python -m cr_watcher fetch` | M1: fetch + parse, print counts. No DB writes. |
| `python -m cr_watcher backfill` | Store the current state as the baseline. Records no events. |
| `python -m cr_watcher run` | Fetch, diff against the DB, record events, write the digest. |
| `python -m cr_watcher run --no-digest` | Same without the HTML. |
| `python -m cr_watcher report [--run-id N]` | Re-render the digest of a past run (default: latest). |
| `python -m cr_watcher ui [--demo] [--port N]` | Start the web UI (see above). |
| `python -m cr_watcher retag` | Recompute generation, layer and feature tags for all stored CRs (no network). |
| `python -m cr_watcher discussions [--limit N] [--force] [--no-ai]` | Phase 12: who said what, from chair notes and meeting reports. |
| `python -m cr_watcher narrative [--run-id N] [--force]` | Phase 11: (re)build the AI overview narrative of a run. |
| `python -m cr_watcher revisits` | Phase 12.7: email leads whose Monitor revisit date has come (no fetch; the daily task runs it). |
| `python -m cr_watcher emails [--run-id N]` | Phase 10: build a run's lead emails again (preview files unless `mail.mode: smtp`). |
| `python -m cr_watcher route [--limit N] [--no-ai]` | Phase 9: route stored CRs to module leads and pre-filter (default 200 newest with a cover sheet). |
| `python -m cr_watcher summarize [--limit N] [--force]` | Phase 8: AI summary + impact per layer for stored CRs with a cover sheet (default 20, newest first). |
| `python -m cr_watcher covers [--limit N] [--retry] [--reparse]` | Phase 7: read cover sheets of stored CRs that have none yet, newest first (default 50); `--reparse` re-reads stored ones from the cache. |

Options before the command: `--config FILE`, `--specs 24.501 38.331` (override the list), `--offline DIR` (read saved pages), `-v` (debug log).
Exit codes: `0` OK, `2` one or more specs failed (still writes the digest for the rest), `1` usage problem.

A spec added to `config.yaml` later is baselined automatically on its first `run`, without flooding the digest.

## How changes are detected

The key is `(spec, cr_no, rev)`, as in the plan. Each run compares the fresh rows with the DB:

| Event | Meaning |
|---|---|
| `new` | A CR number never seen before for this spec |
| `revised` | A new revision of a known CR (rev 1 → rev 2) |
| `status_change` | The WG or TSG status of a known revision changed (`field` = `wg` / `tsg`) |

Rules:
* When rev N+1 appears, the portal flips rev N to `revised` at WG. That flip is not reported separately.
* A CR listed without a number is stored as `TBD:<WG TDoc>`. When it gets its number, the row is replaced quietly.
* Rows that vanish from the portal are logged but produce no event.
* Title-only edits are not events.

## Configuration (`config.yaml`)

| Key | Default | Notes |
|---|---|---|
| `specs` | the 9 plan specs | NAS, RRC, L2, stage 2 |
| `min_release` / `max_release` | 18 / 21 | bump `max_release` when Rel-22 opens |
| `categories_first` | `[F, B, C]` | digest ordering |
| `proxy` | `null` | e.g. `http://proxy.company:8080`; otherwise the `HTTPS_PROXY` env var is used |
| `output_dir` | `reports/` | |
| `request_delay_s` | 2 | pause between page downloads |
| `db_path`, `cache_dir` | `data/…` | added in build |
| `cache_ttl_hours` | 12 | a re-run on the same day reuses pages |
| `timeout_s`, `max_pages_per_spec` | 90, 80 | safety limits |

Paths are relative to `config.yaml`, so Task Scheduler can start the job from any folder.

## Project layout

```
cr-watcher/
  config.yaml
  owners.yaml          # Phase 9: modules, leads, routing rules (placeholder)
  product.yaml         # Phase 9: what the product supports, pre-filter rules (placeholder)
  cr_watcher/
    __main__.py        # `python -m cr_watcher` entry point
    main.py            # CLI: fetch, backfill, run, report, ui, retag, covers
    service.py         # backfill + weekly run (+ retag), shared by CLI and web UI
    tags.py            # Phase 6: generation, layer and feature tags, bundles
    enrich.py          # Phase 7: TDoc download (portal redirect), cover-sheet parsing
    summarize.py       # Phase 8: LLM clients, prompt, JSON check, cache, overrides
    routing.py         # Phase 9: owners.yaml / product.yaml, rules, pre-filter, AI owner suggestion
    decisions.py       # Phase 10: the 4 decisions, signed single-use decision links, reopen logic
    queue.py           # Phase 10: per-lead work list (shared by My queue, emails, overview)
    notify.py          # Phase 10: weekly / High / reminder / owner emails; preview or SMTP
    narrative.py       # Phase 11: weekly overview (headline, matrix, AI narrative, bundles, teams)
    discussions.py     # Phase 12: meeting documents, passages per CR, sourced AI summary
    web/               # Flask UI: app.py, jobs.py (background jobs), maintenance.py (Settings buttons), queries.py, templates/, static/
    config.py          # (added) loads config.yaml
    fetch.py           # portal pages: retry, delay, proxy, cache, paging
    parse.py           # HTML grid -> CrRecord (columns found by header text)
    store.py           # SQLite: cr, cr_event, run, cr_tag, cr_cover, cr_ai, cr_override, cr_route,
                       #         cr_decision, cr_mail, cr_token_used, cr_narrative, cr_meeting, cr_discussion
    diff.py            # new / revised / status_change
    report.py          # Jinja2 HTML digest
    templates/digest.html.j2
  tests/               # pytest; fixtures = real portal pages (+ week2 with known edits)
  tests/fixtures/coversheets/  # 6 real CR TDoc zips, a .doc copy, 2 portal redirect pages (Phase 7)
  tools/make_week2_fixtures.py
  tools/spike_coversheets.py   # Phase 7 spike: downloads sample TDocs, writes SPIKE.txt
  tools/spike_discussions.py   # Phase 12 spike: meeting folders, chair notes, reports, TDoc lists
  tests/fixtures/discussions/  # RAN2#136 chair notes, XR notes, report, TDoc list; CT1#164 report
  docs/sample-digest.html
  docs/demo-snapshot.html  # whole flow, real output (tools/make_demo_snapshot.py)
  demo/config.yaml     # offline demo writes to demo/out/
  setup.bat  demo.bat  start_ui.bat  demo_ui.bat  run_weekly.bat  schedule_weekly.bat  run_tests.bat
  data/                # cr.db, cache/, cr-watcher.log (created at runtime)
  reports/             # digests (created at runtime)
```
Phase 13 (tickets, hosting) is optional and not built.

### Database

`data/cr.db` is a normal SQLite file. You can open it with [DB Browser for SQLite](https://sqlitebrowser.org/) or `sqlite3`. Useful queries:

```sql
-- Everything that changed in the last run
SELECT e.event, e.field, e.old_status, e.new_status, c.spec, c.cr_no, c.rev, c.title
FROM cr_event e JOIN cr c USING (spec, cr_no, rev)
WHERE e.run_id = (SELECT MAX(run_id) FROM run WHERE kind = 'run');

-- Cover sheets that could not be read, and why (Phase 7)
SELECT spec, cr_no, rev, wg_doc, status, error FROM cr_cover WHERE status NOT IN ('ok', 'partial');

-- Approved Rel-19 CRs on 38.331 with the version they created
SELECT cr_no, rev, category, title, tsg_meeting, to_ver FROM cr
WHERE spec = '38.331' AND release = 'Rel-19' AND tsg_status = 'approved' ORDER BY cr_no DESC;
```

Columns added beyond the plan: `wg_status`, `wg_meeting`, `wg_source`, `tsg_meeting`, `tsg_source`, `remarks`, `portal_cr_id`, and in `cr_event`, `field`. In `run` the additions are `kind` and `finished_at`. `cover_date` is filled from the cover sheet (Phase 7); the full cover-sheet fields are in `cr_cover`.

## Troubleshooting

* **`SSLError` / certificate verify failed**: the company inspects HTTPS. `truststore` (installed by `setup.bat`) makes Python trust the Windows certificate store, which normally fixes this. Check that `pip install -r requirements.txt` succeeded.
* **`ProxyError` / timeouts**: set `proxy:` in `config.yaml`, or `set HTTPS_PROXY=...` before running.
* **`ParseError: CR grid columns missing`**: the portal changed its layout. The run stops for that spec and the digest shows a red box. Save a fresh page as a fixture, adjust `HEADER_TO_FIELD` in `parse.py`, and re-run the tests.
* **Slow**: about 60 pages × (download + 2 s delay). Only the weekly run pays this; same-day re-runs use the cache.
* **"AI summaries: off - no API key"**: the environment variable named in `llm.api_key_env` is not set in this window. Run `setx`, then open a new Command Prompt (Task Scheduler picks it up after you log in again).
* **"AI unavailable: HTTP 401/403"**: wrong key, or a gateway that needs another `endpoint`. **HTTP 429/529**: rate limit or overload; retried next run.
* **"credit balance is too low"**: the Anthropic API needs prepaid credits (console.anthropic.com → Plans & Billing), separate from a Claude.ai subscription. On this or any other account-wide error (401, 403, billing, quota) the run stops asking after the first CR; the rest are asked next time.
* **"Routing: skipped - owners.yaml: ..."**: fix the named entry; Settings → Routing shows the same message.
* **Cover sheet `error: download failed`**: same network causes as above; the CR is retried on the next run, or run `covers`.
* **Cover sheet `not available: legacy .doc ...`**: install LibreOffice (or set `soffice_path:`), then `covers --retry`.
* Everything is logged to `data\cr-watcher.log`.

---

## Python idioms used here (for C/C++ readers)

| You'll see | Read it as |
|---|---|
| `@dataclass class CrRecord: spec: str ...` | A struct; Python writes the constructor, `==` and printing for you. `frozen=True` makes it const (and hashable, so usable as a map key). |
| `@property def key(self)` | A getter you read like a field: `rec.key`, not `rec.key()`. |
| `dict[str, int]`, `list[CrRecord]`, `str \| None` | Type hints only, not enforced at runtime. `X \| None` ≈ a nullable pointer. |
| `{r.key: r for r in records}` | Build a hash map in one line (a "comprehension"). Same with `[...]` for lists and `{...}` for sets. |
| `with Store(path) as st:` | RAII: `st` is closed when the block ends, even after an exception. |
| `for spec, res, err in fetch_all(...)` with `yield` | A generator: a lazy iterator that hands back one result at a time. |
| `CrRecord(**values)` | Expand a dict into named arguments: `CrRecord(spec=..., cr_no=...)`. |
| `sorted(rows, key=lambda r: (...))` | Sort by a computed tuple, compared field by field like `std::tie`. |
| `a or b` | `a` if it is "truthy" (not None/empty/0), else `b`. Used for defaults. |
| `try: ... except (A, B) as exc:` | `catch` for several exception types. |
| `if __name__ == "__main__":` | `main()`: runs only when the file is executed, not imported. |
| `.venv` | A per-project copy of Python plus libraries, like a vendored toolchain. Nothing is installed system-wide. |

## Next (v2, plan M4–M5)

M4 reads the reason, summary and consequences from each new CR's cover sheet (`[zip]` link → .docx). M5 adds the LLM summary with an impact tag, plus email or Teams delivery.
