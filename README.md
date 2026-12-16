# State-wise Govt Jobs & Exam Lifecycle Bot -> Google Sheet

Runs daily. Tracks every recruitment from notification to result. Later stages
(exam date, admit card, answer key, result...) are linked back to the original
recruitment even when they arrive weeks or months later.

## Sheet tabs (created on first run)

**Recruitments** - one row per recruitment/exam; stage columns fill in over time
Recruitment ID | State | Organization | Exam / Post Name | Vacancies | Qualification |
Notification | Last Date | Exam Date | Admit Card | Answer Key | Result |
Current Stage | Last Update | Notification Link | Latest Update Link | Sources | Match Key
- Notification / Admit Card / Answer Key / Result = date the bot first saw that stage.
- Last Date / Exam Date = the actual dates (Exam Date shows "announced <date>" if the
  post didn't state the date).
- The bot only writes columns A-R. Add your own columns from S onwards (e.g. "Testbook
  page", "Owner", "Done?") - they stay aligned because rows are never re-ordered.

**Updates** - append-only timeline, one row per new stage detected
Update ID | Detected On | Recruitment ID | Stage | State | Organization | Title |
Event Date | Link | Source | Match
Filter "Detected On = today" for today's work list.

**Run Log** - one row per source per run. "could not fetch" / "no rows parsed" = that
site blocked the bot or changed layout.

## Stages detected
Notification, Last Date Extended, Vacancy Revised, Exam Date, Admit Card (incl. hall
ticket / exam city slip), Answer Key, Result, Cut Off, Marks, Interview / DV, Final Result.
"Last Date Extended" and "Vacancy Revised" are also detected automatically when a job
page shows a later last date or a different vacancy count than before.
Skipped: syllabus, exam pattern, previous papers, admission, scholarship, salary posts.

## How a later update finds its recruitment
1. Organization key: the abbreviation (BIADA, IBPS, BPSC...) or initials of the name.
2. Exam words: the post/exam name minus stage words, years and vacancy counts
   (e.g. "BPSC TRE 4.0 Admit Card 2027" -> bpsc | tre 4.0).
3. Same organization + >=60% of exam words in common -> linked ("auto (xx%)").
   Only organization matches and only one open recruitment for it -> linked as
   "check - matched on organization only".
   No match -> new Recruitments row ("new - notification not seen"), e.g. a result
   for an exam announced before the bot started.
Wrong link? Change the Recruitment ID in that Updates row (and fix the Recruitments row).

## Sources (edit SOURCES at the top of state_jobs_bot.py)
- Job notifications by state: linkingsky.com (~30 states), freejobalert.com (21 states)
- Stage pages: freejobalert admit-card, exam-dates, answer-key, exam-results,
  cutoff-marks, interview-results; linkingsky Admit_Cards, Exam_Dates, Answer_Keys,
  Test_Results (linkingsky may load these with JavaScript - check Run Log)
- RSS (all stages): biharjob.co.in, assamcareer, jobofassam, marugujarat, mahabharti,
  haryanajobalert, odishajobsdesk (feed URLs follow WordPress/Blogger patterns - check Run Log)

## Setup (one time)
1. Create an empty Google Sheet; copy its ID from the URL.
2. Google Cloud -> enable Google Sheets API -> Service Account -> JSON key.
3. Share the sheet with the service account email (Editor).
4. GitHub repo -> Settings -> Secrets -> Actions: GSHEET_ID, GOOGLE_CREDS_JSON (full JSON).
5. Actions -> Run workflow once (first run = baseline). Then daily at 07:00 IST.

## Local test
    pip install -r requirements.txt
    python state_jobs_bot.py --dry-run                 # prints new updates, writes nothing
    python state_jobs_bot.py --only fja-admit-card --dry-run
Without the two env vars, a normal run writes output/Recruitments.csv, Updates.csv, Run Log.csv.
