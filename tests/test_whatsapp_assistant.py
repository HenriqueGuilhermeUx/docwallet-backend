import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB_PATH = "/tmp/docwallet-whatsapp-assistant-test.db"
try:
    Path(DB_PATH).unlink()
except FileNotFoundError:
    pass

os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH
os.environ["UPLOAD_DIR"] = "/tmp/docwallet-whatsapp-assistant-uploads"
os.environ["JWT_SECRET"] = "assistant-ci-secret"
os.environ["GUPSHUP_WEBHOOK_TOKEN"] = "assistant-ci-webhook"
os.environ["GUPSHUP_APP_NAME"] = "DocWallet"
os.environ["GUPSHUP_BUSINESS_DISPLAY_NUMBER"] = "+5511999991111"
os.environ.pop("GUPSHUP_API_KEY", None)

from app import app, db  # noqa: E402

client = app.test_client()

email = "assistant-ci@example.com"
password = "assistant-ci-password"
response = client.post("/api/auth/register", json={
    "name": "Assistant CI",
    "email": email,
    "password": password,
})
assert response.status_code in (200, 201), response.get_data(as_text=True)
token = response.get_json()["token"]
headers = {"Authorization": "Bearer " + token}

routes = {rule.rule for rule in app.url_map.iter_rules()}
assert "/api/inbox/whatsapp/help" in routes

help_response = client.get("/api/inbox/whatsapp/help", headers=headers)
assert help_response.status_code == 200, help_response.get_data(as_text=True)
help_payload = help_response.get_json()
commands = {item["command"] for item in help_payload["commands"]}
for expected in {"MENU", "DESPESA", "DOCUMENTO", "CONTRATO", "ASSINATURAS", "PENDENCIAS", "EQUIPE", "BUSCAR"}:
    assert expected in commands
assert help_payload["links"]["howTo"].endswith("/como-usar")

link = client.post("/api/inbox/whatsapp/link-code", headers=headers).get_json()
assert link["success"] is True
phone = "5511987654123"

linked_payload = {
    "app": "DocWallet",
    "timestamp": 1796161000000,
    "version": 2,
    "type": "message",
    "payload": {
        "id": "assistant-link-1",
        "source": phone,
        "type": "text",
        "payload": {"text": "VINCULAR " + link["code"]},
        "sender": {"phone": phone, "name": "Assistant CI"},
    },
}
linked = client.post(
    "/api/inbox/whatsapp/gupshup/webhook?token=assistant-ci-webhook",
    json=linked_payload,
)
assert linked.status_code == 200

menu_payload = {
    "app": "DocWallet",
    "timestamp": 1796161001000,
    "version": 2,
    "type": "message",
    "payload": {
        "id": "assistant-menu-1",
        "source": phone,
        "type": "text",
        "payload": {"text": "MENU"},
        "sender": {"phone": phone, "name": "Assistant CI"},
    },
}
menu = client.post(
    "/api/inbox/whatsapp/gupshup/webhook?token=assistant-ci-webhook",
    json=menu_payload,
)
assert menu.status_code == 200

list_payload = {
    "app": "DocWallet",
    "timestamp": 1796161002000,
    "version": 2,
    "type": "message",
    "payload": {
        "id": "assistant-list-1",
        "source": phone,
        "type": "list_reply",
        "payload": {
            "title": "Criar contrato",
            "postbackText": "MENU_CONTRATO",
            "id": "menu-contract",
        },
        "sender": {"phone": phone, "name": "Assistant CI"},
    },
}
list_reply = client.post(
    "/api/inbox/whatsapp/gupshup/webhook?token=assistant-ci-webhook",
    json=list_payload,
)
assert list_reply.status_code == 200

button_payload = {
    "app": "DocWallet",
    "timestamp": 1796161003000,
    "version": 2,
    "type": "message",
    "payload": {
        "id": "assistant-button-1",
        "source": phone,
        "type": "button_reply",
        "payload": {
            "title": "Pendências",
            "postbackText": "MENU_PENDENCIAS",
        },
        "sender": {"phone": phone, "name": "Assistant CI"},
    },
}
button_reply = client.post(
    "/api/inbox/whatsapp/gupshup/webhook?token=assistant-ci-webhook",
    json=button_payload,
)
assert button_reply.status_code == 200

