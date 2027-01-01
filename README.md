# FastAPI Daraja STK Push

A WambuLabs educational integration demonstrating Safaricom M-Pesa
Daraja sandbox STK Push using FastAPI, Python, SQLite, Jinja2 and Tailwind CSS.

## Features

- OAuth authentication
- STK Push initiation
- Kenyan phone number normalization
- SQLite payment history
- Callback processing
- Authenticated payment status queries
- Duplicate submission protection
- Separate local dashboard and public callback application
- Environment-based credential management

## Installation

Requires Python 3.10 or newer.

    python -m venv .venv

Windows:

    .venv\Scripts\python.exe -m pip install -r requirements.txt
    copy .env.example .env

Linux/macOS:

    .venv/bin/python -m pip install -r requirements.txt
    cp .env.example .env

Obtain sandbox credentials from https://developer.safaricom.co.ke/.

Configure the private .env file:

    DARAJA_CONSUMER_KEY=
    DARAJA_CONSUMER_SECRET=
    DARAJA_SHORTCODE=174379
    DARAJA_PASSKEY=
    DARAJA_CALLBACK_BASE_URL=

Initialize SQLite:

    python -c "from app import initialize; initialize()"

## Running locally

Activate the virtual environment or use its Python executable.

Terminal 1: callback-only application.

    python -m uvicorn app:callback_app --host 127.0.0.1 --port 8372 --no-access-log

Terminal 2: expose only the callback application.

    ngrok http http://127.0.0.1:8372

Set DARAJA_CALLBACK_BASE_URL in .env to the HTTPS ngrok origin,
without a trailing slash or path.

Terminal 3: dashboard.

    python -m uvicorn app:app --host 127.0.0.1 --port 8371

Open http://127.0.0.1:8371.

Submit a KES 1 sandbox STK Push, refresh the payment history and
use Check status to query the provider.

Restart the dashboard after changing environment configuration.

## Tests

    python -m pytest -q

Tests use temporary SQLite databases and mocked payment provider calls.

## Payment verification

A successful callback is not sufficient to confirm payment.
Confirmation requires a successful authenticated status query
with matching provider identifiers.

Unknown initiation outcomes are not automatically retried.
Callbacks arriving before provider identifiers have been persisted
are rejected. A production system needs durable reconciliation.

## Moving to production

This repository is deliberately sandbox-only.

Before production deployment:

- Obtain approved production credentials and shortcode.
- Review the production transaction type and password construction.
- Use the official production API endpoints.
- Deploy a stable HTTPS callback endpoint.
- Add authentication, authorization and rate limiting.
- Implement durable reconciliation and monitoring.
- Use a production database and backups.
- Review callback authenticity and provider contracts.
- Never disable TLS certificate verification.
- Replace the development Tailwind CDN with compiled assets.

Do not expose the local dashboard through ngrok.
Never commit .env, payment databases or real credentials.

## License

MIT - WambuLabs

## Payment status and troubleshooting

- **Pending:** Daraja accepted the STK Push.
- **Rejected:** An explicit submission rejection was received,
  or authentication failed before submission.
- **Failed:** A matching authenticated query returned a recognized
  unsuccessful result code.
- **Confirmed:** A matching authenticated query returned result code 0.
- **Unknown:** Submission outcome could not be established.

Provider diagnostics use controlled messages rather than raw responses.
Unknown submissions must not be automatically retried.
Unrecognized query result codes retain the previous payment status.

Existing SQLite databases are upgraded by calling `initialize()`.
Back up the database before upgrading and stop both application servers.
