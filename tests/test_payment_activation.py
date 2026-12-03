"""Simulated Pix checkout regression. No calls to Woovi or real charges."""
import datetime as dt
import io
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
tmp = tempfile.TemporaryDirectory(prefix="dw-payment-ci-")
os.environ["DATABASE_URL"] = "sqlite:///" + str(Path(tmp.name) / "checkout.db")
os.environ["UPLOAD_DIR"] = str(Path(tmp.name) / "uploads")
os.environ["JWT_SECRET"] = "checkout-test-only-secret"
os.environ["WOOVI_APP_ID"] = "fake-ci-token"
os.environ["WOOVI_CHARGE_URL"] = "https://woovi.invalid/api/v1/charge"

from app import app, db

client = app.test_client()
charges = {}
requests = []

def fake_provider(req, timeout=25):
    requests.append(req.get_method())
    assert req.full_url.startswith("https://woovi.invalid/")
    if req.get_method() == "POST":
        body = json.loads(req.data)
        ref = body["correlationID"]
        charges[ref] = {"correlationID": ref, "value": body["value"], "status": "ACTIVE", "brCode": "FAKE-PIX-NOT-PAYABLE"}
        result = charges[ref]
    else:
        ref = req.full_url.rsplit("/", 1)[1]
        result = charges[ref]
    return io.BytesIO(json.dumps({"charge": result}).encode())

def register(email):
    response = client.post("/api/auth/register", json={"name": "Checkout CI", "email": email, "password": "ci-checkout-password"})
    assert response.status_code in (200, 201), response.get_data(as_text=True)
    return {"Authorization": "Bearer " + response.get_json()["token"]}

headers = register("checkout-ci@example.com")
other = register("checkout-other-ci@example.com")

def subscription():
    response = client.get("/api/subscription", headers=headers)
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()["subscription"]

def create(plan, cents):
    response = client.post("/api/payments/woovi", headers=headers, json={"product_type": plan})
    assert response.status_code == 201, response.get_data(as_text=True)
    payment = response.get_json()["payment"]
    assert payment["amount_cents"] == cents and payment["status"] == "pending"
    return payment

def get(payment, auth=headers):
    return client.get("/api/payments/" + payment["id"], headers=auth)

def webhook(payment):
    return client.post("/api/payments/woovi/webhook", json={"charge": {
        "correlationID": payment["provider_ref"], "status": "COMPLETED", "value": payment["amount_cents"]
    }})

with patch("urllib.request.urlopen", side_effect=fake_provider):
    p1 = create("pro", 4990)
    ref1 = p1["provider_ref"]
    assert get(p1, other).status_code == 404
    assert webhook(p1).get_json()["providerVerified"] is True
    assert subscription()["plan"] == "free"  # forged paid payload is not sufficient
    charges[ref1]["status"] = "COMPLETED"
    charges[ref1]["value"] = 1
    assert get(p1).status_code == 400
    assert subscription()["plan"] == "free"
    charges[ref1]["value"] = 4990
    charges[ref1]["correlationID"] = "wrong-charge"
    assert get(p1).status_code == 400
    charges[ref1]["correlationID"] = ref1
    assert get(p1).status_code == 200
    first = subscription()
    assert first["plan"] == "pro" and first["status"] == "active"
    assert webhook(p1).get_json()["providerVerified"] is True
    assert subscription()["currentPeriodEnd"] == first["currentPeriodEnd"]

    p2 = create("team", 9990)
    charges[p2["provider_ref"]]["status"] = "COMPLETED"
    assert webhook(p2).get_json()["providerVerified"] is True
    second = subscription()
    assert second["plan"] == "team"
    def date(value):
        return dt.datetime.fromisoformat(value.rstrip("Z"))
    assert date(second["currentPeriodEnd"]) - date(first["currentPeriodEnd"]) == dt.timedelta(days=30)

    assert get(p1).status_code == 200
    assert webhook(p1).get_json()["providerVerified"] is True
    assert get(p2).status_code == 200
    assert subscription() == second  # old charge cannot downgrade or extend a new plan

with app.app_context():
    count = db.session.execute(db.text("SELECT COUNT(*) FROM dw_plan_payment_activations WHERE origin='verified'")).scalar_one()
    assert count == 2
print("DocWallet simulated Pix checkout and idempotent renewals: OK")
