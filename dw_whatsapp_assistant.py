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

    def send_menu(phone):
        message = {
            "type": "list",
            "title": "DocWallet",
            "body": "O que você quer fazer agora? Escolha uma opção. Você também pode mandar PDF ou foto diretamente para sua Inbox.",
            "footer": "DocWallet • documentos que viram ação",
            "msgid": "docwallet-main-menu",
            "globalButtons": [{"type": "text", "title": "Abrir opções"}],
            "items": [{
                "title": "Ações do DocWallet",
                "options": [
                    {
                        "type": "text",
                        "title": "Enviar documento",
                        "description": "Mande PDF ou foto para sua Inbox",
                        "postbackText": "MENU_DOCUMENTO",
                    },
                    {
                        "type": "text",
                        "title": "Enviar despesa",
                        "description": "Comprovantes de viagem e gastos da empresa",
                        "postbackText": "MENU_DESPESA",
                    },
                    {
                        "type": "text",
                        "title": "Criar contrato",
                        "description": "Abra modelos e gere um contrato",
                        "postbackText": "MENU_CONTRATO",
                    },
                    {
                        "type": "text",
                        "title": "Assinaturas",
                        "description": "Enviar, acompanhar e concluir assinaturas",
                        "postbackText": "MENU_ASSINAR",
                    },
                    {
                        "type": "text",
                        "title": "Pendências",
                        "description": "Veja alertas e assinaturas em aberto",
                        "postbackText": "MENU_PENDENCIAS",
                    },
                    {
                        "type": "text",
                        "title": "Equipe",
                        "description": "Workspace, usuários, projetos e despesas",
                        "postbackText": "MENU_EQUIPE",
                    },
                    {
                        "type": "text",
                        "title": "Buscar documentos",
                        "description": "Encontre arquivos da sua Inbox pelo chat",
                        "postbackText": "MENU_BUSCAR",
                    },
                    {
                        "type": "text",
                        "title": "Como usar",
                        "description": "Passo a passo de todos os casos de uso",
                        "postbackText": "MENU_AJUDA",
                    },
                ],
            }],
        }
        return send_message(phone, message)

    def user_name(user_id):
        if not user_id:
            return None
        row = db.session.execute(
            text("SELECT name FROM users WHERE id = :u LIMIT 1"),
            {"u": user_id},
        ).mappings().first()
        return row["name"] if row else None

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

    def reply_unlinked(phone):
        return send_quick_reply(
            phone,
            "Olá! Este é o WhatsApp do DocWallet. Para guardar documentos na sua conta, vincule seu número uma única vez pelo site.",
            [
                ("Como vincular", "UNLINKED_HELP"),
                ("Conhecer DocWallet", "UNLINKED_SITE"),
            ],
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
                    f"Contrato criado ✅\n{contract.title}\nParte A: {contract.party_a}\nParte B: {contract.party_b}\n\nRevise em {PUBLIC_URL}/modelos e, quando estiver pronto, siga para assinatura.",
                    [
                        ("Assinaturas", "MENU_ASSINAR"),
                        ("Criar outro", "MENU_CONTRATO"),
                        ("Menu", "MENU"),
                    ],
                    "docwallet-contract-created",
                )
            except Exception as exc:
                db.session.rollback()
                send_text(phone, "Não consegui criar a minuta agora. Confira seus contratos no site antes de tentar novamente.")
            return True

        return False

    def send_signature_status(phone, user_id):
        pending = pending_signature_count(user_id)
        return send_quick_reply(
            phone,
            f"Você tem {pending} solicitação(ões) de assinatura em aberto. Acompanhe, envie lembretes e baixe o PDF final em {PUBLIC_URL}/assinaturas",
            [
                ("Criar contrato", "MENU_CONTRATO"),
                ("Pendências", "MENU_PENDENCIAS"),
                ("Menu", "MENU"),
            ],
            "docwallet-signature-status",
        )

    def send_pending_status(phone, user_id):
        alerts = alert_count(user_id)
        signatures = pending_signature_count(user_id)
        return send_quick_reply(
            phone,
            f"Agora: {alerts} alerta(s) documental(is) ativo(s) e {signatures} assinatura(s) em aberto. Veja detalhes em {PUBLIC_URL}/inteligencia",
            [
                ("Assinaturas", "MENU_ASSINAR"),
                ("Buscar docs", "MENU_BUSCAR"),
                ("Menu", "MENU"),
            ],
            "docwallet-pending-status",
        )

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
        stop = {"o", "a", "os", "as", "um", "uma", "de", "da", "do", "dos", "das", "meu", "minha", "documento", "documentos"}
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
            SELECT d.name, d.doc_type, d.created_at
              FROM documents d
             WHERE d.user_id = :u AND
        """ + " AND ".join(predicates) + " ORDER BY d.created_at DESC, d.id DESC LIMIT 6"
        return db.session.execute(text(sql), params).mappings().all()

    def send_document_search(phone, user_id, query):
        try:
            rows = search_owned_documents(user_id, query)
        except Exception:
            db.session.rollback()
            send_text(phone, f"Não consegui consultar sua Inbox agora. Tente novamente ou acesse {PUBLIC_URL}.")
            return True
        if not rows:
            body = f"Nenhum documento correspondente na sua Inbox pessoal. Tente outro nome, tipo ou emissor. Para arquivos compartilhados pela equipe, acesse {PUBLIC_URL}/equipe."
        else:
            bits = ["Encontrei na sua Inbox pessoal:"]
            for idx, row in enumerate(rows[:5], 1):
                name = re.sub(r"\s+", " ", str(row["name"] or "Documento"))[:120]
                kind = re.sub(r"\s+", " ", str(row["doc_type"] or "documento"))[:40]
                bits.append(f"{idx}. {name} — {kind}")
            if len(rows) > 5:
                bits.append("Há mais resultados. Refine a busca.")
            bits.append(f"Abra {PUBLIC_URL} para visualizar ou baixar com segurança.")
            body = "\n".join(bits)
        send_quick_reply(phone, body, [("Nova busca", "MENU_BUSCAR"), ("Menu", "MENU")], "docwallet-search-results")
        return True

    def handle_text(user_id, phone, body, provider="gupshup"):
        if provider != "gupshup":
            return False

        key = command_key(body)

        if not user_id:
            if key in {"OI", "OLA", "MENU", "AJUDA", "INICIO", "COMEÇAR", "COMECAR"} or key.startswith("UNLINKED_"):
                if key == "UNLINKED_HELP":
                    send_text(phone, f"Entre em {PUBLIC_URL}, faça login e use o card WhatsApp → Inbox para gerar a mensagem VINCULAR. Depois volte aqui e envie o código.")
                elif key == "UNLINKED_SITE":
                    send_text(phone, f"Conheça os casos de uso do DocWallet em {PUBLIC_URL}/casos-de-uso", preview=True)
                else:
                    reply_unlinked(phone)
                return True
            return False

        current_flow = assistant_flow(user_id, phone)
        if key in {"CANCELAR", "CANCELA", "PARAR"} and current_flow:
            clear_assistant_flow(user_id, phone)
            send_quick_reply(
                phone,
                "Fluxo cancelado. Nenhum contrato incompleto foi criado.",
                [("Menu", "MENU")],
                "docwallet-flow-cancelled",
            )
            return True

        menu_aliases = {"OI", "OLA", "MENU", "AJUDA", "INICIO", "COMEÇAR", "COMECAR", "MENU_AJUDA"}
        if key in menu_aliases:
            if key == "MENU_AJUDA":
                send_text(phone, f"Veja o passo a passo completo em {PUBLIC_URL}/como-usar", preview=True)
                return True
            send_menu(phone)
            return True

        global_action_keys = {
            "MENU_DOCUMENTO", "DOCUMENTO", "ENVIAR DOCUMENTO", "UPLOAD",
            "MENU_DESPESA", "DESPESA", "GASTO", "REEMBOLSO", "COMPROVANTE",
            "MENU_CONTRATO", "CONTRATO", "CRIAR CONTRATO", "CONTRATOS",
            "MENU_ASSINAR", "ASSINAR", "ASSINATURA", "ASSINATURAS",
            "MENU_PENDENCIAS", "PENDENCIA", "PENDENCIAS", "ALERTAS",
            "MENU_EQUIPE", "EQUIPE", "EMPRESA",
            "MENU_BUSCAR", "BUSCAR", "BUSCAR DOCUMENTO", "INBOX", "DOCUMENTOS",
            "MEUS GASTOS", "MINHAS DESPESAS", "DESPESAS", "MEUS REEMBOLSOS",
        }
        current_flow = assistant_flow(user_id, phone)
        review_action = key in {"CONTRACT_CONFIRM", "CONFIRMAR MINUTA", "CONTRACT_EDIT", "EDITAR CONDICOES"} or key.startswith(("CONTRACT_CONFIRM:", "CONTRACT_EDIT:"))
        if review_action and (not current_flow or current_flow["flow_type"] != "contract" or current_flow["state"] != "review"):
            send_text(phone, "Não há uma revisão de contrato ativa. Digite CONTRATO para começar ou conclua os dados solicitados.")
            return True
        query = search_query(body) if key not in global_action_keys else None
        if query is not None:
            if current_flow and current_flow["flow_type"] == "contract":
                send_text(phone, "Você está criando um contrato. Conclua a minuta ou digite CANCELAR antes de pesquisar documentos.")
                return True
            return send_document_search(phone, user_id, query)

        if current_flow and current_flow["flow_type"] == "contract" and key not in global_action_keys:
            if continue_contract_flow(user_id, phone, body, key, current_flow):
                return True

        if key in {"MENU_DOCUMENTO", "DOCUMENTO", "ENVIAR DOCUMENTO", "UPLOAD"}:
            send_document_help(phone)
            return True

        if key in {"MENU_DESPESA", "DESPESA", "GASTO", "REEMBOLSO", "COMPROVANTE"}:
            expense_handler = app.extensions.get("docwallet_expense_handle_text")
            if expense_handler:
                return bool(expense_handler(user_id, phone, "DESPESA", provider=provider))
            send_text(phone, f"Abra {PUBLIC_URL}/equipe para usar o fluxo de despesas da empresa.", preview=True)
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
            send_text(
                phone,
                f"Equipe e operação: usuários, projetos, documentos e despesas ficam em {PUBLIC_URL}/equipe",
                preview=True,
            )
            return True

        if key in {"MENU_BUSCAR", "BUSCAR", "BUSCAR DOCUMENTO", "INBOX", "DOCUMENTOS"}:
            send_text(
                phone,
                f"Digite BUSCAR seguido do nome, tipo ou emissor. Ex.: BUSCAR contrato Alpha. Também pode perguntar CADÊ O CONTRATO ALPHA? A busca consulta somente sua Inbox pessoal. Para arquivos de equipe, acesse {PUBLIC_URL}/equipe.",
                preview=True,
            )
            return True

        if key in {"MEUS GASTOS", "MINHAS DESPESAS", "DESPESAS", "MEUS REEMBOLSOS"}:
            expense_handler = app.extensions.get("docwallet_expense_handle_text")
            if expense_handler:
                return bool(expense_handler(user_id, phone, "DESPESAS", provider=provider))

        return False

    def handle_media(document, user_id, phone, provider="gupshup", expense_result=None):
        if provider != "gupshup" or not user_id or not document:
            return False
        if expense_result and expense_result.get("captured"):
            return True

        intel = recent_document_summary(document.id, user_id)
        if intel:
            doc_type = str(intel["document_type"] or "documento").replace("_", " ").lower()
            title = intel["title"] or document.name
            issuer = intel["issuer"]
            bits = [f"Documento recebido ✅", f"{title}", f"Tipo: {doc_type}"]
            if issuer:
                bits.append(f"Emissor/parte: {issuer}")
            bits.append("Ele já está salvo na sua Inbox.")
            body = "\n".join(bits)
        else:
            body = f"Documento recebido ✅\n{document.name}\nO arquivo foi salvo na sua Inbox. Se a análise não conseguir identificar tudo agora, ele continuará disponível para revisão."

        return send_quick_reply(
            phone,
            body,
            [
                ("Ver Inbox", "MENU_BUSCAR"),
                ("Como usar", "MENU_AJUDA"),
                ("Menu", "MENU"),
            ],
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
