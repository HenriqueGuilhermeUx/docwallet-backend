"""Testes puros do catálogo de modelos (sem Flask, sem banco, sem rede).

Rodar: python3 -m unittest tests.test_contract_templates -v
(dados 100% sintéticos)
"""
import datetime as dt
import hashlib
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dw_contract_templates import (  # noqa: E402
    DISCLAIMER,
    ContractTemplateError,
    build_contract,
    catalog,
    contract_templates_enabled,
    render_pdf,
)

TODAY = dt.date(2026, 12, 11)

BASE = {
    "party_a_name": "Cliente Sintético",
    "party_a_document": "123.456.789-10",
    "party_b_name": "Prestadora Sintética LTDA",
    "party_b_document": "12.345.678/0001-90",
    "city": "Santos/SP",
    "start_date": "2026-12-15",
    "end_date": "2027-12-14",
}

CASES = {
    "prestacao-servicos": {**BASE, "scope": "Consultoria mensal", "amount": "1.500,50",
                           "payment_terms": "Pix em 10 dias"},
    "honorarios-advocaticios": {**BASE, "scope": "Defesa em demanda cível",
                                "amount": 5000, "payment_terms": "3 parcelas"},
    "locacao-residencial": {**BASE, "property_address": "Rua Exemplo, 100",
                            "amount": "2000", "due_day": 10, "guarantee": "caução"},
    "nda-confidencialidade": {**BASE, "purpose": "Avaliar parceria",
                              "confidentiality_months": 24},
    "consentimento-clinica-administrativo": {
        **BASE, "administrative_purpose": "Agendamentos e cobranças",
        "communication_channels": "WhatsApp e e-mail do cadastro"},
    "sindico-prestador-condominio": {
        **BASE, "condominium_name": "Condomínio Exemplo", "scope": "Manutenção de portões",
        "amount": "900", "periodicity": "mensal", "payment_terms": "Pix dia 5"},
    "proposta-autonomo-prestadora": {
        **BASE, "scope": "Identidade visual completa", "amount": "2500",
        "payment_terms": "50% na entrada", "delivery_deadline": "15 dias úteis",
        "validity_days": 15},
}


class CatalogTest(unittest.TestCase):
    def test_seven_templates_with_profiles_and_cross_sell(self):
        items = catalog()
        self.assertEqual(len(items), 7)
        profiles = {i["profile"] for i in items}
        self.assertTrue({"advogado", "clinica", "sindico", "autonomo", "empresa"} <= profiles)
        for item in items:
            self.assertEqual(item["disclaimer"], DISCLAIMER)
            self.assertTrue(item["fields"])
            self.assertTrue(item["cross_sell"]["product"])

    def test_filter_by_profile(self):
        self.assertEqual([i["id"] for i in catalog("advogado")], ["honorarios-advocaticios"])


