"""Rodada 3 frente A: quota por workspace, ICP real forçado (Lacuna
mockada) e webhook retry/dedupe/reenvio. Tudo sintético."""
import base64
import datetime as dt
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB_PATH = tempfile.mktemp(prefix="docwallet-r3-", suffix=".db")
os.environ["DATABASE_URL"] = f"sqlite:///{DB_PATH}"
os.environ["UPLOAD_DIR"] = tempfile.mkdtemp(prefix="docwallet-r3-uploads-")
os.environ["JWT_SECRET"] = "rodada3-ci-secret-0123456789abcdef0123"
os.environ["PLAN_ENFORCEMENT"] = "off"
os.environ["DOCWALLET_SERVICE_API_ENABLED"] = "true"
os.environ["DOCWALLET_SERVICE_WEBHOOK_MASTER_KEY"] = "test-master-key-not-real"
os.environ["ICP_SIGNATURE_ENABLED"] = "true"
os.environ["ICP_SIGNATURE_PROVIDER"] = "lacuna"
os.environ["ICP_SIGNATURE_PROVIDER_BASE_URL"] = "https://lacuna.invalid"
os.environ["ICP_SIGNATURE_API_KEY"] = "test-lacuna-key-not-real"
os.environ["DOCWALLET_PUBLIC_URL"] = "https://app.example.com"

from app import app, db  # noqa: E402
import dw_service_api  # noqa: E402
from dw_icp_signature import LacunaProviderError, LacunaRestPkiProvider, build_text_pdf  # noqa: E402

client = app.test_client()
PERIOD = dt.datetime.utcnow().strftime("%Y-%m")

res = client.post("/api/auth/register", json={
    "name": "Teste Rodada3", "email": "rodada3@example.com",
    "password": "senha-forte-123"})
assert res.status_code == 201, res.get_json()
owner = {"Authorization": "Bearer " + res.get_json()["token"]}


def make_account(product, quotas):
    res = client.post("/api/service/accounts", headers=owner, json={
        "product": product, "name": product, "origin_plan": "pro",
        "quotas": quotas,
        "webhook_url": "https://produto.example.com/docwallet-webhook"})
    assert res.status_code == 201, res.get_json()
    data = res.get_json()
    return {"Authorization": "Bearer " + data["apiKey"]}, data


def usage(svc, query=""):
    res = client.get("/api/service/v1/usage" + query, headers=svc)
    assert res.status_code == 200, res.get_json()
    return res.get_json()


pdf_bytes = build_text_pdf("Contrato Rodada3", "Cláusula sintética.")
pdf_b64 = base64.b64encode(pdf_bytes).decode()

# ------------------------------------------------- workspace estoura, conta não
svc, _ = make_account("wsdoc", {"documents": 10, "signatures": 10, "icp": 10})
body = {"title": "Doc", "content_text": "x", "workspace_ref": "ws-a",
        "workspace_limits": {"documents": 1}}
res = client.post("/api/service/v1/documents", headers=svc, json=body)
assert res.status_code == 201, res.get_json()
assert res.get_json()["document"]["workspace_ref"] == "ws-a"
res = client.post("/api/service/v1/documents", headers=svc, json=body)
assert res.status_code == 402, res.get_json()
err = res.get_json()
assert err["code"] == "service_quota" and err["scope"] == "workspace", err
assert err["metric"] == "documents" and err["limit"] == 1 and err["used"] == 1, err
assert err["workspace_ref"] == "ws-a" and err["period"] == PERIOD, err
assert err["quota"]["kind"] == "documents"  # compat rodada 2
# Outro workspace da mesma conta segue (conta não estourou).
res = client.post("/api/service/v1/documents", headers=svc, json={
    "title": "Doc B", "content_text": "x", "workspace_ref": "ws-b",
    "workspace_limits": {"documents": 10}})
