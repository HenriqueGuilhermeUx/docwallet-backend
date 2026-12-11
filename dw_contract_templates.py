"""DocWallet — catálogo versionado de modelos de contrato (frente C).

Reaproveita o motor existente: o contrato gerado vira uma linha em
``contracts`` (mesma tabela de ``generate_contract_content``/WhatsApp) e,
opcionalmente, um ``Document`` PDF no workspace do usuário. Assinatura
continua nas rotas existentes (``POST /api/signatures/request`` eletrônica e
``POST /api/signatures/<id>/icp/prepare`` ICP-Brasil); este módulo NÃO cria
um segundo motor de assinatura nem duplica a assinatura do PDF real
(frente A) — ele entrega título + conteúdo + PDF gerado para essas rotas.

Copy jurídica honesta: todo modelo é uma minuta para revisão das partes,
não é parecer jurídico e não promete validade/enforceability. Cláusulas
completadas e aprovadas por Henrique em 11/12/2026 (foro, atraso, LGPD,
testemunhas, identificação e cautelas de locação/clínica) — minutas padrão
sem revisão jurídica externa. A flag continua OFF por padrão; ligar é
operação separada, fora desta rodada.

LGPD: só os campos do modelo são coletados; auditoria registra apenas
template_id/versão/hash — nunca valores preenchidos.
"""

import datetime as dt
import hashlib
import os
import re
import textwrap
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CATALOG_VERSION = "2026-12-11.2"
DISCLAIMER = (
    "Minuta gerada a partir de modelo do DocWallet, para revisão das partes. "
    "Não é parecer jurídico e não garante validade para o seu caso concreto; "
    "em situações relevantes, revise com profissional habilitado antes de assinar."
)

# Cross-sell discreto pós-geração, por perfil escolhido pelo cliente.
# Sem spam: é só uma sugestão exibida uma vez na tela de sucesso.
CROSS_SELL = {
    "advogado": {
        "product": "NexJud",
        "text": "Você gera contratos de honorários aqui. No NexJud, acompanha o processo com IA preditiva.",
    },
    "clinica": {
        "product": "MyDataMed",
        "text": "Documentos administrativos organizados aqui. No MyDataMed, a rotina da clínica e dos profissionais.",
    },
    "sindico": {
        "product": "SindCopilot",
        "text": "Contratos do condomínio guardados aqui. No SindCopilot, o dia a dia da gestão condominial.",
    },
    "empresa": {
        "product": "Modo / SmartBots",
        "text": "Contrato pronto e guardado. Modo ajuda a divulgar e SmartBots atende no WhatsApp.",
    },
    "autonomo": {
        "product": "Modo / SmartBots",
        "text": "Proposta aceita e guardada. Modo ajuda a divulgar e SmartBots atende no WhatsApp.",
    },
    "imovel": {
        "product": "DocWallet",
        "text": "Guarde também vistoria, recibos e comprovantes do imóvel no mesmo lugar, com aviso de vencimento.",
    },
}


def _f(key, label, type="text", required=True, max_length=240, placeholder="",
       help="", options=None, default=None):
    field = {
        "key": key,
        "label": label,
        "type": type,
        "required": required,
        "max_length": max_length,
        "placeholder": placeholder,
        "help": help,
    }
    if options:
        field["options"] = options
    if default is not None:
        # Padrão da minuta: campo vazio usa este valor (editável no formulário).
        field["default"] = default
    return field


_DOC_HELP_REQUIRED = "Identificação da parte neste modelo. Só conferimos o formato (11 ou 14 dígitos)."
_DOC_HELP_RECOMMENDED = ("Recomendado para identificar a parte. Só conferimos o formato "
                         "(11 ou 14 dígitos); deixe vazio apenas se não tiver o documento.")


def _parties(a_document_required, b_document_required):
    """Partes com CPF/CNPJ obrigatório ou recomendado, conforme o modelo.

    Obrigatório onde a identificação é central para cobrança/execução
    (prestação, honorários, locação, síndico); recomendado onde exigir
    criaria barreira desproporcional na porta de entrada (NDA preliminar,
    consentimento administrativo de clínica, proposta de autônomo).
    """
    def doc(key, label, required):
        suffix = "" if required else " (recomendado)"
        return _f(key, f"{label} — CPF/CNPJ{suffix}", required=required, max_length=32,
                  help=_DOC_HELP_REQUIRED if required else _DOC_HELP_RECOMMENDED)

    return [
        _f("party_a_name", "Parte A — nome completo ou razão social", placeholder="Ex.: Maria Silva"),
        doc("party_a_document", "Parte A", a_document_required),
        _f("party_b_name", "Parte B — nome completo ou razão social", placeholder="Ex.: Empresa Exemplo LTDA"),
        doc("party_b_document", "Parte B", b_document_required),
        _f("city", "Cidade de assinatura", placeholder="Ex.: Santos/SP"),
    ]


# Campos de atraso: padrão moderado da minuta, editável antes de gerar.
_LATE_FIELDS = [
    _f("late_fee_percent", "Multa por atraso (%)", type="percent", required=False,
       max_length=8, placeholder="Padrão: 2", default="2",
       help="Padrão da minuta: 2%. Ajuste se as partes combinarem outro percentual."),
    _f("late_interest_percent_month", "Juros de mora (% ao mês)", type="percent",
       required=False, max_length=8, placeholder="Padrão: 1", default="1",
       help="Padrão da minuta: 1% ao mês, proporcional aos dias de atraso."),
]

