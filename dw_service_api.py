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
  (documents, signatures, icp, whatsapp) e, quando o payload traz
  ``workspace_ref``, também por workspace+mês em
  ``dw_service_workspace_usage``. ``workspace_limits``
  {documents, electronic_signatures, icp_signatures} (inteiros >= 0,
  derivados no servidor do produto, confiável via API key) impõe teto
  por workspace além do teto da conta. Estouro de qualquer um = HTTP
  402 ``{code: service_quota, scope: workspace|account, metric, limit,
  used, workspace_ref, period}``. Sem ``workspace_ref`` o comportamento
  é o agregado da conta de sempre.
- ``signature_mode: "icp"`` exige ``pdf_base64`` (sem PDF = 422
  ``icp_pdf_required``), força sessão Lacuna Rest PKI (PAdES) sobre os
  bytes originais já na criação e persiste a intenção/estado em
  ``dw_service_signature_intents``. Falha do provedor = 502 explícito,
  sem fallback p/ eletrônica/texto (o aceite eletrônico da parte é
  bloqueado p/ pedidos ICP). SNCR está FORA do escopo: nenhuma
  integração SNCR aqui, só Lacuna.
- Webhook ``signature.completed`` só sai de conclusão real: em pedido
  ICP, todas as partes ``icp_brasil_qualified`` + sessão ICP concluída.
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

Job de webhooks (cron): ``flask service-webhooks`` sincroniza sessões ICP
pendentes de pedidos de serviço, enfileira conclusões reais e entrega as
pendentes com backoff. Reenvio manual: ``flask service-webhooks
--requeue-dead`` (ou ``--requeue-event <event_id>``) recoloca a MESMA
entrega/event_id na fila. Nada é enviado no boot e nenhum cron é criado
por este código — ver docs/service-api-workspace-icp-webhook.md.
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
# Contrato novo (rodada 3) <-> kinds internos de medição.
METRIC_TO_KIND = {"documents": "documents",
                  "electronic_signatures": "signatures",
                  "icp_signatures": "icp"}
