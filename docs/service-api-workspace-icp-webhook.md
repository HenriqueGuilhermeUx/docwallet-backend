# API de serviço — workspace, ICP real e webhook (rodada 3, 11/12/2026)

Complementa `docs/tinindo-backend.md` §4. Flag continua
`DOCWALLET_SERVICE_API_ENABLED=false` por padrão (404, nenhuma tabela
criada). Nada aqui liga cron, flag ou chave — é o manual p/ quando o
Henrique mandar ligar, produto a produto.

## 1. Quota por workspace

`POST /api/service/v1/documents` e `POST /api/service/v1/signatures`
(também `/contracts` e `/usage/events`) aceitam:

```json
{
  "workspace_ref": "clinica-123",
  "workspace_limits": {"documents": 100, "electronic_signatures": 20,
                       "icp_signatures": 5}
}
```

- `workspace_ref`: opcional mas recomendado; string estável **sem PII**,
  máx. 128 chars, só `[A-Za-z0-9._:-]` (e-mail/CPF/telefone são
  recusados com 400). É o id do workspace/cliente final no produto.
- `workspace_limits`: opcional; inteiros `>= 0` por métrica. O produto é
  confiável via API key e deriva os limites no servidor dele (plano do
  cliente final). Exige `workspace_ref` (senão 400). Métrica fora do
  contrato = 400. O enforcement usa o limite **do payload daquela
  escrita**; o último limite informado fica guardado só p/ exibição no
  GET usage.
- Medição: conta+mês (`dw_service_usage`, como antes) **e**
  workspace+mês (`dw_service_workspace_usage`: documentos criados,
  eletrônicas, ICP). Com `workspace_ref` e sem limite p/ a métrica,
  mede o workspace e só a conta impõe teto. Sem `workspace_ref`,
  comportamento idêntico ao anterior (só agregado da conta).
- Estouro de workspace **ou** conta = `402`:

```json
{"success": false, "error": "...", "code": "service_quota",
 "scope": "workspace", "metric": "icp_signatures", "kind": "icp",
 "limit": 5, "used": 5, "workspace_ref": "clinica-123",
 "period": "2026-12",
 "quota": {"kind": "icp", "metric": "icp_signatures", "scope": "workspace",
           "limit": 5, "used": 5, "workspace_ref": "clinica-123",
           "period": "2026-12"}}
```

  Se os dois estourariam, `scope` é `workspace` (mais específico).
  ⚠️ Mudança de formato vs. rodada 2: `limit` no topo virou **inteiro**
  (contrato novo); o objeto antigo `{kind, limit, used}` continua em
  `quota` p/ clientes antigos não quebrarem.
- Uso: `GET /api/service/v1/usage?workspace_ref=X&period=YYYY-MM`
  devolve `scope:"workspace"`, `usage` do workspace (chaves do contrato
  `documents/electronic_signatures/icp_signatures` + internas
  `signatures/icp/whatsapp`), `workspace_limits` (último informado),
  `accountUsage` e `quotas` da conta. Sem `workspace_ref`: agregado da
  conta como antes (`period` opcional escolhe o mês). `period`
  inválido = 400.
- Migration aditiva/idempotente:
  `sql/20261211_service_workspace_icp.sql` (código também cria
  preguiçosamente com a flag ligada).

## 2. ICP real no service (`signature_mode: "icp"`)

- Exige `pdf_base64`: sem PDF = **422** `code:"icp_pdf_required"`;
  PDF inválido = 422 `icp_pdf_invalid`. Quota não é consumida nesses
  casos. Texto/`content` nunca vira ICP.
- Com PDF: guarda os bytes originais (caminho PDF-real da #41,
  `dw_pdf_signing`) e **já cria a sessão Lacuna Rest PKI (PAdES) sobre
  os bytes originais** p/ cada parte. Resposta 201 com
  `signature.status:"awaiting_external_signature"` e
  `signature.icp.sessions[]` (`externalSessionId`, `redirectUrl`).