# Cláusulas comuns (rodada de cláusulas, aprovada por Henrique em 11/12/2026).
_CLAUSE_ATRASO = (
    "DO ATRASO NO PAGAMENTO",
    "Em caso de atraso no pagamento de qualquer valor devido por este instrumento, "
    "incidirão, sobre o valor vencido: multa moratória de {late_fee_percent}%, juros "
    "moratórios de {late_interest_percent_month}% ao mês, proporcionais aos dias de "
    "atraso, e correção monetária pelo índice oficial aplicável, desde o vencimento "
    "até o efetivo pagamento, sem prejuízo da cobrança do valor principal. Os "
    "percentuais são o padrão desta minuta e podem ser ajustados pelas partes antes "
    "da assinatura.",
)
_CLAUSE_LGPD = (
    "DA PROTEÇÃO DE DADOS (LGPD)",
    "Os dados pessoais trocados para este instrumento serão tratados apenas para "
    "viabilizar sua celebração, execução e cumprimento, com base na execução do "
    "contrato e nos procedimentos preliminares a pedido do titular, limitados ao "
    "necessário e com acesso restrito às pessoas envolvidas. O compartilhamento "
    "ocorrerá somente quando necessário à execução (por exemplo, assinatura, "
    "pagamento e prestadores envolvidos) ou exigido por lei/autoridade competente. "
    "Os dados serão mantidos pelo prazo necessário ao cumprimento deste instrumento "
    "e de obrigações legais, bem como ao exercício regular de direitos, e depois "
    "eliminados ou anonimizados quando cabível. O titular pode solicitar às partes, "
    "pelos canais combinados, acesso, correção e demais direitos previstos na LGPD, "
    "observadas as hipóteses legais de conservação.",
)
# Foro equilibrado: domicílio da parte demandada não privilegia quem gera a
# minuta nem a Parte A; segue a lógica geral de competência e preserva foro
# legalmente inderrogável. Locação usa a comarca da situação do imóvel
# (prova/vistoria locais), com a mesma ressalva.
_CLAUSE_FORO = (
    "DO FORO",
    "Fica eleito o foro da comarca do domicílio da parte demandada para dirimir "
    "controvérsias decorrentes deste instrumento, ressalvadas as hipóteses de "
    "competência legal inderrogável ou de foro legalmente competente diverso. Antes "
    "da assinatura, as partes podem substituir esta cláusula por foro específico que "
    "combinarem expressamente.",
)
_CLAUSE_FORO_LOCACAO = (
    "DO FORO",
    "Fica eleito o foro da comarca da situação do imóvel para dirimir controvérsias "
    "decorrentes desta locação, ressalvadas as hipóteses de competência legal "
    "inderrogável ou de foro legalmente competente diverso. Antes da assinatura, as "
    "partes podem substituir esta cláusula por foro específico que combinarem "
    "expressamente, observado o que a lei permitir.",
)
_TERM = [
    _f("start_date", "Data de início", type="date"),
    _f("end_date", "Data de término / vencimento", type="date"),
]

