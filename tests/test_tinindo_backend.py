"""Frente A 'tinindo': OCR status, planos novos/grandfather, PDF real,
alerta proativo (flag/dedupe/dry-run) e API de serviço (keys/quota/webhook).
Tudo sintético, Lacuna/Gupshup/Resend mockados ou nem chamados.
"""
import base64
import datetime as dt
import io
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB_PATH = tempfile.mktemp(prefix="docwallet-tinindo-", suffix=".db")
os.environ["DATABASE_URL"] = f"sqlite:///{DB_PATH}"
os.environ["UPLOAD_DIR"] = tempfile.mkdtemp(prefix="docwallet-tinindo-uploads-")
os.environ["JWT_SECRET"] = "tinindo-ci-secret-0123456789abcdef0123"
os.environ["PLAN_ENFORCEMENT"] = "on"
os.environ.pop("PLAN_LAUNCH_AT", None)
os.environ.pop("PLAN_LEGACY_GRACE_UNTIL", None)
os.environ["DOCWALLET_SERVICE_API_ENABLED"] = "true"
os.environ["DOCWALLET_SERVICE_WEBHOOK_MASTER_KEY"] = "test-master-key-not-real"
os.environ["DOCWALLET_EXPIRY_ALERTS_ENABLED"] = "false"

from app import app, db  # noqa: E402
import dw_plans  # noqa: E402
import dw_expiry_alerts  # noqa: E402
import dw_service_api  # noqa: E402
from dw_icp_signature import LacunaRestPkiProvider, build_text_pdf  # noqa: E402
from dw_local_ocr import ocr_status  # noqa: E402

client = app.test_client()


def register(email):
    res = client.post("/api/auth/register", json={
        "name": "Teste Tinindo", "email": email, "password": "senha-forte-123"})
    assert res.status_code == 201, res.get_json()
    data = res.get_json()
    return {"Authorization": "Bearer " + data["token"]}, data["user"]["id"]


def age(user_id, days=40):
    with app.app_context():
        db.session.execute(db.text("UPDATE users SET created_at = :d WHERE id = :u"),
                           {"d": dt.datetime.utcnow() - dt.timedelta(days=days), "u": user_id})
        db.session.commit()


def pay(user_id, plan, seats=None, icp_override="keep"):
    now = dt.datetime.utcnow()
    with app.app_context():
        db.session.execute(db.text("DELETE FROM dw_subscriptions WHERE user_id = :u"), {"u": user_id})
        db.session.execute(db.text("""
            INSERT INTO dw_subscriptions (user_id, plan, status, provider, provider_ref,
                current_period_start, current_period_end, seats, icp_limit_override,
                created_at, updated_at)
            VALUES (:u, :p, 'active', 'test', :ref, :s, :e, :seats, :ov, :s, :s)
        """), {"u": user_id, "p": plan, "ref": str(uuid.uuid4()), "s": now,
               "e": now + dt.timedelta(days=30), "seats": seats,
               "ov": None if icp_override == "keep" else icp_override})
        db.session.commit()


def usage(headers):
    res = client.get("/api/plan/usage", headers=headers)
    assert res.status_code == 200, res.get_json()
    return res.get_json()["usage"]


# ---------------------------------------------------------------- OCR
with patch.dict(os.environ, {"DOCUMENT_INTELLIGENCE_LOCAL_OCR": "true"}), \
        patch("dw_local_ocr.shutil.which", return_value=None):
    status = ocr_status()
    assert status["enabled"] and not status["tesseract"] and not status["ready"], status
with patch.dict(os.environ, {"DOCUMENT_INTELLIGENCE_LOCAL_OCR": "true"}), \
        patch("dw_local_ocr.shutil.which", return_value="/usr/bin/tesseract"):
    assert ocr_status()["ready"] is True

