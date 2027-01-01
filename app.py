import base64
import hashlib
import os
import re
import secrets
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

SANDBOX = "https://sandbox.safaricom.co.ke"
DATABASE = ROOT / "payments.sqlite3"

app = FastAPI(title="WambuLabs Daraja FastAPI")
callback_app = FastAPI(
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
templates = Jinja2Templates(directory=str(ROOT / "templates"))

CSRF_TOKEN = secrets.token_urlsafe(32)


def connect():
    db = sqlite3.connect(DATABASE, timeout=15)
    db.row_factory = sqlite3.Row
    return db


def initialize():
    with closing(connect()) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                id TEXT PRIMARY KEY,
                request_id TEXT UNIQUE NOT NULL,
                phone TEXT NOT NULL,
                amount INTEGER NOT NULL,
                reference TEXT NOT NULL,
                status TEXT NOT NULL,
                callback_hash TEXT UNIQUE NOT NULL,
                merchant_id TEXT UNIQUE,
                checkout_id TEXT UNIQUE,
                callback_code INTEGER,
                receipt TEXT,
                query_code INTEGER,
                created_at TEXT NOT NULL
            )
        """)


        columns = {
            row["name"]
            for row in db.execute("PRAGMA table_info(payments)")
        }

        for column in (
            "provider_message",
            "callback_message",
            "query_message",
        ):
            if column not in columns:
                db.execute(
                    f"ALTER TABLE payments ADD COLUMN {column} TEXT"
                )

        # Repair historical transactions with a known failure result.
        db.execute("""
            UPDATE payments
            SET status = 'failed',
                query_message = 'Insufficient balance (result code 1)'
            WHERE status IN ('pending', 'unknown')
              AND query_code = 1
        """)


def normalize_phone(value):
    value = value.strip().removeprefix("+")
    if re.fullmatch(r"0[17]\d{8}", value):
        value = "254" + value[1:]
    if not re.fullmatch(r"254[17]\d{8}", value):
        raise ValueError("Enter a valid Kenyan mobile number.")
    return value


def validate_amount(value):
    if not re.fullmatch(r"[1-9]\d{0,3}", str(value)):
        raise ValueError("Enter a whole-number amount.")
    amount = int(value)
    if not 1 <= amount <= 1000:
        raise ValueError("Amount must be between KES 1 and 1000.")
    return amount


def provider_id(value):
    return isinstance(value, str) and bool(
        re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)
    )


def setting(name):
    return os.getenv(name, "").strip()


def configured():
    return (
        all(setting(key) for key in (
            "DARAJA_CONSUMER_KEY",
            "DARAJA_CONSUMER_SECRET",
            "DARAJA_PASSKEY",
        ))
        and bool(re.fullmatch(
            r"\d{5,7}", setting("DARAJA_SHORTCODE")
        ))
        and bool(re.fullmatch(
            r"https://[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
            setting("DARAJA_CALLBACK_BASE_URL"),
        ))
    )


def oauth():
    with httpx.Client(timeout=30, follow_redirects=False) as client:
        response = client.get(
            SANDBOX + "/oauth/v1/generate",
            params={"grant_type": "client_credentials"},
            auth=(
                setting("DARAJA_CONSUMER_KEY"),
                setting("DARAJA_CONSUMER_SECRET"),
            ),
        )
        response.raise_for_status()
        token = response.json()["access_token"]
        if not isinstance(token, str) or not token:
            raise ValueError("Invalid OAuth response.")
        return token


def password_fields():
    timestamp = datetime.now(
        ZoneInfo("Africa/Nairobi")
    ).strftime("%Y%m%d%H%M%S")

    shortcode = setting("DARAJA_SHORTCODE")
    password = base64.b64encode(
        (
            shortcode
            + setting("DARAJA_PASSKEY")
            + timestamp
        ).encode()
    ).decode()

    return {
        "BusinessShortCode": shortcode,
        "Password": password,
        "Timestamp": timestamp,
    }


FAILURE_MESSAGES = {
    "1": "Insufficient balance",
    "1032": "Payment cancelled by user",
    "1037": "Payment request timed out",
    "2001": "Invalid M-Pesa PIN",
}

def result_message(code):
    code = str(code)

    if code == "0":
        return "Payment successful"

    if code in FAILURE_MESSAGES:
        return FAILURE_MESSAGES[code]

    if re.fullmatch(r"[0-9]{1,9}", code):
        return f"Provider result code {code}; check status"

    return "Unrecognized provider result"


def safe_provider_message(result, status=None):
    if not isinstance(result, dict):
        result = {}

    parts = []

    if status is not None:
        parts.append(f"HTTP {status}")

    for key in ("errorCode", "ResponseCode", "ResultCode"):
        value = str(result.get(key, ""))

        if re.fullmatch(r"[0-9]{1,12}", value):
            parts.append(f"{key}: {value}")

    description = " ".join(
        str(result.get(key, ""))
        for key in (
            "errorMessage",
            "ResponseDescription",
            "ResultDesc",
        )
    ).lower()

    # Never persist arbitrary upstream text or credentials.
    known_messages = (
        ("transaction is being processed", "Transaction is being processed"),
        ("another transaction", "Another transaction is in progress"),
        ("insufficient", "Insufficient balance"),
        ("invalid access token", "Invalid access token"),
        ("invalid shortcode", "Invalid shortcode"),
        ("invalid password", "Invalid provider password"),
        ("invalid phone", "Invalid phone number"),
        ("invalid timestamp", "Invalid timestamp"),
        ("rate limit", "Provider rate limit reached"),
        ("too many requests", "Too many requests"),
        ("cancelled", "Payment cancelled"),
        ("canceled", "Payment cancelled"),
        ("timeout", "Provider timeout"),
        ("internal server error", "Provider internal server error"),
    )

    for pattern, message in known_messages:
        if pattern in description:
            parts.append(message)
            break

    return " | ".join(parts) or "Unrecognized provider response"


class ProviderError(Exception):
    def __init__(self, message, rejected=False):
        super().__init__(message)
        self.rejected = rejected


def provider_post(path, payload):
    try:
        token = oauth()
    except (httpx.HTTPError, ValueError, KeyError):
        raise ProviderError(
            "OAuth failed before payment submission",
            rejected=True,
        ) from None

    with httpx.Client(timeout=30, follow_redirects=False) as client:
        response = client.post(
            SANDBOX + path,
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
        )
        try:
            result = response.json()
        except ValueError:
            result = {}

        if not response.is_success:
            raise ProviderError(
                safe_provider_message(result, response.status_code),
                rejected=response.status_code in (
                    400, 401, 403, 404, 422, 429
                ),
            )

        if not isinstance(result, dict) or not result:
            raise ProviderError("Invalid or empty provider response")

        return result


def protect_form(request, csrf):
    if not secrets.compare_digest(csrf, CSRF_TOKEN):
        raise HTTPException(403, "Invalid form token.")

    origin = request.headers.get("origin")

    if origin and origin not in {
        "http://127.0.0.1:8371",
        "http://localhost:8371",
    }:
        raise HTTPException(403, "Invalid origin.")


def redirect_home():
    return RedirectResponse("/", status_code=303)


@app.get("/")
def dashboard(request: Request):
    with closing(connect()) as db:
        rows = db.execute(
            "SELECT * FROM payments ORDER BY created_at DESC LIMIT 50"
        ).fetchall()

    payments = []

    for row in rows:
        payments.append({
            "id": row["id"],
            "phone": row["phone"][:5] + "****" + row["phone"][-3:],
            "amount": row["amount"],
            "reference": row["reference"],
            "status": row["status"],
            "receipt": row["receipt"],
            "callback_code": row["callback_code"],
            "query_code": row["query_code"],
            "provider_message": row["provider_message"],
            "callback_message": row["callback_message"],
            "query_message": row["query_message"],
            "can_query": bool(row["checkout_id"]),
        })

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "payments": payments,
            "configured": configured(),
            "csrf": CSRF_TOKEN,
            "request_id": str(uuid.uuid4()),
        },
    )


@app.post("/payments")
def initiate(
    request: Request,
    csrf: str = Form(...),
    request_id: str = Form(...),
    phone: str = Form(...),
    amount: str = Form(...),
    reference: str = Form(...),
):
    protect_form(request, csrf)

    try:
        request_id = str(uuid.UUID(request_id))
        phone = normalize_phone(phone)
        amount = validate_amount(amount)

        if not re.fullmatch(r"[A-Za-z0-9]{1,12}", reference):
            raise ValueError("Invalid account reference.")
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    if not configured():
        raise HTTPException(503, "Sandbox is not configured.")

    payment_id = str(uuid.uuid4())
    callback_token = secrets.token_hex(32)
    callback_hash = hashlib.sha256(
        callback_token.encode()
    ).hexdigest()

    with closing(connect()) as db, db:
        cursor = db.execute("""
            INSERT INTO payments (
                id, request_id, phone, amount, reference,
                status, callback_hash, created_at
            ) VALUES (?, ?, ?, ?, ?, 'submitting', ?, ?)
            ON CONFLICT(request_id) DO NOTHING
        """, (
            payment_id, request_id, phone, amount,
            reference, callback_hash,
            datetime.now(ZoneInfo("Africa/Nairobi")).isoformat(),
        ))

        if cursor.rowcount == 0:
            existing = db.execute(
                "SELECT * FROM payments WHERE request_id = ?",
                (request_id,),
            ).fetchone()

            if (
                existing["phone"] != phone
                or existing["amount"] != amount
                or existing["reference"] != reference
            ):
                raise HTTPException(409, "Conflicting payment request.")

            return redirect_home()

    try:
        result = provider_post(
            "/mpesa/stkpush/v1/processrequest",
            {
                **password_fields(),
                "TransactionType": "CustomerPayBillOnline",
                "Amount": amount,
                "PartyA": phone,
                "PartyB": setting("DARAJA_SHORTCODE"),
                "PhoneNumber": phone,
                "CallBackURL": (
                    setting("DARAJA_CALLBACK_BASE_URL")
                    + "/api/daraja/callback/"
                    + callback_token
                ),
                "AccountReference": reference,
                "TransactionDesc": "Sandbox payment",
            },
        )

        merchant = result.get("MerchantRequestID")
        checkout = result.get("CheckoutRequestID")

        response_code = str(result.get("ResponseCode", ""))

        if response_code != "0":
            raise ProviderError(
                safe_provider_message(result),
                rejected=(
                    bool(re.fullmatch(r"[0-9]{1,12}", response_code))
                    and not merchant
                    and not checkout
                ),
            )

        if not provider_id(merchant) or not provider_id(checkout):
            raise ProviderError(
                "Provider accepted request but returned invalid identifiers"
            )

        with closing(connect()) as db, db:
            db.execute("""
                UPDATE payments
                SET status = 'pending',
                    merchant_id = ?, checkout_id = ?
                WHERE id = ? AND status = 'submitting'
            """, (merchant, checkout, payment_id))

    except (
        ProviderError,
        httpx.HTTPError,
        ValueError,
        KeyError,
        sqlite3.IntegrityError,
    ) as exc:
        rejected = isinstance(exc, ProviderError) and exc.rejected

        if isinstance(exc, ProviderError):
            message = str(exc)
        elif isinstance(exc, httpx.TimeoutException):
            message = "Provider request timed out; outcome unknown"
        elif isinstance(exc, httpx.HTTPError):
            message = "Provider communication failed; outcome unknown"
        elif isinstance(exc, sqlite3.IntegrityError):
            message = "Provider identifier conflict; outcome unknown"
        else:
            message = "Invalid provider response; outcome unknown"

        with closing(connect()) as db, db:
            db.execute("""
                UPDATE payments
                SET status = ?, provider_message = ?
                WHERE id = ? AND status = 'submitting'
            """, (
                "rejected" if rejected else "unknown",
                message,
                payment_id,
            ))

    return redirect_home()


@app.post("/payments/{payment_id}/query")
def query(payment_id: str, request: Request, csrf: str = Form(...)):
    protect_form(request, csrf)

    with closing(connect()) as db:
        payment = db.execute(
            "SELECT * FROM payments WHERE id = ?",
            (payment_id,),
        ).fetchone()

    if payment is None:
        raise HTTPException(404)

    if payment["status"] == "confirmed":
        return redirect_home()

    if not payment["checkout_id"]:
        raise HTTPException(409, "No verified checkout identifier.")

    try:
        result = provider_post(
            "/mpesa/stkpushquery/v1/query",
            {
                **password_fields(),
                "CheckoutRequestID": payment["checkout_id"],
            },
        )

        if (
            str(result.get("ResponseCode")) != "0"
            or result.get("CheckoutRequestID") != payment["checkout_id"]
            or result.get("MerchantRequestID") != payment["merchant_id"]
        ):
            raise ValueError("Unverified query response.")

        code = str(result.get("ResultCode", ""))

        if not re.fullmatch(r"\d{1,9}", code):
            raise ValueError("Invalid result code.")

        with closing(connect()) as db, db:
            db.execute("""
                UPDATE payments
                SET query_code = ?, status = ?,
                    query_message = ?
                WHERE id = ?
                  AND status IN ('pending', 'unknown', 'failed')
            """, (
                int(code),
                (
                    "confirmed" if code == "0"
                    else "failed" if code in FAILURE_MESSAGES
                    else payment["status"]
                ),
                result_message(code),
                payment_id,
            ))

    except (ProviderError, httpx.HTTPError, ValueError, KeyError) as exc:
        message = (
            str(exc) if isinstance(exc, ProviderError)
            else "Unable to verify payment status; try checking later"
        )

        with closing(connect()) as db, db:
            db.execute("""
                UPDATE payments SET query_message = ?
                WHERE id = ? AND status != 'confirmed'
            """, (message, payment_id))

    return redirect_home()


@callback_app.post("/api/daraja/callback/{token}")
async def callback(token: str, request: Request):
    if not re.fullmatch(r"[a-f0-9]{64}", token):
        raise HTTPException(404)

    digest = hashlib.sha256(token.encode()).hexdigest()

    with closing(connect()) as db:
        payment = db.execute(
            "SELECT * FROM payments WHERE callback_hash = ?",
            (digest,),
        ).fetchone()

    if payment is None:
        raise HTTPException(404)

    if not payment["checkout_id"]:
        raise HTTPException(409, "Payment not yet registered.")

    try:
        payload = await request.json()
        data = payload["Body"]["stkCallback"]

        if (
            data["MerchantRequestID"] != payment["merchant_id"]
            or data["CheckoutRequestID"] != payment["checkout_id"]
        ):
            raise ValueError("Identifier mismatch.")

        code = str(data["ResultCode"])

        if not re.fullmatch(r"\d{1,9}", code):
            raise ValueError("Invalid result code.")

        receipt = None

        if code == "0":
            items = data["CallbackMetadata"]["Item"]
            metadata = {}

            for item in items:
                name = item["Name"]
                if name in metadata:
                    raise ValueError("Duplicate metadata.")
                metadata[name] = item.get("Value")

            if (
                float(metadata["Amount"]) != payment["amount"]
                or str(metadata["PhoneNumber"]) != payment["phone"]
            ):
                raise ValueError("Payment details mismatch.")

            receipt = metadata["MpesaReceiptNumber"]

            if not isinstance(receipt, str) or not re.fullmatch(
                r"[A-Z0-9]{5,30}", receipt
            ):
                raise ValueError("Invalid receipt.")

    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        raise HTTPException(422, "Invalid callback.")

    with closing(connect()) as db, db:
        db.execute("""
            UPDATE payments
            SET callback_code = ?, receipt = ?,
                callback_message = ?
            WHERE id = ? AND callback_code IS NULL
        """, (
            int(code),
            receipt,
            result_message(code),
            payment["id"],
        ))

    return {"ResultCode": 0, "ResultDesc": "Accepted"}