TEMPLATES: List[Dict[str, Any]] = [
    {
        "id": "prestacao-servicos",
        "version": 2,
        "title": "Contrato de Prestação de Serviços",
        "profile": "empresa",
        "profile_label": "Empresa / prestadora",
        "description": "Escopo, valor, pagamento e prazo entre contratante e prestador.",
        "party_a_role": "CONTRATANTE",
        "party_b_role": "CONTRATADO(A)",
        "summary_field": "scope",
        "fields": _parties(True, True) + [
            _f("scope", "Serviços contratados (escopo)", type="textarea", max_length=3000),
            _f("amount", "Valor total (R$)", type="money"),
            _f("payment_terms", "Forma e prazos de pagamento", type="textarea", max_length=1000),
        ] + _LATE_FIELDS + _TERM + [
            _f("termination_notice_days", "Aviso prévio para rescisão (dias)", type="integer",
               required=False, placeholder="Padrão: 30", default="30",
               help="Padrão da minuta: 30 dias. Ajuste se combinarem outro prazo."),
        ],
        "clauses": [
            ("DO OBJETO", "O(A) CONTRATADO(A) prestará ao(à) CONTRATANTE os seguintes serviços: {scope}"),
            ("DO VALOR E DO PAGAMENTO", "Pelos serviços, o(a) CONTRATANTE pagará {amount}, nas seguintes condições: {payment_terms}"),
            _CLAUSE_ATRASO,
            ("DO PRAZO", "Este contrato vigora de {start_date} a {end_date}, podendo ser renovado por acordo escrito entre as partes."),
            ("DA RESCISÃO", "Qualquer parte pode rescindir mediante aviso prévio de {termination_notice_days} dias, sem prejuízo do pagamento pelos serviços já prestados."),
            ("DAS OBRIGAÇÕES", "As partes atuarão com boa-fé, fornecendo as informações necessárias e cumprindo os prazos combinados."),
            _CLAUSE_LGPD,
            _CLAUSE_FORO,
        ],
    },
    {
        "id": "honorarios-advocaticios",
        "version": 2,
        "title": "Contrato de Honorários Advocatícios",
        "profile": "advogado",
        "profile_label": "Advogado(a) / escritório",
        "description": "Honorários, escopo da atuação e condições de pagamento com o cliente.",
        "party_a_role": "CLIENTE",
        "party_b_role": "ADVOGADO(A) / ESCRITÓRIO",
        "summary_field": "scope",
        "fields": _parties(True, True) + [
            _f("scope", "Objeto da atuação (área, demanda, limites)", type="textarea", max_length=3000,
               help="Descreva o que está incluído e o que não está. Evite dados sensíveis desnecessários."),
            _f("case_reference", "Referência do caso/processo (opcional)", required=False,
               default="não informada"),
            _f("amount", "Honorários fixos (R$)", type="money"),
            _f("payment_terms", "Forma e prazos de pagamento", type="textarea", max_length=1000),
            _f("success_fee", "Honorários de êxito, se houver (opcional)", required=False,
               max_length=500, default="não pactuados neste instrumento"),
        ] + _LATE_FIELDS + _TERM,
        "clauses": [
            ("DO OBJETO", "O(A) ADVOGADO(A)/ESCRITÓRIO prestará serviços jurídicos consistentes em: {scope} Referência indicada pelas partes: {case_reference}."),
            ("DOS HONORÁRIOS", "O(A) CLIENTE pagará honorários fixos de {amount}, nas seguintes condições: {payment_terms} Honorários de êxito pactuados: {success_fee}."),
            _CLAUSE_ATRASO,
            ("DA VIGÊNCIA", "Este contrato vigora de {start_date} a {end_date}, ou até a conclusão do objeto, o que ocorrer primeiro, salvo acordo diverso por escrito."),
            ("DA COLABORAÇÃO", "O(A) CLIENTE fornecerá documentos e informações verdadeiros e tempestivos; o(a) ADVOGADO(A) manterá o cliente informado sobre o andamento, nos canais combinados."),
            ("DA RESCISÃO", "A rescisão antecipada não afasta o pagamento pelos serviços já prestados nem os honorários proporcionais cabíveis."),
            _CLAUSE_LGPD,
            _CLAUSE_FORO,
        ],
    },
    {
        "id": "locacao-residencial",
        "version": 2,
        "title": "Contrato de Locação Residencial",
        "profile": "imovel",
        "profile_label": "Locação / imóvel",
        "description": "Aluguel, prazo, garantia e responsabilidades de locador e locatário.",
        "party_a_role": "LOCADOR(A)",
        "party_b_role": "LOCATÁRIO(A)",
        "summary_field": "property_address",
        "fields": _parties(True, True) + [
            _f("property_address", "Endereço do imóvel", max_length=400),
            _f("amount", "Aluguel mensal (R$)", type="money"),
            _f("due_day", "Dia de vencimento do aluguel (1–28)", type="integer"),
            _f("guarantee", "Garantia", type="select",
               options=["caução", "fiador", "seguro-fiança", "sem garantia pactuada"]),
            _f("guarantee_details", "Valor da caução ou dados da garantia (se houver)",
               required=False, max_length=300,
               placeholder="Ex.: caução de R$ 4.000,00 / fiador: nome e CPF",
               default="não informado — preencher se houver garantia",
               help="Se a garantia for caução em dinheiro, informe o valor; ele deve respeitar o teto legal aplicável."),
            _f("charges_terms", "Encargos: quem paga o quê (IPTU, condomínio, utilidades)",
               type="textarea", required=False, max_length=1000,
               default=("utilidades de consumo (água, energia, gás e internet) e despesas "
                        "ordinárias de condomínio pelo(a) LOCATÁRIO(A) durante a locação; "
                        "despesas extraordinárias de condomínio e IPTU pelo(a) LOCADOR(A), "
                        "salvo pacto expresso diverso registrado neste campo"),
               help="Padrão da minuta já vem preenchido se deixar vazio. Edite para refletir o combinado."),
            _f("inspection_terms", "Vistoria de entrada e saída", type="textarea",
               required=False, max_length=1000,
               default=("laudo de vistoria com fotos, assinado pelas partes na entrada e na "
                        "saída, anexado a este contrato; divergências devem ser comunicadas "
                        "por escrito em até 5 dias do recebimento das chaves"),
               help="Padrão da minuta já vem preenchido se deixar vazio. Guarde o laudo junto ao contrato."),
            _f("adjustment", "Reajuste anual (índice combinado)", required=False, max_length=120,
               placeholder="Ex.: IPCA", default="índice oficial aplicável, na forma da lei"),
        ] + _LATE_FIELDS + _TERM,
        "clauses": [
            ("DO OBJETO", "O(A) LOCADOR(A) loca ao(à) LOCATÁRIO(A), para fins residenciais, o imóvel situado em {property_address}. A sublocação, a cessão ou o empréstimo do imóvel, total ou parcial, dependem de autorização prévia e escrita do(a) LOCADOR(A)."),
            ("DO ALUGUEL E DO REAJUSTE", "O aluguel mensal é de {amount}, com vencimento no dia {due_day} de cada mês. Reajuste anual combinado: {adjustment}, na periodicidade e forma permitidas pela lei."),
            ("DOS ENCARGOS", "Encargos pactuados: {charges_terms}. Cada parte pagará os encargos que lhe couberem nos respectivos vencimentos e apresentará os comprovantes quando solicitados."),
            ("DO PRAZO, DA RENOVAÇÃO E DA DENÚNCIA", "A locação vigora de {start_date} a {end_date}. Renovação, prorrogação, denúncia, retomada, desocupação e demais efeitos do término do prazo observarão a Lei do Inquilinato (Lei nº 8.245/1991) e o que as partes pactuarem por escrito, sem que esta minuta substitua as regras legais aplicáveis ao prazo escolhido. Na devolução antecipada pelo(a) LOCATÁRIO(A), eventual multa será proporcional ao período restante do contrato, quando cabível nos termos da lei e do pactuado."),
            ("DA GARANTIA", "Garantia pactuada entre as partes: {guarantee}. Detalhes informados: {guarantee_details}. Se a garantia for caução em dinheiro, o valor não poderá exceder o teto legal aplicável e será restituído ao término da locação, após a entrega das chaves e a verificação do imóvel, deduzidos apenas débitos comprovados de aluguel, encargos e danos, com a correção prevista em lei. É vedada a exigência de mais de uma modalidade de garantia para a mesma locação, nos termos da lei."),
            ("DA VISTORIA E DA CONSERVAÇÃO", "Vistoria pactuada: {inspection_terms}. O(A) LOCATÁRIO(A) conservará o imóvel, comunicará com brevidade danos e necessidades de reparo de responsabilidade do(a) LOCADOR(A) e o devolverá nas condições recebidas, ressalvado o desgaste natural de uso, com a entrega de todas as chaves e acessórios recebidos."),
            ("DAS BENFEITORIAS", "Benfeitorias e alterações no imóvel dependem de autorização prévia e escrita do(a) LOCADOR(A), ressalvadas as necessárias e urgentes para conservar o imóvel, que devem ser comunicadas de imediato. Indenização, retenção ou incorporação das benfeitorias ao imóvel observarão a Lei do Inquilinato e o acordo escrito das partes; benfeitorias meramente voluptuárias não geram, por si só, direito a indenização."),
            _CLAUSE_ATRASO,
            _CLAUSE_LGPD,
            _CLAUSE_FORO_LOCACAO,
        ],
    },
    {
        "id": "nda-confidencialidade",
        "version": 2,
        "title": "Acordo de Confidencialidade (NDA)",
        "profile": "empresa",
        "profile_label": "Empresa / parceria",
        "description": "Proteção de informações compartilhadas entre as partes por prazo definido.",
        "party_a_role": "PARTE DIVULGADORA",
        "party_b_role": "PARTE RECEPTORA",
        "summary_field": "purpose",
        "fields": _parties(False, False) + [
            _f("purpose", "Finalidade do compartilhamento", type="textarea", max_length=2000),
            _f("confidentiality_months", "Prazo de confidencialidade (meses)", type="integer"),
        ] + _TERM,
        "clauses": [
            ("DA FINALIDADE", "As informações serão compartilhadas exclusivamente para: {purpose}"),
            ("DO SIGILO", "A PARTE RECEPTORA não divulgará as informações confidenciais a terceiros, nem as usará fora da finalidade acima, sem autorização escrita da PARTE DIVULGADORA."),
            ("DO PRAZO", "O dever de confidencialidade vigora de {start_date} a {end_date} e permanece por {confidentiality_months} meses após o término, salvo acordo diverso."),
            ("DAS EXCEÇÕES", "Não são confidenciais informações públicas sem culpa da receptora, já conhecidas por ela, ou cuja divulgação seja exigida por lei ou ordem competente."),
            ("DA DEVOLUÇÃO", "Ao término, a PARTE RECEPTORA devolverá ou eliminará as informações recebidas, quando solicitado."),
            _CLAUSE_LGPD,
            _CLAUSE_FORO,
        ],
    },
    {
        "id": "consentimento-clinica-administrativo",
        "version": 2,
        "title": "Termo de Consentimento — Clínica (administrativo)",
        "profile": "clinica",
        "profile_label": "Clínica / consultório",
        "description": "Consentimento administrativo e de comunicação. Não substitui prontuário nem consentimento clínico específico.",
        "party_a_role": "CLÍNICA / PROFISSIONAL",
        "party_b_role": "PACIENTE / RESPONSÁVEL",
        "summary_field": "administrative_purpose",
        "fields": _parties(True, False) + [
            _f("administrative_purpose", "Finalidade administrativa do termo", type="textarea", max_length=2000,
               help="Ex.: comunicação de agendamentos, envio de documentos e cobranças. Não inclua diagnóstico ou prontuário."),
            _f("communication_channels", "Canais autorizados de contato", max_length=300,
               placeholder="Ex.: WhatsApp e e-mail informados no cadastro"),
            _f("legal_guardian", "Responsável legal, se paciente menor ou incapaz (nome e vínculo)",
               required=False, max_length=300,
               placeholder="Ex.: Maria Silva, mãe",
               default="não aplicável — paciente assina por si",
               help="Preencha quando quem assina é responsável por menor ou incapaz."),
            _f("legal_guardian_document", "Responsável legal — CPF (se houver responsável)",
               required=False, max_length=32,
               help="Recomendado quando há responsável legal. Só conferimos o formato (11 ou 14 dígitos)."),
        ] + _TERM,
        "clauses": [
            ("DA FINALIDADE ADMINISTRATIVA", "Este termo trata apenas de: {administrative_purpose} Não substitui prontuário, anamnese ou consentimento clínico específico para procedimentos."),
            ("DA COMUNICAÇÃO", "O(A) PACIENTE/RESPONSÁVEL autoriza contato pelos canais: {communication_channels}, para fins administrativos relacionados ao atendimento."),
            ("DOS DADOS PESSOAIS E SENSÍVEIS (LGPD)", "Dados de saúde são dados pessoais sensíveis e serão tratados com cautela redobrada, apenas para as finalidades deste termo e da prestação do serviço, com acesso restrito à equipe envolvida e medidas de segurança proporcionais. Para a comunicação administrativa aqui autorizada, a base legal é o consentimento do(a) PACIENTE/RESPONSÁVEL, manifestado neste termo de forma livre e destacada; tratamentos indispensáveis à prestação do serviço de saúde, ao cumprimento de obrigação legal/regulatória ou à tutela da saúde observarão as bases legais próprias previstas na LGPD, sem depender deste consentimento. O compartilhamento ocorrerá somente quando necessário ao atendimento ou à administração dele (por exemplo, equipe envolvida, operadora/plano, laboratórios e prestadores), quando autorizado ou quando exigido por lei/autoridade competente; os dados não serão vendidos. Os dados serão mantidos pelo prazo necessário às finalidades e aos prazos legais/regulatórios de guarda de documentos de saúde aplicáveis, e depois eliminados ou anonimizados quando cabível. O(A) PACIENTE/RESPONSÁVEL pode solicitar à clínica, pelos canais combinados, acesso, correção e demais direitos previstos na LGPD, observadas as hipóteses legais de conservação."),
            ("DO RESPONSÁVEL LEGAL", "Responsável legal indicado: {legal_guardian}, CPF/CNPJ {legal_guardian_document}. Se o(a) paciente for menor ou incapaz, este termo deve ser assinado por seu responsável legal, que declara ter poderes para representá-lo(a) para as finalidades administrativas aqui descritas e se compromete a apresentar comprovação se a clínica solicitar. O tratamento de dados do menor observará seu melhor interesse."),
            ("DA VIGÊNCIA E REVOGAÇÃO", "Este consentimento vigora de {start_date} a {end_date} e pode ser revogado a qualquer tempo por comunicação à clínica, com efeitos para o futuro, sem prejuízo dos tratamentos já realizados com base nele e das conservações exigidas por lei."),
            _CLAUSE_FORO,
        ],
    },
    {
        "id": "sindico-prestador-condominio",
        "version": 2,
        "title": "Contrato de Prestação de Serviços ao Condomínio",
        "profile": "sindico",
        "profile_label": "Síndico / condomínio",
        "description": "Serviço recorrente ou pontual contratado pelo condomínio, com vencimento acompanhável.",
        "party_a_role": "CONDOMÍNIO",
        "party_b_role": "PRESTADOR(A)",
        "summary_field": "scope",
        "fields": _parties(True, True) + [
            _f("condominium_name", "Nome do condomínio", max_length=300),
            _f("scope", "Serviços contratados", type="textarea", max_length=3000),
            _f("amount", "Valor (R$)", type="money"),
            _f("periodicity", "Periodicidade", type="select",
               options=["mensal", "por serviço executado", "único"]),
            _f("payment_terms", "Forma e prazos de pagamento", type="textarea", max_length=1000),
        ] + _LATE_FIELDS + _TERM,
        "clauses": [
            ("DO OBJETO", "O(A) PRESTADOR(A) executará para o condomínio {condominium_name} os seguintes serviços: {scope}"),
            ("DO VALOR", "O valor pactuado é de {amount}, periodicidade {periodicity}, nas seguintes condições: {payment_terms}"),
            _CLAUSE_ATRASO,
            ("DO PRAZO", "Este contrato vigora de {start_date} a {end_date}, podendo ser renovado por acordo escrito, observada a aprovação condominial quando exigida."),
            ("DAS OBRIGAÇÕES", "O(A) PRESTADOR(A) executará os serviços com diligência e comunicará intercorrências ao síndico/administradora; o CONDOMÍNIO fornecerá acesso e informações necessários."),
            ("DA RESCISÃO", "A rescisão antecipada deve ser comunicada por escrito, sem prejuízo do pagamento pelos serviços já executados."),
            _CLAUSE_LGPD,
            _CLAUSE_FORO,
        ],
    },
    {
        "id": "proposta-autonomo-prestadora",
        "version": 2,
        "title": "Proposta Comercial com Aceite",
        "profile": "autonomo",
        "profile_label": "Autônomo / prestadora",
        "description": "Proposta com escopo, valor, prazo de entrega e validade para aceite do cliente.",
        "party_a_role": "CLIENTE",
        "party_b_role": "PRESTADOR(A)",
        "summary_field": "scope",
        "fields": _parties(False, False) + [
            _f("scope", "Escopo da proposta (entregas incluídas)", type="textarea", max_length=3000),
            _f("amount", "Valor total (R$)", type="money"),
            _f("payment_terms", "Forma e prazos de pagamento", type="textarea", max_length=1000),
            _f("delivery_deadline", "Prazo de entrega após o aceite", max_length=200,
               placeholder="Ex.: 15 dias úteis"),
            _f("validity_days", "Validade da proposta (dias)", type="integer"),
        ] + _LATE_FIELDS + _TERM,
        "clauses": [
            ("DA PROPOSTA", "O(A) PRESTADOR(A) propõe ao(à) CLIENTE: {scope}"),
            ("DO VALOR", "O valor total é de {amount}, nas seguintes condições: {payment_terms}"),
            _CLAUSE_ATRASO,
            ("DA ENTREGA", "Prazo de entrega após o aceite: {delivery_deadline}. Período previsto de execução: de {start_date} a {end_date}."),
            ("DA VALIDADE E DO ACEITE", "Esta proposta vale por {validity_days} dias. A assinatura/aceite do(a) CLIENTE transforma esta proposta em contrato entre as partes, nos termos aqui descritos."),
            ("DO ESCOPO", "Itens não descritos no escopo serão orçados separadamente, mediante acordo escrito."),
            _CLAUSE_LGPD,
            _CLAUSE_FORO,
        ],
    },
]

