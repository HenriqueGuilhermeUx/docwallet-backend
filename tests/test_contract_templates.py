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
    "party_b_name": "Prestadora Sintética LTDA",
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


class FlagTest(unittest.TestCase):
    def test_flag_off_by_default_until_clauses_approved(self):
        # Rodada 2: sem a env, desligado; só "true" explícito liga.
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