class BuildTest(unittest.TestCase):
    def test_each_template_generates_content_hash_and_pdf(self):
        for template_id, fields in CASES.items():
            with self.subTest(template_id=template_id):
                built = build_contract(template_id, fields, today=TODAY)
                self.assertIn("CLÁUSULA 1ª", built["content"])
                self.assertIn(DISCLAIMER, built["content"])
                self.assertIn("11/12/2026", built["content"])
                self.assertEqual(
                    built["content_hash"],
                    hashlib.sha256(built["content"].encode("utf-8")).hexdigest())
                pdf = render_pdf(built["title"], built["content"])
                self.assertTrue(pdf.startswith(b"%PDF-1.4"))
                self.assertIn(b"%%EOF", pdf)
                self.assertGreater(len(pdf), 800)

    def test_money_and_date_formatting_pt_br(self):
        built = build_contract("prestacao-servicos", CASES["prestacao-servicos"], today=TODAY)
        self.assertIn("R$ 1.500,50", built["content"])
        self.assertIn("15/12/2026", built["content"])

    def test_required_field_missing(self):
        fields = dict(CASES["nda-confidencialidade"])
        del fields["purpose"]
        with self.assertRaises(ContractTemplateError) as ctx:
            build_contract("nda-confidencialidade", fields, today=TODAY)
        self.assertIn("purpose", ctx.exception.fields)

    def test_unknown_field_rejected_without_echoing_value(self):
        fields = {**CASES["nda-confidencialidade"], "senha": "segredo-sintetico"}
        with self.assertRaises(ContractTemplateError) as ctx:
            build_contract("nda-confidencialidade", fields, today=TODAY)
        self.assertNotIn("segredo-sintetico", str(ctx.exception.fields))

    def test_invalid_money_date_select_and_term(self):
        bad = {**CASES["locacao-residencial"], "amount": "-5"}
        with self.assertRaises(ContractTemplateError):
            build_contract("locacao-residencial", bad, today=TODAY)
        bad = {**CASES["locacao-residencial"], "guarantee": "cheque"}
        with self.assertRaises(ContractTemplateError):
            build_contract("locacao-residencial", bad, today=TODAY)
        bad = {**CASES["locacao-residencial"], "due_day": 31}
        with self.assertRaises(ContractTemplateError):
            build_contract("locacao-residencial", bad, today=TODAY)
        bad = {**CASES["locacao-residencial"], "end_date": "2026-01-01"}
        with self.assertRaises(ContractTemplateError) as ctx:
            build_contract("locacao-residencial", bad, today=TODAY)
        self.assertIn("end_date", ctx.exception.fields)

    def test_pdf_escapes_parentheses_and_backslash(self):
        fields = {**CASES["prestacao-servicos"],
                  "scope": r"Serviço (urgente) \ teste ) ( fim"}
        built = build_contract("prestacao-servicos", fields, today=TODAY)
        pdf = render_pdf(built["title"], built["content"])
        self.assertIn(rb"\(urgente\)", pdf)
        self.assertIn(rb"\\", pdf)

    def test_control_chars_stripped_and_length_capped(self):
        fields = {**CASES["nda-confidencialidade"], "purpose": "Parceria\x00\x07 comercial"}
        built = build_contract("nda-confidencialidade", fields, today=TODAY)
        self.assertNotIn("\x00", built["content"])
        fields = {**CASES["nda-confidencialidade"], "purpose": "x" * 5000}
        with self.assertRaises(ContractTemplateError):
            build_contract("nda-confidencialidade", fields, today=TODAY)

    def test_clinic_template_is_administrative_only(self):
        built = build_contract("consentimento-clinica-administrativo",
                               CASES["consentimento-clinica-administrativo"], today=TODAY)
        self.assertIn("Não substitui prontuário", built["content"])