_BY_ID = {t["id"]: t for t in TEMPLATES}
PROFILES = sorted({t["profile"] for t in TEMPLATES})
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class ContractTemplateError(ValueError):
    """Erro de validação com campos, seguro para devolver ao cliente."""

    def __init__(self, message, fields=None):
        super().__init__(message)
        self.fields = fields or {}


def get_template(template_id: str) -> Dict[str, Any]:
    template = _BY_ID.get((template_id or "").strip())
    if not template:
        raise ContractTemplateError("Modelo de contrato não encontrado.")
    return template


def catalog(profile: Optional[str] = None) -> List[Dict[str, Any]]:
    items = TEMPLATES
    if profile:
        items = [t for t in items if t["profile"] == profile.strip().lower()]
    return [
        {
            "id": t["id"],
            "version": t["version"],
            "catalog_version": CATALOG_VERSION,
            "title": t["title"],
            "profile": t["profile"],
            "profile_label": t["profile_label"],
            "description": t["description"],
            "party_a_role": t["party_a_role"],
            "party_b_role": t["party_b_role"],
            "fields": t["fields"],
            "disclaimer": DISCLAIMER,
            "cross_sell": CROSS_SELL.get(t["profile"]),
        }
        for t in items
    ]


def _clean_text(value: Any, max_length: int) -> str:
    text = _CONTROL.sub("", str(value)).strip()
    text = re.sub(r"[ \t]+", " ", text)
    if len(text) > max_length:
        raise ContractTemplateError(f"Campo excede {max_length} caracteres.")
    return text


