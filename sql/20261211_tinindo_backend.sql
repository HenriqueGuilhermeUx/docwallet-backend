-- DocWallet "tinindo" frente A (11/12/2026) — migration ADITIVA e idempotente.
-- Nada aqui altera ou apaga tabela/coluna existente. O código também cria
-- estas estruturas de forma preguiçosa/idempotente (boot ou primeiro uso
-- com a flag ligada); este arquivo é o registro auditável p/ rodar à mão.
-- NÃO rodar em produção sem aval do Henrique.

-- 1) Grandfather ICP Empresa: quem já assinava team mantém 40/mês.
ALTER TABLE dw_subscriptions ADD COLUMN IF NOT EXISTS icp_limit_override INTEGER;
CREATE TABLE IF NOT EXISTS dw_plan_catalog_migrations (
    migration_id VARCHAR(80) PRIMARY KEY,
    applied_at TIMESTAMP NOT NULL
);
-- O backfill roda uma única vez (marcador). Se rodar este arquivo depois
-- do boot já ter aplicado, o UPDATE abaixo é pulado pelo marcador no código;
-- rodando à mão ANTES do deploy, confira a contagem antes/depois.
WITH claimed AS (
    INSERT INTO dw_plan_catalog_migrations (migration_id, applied_at)
    VALUES ('team_icp_grandfather_40_v1', CURRENT_TIMESTAMP)
    ON CONFLICT DO NOTHING
    RETURNING migration_id
)
UPDATE dw_subscriptions SET icp_limit_override = 40
 WHERE plan IN ('team', 'empresa', 'equipe') AND status = 'active'
   AND icp_limit_override IS NULL
   AND EXISTS (SELECT 1 FROM claimed);

-- 2) PDF real p/ assinatura (bytes originais + hash).
CREATE TABLE IF NOT EXISTS dw_signature_source_documents (
    request_id VARCHAR(36) PRIMARY KEY,
    user_id VARCHAR(36) NOT NULL,
    document_id VARCHAR(36),
    filename VARCHAR(255) NOT NULL,
    sha256 VARCHAR(64) NOT NULL,
    size_bytes INTEGER NOT NULL,
    storage_path TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL
);

-- 3) Alerta proativo de vencimento (dedupe alerta+canal+dia).
CREATE TABLE IF NOT EXISTS dw_expiry_alert_dispatches (
    id VARCHAR(36) PRIMARY KEY,
    alert_id VARCHAR(36) NOT NULL,
    user_id VARCHAR(36) NOT NULL,
    channel VARCHAR(20) NOT NULL,
    dispatch_date VARCHAR(10) NOT NULL,
    dedupe_key VARCHAR(120) NOT NULL UNIQUE,
    status VARCHAR(30) NOT NULL,
    detail TEXT,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL
);

-- 4) API de serviço do ecossistema.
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
);
CREATE INDEX IF NOT EXISTS idx_dw_service_accounts_owner
    ON dw_service_accounts(owner_user_id, product);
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
);
CREATE TABLE IF NOT EXISTS dw_service_usage (
    account_id VARCHAR(36) NOT NULL,
    period VARCHAR(10) NOT NULL,
    kind VARCHAR(40) NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMP NOT NULL,
    PRIMARY KEY (account_id, period, kind)
);
CREATE TABLE IF NOT EXISTS dw_service_requests (
    id VARCHAR(36) PRIMARY KEY,
    account_id VARCHAR(36) NOT NULL,
    idempotency_key VARCHAR(180),
    kind VARCHAR(40) NOT NULL,
    resource_id VARCHAR(36),
    payload_hash VARCHAR(64),
    response_json TEXT,
    created_at TIMESTAMP NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_dw_service_idem
    ON dw_service_requests(account_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;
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
);
