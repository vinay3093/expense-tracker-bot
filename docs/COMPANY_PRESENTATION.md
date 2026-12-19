# Expense Tracker Bot — Company Presentation & End-to-End Architecture

> **Audience:** Everyone in the company — Executives, Product, Operations, and Engineering  
> **Status:** Live in Production ($0/month free-tier stack)  
> **Stack:** Python 3.11 · Telegram Bot API · Groq (`openai/gpt-oss-120b`) · Google Sheets API · Render · GitHub Actions

---

## 1. Executive Summary (For Everyone)

### The Problem
Tracking personal or team expenses usually fails for one reason: **friction**. Opening a spreadsheet, picking a date, choosing a category, converting currencies, and reconciling trips or recurring bills takes too many clicks—so people stop doing it.

### The Solution
**Expense Tracker Bot** turns a normal **Telegram chat** into a 24/7 financial assistant backed by structured **Google Sheets**.

You type plain English:
> *"spent 40 on coffee today"*  
> *"1500 INR groceries yesterday at Costco"*  
> *"change expense 12 to 50"*  
> *"how much did I spend on food this month?"*

Within seconds, the bot understands the intent, converts currencies, writes a clean row to Google Sheets, updates monthly and year-to-date rollups, and confirms with a permanent expense number (`#160`).

### Why It Matters Technically
- **$0/month operating cost** using free tiers (Render, Groq, Google Sheets, GitHub Actions).
- **Hybrid AI + Deterministic design:** Sensitive documents (pay stubs, rent statements) and ledger commands (`delete`, `edit`, `switch trip`) **never touch the LLM**—they are handled by deterministic Python parsers for speed, accuracy, and privacy.
- **Zero-lock-in storage:** Behind a clean `LedgerBackend` interface, Google Sheets is the live UI today, while a Postgres/NocoDB backend is already implemented and tested for future scale.

---

## 2. Feature Overview (What the System Does)

| Capability | How a User Triggers It | What Happens Under the Hood |
| :--- | :--- | :--- |
| **Natural-Language Expense Logging** | `"spent $18.50 on lunch at Chipotle"` | Two-stage LLM extracts date, amount, currency, category, vendor, note; converts FX; appends 1 row with permanent `#N`. |
| **Multi-Currency Conversion** | `"1500 INR groceries yesterday"` | Live FX lookup with local cache; stores both original currency and USD equivalent (`Amount (USD)` + `FX Rate`). |
| **Permanent Expense Numbers** | `"delete expense 12"`, `"change expense 12 to 50"`, `"what is expense 12"` | Every row receives a forever integer `#N` + hidden UUID. Backdated rows sort chronologically without renumbering. |
| **Trip Mode** | `"make a California trip from 2026-10-24 to 2026-11-02 budget 3500"` | Tags expenses to the active trip and projects a copy into a dedicated trip tab (`Travelling/Vacations`). Supports inline Telegram mode buttons. |
| **Pay-Stub / Salary Tracking** | Send PDF with caption `sal:` or ask `"what was my gross pay for 2026"` | Parsed **100% in memory with `pypdf`** (never saved to disk, never sent to the LLM). Writes to a separate `Salary Review` sheet. |
| **Apartment Rent Tracking** | Send PDF or text starting with `rent entry` | Deterministic parser updates the existing `Month / Purpose / Date / Bucks Spent / Monthly total` layout in place, preserving manual rows and merges. |
| **Spending Q&A & Summaries** | `"how much for food this month?"`, `/summary month` | Queries the ledger directly and returns totals, category breakdowns, and period-over-period comparisons. |
| **Automated Sunday Digest** | Automatic every Sunday at 6:00 PM local time | Background async task reads the ledger off the event loop and sends this week's category totals + month-to-date rollup. |

---

## 3. End-to-End System Architecture

### Visual Diagram (Mermaid)

