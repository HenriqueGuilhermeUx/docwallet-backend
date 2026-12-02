from pathlib import Path

source = Path('dw_signature_delivery.py').read_text(encoding='utf-8')

required = [
    "GUPSHUP_API_KEY",
    "GUPSHUP_SIGNATURE_TEMPLATE_ID",
    "GUPSHUP_SIGNATURE_FINAL_TEMPLATE_ID",
    "https://api.gupshup.io/wa/api/v1/msg",
    "https://api.gupshup.io/wa/api/v1/template/msg",
    "@app.post('/api/signatures/<request_id>/deliver-final')",
    "@app.get('/api/signatures/final-document/<token>.pdf')",
    "'delivery.whatsapp.sent'",
    "'delivery.whatsapp.final.sent'",
    "'share_link'",
]

for item in required:
    assert item in source, f'missing Gupshup delivery marker: {item}'

# Public final PDFs must remain short-lived and only be exposed after completion.
assert "max_age=7200" in source
assert "row['status'] != 'completed'" in source
assert "sp.status = 'signed'" in source

# Preserve the existing manual WhatsApp fallback when direct API delivery is unavailable.
assert "https://wa.me/" in source

print('Gupshup signature delivery smoke: OK')
