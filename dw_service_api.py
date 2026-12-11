"""API de serviço do ecossistema (DocWallet escondido nos outros produtos).

Flag ``DOCWALLET_SERVICE_API_ENABLED=false`` por padrão: com ela desligada
todas as rotas respondem 404 e nenhuma tabela é criada. Ligar é decisão
do Henrique, produto a produto.

Modelo:
- ``dw_service_accounts``: uma conta por produto/tenant de origem
  (ex.: mydatamed, sindcopilot, nexjud, modo), dona = usuário DocWallet,
  plano de origem + quotas (JSON) e webhook de conclusão.
- ``dw_service_api_keys``: chaves ``dwsk_<prefix>.<segredo>``; no banco só
  prefixo + SHA-256 da chave inteira. Escopos por chave, revogação e
  expiração. A chave aparece UMA vez, na criação.
- Webhook assinado HMAC-SHA256: o segredo de assinatura é derivado de
  ``DOCWALLET_SERVICE_WEBHOOK_MASTER_KEY`` (env, nunca no banco) por
  conta; o produto recebe o segredo uma vez e verifica
  ``X-DocWallet-Signature: t=<unix>,v1=<hmac(t + '.' + corpo)>``.
  Entregas em ``dw_service_webhook_deliveries`` com retry/backoff e
  ``event_id`` estável (idempotência do lado de quem recebe).
- Quotas/medição por conta e mês em ``dw_service_usage``
  (documents, signatures, icp, whatsapp). Quota estourada = HTTP 402
  ``code: service_quota``. Defaults por plano de origem abaixo; a conta
  pode sobrescrever em ``quotas``.
- Idempotência de escrita: header ``Idempotency-Key``; replay com mesmo
  payload devolve a resposta gravada, payload diferente = 409.

Endpoints (Bearer chave de serviço):
  POST /api/service/v1/documents          (documents:write)
  GET  /api/service/v1/documents/<id>     (documents:read)
  POST /api/service/v1/contracts          (signatures:write) texto -> assinatura
  POST /api/service/v1/signatures         (signatures:write) texto ou pdf_base64
  GET  /api/service/v1/signatures/<id>    (signatures:read)
  POST /api/service/v1/usage/events       (usage:write) ex.: whatsapp enviado
  GET  /api/service/v1/usage              (usage:read)

Gestão (login DocWallet do dono):
  POST /api/service/accounts, GET /api/service/accounts
  POST /api/service/accounts/<id>/keys, POST .../keys/<key_id>/revoke
  POST /api/service/accounts/<id>/revoke

Job de webhooks (cron): ``flask service-webhooks`` enfileira conclusões
de assinatura e entrega as pendentes com backoff. Nada é enviado no boot.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import urllib.request
import uuid
from functools import wraps
from pathlib import Path
from typing import Any, Dict, Optional

FLAG = "DOCWALLET_SERVICE_API_ENABLED"
SCOPES = {"documents:write", "documents:read", "signatures:write",
          "signatures:read", "usage:write", "usage:read"}
USAGE_KINDS = ("documents", "signatures", "icp", "whatsapp")

# Quotas mensais default por plano de origem (o produto cobra o cliente
# final; aqui é o teto do DocWallet escondido). None = sem teto.
ORIGIN_PLAN_QUOTAS: Dict[str, Dict[str, Optional[int]]] = {
    "free": {"documents": 50, "signatures": 3, "icp": 0, "whatsapp": 0},
    "pro": {"documents": 500, "signatures": 30, "icp": 10, "whatsapp": 300},
    "team": {"documents": 2000, "signatures": 100, "icp": 25, "whatsapp": 1500},
    "plus": {"documents": 10000, "signatures": 300, "icp": 60, "whatsapp": 4000},
    "business": {"documents": None, "signatures": None, "icp": None, "whatsapp": None},
    "partner": {"documents": None, "signatures": None, "icp": None, "whatsapp": None},
}

DDL = [
    """
    CREATE TABLE IF NOT EXISTS dw_service_accounts (
        id VARCHAR(36) PRIMARY KEY,
        owner_user_id VARCHAR(36) NOT NULL,
        product VARCHAR(60) NOT NULL,
        name VARCHAR(180) NOT NULL,
        origin_plan VARCHAR(40) NOT NULL DEFAULT 'pro',
        quotas_json TEXT,
        webhook_url TEXT,
        status VARCHAR(20) NOT NULL DEFAULT 'active',
        created_at TIMESTAMP NOT NULL,
        updated_at TIMESTAMP NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_dw_service_accounts_owner ON dw_service_accounts(owner_user_id, product)",
    """
    CREATE TABLE IF NOT EXISTS dw_service_api_keys (
        id VARCHAR(36) PRIMARY KEY,
        account_id VARCHAR(36) NOT NULL,
        prefix VARCHAR(24) NOT NULL UNIQUE,
        key_hash VARCHAR(64) NOT NULL,
        scopes_json TEXT NOT NULL,
        expires_at TIMESTAMP,
        revoked_at TIMESTAMP,
        last_used_at TIMESTAMP,
        created_at TIMESTAMP NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dw_service_usage (
        account_id VARCHAR(36) NOT NULL,
        period VARCHAR(10) NOT NULL,
        kind VARCHAR(40) NOT NULL,
        used INTEGER NOT NULL DEFAULT 0,
        updated_at TIMESTAMP NOT NULL,
        PRIMARY KEY (account_id, period, kind)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dw_service_requests (
        id VARCHAR(36) PRIMARY KEY,
        account_id VARCHAR(36) NOT NULL,
        idempotency_key VARCHAR(180),
        kind VARCHAR(40) NOT NULL,
        resource_id VARCHAR(36),
        payload_hash VARCHAR(64),
        response_json TEXT,
        created_at TIMESTAMP NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_dw_service_idem ON dw_service_requests(account_id, idempotency_key) WHERE idempotency_key IS NOT NULL",
    """
    CREATE TABLE IF NOT EXISTS dw_service_webhook_deliveries (
        id VARCHAR(36) PRIMARY KEY,
        account_id VARCHAR(36) NOT NULL,
        event_id VARCHAR(180) NOT NULL,
        event_type VARCHAR(80) NOT NULL,
        payload_json TEXT NOT NULL,
        status VARCHAR(20) NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at TIMESTAMP NOT NULL,
        last_error TEXT,
        created_at TIMESTAMP NOT NULL,
        delivered_at TIMESTAMP,
        UNIQUE (account_id, event_id)
    )
    """,
]


def enabled() -> bool:
    return os.environ.get(FLAG, "false").strip().lower() == "true"


def _now() -> dt.datetime:
    return dt.datetime.utcnow()


def _period() -> str:
    return _now().strftime("%Y-%m")


def quotas_for(account: Dict[str, Any]) -> Dict[str, Optional[int]]:
    quotas = dict(ORIGIN_PLAN_QUOTAS.get(str(account.get("origin_plan") or "pro").lower(),
                                         ORIGIN_PLAN_QUOTAS["pro"]))
    try:
        override = json.loads(account.get("quotas_json") or "{}")
    except Exception:
        override = {}
    for kind in USAGE_KINDS:
        if kind in override:
            quotas[kind] = override[kind]
    return quotas


def webhook_secret(account_id: str) -> Optional[str]:
    """Segredo HMAC derivado da master key do ambiente (nada no banco)."""
    master = (os.environ.get("DOCWALLET_SERVICE_WEBHOOK_MASTER_KEY") or "").strip()
    if not master:
        return None
    return hmac.new(master.encode(), f"docwallet-webhook:{account_id}".encode(),
                    hashlib.sha256).hexdigest()


def sign_webhook(account_id: str, body: bytes, timestamp: Optional[int] = None) -> Optional[str]:
    secret = webhook_secret(account_id)
    if not secret:
        return None
    ts = int(timestamp or time.time())
    mac = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


def verify_webhook_signature(secret: str, body: bytes, header: str,
                             tolerance_seconds: int = 300) -> bool:
    """Referência p/ quem recebe (e p/ testes): valida t=...,v1=..."""
    try:
        parts = dict(p.split("=", 1) for p in header.split(","))
        ts = int(parts["t"])
        if abs(time.time() - ts) > tolerance_seconds:
            return False
        expected = hmac.new(secret.encode(), f"{ts}.".encode() + body,
                            hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, parts.get("v1") or "")
    except Exception:
        return False


class ServiceQuota(Exception):
    def __init__(self, kind, limit, used):
        self.kind, self.limit, self.used = kind, limit, used
        super().__init__(f"Quota de {kind} do plano de origem atingida ({used}/{limit}).")


def install_service_api(app, db, auth_required, fail, log):
    from flask import jsonify, request
    from sqlalchemy import text

    def ensure_tables():
        for statement in DDL:
            db.session.execute(text(statement))
        db.session.commit()

    def row(sql, params):
        return db.session.execute(text(sql), params).mappings().first()

    def rows(sql, params):
        return db.session.execute(text(sql), params).mappings().all()

    # ---------------------------------------------------------- auth serviço
    def authenticate(scope):
        """(account, key) ou (None, resposta de erro)."""
        if not enabled():
            return None, fail("Rota não encontrada.", 404)
        header = request.headers.get("Authorization") or ""
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not token.startswith("dwsk_") or "." not in token:
            return None, fail("Chave de serviço ausente ou inválida.", 401)
        prefix = token.split(".", 1)[0]
        ensure_tables()
        key = row("SELECT * FROM dw_service_api_keys WHERE prefix = :p LIMIT 1", {"p": prefix})
        if not key or key["revoked_at"]:
            return None, fail("Chave de serviço ausente ou inválida.", 401)
        if not hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(), key["key_hash"]):
            return None, fail("Chave de serviço ausente ou inválida.", 401)
        expires = key["expires_at"]
        if expires and isinstance(expires, str):
            expires = dt.datetime.fromisoformat(expires.replace("Z", ""))
        if expires and expires < _now():
            return None, fail("Chave de serviço expirada.", 401)
        try:
            scopes = set(json.loads(key["scopes_json"] or "[]"))
        except Exception:
            scopes = set()
        if scope not in scopes:
            return None, fail(f"Chave sem escopo {scope}.", 403)
        account = row("SELECT * FROM dw_service_accounts WHERE id = :id LIMIT 1",
                      {"id": key["account_id"]})
        if not account or account["status"] != "active":
            return None, fail("Conta de serviço inativa.", 403)
        db.session.execute(text("UPDATE dw_service_api_keys SET last_used_at = :now WHERE id = :id"),
                           {"now": _now(), "id": key["id"]})
        db.session.commit()
        return dict(account), None

    def service_route(scope):
        def decorator(fn):
            @wraps(fn)
            def wrapper(*args, **kwargs):
                account, error = authenticate(scope)
                if error:
                    return error
                request.service_account = account
                try:
                    return fn(*args, **kwargs)
                except ServiceQuota as exc:
                    db.session.rollback()
                    return jsonify({"success": False, "error": str(exc), "code": "service_quota",
                                    "limit": {"kind": exc.kind, "limit": exc.limit,
                                              "used": exc.used}}), 402
            return wrapper
        return decorator

    # ---------------------------------------------------------- uso/quota
    def usage_map(account_id):
        found = {r["kind"]: int(r["used"]) for r in rows(
            "SELECT kind, used FROM dw_service_usage WHERE account_id = :a AND period = :p",
            {"a": account_id, "p": _period()})}
        return {kind: found.get(kind, 0) for kind in USAGE_KINDS}

    def meter(account, kind, n=1):
        """Conta uso respeitando quota. Não faz commit (transação do chamador),
        exceto quando chamado isolado — quem chama decide."""
        limit = quotas_for(account).get(kind)
        used = usage_map(account["id"]).get(kind, 0)
        if limit is not None and used + n > limit:
            raise ServiceQuota(kind, limit, used)
        db.session.execute(text(
            "INSERT INTO dw_service_usage (account_id, period, kind, used, updated_at) "
            "VALUES (:a, :p, :k, :n, :now) "
            "ON CONFLICT (account_id, period, kind) "
            "DO UPDATE SET used = dw_service_usage.used + :n, updated_at = :now"),
            {"a": account["id"], "p": _period(), "k": kind, "n": n, "now": _now()})

    def idempotent_replay(account, kind, payload):
        key = (request.headers.get("Idempotency-Key") or "").strip()[:180]
        if not key:
            return None, None
        payload_hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()
        existing = row("SELECT * FROM dw_service_requests WHERE account_id = :a "
                       "AND idempotency_key = :k LIMIT 1", {"a": account["id"], "k": key})
        if existing:
            if existing["payload_hash"] != payload_hash:
                return None, fail("Idempotency-Key já usada com outro payload.", 409)
            return json.loads(existing["response_json"] or "{}"), None
        return {"key": key, "payload_hash": payload_hash}, None

    def remember(account, kind, resource_id, idem, response):
        if isinstance(idem, dict) and idem.get("key"):
            db.session.execute(text(
                "INSERT INTO dw_service_requests (id, account_id, idempotency_key, kind, "
                "resource_id, payload_hash, response_json, created_at) "
                "VALUES (:id, :a, :k, :kind, :r, :h, :resp, :now)"),
                {"id": str(uuid.uuid4()), "a": account["id"], "k": idem["key"], "kind": kind,
                 "r": resource_id, "h": idem["payload_hash"],
                 "resp": json.dumps(response, ensure_ascii=False, default=str), "now": _now()})
        else:
            db.session.execute(text(
                "INSERT INTO dw_service_requests (id, account_id, idempotency_key, kind, "
                "resource_id, payload_hash, response_json, created_at) "
                "VALUES (:id, :a, NULL, :kind, :r, NULL, :resp, :now)"),
                {"id": str(uuid.uuid4()), "a": account["id"], "kind": kind, "r": resource_id,
                 "resp": json.dumps(response, ensure_ascii=False, default=str), "now": _now()})

    def owned_resource(account, kind, resource_id):
        return row("SELECT id FROM dw_service_requests WHERE account_id = :a AND kind = :k "
                   "AND resource_id = :r LIMIT 1",
                   {"a": account["id"], "k": kind, "r": resource_id})

    # ---------------------------------------------------------- documentos
    @app.post("/api/service/v1/documents")
    @service_route("documents:write")
    def service_create_document():
        account = request.service_account
        body = request.get_json(silent=True) or {}
        replay, error = idempotent_replay(account, "document", body)
        if error:
            return error
        if isinstance(replay, dict) and replay.get("success"):
            return jsonify(replay), 201
        title = str(body.get("title") or "Documento").strip()[:255]
        content_text = body.get("content_text")
        pdf_b64 = body.get("pdf_base64")
        if pdf_b64:
            try:
                data = base64.b64decode(pdf_b64, validate=True)
            except Exception:
                return fail("pdf_base64 inválido.", 400)
            filename, file_type = str(body.get("filename") or "documento.pdf")[:255], "application/pdf"
        elif content_text is not None:
            data = str(content_text).encode("utf-8")
            filename, file_type = str(body.get("filename") or "documento.txt")[:255], "text/plain"
        else:
            return fail("Informe content_text ou pdf_base64.", 400)
        if len(data) > 25 * 1024 * 1024:
            return fail("Documento maior que 25 MB.", 413)
        meter(account, "documents")
        doc_id = str(uuid.uuid4())
        owner = account["owner_user_id"]
        dest_dir = Path(os.environ.get("UPLOAD_DIR") or "uploads") / str(owner) / "service"
        dest_dir.mkdir(parents=True, exist_ok=True)
        stored = f"{doc_id}-{re.sub(r'[^A-Za-z0-9._-]+', '-', filename)}"
        dest = dest_dir / stored
        dest.write_bytes(data)
        try:
            db.session.execute(text(
                "INSERT INTO documents (id, user_id, name, original_filename, stored_filename, "
                "file_path, file_type, file_size, file_hash, doc_type, category, is_notarized, "
                "created_at, updated_at) VALUES (:id, :u, :n, :o, :s, :p, :t, :size, :h, "
                "'other', 'other', 0, :now, :now)"),
                {"id": doc_id, "u": owner, "n": title, "o": filename, "s": stored,
                 "p": str(dest), "t": file_type, "size": len(data),
                 "h": hashlib.sha256(data).hexdigest(), "now": _now()})
            response = {"success": True, "document": {
                "id": doc_id, "title": title, "filename": filename,
                "sha256": hashlib.sha256(data).hexdigest(), "sizeBytes": len(data),
                "externalRef": body.get("external_ref")}}
            remember(account, "document", doc_id, replay, response)
            db.session.commit()
        except Exception:
            db.session.rollback()
            dest.unlink(missing_ok=True)
            raise
        log("service.document.create", owner, "document", doc_id, {"product": account["product"]})
        return jsonify(response), 201

    @app.get("/api/service/v1/documents/<document_id>")
    @service_route("documents:read")
    def service_get_document(document_id):
        account = request.service_account
        if not owned_resource(account, "document", document_id):
            return fail("Documento não encontrado.", 404)
        doc = row("SELECT id, name, original_filename, file_type, file_size, file_hash, created_at "
                  "FROM documents WHERE id = :id LIMIT 1", {"id": document_id})
        if not doc:
            return fail("Documento não encontrado.", 404)
        return jsonify({"success": True, "document": {
            "id": doc["id"], "title": doc["name"], "filename": doc["original_filename"],
            "fileType": doc["file_type"], "sizeBytes": doc["file_size"],
            "sha256": doc["file_hash"],
            "createdAt": str(doc["created_at"])}})

    # ---------------------------------------------------------- assinaturas
    def create_signature(account, body):
        mode = str(body.get("signature_mode") or "electronic").strip().lower()
        if mode not in ("electronic", "icp"):
            return None, fail("signature_mode deve ser electronic ou icp.", 400)
        meter(account, "icp" if mode == "icp" else "signatures")
        title = str(body.get("title") or "Contrato").strip()[:240]
        parties = body.get("parties") or []
        if body.get("pdf_base64"):
            try:
                pdf_bytes = base64.b64decode(body["pdf_base64"], validate=True)
            except Exception:
                return None, fail("pdf_base64 inválido.", 400)
            import dw_pdf_signing
            try:
                created = dw_pdf_signing.create_pdf_signature_request(
                    db, account["owner_user_id"], title, pdf_bytes,
                    str(body.get("filename") or "documento.pdf"), parties,
                    consume_plan=False)
            except ValueError as exc:
                db.session.rollback()
                return None, fail(str(exc), 400)
            return {"id": created["id"], "title": title, "status": "pending", "mode": mode,
                    "source": created["source"], "parties": created["parties"]}, None
        content = str(body.get("content") or body.get("contract_content") or "")
        if not content.strip():
            return None, fail("Informe content ou pdf_base64.", 400)
        creator = app.extensions.get("docwallet_signature_create")
        if not creator:
            return None, fail("Assinatura indisponível.", 503)
        # O criador consome a franquia do dono e faz o commit final: a quota
        # de serviço contada acima entra na mesma transação (se ele falhar,
        # o rollback do chamador desfaz a contagem).
        try:
            req, created_parties = creator(account["owner_user_id"], {
                "title": title, "contract_content": content, "parties": parties})
        except ValueError as exc:
            return None, fail(str(exc), 400)
        return {"id": req.id, "title": title, "status": req.status, "mode": mode,
                "source": {"kind": "text_fallback"},
                "parties": [{"id": p.id, "name": p.name, "email": p.email,
                             "url": "/sign/" + p.code} for p in created_parties]}, None

    def signature_endpoint(kind):
        account = request.service_account
        body = request.get_json(silent=True) or {}
        replay, error = idempotent_replay(account, "signature", body)
        if error:
            return error
        if isinstance(replay, dict) and replay.get("success"):
            return jsonify(replay), 201
        created, error = create_signature(account, body)
        if error:
            db.session.rollback()
            return error
        response = {"success": True, "signature": created}
        remember(account, "signature", created["id"], replay, response)
        db.session.commit()
        log("service.signature.create", account["owner_user_id"], "signature",
            created["id"], {"product": account["product"], "mode": created["mode"]})
        return jsonify(response), 201

    @app.post("/api/service/v1/contracts")
    @service_route("signatures:write")
    def service_create_contract():
        return signature_endpoint("contract")

    @app.post("/api/service/v1/signatures")
    @service_route("signatures:write")
    def service_create_signature():
        return signature_endpoint("signature")

    @app.get("/api/service/v1/signatures/<request_id>")
    @service_route("signatures:read")
    def service_get_signature(request_id):
        account = request.service_account
        if not owned_resource(account, "signature", request_id):
            return fail("Assinatura não encontrada.", 404)
        req = row("SELECT id, title, status, content_hash, final_hash, created_at, completed_at "
                  "FROM signature_requests WHERE id = :id LIMIT 1", {"id": request_id})
        if not req:
            return fail("Assinatura não encontrada.", 404)
        parties = rows("SELECT name, email, status, signed_at, evidence_level "
                       "FROM signature_parties WHERE request_id = :r ORDER BY id",
                       {"r": request_id})
        source = None
        try:
            import dw_pdf_signing
            found = dw_pdf_signing.get_source(db, request_id)
            if found:
                source = {"kind": "uploaded_pdf", "filename": found["filename"],
                          "sha256": found["sha256"]}
        except Exception:
            pass
        return jsonify({"success": True, "signature": {
            "id": req["id"], "title": req["title"], "status": req["status"],
            "contentHash": req["content_hash"], "finalHash": req["final_hash"],
            "source": source or {"kind": "text_fallback"},
            "createdAt": str(req["created_at"]),
            "completedAt": str(req["completed_at"]) if req["completed_at"] else None,
            "parties": [dict(p) | {"signed_at": str(p["signed_at"]) if p["signed_at"] else None}
                        for p in parties]}})

    # ---------------------------------------------------------- uso
    @app.post("/api/service/v1/usage/events")
    @service_route("usage:write")
    def service_usage_event():
        account = request.service_account
        body = request.get_json(silent=True) or {}
        kind = str(body.get("kind") or "").strip().lower()
        if kind not in USAGE_KINDS:
            return fail(f"kind deve ser um de {', '.join(USAGE_KINDS)}.", 400)
        try:
            n = max(1, min(int(body.get("n") or 1), 10000))
        except Exception:
            return fail("n inválido.", 400)
        meter(account, kind, n)
        db.session.commit()
        return jsonify({"success": True, "usage": usage_map(account["id"]),
                        "quotas": quotas_for(account), "period": _period()}), 201

    @app.get("/api/service/v1/usage")
    @service_route("usage:read")
    def service_usage():
        account = request.service_account
        return jsonify({"success": True, "product": account["product"],
                        "originPlan": account["origin_plan"], "period": _period(),
                        "usage": usage_map(account["id"]), "quotas": quotas_for(account)})

    # ---------------------------------------------------------- gestão (dono)
    def pack_account(account):
        return {"id": account["id"], "product": account["product"], "name": account["name"],
                "originPlan": account["origin_plan"], "status": account["status"],
                "webhookUrl": account["webhook_url"], "quotas": quotas_for(account),
                "createdAt": str(account["created_at"])}

    def make_key(account_id, scopes):
        prefix = "dwsk_" + secrets.token_hex(6)
        token = f"{prefix}.{secrets.token_urlsafe(32)}"
        key_id = str(uuid.uuid4())
        db.session.execute(text(
            "INSERT INTO dw_service_api_keys (id, account_id, prefix, key_hash, scopes_json, "
            "created_at) VALUES (:id, :a, :p, :h, :s, :now)"),
            {"id": key_id, "a": account_id, "p": prefix,
             "h": hashlib.sha256(token.encode()).hexdigest(),
             "s": json.dumps(sorted(scopes)), "now": _now()})
        return key_id, token

    def clean_scopes(raw):
        scopes = [s for s in (raw or sorted(SCOPES)) if s in SCOPES]
        return scopes

    @app.post("/api/service/accounts")
    @auth_required
    def service_account_create():
        if not enabled():
            return fail("Rota não encontrada.", 404)
        body = request.get_json(silent=True) or {}
        product = re.sub(r"[^a-z0-9_-]+", "", str(body.get("product") or "").lower())[:60]
        if not product:
            return fail("Informe o produto de origem.", 400)
        origin_plan = str(body.get("origin_plan") or "pro").strip().lower()
        if origin_plan not in ORIGIN_PLAN_QUOTAS:
            return fail("origin_plan inválido.", 400)
        webhook_url = str(body.get("webhook_url") or "").strip() or None
        if webhook_url and not webhook_url.startswith("https://"):
            return fail("webhook_url deve ser https.", 400)
        if webhook_url and not webhook_secret("probe"):
            return fail("Configure DOCWALLET_SERVICE_WEBHOOK_MASTER_KEY antes de usar webhook.", 503)
        quotas = body.get("quotas") or {}
        if not isinstance(quotas, dict):
            return fail("quotas deve ser objeto.", 400)
        ensure_tables()
        account_id = str(uuid.uuid4())
        db.session.execute(text(
            "INSERT INTO dw_service_accounts (id, owner_user_id, product, name, origin_plan, "
            "quotas_json, webhook_url, status, created_at, updated_at) "
            "VALUES (:id, :u, :p, :n, :o, :q, :w, 'active', :now, :now)"),
            {"id": account_id, "u": request.user.id, "p": product,
             "n": str(body.get("name") or product)[:180], "o": origin_plan,
             "q": json.dumps({k: quotas[k] for k in USAGE_KINDS if k in quotas}),
             "w": webhook_url, "now": _now()})
        scopes = clean_scopes(body.get("scopes"))
        key_id, token = make_key(account_id, scopes)
        db.session.commit()
        account = row("SELECT * FROM dw_service_accounts WHERE id = :id", {"id": account_id})
        log("service.account.create", request.user.id, "service_account", account_id,
            {"product": product})
        return jsonify({"success": True, "account": pack_account(account),
                        "apiKey": token, "apiKeyId": key_id, "scopes": scopes,
                        "webhookSecret": webhook_secret(account_id) if webhook_url else None,
                        "warning": "Guarde apiKey/webhookSecret agora: não são exibidos de novo."}), 201

    @app.get("/api/service/accounts")
    @auth_required
    def service_account_list():
        if not enabled():
            return fail("Rota não encontrada.", 404)
        ensure_tables()
        accounts = rows("SELECT * FROM dw_service_accounts WHERE owner_user_id = :u "
                        "ORDER BY created_at", {"u": request.user.id})
        out = []
        for account in accounts:
            keys = rows("SELECT id, prefix, scopes_json, revoked_at, last_used_at, created_at "
                        "FROM dw_service_api_keys WHERE account_id = :a ORDER BY created_at",
                        {"a": account["id"]})
            packed = pack_account(account)
            packed["keys"] = [{"id": k["id"], "prefix": k["prefix"],
                               "scopes": json.loads(k["scopes_json"] or "[]"),
                               "revoked": bool(k["revoked_at"]),
                               "lastUsedAt": str(k["last_used_at"]) if k["last_used_at"] else None}
                              for k in keys]
            packed["usage"] = usage_map(account["id"])
            out.append(packed)
        return jsonify({"success": True, "accounts": out})

    def owned_account(account_id):
        ensure_tables()
        return row("SELECT * FROM dw_service_accounts WHERE id = :id AND owner_user_id = :u LIMIT 1",
                   {"id": account_id, "u": request.user.id})

    @app.post("/api/service/accounts/<account_id>/keys")
    @auth_required
    def service_key_create(account_id):
        if not enabled():
            return fail("Rota não encontrada.", 404)
        if not owned_account(account_id):
            return fail("Conta de serviço não encontrada.", 404)
        body = request.get_json(silent=True) or {}
        scopes = clean_scopes(body.get("scopes"))
        key_id, token = make_key(account_id, scopes)
        db.session.commit()
        return jsonify({"success": True, "apiKey": token, "apiKeyId": key_id,
                        "scopes": scopes}), 201

    @app.post("/api/service/accounts/<account_id>/keys/<key_id>/revoke")
    @auth_required
    def service_key_revoke(account_id, key_id):
        if not enabled():
            return fail("Rota não encontrada.", 404)
        if not owned_account(account_id):
            return fail("Conta de serviço não encontrada.", 404)
        db.session.execute(text("UPDATE dw_service_api_keys SET revoked_at = :now "
                                "WHERE id = :id AND account_id = :a"),
                           {"now": _now(), "id": key_id, "a": account_id})
        db.session.commit()
        return jsonify({"success": True})

    @app.post("/api/service/accounts/<account_id>/revoke")
    @auth_required
    def service_account_revoke(account_id):
        if not enabled():
            return fail("Rota não encontrada.", 404)
        if not owned_account(account_id):
            return fail("Conta de serviço não encontrada.", 404)
        db.session.execute(text("UPDATE dw_service_accounts SET status = 'revoked', "
                                "updated_at = :now WHERE id = :id"),
                           {"now": _now(), "id": account_id})
        db.session.commit()
        return jsonify({"success": True})

    # ---------------------------------------------------------- webhooks job
    def enqueue_completed():
        """Assinaturas de serviço concluídas viram evento único por conta."""
        ensure_tables()
        pending = rows(
            "SELECT r.account_id, r.resource_id, s.title, s.final_hash, s.completed_at "
            "FROM dw_service_requests r JOIN signature_requests s ON s.id = r.resource_id "
            "WHERE r.kind = 'signature' AND s.status = 'completed'", {})
        created = 0
        for item in pending:
            account = row("SELECT * FROM dw_service_accounts WHERE id = :id",
                          {"id": item["account_id"]})
            if not account or not account["webhook_url"] or account["status"] != "active":
                continue
            event_id = f"signature.completed:{item['resource_id']}"
            payload = {"eventId": event_id, "type": "signature.completed",
                       "product": account["product"],
                       "signature": {"id": item["resource_id"], "title": item["title"],
                                     "status": "completed", "finalHash": item["final_hash"],
                                     "completedAt": str(item["completed_at"]) if item["completed_at"] else None}}
            try:
                db.session.execute(text(
                    "INSERT INTO dw_service_webhook_deliveries (id, account_id, event_id, "
                    "event_type, payload_json, status, attempts, next_attempt_at, created_at) "
                    "VALUES (:id, :a, :e, 'signature.completed', :p, 'pending', 0, :now, :now)"),
                    {"id": str(uuid.uuid4()), "a": account["id"], "e": event_id,
                     "p": json.dumps(payload, ensure_ascii=False), "now": _now()})
                db.session.commit()
                created += 1
            except Exception:
                db.session.rollback()  # já enfileirado (unique account+event)
        return created

    def dispatch_due(sender=None, limit=50):
        """Entrega pendentes com backoff exponencial (1m, 5m, 25m, 2h, 12h)."""
        ensure_tables()
        due = rows("SELECT * FROM dw_service_webhook_deliveries WHERE status = 'pending' "
                   "AND next_attempt_at <= :now ORDER BY next_attempt_at LIMIT :lim",
                   {"now": _now(), "lim": limit})
        backoff = [60, 300, 1500, 7200, 43200]
        sent = failed = 0
        for delivery in due:
            account = row("SELECT * FROM dw_service_accounts WHERE id = :id",
                          {"id": delivery["account_id"]})
            body = (delivery["payload_json"] or "{}").encode("utf-8")
            signature = sign_webhook(delivery["account_id"], body)
            error = None
            if not account or not account["webhook_url"] or not signature:
                error = "webhook sem URL ou sem master key"
            else:
                try:
                    if sender:
                        sender(account["webhook_url"], body, signature, delivery["event_id"])
                    else:
                        req = urllib.request.Request(
                            account["webhook_url"], data=body, method="POST",
                            headers={"Content-Type": "application/json",
                                     "X-DocWallet-Signature": signature,
                                     "X-DocWallet-Event-Id": delivery["event_id"],
                                     "User-Agent": "DocWallet-Service-Webhook/1.0"})
                        with urllib.request.urlopen(req, timeout=15) as resp:
                            if resp.status >= 300:
                                raise RuntimeError(f"HTTP {resp.status}")
                except Exception as exc:
                    error = str(exc)[:500]
            attempts = int(delivery["attempts"] or 0) + 1
            if error is None:
                db.session.execute(text(
                    "UPDATE dw_service_webhook_deliveries SET status = 'delivered', "
                    "attempts = :n, delivered_at = :now, last_error = NULL WHERE id = :id"),
                    {"n": attempts, "now": _now(), "id": delivery["id"]})
                sent += 1
            elif attempts > len(backoff):
                db.session.execute(text(
                    "UPDATE dw_service_webhook_deliveries SET status = 'dead', attempts = :n, "
                    "last_error = :e WHERE id = :id"),
                    {"n": attempts, "e": error, "id": delivery["id"]})
                failed += 1
            else:
                db.session.execute(text(
                    "UPDATE dw_service_webhook_deliveries SET attempts = :n, last_error = :e, "
                    "next_attempt_at = :next WHERE id = :id"),
                    {"n": attempts, "e": error,
                     "next": _now() + dt.timedelta(seconds=backoff[attempts - 1]),
                     "id": delivery["id"]})
                failed += 1
            db.session.commit()
        return {"delivered": sent, "failedOrRetry": failed, "due": len(due)}

    import click

    @app.cli.command("service-webhooks")
    def service_webhooks_command():
        if not enabled():
            print(json.dumps({"enabled": False, "detail": f"{FLAG}=false: nada enviado."}))
            return
        created = enqueue_completed()
        outcome = dispatch_due()
        print(json.dumps({"enabled": True, "enqueued": created, **outcome}))
        log("service.webhooks.run", None, "job", None, {"enqueued": created, **outcome})

    app.extensions["docwallet_service_webhooks"] = {
        "enqueue_completed": enqueue_completed, "dispatch_due": dispatch_due,
        "ensure_tables": ensure_tables}
    print(f"DocWallet service API installed (enabled={enabled()}).")