```mermaid
flowchart TB
    subgraph Client["1. User Interface"]
        TG["Telegram App\n(Text, Commands, Buttons, PDFs)"]
    end

    subgraph Runtime["2. Bot Runtime (Render Free · Python 3.11)"]
        POLL["Telegram Long-Poller\n(python-telegram-bot v21)"]
        HEALTH["HTTP Health Server\n(GET /health)"]
        DIGEST["Sunday 6pm Digest Task\n(asyncio.to_thread)"]
        AUTH["Allow-List Authorizer\n(TELEGRAM_ALLOWED_USERS)"]
        ROUTER["Deterministic-First Router\n(MessageProcessor.process)"]
    end

    subgraph Deterministic["3A. Zero-LLM Paths (Fast & Private)"]
        SAL["Salary Parser\n(in-memory pypdf)"]
        RENT["Rent Parser\n(in-memory pypdf / text)"]
        ACT["Chat Actions\n(delete / edit / show / switch)"]
        TRIP["Trip Service\n(create / switch / close / sync)"]
    end

    subgraph AI["3B. LLM Pipeline (Groq · openai/gpt-oss-120b)"]
        S1["Stage 1: Intent Classifier\n(log_expense | query_* | unclear)"]
        S2["Stage 2: Structured Extractor\n(Pydantic + JSON repair)"]
        FX["FX Currency Converter\n(Live rates + cache)"]
    end

    subgraph Storage["4. Storage Layer (LedgerBackend Protocol)"]
        SHEETS["Google Sheets Adapter\n(gspread + retry + quota cache)"]
        PG["Postgres / NocoDB Adapter\n(Optional scale-out mirror)"]
    end

    subgraph Workbooks["5. Google Sheets Workbooks"]
        DAILY["Daily Expense 2026\n(Transactions, Monthly, YTD, Trips)"]
        VAC["Travelling / Vacations\n(Per-trip tabs)"]
        SAL_SH["Salary Review\n(Pay-stub ledger)"]
        RENT_SH["USA_Appartments\n(Month / Purpose rent sheet)"]
    end

    TG <--> POLL
    POLL --> AUTH --> ROUTER
    ROUTER -->|"pay stub / sal:"| SAL --> SAL_SH
    ROUTER -->|"rent entry"| RENT --> RENT_SH
    ROUTER -->|"delete / edit / show / switch"| ACT --> SHEETS
    ROUTER -->|"/trip or trip create"| TRIP --> DAILY
    TRIP --> VAC
    ROUTER -->|"free-text spend or question"| S1 --> S2
    S2 -->|"log_expense"| FX --> SHEETS
    S2 -->|"query_*"| SHEETS
    SHEETS --> DAILY
    SHEETS -.->|"optional mirror"| PG
    DIGEST --> SHEETS
    DIGEST -->|"Sunday 6pm DM"| TG
```

### Plain-Text Diagram (For Slides / Terminal / Email)

```text
  [Telegram User]
         │  (text, PDF, inline buttons)
         ▼
  [Telegram Long-Poller + Allow-List Auth]  ◄── [GET /health keep-alive]
         │
         ▼
  [Deterministic-First Router]
     ├── "sal:" / pay-stub PDF ──► In-memory pypdf ──► [Salary Review Sheet]
     ├── "rent entry" / PDF    ──► In-memory pypdf ──► [Rent Sheet (in-place)]
     ├── delete / edit / show  ──► Identity Engine ──► [Daily Expense Sheet]
     ├── /trip / trip switch   ──► Trip Service    ──► [Trips + Vacation Sheet]
     └── Free-text message     ──► [Groq LLM: openai/gpt-oss-120b]
                                      ├── Stage 1: Intent Classification
                                      └── Stage 2: Pydantic Schema Extraction
                                             ├── log_expense ──► FX Convert ──► [Sheets Append]
                                             └── query_*     ──► Retrieval  ──► [Telegram Reply]
```

---

## 4. Deep Dive: How a Message Flows End-to-End

### Step 1 — Security Gate (`Authorizer`)
Every incoming Telegram update is checked against `TELEGRAM_ALLOWED_USERS` before any parser, LLM, or spreadsheet is touched. Unauthorized users are rejected immediately with zero API cost.

### Step 2 — Deterministic-First Routing (`MessageProcessor.process`)
Most AI apps send every message to an LLM, which is slow, expensive, and error-prone. This bot checks deterministic rules **first**:
1. **Salary / Pay Stub** (`is_salary_text` or `sal:` PDF) → handled in memory, never sent to Groq.
2. **Rent Statement** (`is_rent_text` or `rent entry` PDF) → handled in memory, updates the existing rent tab layout directly.
3. **Ledger & Mode Actions** (`chat_actions.py`) → handles `delete expense N`, `change expense N to X`, `what is expense N`, `show me November 2026`, `switch to daily`, `switch to California 2026`, and `end the California trip`. Deletes of **$200+** require explicit confirmation (`yes delete N`).
4. **Trip Commands** (`trips.py`) → creates, lists, switches, summarizes, or closes trips.

### Step 3 — Two-Stage LLM Pipeline (`extractor/orchestrator.py`)
Only genuine free-text spending logs and natural-language questions reach Groq (`openai/gpt-oss-120b`):
- **Stage 1 (Intent Classification):** Decides whether the message is `log_expense`, a `query_*` intent, `smalltalk`, or `unclear`. System prompt explicitly forbids classifying admin commands as expenses.
- **Stage 2 (Structured Extraction):** Extracts a strict Pydantic model (`ExpenseEntry` or `RetrievalQuery`) using the user's configured `TIMEZONE` (`America/Chicago`) so relative dates like *"yesterday"* or *"last Tuesday"* resolve accurately. Includes automatic JSON repair and exponential-backoff retries on transient errors.
- **Category Normalization:** Maps user synonyms (e.g., *"Starbucks"*, *"chipotle"*) to canonical categories defined in `categories.yaml`.