def _format_money(value: Any) -> str:
    raw = str(value).strip().replace("R$", "").strip()
    # Aceita 1500, 1500.50 e 1.500,50
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        raise ContractTemplateError("Valor monetário inválido.")
    if amount <= 0 or amount > Decimal("999999999.99"):
        raise ContractTemplateError("Valor monetário fora do intervalo permitido.")
    formatted = f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {formatted}"


def _format_date(value: Any) -> Tuple[str, dt.date]:
    try:
        parsed = dt.date.fromisoformat(str(value).strip())
    except ValueError:
        raise ContractTemplateError("Data inválida; use AAAA-MM-DD.")
    return parsed.strftime("%d/%m/%Y"), parsed


_PERCENT_CAPS = {"late_fee_percent": Decimal("10"),
                 "late_interest_percent_month": Decimal("2")}
_DOCUMENT_KEYS = {"party_a_document", "party_b_document", "legal_guardian_document"}


def _format_percent(key: str, value: Any) -> str:
    raw = str(value).strip().replace("%", "").strip()
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    try:
        number = Decimal(raw)
    except InvalidOperation:
        raise ContractTemplateError("Percentual inválido.")
    cap = _PERCENT_CAPS.get(key, Decimal("100"))
    if number < 0 or number > cap:
        raise ContractTemplateError(
            f"Percentual fora do intervalo permitido (0 a {cap}%).")
    text = format(number.normalize(), "f") if number else "0"
    return text.replace(".", ",")