assert res.status_code == 201, res.get_json()
ws_usage = usage(svc, "?workspace_ref=ws-a")
assert ws_usage["scope"] == "workspace" and ws_usage["period"] == PERIOD
assert ws_usage["usage"]["documents"] == 1
assert ws_usage["workspace_limits"] == {"documents": 1}
assert ws_usage["accountUsage"]["documents"] == 2
assert usage(svc)["usage"]["documents"] == 2  # agregado atual
# Período: mês sem uso = 0; linha histórica aparece só no seu período.
assert usage(svc, "?workspace_ref=ws-a&period=2000-01")["usage"]["documents"] == 0
with app.app_context():
    account_id = db.session.execute(db.text(
        "SELECT id FROM dw_service_accounts WHERE product = 'wsdoc'")).first()[0]
    db.session.execute(db.text(
        "INSERT INTO dw_service_workspace_usage (account_id, workspace_ref, "
        "period, kind, used, updated_at) VALUES (:a, 'ws-a', '2000-01', "
        "'documents', 7, :now)"), {"a": account_id, "now": dt.datetime.utcnow()})
    db.session.commit()
assert usage(svc, "?workspace_ref=ws-a&period=2000-01")["usage"]["documents"] == 7
assert usage(svc, "?workspace_ref=ws-a")["usage"]["documents"] == 1
assert client.get("/api/service/v1/usage?period=2026-13",
                  headers=svc).status_code == 400
# Validações do contrato.
for bad in ({"workspace_ref": "alguem@example.com"},
            {"workspace_ref": "x" * 129},
            {"workspace_limits": {"documents": 1}},
            {"workspace_ref": "ws-a", "workspace_limits": {"documents": -1}},
            {"workspace_ref": "ws-a", "workspace_limits": {"documents": True}},
            {"workspace_ref": "ws-a", "workspace_limits": {"whatsapp": 1}}):
    res = client.post("/api/service/v1/documents", headers=svc,
                      json={"title": "Bad", "content_text": "x", **bad})
    assert res.status_code == 400, (bad, res.get_json())

# ------------------------------------------------- conta estoura (workspace não)
svc2, _ = make_account("acctdoc", {"documents": 1})
for expected in (201, 402):
    res = client.post("/api/service/v1/documents", headers=svc2, json={
        "title": "Doc", "content_text": "x", "workspace_ref": "ws-big",
        "workspace_limits": {"documents": 100}})
    assert res.status_code == expected, res.get_json()
err = res.get_json()
assert err["scope"] == "account" and err["metric"] == "documents", err
assert err["limit"] == 1 and err["used"] == 1 and err["workspace_ref"] == "ws-big"

# ------------------------------------------------- sem workspace_ref = atual
svc3, _ = make_account("noworkspace", {"documents": 1, "signatures": 5, "icp": 5})
assert client.post("/api/service/v1/documents", headers=svc3,
                   json={"title": "D", "content_text": "x"}).status_code == 201
res = client.post("/api/service/v1/documents", headers=svc3,
                  json={"title": "D2", "content_text": "x"})
assert res.status_code == 402 and res.get_json()["scope"] == "account"
assert res.get_json()["workspace_ref"] is None
assert usage(svc3)["scope"] == "account"

# ------------------------------------------- eletrônica por workspace (métrica)
sig_body = {"title": "Termo", "signature_mode": "electronic",
            "content": "texto do termo",
            "parties": [{"name": "Parte", "email": "parte@example.com"}],
            "workspace_ref": "ws-sig",
            "workspace_limits": {"electronic_signatures": 1}}
res = client.post("/api/service/v1/signatures", headers=svc, json=sig_body)
assert res.status_code == 201, res.get_json()
assert res.get_json()["signature"]["workspace_ref"] == "ws-sig"
res = client.post("/api/service/v1/signatures", headers=svc, json=sig_body)
assert res.status_code == 402, res.get_json()
assert res.get_json()["scope"] == "workspace"
assert res.get_json()["metric"] == "electronic_signatures"
ws_sig = usage(svc, "?workspace_ref=ws-sig")
assert ws_sig["usage"]["electronic_signatures"] == 1
assert ws_sig["usage"]["signatures"] == 1  # nome interno preservado

