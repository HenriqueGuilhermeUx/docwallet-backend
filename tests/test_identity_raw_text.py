"""Documentos de identidade/saúde nunca guardam o texto do OCR."""
from pathlib import Path

src = (Path(__file__).resolve().parents[1] / "dw_intelligence.py").read_text(encoding="utf-8")

assert 'NO_RAW_TEXT_TYPES = {"IDENTITY", "MEDICAL_DOCUMENT"}' in src
assert "raw_text=stored_raw_text(result)" in src
assert 'if STORE_RAW else compact(result.get("rawText")' not in src, "linha antiga de gravação ainda existe"
# a função é chamada só no ponto de gravação e verifica o tipo antes de olhar o env
fn = src[src.index("def stored_raw_text"):src.index("DOCUMENT_TYPES = {")]
assert fn.index("NO_RAW_TEXT_TYPES") < fn.index("STORE_RAW")
print("ok identity raw text")