# ---------------------------------------------------------------- planos
assert dw_plans.price_cents("pro_monthly") == 4990
assert dw_plans.price_cents("pro_annual") == 49900  # anual = 10x
assert dw_plans.price_cents("team_monthly", 5) == 9990
assert dw_plans.price_cents("team_monthly", 6) == 9990 + 1490
assert dw_plans.price_cents("plus_monthly") == 19990
assert dw_plans.price_cents("plus_annual", 15) == 199900
assert dw_plans.price_cents("plus_monthly", 16) == 19990 + 1490
assert dw_plans.price_cents("pack_icp_10") == 990
assert dw_plans.price_cents("pack_documents_1000") == 1990
assert dw_plans.normalize_plan("empresa_plus") == "plus"
assert dw_plans.normalize_plan("equipe") == "team"
catalog = client.get("/api/plans").get_json()
assert [p["id"] for p in catalog["plans"]] == ["free", "pro", "team", "plus", "business"]
by_id = {p["id"]: p for p in catalog["plans"]}
assert by_id["pro"]["name"] == "Autônomo" and by_id["pro"]["limits"]["documents"] == 500
assert by_id["team"]["name"] == "Empresa" and by_id["team"]["limits"] == {
    "documents": 2000, "signatures": 100, "icp": 25, "whatsapp": 1500}
assert by_id["plus"]["name"] == "Empresa Plus" and by_id["plus"]["limits"]["icp"] == 60
assert by_id["plus"]["seats"] == 15 and by_id["business"]["amountCents"] is None

h, uid = register("planos-tinindo@example.com")
age(uid)
pay(uid, "team", seats=5)  # assinante NOVO: 25 ICP
assert usage(h)["limits"]["icp"] == 25, usage(h)
pay(uid, "team", seats=5, icp_override=40)  # grandfather: mantém 40
assert usage(h)["limits"]["icp"] == 40, usage(h)
pay(uid, "plus", seats=15)
u = usage(h)
assert u["plan"] == "plus" and u["limits"]["documents"] == 10000 and u["limits"]["whatsapp"] == 4000
# Migration do grandfather é uma vez só: rodar de novo não promove assinante novo.
pay(uid, "team", seats=5)
with app.app_context():
    dw_plans._migrate_icp_grandfather(db)
    row = db.session.execute(db.text(
        "SELECT icp_limit_override FROM dw_subscriptions WHERE user_id = :u"),
        {"u": uid}).first()
    assert row[0] is None, row
# Checkout do Plus calcula preço (toque mínimo em dw_payments).
res = client.post("/api/payments/intent", headers=h,
                  json={"product_type": "plus_monthly", "seats": 15, "method": "pix"})
assert res.status_code == 201 and res.get_json()["payment"]["amount_cents"] == 19990, res.get_json()
products = client.get("/api/payments/products").get_json()["products"]
assert products["plus_annual"]["amount_cents"] == 199900
assert products["pack_documents_1000"]["amount_cents"] == 1990

# ---------------------------------------------------------------- PDF real
pdf_bytes = build_text_pdf("Contrato Sintético", "Cláusula única de teste.")
res = client.post("/api/signatures/request-pdf", headers=h, data={
    "title": "Contrato Sintético",
    "parties": json.dumps([{"name": "Fulana", "email": "fulana@example.com"}]),
    "file": (io.BytesIO(pdf_bytes), "contrato.pdf", "application/pdf"),
}, content_type="multipart/form-data")
assert res.status_code == 201, res.get_json()
created = res.get_json()["request"]
assert created["source"]["kind"] == "uploaded_pdf"
import hashlib
assert created["source"]["sha256"] == hashlib.sha256(pdf_bytes).hexdigest()
code = created["parties"][0]["code"]
res = client.get(f"/api/sign/{code}/source.pdf")
assert res.status_code == 200 and res.data == pdf_bytes  # bytes originais

# Lacuna recebe os bytes originais (mock do HTTP), não texto regenerado.
provider = LacunaRestPkiProvider("https://lacuna.invalid", "test-key", "https://app.example.com")
captured = {}
def fake_request(method, path, payload=None):
    captured["payload"] = payload
    return {"sessionId": "sess-1", "redirectUrl": "https://lacuna.invalid/sign"}
provider._request_json = fake_request
result = provider.create_session(
    {"id": created["id"], "title": "Contrato Sintético", "contract_content": "marcador"},
    {"code": code}, pdf_bytes=pdf_bytes, filename="contrato.pdf")