# ------------------------------------------------- ICP sem PDF = 422, sem quota
before = usage(svc)["usage"]["icp"]
res = client.post("/api/service/v1/signatures", headers=svc, json={
    "title": "ICP texto", "signature_mode": "icp", "content": "texto",
    "parties": [{"name": "Parte", "email": "parte@example.com"}],
    "workspace_ref": "ws-icp", "workspace_limits": {"icp_signatures": 5}})
assert res.status_code == 422, res.get_json()
assert res.get_json()["code"] == "icp_pdf_required"
assert usage(svc)["usage"]["icp"] == before
res = client.post("/api/service/v1/signatures", headers=svc, json={
    "title": "ICP ruim", "signature_mode": "icp",
    "pdf_base64": base64.b64encode(b"nao-pdf").decode(),
    "parties": [{"name": "Parte", "email": "parte@example.com"}]})
assert res.status_code == 422 and res.get_json()["code"] == "icp_pdf_invalid"
assert usage(svc)["usage"]["icp"] == before

# ------------------------------------------------- ICP sucesso (Lacuna mock)
captured = {}


def lacuna_ok(self, method, path, payload=None):
    captured["method"], captured["path"], captured["payload"] = method, path, payload
    if method == "POST":
        return {"sessionId": "sess-r3-1",
                "redirectUrl": "https://lacuna.invalid/sign/sess-r3-1"}
    return {"status": "Completed",
            "signerCertificate": {
                "subjectDisplayName": "FULANA DE TAL:123",
                "issuerDisplayName": "AC Teste", "serialNumber": "ABC123",
                "emailAddress": "fulana@example.com"},
            "documents": [{"status": "Completed", "signatureType": "Pdf",
                           "signedFile": {"url": "https://lacuna.invalid/signed.pdf"}}]}


icp_body = {"title": "Contrato ICP", "signature_mode": "icp",
            "pdf_base64": pdf_b64, "filename": "contrato.pdf",
            "parties": [{"name": "Fulana", "email": "fulana@example.com"}],
            "workspace_ref": "ws-icp",
            "workspace_limits": {"icp_signatures": 1}}
with patch.object(LacunaRestPkiProvider, "_request_json", lacuna_ok):
    res = client.post("/api/service/v1/signatures", headers=svc, json=icp_body)
    assert res.status_code == 201, res.get_json()
    icp_sig = res.get_json()["signature"]
    assert icp_sig["mode"] == "icp"
    assert icp_sig["status"] == "awaiting_external_signature"
    assert icp_sig["icp"]["provider"] == "lacuna"
    assert icp_sig["icp"]["sessions"][0]["externalSessionId"] == "sess-r3-1"
    sent = base64.b64decode(
        captured["payload"]["documents"][0]["file"]["content"])
    assert sent == pdf_bytes  # bytes ORIGINAIS à Lacuna
    # Workspace ICP estourou (limite 1) mesmo com conta folgada.
    res = client.post("/api/service/v1/signatures", headers=svc, json=icp_body)
    assert res.status_code == 402, res.get_json()
    assert res.get_json()["scope"] == "workspace"
    assert res.get_json()["metric"] == "icp_signatures"
    # Aceite eletrônico bloqueado p/ pedido ICP.
    code = icp_sig["parties"][0]["code"]
    res = client.post(f"/api/sign/{code}/accept", json={"accepted": True})
    assert res.status_code == 409 and res.get_json()["code"] == "icp_required", res.get_json()
    # Webhook NÃO sai antes da conclusão real.
    with app.app_context():
        hooks = app.extensions["docwallet_service_webhooks"]
        assert hooks["enqueue_completed"]() == 0
        # Job sincroniza Lacuna -> conclusão real -> enfileira 1x.
        synced = hooks["sync_pending_icp"]()
        assert synced["checked"] == 1 and synced["completed"] == 1, synced
        assert hooks["enqueue_completed"]() == 1
        assert hooks["enqueue_completed"]() == 0  # dedupe emissor
        delivered = []
        out = hooks["dispatch_due"](
            sender=lambda url, body_b, sig, event_id: delivered.append(
                (event_id, json.loads(body_b))))
        assert out["delivered"] == 1, out
        event_id, payload = delivered[0]
        assert event_id == f"signature.completed:{icp_sig['id']}"
        assert payload["signature"]["mode"] == "icp"
        assert payload["signature"]["workspace_ref"] == "ws-icp"
        cert = payload["signature"]["icp"]["sessions"][0]["certificate"]
        assert cert["subject"] == "FULANA DE TAL:123" and cert["serial"] == "ABC123"
        assert hooks["dispatch_due"](sender=lambda *a: None)["due"] == 0