def _validate_document(value: str) -> str:
    # Só formato: 11 (CPF) ou 14 (CNPJ) dígitos, sem conferir cadastro oficial.
    if re.search(r"[^\d.\-/ ]", value):
        raise ContractTemplateError("CPF/CNPJ deve conter apenas números e pontuação.")
    digits = re.sub(r"\D", "", value)
    if len(digits) not in (11, 14) or len(set(digits)) == 1:
        raise ContractTemplateError("CPF/CNPJ deve ter 11 ou 14 dígitos.")
    return value


def validate_fields(template: Dict[str, Any], raw: Any) -> Dict[str, str]:
    """Valida e formata os campos. Retorna só strings prontas p/ renderizar."""
    if not isinstance(raw, dict):
        raise ContractTemplateError("Campos do modelo são obrigatórios.")
    known = {f["key"] for f in template["fields"]}
    unknown = sorted(set(raw) - known)
    if unknown:
        # Não ecoar valores; só os nomes de campo desconhecidos.
        raise ContractTemplateError("Campos não reconhecidos para este modelo.",
                                    {k: "campo não reconhecido" for k in unknown})
    errors: Dict[str, str] = {}
    values: Dict[str, str] = {}
    parsed_dates: Dict[str, dt.date] = {}
    for field in template["fields"]:
        key = field["key"]
        value = raw.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            if field["required"]:
                errors[key] = "campo obrigatório"
                continue
            if "default" not in field:
                values[key] = "não informado"
                continue
            value = field["default"]  # padrão editável da minuta
        try:
            if field["type"] == "percent":
                values[key] = _format_percent(key, value)
            elif field["type"] == "money":
                values[key] = _format_money(value)
            elif field["type"] == "date":
                values[key], parsed_dates[key] = _format_date(value)
            elif field["type"] == "integer":
                number = int(str(value).strip())
                if number < 0 or number > 3650:
                    raise ContractTemplateError("Número fora do intervalo permitido.")
                if key == "due_day" and not 1 <= number <= 28:
                    raise ContractTemplateError("Dia de vencimento deve ser de 1 a 28.")
                values[key] = str(number)
            elif field["type"] == "select":
                choice = _clean_text(value, field["max_length"])
                if choice not in field.get("options", []):
                    raise ContractTemplateError("Opção inválida para este campo.")
                values[key] = choice
            else:
                values[key] = _clean_text(value, field["max_length"])
                if key in _DOCUMENT_KEYS:
                    values[key] = _validate_document(values[key])
        except ContractTemplateError as exc:
            errors[key] = str(exc)
    if "start_date" in parsed_dates and "end_date" in parsed_dates:
        if parsed_dates["end_date"] < parsed_dates["start_date"]:
            errors["end_date"] = "término anterior ao início"
    if errors:
        raise ContractTemplateError("Revise os campos destacados.", errors)
    return values


