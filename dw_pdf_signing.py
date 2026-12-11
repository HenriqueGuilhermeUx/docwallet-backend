"""Assinatura sobre o PDF REAL enviado (não texto regenerado).

Fluxo: upload de PDF -> guarda bytes originais + SHA-256 em
``dw_signature_source_documents`` (tabela aditiva) -> cria o pedido de
assinatura de sempre (``signature_requests``/``signature_parties``).

- ICP-Brasil: ``dw_icp_signature`` lê os bytes originais daqui e manda à
  Lacuna (PAdES sobre o arquivo). Se o arquivo sumir ou o hash não bater,
  a sessão ICP FALHA — nunca cai silenciosamente para texto regenerado.
- Eletrônica: o aceite existente vale sobre o hash do PDF (o
  ``contract_content`` é um marcador explícito com o SHA-256, e o
  ``content_hash`` do pedido é o hash do arquivo). O PDF final eletrônico
  é o original + página de evidências anexada (pypdf), sem re-renderizar
  o documento.
- Texto continua existindo como fallback explícito no fluxo antigo
  (``POST /api/signatures/request``), identificado como ``text_fallback``
  nos metadados da sessão ICP.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import secrets
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

MAX_PDF_BYTES = 25 * 1024 * 1024

SOURCE_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS dw_signature_source_documents (
    request_id VARCHAR(36) PRIMARY KEY,
    user_id VARCHAR(36) NOT NULL,
    document_id VARCHAR(36),
    filename VARCHAR(255) NOT NULL,
    sha256 VARCHAR(64) NOT NULL,
    size_bytes INTEGER NOT NULL,
    storage_path TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL
)
"""


def upload_root() -> Path:
    return Path(os.environ.get("UPLOAD_DIR") or "uploads")


def validate_pdf_bytes(data: bytes) -> str:
    """Devolve o SHA-256 ou levanta ValueError com mensagem p/ a pessoa."""
    if not data:
        raise ValueError("Arquivo PDF vazio.")
    if len(data) > MAX_PDF_BYTES:
        raise ValueError("PDF maior que 25 MB.")
    if not data[:1024].lstrip().startswith(b"%PDF-"):
        raise ValueError("O arquivo enviado não é um PDF válido.")
    return hashlib.sha256(data).hexdigest()


def placeholder_content(title: str, filename: str, sha256: str) -> str:
    return (
        f"[PDF enviado para assinatura: {filename}]\n"
        f"Título: {title}\n"
        f"SHA-256 do arquivo original: {sha256}\n"
        "A assinatura eletrônica/ICP-Brasil deste pedido vale sobre os bytes "
        "originais desse PDF (hash acima), não sobre este texto marcador."
    )


def ensure_source_table(db) -> None:
    from sqlalchemy import text
    db.session.execute(text(SOURCE_TABLE_DDL))
    db.session.commit()


def get_source(db, request_id: str) -> Optional[Dict[str, Any]]:
    """Linha da fonte ou None. Tabela ausente (pré-migration) = None."""
    from sqlalchemy import text
    try:
        row = db.session.execute(
            text("SELECT request_id, user_id, document_id, filename, sha256, "
                 "size_bytes, storage_path FROM dw_signature_source_documents "
                 "WHERE request_id = :r LIMIT 1"),
            {"r": request_id},
        ).mappings().first()
    except Exception:
        db.session.rollback()
        return None
    return dict(row) if row else None


def read_source_bytes(db, request_id: str) -> Optional[Tuple[bytes, Dict[str, Any]]]:
    """(bytes, fonte) verificando hash; None se não há fonte.

    Levanta ValueError se há fonte mas o arquivo sumiu ou o hash diverge:
    assinar outra coisa no lugar seria pior que falhar.
    """
    source = get_source(db, request_id)
    if not source:
        return None
    path = Path(source["storage_path"])
    if not path.is_file():
        raise ValueError("Arquivo PDF original não encontrado no armazenamento.")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != source["sha256"]:
        raise ValueError("Hash do PDF original não confere; assinatura bloqueada.")
    return data, source


def _clean_parties(parties) -> List[Dict[str, Any]]:
    created, seen = [], set()
    for item in parties or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        email = str(item.get("email") or "").strip().lower()
        phone = str(item.get("phone") or "").strip()[:80]
        key = (name.lower(), email, phone)
        if not name or key in seen:
            continue
        seen.add(key)
        created.append({"name": name[:180], "email": email[:180], "phone": phone or None})
    return created


