def install_growth(app, db, Document, auth_required, fail, log):
    """Product growth layer: onboarding profiles, plans and WhatsApp -> Inbox."""

    import datetime as dt
    import hashlib
    import hmac
    import json
    import mimetypes
    import os
    import re
    import secrets
    import uuid
    import urllib.error
    import urllib.request
    from pathlib import Path

    from flask import jsonify, request
    from sqlalchemy import text
    from werkzeug.utils import secure_filename
    from dw_filesafety import safe_mimetype

    SEGMENTS = {
        "individual": {
            "label": "Uso pessoal",
            "contextLabel": "Assunto",
            "welcome": "Organize seus documentos e veja o que precisa de atenção.",
            "examples": ["documentos pessoais", "contratos", "comprovantes"],
        },
        "real_estate": {
            "label": "Imobiliária / corretor",
            "contextLabel": "Imóvel / negociação",
            "welcome": "Organize propostas, partes, imóveis, contratos e assinaturas.",
            "examples": ["imóvel", "proprietário", "locatário", "negociação"],
        },
        "dental": {
            "label": "Dentista / consultório",
            "contextLabel": "Paciente / tratamento",
            "welcome": "Organize consentimentos, orçamentos, contratos e documentos do paciente.",
            "examples": ["paciente", "tratamento", "consentimento", "orçamento"],
        },
        "accounting": {
            "label": "Contabilidade / escritório",
            "contextLabel": "Cliente / competência",
            "welcome": "Organize documentos por cliente, obrigação, período e pendência.",
            "examples": ["cliente", "competência", "certidão", "obrigação"],
        },
        "legal": {
            "label": "Advocacia / consultoria",
            "contextLabel": "Cliente / caso",
            "welcome": "Organize contratos, procurações, casos, anexos e prazos.",
            "examples": ["cliente", "caso", "processo", "prazo"],
        },
        "hr": {
            "label": "RH / empresa",
            "contextLabel": "Funcionário / jornada",
            "welcome": "Organize admissões, termos, documentos e pendências da equipe.",
            "examples": ["funcionário", "admissão", "termo", "ocorrência"],
        },
        "services": {
            "label": "Prestador de serviço",
            "contextLabel": "Cliente / serviço",
            "welcome": "Organize propostas, contratos, entregas e aceites por cliente.",
            "examples": ["cliente", "serviço", "proposta", "contrato"],
        },
        "other": {
            "label": "Outro negócio",
            "contextLabel": "Projeto / missão",
            "welcome": "Organize documentos, pessoas, projetos, pendências e assinaturas.",
            "examples": ["cliente", "projeto", "missão", "atendimento"],
        },
    }

    # Planos, preços e limites ficam em dw_plans.py.

    upload_dir = Path(os.environ.get("UPLOAD_DIR", Path(__file__).resolve().parent / "uploads")).resolve()
    upload_dir.mkdir(parents=True, exist_ok=True)
    max_upload_mb = int(os.environ.get("MAX_UPLOAD_MB", "25"))
    whatsapp_access_token = os.environ.get("WHATSAPP_ACCESS_TOKEN", "").strip()
    whatsapp_verify_token = os.environ.get("WHATSAPP_VERIFY_TOKEN", "").strip()
    whatsapp_app_secret = os.environ.get("WHATSAPP_APP_SECRET", "").strip()
    whatsapp_display_number = os.environ.get("WHATSAPP_BUSINESS_DISPLAY_NUMBER", "").strip()
    whatsapp_graph_version = os.environ.get("WHATSAPP_GRAPH_VERSION", "v26.0").strip() or "v26.0"
    gupshup_webhook_token = os.environ.get("GUPSHUP_WEBHOOK_TOKEN", "").strip()
    gupshup_app_name = os.environ.get("GUPSHUP_APP_NAME", "DocWallet").strip() or "DocWallet"
    gupshup_display_number = os.environ.get("GUPSHUP_BUSINESS_DISPLAY_NUMBER", "").strip()

    def utcnow():
        return dt.datetime.utcnow()

    def as_datetime(value):
        if value is None or isinstance(value, dt.datetime):
            return value
        if isinstance(value, str):
            clean = value.rstrip("Z")
            try:
                return dt.datetime.fromisoformat(clean)
            except ValueError:
                return None
        return None

    def iso(value):
        parsed = as_datetime(value)
        if parsed:
            return parsed.isoformat() + "Z"
        return str(value) if value else None

    def normalize_phone(value):
        digits = re.sub(r"\D", "", str(value or ""))
        if not digits:
            return None
        if len(digits) < 10 or len(digits) > 15:
            return None
        return "+" + digits

    def mask_phone(value):
        if not value:
            return None
        digits = re.sub(r"\D", "", value)
        if len(digits) < 4:
            return "***"
        return "+" + "*" * max(0, len(digits) - 4) + digits[-4:]

    def serialize_json(value):
        return json.dumps(value or {}, ensure_ascii=False, separators=(",", ":"))

    def profile_row(user_id):
        return db.session.execute(text("""
            SELECT user_id, profession, organization_name, usage_mode, phone_e164,
                   onboarding_completed, created_at, updated_at
              FROM dw_user_profiles
             WHERE user_id = :u
             LIMIT 1
        """), {"u": user_id}).mappings().first()

    def ensure_profile(user_id):
        row = profile_row(user_id)
        if row:
            return row
        now = utcnow()
        db.session.execute(text("""
            INSERT INTO dw_user_profiles (
                user_id, profession, organization_name, usage_mode, phone_e164,
                onboarding_completed, created_at, updated_at
            ) VALUES (:u, NULL, NULL, 'personal', NULL, FALSE, :now, :now)
        """), {"u": user_id, "now": now})
        db.session.commit()
        return profile_row(user_id)

    def subscription_row(user_id):
        return db.session.execute(text("""
            SELECT user_id, plan, status, provider, provider_ref,
                   current_period_start, current_period_end, created_at, updated_at
              FROM dw_subscriptions
             WHERE user_id = :u
             LIMIT 1
        """), {"u": user_id}).mappings().first()

    def refresh_expired_subscription(user_id):
        row = subscription_row(user_id)
        if not row or row["status"] != "active" or not row["current_period_end"]:
            return row
        period_end = as_datetime(row["current_period_end"])
        if period_end and period_end > utcnow():
            return row
        now = utcnow()
        db.session.execute(text("""
            UPDATE dw_subscriptions
               SET status = 'expired', updated_at = :now
             WHERE user_id = :u
        """), {"u": user_id, "now": now})
        db.session.execute(text("UPDATE users SET plan = 'free' WHERE id = :u"), {"u": user_id})
        db.session.commit()
        return subscription_row(user_id)

    ddl = [
        """
        CREATE TABLE IF NOT EXISTS dw_user_profiles (
            user_id VARCHAR(36) PRIMARY KEY,
            profession VARCHAR(60),
            organization_name VARCHAR(180),
            usage_mode VARCHAR(40) NOT NULL DEFAULT 'personal',
            phone_e164 VARCHAR(32),
            onboarding_completed BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP NOT NULL
        )
        """,
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_dw_user_profiles_phone ON dw_user_profiles(phone_e164) WHERE phone_e164 IS NOT NULL",
        """
        CREATE TABLE IF NOT EXISTS dw_whatsapp_link_codes (
            id VARCHAR(36) PRIMARY KEY,
            user_id VARCHAR(36) NOT NULL,
            code_hash VARCHAR(64) NOT NULL,
            expires_at TIMESTAMP NOT NULL,
            used_at TIMESTAMP,
            created_at TIMESTAMP NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_dw_whatsapp_link_user ON dw_whatsapp_link_codes(user_id, expires_at)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_dw_whatsapp_link_hash ON dw_whatsapp_link_codes(code_hash)",
        """
        CREATE TABLE IF NOT EXISTS dw_inbound_events (
            id VARCHAR(36) PRIMARY KEY,
            provider VARCHAR(40) NOT NULL,
            external_id VARCHAR(180) NOT NULL,
            phone_e164 VARCHAR(32),
            user_id VARCHAR(36),
            message_type VARCHAR(40),
            status VARCHAR(60) NOT NULL,
            document_id VARCHAR(36),
            metadata_json TEXT,
            created_at TIMESTAMP NOT NULL
        )
        """,
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_dw_inbound_external ON dw_inbound_events(provider, external_id)",
        "CREATE INDEX IF NOT EXISTS idx_dw_inbound_user ON dw_inbound_events(user_id, created_at)",
        """
        CREATE TABLE IF NOT EXISTS dw_subscriptions (
            user_id VARCHAR(36) PRIMARY KEY,
            plan VARCHAR(40) NOT NULL DEFAULT 'free',
            status VARCHAR(40) NOT NULL DEFAULT 'inactive',
            provider VARCHAR(40),
            provider_ref VARCHAR(180),
            current_period_start TIMESTAMP,
            current_period_end TIMESTAMP,
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP NOT NULL
        )
        """,
    ]
    with app.app_context():
        for statement in ddl:
            try:
                db.session.execute(text(statement))
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise

    @app.get("/api/onboarding/options")
    def onboarding_options():
        return jsonify({
            "success": True,
            "segments": [{"id": key, **value} for key, value in SEGMENTS.items()],
        })

    @app.get("/api/profile")
    @auth_required
    def get_profile():
        row = ensure_profile(request.user.id)
        segment = SEGMENTS.get(row["profession"] or "individual", SEGMENTS["other"])
        return jsonify({
            "success": True,
            "profile": {
                "userId": row["user_id"],
                "profession": row["profession"],
                "organizationName": row["organization_name"],
                "usageMode": row["usage_mode"],
                "phoneLinked": bool(row["phone_e164"]),
                "phoneMasked": mask_phone(row["phone_e164"]),
                "onboardingCompleted": bool(row["onboarding_completed"]),
                "experience": segment,
                "updatedAt": iso(row["updated_at"]),
            },
        })

    @app.patch("/api/profile")
    @auth_required
    def update_profile():
        body = request.get_json(silent=True) or {}
        profession = str(body.get("profession") or "").strip()
        if profession and profession not in SEGMENTS:
            return fail("Segmento inválido.", 400)
        organization_name = str(body.get("organizationName") or "").strip()[:180] or None
        usage_mode = str(body.get("usageMode") or "").strip().lower()
        if usage_mode not in {"personal", "professional", "team"}:
            usage_mode = "professional" if profession and profession != "individual" else "personal"

        ensure_profile(request.user.id)
        now = utcnow()
        db.session.execute(text("""
            UPDATE dw_user_profiles
               SET profession = :profession,
                   organization_name = :organization,
                   usage_mode = :usage_mode,
                   onboarding_completed = TRUE,
                   updated_at = :now
             WHERE user_id = :u
        """), {
            "profession": profession or "individual",
            "organization": organization_name,
            "usage_mode": usage_mode,
            "now": now,
            "u": request.user.id,
        })
        db.session.commit()
        log("profile.onboarding", request.user.id, "user", request.user.id, {
            "profession": profession or "individual",
            "usage_mode": usage_mode,
        })
        return get_profile()

    @app.get("/api/plans")
    def list_plans():
        import dw_plans
        catalog = dw_plans.public_catalog()
        return jsonify({
            "success": True,
            "billing": {
                "currency": "BRL",
                "interval": "month",
                "automaticRenewal": False,
                "trialDays": catalog["trialDays"],
                "note": "Pagamento por Pix, mensal ou anual. Avisamos antes de vencer.",
            },
            "plans": catalog["plans"],
            "packs": catalog["packs"],
        })

    @app.get("/api/subscription")
    @auth_required
    def get_subscription():
        import dw_plans
        row = refresh_expired_subscription(request.user.id)
        summary = dw_plans.usage_summary(request.user.id)
        plan = summary["plan"]
        return jsonify({
            "success": True,
            "subscription": {
                "plan": plan,
                "source": summary["source"],
                "status": row["status"] if row and summary["source"] == "paid" else summary["source"],
                "provider": row["provider"] if row else None,
                "providerRef": row["provider_ref"] if row else None,
                "currentPeriodStart": iso(row["current_period_start"]) if row else None,
                "currentPeriodEnd": summary["until"] or (iso(row["current_period_end"]) if row else None),
            },
            "usage": summary,
            "plan": next((p for p in dw_plans.public_catalog()["plans"] if p["id"] == plan), None),
        })

    @app.get("/api/inbox/whatsapp/status")
    @auth_required
    def whatsapp_status():
        row = ensure_profile(request.user.id)
        meta_configured = bool(
            whatsapp_access_token
            and whatsapp_verify_token
            and whatsapp_app_secret
            and whatsapp_display_number
        )
        gupshup_configured = bool(gupshup_webhook_token and gupshup_display_number)
        provider = "gupshup" if gupshup_configured else ("meta" if meta_configured else None)
        business_display_number = gupshup_display_number or whatsapp_display_number
        return jsonify({
            "success": True,
            "whatsapp": {
                "configured": bool(meta_configured or gupshup_configured),
                "provider": provider,
                "businessDisplayNumber": business_display_number or None,
                "phoneLinked": bool(row["phone_e164"]),
                "phoneMasked": mask_phone(row["phone_e164"]),
                "graphVersion": whatsapp_graph_version if meta_configured else None,
            },
        })

    @app.post("/api/inbox/whatsapp/link-code")
    @auth_required
    def create_whatsapp_link_code():
        import dw_plans
        dw_plans.require_feature(request.user.id, "whatsapp")
        business_display_number = gupshup_display_number or whatsapp_display_number
        if not business_display_number:
            return fail("O número oficial do WhatsApp DocWallet ainda não está configurado.", 503)

        ensure_profile(request.user.id)
        code = secrets.token_hex(3).upper()
        code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
        now = utcnow()
        expires = now + dt.timedelta(minutes=15)
        db.session.execute(text("""
            UPDATE dw_whatsapp_link_codes
               SET used_at = :now
             WHERE user_id = :u AND used_at IS NULL
        """), {"now": now, "u": request.user.id})
        db.session.execute(text("""
            INSERT INTO dw_whatsapp_link_codes (id, user_id, code_hash, expires_at, used_at, created_at)
            VALUES (:id, :u, :hash, :expires, NULL, :now)
        """), {
            "id": str(uuid.uuid4()),
            "u": request.user.id,
            "hash": code_hash,
            "expires": expires,
            "now": now,
        })
        db.session.commit()
        return jsonify({
            "success": True,
            "code": code,
            "expiresAt": iso(expires),
            "businessDisplayNumber": business_display_number,
            "message": f"VINCULAR {code}",
            "instruction": "Envie esta mensagem pelo seu WhatsApp para o número oficial do DocWallet.",
        })

    @app.get("/api/inbox/whatsapp/events")
    @auth_required
    def list_whatsapp_events():
        rows = db.session.execute(text("""
            SELECT id, external_id, message_type, status, document_id, metadata_json, created_at
              FROM dw_inbound_events
             WHERE user_id = :u
             ORDER BY created_at DESC
             LIMIT 50
        """), {"u": request.user.id}).mappings().all()
        events = []
        for row in rows:
            try:
                metadata = json.loads(row["metadata_json"] or "{}")
            except Exception:
                metadata = {}
            events.append({
                "id": row["id"],
                "externalId": row["external_id"],
                "messageType": row["message_type"],
                "status": row["status"],
                "documentId": row["document_id"],
                "metadata": metadata,
                "createdAt": iso(row["created_at"]),
            })
        return jsonify({"success": True, "events": events})

    @app.get("/api/inbox/whatsapp/webhook")
    def verify_whatsapp_webhook():
        mode = request.args.get("hub.mode", "")
        token = request.args.get("hub.verify_token", "")
        challenge = request.args.get("hub.challenge", "")
        if mode == "subscribe" and whatsapp_verify_token and hmac.compare_digest(token, whatsapp_verify_token):
            return challenge, 200, {"Content-Type": "text/plain; charset=utf-8"}
        return "forbidden", 403

    def valid_meta_signature(raw):
        if not whatsapp_app_secret:
            return False
        supplied = request.headers.get("X-Hub-Signature-256", "")
        if not supplied.startswith("sha256="):
            return False
        expected = hmac.new(
            whatsapp_app_secret.encode("utf-8"),
            raw,
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(supplied[7:], expected)

    def record_inbound(external_id, phone, user_id, message_type, status, document_id=None, metadata=None, provider="meta_whatsapp"):
        existing = db.session.execute(text("""
            SELECT id, status, document_id
              FROM dw_inbound_events
             WHERE provider = :provider AND external_id = :external
             LIMIT 1
        """), {"provider": provider, "external": external_id}).mappings().first()
        if existing:
            return existing, False

        row_id = str(uuid.uuid4())
        db.session.execute(text("""
            INSERT INTO dw_inbound_events (
                id, provider, external_id, phone_e164, user_id, message_type,
                status, document_id, metadata_json, created_at
            ) VALUES (
                :id, :provider, :external, :phone, :u, :kind,
                :status, :document_id, :metadata, :created
            )
        """), {
            "id": row_id,
            "provider": provider,
            "external": external_id,
            "phone": phone,
            "u": user_id,
            "kind": message_type,
            "status": status,
            "document_id": document_id,
            "metadata": serialize_json(metadata),
            "created": utcnow(),
        })
        db.session.commit()
        return {"id": row_id, "status": status, "document_id": document_id}, True

    def update_inbound(external_id, status, document_id=None, metadata=None, provider="meta_whatsapp"):
        db.session.execute(text("""
            UPDATE dw_inbound_events
               SET status = :status,
                   document_id = COALESCE(:document_id, document_id),
                   metadata_json = CASE WHEN :metadata IS NULL THEN metadata_json ELSE :metadata END
             WHERE provider = :provider AND external_id = :external
        """), {
            "status": status,
            "provider": provider,
            "document_id": document_id,
            "metadata": serialize_json(metadata) if metadata is not None else None,
            "external": external_id,
        })
        db.session.commit()

    def linked_user_for_phone(phone):
        row = db.session.execute(text("""
            SELECT user_id FROM dw_user_profiles WHERE phone_e164 = :phone LIMIT 1
        """), {"phone": phone}).mappings().first()
        return row["user_id"] if row else None

    def consume_link_code(phone, code):
        code_hash = hashlib.sha256(code.upper().encode("utf-8")).hexdigest()
        row = db.session.execute(text("""
            SELECT id, user_id, expires_at
              FROM dw_whatsapp_link_codes
             WHERE code_hash = :hash
               AND used_at IS NULL
             LIMIT 1
        """), {"hash": code_hash}).mappings().first()
        expires_at = as_datetime(row["expires_at"]) if row else None
        if not row or not expires_at or expires_at < utcnow():
            return None

        taken = linked_user_for_phone(phone)
        if taken and taken != row["user_id"]:
            return None

        ensure_profile(row["user_id"])
        now = utcnow()
        db.session.execute(text("""
            UPDATE dw_user_profiles
               SET phone_e164 = :phone, updated_at = :now
             WHERE user_id = :u
        """), {"phone": phone, "now": now, "u": row["user_id"]})
        db.session.execute(text("""
            UPDATE dw_whatsapp_link_codes SET used_at = :now WHERE id = :id
        """), {"now": now, "id": row["id"]})
        db.session.commit()
        log("whatsapp.linked", row["user_id"], "user", row["user_id"], {"phone_last4": phone[-4:]})
        return row["user_id"]

    def meta_get_json(url):
        req = urllib.request.Request(
            url,
            method="GET",
            headers={
                "Authorization": "Bearer " + whatsapp_access_token,
                "Accept": "application/json",
                "User-Agent": "DocWallet-WhatsApp-Inbox/1.0",
            },
        )
        with urllib.request.urlopen(req, timeout=25) as response:
            return json.loads(response.read().decode("utf-8"))

    def media_bytes(media_id):
        if not whatsapp_access_token:
            raise RuntimeError("WHATSAPP_ACCESS_TOKEN não configurado.")
        metadata_url = f"https://graph.facebook.com/{whatsapp_graph_version}/{media_id}"
        metadata = meta_get_json(metadata_url)
        media_url = metadata.get("url")
        if not media_url:
            raise RuntimeError("Meta não retornou URL da mídia.")
        req = urllib.request.Request(
            media_url,
            method="GET",
            headers={
                "Authorization": "Bearer " + whatsapp_access_token,
                "User-Agent": "DocWallet-WhatsApp-Inbox/1.0",
            },
        )
        with urllib.request.urlopen(req, timeout=40) as response:
            data = response.read(max_upload_mb * 1024 * 1024 + 1)
        if len(data) > max_upload_mb * 1024 * 1024:
            raise ValueError(f"Arquivo excede o limite de {max_upload_mb} MB.")
        return data, metadata

    def gupshup_media_bytes(url):
        from urllib.parse import urlparse

        parsed = urlparse(str(url or ""))
        if parsed.scheme != "https" or parsed.hostname != "filemanager.gupshup.io":
            raise ValueError("URL de mídia Gupshup inválida.")
        req = urllib.request.Request(
            url,
            method="GET",
            headers={"User-Agent": "DocWallet-Gupshup-Inbox/1.0"},
        )
        with urllib.request.urlopen(req, timeout=40) as response:
            data = response.read(max_upload_mb * 1024 * 1024 + 1)
            content_type = response.headers.get("Content-Type", "")
        if len(data) > max_upload_mb * 1024 * 1024:
            raise ValueError(f"Arquivo excede o limite de {max_upload_mb} MB.")
        return data, content_type

    def extension_for(filename, mime_type):
        filename = secure_filename(filename or "")
        if "." in filename:
            ext = filename.rsplit(".", 1)[1].lower()
            if ext in {"pdf", "png", "jpg", "jpeg", "txt"}:
                return ext
        guessed = {
            "application/pdf": "pdf",
            "image/png": "png",
            "image/jpeg": "jpg",
            "text/plain": "txt",
        }.get((mime_type or "").split(";")[0].lower())
        return guessed

    def import_media_message(message, phone, user_id):
        message_type = message.get("type")
        media = message.get(message_type) or {}
        media_id = media.get("id")
        if not media_id:
            raise ValueError("Mensagem sem media id.")

        data, meta = media_bytes(media_id)
        mime_type = media.get("mime_type") or meta.get("mime_type") or "application/octet-stream"
        original_name = media.get("filename") or f"whatsapp-{message.get('id')}"
        ext = extension_for(original_name, mime_type)
        if not ext:
            raise ValueError("Formato recebido pelo WhatsApp não é suportado.")

        if "." not in original_name:
            original_name = original_name + "." + ext
        safe_original = secure_filename(original_name)[:255] or f"whatsapp.{ext}"
        stored_filename = f"{uuid.uuid4().hex}.{ext}"
        user_dir = upload_dir / user_id
        user_dir.mkdir(parents=True, exist_ok=True)
        file_path = user_dir / stored_filename
        file_path.write_bytes(data)

        file_hash = hashlib.sha256(data).hexdigest()
        document = Document(
            user_id=user_id,
            name=safe_original,
            original_filename=safe_original,
            stored_filename=stored_filename,
            file_path=str(file_path),
            file_type=safe_mimetype(stored_filename),
            file_size=len(data),
            file_hash=file_hash,
            doc_type="other",
            category="other",
        )
        db.session.add(document)
        db.session.commit()
        log("document.whatsapp_import", user_id, "document", document.id, {
            "message_id": message.get("id"),
            "file_hash": file_hash,
            "mime_type": mime_type,
        })

        analysis_status = "queued"
        analyzer = app.extensions.get("docwallet_analyze_document")
        if analyzer:
            try:
                analyzer(document, user_id)
                analysis_status = "analyzed"
            except Exception as exc:
                db.session.rollback()
                analysis_status = "needs_analysis"
                log("document.whatsapp_analysis_failed", user_id, "document", document.id, {
                    "error": str(exc)[:300],
                })

        return document, {
            "filename": safe_original,
            "mimeType": mime_type,
            "size": len(data),
            "analysisStatus": analysis_status,
            "mediaId": media_id,
        }

    def import_gupshup_media_message(message, user_id):
        message_type = str(message.get("type") or "").lower()
        media = message.get("payload") or {}
        media_url = media.get("url")
        if not media_url:
            raise ValueError("Mensagem Gupshup sem URL de mídia.")

        data, response_content_type = gupshup_media_bytes(media_url)
        mime_type = media.get("content-type") or media.get("content_type") or response_content_type or "application/octet-stream"
        original_name = media.get("name") or media.get("filename") or f"whatsapp-{message.get('id')}"
        ext = extension_for(original_name, mime_type)
        if not ext:
            raise ValueError("Formato recebido pelo WhatsApp não é suportado.")

        if "." not in original_name:
            original_name = original_name + "." + ext
        safe_original = secure_filename(original_name)[:255] or f"whatsapp.{ext}"
        stored_filename = f"{uuid.uuid4().hex}.{ext}"
        user_dir = upload_dir / user_id
        user_dir.mkdir(parents=True, exist_ok=True)
        file_path = user_dir / stored_filename
        file_path.write_bytes(data)

        file_hash = hashlib.sha256(data).hexdigest()
        document = Document(
            user_id=user_id,
            name=safe_original,
            original_filename=safe_original,
            stored_filename=stored_filename,
            file_path=str(file_path),
            file_type=safe_mimetype(stored_filename),
            file_size=len(data),
            file_hash=file_hash,
            doc_type="other",
            category="other",
        )
        db.session.add(document)
        db.session.commit()
        log("document.whatsapp_import", user_id, "document", document.id, {
            "provider": "gupshup",
            "message_id": message.get("id"),
            "file_hash": file_hash,
            "mime_type": mime_type,
        })

        analysis_status = "queued"
        analyzer = app.extensions.get("docwallet_analyze_document")
        if analyzer:
            try:
                analyzer(document, user_id)
                analysis_status = "analyzed"
            except Exception as exc:
                db.session.rollback()
                analysis_status = "needs_analysis"
                log("document.whatsapp_analysis_failed", user_id, "document", document.id, {
                    "provider": "gupshup",
                    "error": str(exc)[:300],
                })

        return document, {
            "filename": safe_original,
            "mimeType": mime_type,
            "size": len(data),
            "analysisStatus": analysis_status,
            "mediaUrlExpiry": media.get("urlExpiry"),
            "source": "gupshup",
        }

    @app.post("/api/inbox/whatsapp/gupshup/webhook")
    def receive_gupshup_whatsapp_webhook():
        supplied = request.args.get("token", "")
        if not gupshup_webhook_token or not hmac.compare_digest(supplied, gupshup_webhook_token):
            return "", 403

        payload = request.get_json(silent=True) or {}
        if str(payload.get("app") or "") != gupshup_app_name:
            return "", 200
        if int(payload.get("version") or 0) != 2 or payload.get("type") != "message":
            return "", 200

        message = payload.get("payload") or {}
        external_id = str(message.get("id") or "").strip()
        phone = normalize_phone(message.get("source") or (message.get("sender") or {}).get("phone"))
        message_type = str(message.get("type") or "unknown").strip().lower()
        if not external_id or not phone:
            return "", 200

        existing = db.session.execute(text("""
            SELECT id FROM dw_inbound_events
             WHERE provider = 'gupshup' AND external_id = :external
             LIMIT 1
        """), {"external": external_id}).first()
        if existing:
            return "", 200

        if message_type in {"text", "list_reply", "button_reply"}:
            interactive_payload = message.get("payload") or {}
            if message_type == "text":
                text_body = str(interactive_payload.get("text") or "").strip()
            else:
                text_body = str(
                    interactive_payload.get("postbackText")
                    or interactive_payload.get("id")
                    or interactive_payload.get("reply")
                    or interactive_payload.get("title")
                    or ""
                ).strip()

            match = re.fullmatch(r"(?i)\s*VINCULAR\s+([A-Z0-9]{6,12})\s*", text_body) if message_type == "text" else None
            linked_user = consume_link_code(phone, match.group(1)) if match else None
            current_user = linked_user or linked_user_for_phone(phone)
            command = "link" if match else "other"
            status = "linked" if linked_user else "ignored_text"

            if current_user and not match:
                import dw_plans
                allowed, limit_exc = dw_plans.whatsapp_allowed(current_user)
                if not allowed:
                    record_inbound(external_id, phone, current_user, message_type, "plan_blocked",
                                   metadata={"kind": limit_exc.kind}, provider="gupshup")
                    dw_plans.whatsapp_limit_notice(current_user, phone, limit_exc)
                    return "", 200

            handled = False
            if not match and current_user:
                expense_handler = app.extensions.get("docwallet_expense_handle_text")
                if expense_handler:
                    try:
                        handled = bool(expense_handler(current_user, phone, text_body, provider="gupshup"))
                        if handled:
                            command = "expense"
                            status = "expense_command"
                    except Exception as exc:
                        db.session.rollback()
                        log("expense.whatsapp_text_failed", current_user, "inbound_event", external_id, {
                            "provider": "gupshup",
                            "error": str(exc)[:300],
                        })

            if not match and not handled:
                assistant_handler = app.extensions.get("docwallet_whatsapp_assistant_text")
                if assistant_handler:
                    try:
                        handled = bool(assistant_handler(current_user, phone, text_body, provider="gupshup"))
                        if handled:
                            command = "assistant"
                            status = "assistant_command"
                    except Exception as exc:
                        db.session.rollback()
                        log("whatsapp.assistant_text_failed", current_user, "inbound_event", external_id, {
                            "provider": "gupshup",
                            "error": str(exc)[:300],
                        })

            record_inbound(
                external_id,
                phone,
                current_user,
                message_type,
                status,
                metadata={"command": command, "text": text_body[:120] if text_body else None},
                provider="gupshup",
            )

            if linked_user:
                assistant_handler = app.extensions.get("docwallet_whatsapp_assistant_text")
                if assistant_handler:
                    try:
                        assistant_handler(linked_user, phone, "__WELCOME__", provider="gupshup")
                    except Exception:
                        db.session.rollback()

            return "", 200

        normalized_type = "document" if message_type == "file" else message_type
        if normalized_type not in {"document", "image"}:
            record_inbound(
                external_id,
                phone,
                linked_user_for_phone(phone),
                normalized_type,
                "unsupported",
                provider="gupshup",
            )
            return "", 200

        user_id = linked_user_for_phone(phone)
        if not user_id:
            record_inbound(
                external_id,
                phone,
                None,
                normalized_type,
                "unlinked_phone",
                provider="gupshup",
            )
            unlinked_handler = app.extensions.get("docwallet_whatsapp_assistant_unlinked")
            if unlinked_handler:
                try:
                    unlinked_handler(phone, had_file=True)
                except Exception:
                    db.session.rollback()
            return "", 200

        import dw_plans
        allowed, limit_exc = dw_plans.whatsapp_allowed(user_id)
        if not allowed:
            record_inbound(external_id, phone, user_id, normalized_type, "plan_blocked",
                           metadata={"kind": limit_exc.kind}, provider="gupshup")
            dw_plans.whatsapp_limit_notice(user_id, phone, limit_exc)
            return "", 200

        record_inbound(external_id, phone, user_id, normalized_type, "processing", provider="gupshup")
        try:
            document, metadata = import_gupshup_media_message(message, user_id)
            expense_metadata = None
            expense_ingest = app.extensions.get("docwallet_expense_ingest")
            if expense_ingest:
                caption = str((message.get("payload") or {}).get("caption") or "").strip()
                try:
                    expense_metadata = expense_ingest(
                        document,
                        user_id,
                        phone,
                        caption=caption,
                        provider="gupshup",
                        external_id=external_id,
                    )
                    if expense_metadata:
                        metadata["expense"] = expense_metadata
                except Exception as exc:
                    db.session.rollback()
                    metadata["expense"] = {"captured": False, "error": str(exc)[:300]}
                    log("expense.whatsapp_ingest_failed", user_id, "document", document.id, {
                        "provider": "gupshup",
                        "error": str(exc)[:300],
                    })

            if expense_metadata is None:
                assistant_media = app.extensions.get("docwallet_whatsapp_assistant_media")
                if assistant_media:
                    try:
                        assistant_media(document, user_id, phone, provider="gupshup", expense_result=None)
                    except Exception as exc:
                        db.session.rollback()
                        log("whatsapp.assistant_media_failed", user_id, "document", document.id, {
                            "provider": "gupshup",
                            "error": str(exc)[:300],
                        })

            update_inbound(external_id, "imported", document.id, metadata, provider="gupshup")
        except Exception as exc:
            update_inbound(external_id, "failed", metadata={"error": str(exc)[:500]}, provider="gupshup")
            log("whatsapp.import_failed", user_id, "inbound_event", external_id, {
                "provider": "gupshup",
                "error": str(exc)[:300],
            })

        return "", 200

    def iter_messages(payload):
        for entry in payload.get("entry") or []:
            for change in entry.get("changes") or []:
                value = change.get("value") or {}
                for message in value.get("messages") or []:
                    yield message

    @app.post("/api/inbox/whatsapp/webhook")
    def receive_whatsapp_webhook():
        raw = request.get_data(cache=True)
        if not valid_meta_signature(raw):
            return "forbidden", 403

        payload = request.get_json(silent=True) or {}
        for message in iter_messages(payload):
            external_id = str(message.get("id") or "").strip()
            phone = normalize_phone(message.get("from"))
            message_type = str(message.get("type") or "unknown").strip()
            if not external_id or not phone:
                continue

            existing = db.session.execute(text("""
                SELECT id FROM dw_inbound_events
                 WHERE provider = 'meta_whatsapp' AND external_id = :external
                 LIMIT 1
            """), {"external": external_id}).first()
            if existing:
                continue

            if message_type == "text":
                text_body = str((message.get("text") or {}).get("body") or "").strip()
                match = re.fullmatch(r"(?i)\s*VINCULAR\s+([A-Z0-9]{6,12})\s*", text_body)
                linked_user = consume_link_code(phone, match.group(1)) if match else None
                record_inbound(
                    external_id,
                    phone,
                    linked_user or linked_user_for_phone(phone),
                    "text",
                    "linked" if linked_user else "ignored_text",
                    metadata={"command": "link" if match else "other"},
                )
                continue

            if message_type not in {"document", "image"}:
                record_inbound(external_id, phone, linked_user_for_phone(phone), message_type, "unsupported")
                continue

            user_id = linked_user_for_phone(phone)
            if not user_id:
                record_inbound(external_id, phone, None, message_type, "unlinked_phone")
                continue

            import dw_plans
            allowed, limit_exc = dw_plans.whatsapp_allowed(user_id)
            if not allowed:
                record_inbound(external_id, phone, user_id, message_type, "plan_blocked")
                continue

            record_inbound(external_id, phone, user_id, message_type, "processing")
            try:
                document, metadata = import_media_message(message, phone, user_id)
                update_inbound(external_id, "imported", document.id, metadata)
            except Exception as exc:
                update_inbound(external_id, "failed", metadata={"error": str(exc)[:500]})
                log("whatsapp.import_failed", user_id, "inbound_event", external_id, {
                    "error": str(exc)[:300],
                })

        return jsonify({"success": True}), 200

    print("DocWallet Growth + WhatsApp Inbox installed.")
