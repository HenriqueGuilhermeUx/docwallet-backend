# DocWallet "tinindo" — backend (frente A, 11/12/2026)

PR draft. Nada aqui mergeia, publica ou toca produção/env sem aval do
Henrique. Flags novas nascem desligadas, exceto o OCR (decisão: ligar).

## 1. OCR de foto em produção
- `Dockerfile` novo: python:3.11-slim + `tesseract-ocr` por+eng.
- `Pillow` entrou no `requirements.txt` (faltava; sem ele o OCR nem abria a imagem).
- `render.yaml`: runtime `docker` + `DOCUMENT_INTELLIGENCE_LOCAL_OCR=true`.
- Sem binário/Pillow, `dw_local_ocr` devolve "" e o boot não quebra
  (`ocr_status()` p/ diagnóstico).
- **PR #10 (PaddleOCR) não foi duplicada**: ela é de outubro, base antiga,
  dependência pesada isolada e produção desligada até validar
  memória/latência. O Tesseract já estava no main p/ imagem — faltava só
  o deploy. PaddleOCR continua sendo a candidata p/ PDF escaneado
  (hoje sem OCR), rebase + teste de memória antes de qualquer merge.

⚠️ Antes de sincronizar o blueprint no Render: confirmar que o disco
persistente continua montado em `/data` após trocar runtime python→docker.
Sem disco, uploads somem a cada deploy.

## 2. Alerta proativo de vencimento — DESLIGADO
- `dw_expiry_alerts.py`: job diário sobre `document_alert`, marcos
  30/7/3/1/0/-1 dias, dedupe alerta+canal+dia, dry-run.
- WhatsApp só por template aprovado (sem template, pula e registra;
  nunca texto livre proativo). E-mail via Resend.
- Ligar exige: aprovar template na Meta/Gupshup, setar
  `DOCWALLET_EXPIRY_WHATSAPP_TEMPLATE_ID`, `DOCWALLET_EXPIRY_ALERTS_ENABLED=true`
  e criar Render Cron Job diário rodando `python -m dw_expiry_alerts`
  (ou `flask expiry-alerts`). Testar antes com `--dry-run`.

## 3. Assinar o PDF real
- `POST /api/signatures/request-pdf` (multipart: file ou document_id,
  title, parties JSON). Bytes originais + SHA-256 em
  `dw_signature_source_documents`; `content_hash` do pedido = hash do PDF.
- ICP: Lacuna recebe os bytes originais (PAdES). Arquivo sumido/hash
  divergente = sessão falha, nunca cai p/ texto regenerado.
- Eletrônica: aceite vale sobre o hash do PDF;
  `GET /api/signatures/<id>/document-real.pdf` = original + página de
  evidências. Parte vê o original em `GET /api/sign/<code>/source.pdf`.
- Texto continua como fallback explícito (`sourcePdfKind=text_fallback`).

## 4. API de serviço do ecossistema — DESLIGADA
- `dw_service_api.py`, flag `DOCWALLET_SERVICE_API_ENABLED=false` (404 e
  nenhuma tabela criada enquanto desligada).
- Contas por produto, chaves `dwsk_...` com hash no banco, escopos,
  revogação; quotas/medição por plano de origem; idempotência por header.
- Webhook `signature.completed` assinado HMAC (segredo derivado de
  `DOCWALLET_SERVICE_WEBHOOK_MASTER_KEY`, nunca no banco), retry/backoff,
  job `flask service-webhooks` em cron.
- Endpoints e escopos no docstring do módulo.
- Rodada 3 (11/12): quota por workspace (`workspace_ref`/
  `workspace_limits`, 402 com scope/metric/limit/used/period), ICP real
  forçado no service (pdf obrigatório, Lacuna sobre bytes originais,
  sem fallback, SNCR fora) e webhook só de conclusão real com
  dedupe/reenvio manual. Detalhes e cron documentado (não ligado) em
  `docs/service-api-workspace-icp-webhook.md`; migration
  `sql/20261211_service_workspace_icp.sql`; testes
  `tests/test_service_workspace_icp.py`.

## 5. Reprecificação aprovada
| Plano (id) | Mês | Docs ativos | Usuários | ICP | WhatsApp |
|---|---|---|---|---|---|
| Autônomo (`pro`) | R$ 49,90 | 500 | 1 | 10 | 300 |
| Empresa (`team`) | R$ 99,90 | 2.000 | 5 (+R$ 14,90) | 25 novos / 40 grandfather | 1.500 |
| Empresa Plus (`plus`) | R$ 199,90 | 10.000 | 15 (+R$ 14,90) | 60 | 4.000 |
| Business | sob consulta | — | — | — | — |

Anual = 10× mensal. Pacotes: +10 ICP R$ 9,90, +1.000 docs R$ 19,90,
+20 eletrônicas R$ 19,90, +500 WhatsApp R$ 29,90. Ids legados `pro`/`team`
e códigos de pagamento antigos continuam válidos.
Grandfather: snapshot único na migration marca quem já assinava Empresa
com `icp_limit_override=40`; assinante novo cai nos 25 do catálogo.
Limitação conhecida: pacote de documentos soma capacidade sem expirar
sozinho (cobrança mensal do pacote ainda não é recorrente automática).

## Migration
`sql/20261211_tinindo_backend.sql` — aditiva/idempotente. O código cria
as estruturas de forma preguiçosa; rodar à mão é opcional/auditável.

## Envs novas (só nomes)
`DOCUMENT_INTELLIGENCE_LOCAL_OCR`, `DOCWALLET_EXPIRY_ALERTS_ENABLED`,
`DOCWALLET_EXPIRY_ALERT_MILESTONES`, `DOCWALLET_EXPIRY_WHATSAPP_TEMPLATE_ID`,
`DOCWALLET_ALERT_EMAIL_FROM`, `DOCWALLET_SERVICE_API_ENABLED`,
`DOCWALLET_SERVICE_WEBHOOK_MASTER_KEY`.