class ClausesTest(unittest.TestCase):
    """Rodada de cláusulas (aprovada por Henrique em 11/12/2026)."""

    def test_catalog_and_template_versions_bumped(self):
        for item in catalog():
            self.assertEqual(item["catalog_version"], "2026-12-11.2")
            self.assertEqual(item["version"], 2)

    def test_common_clauses_in_all_seven(self):
        for template_id, fields in CASES.items():
            with self.subTest(template_id=template_id):
                content = build_contract(template_id, fields, today=TODAY)["content"]
                self.assertIn("DO FORO", content)
                self.assertIn("competência legal inderrogável", content)
                self.assertIn("LGPD", content)
                self.assertIn("TESTEMUNHAS (opcionais)", content)
                self.assertIn("Testemunha 1", content)
                self.assertIn("Testemunha 2", content)

    def test_foro_formula_balanced_and_rental_variant(self):
        content = build_contract("prestacao-servicos",
                                 CASES["prestacao-servicos"], today=TODAY)["content"]
        self.assertIn("comarca do domicílio da parte demandada", content)
        content = build_contract("locacao-residencial",
                                 CASES["locacao-residencial"], today=TODAY)["content"]
        self.assertIn("comarca da situação do imóvel", content)

    def test_late_clause_only_where_there_is_payment_with_defaults(self):
        for template_id in ("prestacao-servicos", "honorarios-advocaticios",
                            "locacao-residencial", "sindico-prestador-condominio",
                            "proposta-autonomo-prestadora"):
            with self.subTest(template_id=template_id):
                content = build_contract(template_id, CASES[template_id],
                                         today=TODAY)["content"]
                self.assertIn("multa moratória de 2%", content)
                self.assertIn("juros moratórios de 1% ao mês", content)
                self.assertIn("correção monetária", content)
        for template_id in ("nda-confidencialidade",
                            "consentimento-clinica-administrativo"):
            with self.subTest(template_id=template_id):
                content = build_contract(template_id, CASES[template_id],
                                         today=TODAY)["content"]
                self.assertNotIn("multa moratória", content)

    def test_late_percents_editable_and_capped(self):
        fields = {**CASES["prestacao-servicos"], "late_fee_percent": "5",
                  "late_interest_percent_month": "0,5"}
        content = build_contract("prestacao-servicos", fields, today=TODAY)["content"]
        self.assertIn("multa moratória de 5%", content)
        self.assertIn("juros moratórios de 0,5% ao mês", content)
        for bad in ({"late_fee_percent": "50"}, {"late_interest_percent_month": "9"},
                    {"late_fee_percent": "abc"}):
            with self.assertRaises(ContractTemplateError):
                build_contract("prestacao-servicos",
                               {**CASES["prestacao-servicos"], **bad}, today=TODAY)

    def test_document_required_or_recommended_per_template(self):
        required = {"prestacao-servicos", "honorarios-advocaticios",
                    "locacao-residencial", "sindico-prestador-condominio"}
        for template_id, fields in CASES.items():
            with self.subTest(template_id=template_id):
                without_b = {k: v for k, v in fields.items()
                             if k != "party_b_document"}
                if template_id in required:
                    with self.assertRaises(ContractTemplateError) as ctx:
                        build_contract(template_id, without_b, today=TODAY)
                    self.assertIn("party_b_document", ctx.exception.fields)
                else:  # recomendado: gera sem, mas o catálogo recomenda
                    build_contract(template_id, without_b, today=TODAY)
        # Clínica: clínica obrigatória, paciente recomendado.
        fields = {k: v for k, v in CASES["consentimento-clinica-administrativo"].items()
                  if k != "party_a_document"}
        with self.assertRaises(ContractTemplateError):
            build_contract("consentimento-clinica-administrativo", fields, today=TODAY)

    def test_document_format_checked_when_provided(self):
        for bad_doc in ("123", "111.111.111-11", "abc.def.ghi-jk"):
            with self.assertRaises(ContractTemplateError):
                build_contract("nda-confidencialidade",
                               {**CASES["nda-confidencialidade"],
                                "party_a_document": bad_doc}, today=TODAY)

    def test_optional_defaults_render_instead_of_not_informed(self):
        content = build_contract("prestacao-servicos",
                                 CASES["prestacao-servicos"], today=TODAY)["content"]
        self.assertIn("aviso prévio de 30 dias", content)
        content = build_contract("honorarios-advocaticios",
                                 CASES["honorarios-advocaticios"], today=TODAY)["content"]
        self.assertIn("não pactuados neste instrumento", content)

    def test_rental_specific_cautions(self):
        content = build_contract("locacao-residencial",
                                 CASES["locacao-residencial"], today=TODAY)["content"]
        for expected in ("DOS ENCARGOS", "IPTU", "DA VISTORIA", "laudo de vistoria",
                         "DAS BENFEITORIAS", "teto legal aplicável",
                         "Lei do Inquilinato (Lei nº 8.245/1991)",
                         "proporcional ao período restante",
                         "mais de uma modalidade de garantia"):
            self.assertIn(expected, content)

    def test_clinic_sensitive_data_and_legal_guardian(self):
        fields = {**CASES["consentimento-clinica-administrativo"],
                  "legal_guardian": "Responsável Sintética, mãe",
                  "legal_guardian_document": "123.456.789-10"}
        content = build_contract("consentimento-clinica-administrativo",
                                 fields, today=TODAY)["content"]
        for expected in ("dados pessoais sensíveis", "base legal é o consentimento",
                         "compartilhamento", "prazos legais/regulatórios de guarda",
                         "menor ou incapaz", "Responsável Sintética, mãe",
                         "melhor interesse"):
            self.assertIn(expected, content)
        # Sem responsável informado, o padrão deixa claro que não se aplica.
        content = build_contract("consentimento-clinica-administrativo",
                                 CASES["consentimento-clinica-administrativo"],
                                 today=TODAY)["content"]
        self.assertIn("não aplicável — paciente assina por si", content)


class FlagTest(unittest.TestCase):
    def test_flag_off_by_default_even_after_clauses_approved(self):
        # Cláusulas aprovadas em 11/12 não ligam a flag: sem a env, desligado.
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(contract_templates_enabled())
        with patch.dict(os.environ,
                        {"DOCWALLET_CONTRACT_TEMPLATES_ENABLED": "true"}):
            self.assertTrue(contract_templates_enabled())
        with patch.dict(os.environ,
                        {"DOCWALLET_CONTRACT_TEMPLATES_ENABLED": "1"}):
            self.assertFalse(contract_templates_enabled())


if __name__ == "__main__":
    unittest.main()
