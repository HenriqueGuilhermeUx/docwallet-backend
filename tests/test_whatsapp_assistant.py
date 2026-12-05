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
        assert "Não achei" in str(sent[-1])
        assert assistant_handler(user_id, "+" + phone, "BUSCAR %%%", provider="gupshup") is True
        assert "Não achei" in str(sent[-1])
        assert assistant_handler(user_id, "+" + phone, "CONTRATO", provider="gupshup") is True
        assert assistant_handler(user_id, "+" + phone, "BUSCAR contrato Alpha", provider="gupshup") is True
        assert "Termine o contrato" in str(sent[-1])
        assert assistant_handler(user_id, "+" + phone, "CANCELAR", provider="gupshup") is True
        count = len(sent)
        assert assistant_handler(None, "+" + phone, "BUSCAR contrato Alpha", provider="gupshup") is False
        assert len(sent) == count

# ---------------------------------------------------------------- UX nova
with app.app_context():
    sent.clear()
    with patch.dict(os.environ, {"GUPSHUP_API_KEY": "synthetic-not-a-real-key", "DOCWALLET_API_PUBLIC_URL": "https://api.example.test"}), \
            patch("urllib.request.urlopen", side_effect=mock_urlopen):
        # Boas-vindas personalizadas ao ligar o número.
        assert assistant_handler(user_id, "+" + phone, "__WELCOME__", provider="gupshup") is True
        assert "Seu WhatsApp está ligado" in str(sent[-1])

        # Menu com nome e situação.
        assert assistant_handler(user_id, "+" + phone, "oi", provider="gupshup") is True
        assert sent[-1]["type"] == "list" and "Oi," in sent[-1]["body"]

        # Busca explícita com um resultado manda o próprio arquivo, com link temporário.
        assert assistant_handler(user_id, "+" + phone, "BUSCAR contrato Alpha", provider="gupshup") is True
        assert sent[-1]["type"] == "file", sent[-1]
        assert "dt=" in sent[-1]["url"] and "/api/documents/" in sent[-1]["url"]
        assert "synthetic-test-only" not in str(sent[-1])

        # Texto livre vira busca (lista para escolher, sem mandar sozinho).
        assert assistant_handler(user_id, "+" + phone, "contrato alpha", provider="gupshup") is True
        assert sent[-1]["type"] == "list" and "DOC_SEND:" in str(sent[-1])
        doc_id = str(sent[-1]).split("DOC_SEND:")[1].split("'")[0]
        assert assistant_handler(user_id, "+" + phone, "DOC_SEND:" + doc_id, provider="gupshup") is True
        assert sent[-1]["type"] == "file"
        # Documento de outra pessoa nunca é enviado.
        other_doc = db.session.execute(db.text("SELECT id FROM documents WHERE user_id = :u"), {"u": other_id}).scalar_one()
        assert assistant_handler(user_id, "+" + phone, "DOC_SEND:" + other_doc, provider="gupshup") is True
        assert sent[-1]["type"] == "text" and "Não consegui" in sent[-1]["text"]

        # Sem resultado e sem comando: ajuda em vez de silêncio.
        assert assistant_handler(user_id, "+" + phone, "xyzzy qwerty", provider="gupshup") is True
        assert "Não entendi" in str(sent[-1])

        # Número desconhecido: não responde a qualquer texto.
        count = len(sent)
        assert assistant_handler(None, "+5511900000000", "qualquer coisa", provider="gupshup") is False
        assert len(sent) == count

        # Comprovantes de quem é de empresa: uma pergunta só para várias fotos.
        ws = client.post("/api/workspaces", headers=headers, json={"name": "Empresa CI"}).get_json()["workspace"]["id"]
        media = app.extensions["docwallet_whatsapp_assistant_media"]
        receipts = []
        for i in range(3):
            d = Document(user_id=user_id, name=f"foto-{i}.jpg", original_filename=f"foto-{i}.jpg", stored_filename=f"r{i}.jpg",
                         file_path="/tmp/synthetic-receipt", file_type="image/jpeg", file_hash="b" * 64,
                         doc_type="other", category="other", file_size=0)
            db.session.add(d)
            db.session.commit()
            receipts.append(d)
        before = len(sent)
        for d in receipts:
            media(d, user_id, "+" + phone, provider="gupshup")
        assert len(sent) == before + 1, sent[before:]
        assert "É despesa da Empresa CI" in str(sent[-1])
        assert assistant_handler(user_id, "+" + phone, "CLASSIFY_WS:0", provider="gupshup") is True
        assert "Enviado para a Empresa CI" in str(sent[-1])
        n = db.session.execute(db.text("SELECT COUNT(*) FROM dw_expense_submissions WHERE workspace_id = :w"), {"w": ws}).scalar()
        assert n == 3, n

        # Contrato até a assinatura sem sair do WhatsApp (envio simulado).
        invites = []
        app.extensions["docwallet_signature_invite"] = lambda u, r, p, ch, reminder=False: invites.append((r, p, ch)) or {"success": True, "mode": "template"}
        contract_id = db.session.execute(db.text("SELECT id FROM contracts WHERE user_id = :u LIMIT 1"), {"u": user_id}).scalar_one()
        assert assistant_handler(user_id, "+" + phone, "CONTRACT_SIGN:" + contract_id, provider="gupshup") is True
        assert "Quem vai assinar" in str(sent[-1])
        assert assistant_handler(user_id, "+" + phone, "João Silva 11 98888-7777\nMaria Souza maria@example.com", provider="gupshup") is True
        assert "João Silva" in str(sent[-1]) and "Maria Souza" in str(sent[-1])
        nonce = json.loads(db.session.execute(db.text("SELECT data_json FROM dw_whatsapp_assistant_flows WHERE user_id = :u AND flow_type = 'sign'"), {"u": user_id}).scalar_one())["nonce"]
        assert assistant_handler(user_id, "+" + phone, "SIGN_SEND:" + nonce, provider="gupshup") is True
        assert "Enviado para assinatura" in str(sent[-1])
        assert len(invites) == 2 and {i[2] for i in invites} == {"whatsapp", "email"}
        parties = db.session.execute(db.text("SELECT name, phone, email FROM signature_parties")).mappings().all()
        assert any(p["phone"] == "5511988887777" for p in parties), parties

        # Pendências com nomes e lembrete.
        assert assistant_handler(user_id, "+" + phone, "PENDENCIAS", provider="gupshup") is True
        assert "falta" in str(sent[-1]) and "João" in str(sent[-1]) and "Maria" in str(sent[-1])
        invites.clear()
        assert assistant_handler(user_id, "+" + phone, "SIGN_REMIND_ALL", provider="gupshup") is True
        assert len(invites) == 2 and "Lembrete enviado para 2" in str(sent[-1])

print("DocWallet WhatsApp assistant smoke: OK")
