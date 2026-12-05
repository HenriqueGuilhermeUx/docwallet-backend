def install_expenses(app, db, Document, auth_required, fail, log):
    """WhatsApp expense capture layered on top of the existing Inbox/Intelligence flow.

    Privacy invariant: a receipt remains personal unless the user explicitly enters
    expense mode (or labels the media as an expense) and selects a workspace.
    """

    import datetime as dt
    import json
    import os
    import re
    import urllib.error
    import urllib.parse
    import urllib.request
    import uuid

    from flask import jsonify, request
    from sqlalchemy import text
    from dw_local_ocr import enabled as local_ocr_enabled, is_image

    FLOW_TTL_MINUTES = 30

    def now():
        return dt.datetime.utcnow()

    def iso(value):
        if not value:
            return None
        if isinstance(value, dt.date) and not isinstance(value, dt.datetime):
            return value.isoformat()
        try:
            return value.isoformat() + "Z"
        except Exception:
            return str(value)

    def clean(value, limit=255):
        return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]

    def normalize_phone(value):
        digits = re.sub(r"\D+", "", str(value or ""))
        if not digits:
            return ""
        if len(digits) in (10, 11):
            digits = "55" + digits
        return digits

    def parse_date(value):
        value = str(value or "")
        for fmt, pattern in [
            ("%d/%m/%Y", r"\b\d{2}/\d{2}/\d{4}\b"),
            ("%d-%m-%Y", r"\b\d{2}-\d{2}-\d{4}\b"),
            ("%Y-%m-%d", r"\b\d{4}-\d{2}-\d{2}\b"),
        ]:
            found = re.search(pattern, value)
            if found:
                try:
                    return dt.datetime.strptime(found.group(0), fmt).date()
                except Exception:
                    pass
        return None

    def amount_to_cents(value):
        raw = str(value or "").strip()
        if not raw:
            return None
        raw = re.sub(r"[^0-9,.-]", "", raw)
        if not raw:
            return None
        if "," in raw:
            raw = raw.replace(".", "").replace(",", ".")
        try:
            parsed = float(raw)
            if parsed <= 0 or parsed > 100000000:
                return None
            return int(round(parsed * 100))
        except Exception:
            return None

    def amount_from_text(value):
        value = str(value or "")
        match = re.search(
            r"(?:R\$\s*)?(\d{1,3}(?:\.\d{3})*,\d{2}|\d+[.,]\d{2})(?!\d)",
            value,
            flags=re.I,
        )
        return amount_to_cents(match.group(1)) if match else None

    def caption_fields(caption):
        caption = clean(caption, 1200)
        lower = caption.lower()
        out = {
            "amount_cents": amount_from_text(caption),
            "expense_date": parse_date(caption),
            "trip_label": None,
            "cost_center": None,
            "purpose": None,
            "merchant": None,
        }
        for label, key in [
            ("viagem", "trip_label"),
            ("projeto", "trip_label"),
            ("missão", "trip_label"),
            ("missao", "trip_label"),
            ("cc", "cost_center"),
            ("centro", "cost_center"),
            ("motivo", "purpose"),
        ]:
            match = re.search(
                rf"(?:^|[|•;])\s*{label}\s*[:=-]?\s*([^|•;]+)",
                caption,
                flags=re.I,
            )
            if match:
                out[key] = clean(match.group(1), 180)

        merchant_candidate = re.sub(
            r"(?i)\b(despesa|gasto|reembolso|comprovante|viagem|projeto|miss[aã]o|motivo|cc|centro)\b",
            " ",
            caption,
        )
        merchant_candidate = re.sub(
            r"(?:R\$\s*)?\d{1,3}(?:\.\d{3})*,\d{2}|(?:R\$\s*)?\d+[.,]\d{2}",
            " ",
            merchant_candidate,
        )
        merchant_candidate = re.sub(r"\b\d{2}[/-]\d{2}[/-]\d{4}\b", " ", merchant_candidate)
        merchant_candidate = clean(merchant_candidate, 120)
        if merchant_candidate and len(merchant_candidate) <= 80:
            out["merchant"] = merchant_candidate.strip(" -|•;:,")
        return out

    def category_for(text_value):
        value = str(text_value or "").lower()
        mapping = [
            ("alimentacao", ["restaurante", "almoço", "almoco", "jantar", "lanche", "ifood", "food", "café", "cafe"]),
            ("transporte", ["uber", "99", "taxi", "táxi", "combust", "gasolina", "etanol", "pedágio", "pedagio", "estacion"]),
            ("hospedagem", ["hotel", "pousada", "hosped", "booking", "airbnb"]),
            ("passagem", ["passagem", "voo", "flight", "latam", "gol ", "azul ", "rodovi"]),
            ("material", ["material", "papelaria", "suprimento", "ferramenta"]),
            ("servico", ["serviço", "servico", "frete", "manutenção", "manutencao"]),
        ]
        for category, terms in mapping:
            if any(term in value for term in terms):
                return category
        return "outros"

    def active_workspaces(user_id):
        return db.session.execute(text("""
            SELECT w.id, w.name, m.role
              FROM dw_workspace_members m
              JOIN dw_workspaces w ON w.id = m.workspace_id
             WHERE m.user_id = :u AND m.status = 'active'
             ORDER BY w.name ASC
        """), {"u": user_id}).mappings().all()

    def workspace_role(workspace_id, user_id):
        row = db.session.execute(text("""
            SELECT role
              FROM dw_workspace_members
             WHERE workspace_id = :w AND user_id = :u AND status = 'active'
             LIMIT 1
        """), {"w": workspace_id, "u": user_id}).mappings().first()
        return row["role"] if row else None

    def flow_row(user_id, phone):
        return db.session.execute(text("""
            SELECT id, user_id, phone_e164, intent, state, workspace_id,
                   metadata_json, expires_at, created_at, updated_at
              FROM dw_whatsapp_flows
             WHERE user_id = :u
               AND phone_e164 = :phone
               AND expires_at > :now
             ORDER BY updated_at DESC
             LIMIT 1
        """), {"u": user_id, "phone": phone, "now": now()}).mappings().first()

    def set_flow(user_id, phone, state, workspace_id=None, metadata=None):
        current = flow_row(user_id, phone)
        expires = now() + dt.timedelta(minutes=FLOW_TTL_MINUTES)
        payload = json.dumps(metadata or {}, ensure_ascii=False)
        if current:
            db.session.execute(text("""
                UPDATE dw_whatsapp_flows
                   SET intent = 'expense',
                       state = :state,
                       workspace_id = :workspace,
                       metadata_json = :metadata,
                       expires_at = :expires,
                       updated_at = :updated
                 WHERE id = :id
            """), {
                "state": state,
                "workspace": workspace_id,
                "metadata": payload,
                "expires": expires,
                "updated": now(),
                "id": current["id"],
            })
        else:
            db.session.execute(text("""
                INSERT INTO dw_whatsapp_flows (
                    id, user_id, phone_e164, intent, state, workspace_id,
                    metadata_json, expires_at, created_at, updated_at
                ) VALUES (
                    :id, :u, :phone, 'expense', :state, :workspace,
                    :metadata, :expires, :created, :updated
                )
            """), {
                "id": str(uuid.uuid4()),
                "u": user_id,
                "phone": phone,
                "state": state,
                "workspace": workspace_id,
                "metadata": payload,
                "expires": expires,
                "created": now(),
                "updated": now(),
            })
        db.session.commit()

    def clear_flow(user_id, phone):
        db.session.execute(text("""
            DELETE FROM dw_whatsapp_flows
             WHERE user_id = :u AND phone_e164 = :phone
        """), {"u": user_id, "phone": phone})
        db.session.commit()

    def gupshup_send_text(phone, body):
        api_key = (os.environ.get("GUPSHUP_API_KEY") or "").strip()
        source = normalize_phone(os.environ.get("GUPSHUP_BUSINESS_DISPLAY_NUMBER") or "")
        app_name = (os.environ.get("GUPSHUP_APP_NAME") or "DocWallet").strip() or "DocWallet"
        destination = normalize_phone(phone)
        if not api_key or not source or not destination:
            return False
        fields = {
            "channel": "whatsapp",
            "source": source,
            "destination": destination,
            "src.name": app_name,
            "message": json.dumps({"type": "text", "text": body, "previewUrl": False}, ensure_ascii=False, separators=(",", ":")),
        }
        req = urllib.request.Request(
            "https://api.gupshup.io/wa/api/v1/msg",
            data=urllib.parse.urlencode(fields).encode("utf-8"),
            method="POST",
            headers={
                "apikey": api_key,
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "User-Agent": "DocWallet-Expenses/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as response:
                response.read()
            import dw_plans
            dw_plans.record_whatsapp_out(destination)
            return True
        except Exception as exc:
            try:
                log("expense.whatsapp_reply_failed", None, "whatsapp", destination, {"error": str(exc)[:240]})
            except Exception:
                pass
            return False

    def expense_payload(row):
        return {
            "id": row["id"],
            "workspaceId": row["workspace_id"],
            "userId": row["user_id"],
            "documentId": row["document_id"],
            "source": row["source"],
            "status": row["status"],
            "expenseDate": iso(row["expense_date"]),
            "amountCents": row["amount_cents"],
            "currency": row["currency"],
            "merchant": row["merchant"],
            "category": row["category"],
            "tripLabel": row["trip_label"],
            "costCenter": row["cost_center"],
            "purpose": row["purpose"],
            "caption": row["caption"],
            "createdAt": iso(row["created_at"]),
            "updatedAt": iso(row["updated_at"]),
            "documentName": row.get("document_name"),
            "workspaceName": row.get("workspace_name"),
            "employeeName": row.get("employee_name"),
            "employeeEmail": row.get("employee_email"),
        }

    def current_intelligence(document_id, user_id):
        return db.session.execute(text("""
            SELECT document_type, issuer, issue_date, summary, confidence, normalized_data, metadata_json
              FROM document_intelligence
             WHERE document_id = :d AND user_id = :u AND is_current = TRUE
             ORDER BY created_at DESC
             LIMIT 1
        """), {"d": document_id, "u": user_id}).mappings().first()

    def intelligence_amount(document_id, user_id):
        return db.session.execute(text("""
            SELECT a.value, a.currency, a.kind, a.label
              FROM document_amount a
              JOIN document_intelligence i ON i.id = a.intelligence_id
                AND i.document_id = a.document_id AND i.user_id = a.user_id
             WHERE a.document_id = :d AND a.user_id = :u AND i.is_current = TRUE
             ORDER BY
               CASE a.kind WHEN 'total_value' THEN 0 WHEN 'amount' THEN 1 ELSE 2 END,
               a.created_at DESC, a.id DESC
             LIMIT 1
        """), {"d": document_id, "u": user_id}).mappings().first()

    def create_expense(document, user_id, workspace_id, caption, source):
        existing = db.session.execute(text("""
            SELECT id FROM dw_expense_submissions
             WHERE document_id = :d
             LIMIT 1
        """), {"d": document.id}).first()
        if existing:
            row = db.session.execute(text("""
                SELECT e.*, d.name AS document_name, w.name AS workspace_name,
                       u.name AS employee_name, u.email AS employee_email
                  FROM dw_expense_submissions e
                  JOIN documents d ON d.id = e.document_id
                  LEFT JOIN dw_workspaces w ON w.id = e.workspace_id
                  LEFT JOIN users u ON u.id = e.user_id
                 WHERE e.id = :id
            """), {"id": existing[0]}).mappings().first()
            return row

        intel = current_intelligence(document.id, user_id)
        intel_amount = intelligence_amount(document.id, user_id)
        caption_data = caption_fields(caption)

        image_ocr_mode = local_ocr_enabled() and is_image(document)
        if image_ocr_mode:
            meta = intel["metadata_json"] if intel else {}
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except (ValueError, TypeError):
                    meta = {}
            if not isinstance(meta, dict):
                meta = {}
            # The OCR pipeline alone decides whether the total was explicit and unique.
            # Never fall back to an OCR subtotal, tax, discount or change.
            candidate = meta.get("receiptTotalCandidate") if meta.get("localImageOcr") else None
            amount_cents = amount_to_cents(candidate)
            intel_amount = None
        else:
            amount_cents = amount_to_cents(intel_amount["value"]) if intel_amount else None
        if not amount_cents:
            amount_cents = caption_data["amount_cents"]

        expense_date = intel["issue_date"] if intel and intel["issue_date"] else caption_data["expense_date"]
        merchant = clean(intel["issuer"], 180) if intel and intel["issuer"] else caption_data["merchant"]
        intel_summary = intel["summary"] if intel else ""
        category = category_for(" ".join(filter(None, [merchant, caption, intel_summary])))
        currency = clean(intel_amount["currency"], 16) if intel_amount and intel_amount["currency"] else "BRL"
        document_type = str(intel["document_type"] if intel else "").upper()
        supported_type = document_type in {"RECEIPT", "INVOICE"} or any(
            token in str(caption or "").lower()
            for token in ["despesa", "gasto", "reembolso", "comprovante"]
        )
        status = "submitted" if amount_cents else "needs_review"
        if image_ocr_mode or (not supported_type and not caption):
            status = "needs_review"

        row_id = str(uuid.uuid4())
        created = now()
        db.session.execute(text("""
            INSERT INTO dw_expense_submissions (
                id, workspace_id, user_id, document_id, source, status,
                expense_date, amount_cents, currency, merchant, category,
                trip_label, cost_center, purpose, caption, created_at, updated_at
            ) VALUES (
                :id, :workspace, :u, :document, :source, :status,
                :expense_date, :amount_cents, :currency, :merchant, :category,
                :trip_label, :cost_center, :purpose, :caption, :created, :updated
            )
        """), {
            "id": row_id,
            "workspace": workspace_id,
            "u": user_id,
            "document": document.id,
            "source": source,
            "status": status,
            "expense_date": expense_date,
            "amount_cents": amount_cents,
            "currency": currency,
            "merchant": merchant,
            "category": category,
            "trip_label": caption_data["trip_label"],
            "cost_center": caption_data["cost_center"],
            "purpose": caption_data["purpose"],
            "caption": clean(caption, 1200) or None,
            "created": created,
            "updated": created,
        })

        user = db.session.execute(text("SELECT name, email FROM users WHERE id = :u LIMIT 1"), {"u": user_id}).mappings().first()
        existing_link = db.session.execute(text("""
            SELECT document_id FROM dw_workspace_documents
             WHERE workspace_id = :w AND document_id = :d
             LIMIT 1
        """), {"w": workspace_id, "d": document.id}).first()
        if not existing_link:
            metadata = json.dumps({
                "source": "whatsapp_expense",
                "expenseId": row_id,
                "explicitUserAction": True,
            }, ensure_ascii=False)
            db.session.execute(text("""
                INSERT INTO dw_workspace_documents (
                    workspace_id, document_id, uploader_user_id, person_name, person_ref,
                    client_name, project_id, mission_label, context_confidence,
                    context_status, metadata_json, created_at, updated_at
                ) VALUES (
                    :w, :d, :u, :person_name, :person_ref,
                    NULL, NULL, :mission, '1.0',
                    'confirmed', :metadata, :created, :updated
                )
            """), {
                "w": workspace_id,
                "d": document.id,
                "u": user_id,
                "person_name": clean(user["name"], 255) if user else None,
                "person_ref": clean(user["email"], 160) if user else None,
                "mission": caption_data["trip_label"],
                "metadata": metadata,
                "created": created,
                "updated": created,
            })

        db.session.commit()
        try:
            log("expense.whatsapp_submitted", user_id, "expense", row_id, {
                "workspace_id": workspace_id,
                "document_id": document.id,
                "status": status,
                "amount_present": bool(amount_cents),
                "source": source,
            })
        except Exception:
            pass

        return db.session.execute(text("""
            SELECT e.*, d.name AS document_name, w.name AS workspace_name,
                   u.name AS employee_name, u.email AS employee_email
              FROM dw_expense_submissions e
              JOIN documents d ON d.id = e.document_id
              LEFT JOIN dw_workspaces w ON w.id = e.workspace_id
              LEFT JOIN users u ON u.id = e.user_id
             WHERE e.id = :id
        """), {"id": row_id}).mappings().first()

    def begin_expense_flow(user_id, phone):
        workspaces = active_workspaces(user_id)
        if not workspaces:
            gupshup_send_text(
                phone,
                "Para enviar despesas para uma empresa, sua conta precisa participar de um workspace DocWallet. Peça ao gestor para adicionar seu e-mail em Equipe.",
            )
            return True

        if len(workspaces) == 1:
            workspace = workspaces[0]
            set_flow(user_id, phone, "capture", workspace["id"], {"workspaceName": workspace["name"]})
            gupshup_send_text(
                phone,
                f"Modo despesa ativado para {workspace['name']}. Envie foto ou PDF dos comprovantes. "
                "Pode mandar vários em sequência. Na legenda, se quiser, escreva algo como: "
                "Uber 38,90 | viagem SP | motivo visita cliente. Quando terminar, envie SAIR.",
            )
            return True

        options = [{"id": row["id"], "name": row["name"]} for row in workspaces[:9]]
        set_flow(user_id, phone, "awaiting_workspace", None, {"options": options})
        lines = ["Para qual empresa você quer enviar as despesas?"]
        for index, item in enumerate(options, start=1):
            lines.append(f"{index}. {item['name']}")
        lines.append("Responda apenas com o número.")
        gupshup_send_text(phone, "\n".join(lines))
        return True

    def recent_expenses_text(user_id):
        rows = db.session.execute(text("""
            SELECT e.amount_cents, e.currency, e.merchant, e.status, e.created_at,
                   w.name AS workspace_name
              FROM dw_expense_submissions e
              LEFT JOIN dw_workspaces w ON w.id = e.workspace_id
             WHERE e.user_id = :u
             ORDER BY e.created_at DESC
             LIMIT 5
        """), {"u": user_id}).mappings().all()
        if not rows:
            return "Você ainda não enviou despesas pelo DocWallet."
        lines = ["Suas despesas recentes:"]
        for row in rows:
            amount = (
                f"R$ {row['amount_cents'] / 100:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
                if row["amount_cents"] is not None
                else "valor a revisar"
            )
            lines.append(
                f"• {amount} • {row['merchant'] or 'estabelecimento a revisar'} • "
                f"{row['workspace_name'] or 'sem empresa'} • {row['status']}"
            )
        return "\n".join(lines)

    def handle_whatsapp_text(user_id, phone, body, provider="gupshup"):
        if not user_id:
            return False
        normalized = clean(body, 500)
        upper = normalized.upper()

        if upper in {"SAIR", "FIM", "CANCELAR"}:
            current = flow_row(user_id, phone)
            if current:
                clear_flow(user_id, phone)
                if provider == "gupshup":
                    gupshup_send_text(phone, "Modo despesa encerrado. Seus comprovantes já enviados continuam salvos.")
                return True
            return False

        if upper in {"DESPESA", "GASTO", "REEMBOLSO", "COMPROVANTE"}:
            return begin_expense_flow(user_id, phone)

        if upper in {"DESPESAS", "MEUS GASTOS", "MEUS REEMBOLSOS"}:
            if provider == "gupshup":
                gupshup_send_text(phone, recent_expenses_text(user_id))
            return True

        current = flow_row(user_id, phone)
        if current and current["state"] == "awaiting_workspace":
            match = re.fullmatch(r"(?:DESPESA\s+)?(\d{1,2})", upper)
            if not match:
                if provider == "gupshup":
                    gupshup_send_text(phone, "Responda com o número da empresa ou envie CANCELAR.")
                return True
            try:
                metadata = json.loads(current["metadata_json"] or "{}")
            except Exception:
                metadata = {}
            options = metadata.get("options") or []
            index = int(match.group(1)) - 1
            if index < 0 or index >= len(options):
                if provider == "gupshup":
                    gupshup_send_text(phone, "Opção inválida. Responda com um dos números da lista.")
                return True
            selected = options[index]
            if not workspace_role(selected["id"], user_id):
                clear_flow(user_id, phone)
                if provider == "gupshup":
                    gupshup_send_text(phone, "Seu acesso a essa empresa não está mais ativo.")
                return True
            set_flow(user_id, phone, "capture", selected["id"], {"workspaceName": selected["name"]})
            if provider == "gupshup":
                gupshup_send_text(
                    phone,
                    f"Certo. Envie agora foto ou PDF dos comprovantes para {selected['name']}. "
                    "Pode mandar vários. Quando terminar, envie SAIR.",
                )
            return True

        return False

    def ingest_whatsapp_document(document, user_id, phone, caption="", provider="gupshup", external_id=None):
        if not document or not user_id or not phone:
            return None

        current = flow_row(user_id, phone)
        explicit_caption = bool(re.search(r"(?i)\b(despesa|gasto|reembolso|comprovante)\b", str(caption or "")))

        workspace_id = None
        workspace_name = None
        if current and current["state"] == "capture" and current["workspace_id"]:
            workspace_id = current["workspace_id"]
            try:
                metadata = json.loads(current["metadata_json"] or "{}")
            except Exception:
                metadata = {}
            workspace_name = metadata.get("workspaceName")
        elif explicit_caption:
            workspaces = active_workspaces(user_id)
            if len(workspaces) == 1:
                workspace_id = workspaces[0]["id"]
                workspace_name = workspaces[0]["name"]
                set_flow(user_id, phone, "capture", workspace_id, {"workspaceName": workspace_name})
            elif len(workspaces) > 1:
                begin_expense_flow(user_id, phone)
                return {"captured": False, "reason": "workspace_required"}
            else:
                if provider == "gupshup":
                    gupshup_send_text(phone, "Comprovante salvo na sua Inbox pessoal. Você ainda não participa de uma empresa DocWallet.")
                return {"captured": False, "reason": "no_workspace"}
        elif current and current["state"] == "awaiting_workspace":
            if provider == "gupshup":
                gupshup_send_text(phone, "O arquivo foi salvo na sua Inbox pessoal. Escolha primeiro a empresa pelo número da lista para enviá-lo como despesa.")
            return {"captured": False, "reason": "workspace_required"}
        else:
            return None

        if not workspace_role(workspace_id, user_id):
            clear_flow(user_id, phone)
            return {"captured": False, "reason": "workspace_access_lost"}

        row = create_expense(document, user_id, workspace_id, caption, f"whatsapp_{provider}")

        amount = (
            f"R$ {row['amount_cents'] / 100:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
            if row["amount_cents"] is not None
            else "valor ainda não identificado"
        )
        merchant = row["merchant"] or "estabelecimento a revisar"
        status_note = (
            "Já registrei e enviei para a empresa."
            if row["status"] == "submitted"
            else "O comprovante foi registrado, mas alguns dados precisam de revisão."
        )
        if provider == "gupshup":
            gupshup_send_text(
                phone,
                f"Comprovante recebido ✅\n{amount} • {merchant}\n"
                f"Empresa: {workspace_name or row['workspace_name']}\n{status_note}\n"
                "Pode enviar o próximo comprovante ou escrever SAIR.",
            )

        if current:
            set_flow(user_id, phone, "capture", workspace_id, {"workspaceName": workspace_name or row["workspace_name"]})

        return {
            "captured": True,
            "expenseId": row["id"],
            "workspaceId": workspace_id,
            "status": row["status"],
            "amountCents": row["amount_cents"],
            "merchant": row["merchant"],
            "category": row["category"],
        }

    with app.app_context():
        ddl = [
            """
            CREATE TABLE IF NOT EXISTS dw_whatsapp_flows (
                id VARCHAR(36) PRIMARY KEY,
                user_id VARCHAR(36) NOT NULL,
                phone_e164 VARCHAR(32) NOT NULL,
                intent VARCHAR(60) NOT NULL,
                state VARCHAR(60) NOT NULL,
                workspace_id VARCHAR(36),
                metadata_json TEXT,
                expires_at TIMESTAMP NOT NULL,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_dw_whatsapp_flows_user ON dw_whatsapp_flows(user_id, phone_e164, expires_at)",
            """
            CREATE TABLE IF NOT EXISTS dw_expense_submissions (
                id VARCHAR(36) PRIMARY KEY,
                workspace_id VARCHAR(36),
                user_id VARCHAR(36) NOT NULL,
                document_id VARCHAR(36) NOT NULL,
                source VARCHAR(80) NOT NULL,
                status VARCHAR(40) NOT NULL DEFAULT 'submitted',
                expense_date DATE,
                amount_cents INTEGER,
                currency VARCHAR(16) NOT NULL DEFAULT 'BRL',
                merchant VARCHAR(180),
                category VARCHAR(80),
                trip_label VARCHAR(180),
                cost_center VARCHAR(120),
                purpose VARCHAR(500),
                caption TEXT,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS dw_expense_policy_limits (
                workspace_id VARCHAR(36) NOT NULL,
                category VARCHAR(80) NOT NULL,
                currency VARCHAR(16) NOT NULL,
                max_receipt_cents INTEGER NOT NULL,
                updated_by VARCHAR(36) NOT NULL,
                updated_at TIMESTAMP NOT NULL,
                PRIMARY KEY (workspace_id, category, currency)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS dw_expense_trip_budgets (
                workspace_id VARCHAR(36) NOT NULL,
                trip_label VARCHAR(180) NOT NULL,
                currency VARCHAR(16) NOT NULL,
                start_date DATE NOT NULL,
                end_date DATE NOT NULL,
                budget_cents INTEGER NOT NULL,
                updated_by VARCHAR(36) NOT NULL,
                updated_at TIMESTAMP NOT NULL,
                PRIMARY KEY (workspace_id, trip_label, currency, start_date, end_date)
            )
            """,
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_dw_expense_document ON dw_expense_submissions(document_id)",
            "CREATE INDEX IF NOT EXISTS idx_dw_expense_workspace ON dw_expense_submissions(workspace_id, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_dw_expense_user ON dw_expense_submissions(user_id, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_dw_expense_status ON dw_expense_submissions(workspace_id, status, created_at)",
        ]
        for statement in ddl:
            db.session.execute(text(statement))
        db.session.commit()

    # V1 advisory limits per receipt, category and currency. No defaults:
    # each company explicitly configures its own amounts.
    policy_categories = {"alimentacao", "transporte", "hospedagem", "passagem", "material", "servico", "outros"}

    def policy_access(workspace_id, write=False):
        role = workspace_role(workspace_id, request.user.id)
        if not role:
            return fail("Workspace não encontrado ou sem acesso.", 404)
        allowed = {"owner", "admin"} if write else {"owner", "admin", "manager"}
        if role not in allowed:
            return fail("Sem permissão para esta operação de políticas.", 403)
        return None

    @app.get("/api/workspaces/<workspace_id>/expenses/policies")
    @auth_required
    def list_expense_policies(workspace_id):
        denied = policy_access(workspace_id)
        if denied is not None:
            return denied
        rows = db.session.execute(text("""
            SELECT category, currency, max_receipt_cents, updated_at
              FROM dw_expense_policy_limits WHERE workspace_id = :w
             ORDER BY category, currency
        """), {"w": workspace_id}).mappings().all()
        return jsonify({"success": True, "mode": "advisory",
            "limits": [{"category": r["category"], "currency": r["currency"],
                        "maxReceiptCents": r["max_receipt_cents"], "updatedAt": iso(r["updated_at"])}
                       for r in rows]})

    @app.put("/api/workspaces/<workspace_id>/expenses/policies/<category>/<currency>")
    @auth_required
    def put_expense_policy(workspace_id, category, currency):
        denied = policy_access(workspace_id, write=True)
        if denied is not None:
            return denied
        currency = currency.upper()
        if category not in policy_categories or not re.fullmatch(r"[A-Z]{3}", currency):
            return fail("Categoria ou moeda inválida.", 400)
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"maxReceiptCents"}:
            return fail("Informe somente maxReceiptCents em centavos, ou null para remover.", 400)
        limit = body["maxReceiptCents"]
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 1000000000):
            return fail("Limite deve ser um inteiro positivo em centavos.", 400)
        params = {"w": workspace_id, "category": category, "currency": currency}
        if limit is None:
            db.session.execute(text("""
                DELETE FROM dw_expense_policy_limits
                 WHERE workspace_id = :w AND category = :category AND currency = :currency
            """), params)
        else:
            params.update({"limit": limit, "actor": request.user.id, "now": now()})
            db.session.execute(text("""
                INSERT INTO dw_expense_policy_limits
                    (workspace_id, category, currency, max_receipt_cents, updated_by, updated_at)
                VALUES (:w, :category, :currency, :limit, :actor, :now)
                ON CONFLICT (workspace_id, category, currency) DO UPDATE SET
                    max_receipt_cents = excluded.max_receipt_cents,
                    updated_by = excluded.updated_by, updated_at = excluded.updated_at
            """), params)
        db.session.commit()
        log("expense.policy.updated", request.user.id, "workspace", workspace_id,
            {"category": category, "currency": currency, "maxReceiptCents": limit})
        return jsonify({"success": True, "category": category, "currency": currency,
                        "maxReceiptCents": limit, "mode": "advisory"})

    @app.get("/api/workspaces/<workspace_id>/expenses/compliance")
    @auth_required
    def expense_compliance(workspace_id):
        denied = policy_access(workspace_id)
        if denied is not None:
            return denied
        # Evaluate only receipts explicitly submitted to this workspace.
        # Current policy comparison is not a historical policy verdict.
        # Unknown amounts remain unknown; never convert between currencies.
        rows = db.session.execute(text("""
            SELECT e.id, e.category, e.currency, e.amount_cents, e.status,
                   p.max_receipt_cents, d.name AS document_name
              FROM dw_expense_submissions e
              JOIN dw_expense_policy_limits p ON p.workspace_id = e.workspace_id
                AND p.category = e.category AND p.currency = e.currency
              JOIN documents d ON d.id = e.document_id AND d.user_id = e.user_id
             WHERE e.workspace_id = :w
               AND (e.amount_cents IS NULL OR e.amount_cents > p.max_receipt_cents)
             ORDER BY e.created_at DESC, e.id DESC LIMIT 101
        """), {"w": workspace_id}).mappings().all()
        return jsonify({"success": True, "mode": "advisory", "policyBasis": "current",
                        "hasMore": len(rows) > 100,
                        "findings": [{
                            "expenseId": r["id"], "documentName": r["document_name"],
                            "category": r["category"], "currency": r["currency"],
                            "amountCents": r["amount_cents"], "maxReceiptCents": r["max_receipt_cents"],
                            "status": r["status"],
                            "reason": "missing_amount" if r["amount_cents"] is None else "over_limit",
                        } for r in rows[:100]]})

    @app.put("/api/workspaces/<workspace_id>/expenses/trip-budgets")
    @auth_required
    def put_trip_budget(workspace_id):
        denied = policy_access(workspace_id, write=True)
        if denied is not None:
            return denied
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"tripLabel", "currency", "start", "end", "budgetCents"}:
            return fail("Informe viagem, moeda, início, fim e orçamento em centavos.", 400)
        trip = body["tripLabel"]
        currency = body["currency"]
        if not isinstance(trip, str) or not trip.strip() or len(trip.strip()) > 180:
            return fail("Nome da viagem inválido.", 400)
        if not isinstance(currency, str) or not re.fullmatch(r"[A-Za-z]{3}", currency):
            return fail("Moeda inválida.", 400)
        try:
            start = dt.date.fromisoformat(body["start"])
            end = dt.date.fromisoformat(body["end"])
            if start.isoformat() != body["start"] or end.isoformat() != body["end"]:
                raise ValueError()
            if end < start or (end - start).days > 365:
                raise ValueError()
        except (ValueError, TypeError):
            return fail("Informe período de até 366 dias em AAAA-MM-DD.", 400)
        budget = body["budgetCents"]
        if budget is not None and (type(budget) is not int or not 1 <= budget <= 1000000000):
            return fail("Orçamento deve ser inteiro positivo em centavos, ou null para remover.", 400)
        params = {"w": workspace_id, "trip": trip.strip(), "currency": currency.upper(),
                  "start": start.isoformat(), "end": end.isoformat()}
        if budget is None:
            db.session.execute(text("""
                DELETE FROM dw_expense_trip_budgets
                 WHERE workspace_id = :w AND trip_label = :trip AND currency = :currency
                   AND start_date = :start AND end_date = :end
            """), params)
        else:
            params.update({"budget": budget, "actor": request.user.id, "now": now()})
            db.session.execute(text("""
                INSERT INTO dw_expense_trip_budgets
                    (workspace_id, trip_label, currency, start_date, end_date, budget_cents, updated_by, updated_at)
                VALUES (:w, :trip, :currency, :start, :end, :budget, :actor, :now)
                ON CONFLICT (workspace_id, trip_label, currency, start_date, end_date) DO UPDATE SET
                    budget_cents = excluded.budget_cents, updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
            """), params)
        db.session.commit()
        log("expense.trip_budget.updated", request.user.id, "workspace", workspace_id,
            {"tripLabel": params["trip"], "currency": params["currency"],
             "start": params["start"], "end": params["end"], "budgetCents": budget})
        return jsonify({"success": True, "mode": "advisory"})

    @app.get("/api/workspaces/<workspace_id>/expenses/trip-budgets")
    @auth_required
    def list_trip_budgets(workspace_id):
        denied = policy_access(workspace_id)
        if denied is not None:
            return denied
        # Each budget is an independent date window; overlapping windows
        # are not summed. Exact trip labels and currencies avoid false matches.
        # A missing amount is counted separately and never treated as known.
        rows = db.session.execute(text("""
            WITH budgets AS (
                SELECT * FROM dw_expense_trip_budgets WHERE workspace_id = :w
                 ORDER BY start_date DESC, trip_label, currency, end_date DESC LIMIT 101
            )
            SELECT b.trip_label, b.currency, b.start_date, b.end_date, b.budget_cents,
                   COUNT(e.id) AS receipt_count,
                   COALESCE(SUM(CASE WHEN e.status = 'approved' THEN e.amount_cents ELSE 0 END), 0) AS approved_cents,
                   COALESCE(SUM(CASE WHEN e.status IN ('submitted', 'needs_review') THEN e.amount_cents ELSE 0 END), 0) AS pending_cents,
                   COALESCE(SUM(CASE WHEN e.status = 'rejected' THEN e.amount_cents ELSE 0 END), 0) AS rejected_cents,
                   SUM(CASE WHEN e.id IS NOT NULL AND e.status IN ('approved', 'submitted', 'needs_review')
                             AND e.amount_cents IS NULL THEN 1 ELSE 0 END) AS missing_count
              FROM budgets b
              LEFT JOIN dw_expense_submissions e ON e.workspace_id = b.workspace_id
                AND e.trip_label = b.trip_label AND e.currency = b.currency
                AND COALESCE(e.expense_date, DATE(e.created_at)) BETWEEN b.start_date AND b.end_date
             GROUP BY b.trip_label, b.currency, b.start_date, b.end_date, b.budget_cents
             ORDER BY b.start_date DESC, b.trip_label, b.currency, b.end_date DESC
        """), {"w": workspace_id}).mappings().all()
        items = []
        for row in rows[:100]:
            approved = int(row["approved_cents"])
            pending = int(row["pending_cents"])
            committed = approved + pending
            missing = int(row["missing_count"])
            budget = int(row["budget_cents"])
            items.append({"tripLabel": row["trip_label"], "currency": row["currency"],
                          "start": iso(row["start_date"]), "end": iso(row["end_date"]),
                          "budgetCents": budget, "receiptCount": int(row["receipt_count"]),
                          "approvedCents": approved, "pendingCents": pending,
                          "rejectedCents": int(row["rejected_cents"]), "committedCents": committed,
                          "remainingKnownCents": budget - committed, "missingAmountCount": missing,
                          "overBudget": committed > budget, "incomplete": missing > 0})
        return jsonify({"success": True, "mode": "advisory",
                        "dateBasis": "expense_date_or_submission_date",
                        "matchBasis": "exact_trip_label_and_currency",
                        "hasMore": len(rows) > 100, "budgets": items})

    @app.get("/api/workspaces/<workspace_id>/expenses/duplicates")
    @auth_required
    def workspace_expense_duplicates(workspace_id):
        # Exact content matches are a review signal, not proof of fraud.
        # Do not expose hashes, personal Inbox records, or other companies.
        role = workspace_role(workspace_id, request.user.id)
        if not role:
            return fail("Workspace não encontrado ou sem acesso.", 404)
        if role not in {"owner", "admin", "manager"}:
            return fail("Somente gestores podem consultar duplicidades da empresa.", 403)
        rows = db.session.execute(text("""
            WITH scoped AS (
                SELECT e.id, e.user_id, e.document_id, e.amount_cents, e.currency,
                       e.status, e.created_at, d.file_hash, d.name AS document_name
                  FROM dw_expense_submissions e
                  JOIN documents d ON d.id = e.document_id AND d.user_id = e.user_id
                 WHERE e.workspace_id = :w
                   AND d.file_hash IS NOT NULL AND LENGTH(d.file_hash) = 64
            ), repeated AS (
                SELECT file_hash, COUNT(*) AS matches, MAX(created_at) AS latest
                  FROM scoped
                 GROUP BY file_hash
                HAVING COUNT(*) > 1
                 ORDER BY latest DESC, file_hash
                 LIMIT 51
            ), ranked AS (
                SELECT s.*, r.matches, r.latest,
                       ROW_NUMBER() OVER (PARTITION BY s.file_hash ORDER BY s.created_at DESC, s.id) AS position
                  FROM scoped s
                  JOIN repeated r ON r.file_hash = s.file_hash
            )
            SELECT id, user_id, document_id, amount_cents, currency, status,
                   created_at, document_name, file_hash, matches, latest
              FROM ranked
             WHERE position <= 10
             ORDER BY latest DESC, file_hash, position
        """), {"w": workspace_id}).mappings().all()
        groups = {}
        for row in rows:
            group = groups.setdefault(row["file_hash"], {
                "reason": "identical_file_content",
                "matchCount": int(row["matches"]),
                "receipts": [],
            })
            group["receipts"].append({
                "expenseId": row["id"],
                "documentId": row["document_id"],
                "employeeId": row["user_id"],
                "documentName": row["document_name"],
                "amountCents": row["amount_cents"],
                "currency": row["currency"],
                "status": row["status"],
                "createdAt": iso(row["created_at"]),
            })
        visible = list(groups.values())
        return jsonify({
            "success": True, "groups": visible[:50], "hasMore": len(visible) > 50,
            "matchType": "exact_file_only", "reviewRequired": True,
        })

    @app.get("/api/expenses/mine")
    @auth_required
    def list_my_expenses():
        rows = db.session.execute(text("""
            SELECT e.*, d.name AS document_name, w.name AS workspace_name,
                   u.name AS employee_name, u.email AS employee_email
              FROM dw_expense_submissions e
              JOIN documents d ON d.id = e.document_id
              LEFT JOIN dw_workspaces w ON w.id = e.workspace_id
              LEFT JOIN users u ON u.id = e.user_id
             WHERE e.user_id = :u
             ORDER BY e.created_at DESC
             LIMIT 100
        """), {"u": request.user.id}).mappings().all()
        return jsonify({"success": True, "expenses": [expense_payload(row) for row in rows]})

    @app.get("/api/workspaces/<workspace_id>/expenses")
    @auth_required
    def list_workspace_expenses(workspace_id):
        role = workspace_role(workspace_id, request.user.id)
        if not role:
            return fail("Workspace não encontrado ou sem acesso.", 404)

        status_filter = clean(request.args.get("status"), 40)
        clauses = ["e.workspace_id = :w"]
        params = {"w": workspace_id}
        if role == "member":
            clauses.append("e.user_id = :u")
            params["u"] = request.user.id
        if status_filter:
            clauses.append("e.status = :status")
            params["status"] = status_filter

        where = " AND ".join(clauses)
        rows = db.session.execute(text(f"""
            SELECT e.*, d.name AS document_name, w.name AS workspace_name,
                   u.name AS employee_name, u.email AS employee_email
              FROM dw_expense_submissions e
              JOIN documents d ON d.id = e.document_id
              LEFT JOIN dw_workspaces w ON w.id = e.workspace_id
              LEFT JOIN users u ON u.id = e.user_id
             WHERE {where}
             ORDER BY e.created_at DESC
             LIMIT 250
        """), params).mappings().all()

        visible_rows = list(rows)
        total_cents = sum(int(row["amount_cents"] or 0) for row in visible_rows)
        summary = {
            "count": len(visible_rows),
            "totalCents": total_cents,
            "needsReview": sum(1 for row in visible_rows if row["status"] == "needs_review"),
            "submitted": sum(1 for row in visible_rows if row["status"] == "submitted"),
            "approved": sum(1 for row in visible_rows if row["status"] == "approved"),
            "rejected": sum(1 for row in visible_rows if row["status"] == "rejected"),
        }
        return jsonify({
            "success": True,
            "role": role,
            "summary": summary,
            "expenses": [expense_payload(row) for row in visible_rows],
        })

    @app.get("/api/workspaces/<workspace_id>/expenses/report")
    @auth_required
    def workspace_expense_report(workspace_id):
        role = workspace_role(workspace_id, request.user.id)
        if role not in {"owner", "admin", "manager", "member"}:
            return fail("Workspace não encontrado ou sem acesso.", 404)

        # Expense date is preferred. For undated receipts, use submission date;
        # this explicit fallback avoids silently dropping reviewable items.
        today = dt.datetime.utcnow().date()
        start_raw = request.args.get("start", today.replace(day=1).isoformat())
        end_raw = request.args.get("end", today.isoformat())
        try:
            start = dt.date.fromisoformat(start_raw)
            end = dt.date.fromisoformat(end_raw)
            if start.isoformat() != start_raw or end.isoformat() != end_raw:
                raise ValueError()
            if end < start or (end - start).days > 365:
                raise ValueError()
        except (ValueError, TypeError):
            return fail("Informe start e end no formato AAAA-MM-DD, com período de até 366 dias.", 400)

        group_by = request.args.get("groupBy", "trip")
        groups = {
            "trip": ("COALESCE(NULLIF(e.trip_label, ''), 'Sem viagem/projeto')", "NULL"),
            "employee": ("e.user_id", "COALESCE(u.name, 'Funcionário')"),
            "costCenter": ("COALESCE(NULLIF(e.cost_center, ''), 'Sem centro de custo')", "NULL"),
            "category": ("COALESCE(NULLIF(e.category, ''), 'Sem categoria')", "NULL"),
        }
        if group_by not in groups:
            return fail("Agrupamento inválido.", 400)
        group_expr, label_expr = groups[group_by]
        currency_expr = "COALESCE(NULLIF(e.currency, ''), 'BRL')"
        clauses = [
            "e.workspace_id = :w",
            "COALESCE(e.expense_date, DATE(e.created_at)) >= :start",
            "COALESCE(e.expense_date, DATE(e.created_at)) <= :end",
        ]
        params = {"w": workspace_id, "start": start.isoformat(), "end": end.isoformat()}
        if role == "member":
            clauses.append("e.user_id = :u")
            params["u"] = request.user.id
        where = " AND ".join(clauses)
        aggregates = """
            COUNT(*) AS receipt_count,
            SUM(CASE WHEN e.amount_cents IS NULL THEN 1 ELSE 0 END) AS missing_amount_count,
            SUM(CASE WHEN e.status = 'needs_review' THEN 1 ELSE 0 END) AS needs_review_count,
            SUM(CASE WHEN e.status = 'submitted' THEN 1 ELSE 0 END) AS submitted_count,
            SUM(CASE WHEN e.status = 'approved' THEN 1 ELSE 0 END) AS approved_count,
            SUM(CASE WHEN e.status = 'rejected' THEN 1 ELSE 0 END) AS rejected_count,
            SUM(CASE WHEN e.status = 'approved' THEN COALESCE(e.amount_cents, 0) ELSE 0 END) AS approved_cents,
            SUM(CASE WHEN e.status IN ('submitted','needs_review') THEN COALESCE(e.amount_cents, 0) ELSE 0 END) AS pending_cents,
            SUM(CASE WHEN e.status = 'rejected' THEN COALESCE(e.amount_cents, 0) ELSE 0 END) AS rejected_cents
        """
        rows = db.session.execute(text(f"""
            SELECT {group_expr} AS group_key, {label_expr} AS group_label,
                   {currency_expr} AS currency, {aggregates}
              FROM dw_expense_submissions e
              LEFT JOIN users u ON u.id = e.user_id
             WHERE {where}
             GROUP BY {group_expr}, {label_expr if group_by == 'employee' else group_expr}, {currency_expr}
             ORDER BY group_key, currency
             LIMIT 501
        """), params).mappings().all()
        if len(rows) > 500:
            return fail("Muitos grupos no período. Reduza o intervalo.", 400)

        totals = {}
        items = []
        keys = {
            "receiptCount": "receipt_count", "missingAmountCount": "missing_amount_count",
            "needsReviewCount": "needs_review_count", "submittedCount": "submitted_count",
            "approvedCount": "approved_count", "rejectedCount": "rejected_count",
            "approvedCents": "approved_cents", "pendingCents": "pending_cents",
            "rejectedCents": "rejected_cents",
        }
        for row in rows:
            currency = row["currency"]
            values = {key: int(row[column] or 0) for key, column in keys.items()}
            totals.setdefault(currency, {key: 0 for key in keys})
            for key, value in values.items():
                totals[currency][key] += value
            items.append({"groupKey": row["group_key"], "label": row["group_label"] or row["group_key"],
                          "currency": currency, **values})
        return jsonify({
            "success": True, "role": role, "groupBy": group_by,
            "start": start.isoformat(), "end": end.isoformat(),
            "dateBasis": "expense_date_or_submission_date",
            "totalsByCurrency": [{"currency": currency, **values} for currency, values in sorted(totals.items())],
            "groups": items,
        })

    @app.patch("/api/workspaces/<workspace_id>/expenses/<expense_id>")
    @auth_required
    def update_workspace_expense(workspace_id, expense_id):
        role = workspace_role(workspace_id, request.user.id)
        if role not in {"owner", "admin", "manager"}:
            return fail("Somente gestores podem revisar despesas.", 403)

        row = db.session.execute(text("""
            SELECT id FROM dw_expense_submissions
             WHERE id = :id AND workspace_id = :w
             LIMIT 1
        """), {"id": expense_id, "w": workspace_id}).first()
        if not row:
            return fail("Despesa não encontrada.", 404)

        body = request.get_json(silent=True) or {}
        status_value = clean(body.get("status"), 40)
        if status_value and status_value not in {"submitted", "needs_review", "approved", "rejected"}:
            return fail("Status de despesa inválido.", 400)

        amount_cents = body.get("amountCents")
        if amount_cents is not None:
            try:
                amount_cents = int(amount_cents)
                if amount_cents < 0:
                    raise ValueError()
            except Exception:
                return fail("Valor da despesa inválido.", 400)

        expense_date = parse_date(body.get("expenseDate")) if "expenseDate" in body else None
        params = {
            "id": expense_id,
            "w": workspace_id,
            "status": status_value or None,
            "amount_cents": amount_cents,
            "merchant": clean(body.get("merchant"), 180) if "merchant" in body else None,
            "category": clean(body.get("category"), 80) if "category" in body else None,
            "trip_label": clean(body.get("tripLabel"), 180) if "tripLabel" in body else None,
            "cost_center": clean(body.get("costCenter"), 120) if "costCenter" in body else None,
            "purpose": clean(body.get("purpose"), 500) if "purpose" in body else None,
            "expense_date": expense_date,
            "updated": now(),
        }

        sets = ["updated_at = :updated"]
        for key, column in [
            ("status", "status"),
            ("amountCents", "amount_cents"),
            ("merchant", "merchant"),
            ("category", "category"),
            ("tripLabel", "trip_label"),
            ("costCenter", "cost_center"),
            ("purpose", "purpose"),
            ("expenseDate", "expense_date"),
        ]:
            if key in body:
                sets.append(f"{column} = :{column}")

        db.session.execute(text(f"""
            UPDATE dw_expense_submissions
               SET {", ".join(sets)}
             WHERE id = :id AND workspace_id = :w
        """), params)
        db.session.commit()
        log("expense.review", request.user.id, "expense", expense_id, {
            "workspace_id": workspace_id,
            "status": status_value or "unchanged",
        })

        updated = db.session.execute(text("""
            SELECT e.*, d.name AS document_name, w.name AS workspace_name,
                   u.name AS employee_name, u.email AS employee_email
              FROM dw_expense_submissions e
              JOIN documents d ON d.id = e.document_id
              LEFT JOIN dw_workspaces w ON w.id = e.workspace_id
              LEFT JOIN users u ON u.id = e.user_id
             WHERE e.id = :id
        """), {"id": expense_id}).mappings().first()
        return jsonify({"success": True, "expense": expense_payload(updated)})

    def attach_document_as_expense(document, user_id, phone, workspace_id, keep_capturing=True):
        """Transforma um documento já salvo em despesa da empresa (pergunta do assistente).

        Depois disso, os próximos arquivos dos próximos minutos vão direto para a
        mesma empresa (modo despesa), sem perguntar de novo.
        """
        if not workspace_role(workspace_id, user_id):
            return None
        existing = db.session.execute(text(
            "SELECT id FROM dw_expense_submissions WHERE document_id = :d LIMIT 1"
        ), {"d": document.id}).first()
        if existing:
            row = db.session.execute(text("""
                SELECT e.*, w.name AS workspace_name FROM dw_expense_submissions e
                  LEFT JOIN dw_workspaces w ON w.id = e.workspace_id WHERE e.id = :id
            """), {"id": existing[0]}).mappings().first()
        else:
            row = create_expense(document, user_id, workspace_id, "", "whatsapp_gupshup")
        if keep_capturing and row:
            set_flow(user_id, phone, "capture", workspace_id, {"workspaceName": row["workspace_name"]})
        return row

    app.extensions["docwallet_expense_workspaces"] = active_workspaces
    app.extensions["docwallet_expense_attach"] = attach_document_as_expense
    app.extensions["docwallet_expense_handle_text"] = handle_whatsapp_text
    app.extensions["docwallet_expense_ingest"] = ingest_whatsapp_document
    print("DocWallet WhatsApp Expenses installed.")