sent = base64.b64decode(captured["payload"]["documents"][0]["file"]["content"])
assert sent == pdf_bytes
assert result["provider_payload"]["sourcePdfKind"] == "uploaded_pdf"
# Fallback de texto é explícito.
result = provider.create_session(
    {"id": "x", "title": "Texto", "contract_content": "conteúdo"}, {"code": "abc"})
assert result["provider_payload"]["sourcePdfKind"] == "text_fallback"
# PDF inválido não vira sessão.
try:
    provider.create_session({"id": "x", "title": "T"}, {"code": "abc"}, pdf_bytes=b"nao-pdf")
    raise AssertionError("deveria falhar")
except Exception as exc:
    assert "não é um PDF válido" in str(exc)
# Upload inválido é recusado na API.
res = client.post("/api/signatures/request-pdf", headers=h, data={
    "title": "Ruim", "parties": json.dumps([{"name": "A", "email": "a@example.com"}]),
    "file": (io.BytesIO(b"hello"), "x.pdf", "application/pdf"),
}, content_type="multipart/form-data")
assert res.status_code == 400, res.get_json()
# PDF final eletrônico = original + página de evidências.
with app.app_context():
    db.session.execute(db.text(
        "UPDATE signature_requests SET status = 'completed', final_hash = :h WHERE id = :id"),
        {"h": "f" * 64, "id": created["id"]})
    db.session.commit()
res = client.get(f"/api/signatures/{created['id']}/document-real.pdf", headers=h)
assert res.status_code == 200 and res.data.startswith(b"%PDF-")
from pypdf import PdfReader
assert len(PdfReader(io.BytesIO(res.data)).pages) == len(PdfReader(io.BytesIO(pdf_bytes)).pages) + 1

# ---------------------------------------------------------------- alertas
alert_id = str(uuid.uuid4())
with app.app_context():
    db.session.execute(db.text("""
        INSERT INTO document_alert (id, user_id, document_id, intelligence_id, alert_type,
            title, message, due_date, severity, status, created_at, updated_at)
        VALUES (:id, :u, NULL, NULL, 'expiration', 'Alvará', 'vence', :due,
                'warning', 'active', :now, :now)
    """), {"id": alert_id, "u": uid, "due": dt.date.today() + dt.timedelta(days=7),
           "now": dt.datetime.utcnow()})
    db.session.commit()
    # Flag desligada: nada acontece.
    out = dw_expiry_alerts.run_daily(db)
    assert out["enabled"] is False and out["sent"] == 0, out
    # Dry-run lista sem enviar/gravar.
    out = dw_expiry_alerts.run_daily(db, dry_run=True)
    assert out["candidates"] == 1 and out["items"][0]["daysUntil"] == 7, out
    # Ligado com senders fake: e-mail envia, WhatsApp sem template pula.
    sent = []
    os.environ["DOCWALLET_EXPIRY_ALERTS_ENABLED"] = "true"
    try:
        senders = {"email": lambda item: sent.append(item["alert_id"]) or True,
                   "whatsapp": lambda item: None}
        # Sem telefone vinculado, só e-mail é tentado.
        out = dw_expiry_alerts.run_daily(db, senders=senders)
        assert out["sent"] == 1 and sent == [alert_id], out
        # Idempotente no mesmo dia.
        out = dw_expiry_alerts.run_daily(db, senders=senders)
        assert out["sent"] == 0 and out["skipped"] == 1 and sent == [alert_id], out
    finally:
        os.environ["DOCWALLET_EXPIRY_ALERTS_ENABLED"] = "false"

# ---------------------------------------------------------------- serviço
res = client.post("/api/service/accounts", headers=h, json={
    "product": "mydatamed", "name": "MyDataMed teste", "origin_plan": "pro",
    "quotas": {"documents": 1},
    "webhook_url": "https://produto.example.com/docwallet-webhook"})