def render_text(template: Dict[str, Any], values: Dict[str, str],
                today: Optional[dt.date] = None) -> str:
    today = today or dt.date.today()
    def party(role, name_key, doc_key):
        doc = values.get(doc_key, "não informado")
        suffix = f", CPF/CNPJ {doc}" if doc != "não informado" else ""
        return f"{role}: {values[name_key]}{suffix}"

    lines = [
        template["title"].upper(),
        "",
        party(template["party_a_role"], "party_a_name", "party_a_document"),
        party(template["party_b_role"], "party_b_name", "party_b_document"),
        "",
    ]
    for index, (heading, body) in enumerate(template["clauses"], start=1):
        lines.append(f"CLÁUSULA {index}ª — {heading}")
        lines.append(body.format_map(values))
        lines.append("")
    lines += [
        f"{values['city']}, {today.strftime('%d/%m/%Y')}.",
        "",
        "ASSINATURAS",
        "",
        "______________________________",
        f"{values['party_a_name']} ({template['party_a_role']})",
        "",
        "______________________________",
        f"{values['party_b_name']} ({template['party_b_role']})",
        "",
        "TESTEMUNHAS (opcionais)",
        "",
        "______________________________",
        "Testemunha 1 — nome e CPF:",
        "",
        "______________________________",
        "Testemunha 2 — nome e CPF:",
        "",
        f"Modelo DocWallet: {template['id']} v{template['version']} (catálogo {CATALOG_VERSION}).",
        DISCLAIMER,
    ]
    return "\n".join(lines)


def build_contract(template_id: str, raw_fields: Any,
                   today: Optional[dt.date] = None) -> Dict[str, Any]:
    template = get_template(template_id)
    values = validate_fields(template, raw_fields)
    content = render_text(template, values, today=today)
    return {
        "template_id": template["id"],
        "template_version": template["version"],
        "catalog_version": CATALOG_VERSION,
        "profile": template["profile"],
        "title": template["title"],
        "party_a": values["party_a_name"],
        "party_b": values["party_b_name"],
        "summary": values.get(template["summary_field"], "")[:2000],
        "content": content,
        "content_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "disclaimer": DISCLAIMER,
        "cross_sell": CROSS_SELL.get(template["profile"]),
        # Próximo passo nas rotas EXISTENTES (sem segundo motor):
        "signature_next_step": {
            "electronic": "POST /api/signatures/request com title + contract_content + parties",
            "icp": "depois de criar a solicitação: POST /api/signatures/<request_id>/icp/prepare",
            "note": "Assinatura ICP hoje regenera PDF de texto (frente A: assinar o PDF real). "
                    "O PDF gerado aqui fica guardado como Document para essa transição.",
        },
    }


# ---------------------------------------------------------------- PDF ------
def _escape_pdf_text(line: str) -> bytes:
    raw = line.encode("cp1252", errors="replace")
    return raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def render_pdf(title: str, content: str) -> bytes:
    """PDF A4 formatado, sem dependência nova (mesmo espírito de dw_icp_signature)."""
    wrapped: List[Tuple[str, bool]] = []  # (linha, negrito/título)
    for raw_line in content.split("\n"):
        line = raw_line.strip()
        if not line:
            wrapped.append(("", False))
            continue
        bold = line.isupper() and len(line) > 3
        for chunk in textwrap.wrap(line, width=92, break_long_words=True,
                                   break_on_hyphens=False) or [""]:
            wrapped.append((chunk, bold))
    page_lines = 48
    pages = [wrapped[i:i + page_lines] for i in range(0, len(wrapped), page_lines)] or [[(title, True)]]

    objects: Dict[int, bytes] = {1: b"<< /Type /Catalog /Pages 2 0 R >>"}
    objects[3] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"
    objects[4] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>"
    page_objs: List[int] = []
    next_obj = 5
    for page_no, page in enumerate(pages, start=1):
        page_obj, content_obj = next_obj, next_obj + 1
        next_obj += 2
        page_objs.append(page_obj)
        parts = [b"BT", b"48 800 Td", b"14 TL"]
        for line, bold in page:
            font = b"/F2 10 Tf" if bold else b"/F1 10 Tf"
            parts.append(font)
            parts.append(b"(" + _escape_pdf_text(line) + b") Tj")
            parts.append(b"T*")
        parts.append(b"ET")
        footer = f"DocWallet — minuta para revisão das partes · página {page_no} de {len(pages)}"
        parts += [b"BT", b"/F1 7.5 Tf", b"48 28 Td",
                  b"(" + _escape_pdf_text(footer) + b") Tj", b"ET"]
        stream = b"\n".join(parts)
        objects[content_obj] = (b"<< /Length " + str(len(stream)).encode() +
                                b" >>\nstream\n" + stream + b"\nendstream")
        objects[page_obj] = (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            b"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents " +
            str(content_obj).encode() + b" 0 R >>")
    kids = b" ".join(f"{n} 0 R".encode() for n in page_objs)
    objects[2] = b"<< /Type /Pages /Kids [ " + kids + b" ] /Count " + str(len(page_objs)).encode() + b" >>"

    max_obj = max(objects)
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0] * (max_obj + 1)
    for num in range(1, max_obj + 1):
        offsets[num] = len(out)
        out += f"{num} 0 obj\n".encode() + objects[num] + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {max_obj + 1}\n0000000000 65535 f \n".encode()
    for num in range(1, max_obj + 1):
        out += f"{offsets[num]:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {max_obj + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    return bytes(out)


