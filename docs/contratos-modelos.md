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

Flag: `DOCWALLET_CONTRACT_TEMPLATES_ENABLED` — **OFF por padrão** (rodada 2;
só o nome — nenhum valor novo em produção neste PR). Sem a env = `true`,
toda rota deste módulo responde 503. Só ligar depois de o Henrique
revisar/aprovar as cláusulas dos 7 modelos (**minutas, ainda NÃO
aprovadas**).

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
— 10 testes puros (catálogo, 7 modelos gerando texto/hash/PDF, formatação
R$/data, obrigatórios, campo desconhecido sem ecoar valor, dinheiro/data/
select/prazo inválidos, escape no PDF, controle/tamanho, clínica só
administrativo). Não executam `app.py` nem tocam banco/rede.