### Step 4 — Quota-Optimized Write Path (`ledger/sheets/`)
Google Sheets enforces ~60 reads and ~60 writes per minute per service account. To stay fast and reliable even when logging multiple expenses back-to-back:
- **Format-Once Initialization:** The `Transactions` tab header and formatting are verified once per process, not re-applied on every expense.
- **Single-Row Append:** A normal current-date expense writes **only that 1 row** with `max(expense_no) + 1` and a permanent UUID. Full-tab sort/rewrite runs *only* when an expense is backdated above existing rows.
- **In-Memory Trip Cache:** The `Trips` registry is cached in memory and refreshed only when a trip is created, switched, or closed.
- **Resilient Replies:** If refreshing the inline mode buttons fails after a row is saved, the bot still confirms the saved expense—preventing accidental duplicate re-sends.
- **Transient Retry:** Google `429` / `5xx` responses are retried automatically before surfacing an error.

### Step 5 — Automated Sunday Digest (`pipeline/weekly.py` + `telegram_app/factory.py`)
Every Sunday at **6:00 PM** in the user's timezone:
- Runs the Google Sheets read in a background worker thread (`asyncio.to_thread`) so Telegram polling is never blocked.
- **First Sunday of the month:** Sends one block (that week only, clipped to the 1st of the month).
- **Second Sunday onward:** Sends two blocks — **this week's category totals** followed by **month-to-date category totals**.

---

## 5. Data Model & Spreadsheet Architecture

### Master Ledger (`Transactions` Tab — 17 Columns)
- **User-facing columns:** `Date`, `Day`, `Month`, `Year`, `Category`, `Note`, `Vendor`, `Amount`, `Currency`, `Amount (USD)`, `FX Rate` (`0.0000`), `Timestamp`, `Trip`, `Expense` (`#N`).
- **Hidden audit/system columns:** `Source`, `Trace ID`, `Expense ID` (UUID) — hidden in the UI to keep the sheet clean while preserving full auditability and future database migration readiness.
- **Rollup Tabs:** Monthly tabs (`November 2026`, `December 2026`, …) and `YTD 2026` use `SUMIFS` / `COUNTIFS` / `MAXIFS` / `QUERY` formulas referencing whole columns on `Transactions`, so row sorting never breaks totals.

### Separate Specialized Workbooks
- **`Travelling/Vacations`:** Receives a clean 8-column projection (`Date`, `Category`, `Note`, `Vendor`, `Amount`, `Currency`, `Amount (USD)`, `Expense`) for each trip tab.
- **`Salary Review`:** Stores pay-stub breakdowns by pay date without mixing income into daily spend.
- **`USA_Appartments`:** Stores apartment rent charges in a `Month / Purpose / Date / Bucks Spent / Monthly total` layout with merged month blocks and `=SUM` formulas.

---

## 6. Privacy, Security & Engineering Quality

- **Zero-LLM PII Boundary:** Pay-stub PDFs and rent statements are parsed in memory with `pypdf`. They are never written to disk, never sent to any LLM provider, and sensitive fields (SSN, bank accounts, home addresses) are never stored or echoed.
- **Least-Privilege Access:** The Google Service Account can only access spreadsheets explicitly shared with it as Editor.
- **No Secrets in Code:** All tokens and credentials live in environment variables (`.env` locally, Render Secrets in production).
- **Automated CI/CD:**
  - **GitHub Actions CI** runs `ruff` linting and the full `pytest` suite across **Python 3.10, 3.11, and 3.12** on every push to `main`.
  - **Render** auto-deploys from `main` and exposes `GET /health` for uptime monitoring.
- **Pluggable Storage:** A `LedgerBackend` protocol separates business logic from Google Sheets; a Postgres/NocoDB adapter and mirror reconciler are already built and unit-tested.

---

## 7. Suggested 10-Slide Company Presentation Outline

If you are presenting this in a 10–15 minute company demo or tech talk, follow this flow:

1. **Title & 30-Second Hook:** *"Text your expenses like a friend — get a live, structured financial system for $0/month."*
2. **The Problem:** Why manual expense tracking fails (friction, multi-currency, trips, bills).
3. **Live Demo (2 minutes):** Send 1 expense, 1 edit (`change expense N`), 1 question (`how much on food this month?`), and show the Google Sheet updating live.
4. **System Architecture:** Show the Mermaid / ASCII end-to-end diagram (Section 3).
5. **The Key Architectural Insight — Hybrid Routing:** Why we run deterministic Python *before* the LLM (speed, cost, zero hallucinations on delete/edit, privacy on PDFs).
6. **Two-Stage LLM Extraction:** How `openai/gpt-oss-120b` + Pydantic schemas turn messy English into validated rows.
7. **Solving Real Production Pain (Google Sheets Quota):** How we cut API calls per write (single-row append, format-once, in-memory cache, retry).
8. **Privacy by Design:** How pay stubs and rent PDFs are processed in memory with zero LLM exposure.
9. **Automation & Ops:** Sunday 6pm digests, CI across Python 3.10–3.12, and $0/month Render hosting.
10. **What's Next & Q&A:** Statement reconciliation (CSV vs. sheet gap detection) and optional Postgres scale-out.