KIND_TO_METRIC = {kind: metric for metric, kind in METRIC_TO_KIND.items()}
KIND_TO_METRIC["whatsapp"] = "whatsapp"
WORKSPACE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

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
    # Rodada 3: medição por workspace+mês (aditivo).
    """
    CREATE TABLE IF NOT EXISTS dw_service_workspace_usage (
        account_id VARCHAR(36) NOT NULL,
        workspace_ref VARCHAR(128) NOT NULL,
        period VARCHAR(10) NOT NULL,
        kind VARCHAR(40) NOT NULL,
        used INTEGER NOT NULL DEFAULT 0,
        updated_at TIMESTAMP NOT NULL,
        PRIMARY KEY (account_id, workspace_ref, period, kind)
    )
    """,
    # Último workspace_limits informado pelo produto (só p/ exibição no
    # GET usage; o enforcement usa o limite do payload de cada escrita).
    """
    CREATE TABLE IF NOT EXISTS dw_service_workspace_limits (
        account_id VARCHAR(36) NOT NULL,
        workspace_ref VARCHAR(128) NOT NULL,
        kind VARCHAR(40) NOT NULL,
        limit_value INTEGER NOT NULL,
        updated_at TIMESTAMP NOT NULL,
        PRIMARY KEY (account_id, workspace_ref, kind)
    )
    """,
    # Intenção/modo da assinatura de serviço: força ICP, guarda estado,
    # sessão externa, certificado/evidência quando disponíveis e erro.
    """
    CREATE TABLE IF NOT EXISTS dw_service_signature_intents (
        request_id VARCHAR(36) PRIMARY KEY,
        account_id VARCHAR(36) NOT NULL,
        workspace_ref VARCHAR(128),
        mode VARCHAR(20) NOT NULL,
        status VARCHAR(40) NOT NULL DEFAULT 'pending',
        provider VARCHAR(80),
        external_session_id VARCHAR(180),
        redirect_url TEXT,
        certificate_json TEXT,
        evidence_json TEXT,
        error TEXT,
        created_at TIMESTAMP NOT NULL,
        updated_at TIMESTAMP NOT NULL,
        completed_at TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_dw_service_intents_account ON dw_service_signature_intents(account_id, status)",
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
    def __init__(self, kind, limit, used, scope="account",
                 workspace_ref=None, period=None):
        self.kind, self.limit, self.used = kind, limit, used
        self.scope = scope
        self.metric = KIND_TO_METRIC.get(kind, kind)
        self.workspace_ref = workspace_ref
        self.period = period or _period()
        where = "do workspace" if scope == "workspace" else "da conta"
        super().__init__(
            f"Quota de {self.metric} {where} atingida ({used}/{limit}) em {self.period}.")


def parse_workspace(body):
    """(workspace_ref, {kind: limite}, erro_str). Contrato rodada 3.

    workspace_ref: string estável sem PII, máx. 128 chars, charset
    [A-Za-z0-9._:-] (e-mail/CPF/telefone não passam). workspace_limits:
    objeto opcional {documents?, electronic_signatures?,
    icp_signatures?} de inteiros >= 0; exige workspace_ref.
    """
    raw_ref = body.get("workspace_ref")
    workspace_ref = None
    if raw_ref is not None:
        if not isinstance(raw_ref, str) or not WORKSPACE_REF_RE.match(raw_ref.strip()):
            return None, {}, ("workspace_ref inválido: use string estável sem PII, "
                              "máx. 128 chars, apenas letras/números/._:-")
        workspace_ref = raw_ref.strip()
    raw_limits = body.get("workspace_limits")
    limits = {}
    if raw_limits is not None:
        if not isinstance(raw_limits, dict):
            return None, {}, "workspace_limits deve ser objeto."
        unknown = set(raw_limits) - set(METRIC_TO_KIND)
        if unknown:
            return None, {}, (f"workspace_limits com métrica desconhecida: "
                              f"{', '.join(sorted(unknown))}.")
        for metric, value in raw_limits.items():
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                return None, {}, f"workspace_limits.{metric} deve ser inteiro >= 0."
            limits[METRIC_TO_KIND[metric]] = value
        if limits and not workspace_ref:
            return None, {}, "workspace_limits exige workspace_ref."
    return workspace_ref, limits, None


def valid_period(value):
    return isinstance(value, str) and bool(PERIOD_RE.match(value))


def install_service_api(app, db, auth_required, fail, log):
    from flask import jsonify, request
    from sqlalchemy import text

    def ensure_tables():
        for statement in DDL:
            db.session.execute(text(statement))
        db.session.commit()
        # Coluna aditiva em tabela da rodada 1 (ADD COLUMN IF NOT EXISTS
        # não existe no SQLite; tenta e ignora "já existe").
        try:
            db.session.execute(text(
                "ALTER TABLE dw_service_requests ADD COLUMN workspace_ref VARCHAR(128)"))
            db.session.commit()
        except Exception:
            db.session.rollback()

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
                    # Contrato rodada 3: limit/used inteiros no topo.
                    # O objeto antigo {kind,limit,used} vai em "quota"
                    # p/ clientes da rodada 2 não quebrarem a leitura.
                    return jsonify({
                        "success": False, "error": str(exc), "code": "service_quota",
                        "scope": exc.scope, "metric": exc.metric, "kind": exc.kind,
                        "limit": exc.limit, "used": exc.used,
                        "workspace_ref": exc.workspace_ref, "period": exc.period,
                        "quota": {"kind": exc.kind, "metric": exc.metric,
                                  "scope": exc.scope, "limit": exc.limit,
                                  "used": exc.used,
                                  "workspace_ref": exc.workspace_ref,
                                  "period": exc.period}}), 402
            return wrapper
        return decorator

    # ---------------------------------------------------------- uso/quota
    def usage_map(account_id, period=None):
        found = {r["kind"]: int(r["used"]) for r in rows(
            "SELECT kind, used FROM dw_service_usage WHERE account_id = :a AND period = :p",
            {"a": account_id, "p": period or _period()})}
        return {kind: found.get(kind, 0) for kind in USAGE_KINDS}

    def workspace_usage_map(account_id, workspace_ref, period=None):
        found = {r["kind"]: int(r["used"]) for r in rows(
            "SELECT kind, used FROM dw_service_workspace_usage "
            "WHERE account_id = :a AND workspace_ref = :w AND period = :p",
            {"a": account_id, "w": workspace_ref, "p": period or _period()})}
        return {kind: found.get(kind, 0) for kind in USAGE_KINDS}

    def usage_payload(usage):
        """Kinds internos + nomes do contrato (electronic/icp_signatures)."""
        out = dict(usage)
        out["electronic_signatures"] = usage.get("signatures", 0)
        out["icp_signatures"] = usage.get("icp", 0)
        return out

    def remember_workspace_limits(account, workspace_ref, limits):
        for kind, value in (limits or {}).items():
            db.session.execute(text(
                "INSERT INTO dw_service_workspace_limits "
                "(account_id, workspace_ref, kind, limit_value, updated_at) "
                "VALUES (:a, :w, :k, :v, :now) "
                "ON CONFLICT (account_id, workspace_ref, kind) "
                "DO UPDATE SET limit_value = :v, updated_at = :now"),
                {"a": account["id"], "w": workspace_ref, "k": kind,
                 "v": value, "now": _now()})

    def meter(account, kind, n=1, workspace_ref=None, workspace_limit=None):
        """Conta uso respeitando quota da conta E do workspace.

        Workspace estoura primeiro (mais específico) quando os dois
        estourariam. Sem workspace_ref: comportamento atual (só conta).
        Com workspace_ref sem limite p/ a métrica: mede o workspace,
        só a conta impõe teto. Não faz commit (transação do chamador).
        """
        period = _period()
        if workspace_ref and workspace_limit is not None:
            ws_used = workspace_usage_map(account["id"], workspace_ref, period).get(kind, 0)
            if ws_used + n > workspace_limit:
                raise ServiceQuota(kind, workspace_limit, ws_used, scope="workspace",
                                   workspace_ref=workspace_ref, period=period)
        limit = quotas_for(account).get(kind)
        used = usage_map(account["id"], period).get(kind, 0)
        if limit is not None and used + n > limit:
            raise ServiceQuota(kind, limit, used, scope="account",
                               workspace_ref=workspace_ref, period=period)
        db.session.execute(text(
            "INSERT INTO dw_service_usage (account_id, period, kind, used, updated_at) "
            "VALUES (:a, :p, :k, :n, :now) "
            "ON CONFLICT (account_id, period, kind) "
            "DO UPDATE SET used = dw_service_usage.used + :n, updated_at = :now"),
            {"a": account["id"], "p": period, "k": kind, "n": n, "now": _now()})
        if workspace_ref:
            db.session.execute(text(
                "INSERT INTO dw_service_workspace_usage "
                "(account_id, workspace_ref, period, kind, used, updated_at) "
                "VALUES (:a, :w, :p, :k, :n, :now) "
                "ON CONFLICT (account_id, workspace_ref, period, kind) "
                "DO UPDATE SET used = dw_service_workspace_usage.used + :n, "
                "updated_at = :now"),
                {"a": account["id"], "w": workspace_ref, "p": period, "k": kind,
                 "n": n, "now": _now()})

    def refund_meter(account, kind, n=1, workspace_ref=None):
        """Desfaz contagem já commitada (ex.: Lacuna recusou a sessão ICP
        antes de qualquer assinatura). Piso zero, nunca negativo."""
        period = _period()
        db.session.execute(text(
            "UPDATE dw_service_usage SET used = CASE WHEN used >= :n THEN used - :n "
            "ELSE 0 END, updated_at = :now "
            "WHERE account_id = :a AND period = :p AND kind = :k"),
            {"a": account["id"], "p": period, "k": kind, "n": n, "now": _now()})
        if workspace_ref:
            db.session.execute(text(
                "UPDATE dw_service_workspace_usage SET used = CASE WHEN used >= :n "
                "THEN used - :n ELSE 0 END, updated_at = :now "
                "WHERE account_id = :a AND workspace_ref = :w AND period = :p "
                "AND kind = :k"),
                {"a": account["id"], "w": workspace_ref, "p": period, "k": kind,
                 "n": n, "now": _now()})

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

    def remember(account, kind, resource_id, idem, response, workspace_ref=None):
        if isinstance(idem, dict) and idem.get("key"):
            db.session.execute(text(
                "INSERT INTO dw_service_requests (id, account_id, idempotency_key, kind, "
                "resource_id, payload_hash, response_json, workspace_ref, created_at) "
                "VALUES (:id, :a, :k, :kind, :r, :h, :resp, :w, :now)"),
                {"id": str(uuid.uuid4()), "a": account["id"], "k": idem["key"], "kind": kind,
                 "r": resource_id, "h": idem["payload_hash"], "w": workspace_ref,
                 "resp": json.dumps(response, ensure_ascii=False, default=str), "now": _now()})
        else:
            db.session.execute(text(
                "INSERT INTO dw_service_requests (id, account_id, idempotency_key, kind, "
                "resource_id, payload_hash, response_json, workspace_ref, created_at) "
                "VALUES (:id, :a, NULL, :kind, :r, NULL, :resp, :w, :now)"),
                {"id": str(uuid.uuid4()), "a": account["id"], "kind": kind, "r": resource_id,
                 "w": workspace_ref,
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
        workspace_ref, workspace_limits, ws_error = parse_workspace(body)
        if ws_error:
            return fail(ws_error, 400)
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
        meter(account, "documents", workspace_ref=workspace_ref,
              workspace_limit=workspace_limits.get("documents"))
        if workspace_ref:
            remember_workspace_limits(account, workspace_ref, workspace_limits)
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
                "externalRef": body.get("external_ref"),
                "workspace_ref": workspace_ref}}
            remember(account, "document", doc_id, replay, response,
                     workspace_ref=workspace_ref)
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
        req_row = row("SELECT workspace_ref FROM dw_service_requests WHERE account_id = :a "
                      "AND kind = 'document' AND resource_id = :r LIMIT 1",
                      {"a": account["id"], "r": document_id})
        return jsonify({"success": True, "document": {
            "id": doc["id"], "title": doc["name"], "filename": doc["original_filename"],
            "fileType": doc["file_type"], "sizeBytes": doc["file_size"],
            "sha256": doc["file_hash"],
            "workspace_ref": req_row["workspace_ref"] if req_row else None,
            "createdAt": str(doc["created_at"])}})

    # ---------------------------------------------------------- assinaturas
    def save_intent(account, request_id, workspace_ref, mode, status,
                    provider=None, external_session_id=None, redirect_url=None,
                    certificate=None, evidence=None, error=None):
        now = _now()
        db.session.execute(text(
            "INSERT INTO dw_service_signature_intents (request_id, account_id, "
            "workspace_ref, mode, status, provider, external_session_id, "
            "redirect_url, certificate_json, evidence_json, error, created_at, "
            "updated_at) VALUES (:r, :a, :w, :m, :s, :prov, :ext, :redir, "
            ":cert, :ev, :err, :now, :now) "
            "ON CONFLICT (request_id) DO UPDATE SET status = :s, "
            "provider = COALESCE(:prov, dw_service_signature_intents.provider), "
            "external_session_id = COALESCE(:ext, "
            "dw_service_signature_intents.external_session_id), "
            "redirect_url = COALESCE(:redir, dw_service_signature_intents.redirect_url), "
            "certificate_json = COALESCE(:cert, "
            "dw_service_signature_intents.certificate_json), "
            "evidence_json = COALESCE(:ev, dw_service_signature_intents.evidence_json), "
            "error = :err, updated_at = :now"),
            {"r": request_id, "a": account["id"], "w": workspace_ref, "m": mode,
             "s": status, "prov": provider, "ext": external_session_id,
             "redir": redirect_url,
             "cert": json.dumps(certificate, ensure_ascii=False, default=str)
                     if certificate else None,
             "ev": json.dumps(evidence, ensure_ascii=False, default=str)
                   if evidence else None,
             "err": (str(error)[:1000] if error else None), "now": now})

    def get_intent(request_id):
        try:
            found = row("SELECT * FROM dw_service_signature_intents "
                        "WHERE request_id = :r LIMIT 1", {"r": request_id})
        except Exception:
            db.session.rollback()
            return None
        return dict(found) if found else None

    def icp_sessions_for(request_id):
        try:
            found = rows(
                "SELECT party_code, provider, status, external_session_id, "
                "redirect_url, signed_file_url, certificate_subject, "
                "certificate_issuer, certificate_serial, validation_report, "
                "document_hash, completed_at FROM icp_signature_session "
                "WHERE request_id = :r ORDER BY created_at", {"r": request_id})
        except Exception:
            db.session.rollback()
            return []
        out = []
        for item in found:
            validation = item["validation_report"]
            if isinstance(validation, str):
                try:
                    validation = json.loads(validation)
                except Exception:
                    validation = {}
            out.append({
                "partyCode": item["party_code"], "provider": item["provider"],
                "status": item["status"],
                "externalSessionId": item["external_session_id"],
                "redirectUrl": item["redirect_url"],
                "signedFileUrl": item["signed_file_url"],
                "documentHash": item["document_hash"],
                "certificate": {"subject": item["certificate_subject"],
                                "issuer": item["certificate_issuer"],
                                "serial": item["certificate_serial"]},
                "validation": validation or {},
                "completedAt": str(item["completed_at"]) if item["completed_at"] else None})
        return out

    def force_icp_sessions(account, created, workspace_ref):
        """Cria sessão Lacuna p/ cada parte sobre os bytes originais.

        Devolve (sessões, erro_str). Sem fallback: provedor não
        configurado/falha = erro explícito e intent persistido como
        failed/partial_failed. Quota ICP só é devolvida se NENHUMA
        sessão foi criada (nada foi assinado nem cobrado no provedor).
        """
        icp = app.extensions.get("docwallet_icp") or {}
        create_session = icp.get("create_or_reuse_session")
        req_row = row("SELECT id, user_id, title, contract_content, content_hash, "
                      "status FROM signature_requests WHERE id = :id LIMIT 1",
                      {"id": created["id"]})
        sessions, errors = [], []
        for party in created["parties"]:
            party_row = row("SELECT id, request_id, code, name, email, status "
                            "FROM signature_parties WHERE code = :c LIMIT 1",
                            {"c": party["code"]})
            try:
                if not create_session:
                    raise RuntimeError("Camada ICP indisponível neste deploy.")
                session = create_session(
                    dict(req_row), dict(party_row), account["owner_user_id"],
                    consume_plan=False, require_configured=True,
                    require_real_pdf=True)
                db.session.commit()
                sessions.append({
                    "partyCode": party["code"], "status": session.status,
                    "externalSessionId": session.external_session_id,
                    "redirectUrl": session.redirect_url,
                    "provider": session.provider})
            except Exception as exc:
                db.session.rollback()
                errors.append(str(exc))
        if errors:
            status = "partial_failed" if sessions else "failed"
            save_intent(account, created["id"], workspace_ref, "icp", status,
                        provider="lacuna",
                        external_session_id=(sessions[0]["externalSessionId"]
                                             if sessions else None),
                        redirect_url=(sessions[0]["redirectUrl"] if sessions else None),
                        evidence={"sessions": sessions} if sessions else None,
                        error="; ".join(errors))
            if not sessions:
                refund_meter(account, "icp", workspace_ref=workspace_ref)
            # Ownership sem Idempotency-Key: GET status/webhook enxergam o
            # pedido falho, e retry com a mesma chave cria nova tentativa.
            remember(account, "signature", created["id"], None,
                     {"success": False, "code": "icp_provider_failed",
                      "signature": {"id": created["id"], "mode": "icp",
                                    "status": status,
                                    "workspace_ref": workspace_ref}},
                     workspace_ref=workspace_ref)
            db.session.commit()
            return sessions, "; ".join(errors)
        save_intent(account, created["id"], workspace_ref, "icp",
                    "awaiting_external_signature", provider="lacuna",
                    external_session_id=sessions[0]["externalSessionId"],
                    redirect_url=sessions[0]["redirectUrl"],
                    evidence={"sessions": sessions,
                              "sourceSha256": created["source"].get("sha256")})
        db.session.commit()
        return sessions, None

    def create_signature(account, body):
        mode = str(body.get("signature_mode") or "electronic").strip().lower()
        if mode not in ("electronic", "icp"):
            return None, fail("signature_mode deve ser electronic ou icp.", 400)
        workspace_ref, workspace_limits, ws_error = parse_workspace(body)
        if ws_error:
            return None, fail(ws_error, 400)
        title = str(body.get("title") or "Contrato").strip()[:240]
        parties = body.get("parties") or []
        kind = "icp" if mode == "icp" else "signatures"
        if mode == "icp" and not body.get("pdf_base64"):
            # Sem PDF não há ICP real: nunca assinar texto regenerado
            # nem cair p/ eletrônica. 422 explícito, quota intacta.
            return None, fail(
                "signature_mode=icp exige pdf_base64 (PDF real p/ Lacuna/PAdES); "
                "content/texto não é aceito nem convertido.",
                422, {"code": "icp_pdf_required", "mode": "icp",
                      "workspace_ref": workspace_ref})
        if body.get("pdf_base64"):
            try:
                pdf_bytes = base64.b64decode(body["pdf_base64"], validate=True)
            except Exception:
                return None, fail("pdf_base64 inválido.", 400)
            import dw_pdf_signing
            try:
                dw_pdf_signing.validate_pdf_bytes(pdf_bytes)
            except ValueError as exc:
                return None, fail(str(exc), 422 if mode == "icp" else 400,
                                  {"code": "icp_pdf_invalid"} if mode == "icp" else None)
            meter(account, kind, workspace_ref=workspace_ref,
                  workspace_limit=workspace_limits.get(kind))
            if workspace_ref:
                remember_workspace_limits(account, workspace_ref, workspace_limits)
            try:
                created = dw_pdf_signing.create_pdf_signature_request(
                    db, account["owner_user_id"], title, pdf_bytes,
                    str(body.get("filename") or "documento.pdf"), parties,
                    consume_plan=False)
            except ValueError as exc:
                db.session.rollback()
                return None, fail(str(exc), 400)
            save_intent(account, created["id"], workspace_ref, mode,
                        "pending" if mode == "electronic" else "creating_icp_session",
                        provider="lacuna" if mode == "icp" else None)
            db.session.commit()
            result = {"id": created["id"], "title": title, "status": "pending",
                      "mode": mode, "workspace_ref": workspace_ref,
                      "source": created["source"], "parties": created["parties"]}
            if mode == "icp":
                sessions, icp_error = force_icp_sessions(account, created, workspace_ref)
                result["icp"] = {"provider": "lacuna", "standard": "PAdES",
                                 "sessions": sessions,
                                 "sourceSha256": created["source"].get("sha256")}
                if icp_error:
                    result["status"] = "icp_failed" if not sessions else "icp_partial_failed"
                    return None, fail(
                        f"Falha ao criar sessão ICP-Brasil na Lacuna: {icp_error} "
                        "Nenhum fallback eletrônico/texto foi aplicado.",
                        502, {"code": "icp_provider_failed", "signature": result})
                result["status"] = "awaiting_external_signature"
            return result, None
        content = str(body.get("content") or body.get("contract_content") or "")
        if not content.strip():
            return None, fail("Informe content ou pdf_base64.", 400)
        creator = app.extensions.get("docwallet_signature_create")
        if not creator:
            return None, fail("Assinatura indisponível.", 503)
        meter(account, kind, workspace_ref=workspace_ref,
              workspace_limit=workspace_limits.get(kind))
        if workspace_ref:
            remember_workspace_limits(account, workspace_ref, workspace_limits)
        # O criador consome a franquia do dono e faz o commit final: a quota
        # de serviço contada acima entra na mesma transação (se ele falhar,
        # o rollback do chamador desfaz a contagem).
        try:
            req, created_parties = creator(account["owner_user_id"], {
                "title": title, "contract_content": content, "parties": parties})
        except ValueError as exc:
            return None, fail(str(exc), 400)
        save_intent(account, req.id, workspace_ref, mode, "pending")
        db.session.commit()
        return {"id": req.id, "title": title, "status": req.status, "mode": mode,
                "workspace_ref": workspace_ref,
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
        remember(account, "signature", created["id"], replay, response,
                 workspace_ref=created.get("workspace_ref"))
        db.session.commit()
        log("service.signature.create", account["owner_user_id"], "signature",
            created["id"], {"product": account["product"], "mode": created["mode"],
                            "workspace_ref": created.get("workspace_ref")})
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
        intent = get_intent(request_id)
        certificate = evidence = None
        if intent:
            for key, target in (("certificate_json", "certificate"),
                                ("evidence_json", "evidence")):
                raw = intent.get(key)
                if raw:
                    try:
                        parsed = json.loads(raw)
                    except Exception:
                        parsed = None
                    if target == "certificate":
                        certificate = parsed
                    else:
                        evidence = parsed
        return jsonify({"success": True, "signature": {
            "id": req["id"], "title": req["title"], "status": req["status"],
            "mode": intent["mode"] if intent else "electronic",
            "workspace_ref": intent["workspace_ref"] if intent else None,
            "intentStatus": intent["status"] if intent else None,
            "intentError": intent["error"] if intent else None,
            "contentHash": req["content_hash"], "finalHash": req["final_hash"],
            "source": source or {"kind": "text_fallback"},
            "icp": ({"provider": intent["provider"] or "lacuna",
                     "standard": "PAdES",
                     "sessions": icp_sessions_for(request_id),
                     "certificate": certificate, "evidence": evidence}
                    if intent and intent["mode"] == "icp" else None),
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
        workspace_ref, workspace_limits, ws_error = parse_workspace(body)
        if ws_error:
            return fail(ws_error, 400)
        meter(account, kind, n, workspace_ref=workspace_ref,
              workspace_limit=workspace_limits.get(kind))
        if workspace_ref:
            remember_workspace_limits(account, workspace_ref, workspace_limits)
        db.session.commit()
        return jsonify({"success": True, "usage": usage_payload(usage_map(account["id"])),
                        "workspace_ref": workspace_ref,
                        "workspaceUsage": (usage_payload(workspace_usage_map(
                            account["id"], workspace_ref)) if workspace_ref else None),
                        "quotas": quotas_for(account), "period": _period()}), 201

    @app.get("/api/service/v1/usage")
    @service_route("usage:read")
    def service_usage():
        account = request.service_account
        period = (request.args.get("period") or "").strip() or _period()
        if not valid_period(period):
            return fail("period deve ser YYYY-MM.", 400)
        raw_ref = request.args.get("workspace_ref")
        if raw_ref is not None and raw_ref.strip():
            workspace_ref, _, ws_error = parse_workspace({"workspace_ref": raw_ref})
            if ws_error:
                return fail(ws_error, 400)
            stored = {KIND_TO_METRIC[r["kind"]]: int(r["limit_value"]) for r in rows(
                "SELECT kind, limit_value FROM dw_service_workspace_limits "
                "WHERE account_id = :a AND workspace_ref = :w",
                {"a": account["id"], "w": workspace_ref})}
            return jsonify({
                "success": True, "product": account["product"],
                "originPlan": account["origin_plan"], "period": period,
                "scope": "workspace", "workspace_ref": workspace_ref,
                "usage": usage_payload(workspace_usage_map(
                    account["id"], workspace_ref, period)),
                "workspace_limits": stored or None,
                "accountUsage": usage_payload(usage_map(account["id"], period)),
                "quotas": quotas_for(account)})
        # Sem workspace_ref: agregado da conta (comportamento atual;
        # period opcional só escolhe o mês do agregado).
        return jsonify({"success": True, "product": account["product"],
                        "originPlan": account["origin_plan"], "period": period,
                        "scope": "account", "workspace_ref": None,
                        "usage": usage_payload(usage_map(account["id"], period)),
                        "quotas": quotas_for(account)})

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
    def _real_completion(item):
        """(ok, intent, sessões ICP). ICP só conclui de verdade com todas
        as partes icp_brasil_qualified E sessão Lacuna completed por
        parte — aceite eletrônico/status solto nunca gera webhook ICP."""
        intent = get_intent(item["resource_id"])
        if not intent or intent["mode"] != "icp":
            return True, intent, []
        parties = rows("SELECT code, status, evidence_level FROM signature_parties "
                       "WHERE request_id = :r", {"r": item["resource_id"]})
        sessions = icp_sessions_for(item["resource_id"])
        completed_codes = {s_["partyCode"] for s_ in sessions
                           if s_["status"] == "completed"}
        ok = bool(parties) and all(
            party["status"] == "signed"
            and party["evidence_level"] == "icp_brasil_qualified"
            and party["code"] in completed_codes for party in parties)
        return ok, intent, sessions

    def sync_pending_icp(limit=50):
        """Sincroniza sessões Lacuna pendentes de pedidos de serviço
        (signatário pode concluir sem voltar à tela /sign)."""
        ensure_tables()
        icp = app.extensions.get("docwallet_icp") or {}
        sync_pending = icp.get("sync_pending")
        if not sync_pending:
            return {"checked": 0, "completed": 0, "errors": 0,
                    "detail": "camada ICP indisponível"}
        pending = rows(
            "SELECT request_id FROM dw_service_signature_intents WHERE mode = 'icp' "
            "AND status IN ('awaiting_external_signature', 'partial_failed', "
            "'creating_icp_session') ORDER BY updated_at LIMIT :lim",
            {"lim": limit})
        if not pending:
            return {"checked": 0, "completed": 0, "errors": 0}
        return sync_pending([item["request_id"] for item in pending], limit=limit)

    def enqueue_completed():
        """Conclusões reais viram UM evento por conta+assinatura.

        Dedupe no emissor: event_id determinístico
        signature.completed:<request_id> + UNIQUE(account_id,event_id)
        + pré-checagem; rodar o job N vezes enfileira no máximo 1.
        """
        ensure_tables()
        pending = rows(
            "SELECT DISTINCT r.account_id, r.resource_id, r.workspace_ref, "
            "s.title, s.final_hash, s.completed_at "
            "FROM dw_service_requests r JOIN signature_requests s ON s.id = r.resource_id "
            "WHERE r.kind = 'signature' AND s.status = 'completed'", {})
        created = 0
        for item in pending:
            account = row("SELECT * FROM dw_service_accounts WHERE id = :id",
                          {"id": item["account_id"]})
            if not account or not account["webhook_url"] or account["status"] != "active":
                continue
            event_id = f"signature.completed:{item['resource_id']}"
            if row("SELECT id FROM dw_service_webhook_deliveries "
                   "WHERE account_id = :a AND event_id = :e LIMIT 1",
                   {"a": account["id"], "e": event_id}):
                continue  # dedupe: já enfileirado/entregue/morto
            ok, intent, sessions = _real_completion(item)
            if not ok:
                continue
            mode = intent["mode"] if intent else "electronic"
            workspace_ref = (intent["workspace_ref"] if intent else None) \
                or item["workspace_ref"]
            payload = {"eventId": event_id, "type": "signature.completed",
                       "product": account["product"],
                       "signature": {"id": item["resource_id"], "title": item["title"],
                                     "status": "completed", "mode": mode,
                                     "workspace_ref": workspace_ref,
                                     "finalHash": item["final_hash"],
                                     "completedAt": str(item["completed_at"]) if item["completed_at"] else None}}
            if mode == "icp":
                payload["signature"]["icp"] = {
                    "provider": "lacuna", "standard": "PAdES",
                    "sessions": [{"partyCode": s_["partyCode"],
                                  "status": s_["status"],
                                  "externalSessionId": s_["externalSessionId"],
                                  "certificate": s_["certificate"],
                                  "completedAt": s_["completedAt"]}
                                 for s_ in sessions]}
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
                db.session.rollback()  # corrida: unique account+event segurou
        return created

    def requeue_deliveries(event_id=None, include_dead=True, include_stuck=False):
        """Reenvio manual sem duplicar evento: recoloca a MESMA linha
        (mesmo event_id) em pending com attempts zerado. Sem event_id,
        só dead (e sending travado se include_stuck). Com event_id
        explícito, qualquer status — receptor dedupe por eventId."""
        ensure_tables()
        if event_id:
            result = db.session.execute(text(
                "UPDATE dw_service_webhook_deliveries SET status = 'pending', "
                "attempts = 0, next_attempt_at = :now, delivered_at = NULL "
                "WHERE event_id = :e"), {"now": _now(), "e": event_id})
        else:
            statuses = []
            if include_dead:
                statuses.append("dead")
            if include_stuck:
                statuses.append("sending")
            if not statuses:
                return 0
            marks = ", ".join(f"'{status}'" for status in statuses)
            result = db.session.execute(text(
                "UPDATE dw_service_webhook_deliveries SET status = 'pending', "
                "attempts = 0, next_attempt_at = :now, delivered_at = NULL "
                f"WHERE status IN ({marks})"), {"now": _now()})
        db.session.commit()
        return int(result.rowcount or 0)

    def dispatch_due(sender=None, limit=50):
        """Entrega pendentes com backoff (1m, 5m, 25m, 2h, 12h, depois dead).

        Claim atômico pending->sending: dois jobs simultâneos não
        entregam a mesma linha; crash no meio deixa 'sending', que o
        reenvio manual recupera (--requeue-stuck).
        """
        ensure_tables()
        due = rows("SELECT * FROM dw_service_webhook_deliveries WHERE status = 'pending' "
                   "AND next_attempt_at <= :now ORDER BY next_attempt_at LIMIT :lim",
                   {"now": _now(), "lim": limit})
        backoff = [60, 300, 1500, 7200, 43200]
        sent = failed = 0
        for delivery in due:
            claim = db.session.execute(text(
                "UPDATE dw_service_webhook_deliveries SET status = 'sending' "
                "WHERE id = :id AND status = 'pending'"), {"id": delivery["id"]})
            db.session.commit()
            if not claim.rowcount:
                continue  # outro job pegou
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
                    "UPDATE dw_service_webhook_deliveries SET status = 'pending', "
                    "attempts = :n, last_error = :e, "
                    "next_attempt_at = :next WHERE id = :id"),
                    {"n": attempts, "e": error,
                     "next": _now() + dt.timedelta(seconds=backoff[attempts - 1]),
                     "id": delivery["id"]})
                failed += 1
            db.session.commit()
        return {"delivered": sent, "failedOrRetry": failed, "due": len(due)}

    import click

    @app.cli.command("service-webhooks")
    @click.option("--requeue-dead", is_flag=True,
                  help="Recoloca entregas dead na fila (mesmo event_id) antes de enviar.")
    @click.option("--requeue-stuck", is_flag=True,
                  help="Recupera entregas travadas em sending (crash de job).")
    @click.option("--requeue-event", default=None,
                  help="Recoloca um event_id específico na fila (mesma linha).")
    @click.option("--limit", default=50, type=int, help="Máx. de entregas por rodada.")
    def service_webhooks_command(requeue_dead, requeue_stuck, requeue_event, limit):
        if not enabled():
            print(json.dumps({"enabled": False, "detail": f"{FLAG}=false: nada enviado."}))
            return
        requeued = 0
        if requeue_event:
            requeued += requeue_deliveries(event_id=requeue_event)
        if requeue_dead or requeue_stuck:
            requeued += requeue_deliveries(include_dead=requeue_dead,
                                           include_stuck=requeue_stuck)
        synced = sync_pending_icp(limit=limit)
        created = enqueue_completed()
        outcome = dispatch_due(limit=limit)
        print(json.dumps({"enabled": True, "requeued": requeued, "icpSync": synced,
                          "enqueued": created, **outcome}))
        log("service.webhooks.run", None, "job", None,
            {"enqueued": created, "requeued": requeued, **outcome})

    app.extensions["docwallet_service_webhooks"] = {
        "enqueue_completed": enqueue_completed, "dispatch_due": dispatch_due,
        "requeue_deliveries": requeue_deliveries,
        "sync_pending_icp": sync_pending_icp,
        "ensure_tables": ensure_tables}
    print(f"DocWallet service API installed (enabled={enabled()}).")
