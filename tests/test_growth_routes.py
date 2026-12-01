import hashlib
import hmac
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/docwallet-growth-test.db")
os.environ.setdefault("UPLOAD_DIR", "/tmp/docwallet-growth-uploads")
os.environ.setdefault("JWT_SECRET", "growth-ci-secret")
os.environ.setdefault("WHATSAPP_VERIFY_TOKEN", "ci-whatsapp-verify")
os.environ.setdefault("WHATSAPP_APP_SECRET", "ci-whatsapp-secret")
os.environ.setdefault("WHATSAPP_ACCESS_TOKEN", "ci-whatsapp-access")
os.environ.setdefault("WHATSAPP_BUSINESS_DISPLAY_NUMBER", "+5511999990000")
os.environ.setdefault("WHATSAPP_GRAPH_VERSION", "v26.0")
os.environ.setdefault("GUPSHUP_WEBHOOK_TOKEN", "ci-gupshup-webhook")
os.environ.setdefault("GUPSHUP_APP_NAME", "DocWallet")
os.environ.setdefault("GUPSHUP_BUSINESS_DISPLAY_NUMBER", "+5511999991111")

from app import app, db  # noqa: E402


client = app.test_client()

email = "growth-ci@example.com"
password = "growth-ci-password"

response = client.post("/api/auth/register", json={
    "name": "Growth CI",
    "email": email,
    "password": password,
})
if response.status_code == 409:
    response = client.post("/api/auth/login", json={"email": email, "password": password})

assert response.status_code in (200, 201), response.get_data(as_text=True)
token = response.get_json()["token"]
headers = {"Authorization": "Bearer " + token}

routes = {rule.rule for rule in app.url_map.iter_rules()}
for route in {
    "/api/onboarding/options",
    "/api/profile",
    "/api/plans",
    "/api/subscription",
    "/api/inbox/whatsapp/status",
    "/api/inbox/whatsapp/link-code",
    "/api/inbox/whatsapp/events",
    "/api/inbox/whatsapp/webhook",
    "/api/inbox/whatsapp/gupshup/webhook",
}:
    assert route in routes, f"missing route: {route}"

options = client.get("/api/onboarding/options").get_json()
assert options["success"] is True
assert any(item["id"] == "real_estate" for item in options["segments"])

profile = client.patch("/api/profile", headers=headers, json={
    "profession": "real_estate",
    "organizationName": "Imobiliária CI",
    "usageMode": "team",
}).get_json()
assert profile["success"] is True
assert profile["profile"]["profession"] == "real_estate"
assert profile["profile"]["experience"]["contextLabel"] == "Imóvel / negociação"

plans = client.get("/api/plans").get_json()
plan_map = {item["id"]: item for item in plans["plans"]}
assert plan_map["pro"]["amountCents"] == 4990
assert plan_map["team"]["amountCents"] == 9990

products = client.get("/api/payments/products").get_json()["products"]
assert products["pro_monthly"]["amount_cents"] == 4990
assert products["team_monthly"]["amount_cents"] == 9990

verify = client.get(
    "/api/inbox/whatsapp/webhook"
    "?hub.mode=subscribe&hub.verify_token=ci-whatsapp-verify&hub.challenge=123456"
)
assert verify.status_code == 200
assert verify.get_data(as_text=True) == "123456"

link = client.post("/api/inbox/whatsapp/link-code", headers=headers).get_json()
assert link["success"] is True
assert link["code"]
assert link["message"].startswith("VINCULAR ")

payload = {
    "object": "whatsapp_business_account",
    "entry": [{
        "id": "waba-ci",
        "changes": [{
            "field": "messages",
            "value": {
                "messaging_product": "whatsapp",
                "messages": [{
                    "from": "5511987654321",
                    "id": "wamid.CI-LINK-1",
                    "timestamp": "0",
                    "type": "text",
                    "text": {"body": "VINCULAR " + link["code"]},
                }],
            },
        }],
    }],
}
raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
signature = hmac.new(b"ci-whatsapp-secret", raw, hashlib.sha256).hexdigest()

linked = client.post(
    "/api/inbox/whatsapp/webhook",
    data=raw,
    headers={
        "Content-Type": "application/json",
        "X-Hub-Signature-256": "sha256=" + signature,
    },
)
assert linked.status_code == 200, linked.get_data(as_text=True)

status = client.get("/api/inbox/whatsapp/status", headers=headers).get_json()
assert status["whatsapp"]["phoneLinked"] is True
assert status["whatsapp"]["phoneMasked"].endswith("4321")
assert status["whatsapp"]["configured"] is True
assert status["whatsapp"]["provider"] == "gupshup"
assert status["whatsapp"]["businessDisplayNumber"] == "+5511999991111"

gupshup_link = client.post("/api/inbox/whatsapp/link-code", headers=headers).get_json()
assert gupshup_link["success"] is True

gupshup_payload = {
    "app": "DocWallet",
    "timestamp": 1796160000000,
    "version": 2,
    "type": "message",
    "payload": {
        "id": "gupshup.CI-LINK-1",
        "source": "5511987654999",
        "type": "text",
        "payload": {"text": "VINCULAR " + gupshup_link["code"]},
        "sender": {
            "phone": "5511987654999",
            "name": "Growth CI",
            "country_code": "55",
            "dial_code": "11987654999",
        },
    },
}
gupshup_forbidden = client.post(
    "/api/inbox/whatsapp/gupshup/webhook",
    json=gupshup_payload,
)
assert gupshup_forbidden.status_code == 403

gupshup_linked = client.post(
    "/api/inbox/whatsapp/gupshup/webhook?token=ci-gupshup-webhook",
    json=gupshup_payload,
)
assert gupshup_linked.status_code == 200, gupshup_linked.get_data(as_text=True)

status = client.get("/api/inbox/whatsapp/status", headers=headers).get_json()
assert status["whatsapp"]["phoneMasked"].endswith("4999")

events = client.get("/api/inbox/whatsapp/events", headers=headers).get_json()
assert events["events"]
assert events["events"][0]["status"] == "linked"

with app.app_context():
    table_names = {
        row[0]
        for row in db.session.execute(
            db.text("SELECT name FROM sqlite_master WHERE type='table'")
        ).all()
    }

for table in {
    "dw_user_profiles",
    "dw_whatsapp_link_codes",
    "dw_inbound_events",
    "dw_subscriptions",
}:
    assert table in table_names, f"missing table: {table}"

print("DocWallet growth + WhatsApp smoke: OK")
