# Contratos por modelo — catálogo versionado (frente C, 11/12/2026)

Porta de entrada do ecossistema: o cliente escolhe o perfil, preenche o
modelo, gera a minuta em PDF, guarda no DocWallet e envia para assinatura.
Públicos múltiplos, sem spam: a sugestão do produto irmão aparece uma vez,
na tela de sucesso (`cross_sell`).

## O que já existia (reaproveitado, não duplicado)

- `app.py`: `CONTRACT_TEMPLATES` (8 tipos genéricos), `generate_contract_content`,
  `POST /api/contracts/create`, `GET /api/contracts/templates`,
  `POST /api/contracts/<id>/save-as-document` (salva `.txt`).
- Assistente WhatsApp (`dw_whatsapp_assistant.py`): cria contrato pelo mesmo
  `generate_contract_content`.
- PR backend #1 (NexOffice): catálogo/criação server-to-server reusando
  `create_contract` + `save_contract_as_document` — não tocado aqui.
- Assinatura eletrônica `POST /api/signatures/request` e ICP-Brasil
  `POST /api/signatures/<id>/icp/prepare` — reusadas como próximo passo.

## O que este módulo adiciona (`dw_contract_templates.py`, arquivo novo)

- Catálogo **versionado** (`CATALOG_VERSION`, `version` por modelo) com 7
  modelos por perfil: prestação de serviços (empresa), honorários
  advocatícios (advogado), locação residencial (imóvel),
  NDA/confidencialidade (empresa), consentimento de clínica **administrativo**
  (sem prontuário/diagnóstico), síndico/prestador de condomínio e
  proposta com aceite (autônomo/prestadora).
- Schema de campos por modelo (obrigatório, tipo, tamanho, opções) e
  validação server-side: obrigatório, dinheiro > 0, data válida,
  término ≥ início, select fechado, campo desconhecido rejeitado,
  caracteres de controle removidos, teto de tamanho.
