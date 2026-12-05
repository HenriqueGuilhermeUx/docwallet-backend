def install_whatsapp_assistant(app, db, auth_required, fail, log, Contract=None, generate_contract_content=None):
    """Conversational WhatsApp UX for DocWallet.

    Keeps WhatsApp as an operational front door while preserving the existing
    Inbox, expense, signature and workspace ownership rules.
    """

    import datetime as dt
    import hashlib
    import json
    import os
    import re
    import unicodedata
    import urllib.parse
    import urllib.request
    import uuid

    from flask import jsonify, request
    from sqlalchemy import text

    PUBLIC_URL = (os.environ.get("DOCWALLET_PUBLIC_URL") or "https://trydocwallet.com").rstrip("/")
    CONTRACT_TYPES = [
        ("prestacao_servicos", "Prestação serviços", "Serviços entre contratante e contratado"),
        ("compra_venda", "Compra e venda", "Compra e venda de bem ou direito"),
        ("locacao_comercial", "Locação comercial", "Locação de imóvel para uso comercial"),
        ("emprestimo_p2p", "Empréstimo", "Empréstimo entre partes"),
        ("confissao_divida", "Confissão dívida", "Reconhecimento e pagamento de dívida"),
        ("nda", "NDA", "Acordo de confidencialidade"),
        ("parceria_empresarial", "Parceria", "Parceria entre empresas ou profissionais"),
        ("cessao_direitos", "Cessão direitos", "Transferência de direitos"),
    ]

    def normalize_phone(value):
        digits = re.sub(r"\D+", "", str(value or ""))
        if not digits:
            return ""
        if len(digits) in (10, 11):
            digits = "55" + digits
        return digits

    def now():
        return dt.datetime.utcnow()

    def assistant_flow(user_id, phone):
        try:
            return db.session.execute(text("""
                SELECT id, flow_type, state, data_json, expires_at
                  FROM dw_whatsapp_assistant_flows
                 WHERE user_id = :u
                   AND phone_e164 = :phone
                   AND expires_at > :now
                 ORDER BY updated_at DESC
                 LIMIT 1
            """), {"u": user_id, "phone": normalize_phone(phone), "now": now()}).mappings().first()
        except Exception:
            db.session.rollback()
            return None

    def set_assistant_flow(user_id, phone, flow_type, state, data):
        phone_digits = normalize_phone(phone)
        current = assistant_flow(user_id, phone)
        expires = now() + dt.timedelta(minutes=30)
        payload = json.dumps(data or {}, ensure_ascii=False)
        if current:
            db.session.execute(text("""
                UPDATE dw_whatsapp_assistant_flows
                   SET flow_type = :flow_type,
                       state = :state,
                       data_json = :data,
                       expires_at = :expires,
                       updated_at = :updated
                 WHERE id = :id
            """), {
                "flow_type": flow_type,
                "state": state,
                "data": payload,
                "expires": expires,
                "updated": now(),
                "id": current["id"],
            })
        else:
            db.session.execute(text("""
                INSERT INTO dw_whatsapp_assistant_flows (
                    id, user_id, phone_e164, flow_type, state, data_json,
                    expires_at, created_at, updated_at
                ) VALUES (
                    :id, :u, :phone, :flow_type, :state, :data,
                    :expires, :created, :updated
                )
            """), {
                "id": str(uuid.uuid4()),
                "u": user_id,
                "phone": phone_digits,
                "flow_type": flow_type,
                "state": state,
                "data": payload,
                "expires": expires,
                "created": now(),
                "updated": now(),
            })
        db.session.commit()

    def clear_assistant_flow(user_id, phone):
        db.session.execute(text("""
            DELETE FROM dw_whatsapp_assistant_flows
             WHERE user_id = :u AND phone_e164 = :phone
        """), {"u": user_id, "phone": normalize_phone(phone)})
        db.session.commit()

    def flow_data(row):
        try:
            return json.loads((row or {}).get("data_json") or "{}")
        except Exception:
            return {}

    def command_key(value):
        raw = str(value or "").strip().upper()
        raw = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii")
        raw = re.sub(r"\s+", " ", raw)
        return raw

    def gupshup_config():
        return {
            "api_key": (os.environ.get("GUPSHUP_API_KEY") or "").strip(),
            "source": normalize_phone(os.environ.get("GUPSHUP_BUSINESS_DISPLAY_NUMBER") or ""),
            "app_name": (os.environ.get("GUPSHUP_APP_NAME") or "DocWallet").strip() or "DocWallet",
        }

    def send_message(phone, message):
        config = gupshup_config()
        destination = normalize_phone(phone)
        if not config["api_key"] or not config["source"] or not destination:
            return False

        fields = {
            "channel": "whatsapp",
            "source": config["source"],
            "destination": destination,
            "src.name": config["app_name"],
            "message": json.dumps(message, ensure_ascii=False, separators=(",", ":")),
        }
        req = urllib.request.Request(
            "https://api.gupshup.io/wa/api/v1/msg",
            data=urllib.parse.urlencode(fields).encode("utf-8"),
            method="POST",
            headers={
                "apikey": config["api_key"],
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "User-Agent": "DocWallet-WhatsApp-Assistant/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as response:
                response.read()
            import dw_plans
            dw_plans.record_whatsapp_out(destination)  # cada resposta tem custo na Meta
            return True
        except Exception as exc:
            try:
                log("whatsapp.assistant_send_failed", None, "whatsapp", destination, {"error": str(exc)[:240]})
            except Exception:
                pass
            return False

    def send_text(phone, body, preview=False):
        return send_message(phone, {"type": "text", "text": body, "previewUrl": bool(preview)})

    def send_quick_reply(phone, body, options, message_id=None):
        message = {
            "type": "quick_reply",
            "msgid": message_id or ("dw-qr-" + uuid.uuid4().hex[:10]),
            "content": {"type": "text", "text": body},
            "options": [
                {"type": "text", "title": title[:20], "postbackText": postback}
                for title, postback in options[:3]
            ],
        }
        return send_message(phone, message)

    def send_menu(phone, user_id=None):
        name = first_name(user_id)
        status = status_line(user_id) if user_id else ""
        greeting = f"Oi, {name}!" if name else "Oi!"
        body = greeting + (f" {status}" if status else "") + "\n\nMande um arquivo a qualquer hora ou escolha:"
        message = {
            "type": "list",
            "title": "DocWallet",
            "body": body[:1000],
            "msgid": "docwallet-main-menu",
            "globalButtons": [{"type": "text", "title": "Ver opções"}],
            "items": [{
                "title": "O que você quer fazer",
                "options": [
                    {"type": "text", "title": "Pendências", "description": "O que vence e quem falta assinar", "postbackText": "MENU_PENDENCIAS"},
                    {"type": "text", "title": "Buscar documento", "description": "Eu mando o arquivo aqui", "postbackText": "MENU_BUSCAR"},
                    {"type": "text", "title": "Criar contrato", "description": "Do modelo até a assinatura", "postbackText": "MENU_CONTRATO"},
                    {"type": "text", "title": "Assinaturas", "description": "Acompanhar e lembrar quem falta", "postbackText": "MENU_ASSINAR"},
                    {"type": "text", "title": "Enviar despesa", "description": "Comprovantes para a empresa", "postbackText": "MENU_DESPESA"},
                    {"type": "text", "title": "Minhas despesas", "description": "Status dos últimos reembolsos", "postbackText": "DESPESAS"},
                    {"type": "text", "title": "Ajuda", "description": "Tudo o que dá para fazer aqui", "postbackText": "MENU_AJUDA"},
                ],
            }],
        }
        return send_message(phone, message)

    def send_welcome(phone, user_id):
        name = first_name(user_id)
        return send_quick_reply(
            phone,
            f"Pronto{', ' + name if name else ''}! Seu WhatsApp está ligado ao DocWallet. ✅\n\n"
            "Daqui pra frente é só mandar:\n"
            "• foto de comprovante, eu lanço a despesa\n"
            "• PDF ou foto de documento, eu guardo, leio e aviso antes de vencer\n"
            "• \"cadê o contrato do João?\", eu mando o arquivo\n\n"
            "Experimente agora: mande um documento.",
            [("Criar contrato", "MENU_CONTRATO"), ("Pendências", "MENU_PENDENCIAS"), ("Ver opções", "MENU")],
            "docwallet-welcome",
        )

    def send_help(phone):
        return send_quick_reply(
            phone,
            "Tudo o que dá para fazer por aqui:\n\n"
            "*Mandar arquivo*: foto ou PDF. Eu guardo, leio e aviso vencimentos. Se você é de uma empresa, pergunto se é despesa.\n"
            "*Buscar*: escreva o que procura, ex.: contrato João ou RG Maria. Eu mando o arquivo.\n"
            "*CONTRATO*: crio pelo modelo e envio para assinatura.\n"
            "*PENDÊNCIAS*: o que vence e quem falta assinar.\n"
            "*DESPESA*: modo para mandar vários comprovantes da empresa seguidos.\n"
            "*CANCELAR*: sai de qualquer etapa.\n\n"
            f"Passo a passo com imagens: {PUBLIC_URL}/como-usar",
            [("Pendências", "MENU_PENDENCIAS"), ("Criar contrato", "MENU_CONTRATO"), ("Ver opções", "MENU")],
            "docwallet-help",
        )

    def user_name(user_id):
        if not user_id:
            return None
        row = db.session.execute(
            text("SELECT name FROM users WHERE id = :u LIMIT 1"),
            {"u": user_id},
        ).mappings().first()
        return row["name"] if row else None

    def first_name(user_id):
        name = str(user_name(user_id) or "").strip()
        return name.split()[0][:30] if name else ""

    def money(cents):
        return f"R$ {cents / 100:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")

    def upcoming_alerts(user_id, days=30, limit=3):
        try:
            return db.session.execute(text("""
                SELECT title, due_date
                  FROM document_alert
                 WHERE user_id = :u AND status = 'active'
                 ORDER BY CASE WHEN due_date IS NULL THEN 1 ELSE 0 END, due_date ASC, created_at DESC
                 LIMIT :n
            """), {"u": user_id, "n": limit}).mappings().all()
        except Exception:
            db.session.rollback()
            return []

    def pending_signers(user_id, limit=5):
        """Pedidos em aberto com quem ainda não assinou."""
        try:
            rows = db.session.execute(text("""
                SELECT sr.id AS request_id, sr.title, sr.created_at,
                       sp.id AS party_id, sp.name, sp.email, sp.phone
                  FROM signature_requests sr
                  JOIN signature_parties sp ON sp.request_id = sr.id
                 WHERE sr.user_id = :u
                   AND sr.status NOT IN ('completed', 'cancelled')
                   AND sp.status <> 'signed'
                 ORDER BY sr.created_at DESC
                 LIMIT 40
            """), {"u": user_id}).mappings().all()
        except Exception:
            db.session.rollback()
            return []
        grouped = []
        index = {}
        for row in rows:
            if row["request_id"] not in index:
                if len(grouped) >= limit:
                    continue
                index[row["request_id"]] = {"id": row["request_id"], "title": row["title"], "created_at": row["created_at"], "parties": []}
                grouped.append(index[row["request_id"]])
            index[row["request_id"]]["parties"].append(dict(row))
        return grouped

    def days_ago(value):
        try:
            when = value if isinstance(value, dt.datetime) else dt.datetime.fromisoformat(str(value).replace(" ", "T").rstrip("Z"))
            days = (now() - when).days
        except Exception:
            return ""
        return "hoje" if days <= 0 else ("ontem" if days == 1 else f"há {days} dias")

    def fmt_date(value):
        if not value:
            return ""
        try:
            d = value if hasattr(value, "strftime") else dt.date.fromisoformat(str(value)[:10])
            return d.strftime("%d/%m")
        except Exception:
            return ""

    def status_line(user_id):
        sigs = pending_signature_count(user_id)
        alerts = alert_count(user_id)
        bits = []
        if sigs:
            bits.append(f"{sigs} assinatura{'s' if sigs > 1 else ''} esperando")
        if alerts:
            bits.append(f"{alerts} aviso{'s' if alerts > 1 else ''} de documento")
        if not bits:
            return "Nada pendente por aqui."
        return "Você tem " + " e ".join(bits) + "."

    def pending_signature_count(user_id):
        try:
            return int(db.session.execute(text("""
                SELECT COUNT(*)
                  FROM signature_requests
                 WHERE user_id = :u
                   AND status NOT IN ('completed', 'cancelled')
            """), {"u": user_id}).scalar() or 0)
        except Exception:
            db.session.rollback()
            return 0

    def alert_count(user_id):
        try:
            return int(db.session.execute(text("""
                SELECT COUNT(*)
                  FROM document_alert
                 WHERE user_id = :u
                   AND status = 'active'
            """), {"u": user_id}).scalar() or 0)
        except Exception:
            db.session.rollback()
            return 0

    def recent_document_summary(document_id, user_id):
        try:
            row = db.session.execute(text("""
                SELECT document_type, title, issuer, summary, confidence
                  FROM document_intelligence
                 WHERE document_id = :d
                   AND user_id = :u
                   AND is_current = TRUE
                 ORDER BY created_at DESC
                 LIMIT 1
            """), {"d": document_id, "u": user_id}).mappings().first()
            return row
        except Exception:
            db.session.rollback()
            return None

    def reply_unlinked(phone, had_file=False):
        lead = (
            "Não guardei esse arquivo porque este número ainda não está ligado a uma conta DocWallet.\n\n"
            if had_file else "Oi! Aqui é o DocWallet. "
        )
        return send_quick_reply(
            phone,
            lead + "Para eu guardar documentos, lançar despesas e mandar contratos para assinatura, ligue este número à sua conta. Leva 1 minuto.",
            [("Já tenho conta", "UNLINKED_HELP"), ("Criar conta grátis", "UNLINKED_SITE")],
            "docwallet-unlinked",
        )

    def send_document_help(phone):
        return send_quick_reply(
            phone,
            "Pode mandar o PDF ou a foto aqui mesmo. Quando o número está vinculado, o arquivo entra na sua Inbox e segue para análise. Para gasto de empresa, use DESPESA antes de enviar.",
            [
                ("Enviar despesa", "MENU_DESPESA"),
                ("Ver Inbox", "MENU_BUSCAR"),
                ("Menu", "MENU"),
            ],
            "docwallet-document-help",
        )

    def send_contract_type_menu(phone):
        options = []
        for contract_type, title, description in CONTRACT_TYPES:
            options.append({
                "type": "text",
                "title": title[:24],
                "description": description[:72],
                "postbackText": f"CONTRACT_TYPE:{contract_type}",
            })
        return send_message(phone, {
            "type": "list",
            "title": "Criar contrato",
            "body": "Escolha o tipo de contrato. Depois vou pedir as duas partes e o objeto/descrição.",
            "footer": "Envie CANCELAR a qualquer momento",
            "msgid": "docwallet-contract-type",
            "globalButtons": [{"type": "text", "title": "Escolher modelo"}],
            "items": [{"title": "Modelos", "options": options}],
        })

    def start_contract_flow(user_id, phone):
        if not Contract or not generate_contract_content:
            send_text(phone, f"Abra {PUBLIC_URL}/modelos para criar seu contrato.", preview=True)
            return True
        set_assistant_flow(user_id, phone, "contract", "choose_type", {})
        send_contract_type_menu(phone)
        return True

    def create_contract_from_flow(user_id, phone, flow):
        if not Contract or not generate_contract_content:
            raise RuntimeError("Serviço de contratos indisponível.")
        data = flow_data(flow)
        contract_type = data.get("contract_type") or "prestacao_servicos"
        party_a = str(data.get("party_a") or "").strip()
        party_b = str(data.get("party_b") or "").strip()
        description = str(data.get("description") or "").strip()
        if not party_a or not party_b or not description:
            raise RuntimeError("Dados insuficientes para criar o contrato.")

        title, content = generate_contract_content(contract_type, party_a, party_b, description)
        # Claim the exact reviewed draft in the same transaction as the insert.
        # A replay or concurrent confirmation must not create another contract.
        claimed = db.session.execute(text("""
            DELETE FROM dw_whatsapp_assistant_flows
             WHERE id = :id AND user_id = :u AND phone_e164 = :phone
               AND flow_type = 'contract' AND state = 'review'
               AND data_json = :data AND expires_at > :now
        """), {"id": flow["id"], "u": user_id, "phone": normalize_phone(phone),
               "data": flow["data_json"], "now": now()})
        if claimed.rowcount != 1:
            db.session.rollback()
            return None
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        contract = Contract(
            user_id=user_id,
            contract_type=contract_type,
            title=title,
            party_a=party_a,
            party_b=party_b,
            description=description,
            content=content,
            content_hash=content_hash,
        )
        db.session.add(contract)
        db.session.commit()
        try:
            log("contract.create.whatsapp", user_id, "contract", contract.id, {
                "contract_type": contract_type,
                "content_hash": content_hash,
            })
        except Exception:
            pass
        return contract

    def continue_contract_flow(user_id, phone, body, key, flow):
        if not flow or flow["flow_type"] != "contract":
            return False

        state = flow["state"]
        data = flow_data(flow)

        if state == "choose_type":
            raw = str(body or "").strip()
            selected = raw.split(":", 1)[1] if raw.upper().startswith("CONTRACT_TYPE:") and ":" in raw else ""
            valid = {item[0] for item in CONTRACT_TYPES}
            if selected not in valid:
                typed = {command_key(item[0].replace("_", " ")): item[0] for item in CONTRACT_TYPES}
                typed.update({command_key(item[1]): item[0] for item in CONTRACT_TYPES})
                selected = typed.get(key, "")
            if selected not in valid:
                send_contract_type_menu(phone)
                return True
            data["contract_type"] = selected
            set_assistant_flow(user_id, phone, "contract", "party_a", data)
            send_text(phone, "Ótimo. Quem é a Parte A? Envie o nome completo da pessoa ou empresa.")
            return True

        if state == "party_a":
            value = str(body or "").strip()
            if len(value) < 2:
                send_text(phone, "Envie o nome completo da Parte A.")
                return True
            data["party_a"] = value[:255]
            set_assistant_flow(user_id, phone, "contract", "party_b", data)
            send_text(phone, "Agora informe a Parte B — nome completo da pessoa ou empresa.")
            return True

        if state == "party_b":
            value = str(body or "").strip()
            if len(value) < 2:
                send_text(phone, "Envie o nome completo da Parte B.")
                return True
            data["party_b"] = value[:255]
            set_assistant_flow(user_id, phone, "contract", "description", data)
            send_text(
                phone,
                "Descreva o objeto do contrato e as condições principais. Ex.: prestação de consultoria mensal por R$ 5.000 durante 12 meses.",
            )
            return True

        if state == "description":
            value = str(body or "").strip()
            if len(value) < 8:
                send_text(phone, "Descreva um pouco melhor o objeto/condições do contrato.")
                return True
            data["description"] = value[:4000]
            data["review_nonce"] = uuid.uuid4().hex.upper()
            set_assistant_flow(user_id, phone, "contract", "review", data)
            # Keep the complete conditions in the persisted draft. Send the full
            # review as text (split to fit WhatsApp limits), then the action buttons.
            title = next((item[1] for item in CONTRACT_TYPES if item[0] == data["contract_type"]), "Contrato")
            review = f"Confira os dados da minuta:\nModelo: {title}\nParte A: {data['party_a']}\nParte B: {data['party_b']}\nCondições:\n{data['description']}"
            delivered = True
            for offset in range(0, len(review), 3500):
                delivered = send_text(phone, review[offset:offset + 3500]) and delivered
            if delivered:
                send_quick_reply(phone,
                    "Confira os dados acima. Confirmar cria uma minuta, sem assinar ou enviar a terceiros. Revise o contrato completo no site antes de enviar.",
                    [("Confirmar minuta", "CONTRACT_CONFIRM:" + data["review_nonce"]), ("Editar condições", "CONTRACT_EDIT:" + data["review_nonce"]), ("Cancelar", "CANCELAR")],
                    "docwallet-contract-review")
            return True

        if state == "review":
            nonce = data.get("review_nonce", "")
            if key.startswith(("CONTRACT_CONFIRM:", "CONTRACT_EDIT:")) and (not nonce or key.split(":", 1)[1] != nonce):
                send_text(phone, "Este botão pertence a uma revisão anterior. Use a revisão mais recente.")
                return True
            if key in {"CONTRACT_EDIT", "EDITAR CONDICOES", "CONTRACT_EDIT:" + nonce}:
                data.pop("description", None)
                set_assistant_flow(user_id, phone, "contract", "description", data)
                send_text(phone, "Envie novamente as condições completas do contrato. Para trocar as partes ou o modelo, digite CANCELAR e comece outro contrato.")
                return True
            if key not in {"CONTRACT_CONFIRM", "CONFIRMAR MINUTA", "CONTRACT_CONFIRM:" + nonce}:
                send_text(phone, "Digite CONFIRMAR MINUTA para criar o rascunho, EDITAR CONDIÇÕES para alterar as condições ou CANCELAR para sair.")
                return True
            try:
                contract = create_contract_from_flow(user_id, phone, flow)
                if contract is None:
                    send_text(phone, "Essa revisão já foi concluída, alterada ou expirou. Digite CONTRATO para começar novamente.")
                    return True
                send_quick_reply(
                    phone,
                    f"Contrato criado. ✅\n*{contract.title}*\n{contract.party_a} e {contract.party_b}\n\n"
                    f"Quer mandar para assinatura agora? Se preferir revisar o texto antes, ele está em {PUBLIC_URL}/modelos",
                    [
                        ("Enviar p/ assinar", f"CONTRACT_SIGN:{contract.id}"),
                        ("Agora não", "MENU"),
                    ],
                    "docwallet-contract-created",
                )
            except Exception as exc:
                db.session.rollback()
                send_text(phone, "Não consegui criar a minuta agora. Confira seus contratos no site antes de tentar novamente.")
            return True

        return False

    def send_signature_status(phone, user_id):
        groups = pending_signers(user_id)
        if not groups:
            return send_quick_reply(
                phone,
                "Nenhuma assinatura esperando. Quer mandar um contrato para assinar?",
                [("Criar contrato", "MENU_CONTRATO"), ("Ver opções", "MENU")],
                "docwallet-signature-status",
            )
        lines = ["*Esperando assinatura:*"]
        for g in groups:
            names = ", ".join(p["name"].split()[0] for p in g["parties"][:4])
            lines.append(f"• {g['title'][:60]}: falta {names} (enviado {days_ago(g['created_at'])})")
        lines.append("\nPosso mandar um lembrete agora para quem falta.")
        return send_quick_reply(
            phone,
            "\n".join(lines),
            [("Lembrar quem falta", "SIGN_REMIND_ALL"), ("Criar contrato", "MENU_CONTRATO"), ("Ver opções", "MENU")],
            "docwallet-signature-status",
        )

    def remind_all(phone, user_id):
        invite = app.extensions.get("docwallet_signature_invite")
        groups = pending_signers(user_id)
        if not invite or not groups:
            send_text(phone, "Não encontrei ninguém para lembrar agora.")
            return True
        sent, skipped = 0, 0
        for g in groups:
            for party in g["parties"][:10]:
                channel = "whatsapp" if party.get("phone") else ("email" if party.get("email") else None)
                if not channel:
                    skipped += 1
                    continue
                result = invite(user_id, g["id"], party["party_id"], channel, reminder=True)
                if result.get("success") and result.get("mode") != "share_link":
                    sent += 1
                else:
                    skipped += 1
        msg = f"Lembrete enviado para {sent} pessoa{'s' if sent != 1 else ''}. ✅"
        if skipped:
            msg += f"\n{skipped} sem WhatsApp ou e-mail cadastrado; dá para reenviar pelo site em {PUBLIC_URL}/assinaturas"
        send_quick_reply(phone, msg, [("Ver opções", "MENU")], "docwallet-remind-done")
        return True

    def send_pending_status(phone, user_id):
        alerts = upcoming_alerts(user_id)
        groups = pending_signers(user_id, limit=3)
        if not alerts and not groups:
            return send_quick_reply(
                phone,
                "Tudo em dia. ✅ Nenhum documento vencendo e nenhuma assinatura esperando.",
                [("Buscar documento", "MENU_BUSCAR"), ("Ver opções", "MENU")],
                "docwallet-pending-status",
            )
        lines = []
        if alerts:
            lines.append("*Documentos:*")
            for a in alerts:
                when = fmt_date(a["due_date"])
                lines.append(f"• {a['title'][:70]}" + (f", vence {when}" if when else ""))
        if groups:
            lines.append("*Assinaturas:*")
            for g in groups:
                names = ", ".join(p["name"].split()[0] for p in g["parties"][:3])
                lines.append(f"• {g['title'][:60]}: falta {names}")
        options = [("Lembrar quem falta", "SIGN_REMIND_ALL")] if groups else []
        options += [("Buscar documento", "MENU_BUSCAR"), ("Ver opções", "MENU")]
        return send_quick_reply(phone, "\n".join(lines)[:1000], options[:3], "docwallet-pending-status")

    def search_query(body):
        # Deliberately bounded command grammar: never treat arbitrary chat or a
        # contract answer as a database search. Preserve the original accents.
        raw = str(body or "").strip()
        match = re.match(r"^(?:buscar|procurar|localizar)\s+(.+)$", raw, re.I | re.S)
        if not match:
            match = re.match(r"^(?:cad[eê]|onde est[aá])\s+(.+)$", raw, re.I | re.S)
        if not match:
            return None
        return match.group(1).strip(" ?!\t\r\n")

    def search_owned_documents(user_id, query):
        # Mirrors /api/documents ownership. Never expand to coworkers' files,
        # even for a manager. No raw text, storage path or public download URL.
        if not user_id:
            return []
        words = re.findall(r"[\w-]+", str(query or "")[:160].lower(), flags=re.UNICODE)
        stop = {"o", "a", "os", "as", "um", "uma", "de", "da", "do", "dos", "das", "meu", "minha", "meus", "minhas",
                "documento", "documentos", "arquivo", "me", "manda", "mande", "envia", "envie", "por", "favor",
                "o", "e", "em", "no", "na", "pra", "para", "cade", "cadê", "onde", "esta", "está", "quero", "preciso"}
        terms = list(dict.fromkeys(w for w in words if len(w) >= 2 and w not in stop))[:6]
        if not terms:
            return []
        params = {"u": user_id}
        predicates = []
        for i, term in enumerate(terms):
            param = f"term{i}"
            params[param] = "%" + term.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
            fields = ("d.name", "d.original_filename", "d.doc_type", "d.category")
            direct = " OR ".join(f"LOWER(COALESCE({field}, '')) LIKE :{param} ESCAPE '!'" for field in fields)
            intel = " OR ".join(f"LOWER(COALESCE(i.{field}, '')) LIKE :{param} ESCAPE '!'" for field in ("title", "issuer", "document_type"))
            predicates.append(f"({direct} OR EXISTS (SELECT 1 FROM document_intelligence i WHERE i.document_id = d.id AND i.user_id = :u AND i.is_current = TRUE AND ({intel})))")
        sql = """
            SELECT d.id, d.name, d.doc_type, d.created_at, d.original_filename, d.stored_filename, d.file_path
              FROM documents d
             WHERE d.user_id = :u AND
        """ + " AND ".join(predicates) + " ORDER BY d.created_at DESC, d.id DESC LIMIT 6"
        return db.session.execute(text(sql), params).mappings().all()

    def api_public_url():
        configured = (os.environ.get("DOCWALLET_API_PUBLIC_URL") or "").strip().rstrip("/")
        if configured:
            return configured
        try:
            return request.url_root.rstrip("/")
        except Exception:
            return ""

    def send_document_file(phone, user_id, doc):
        """Manda o próprio arquivo na conversa, com link temporário que só abre este documento."""
        from dw_filesafety import make_download_token, safe_mimetype
        base = api_public_url()
        if not base:
            return False
        token = make_download_token(user_id, f"doc:{doc['id']}")
        url = f"{base}/api/documents/{doc['id']}/download?dt={urllib.parse.quote(token, safe='')}"
        filename = re.sub(r"[^\w.\- ]+", "", str(doc.get("original_filename") or "documento"))[:80] or "documento"
        caption = re.sub(r"\s+", " ", str(doc.get("name") or filename))[:200]
        mime = safe_mimetype(doc.get("stored_filename") or filename)
        if mime.startswith("image/"):
            return send_message(phone, {"type": "image", "originalUrl": url, "previewUrl": url, "caption": caption})
        return send_message(phone, {"type": "file", "url": url, "filename": filename, "caption": caption})

    def owned_document(user_id, document_id):
        row = db.session.execute(text("""
            SELECT id, name, doc_type, original_filename, stored_filename
              FROM documents WHERE id = :d AND user_id = :u LIMIT 1
        """), {"d": document_id, "u": user_id}).mappings().first()
        return dict(row) if row else None

    def send_document_search(phone, user_id, query, implicit=False):
        try:
            rows = [dict(r) for r in search_owned_documents(user_id, query)]
        except Exception:
            db.session.rollback()
            send_text(phone, "Não consegui procurar agora. Tente de novo em instantes.")
            return True
        if not rows:
            if implicit:
                return False
            send_quick_reply(
                phone,
                f"Não achei \"{str(query)[:60]}\" nos seus documentos. Tente outra palavra, como o tipo (contrato, RG, nota) ou o nome da pessoa.",
                [("Pendências", "MENU_PENDENCIAS"), ("Ver opções", "MENU")],
                "docwallet-search-empty",
            )
            return True
        if len(rows) == 1 and not implicit:
            if not send_document_file(phone, user_id, rows[0]):
                send_text(phone, f"Achei: {rows[0]['name']}. Abra em {PUBLIC_URL} para ver.")
            return True
        options = []
        for row in rows[:6]:
            name = re.sub(r"\s+", " ", str(row["name"] or "Documento"))
            kind = re.sub(r"\s+", " ", str(row["doc_type"] or "documento")).replace("_", " ")
            options.append({
                "type": "text",
                "title": name[:24],
                "description": f"{kind} · {fmt_date(row['created_at'])}"[:72],
                "postbackText": f"DOC_SEND:{row['id']}",
            })
        send_message(phone, {
            "type": "list",
            "title": "Documentos",
            "body": (f"Achei {len(rows)} documento{'s' if len(rows) > 1 else ''} com \"{str(query)[:40]}\". Toque para eu mandar."
                     if implicit else f"Achei {len(rows)} documentos. Qual eu mando?"),
            "msgid": "docwallet-search-results",
            "globalButtons": [{"type": "text", "title": "Escolher"}],
            "items": [{"title": "Resultados", "options": options}],
        })
        return True

    # ---------- comprovante ou documento? (uma pergunta só, mesmo para várias fotos)

    def classify_pending(user_id, phone):
        flow = assistant_flow(user_id, phone)
        return flow if flow and flow["flow_type"] == "classify" else None

    def ask_classification(phone, user_id, document, workspaces):
        intel = recent_document_summary(document.id, user_id)
        title = (intel["title"] if intel and intel["title"] else document.name) or "o arquivo"
        lead = f"Recebi *{str(title)[:60]}*."
        if len(workspaces) == 1:
            ws = workspaces[0]
            return send_quick_reply(
                phone,
                f"{lead} É despesa da {ws['name'][:40]}?",
                [("Sim, é despesa", "CLASSIFY_WS:0"), ("Não, só guardar", "CLASSIFY_KEEP")],
                "docwallet-classify",
            )
        options = [
            {"type": "text", "title": f"Despesa: {w['name']}"[:24], "description": "Enviar para aprovação", "postbackText": f"CLASSIFY_WS:{i}"}
            for i, w in enumerate(workspaces[:9])
        ]
        options.append({"type": "text", "title": "Só guardar", "description": "Fica só na sua conta", "postbackText": "CLASSIFY_KEEP"})
        return send_message(phone, {
            "type": "list",
            "title": "Comprovante?",
            "body": f"{lead} É despesa de alguma empresa?",
            "msgid": "docwallet-classify",
            "globalButtons": [{"type": "text", "title": "Escolher"}],
            "items": [{"title": "Para onde vai", "options": options}],
        })

    def resolve_classification(phone, user_id, key, flow):
        data = flow_data(flow)
        doc_ids = data.get("docs") or []
        clear_assistant_flow(user_id, phone)
        documents = [d for d in (load_document(user_id, i) for i in doc_ids) if d]
        if not documents:
            send_text(phone, "Esses arquivos não estão mais disponíveis.")
            return True
        if key == "CLASSIFY_KEEP":
            names = ", ".join(str(d.name)[:40] for d in documents[:3])
            more = f" e mais {len(documents) - 3}" if len(documents) > 3 else ""
            send_quick_reply(
                phone,
                f"Guardado só na sua conta: {names}{more}. ✅\nSe tiver vencimento, eu aviso antes.",
                [("Pendências", "MENU_PENDENCIAS"), ("Ver opções", "MENU")],
                "docwallet-classify-kept",
            )
            return True
        try:
            index = int(key.split(":", 1)[1])
        except Exception:
            index = -1
        workspaces = list((app.extensions.get("docwallet_expense_workspaces") or (lambda u: []))(user_id))
        attach = app.extensions.get("docwallet_expense_attach")
        if index < 0 or index >= len(workspaces) or not attach:
            send_text(phone, "Essa empresa não está mais disponível para você. Os arquivos ficaram guardados na sua conta.")
            return True
        ws = workspaces[index]
        lines, total, review = [], 0, 0
        for document in documents:
            row = attach(document, user_id, phone, ws["id"])
            if not row:
                continue
            if row["amount_cents"] is not None:
                total += row["amount_cents"]
                lines.append(f"• {money(row['amount_cents'])} {row['merchant'] or row['category'] or ''}".rstrip())
            else:
                review += 1
        body = [f"Enviado para a {ws['name'][:40]} aprovar. ✅"]
        body += lines[:6]
        if review:
            body.append(f"• {review} com valor a conferir pelo gestor")
        if len(lines) > 1:
            body.append(f"Total: *{money(total)}*")
        body.append("\nOs próximos comprovantes dos próximos 30 minutos vão direto para lá. Para parar, escreva SAIR.")
        send_quick_reply(phone, "\n".join(body)[:1000], [("Minhas despesas", "DESPESAS"), ("Ver opções", "MENU")], "docwallet-classify-expense")
        return True

    def load_document(user_id, document_id):
        row = owned_document(user_id, document_id)
        if not row:
            return None
        from types import SimpleNamespace
        full = db.session.execute(text("SELECT * FROM documents WHERE id = :d"), {"d": document_id}).mappings().first()
        return SimpleNamespace(**dict(full)) if full else None

    # ---------- contrato até a assinatura

    def parse_signers(body):
        signers = []
        for line in re.split(r"[\n;]+", str(body or "")):
            line = line.strip(" ,-\t")
            if not line:
                continue
            email_match = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", line)
            phone_match = re.search(r"(\+?\d[\d\s().-]{8,}\d)", line)
            email = email_match.group(0).lower() if email_match else ""
            phone = ""
            if phone_match:
                digits = re.sub(r"\D+", "", phone_match.group(1))
                if 10 <= len(digits) <= 13:
                    phone = digits if len(digits) > 11 else "55" + digits
            name = line
            for piece in (email_match.group(0) if email_match else "", phone_match.group(1) if phone_match else ""):
                if piece:
                    name = name.replace(piece, " ")
            name = re.sub(r"\s+", " ", name).strip(" ,-")
            if len(name) >= 2 and (email or phone):
                signers.append({"name": name[:120], "email": email, "phone": phone})
        return signers[:10]

    def start_sign_flow(user_id, phone, contract_id):
        contract = Contract.query.filter_by(id=contract_id, user_id=user_id).first() if Contract else None
        if not contract:
            send_text(phone, "Não encontrei esse contrato. Digite CONTRATO para criar outro.")
            return True
        set_assistant_flow(user_id, phone, "sign", "signers", {"contract_id": contract.id})
        send_text(
            phone,
            f"Quem vai assinar *{contract.title[:60]}*?\n"
            "Mande uma pessoa por linha, com nome e WhatsApp ou e-mail:\n\n"
            f"{contract.party_a} 11 98888-7777\n{contract.party_b} email@exemplo.com\n\n"
            "Escreva CANCELAR para sair.",
        )
        return True

    def continue_sign_flow(user_id, phone, body, key, flow):
        data = flow_data(flow)
        if flow["state"] == "signers":
            signers = parse_signers(body)
            if not signers:
                send_text(phone, "Não entendi. Mande o nome e o WhatsApp ou e-mail de cada pessoa, uma por linha. Ex.: João Silva 11 98888-7777")
                return True
            data["signers"] = signers
            data["nonce"] = uuid.uuid4().hex[:8].upper()
            set_assistant_flow(user_id, phone, "sign", "confirm", data)
            lines = ["Vou enviar o link de assinatura para:"]
            for s_ in signers:
                via = f"WhatsApp final {s_['phone'][-4:]}" if s_["phone"] else s_["email"]
                lines.append(f"• {s_['name']} ({via})")
            send_quick_reply(phone, "\n".join(lines), [("Enviar agora", "SIGN_SEND:" + data["nonce"]), ("Corrigir", "SIGN_FIX"), ("Cancelar", "CANCELAR")], "docwallet-sign-confirm")
            return True
        if flow["state"] == "confirm":
            if key == "SIGN_FIX":
                set_assistant_flow(user_id, phone, "sign", "signers", {"contract_id": data.get("contract_id")})
                send_text(phone, "Certo, mande de novo quem vai assinar, uma pessoa por linha.")
                return True
            if key != "SIGN_SEND:" + str(data.get("nonce")):
                send_text(phone, "Toque em *Enviar agora*, *Corrigir* ou escreva CANCELAR.")
                return True
            clear_assistant_flow(user_id, phone)
            contract = Contract.query.filter_by(id=data.get("contract_id"), user_id=user_id).first() if Contract else None
            create = app.extensions.get("docwallet_signature_create")
            invite = app.extensions.get("docwallet_signature_invite")
            if not contract or not create:
                send_text(phone, f"Não consegui enviar agora. Envie pelo site em {PUBLIC_URL}/assinaturas")
                return True
            import dw_plans
            try:
                req, parties = create(user_id, {"title": contract.title, "contract_content": contract.content, "parties": data.get("signers") or []})
            except dw_plans.PlanLimit as exc:
                db.session.rollback()
                send_text(phone, exc.message + f"\n{exc.payload()['limit']['upgradeUrl']}")
                return True
            except ValueError as exc:
                send_text(phone, str(exc))
                return True
            ok, manual = 0, []
            for party in parties:
                channel = "whatsapp" if party.phone else "email"
                result = invite(user_id, req.id, party.id, channel) if invite else {}
                if result.get("success") and result.get("mode") != "share_link":
                    ok += 1
                else:
                    manual.append(party.name)
            msg = f"Enviado para assinatura. ✅ {ok} de {len(parties)} {'pessoa recebeu' if ok == 1 else 'pessoas receberam'} o link."
            if manual:
                msg += f"\nNão consegui enviar para {', '.join(manual)}. Copie o link no site: {PUBLIC_URL}/assinaturas"
            msg += "\nPara ver quem já assinou, toque em Assinaturas."
            send_quick_reply(phone, msg, [("Assinaturas", "MENU_ASSINAR"), ("Ver opções", "MENU")], "docwallet-sign-sent")
            return True
        return False

    GLOBAL_ACTION_KEYS = {
        "MENU_DOCUMENTO", "DOCUMENTO", "ENVIAR DOCUMENTO", "UPLOAD",
        "MENU_DESPESA", "DESPESA", "GASTO", "REEMBOLSO", "COMPROVANTE",
        "MENU_CONTRATO", "CONTRATO", "CRIAR CONTRATO", "CONTRATOS",
        "MENU_ASSINAR", "ASSINAR", "ASSINATURA", "ASSINATURAS",
        "MENU_PENDENCIAS", "PENDENCIA", "PENDENCIAS", "ALERTAS",
        "MENU_EQUIPE", "EQUIPE", "EMPRESA",
        "MENU_BUSCAR", "BUSCAR", "BUSCAR DOCUMENTO", "INBOX", "DOCUMENTOS",
        "MEUS GASTOS", "MINHAS DESPESAS", "DESPESAS", "MEUS REEMBOLSOS",
    }
    GREETINGS = {"OI", "OLA", "OIE", "BOM DIA", "BOA TARDE", "BOA NOITE", "MENU", "INICIO", "COMEÇAR", "COMECAR", "VER OPCOES", "OPCOES"}
    THANKS = {"OBRIGADO", "OBRIGADA", "VALEU", "OBG", "OK", "BELEZA", "TOP", "SHOW", "BLZ", "👍"}

    def fallback(phone, user_id, body):
        send_quick_reply(
            phone,
            "Não entendi essa. Você pode me mandar um arquivo, escrever o que procura (ex.: contrato João) ou escolher uma opção.",
            [("Pendências", "MENU_PENDENCIAS"), ("Ajuda", "MENU_AJUDA"), ("Ver opções", "MENU")],
            "docwallet-fallback",
        )
        return True

    def handle_text(user_id, phone, body, provider="gupshup"):
        if provider != "gupshup":
            return False

        key = command_key(body)

        if not user_id:
            # Número desconhecido: responde só a cumprimentos e aos botões, para não
            # gastar mensagem (nem parecer spam) com qualquer texto.
            if key == "UNLINKED_HELP":
                send_text(phone, f"Entre em {PUBLIC_URL}, faça login, toque em *Ligar meu WhatsApp* e envie a mensagem que aparecer (ex.: VINCULAR A1B2C3).", preview=True)
                return True
            if key == "UNLINKED_SITE":
                send_text(phone, f"Crie sua conta em {PUBLIC_URL} e teste o plano Equipe por 14 dias, sem cartão.", preview=True)
                return True
            if key in GREETINGS or key in {"AJUDA", "MENU_AJUDA"}:
                reply_unlinked(phone)
                return True
            return False

        if key == "__WELCOME__":
            send_welcome(phone, user_id)
            return True

        current_flow = assistant_flow(user_id, phone)

        if key in {"CANCELAR", "CANCELA", "PARAR"} and current_flow:
            clear_assistant_flow(user_id, phone)
            send_quick_reply(phone, "Cancelado. Nada foi enviado.", [("Ver opções", "MENU")], "docwallet-flow-cancelled")
            return True

        # Respostas a botões que dependem de uma etapa em andamento.
        if key.startswith("CLASSIFY_"):
            flow = classify_pending(user_id, phone)
            if not flow:
                send_text(phone, "Essa pergunta já foi respondida. Pode mandar o próximo arquivo.")
                return True
            return resolve_classification(phone, user_id, key, flow)
        if key.startswith("DOC_SEND:"):
            doc = owned_document(user_id, body.strip().split(":", 1)[1])
            if not doc or not send_document_file(phone, user_id, doc):
                send_text(phone, "Não consegui mandar esse arquivo. Abra pelo site.")
            return True
        if key.startswith("CONTRACT_SIGN:"):
            return start_sign_flow(user_id, phone, body.strip().split(":", 1)[1])
        if key == "SIGN_REMIND_ALL":
            return remind_all(phone, user_id)
        if current_flow and current_flow["flow_type"] == "sign" and key not in GLOBAL_ACTION_KEYS:
            if continue_sign_flow(user_id, phone, body, key, current_flow):
                return True

        if key in GREETINGS:
            send_menu(phone, user_id)
            return True
        if key in {"MENU_AJUDA", "AJUDA", "HELP", "COMO USAR"}:
            send_help(phone)
            return True
        if key in THANKS and not current_flow:
            send_text(phone, "😊 Quando precisar, é só mandar.")
            return True

        review_action = key in {"CONTRACT_CONFIRM", "CONFIRMAR MINUTA", "CONTRACT_EDIT", "EDITAR CONDICOES"} or key.startswith(("CONTRACT_CONFIRM:", "CONTRACT_EDIT:"))
        if review_action and (not current_flow or current_flow["flow_type"] != "contract" or current_flow["state"] != "review"):
            send_text(phone, "Não há contrato em revisão agora. Escreva CONTRATO para começar.")
            return True

        query = search_query(body) if key not in GLOBAL_ACTION_KEYS else None
        if query is not None:
            if current_flow and current_flow["flow_type"] in {"contract", "sign"}:
                send_text(phone, "Termine o contrato ou escreva CANCELAR antes de buscar documentos.")
                return True
            return send_document_search(phone, user_id, query)

        if current_flow and current_flow["flow_type"] == "contract" and key not in GLOBAL_ACTION_KEYS:
            if continue_contract_flow(user_id, phone, body, key, current_flow):
                return True

        if key in {"MENU_DOCUMENTO", "DOCUMENTO", "ENVIAR DOCUMENTO", "UPLOAD"}:
            send_text(phone, "É só mandar a foto ou o PDF aqui. Pode mandar vários de uma vez.")
            return True

        if key in {"MENU_DESPESA", "DESPESA", "GASTO", "REEMBOLSO", "COMPROVANTE"}:
            expense_handler = app.extensions.get("docwallet_expense_handle_text")
            if expense_handler:
                return bool(expense_handler(user_id, phone, "DESPESA", provider=provider))
            send_text(phone, f"Despesas da empresa ficam em {PUBLIC_URL}/equipe", preview=True)
            return True

        if key in {"MENU_CONTRATO", "CONTRATO", "CRIAR CONTRATO", "CONTRATOS"}:
            return start_contract_flow(user_id, phone)

        if key in {"MENU_ASSINAR", "ASSINAR", "ASSINATURA", "ASSINATURAS"}:
            send_signature_status(phone, user_id)
            return True

        if key in {"MENU_PENDENCIAS", "PENDENCIA", "PENDENCIAS", "ALERTAS"}:
            send_pending_status(phone, user_id)
            return True

        if key in {"MENU_EQUIPE", "EQUIPE", "EMPRESA"}:
            send_text(phone, f"Pessoas, projetos e despesas da empresa: {PUBLIC_URL}/equipe", preview=True)
            return True

        if key in {"MENU_BUSCAR", "BUSCAR", "BUSCAR DOCUMENTO", "INBOX", "DOCUMENTOS"}:
            send_text(phone, "O que você procura? Escreva do seu jeito, ex.: contrato João, RG da Maria, boleto condomínio.")
            set_assistant_flow(user_id, phone, "search", "query", {})
            return True

        if key in {"MEUS GASTOS", "MINHAS DESPESAS", "DESPESAS", "MEUS REEMBOLSOS"}:
            expense_handler = app.extensions.get("docwallet_expense_handle_text")
            if expense_handler:
                return bool(expense_handler(user_id, phone, "DESPESAS", provider=provider))

        # Texto livre: primeiro tenta como busca; se não achar nada, ajuda em vez de silêncio.
        if current_flow and current_flow["flow_type"] == "search":
            clear_assistant_flow(user_id, phone)
            return send_document_search(phone, user_id, body)
        if len(str(body or "").strip()) >= 3 and send_document_search(phone, user_id, body, implicit=True):
            return True
        return fallback(phone, user_id, body)

    def handle_media(document, user_id, phone, provider="gupshup", expense_result=None):
        if provider != "gupshup" or not user_id or not document:
            return False
        if expense_result and expense_result.get("captured"):
            return True

        intel = recent_document_summary(document.id, user_id)
        doc_type = str(intel["document_type"] if intel else "OTHER").upper()
        is_image = str(getattr(document, "file_type", "") or "").startswith("image/")
        looks_like_expense = doc_type in {"RECEIPT", "INVOICE"} or (doc_type == "OTHER" and is_image)

        # Quem participa de empresa e mandou algo com cara de comprovante:
        # uma pergunta só, mesmo que mande várias fotos seguidas.
        workspaces = []
        lister = app.extensions.get("docwallet_expense_workspaces")
        active = assistant_flow(user_id, phone)
        pending = active if active and active["flow_type"] == "classify" else None
        if pending:
            # Só junta na mesma pergunta o que chegou em sequência (álbum de fotos).
            expires = pending["expires_at"]
            try:
                expires = expires if isinstance(expires, dt.datetime) else dt.datetime.fromisoformat(str(expires).replace(" ", "T"))
                if (expires - now()).total_seconds() < 27 * 60:
                    pending = None
            except Exception:
                pending = None
        busy = active and active["flow_type"] in {"contract", "sign"}
        if lister and not busy and (looks_like_expense or pending):
            try:
                workspaces = list(lister(user_id))
            except Exception:
                db.session.rollback()
        if workspaces:
            if pending:
                data = flow_data(pending)
                docs = (data.get("docs") or []) + [document.id]
                set_assistant_flow(user_id, phone, "classify", "ask", {"docs": docs[-20:]})
                return True
            set_assistant_flow(user_id, phone, "classify", "ask", {"docs": [document.id]})
            return ask_classification(phone, user_id, document, workspaces)

        alerts = []
        try:
            alerts = db.session.execute(text("""
                SELECT title, due_date FROM document_alert
                 WHERE document_id = :d AND user_id = :u AND status = 'active' AND due_date IS NOT NULL
                 ORDER BY due_date ASC LIMIT 1
            """), {"d": document.id, "u": user_id}).mappings().all()
        except Exception:
            db.session.rollback()
        if intel:
            doc_type = str(intel["document_type"] or "documento").replace("_", " ").lower()
            title = intel["title"] or document.name
            bits = [f"Guardado. ✅ *{str(title)[:80]}*", f"Tipo: {doc_type}"]
            if intel["issuer"]:
                bits.append(f"De: {str(intel['issuer'])[:80]}")
        else:
            bits = [f"Guardado. ✅ *{str(document.name)[:80]}*"]
        if alerts:
            bits.append(f"Vence em {fmt_date(alerts[0]['due_date'])}. Eu te aviso antes.")
        return send_quick_reply(
            phone,
            "\n".join(bits),
            [("Pendências", "MENU_PENDENCIAS"), ("Ver opções", "MENU")],
            "docwallet-document-received",
        )

    def help_payload():
        return {
            "success": True,
            "commands": [
                {"command": "MENU", "description": "Mostra todas as ações disponíveis."},
                {"command": "DESPESA", "description": "Inicia envio de comprovantes para a empresa."},
                {"command": "DESPESAS", "description": "Mostra despesas recentes do usuário."},
                {"command": "DOCUMENTO", "description": "Explica como enviar PDF ou foto para a Inbox."},
                {"command": "CONTRATO", "description": "Cria uma minuta após revisar e confirmar os dados; não envia nem assina automaticamente."},
                {"command": "ASSINATURAS", "description": "Mostra assinaturas em aberto."},
                {"command": "PENDENCIAS", "description": "Resumo de alertas e assinaturas pendentes."},
                {"command": "EQUIPE", "description": "Abre a operação da empresa."},
                {"command": "BUSCAR", "description": "Busque seus documentos por nome, tipo ou emissor. Ex.: BUSCAR contrato Alpha."},
            ],
            "links": {
                "howTo": f"{PUBLIC_URL}/como-usar",
                "useCases": f"{PUBLIC_URL}/casos-de-uso",
            },
        }

    with app.app_context():
        db.session.execute(text("""
            CREATE TABLE IF NOT EXISTS dw_whatsapp_assistant_flows (
                id VARCHAR(36) PRIMARY KEY,
                user_id VARCHAR(36) NOT NULL,
                phone_e164 VARCHAR(32) NOT NULL,
                flow_type VARCHAR(60) NOT NULL,
                state VARCHAR(60) NOT NULL,
                data_json TEXT,
                expires_at TIMESTAMP NOT NULL,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL
            )
        """))
        db.session.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_dw_assistant_flows_user
            ON dw_whatsapp_assistant_flows(user_id, phone_e164, expires_at)
        """))
        db.session.commit()

    @app.get("/api/inbox/whatsapp/help")
    @auth_required
    def whatsapp_help():
        return jsonify(help_payload())

    app.extensions["docwallet_whatsapp_assistant_text"] = handle_text
    app.extensions["docwallet_whatsapp_assistant_media"] = handle_media
    app.extensions["docwallet_whatsapp_assistant_unlinked"] = reply_unlinked
    app.extensions["docwallet_whatsapp_assistant_menu"] = send_menu
    print("DocWallet WhatsApp Assistant installed.")
