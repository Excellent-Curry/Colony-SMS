# Colony Greetings

Automated birthday and wedding-anniversary SMS service for a residential colony,
built from the SRS (v1.0). Python, FastAPI, SQLAlchemy, SQLite, APScheduler, and an
Android phone as the SMS gateway.

## Run it (Windows, macOS or Linux)

```bash
python -m venv .venv
.venv\Scripts\activate            # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env            # macOS/Linux: cp .env.example .env   (then edit SECRET_KEY)
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Open http://localhost:8000 and sign in. If you left `ADMIN_PASSWORD` empty, the first-run
password is printed in the console once. Change it under Settings.

**Run a single uvicorn process** (no `--workers`), because the scheduler lives inside it.

It starts in **simulation mode**: everything works, messages are logged, but no SMS is sent.
Use "Preview today's messages" and "Send today's messages now" to see the whole flow safely.

## Using it

1. **Settings**: set the colony name (used in messages) and the daily send time (default 09:00 IST).
2. **Residents**: add people one by one, or import a CSV with columns
   `name, mobile, house, consent, birthday, anniversary` (dates like `14-03` or `14-03-1985`).
   Put `yes` in `consent` only for residents who agreed to get SMS.
3. **Greeting text**: edit the default birthday and anniversary messages. The preview shows
   the SMS length; Hindi or other non-English text switches to UCS-2, which fits fewer characters per SMS.
4. **Today / Messages**: see what went out, what failed, and retry or resend.

## Connecting the Android phone

1. Install **SMS Gateway for Android** (github.com/capcom6/android-sms-gateway) on a phone with a SIM
   that has SMS credit, and keep it charged and on the colony Wi-Fi.
2. Enable its local server. Note the address, username and password it shows.
3. In `.env` set `SMS_GATEWAY=android`, `GATEWAY_BASE_URL`, `GATEWAY_USERNAME`, `GATEWAY_PASSWORD`. Restart.
4. **Check the endpoint paths** against the app's own API documentation for your installed version.
   I wrote the adapter from the project's published API (`POST /message`, status `GET /message/{id}`,
   health `GET /health`), and some versions use `/messages`. If sends fail with HTTP 404, change
   `GATEWAY_MESSAGE_PATH`. Do one test send to your own number before going live.
5. Use a **dedicated** phone/SIM if possible. Android and mobile operators can limit or flag
   automatic SMS, so confirm your operator's rules (in India, check TRAI/operator rules for automated messages).

Other gateways (TextBee, OpenSMS, ...) plug in by adding a subclass of `SmsGateway` in
`app/gateway.py` and selecting it in `_build()`.

## How it behaves

- **One run a day** at the send time, plus a **catch-up** on startup if the server was down at that time.
  Duplicate prevention makes extra runs harmless (a database unique index, not just a check).
- **Duplicates**: one automatic message per occasion per date. "Send again" on a message is the only way to resend.
- **Consent** is checked when queueing and again at send time. Withdrawing consent cancels pending messages.
- **Retries**: temporary failures (phone offline, timeouts, HTTP 5xx) retry after the configured delay, up to the
  limit. Permanent failures (invalid number, rejected credentials) stop immediately and show on the Messages page.
  If the phone is unreachable, the pass stops early instead of stacking up timeouts.
- **Late messages are cancelled**: a retry that would land after the occasion's date is cancelled, not sent late.
  An administrator can still use Retry manually.
- **Delivery**: "Handed to phone" means the gateway accepted it, not that it arrived. A background job
  checks the gateway every 5 minutes and upgrades messages to Sent or Delivered when the phone reports it.
- **29 February** birthdays are celebrated on 28 February in non-leap years.
- **Privacy**: all pages and the API require sign-in; passwords use scrypt; secrets come from `.env`;
  administrator actions are recorded under Settings. "Delete permanently" erases a resident and their message history.

## Files

| File | What it does |
|---|---|
| `app/config.py` | Reads settings from `.env`. |
| `app/models.py` | Database tables, the duplicate-prevention index, default settings and greeting texts. |
| `app/services.py` | The core logic: phone validation, SMS length, date matching (incl. 29 Feb), daily job, retries, delivery tracking, dashboard data, CSV import. |
| `app/gateway.py` | `SmsGateway` interface, simulation gateway, Android gateway adapter. |
| `app/scheduler.py` | APScheduler jobs: daily run, 5-minute queue/delivery worker, startup catch-up. |
| `app/security.py` | Password hashing and login throttling. |
| `app/main.py` | The web API, login sessions and app startup. |
| `frontend/` | The dashboard: `index.html`, `app.css`, `app.js` (no build step). |
| `tests/` | 38 tests covering the SRS testing list. Run `python -m pytest`. |

## Backups

The whole system is one file, `colony_sms.db`. Copy it (while the app is stopped, or together with its
`-wal` file) to a USB drive or cloud folder regularly. For growth, change `DATABASE_URL` to PostgreSQL
(add a driver such as `psycopg`) and add Alembic for migrations.