def create_pdf_signature_request(db, user_id: str, title: str, pdf_bytes: bytes,
                                 filename: str, parties, document_id: Optional[str] = None,
                                 consume_plan: bool = True) -> Dict[str, Any]:
    """Cria pedido + partes + fonte. Devolve dict com ids/códigos.

    Não faz commit parcial: arquivo gravado antes, transação única depois;
    em erro, apaga o arquivo e faz rollback.
    """
    from sqlalchemy import text
    sha256 = validate_pdf_bytes(pdf_bytes)
    clean = _clean_parties(parties)
    if not clean:
        raise ValueError("Informe pelo menos uma parte para assinatura.")
    title = (title or "Documento para assinatura").strip()[:240]
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(filename or "documento.pdf").name)[:180] or "documento.pdf"
    if not safe_name.lower().endswith(".pdf"):
        safe_name += ".pdf"
    request_id = str(uuid.uuid4())
    dest_dir = upload_root() / str(user_id) / "signing"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{request_id}.pdf"
    dest.write_bytes(pdf_bytes)
    try:
        ensure_source_table(db)
        if consume_plan:
            import dw_plans
            dw_plans.consume(user_id, "signatures")
        now = dt.datetime.utcnow()
        db.session.execute(text(
            "INSERT INTO signature_requests (id, user_id, title, contract_content, "
            "content_hash, status, created_at) VALUES (:id, :u, :t, :c, :h, 'pending', :now)"
        ), {"id": request_id, "u": user_id, "t": title,
            "c": placeholder_content(title, safe_name, sha256), "h": sha256, "now": now})
        party_rows = []
        for party in clean:
            party_id, code = str(uuid.uuid4()), secrets.token_hex(20)
            db.session.execute(text(
                "INSERT INTO signature_parties (id, request_id, code, name, email, phone, status) "
                "VALUES (:id, :r, :code, :n, :e, :p, 'pending')"
            ), {"id": party_id, "r": request_id, "code": code,
                "n": party["name"], "e": party["email"], "p": party["phone"]})
            party_rows.append({"id": party_id, "code": code, **party, "url": "/sign/" + code})
        db.session.execute(text(
            "INSERT INTO dw_signature_source_documents (request_id, user_id, document_id, "
            "filename, sha256, size_bytes, storage_path, created_at) "
            "VALUES (:r, :u, :d, :f, :h, :s, :p, :now)"
        ), {"r": request_id, "u": user_id, "d": document_id, "f": safe_name,
            "h": sha256, "s": len(pdf_bytes), "p": str(dest), "now": now})
        db.session.execute(text(
            "INSERT INTO signature_events (id, request_id, party_id, event_type, payload, created_at) "
            "VALUES (:id, :r, NULL, 'request.created_from_pdf', :payload, :now)"
        ), {"id": str(uuid.uuid4()), "r": request_id, "now": now,
            "payload": json.dumps({"filename": safe_name, "sha256": sha256,
                                   "size_bytes": len(pdf_bytes), "parties": len(party_rows)})})
        db.session.commit()
    except Exception:
        db.session.rollback()
        try:
            dest.unlink(missing_ok=True)
        except Exception:
            pass
        raise
    return {"id": request_id, "title": title, "status": "pending",
            "source": {"kind": "uploaded_pdf", "filename": safe_name,
                       "sha256": sha256, "sizeBytes": len(pdf_bytes)},
            "parties": party_rows}


def append_evidence_page(pdf_bytes: bytes, evidence_text: str) -> bytes:
    """Original + página de evidências. Se o pypdf falhar, devolve o original."""
    try:
        import io
        from pypdf import PdfReader, PdfWriter
        from dw_icp_signature import build_text_pdf
        writer = PdfWriter()
        for page in PdfReader(io.BytesIO(pdf_bytes)).pages:
            writer.add_page(page)
        for page in PdfReader(io.BytesIO(build_text_pdf("Evidências DocWallet", evidence_text))).pages:
            writer.add_page(page)
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()
    except Exception:
        return pdf_bytes


