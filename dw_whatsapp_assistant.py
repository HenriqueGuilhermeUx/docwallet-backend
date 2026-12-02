def install_whatsapp_assistant(app, db, auth_required, fail, log):
    """Conversational WhatsApp UX for DocWallet.

    Keeps WhatsApp as an operational front door while preserving the existing
    Inbox, expense, signature and workspace ownership rules.
    """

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

    def normalize_phone(value):
        digits = re.sub(r"\D+", "", str(value or ""))
        if not digits:
            return ""
        if len(digits) in (10, 11):
            digits = "55" + digits
        return digits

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
                        "description": "Abra sua Inbox e encontre arquivos",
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

    def send_contract_help(phone):
        return send_quick_reply(
            phone,
            f"Para criar contrato, abra {PUBLIC_URL}/modelos. Escolha o modelo, informe as partes, revise e depois envie para assinatura.",
            [
                ("Assinaturas", "MENU_ASSINAR"),
                ("Como usar", "MENU_AJUDA"),
                ("Menu", "MENU"),
            ],
            "docwallet-contract-help",
        )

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

        menu_aliases = {"OI", "OLA", "MENU", "AJUDA", "INICIO", "COMEÇAR", "COMECAR", "MENU_AJUDA"}
        if key in menu_aliases:
            if key == "MENU_AJUDA":
                send_text(phone, f"Veja o passo a passo completo em {PUBLIC_URL}/como-usar", preview=True)
                return True
            send_menu(phone)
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
            send_contract_help(phone)
            return True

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
                f"Abra sua Inbox em {PUBLIC_URL}. Use a busca para localizar documentos; em empresas, organize também por pessoa, projeto ou missão.",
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
                {"command": "CONTRATO", "description": "Abre o fluxo de criação de contratos."},
                {"command": "ASSINATURAS", "description": "Mostra assinaturas em aberto."},
                {"command": "PENDENCIAS", "description": "Resumo de alertas e assinaturas pendentes."},
                {"command": "EQUIPE", "description": "Abre a operação da empresa."},
                {"command": "BUSCAR", "description": "Orienta a busca de documentos."},
            ],
            "links": {
                "howTo": f"{PUBLIC_URL}/como-usar",
                "useCases": f"{PUBLIC_URL}/casos-de-uso",
            },
        }

    @app.get("/api/inbox/whatsapp/help")
    @auth_required
    def whatsapp_help():
        return jsonify(help_payload())

    app.extensions["docwallet_whatsapp_assistant_text"] = handle_text
    app.extensions["docwallet_whatsapp_assistant_media"] = handle_media
    app.extensions["docwallet_whatsapp_assistant_unlinked"] = reply_unlinked
    app.extensions["docwallet_whatsapp_assistant_menu"] = send_menu
    print("DocWallet WhatsApp Assistant installed.")
