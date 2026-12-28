# Khalass – setup for a live run

Everything below goes in `.env` (already created, never committed). Fill it in yourself;
never paste keys or passwords in a chat.

## 1. Claude (AI)

You need an **Anthropic** credential. OpenRouter and OpenAI keys (`sk-or-…`, `sk-…` from
OpenAI) do not work: the app calls Anthropic's Claude API directly.

- Recommended: run `ant auth login` in your own terminal (needs a Claude Console account,
  separate from claude.ai). No key to copy.
- Or create an API key at the Claude Console and set `ANTHROPIC_API_KEY=` in `.env`.

Then in `.env`:

```env
LLM_MODE=live
LLM_BUDGET_USD=3.00     # the app stops calling Claude at $3 (per database)
```

Also set a $3 spend limit in the Console: it is the only limit that applies outside the app.

**Cheapest test (one client, one run, about 6 AI calls, around one cent):**

```powershell
uv run python -m scripts.run_demo --live --only KH-001
```

It uses a temporary database and console email, so no real mail is sent.

## 2. Email

What is needed, exactly:

| Item | Where to get it | `.env` line |
|---|---|---|
| A dedicated mailbox for the assistant (e.g. a new Gmail account) | gmail.com | `GMAIL_ADDRESS=` |
| 2-step verification turned on for that mailbox | Google account › Security | – |
| An **app password** (16 letters) | Google account › Security › App passwords | `GMAIL_APP_PASSWORD=` |
| IMAP turned on | Gmail › Settings › Forwarding and POP/IMAP | – |
| The test addresses allowed to receive mail (yours, a teammate's playing the client) | you choose | `EMAIL_ALLOWLIST=a@x.com,b@y.com` |
| The company identity printed on emails and PDFs | your company | `COMPANY_NAME=`, `COMPANY_ICE=`, `COMPANY_EMAIL=` |
| Lawyer address (optional) | – | `LAWYER_EMAIL=` |

No API is needed: the app uses standard SMTP (send) and IMAP (receive). Another provider
works too: change `SMTP_HOST`, `SMTP_PORT` (465 = SSL, 587 = STARTTLS), `IMAP_HOST`, `IMAP_PORT`.

Then:

```powershell
uv run python -m app.mailer
```

It logs in to SMTP and IMAP without sending anything and prints `connexion OK` for both.
Set `EMAIL_MODE=gmail`, start the app, import one client **whose email is in
`EMAIL_ALLOWLIST`**, approve the first email, and reply to it from that mailbox. The reply
appears in the case within about 10 seconds.

## 3. Moroccan legal texts (legal search)

Put the **official** texts in `data/legal/` (PDF with selectable text, DOCX or TXT), or add
them in Paramètres › Textes juridiques. Suggested texts, from official sources (SGG, Ministry
of Justice): Constitution 2011, Code de commerce (loi 15-95), Dahir des obligations et
contrats, loi 32-10 on payment delays, loi 69-21.

- Texts are split by article and searched locally: no AI call, no cost.
- Each case page shows the most relevant articles, and the lawyer file has a section
  "9. Références juridiques à vérifier".
- They are **never** sent to clients or given to the AI that writes client emails
  (the spec forbids citing a law to a client).
- Scanned PDFs without text are skipped and reported.

## 4. Run

```powershell
uv run uvicorn app.main:app --port 8000
```

Open http://localhost:8000.
