-- DocWallet rodada 3 frente A (11/12/2026) — migration ADITIVA/idempotente.
-- Quota por workspace + intent ICP da API de serviço. Nada altera/apaga
-- estrutura existente. O código (dw_service_api.ensure_tables) também cria
-- de forma preguiçosa com a flag ligada; este arquivo é o registro
-- auditável. NÃO rodar em produção sem aval do Henrique.
-- Pré-requisito: sql/20261211_tinindo_backend.sql (tabelas dw_service_*).

-- 1) Medição por workspace+mês (além do agregado da conta).
CREATE TABLE IF NOT EXISTS dw_service_workspace_usage (
    account_id VARCHAR(36) NOT NULL,
    workspace_ref VARCHAR(128) NOT NULL,
    period VARCHAR(10) NOT NULL,
    kind VARCHAR(40) NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMP NOT NULL,
    PRIMARY KEY (account_id, workspace_ref, period, kind)
);

-- 2) Último workspace_limits informado (exibição no GET usage; o
--    enforcement usa o limite do payload de cada escrita).
CREATE TABLE IF NOT EXISTS dw_service_workspace_limits (
    account_id VARCHAR(36) NOT NULL,
    workspace_ref VARCHAR(128) NOT NULL,
    kind VARCHAR(40) NOT NULL,
    limit_value INTEGER NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    PRIMARY KEY (account_id, workspace_ref, kind)
);

-- 3) Intenção/modo da assinatura de serviço (força ICP, estado,
--    sessão externa, certificado/evidência, erro).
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
);
CREATE INDEX IF NOT EXISTS idx_dw_service_intents_account
    ON dw_service_signature_intents(account_id, status);

-- 4) Workspace do recurso criado (documento/assinatura).
ALTER TABLE dw_service_requests
    ADD COLUMN IF NOT EXISTS workspace_ref VARCHAR(128);