# Estado/evidência/certificado persistidos e consultáveis.
res = client.get(f"/api/service/v1/signatures/{icp_sig['id']}", headers=svc)
assert res.status_code == 200, res.get_json()
got = res.get_json()["signature"]
assert got["status"] == "completed" and got["mode"] == "icp"
assert got["intentStatus"] == "completed" and got["workspace_ref"] == "ws-icp"
assert got["icp"]["sessions"][0]["status"] == "completed"
assert got["icp"]["certificate"]["subject"] == "FULANA DE TAL:123"
assert got["parties"][0]["evidence_level"] == "icp_brasil_qualified"

# ------------------------------------------------- quota ICP da conta
svc4, _ = make_account("icpacct", {"icp": 1})
with patch.object(LacunaRestPkiProvider, "_request_json", lacuna_ok):
    body4 = dict(icp_body, workspace_ref="ws-x",
                 workspace_limits={"icp_signatures": 100})
    assert client.post("/api/service/v1/signatures", headers=svc4,
                       json=body4).status_code == 201
    res = client.post("/api/service/v1/signatures", headers=svc4, json=body4)
    assert res.status_code == 402 and res.get_json()["scope"] == "account"
    assert res.get_json()["metric"] == "icp_signatures"

# ------------------------------------------------- ICP falha Lacuna: explícita
before = usage(svc)["usage"]["icp"]


def lacuna_fail(self, method, path, payload=None):
    raise LacunaProviderError("Rest PKI indisponível (mock).", status=503)


with patch.object(LacunaRestPkiProvider, "_request_json", lacuna_fail):
    res = client.post("/api/service/v1/signatures", headers=svc, json=dict(
        icp_body, workspace_ref="ws-icp-fail",
        workspace_limits={"icp_signatures": 5}))
assert res.status_code == 502, res.get_json()
assert res.get_json()["code"] == "icp_provider_failed"
failed_id = res.get_json()["signature"]["id"]
assert usage(svc)["usage"]["icp"] == before  # quota devolvida, nada assinado
res = client.get(f"/api/service/v1/signatures/{failed_id}", headers=svc)
assert res.status_code == 200, res.get_json()
assert res.get_json()["signature"]["intentStatus"] == "failed"
assert "indisponível" in res.get_json()["signature"]["intentError"]
with app.app_context():
    hooks = app.extensions["docwallet_service_webhooks"]
    assert hooks["enqueue_completed"]() == 0  # sem conclusão, sem webhook

# ------------------------------------------- webhook retry/backoff/dead/reenvio
svc5, _ = make_account("hookretry", {"signatures": 5})
res = client.post("/api/service/v1/signatures", headers=svc5, json={
    "title": "Hook", "signature_mode": "electronic", "content": "texto",
    "parties": [{"name": "Parte", "email": "parte@example.com"}],
    "workspace_ref": "ws-hook", "workspace_limits": {"electronic_signatures": 5}})