with app.app_context():
    rows = db.session.execute(db.text("""
        SELECT external_id, message_type, status, metadata_json
          FROM dw_inbound_events
         WHERE provider = 'gupshup'
           AND external_id IN ('assistant-menu-1', 'assistant-list-1', 'assistant-button-1')
         ORDER BY external_id
    """)).mappings().all()

assert len(rows) == 3
for row in rows:
    assert row["status"] == "assistant_command", row
    assert row["message_type"] in {"text", "list_reply", "button_reply"}
    assert '"command":"assistant"' in (row["metadata_json"] or "")

assistant_handler = app.extensions.get("docwallet_whatsapp_assistant_text")
assert assistant_handler is not None
with app.app_context():
    user_id = db.session.execute(
        db.text("SELECT id FROM users WHERE email = :email"),
        {"email": email},
    ).scalar_one()
    assert assistant_handler(user_id, "+" + phone, "CONTRATO", provider="gupshup") is True

    flow = db.session.execute(db.text("""
        SELECT state, data_json
          FROM dw_whatsapp_assistant_flows
         WHERE user_id = :u
         ORDER BY updated_at DESC
         LIMIT 1
    """), {"u": user_id}).mappings().first()
    assert flow is not None
    assert flow["state"] == "choose_type"

    assert assistant_handler(user_id, "+" + phone, "CONTRACT_TYPE:prestacao_servicos", provider="gupshup") is True
    assert assistant_handler(user_id, "+" + phone, "Empresa Alpha Ltda", provider="gupshup") is True
    assert assistant_handler(user_id, "+" + phone, "Cliente Beta Ltda", provider="gupshup") is True
    assert assistant_handler(
        user_id,
        "+" + phone,
        "Prestação de consultoria mensal por R$ 5.000 durante 12 meses.",
        provider="gupshup",
    ) is True

    # Input alone must not create a contract; only explicit confirmation does.
    assert db.session.execute(db.text("SELECT COUNT(*) FROM contracts WHERE user_id = :u"), {"u": user_id}).scalar() == 0
    review = db.session.execute(db.text("SELECT state FROM dw_whatsapp_assistant_flows WHERE user_id = :u"), {"u": user_id}).scalar_one()
    assert review == "review"
    old_nonce = json.loads(db.session.execute(db.text("SELECT data_json FROM dw_whatsapp_assistant_flows WHERE user_id = :u"), {"u": user_id}).scalar_one())["review_nonce"]
    assert assistant_handler(user_id, "+" + phone, "EDITAR CONDIÇÕES", provider="gupshup") is True
    assert assistant_handler(user_id, "+" + phone, "Prestação de consultoria mensal por R$ 4.500 durante 6 meses.", provider="gupshup") is True
    assert db.session.execute(db.text("SELECT COUNT(*) FROM contracts WHERE user_id = :u"), {"u": user_id}).scalar() == 0
    assert assistant_handler(user_id, "+" + phone, "CONTRACT_CONFIRM:" + old_nonce, provider="gupshup") is True
    assert db.session.execute(db.text("SELECT COUNT(*) FROM contracts WHERE user_id = :u"), {"u": user_id}).scalar() == 0
    new_nonce = json.loads(db.session.execute(db.text("SELECT data_json FROM dw_whatsapp_assistant_flows WHERE user_id = :u"), {"u": user_id}).scalar_one())["review_nonce"]
    assert assistant_handler(user_id, "+" + phone, "CONTRACT_CONFIRM:" + new_nonce, provider="gupshup") is True
    assert assistant_handler(user_id, "+" + phone, "CONTRACT_CONFIRM:" + new_nonce, provider="gupshup") is True
    assert db.session.execute(db.text("SELECT COUNT(*) FROM contracts WHERE user_id = :u"), {"u": user_id}).scalar() == 1

    contract = db.session.execute(db.text("""
        SELECT contract_type, title, party_a, party_b, description
          FROM contracts
         WHERE user_id = :u
         ORDER BY created_at DESC
         LIMIT 1
    """), {"u": user_id}).mappings().first()
    assert contract is not None
    assert contract["contract_type"] == "prestacao_servicos"
    assert contract["party_a"] == "Empresa Alpha Ltda"
    assert contract["party_b"] == "Cliente Beta Ltda"
    assert "consultoria mensal" in contract["description"]
    assert "4.500" in contract["description"]
    assert "6 meses" in contract["description"]

    flow_after = db.session.execute(db.text("""
        SELECT 1
          FROM dw_whatsapp_assistant_flows
         WHERE user_id = :u
         LIMIT 1
    """), {"u": user_id}).first()
    assert flow_after is None

    # Typed template selection and cancellation do not persist a new contract.
    assert assistant_handler(user_id, "+" + phone, "CONTRATO", provider="gupshup") is True
    assert assistant_handler(user_id, "+" + phone, "Compra e venda", provider="gupshup") is True
    assert assistant_handler(user_id, "+" + phone, "Parte A Exemplo", provider="gupshup") is True
    assert assistant_handler(user_id, "+" + phone, "Parte B Exemplo", provider="gupshup") is True
    assert assistant_handler(user_id, "+" + phone, "Venda de equipamento por R$ 500.", provider="gupshup") is True
    assert assistant_handler(user_id, "+" + phone, "CANCELAR", provider="gupshup") is True
    assert assistant_handler(user_id, "+" + phone, "CONFIRMAR MINUTA", provider="gupshup") is True
    assert db.session.execute(db.text("SELECT COUNT(*) FROM contracts WHERE user_id = :u"), {"u": user_id}).scalar() == 1

    assert assistant_handler(user_id, "+" + phone, "ASSINATURAS", provider="gupshup") is True
    assert assistant_handler(user_id, "+" + phone, "BUSCAR", provider="gupshup") is True