def install_pdf_signing(app, db, auth_required, fail, log):
    from flask import jsonify, request, send_file
    from sqlalchemy import text
    import io

    with app.app_context():
        try:
            ensure_source_table(db)
        except Exception:
            db.session.rollback()

    @app.post("/api/signatures/request-pdf")
    @auth_required
    def create_signature_request_pdf():
        title = (request.form.get("title") or "").strip()
        try:
            parties = json.loads(request.form.get("parties") or "[]")
        except Exception:
            return fail("Campo parties deve ser JSON válido.", 400)
        document_id = (request.form.get("document_id") or "").strip() or None
        upload = request.files.get("file")
        if upload is not None:
            pdf_bytes, filename = upload.read(), upload.filename or "documento.pdf"
        elif document_id:
            row = db.session.execute(text(
                "SELECT file_path, original_filename FROM documents "
                "WHERE id = :id AND user_id = :u LIMIT 1"),
                {"id": document_id, "u": request.user.id}).mappings().first()
            if not row or not Path(row["file_path"]).is_file():
                return fail("Documento não encontrado.", 404)
            pdf_bytes = Path(row["file_path"]).read_bytes()
            filename = row["original_filename"] or "documento.pdf"
        else:
            return fail("Envie o PDF no campo file ou informe document_id.", 400)
        try:
            created = create_pdf_signature_request(
                db, request.user.id, title, pdf_bytes, filename, parties,
                document_id=document_id, consume_plan=True)
        except ValueError as exc:
            return fail(str(exc), 400)
        log("signature.request.create_pdf", request.user.id, "signature", created["id"],
            {"sha256": created["source"]["sha256"], "parties": len(created["parties"])})
        return jsonify({"success": True, "request": created}), 201

    def _send_source(request_id):
        try:
            found = read_source_bytes(db, request_id)
        except ValueError as exc:
            return fail(str(exc), 409)
        if not found:
            return fail("Este pedido não tem PDF original (fluxo de texto).", 404)
        data, source = found
        return send_file(io.BytesIO(data), mimetype="application/pdf",
                         as_attachment=False, download_name=source["filename"])

    @app.get("/api/signatures/<request_id>/source.pdf")
    @auth_required
    def download_source_pdf(request_id):
        owned = db.session.execute(text(
            "SELECT id FROM signature_requests WHERE id = :id AND user_id = :u LIMIT 1"),
            {"id": request_id, "u": request.user.id}).first()
        if not owned:
            return fail("Solicitação não encontrada.", 404)
        return _send_source(request_id)

    @app.get("/api/sign/<code>/source.pdf")
    def public_source_pdf(code):
        party = db.session.execute(text(
            "SELECT request_id FROM signature_parties WHERE code = :c LIMIT 1"),
            {"c": code}).mappings().first()
        if not party:
            return fail("Link de assinatura não encontrado.", 404)
        return _send_source(party["request_id"])

    @app.get("/api/signatures/<request_id>/document-real.pdf")
    @auth_required
    def download_real_signed_pdf(request_id):
        req = db.session.execute(text(
            "SELECT id, title, status, final_hash FROM signature_requests "
            "WHERE id = :id AND user_id = :u LIMIT 1"),
            {"id": request_id, "u": request.user.id}).mappings().first()
        if not req:
            return fail("Solicitação não encontrada.", 404)
        if req["status"] != "completed":
            return fail("O PDF final fica disponível quando todas as assinaturas forem concluídas.", 409)
        try:
            found = read_source_bytes(db, request_id)
        except ValueError as exc:
            return fail(str(exc), 409)
        if not found:
            return fail("Este pedido não tem PDF original; use o PDF de evidências do fluxo de texto.", 404)
        data, source = found
        parties = db.session.execute(text(
            "SELECT name, signed_name, signed_email, signed_at, evidence_level "
            "FROM signature_parties WHERE request_id = :r ORDER BY id"),
            {"r": request_id}).mappings().all()
        lines = [f"Documento: {req['title']}", f"Arquivo original: {source['filename']}",
                 f"SHA-256 do original: {source['sha256']}",
                 f"Hash final DocWallet: {req['final_hash'] or '-'}", "", "Assinaturas:"]
        for p in parties:
            lines.append(f"- {p['signed_name'] or p['name']} ({p['signed_email'] or '-'}) "
                         f"em {p['signed_at']} [{p['evidence_level'] or 'eletrônica'}]")
        lines += ["", "Assinatura eletrônica com evidências DocWallet sobre o PDF original. "
                      "Não é assinatura qualificada ICP-Brasil, salvo sessão ICP concluída."]
        final = append_evidence_page(data, "\n".join(lines))
        return send_file(io.BytesIO(final), mimetype="application/pdf",
                         as_attachment=True, download_name="assinado-" + source["filename"])

    app.extensions["docwallet_pdf_signature_create"] = (
        lambda user_id, title, pdf_bytes, filename, parties, document_id=None, consume_plan=True:
        create_pdf_signature_request(db, user_id, title, pdf_bytes, filename, parties,
                                     document_id=document_id, consume_plan=consume_plan))
    print("DocWallet PDF-real signing installed.")