- Intenção/estado persistidos em `dw_service_signature_intents`
  (mode, workspace, provider, sessão, certificado/evidência quando
  disponíveis, erro). `GET /api/service/v1/signatures/<id>` devolve
  `mode`, `workspace_ref`, `intentStatus`, `icp.sessions[]` com
  certificado/validação e `icp.certificate`.
- Falha explícita, **sem fallback**: Lacuna não configurada/recusando =
  **502** `code:"icp_provider_failed"` com o id da assinatura (status
  consultável, `intentStatus:"failed"`), quota ICP devolvida se nenhuma
  sessão foi criada, e o aceite eletrônico da parte é bloqueado com
  **409** `icp_required`. Retry: nova chamada (idempotency-key pode ser
  reusada) ou a parte retoma em `/sign/<code>/icp/start`, que p/ pedido
  ICP de serviço também exige PDF real + provedor e não consome a
  franquia do dono de novo (quota é da conta/workspace).
- Conclusão: sincronização da sessão Lacuna (retorno em
  `/sign/<code>/icp/status` ou job de webhooks, §3) marca parte
  `icp_brasil_qualified`, grava certificado/evidência e só então o
  pedido conclui. Assinatura qualificada só existe nesse ponto.
- **SNCR fora de escopo**: nenhuma integração SNCR neste backend; o
  caminho qualificado é só Lacuna Rest PKI/PAdES. Se SNCR entrar um
  dia, é frente nova com contrato próprio.
- Envs (só nomes): `ICP_SIGNATURE_ENABLED`, `ICP_SIGNATURE_PROVIDER`,
  `ICP_SIGNATURE_PROVIDER_BASE_URL`, `ICP_SIGNATURE_API_KEY`,
  `ICP_SIGNATURE_SECURITY_CONTEXT_ID`, `DOCWALLET_PUBLIC_URL`. Sem
  elas, ICP de serviço falha 502 explícito (não degrada).

## 3. Webhook `signature.completed`: retry, dedupe, reenvio

Conferido e mantido: HMAC `X-DocWallet-Signature: t=,v1=` +
`X-DocWallet-Event-Id`, retry com backoff 1m/5m/25m/2h/12h e depois
`dead` (6ª falha). Rodada 3 adicionou:

- **Só conclusão real**: em pedido ICP, webhook só enfileira com todas
  as partes `icp_brasil_qualified` **e** sessão Lacuna `completed` por
  parte. Payload ganha `signature.mode`, `signature.workspace_ref` e,
  no ICP, `signature.icp.sessions[]` com certificado.
- **Dedupe no emissor**: `event_id` determinístico
  `signature.completed:<request_id>`, `UNIQUE(account_id, event_id)`,
  pré-checagem no enqueue e claim atômico `pending -> sending` na
  entrega (dois jobs não entregam a mesma linha). Receptor deve
  dedupar por `eventId` mesmo assim (reenvio manual reusa o mesmo id).
- **Sync ICP no job**: antes de enfileirar, o job sincroniza sessões
  Lacuna pendentes de pedidos de serviço (signatário pode concluir sem
  voltar à tela).

### Comando / cron (documentado, NÃO ligado)

Rodada normal (enfileira + entrega):

```bash
flask service-webhooks            # --limit N p/ mudar o lote (default 50)
```

Reenvio manual (mesma linha, mesmo `event_id`, `attempts` zerado):

```bash
flask service-webhooks --requeue-dead                    # todas as dead
flask service-webhooks --requeue-event signature.completed:<request_id>
flask service-webhooks --requeue-stuck                   # sending travado (crash)
```

Cron sugerido quando ligar (Render Cron Job, a cada 5 min, mesmo
ambiente/envs do web service — **não criado por este código**):

```bash
flask service-webhooks
```

Com a flag desligada o comando imprime `{"enabled": false, ...}` e não
envia nada. Pré-requisitos p/ ligar: flag on, master key setada
(`DOCWALLET_SERVICE_WEBHOOK_MASTER_KEY`), conta/chave por produto com
`webhook_url` https e receptor verificando HMAC + dedupando `eventId`.
