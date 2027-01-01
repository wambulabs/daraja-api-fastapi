import pytest
from fastapi.testclient import TestClient

import app as module


@pytest.fixture(autouse=True)
def isolated_database(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "DATABASE", tmp_path / "test.sqlite3")
    module.initialize()


@pytest.mark.parametrize("phone, expected", [
    ("0712345678", "254712345678"),
    ("0112345678", "254112345678"),
    ("+254712345678", "254712345678"),
])
def test_phone(phone, expected):
    assert module.normalize_phone(phone) == expected


@pytest.mark.parametrize("phone", ["123", "9999999999", "254812345678"])
def test_invalid_phone(phone):
    with pytest.raises(ValueError):
        module.normalize_phone(phone)


@pytest.mark.parametrize("amount", ["0", "-1", "1001", "1.5", "1e2"])
def test_invalid_amount(amount):
    with pytest.raises(ValueError):
        module.validate_amount(amount)


def test_amount_boundaries():
    assert module.validate_amount("1") == 1
    assert module.validate_amount("1000") == 1000


def test_dashboard():
    response = TestClient(module.app).get("/")
    assert response.status_code == 200
    assert "M-Pesa STK Push" in response.text


def test_callback_server_isolated():
    client = TestClient(module.callback_app)
    assert client.get("/").status_code == 404
    assert client.get("/docs").status_code == 404
    assert client.post("/payments").status_code == 404


def test_csrf():
    response = TestClient(module.app).post("/payments", data={
        "csrf": "invalid",
        "request_id": "invalid",
        "phone": "0712345678",
        "amount": "1",
        "reference": "TEST",
    })
    assert response.status_code == 403


def test_payment_flow(monkeypatch):
    import uuid
    from urllib.parse import urlparse

    for key, value in {
        "DARAJA_CONSUMER_KEY": "test-key",
        "DARAJA_CONSUMER_SECRET": "test-secret",
        "DARAJA_SHORTCODE": "174379",
        "DARAJA_PASSKEY": "test-passkey",
        "DARAJA_CALLBACK_BASE_URL": "https://example.com",
    }.items():
        monkeypatch.setenv(key, value)

    calls = []

    def fake_provider(path, payload):
        calls.append((path, payload))
        return {
            "ResponseCode": "0",
            "MerchantRequestID": "merchant-123",
            "CheckoutRequestID": "checkout-123",
            "ResultCode": "0",
        }

    monkeypatch.setattr(module, "provider_post", fake_provider)

    client = TestClient(module.app)

    data = {
        "csrf": module.CSRF_TOKEN,
        "request_id": str(uuid.uuid4()),
        "phone": "0712345678",
        "amount": "1",
        "reference": "TEST",
    }

    assert client.post("/payments", data=data).status_code == 200
    assert client.post("/payments", data=data).status_code == 200
    assert len(calls) == 1

    with module.closing(module.connect()) as db:
        payment = db.execute("SELECT * FROM payments").fetchone()

    assert payment["status"] == "pending"

    callback_path = urlparse(calls[0][1]["CallBackURL"]).path

    callback_payload = {
        "Body": {
            "stkCallback": {
                "MerchantRequestID": "merchant-123",
                "CheckoutRequestID": "checkout-123",
                "ResultCode": 0,
                "CallbackMetadata": {
                    "Item": [
                        {"Name": "Amount", "Value": 1},
                        {"Name": "PhoneNumber", "Value": 254712345678},
                        {"Name": "MpesaReceiptNumber", "Value": "TEST12345"},
                    ]
                },
            }
        }
    }

    callback_client = TestClient(module.callback_app)
    assert callback_client.post(
        callback_path, json=callback_payload
    ).status_code == 200

    with module.closing(module.connect()) as db:
        row = db.execute("SELECT * FROM payments").fetchone()
        assert row["status"] == "pending"
        assert row["receipt"] == "TEST12345"

    assert client.post(
        f"/payments/{payment['id']}/query",
        data={"csrf": module.CSRF_TOKEN},
    ).status_code == 200

    with module.closing(module.connect()) as db:
        row = db.execute("SELECT * FROM payments").fetchone()
        assert row["status"] == "confirmed"