# Outbound messages are mocked; no actual provider calls or real users.
from app import Document
from unittest.mock import patch
from urllib.parse import parse_qs
from unittest.mock import MagicMock

other = client.post("/api/auth/register", json={"name": "Other CI", "email": "assistant-other@example.com", "password": password})
assert other.status_code in (200, 201)
with app.app_context():
    other_id = db.session.execute(db.text("SELECT id FROM users WHERE email = :e"), {"e": "assistant-other@example.com"}).scalar_one()
    for owner, name, filename in [(user_id, "Contrato Alpha pessoal", "alpha.pdf"), (other_id, "Contrato Alpha confidencial", "secret.pdf")]:
        db.session.add(Document(user_id=owner, name=name, original_filename=filename,
            stored_filename=filename, file_path="/tmp/synthetic-test-only", file_hash="a" * 64,
            doc_type="contract", category="other", file_size=0))
    db.session.commit()
    sent = []
    def mock_urlopen(req, **kwargs):
        sent.append(json.loads(parse_qs(req.data.decode("utf-8"))["message"][0]))
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{}'
        return response
    with patch.dict(os.environ, {"GUPSHUP_API_KEY": "synthetic-not-a-real-key"}), patch("urllib.request.urlopen", side_effect=mock_urlopen):
        assert assistant_handler(user_id, "+" + phone, "BUSCAR contrato Alpha", provider="gupshup") is True
        assert "Contrato Alpha pessoal" in str(sent[-1])
        assert "confidencial" not in str(sent[-1])
        assert "secret.pdf" not in str(sent[-1])
        assert "synthetic-test-only" not in str(sent[-1])
        assert assistant_handler(user_id, "+" + phone, "Cadê o contrato Alpha?", provider="gupshup") is True
        assert "Contrato Alpha pessoal" in str(sent[-1])
        assert assistant_handler(user_id, "+" + phone, "BUSCAR confidencial", provider="gupshup") is True
        assert "Nenhum documento" in str(sent[-1])
        assert assistant_handler(user_id, "+" + phone, "BUSCAR %%%", provider="gupshup") is True
        assert "Nenhum documento" in str(sent[-1])
        assert assistant_handler(user_id, "+" + phone, "CONTRATO", provider="gupshup") is True
        assert assistant_handler(user_id, "+" + phone, "BUSCAR contrato Alpha", provider="gupshup") is True
        assert "Conclua a minuta" in str(sent[-1])
        assert assistant_handler(user_id, "+" + phone, "CANCELAR", provider="gupshup") is True
        count = len(sent)
        assert assistant_handler(None, "+" + phone, "BUSCAR contrato Alpha", provider="gupshup") is False
        assert len(sent) == count

print("DocWallet WhatsApp assistant smoke: OK")
