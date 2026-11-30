# Connecting Gmail (optional)

> **Not yet verified live.** Gmail sync is tested against a simulated mailbox with fictional mail. A sign-in and sync against a real Gmail
> account has not been part of this release's validation. Check its first results on your dashboard before relying on them.

With Gmail connected, JobAI can:

- match confirmation emails to applications, which turns "submitted, no confirmation seen" into a confirmed or still-uncertain result;
- notice interview requests, assessments, offers, rejections and closed positions;
- optionally, only if you allow it, file job mail into a `Jobs` label so your inbox stays clean.

**Read-only by default.** JobAI asks Google for the `gmail.readonly` scope: it reads messages and changes nothing in your mailbox. Filing job
mail into a `Jobs` label is off unless you opt in when you sign in (`--allow-filing`, below). That asks for `gmail.modify` instead. Google's
description of that scope also covers composing and sending mail and moving mail to Trash (not permanent deletion). JobAI's code only reads
messages and, with that opt-in, changes labels: it never sends mail, never deletes or trashes mail, and never types codes from your mail into
forms. Treat either token like a password.

## What a job email can change

- **Only mail from the employer changes an application.** That means mail whose sender is the employer (its name, or an address on its own
  domain), or the employer's hiring system (Greenhouse, Lever, Ashby, ...) with the employer named in the sender or subject.
- **Mail from anyone else is only a suggestion.** This covers recruiting agencies and job-board messages that mention an employer. JobAI
  records an `email_match_suggested` event naming the application it may be about, and changes nothing: no status, no confirmation, no
  reply draft, no notification. Review it in Gmail and update the application yourself if it is about that one.
- **A closed position is not a rejection.** "The position has been filled", "the role was closed" or "the requisition was cancelled" set the
  status **Position Closed**. The email is kept with the application as evidence: its subject, sender, date and a message hash, never the
  body. An explicit rejection of you ("we have decided to move forward with other candidates") is recorded as **Rejected**, and outranks a
  closure in either order. Analytics count closed positions separately from rejections.
- A missing reply is never counted as a rejection.

You use **your own** Google OAuth client. No developer project is involved, and no one else's client can read your mail.

## 1. Create an OAuth client (once)

1. Go to <https://console.cloud.google.com/> and create a project of your own (any name). It costs nothing.
2. **APIs & Services → Library**: enable the **Gmail API**.
3. **APIs & Services → OAuth consent screen**: choose **External**, fill in the app name and your email, and add your own Gmail address under
   **Test users**. Leaving the app in *Testing* is fine for personal use. Google may ask you to sign in again every 7 days while it is in
   Testing.
4. **APIs & Services → Credentials → Create credentials → OAuth client ID**, type **Desktop app**. Download the JSON file. Keep it private
   and outside the repository. Never commit it.

## 2. Sign in and store the token locally

```bash
python scripts/gmail_auth.py --local ~/Downloads/client_secret_XXXX.json                 # read-only (the default)
python scripts/gmail_auth.py --local --allow-filing ~/Downloads/client_secret_XXXX.json  # opt in: also file job mail into a Jobs label
```

To go back to read-only after allowing filing, remove JobAI's access at <https://myaccount.google.com/permissions> and sign in again without
`--allow-filing`.

A browser opens. Sign in as the Gmail account you use for applications (the `applicant_email` in `config.toml`), then approve. The
token is written to `$JOBAI_HOME/secrets/gmail_token.json` (default `~/.jobai/secrets/gmail_token.json`), mode 600 in a 700 folder.
`jobai doctor` reports whether a token is present (it never opens or prints it).

`--local` is the default unless `JOBAI_STORE=firestore`. `--cloud` stores the token in Google Secret Manager in your active `gcloud`
project instead (the optional own-cloud path); the engine then reads it through `GMAIL_TOKEN_SECRET`.

JobAI looks for the token in this order: the `GMAIL_TOKEN_JSON` environment variable (the token itself), the file
`$JOBAI_HOME/secrets/gmail_token.json`, then Secret Manager when `GMAIL_TOKEN_SECRET` is set. A `gmail_token.json` left directly in the
home folder by an older version is not read; `jobai doctor` warns about it, and you move it into `secrets/` or sign in again.

## 3. Check

```bash
jobai doctor          # "gmail  token file present (not read)"
jobai sync            # reads recent job mail and records what it found
```

## Disconnecting

Delete `$JOBAI_HOME/secrets/gmail_token.json` (or unset `GMAIL_TOKEN_JSON`), and remove JobAI's access at
<https://myaccount.google.com/permissions>.

## Errors

| Message | Meaning | Fix |
|---|---|---|
| `GMAIL_NOT_CONFIGURED` | no token was found | run step 2 |
| `GMAIL_SECRET_MISSING`, `GMAIL_SECRET_ACCESS_DENIED` | own cloud only: the Secret Manager secret is missing, or the service account may not read it | run step 2 with `--cloud`, or grant the accessor role |
| `GMAIL_TOKEN_EXPIRED_OR_REVOKED` | Google refused to refresh the token (expired, revoked, or the 7-day Testing limit) | run step 2 again |
| `GMAIL_TOKEN_LOAD_ERROR` | the token could not be read | check the file permissions and contents, then run step 2 again |
| `email_match_suggested` event | a third party (an agency or a job board) mentioned one of your applications | read it in Gmail; update the application yourself if it is about that one |