- Renderização de texto + **PDF A4 formatado** sem dependência nova
  (mesmo espírito do `build_text_pdf` do ICP), com escape de `(`, `)` e `\`.
- Persistência nas tabelas existentes: linha em `contracts` + `Document`
  PDF (`doc_type=contract`, `category=contracts`) no workspace do usuário —
  entra na busca/pendências/vencimento já existentes.
- Auditoria LGPD: só `template_id`, versão e hash; nunca valores preenchidos.

## Rotas novas

| Rota | Auth | O que faz |
|---|---|---|
| `GET /api/contracts/catalog?profile=` | não | catálogo + campos + disclaimer + cross-sell |
| `POST /api/contracts/preview` | sim | valida e devolve a minuta, sem gravar |
| `POST /api/contracts/generate` | sim | grava contrato + PDF Document, devolve próximo passo de assinatura |
| `GET /api/contracts/<id>/document.pdf` | sim (dono) | PDF formatado do contrato guardado |

Flag: `DOCWALLET_CONTRACT_TEMPLATES_ENABLED` — **OFF por padrão** (só o
nome — nenhum valor novo em produção neste PR). Sem a env = `true`, toda
rota deste módulo responde 503. As cláusulas foram completadas e aprovadas
por Henrique em 11/12/2026 (seção abaixo), mas isso **não liga a flag**:
ligar é operação separada, depois de merge/rebase, deploy e teste ponta a
ponta gerar→guardar→assinar.

## Fiação (FEITA na rodada 2, nesta branch)

Em `app.py`, junto aos outros blocos `BEGIN_DW_*_INSTALL`, antes do
`if __name__ == "__main__":`:

```python
# BEGIN_DW_CONTRACT_TEMPLATES_INSTALL
from dw_contract_templates import install_contract_templates as _dw_install_contract_templates
_dw_install_contract_templates(app, db, Contract, Document, require_auth, error_response, audit, UPLOAD_DIR, document_to_dict)
# END_DW_CONTRACT_TEMPLATES_INSTALL
```

> Rodada 2: bloco acima aplicado em `app.py` (depois do
> `BEGIN_DW_NEXOFFICE_UPLOAD_INSTALL`, antes do `__main__`), com a flag
> OFF por padrão. Conflito provável no merge com a PR #41 (frente A), que
> insere o `BEGIN_DW_TININDO_INSTALL` no mesmo ponto do `app.py`:
> resolução é manter os DOIS blocos, em qualquer ordem (installers
> independentes). Ordem sugerida: mergear #41 → rebase desta branch →
> manter ambos → só então avaliar ligar a flag (após revisão das
> cláusulas).

## Dependência da frente A (assinar o PDF real)

Hoje a assinatura ICP regenera um PDF de texto a partir de
`contract_content` (`dw_icp_signature.build_text_pdf`) — não assina os
bytes do PDF enviado/gerado. Este módulo já guarda o PDF gerado como
`Document` e devolve `signature_next_step` apontando para as rotas atuais;
quando a frente A entregar "assinar os bytes do PDF", o fluxo passa a
enviar esse `Document` sem mudar catálogo/validação/UI. Nada da frente A
foi duplicado aqui.

## Copy jurídica

Todo modelo e toda minuta carregam: "Minuta gerada a partir de modelo do
DocWallet, para revisão das partes. Não é parecer jurídico e não garante
validade para o seu caso concreto…". Sem promessa de validade, sem
"substitui cartório/advogado".

## Testes

`python3 -m unittest discover -s tests -p 'test_contract_templates.py' -v`
— 21 testes puros (os 11 anteriores, com CPF/CNPJ sintéticos na base, +
10 da rodada de cláusulas: versões, cláusulas comuns nos 7, foro, atraso
só onde há pagamento com padrão/editável/teto, documento
obrigatório×recomendado e formato, padrões opcionais, cautelas de locação
e de clínica). Não executam `app.py` nem tocam banco/rede.

## Rodada de cláusulas (11/12/2026) — catálogo `2026-12-11.2`, modelos v2

Cláusulas completadas e aprovadas por Henrique em 11/12/2026; **minutas
padrão sem revisão jurídica externa** e sem promessa de validade. Flag
segue OFF (acima). Lacunas comuns do checklist (§4) fechadas assim:

- **Foro (todos):** comarca do **domicílio da parte demandada** — fórmula
  equilibrada que não privilegia quem gera a minuta nem a Parte A e segue a
  lógica geral de competência —, ressalvada competência legal inderrogável
  ou foro legalmente competente diverso; as partes podem trocar por foro
  específico antes de assinar. **Locação:** comarca da situação do imóvel
  (prova/vistoria locais), com a mesma ressalva.
- **Atraso (só onde há pagamento** — prestação, honorários, locação,
  síndico, proposta; fora NDA e clínica administrativa): multa moratória
  **2%** + juros **1% ao mês** proporcionais + correção monetária pelo
  índice oficial aplicável. São campos novos (`late_fee_percent`,
  `late_interest_percent_month`, tipo `percent`) com esse padrão editável
  no formulário; validador limita multa a 10% e juros a 2% ao mês.
- **LGPD curta (todos; clínica tem cláusula própria, abaixo):**
  finalidade de celebração/execução, base de execução do contrato e
  procedimentos preliminares, mínimo necessário, acesso restrito,
  compartilhamento só quando necessário à execução ou exigido por
  lei/autoridade, retenção pelo prazo do cumprimento + obrigações legais +
  exercício de direitos, eliminação/anonimização quando cabível e direitos
  do titular pelos canais combinados.
- **Testemunhas:** fecho com 2 linhas opcionais (nome e CPF), sem campo
  novo no formulário.
- **CPF/CNPJ:** obrigatório nas duas partes em prestação, honorários,
  locação e síndico; obrigatório só para a clínica no termo de clínica
  (paciente recomendado); recomendado nas duas partes em NDA e proposta
  (porta de entrada, sem barreira desproporcional). Validador confere só o
  formato (11 ou 14 dígitos, sem dígitos repetidos) — não consulta cadastro
  oficial. O front dinâmico mostra `*`/`(recomendado)` a partir do schema.
- **Padrões editáveis** também corrigem opcionais que renderizavam "não
  informado" no meio da cláusula: aviso prévio de rescisão 30 dias
  (prestação), êxito "não pactuados neste instrumento", referência do caso,
  reajuste da locação etc. Campo vazio com `default` usa o padrão; o schema
  expõe `default` para o front exibir a dica.

**Locação (cautela redobrada):** encargos com campo editável e padrão
(utilidades + condomínio ordinário pelo locatário; extraordinário + IPTU
pelo locador, salvo pacto expresso no campo), vistoria de entrada/saída com
laudo e fotos (campo editável com padrão, divergências em 5 dias),
benfeitorias com autorização prévia escrita e indenização/retenção
conforme a lei e o acordo, prazo/renovação/denúncia/retomada/desocupação
remetidos genericamente à Lei do Inquilinato (Lei nº 8.245/1991, sem citar
artigo), multa de devolução antecipada proporcional ao período restante
quando cabível, caução com valor/dados em campo próprio, teto legal
aplicável citado genericamente, restituição com dedução só de débitos
comprovados e vedação de mais de uma modalidade de garantia, sublocação/
cessão só com autorização escrita e atraso sobre aluguel/encargos.

**Clínica (dado sensível):** cláusula LGPD própria — dado de saúde como
sensível, consentimento livre e destacado como base da comunicação
administrativa autorizada, bases próprias para prestação do serviço de
saúde/obrigação legal/tutela da saúde, compartilhamento restrito (equipe,
operadora/plano, laboratórios/prestadores, autoridade), sem venda de dados,
retenção pelos prazos legais/regulatórios de guarda aplicáveis, direitos do
titular e revogação com efeitos futuros. Campos novos de responsável legal
(nome/vínculo + CPF recomendado) e cláusula de menor/incapaz: assinatura do
responsável, declaração de poderes, comprovação se solicitada e melhor
interesse do menor.

**Riscos restantes (não resolvidos nesta rodada):** sem revisão jurídica
externa; NDA segue unilateral e sem penalidade; honorários sem
despesas/custas/sigilo/substabelecimento estruturados; síndico sem
documentos do prestador/SLA; proposta sem cancelamento pós-aceite/revisões;
locação sem regras detalhadas por faixa de prazo (a minuta remete à lei);
testemunhas são linhas no documento — o fluxo de assinatura eletrônica
atual não coleta assinatura das testemunhas. Merge/rebase pós-#41, deploy,
flags e teste ponta a ponta continuam passos separados.