# ------------------------------------------------------------- rotas -------
def contract_templates_enabled() -> bool:
    """Flag dos modelos de contrato: OFF por padrão.

    Cláusulas completadas e aprovadas por Henrique em 11/12/2026, como
    minutas padrão sem revisão jurídica externa. A aprovação das cláusulas
    NÃO liga a flag: ligar = setar DOCWALLET_CONTRACT_TEMPLATES_ENABLED=true
    no ambiente, em operação separada (merge/rebase, deploy e teste ponta a
    ponta antes). Sem a env, toda rota deste módulo responde 503.
    """
    return os.environ.get(
        "DOCWALLET_CONTRACT_TEMPLATES_ENABLED", "false").lower() == "true"


def install_contract_templates(app, db, Contract, Document, require_auth,
                               error_response, audit, upload_dir,
                               document_to_dict=None):
    """Instala as rotas novas. Kill-switch: DOCWALLET_CONTRACT_TEMPLATES_ENABLED.

    Fiação em app.py (edição mínima, documentada no PR):
        from dw_contract_templates import install_contract_templates
        install_contract_templates(app, db, Contract, Document, require_auth,
                                   error_response, audit, UPLOAD_DIR, document_to_dict)
    """
    import io

    from flask import jsonify, request, send_file

    enabled = contract_templates_enabled

    def guard():
        if not enabled():
            return error_response("Modelos de contrato temporariamente indisponíveis.", 503)
        return None

    @app.get("/api/contracts/catalog")
    def contract_catalog():
        blocked = guard()
        if blocked:
            return blocked
        return jsonify({"success": True, "catalog_version": CATALOG_VERSION,
                        "profiles": PROFILES, "templates": catalog(request.args.get("profile"))})

    @app.post("/api/contracts/preview")
    @require_auth
    def contract_preview():
        blocked = guard()
        if blocked:
            return blocked
        data = request.get_json(silent=True) or {}
        try:
            built = build_contract(data.get("template_id") or "", data.get("fields"))
        except ContractTemplateError as exc:
            return error_response(str(exc), 422, {"fields": exc.fields})
        return jsonify({"success": True, "preview": built})

    @app.post("/api/contracts/generate")
    @require_auth
    def contract_generate():
        blocked = guard()
        if blocked:
            return blocked
        data = request.get_json(silent=True) or {}
        try:
            built = build_contract(data.get("template_id") or "", data.get("fields"))
        except ContractTemplateError as exc:
            return error_response(str(exc), 422, {"fields": exc.fields})

        contract = Contract(
            user_id=request.user.id,
            contract_type=built["template_id"],
            title=built["title"],
            party_a=built["party_a"][:255],
            party_b=built["party_b"][:255],
            description=built["summary"] or built["title"],
            content=built["content"],
            content_hash=built["content_hash"],
        )
        db.session.add(contract)
        db.session.commit()

        document_payload = None
        if data.get("save_document", True):
            pdf = render_pdf(built["title"], built["content"])
            user_dir = Path(upload_dir) / request.user.id
            user_dir.mkdir(parents=True, exist_ok=True)
            stored = f"contract-{contract.id}.pdf"
            path = user_dir / stored
            path.write_bytes(pdf)
            document = Document(
                user_id=request.user.id,
                name=built["title"],
                original_filename=f"{built['title']}.pdf",
                stored_filename=stored,
                file_path=str(path),
                file_type="application/pdf",
                file_size=len(pdf),
                file_hash=hashlib.sha256(pdf).hexdigest(),
                doc_type="contract",
                category="contracts",
            )
            db.session.add(document)
            db.session.commit()
            document_payload = document_to_dict(document) if document_to_dict else {"id": document.id}

        # Auditoria sem conteúdo/valores preenchidos (LGPD).
        audit("contract.generate.template", request.user.id, "contract", contract.id, {
            "template_id": built["template_id"],
            "template_version": built["template_version"],
            "content_hash": built["content_hash"],
        })
        return jsonify({
            "success": True,
            "contract": {"id": contract.id, "title": contract.title,
                         "contract_type": contract.contract_type,
                         "content_hash": contract.content_hash, "status": contract.status},
            "document": document_payload,
            "content": built["content"],
            "disclaimer": built["disclaimer"],
            "cross_sell": built["cross_sell"],
            "signature_next_step": built["signature_next_step"],
            "pdf_url": f"/api/contracts/{contract.id}/document.pdf",
        }), 201

    @app.get("/api/contracts/<contract_id>/document.pdf")
    @require_auth
    def contract_document_pdf(contract_id):
        blocked = guard()
        if blocked:
            return blocked
        contract = Contract.query.filter_by(id=contract_id, user_id=request.user.id).first()
        if not contract:
            return error_response("Contrato não encontrado.", 404)
        pdf = render_pdf(contract.title, contract.content)
        return send_file(io.BytesIO(pdf), mimetype="application/pdf",
                         as_attachment=True, download_name=f"contrato-{contract.id}.pdf")