assert res.status_code == 201, res.get_json()
hook_sig_id = res.get_json()["signature"]["id"]
with app.app_context():
    db.session.execute(db.text(
        "UPDATE signature_requests SET status = 'completed', final_hash = :h, "
        "completed_at = :now WHERE id = :id"),
        {"h": "b" * 64, "now": dt.datetime.utcnow(), "id": hook_sig_id})
    db.session.commit()
    hooks = app.extensions["docwallet_service_webhooks"]
    assert hooks["enqueue_completed"]() == 1
    assert hooks["enqueue_completed"]() == 0

    def boom(*args):
        raise RuntimeError("HTTP 500 do produto")

    out = hooks["dispatch_due"](sender=boom)
    assert out["failedOrRetry"] == 1 and out["delivered"] == 0, out
    row = db.session.execute(db.text(
        "SELECT status, attempts, next_attempt_at, event_id FROM "
        "dw_service_webhook_deliveries WHERE event_id = :e"),
        {"e": f"signature.completed:{hook_sig_id}"}).first()
    assert row[0] == "pending" and row[1] == 1, row
    next_at = row[2] if isinstance(row[2], dt.datetime) else \
        dt.datetime.fromisoformat(str(row[2]))
    assert next_at > dt.datetime.utcnow()  # backoff futuro
    assert hooks["dispatch_due"](sender=boom)["due"] == 0
    # Esgota tentativas -> dead.
    db.session.execute(db.text(
        "UPDATE dw_service_webhook_deliveries SET attempts = 6, "
        "next_attempt_at = :past WHERE event_id = :e"),
        {"past": dt.datetime.utcnow() - dt.timedelta(minutes=1),
         "e": f"signature.completed:{hook_sig_id}"})
    db.session.commit()
    assert hooks["dispatch_due"](sender=boom)["failedOrRetry"] == 1
    row = db.session.execute(db.text(
        "SELECT status FROM dw_service_webhook_deliveries WHERE event_id = :e"),
        {"e": f"signature.completed:{hook_sig_id}"}).first()
    assert row[0] == "dead", row
    # Reenvio manual: mesma linha/event_id, attempts zerado.
    assert hooks["requeue_deliveries"]() == 1
    count = db.session.execute(db.text(
        "SELECT COUNT(*) FROM dw_service_webhook_deliveries WHERE event_id = :e"),
        {"e": f"signature.completed:{hook_sig_id}"}).first()[0]
    assert count == 1
    delivered = []
    out = hooks["dispatch_due"](
        sender=lambda url, body_b, sig, event_id: delivered.append(event_id))
    assert out["delivered"] == 1
    assert delivered == [f"signature.completed:{hook_sig_id}"]
    assert hooks["enqueue_completed"]() == 0
    # Reenvio explícito por event_id + recuperação de sending travado.
    assert hooks["requeue_deliveries"](
        event_id=f"signature.completed:{hook_sig_id}") == 1
    db.session.execute(db.text(
        "UPDATE dw_service_webhook_deliveries SET status = 'sending' "
        "WHERE event_id = :e"), {"e": f"signature.completed:{hook_sig_id}"})
    db.session.commit()
    assert hooks["requeue_deliveries"](include_dead=False,
                                       include_stuck=True) == 1
    out = hooks["dispatch_due"](
        sender=lambda url, body_b, sig, event_id: delivered.append(event_id))
    assert out["delivered"] == 1 and len(delivered) == 2
    assert delivered[0] == delivered[1]  # receptor dedupe por eventId

# ------------------------------------------------- virada de período libera
svc6, _ = make_account("periodroll", {"documents": 10})
body6 = {"title": "Doc", "content_text": "x", "workspace_ref": "ws-roll",
         "workspace_limits": {"documents": 1}}
assert client.post("/api/service/v1/documents", headers=svc6,
                   json=body6).status_code == 201
assert client.post("/api/service/v1/documents", headers=svc6,
                   json=body6).status_code == 402
with patch.object(dw_service_api, "_period", return_value="2999-01"):
    assert client.post("/api/service/v1/documents", headers=svc6,
                       json=body6).status_code == 201
assert usage(svc6, "?workspace_ref=ws-roll&period=2999-01")["usage"]["documents"] == 1

# ------------------------------------------------- flag desligada = 404
os.environ["DOCWALLET_SERVICE_API_ENABLED"] = "false"
try:
    assert client.get("/api/service/v1/usage", headers=svc).status_code == 404
finally:
    os.environ["DOCWALLET_SERVICE_API_ENABLED"] = "true"

print("DocWallet service workspace/ICP/webhook (rodada 3): OK")