assert res.status_code == 201, res.get_json()
account = res.get_json()
api_key, webhook_secret = account["apiKey"], account["webhookSecret"]
assert api_key.startswith("dwsk_") and webhook_secret
svc = {"Authorization": "Bearer " + api_key}
# Chave não aparece na listagem.
listing = client.get("/api/service/accounts", headers=h).get_json()["accounts"]
assert api_key not in json.dumps(listing)
# Documento + idempotência.
body = {"title": "Exame", "content_text": "resultado sintético", "external_ref": "ext-1"}
res = client.post("/api/service/v1/documents", headers={**svc, "Idempotency-Key": "k1"}, json=body)
assert res.status_code == 201, res.get_json()
doc_id = res.get_json()["document"]["id"]
res = client.post("/api/service/v1/documents", headers={**svc, "Idempotency-Key": "k1"}, json=body)
assert res.status_code == 201 and res.get_json()["document"]["id"] == doc_id
res = client.post("/api/service/v1/documents", headers={**svc, "Idempotency-Key": "k1"},
                  json={"title": "Outro", "content_text": "x"})
assert res.status_code == 409, res.get_json()
# Quota de documentos (1) estoura no segundo documento novo.
res = client.post("/api/service/v1/documents", headers=svc,
                  json={"title": "Segundo", "content_text": "x"})
assert res.status_code == 402 and res.get_json()["code"] == "service_quota", res.get_json()
# Assinatura com PDF real via serviço + status.
res = client.post("/api/service/v1/signatures", headers=svc, json={
    "title": "Consentimento", "signature_mode": "electronic",
    "pdf_base64": base64.b64encode(pdf_bytes).decode(), "filename": "consentimento.pdf",
    "parties": [{"name": "Paciente", "email": "paciente@example.com"}]})
assert res.status_code == 201, res.get_json()
sig = res.get_json()["signature"]
assert sig["source"]["kind"] == "uploaded_pdf"
res = client.get(f"/api/service/v1/signatures/{sig['id']}", headers=svc)
assert res.status_code == 200 and res.get_json()["signature"]["status"] == "pending"
# Uso/medição.
res = client.post("/api/service/v1/usage/events", headers=svc, json={"kind": "whatsapp", "n": 2})
assert res.status_code == 201, res.get_json()
usage_svc = client.get("/api/service/v1/usage", headers=svc).get_json()
assert usage_svc["usage"]["documents"] == 1 and usage_svc["usage"]["signatures"] == 1
assert usage_svc["usage"]["whatsapp"] == 2 and usage_svc["quotas"]["documents"] == 1
# Webhook de conclusão: enfileira uma vez, entrega assinado, retry não duplica.
with app.app_context():
    db.session.execute(db.text(
        "UPDATE signature_requests SET status = 'completed', final_hash = :h, "
        "completed_at = :now WHERE id = :id"),
        {"h": "a" * 64, "now": dt.datetime.utcnow(), "id": sig["id"]})
    db.session.commit()
    hooks = app.extensions["docwallet_service_webhooks"]
    assert hooks["enqueue_completed"]() == 1
    assert hooks["enqueue_completed"]() == 0
    delivered = []
    def fake_sender(url, body_bytes, signature, event_id):
        assert dw_service_api.verify_webhook_signature(webhook_secret, body_bytes, signature)
        delivered.append((url, event_id, json.loads(body_bytes)))
    out = hooks["dispatch_due"](sender=fake_sender)
    assert out["delivered"] == 1 and delivered[0][2]["type"] == "signature.completed", out
    assert hooks["dispatch_due"](sender=fake_sender)["due"] == 0
# Escopo: chave só de leitura de uso não escreve documento.
res = client.post(f"/api/service/accounts/{account['account']['id']}/keys",
                  headers=h, json={"scopes": ["usage:read"]})
limited = {"Authorization": "Bearer " + res.get_json()["apiKey"]}
assert client.post("/api/service/v1/documents", headers=limited,
                   json={"title": "X", "content_text": "x"}).status_code == 403
# Revogação mata a chave principal.
res = client.post(f"/api/service/accounts/{account['account']['id']}/keys/{account['apiKeyId']}/revoke",
                  headers=h)
assert res.status_code == 200
assert client.get("/api/service/v1/usage", headers=svc).status_code == 401
# Flag desligada: rota some (404).
os.environ["DOCWALLET_SERVICE_API_ENABLED"] = "false"
try:
    assert client.get("/api/service/v1/usage", headers=limited).status_code == 404
    assert client.get("/api/service/accounts", headers=h).status_code == 404
finally:
    os.environ["DOCWALLET_SERVICE_API_ENABLED"] = "true"

print("DocWallet tinindo backend: OK")
