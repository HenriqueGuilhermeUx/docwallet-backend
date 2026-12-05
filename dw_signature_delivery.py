def install_signature_delivery(app, db, auth_required, fail, log):
    import datetime as dt
    import html
    import json
    import os
    import re
    import urllib.error
    import urllib.parse
    import urllib.request
    import uuid
    from types import SimpleNamespace

    from flask import jsonify, request
    from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
    from sqlalchemy import text

    def _public_url():
        return (os.environ.get('DOCWALLET_PUBLIC_URL') or 'https://trydocwallet.com').rstrip('/')

    def _api_public_url():
        configured = (os.environ.get('DOCWALLET_API_PUBLIC_URL') or '').strip().rstrip('/')
        if configured:
            return configured
        return request.url_root.rstrip('/')

    def _clean_phone(value):
        raw = str(value or '').strip()
        digits = re.sub(r'\D+', '', raw)
        if not digits:
            return ''
        if raw.startswith('+'):
            return digits
        if raw.startswith('00') and len(digits) > 2:
            return digits[2:]
        if len(digits) in (10, 11):
            return '55' + digits
        return digits

    def _safe_filename(value):
        clean = re.sub(r'[^A-Za-z0-9._-]+', '-', str(value or 'documento').strip())
        clean = clean.strip('-._')[:80]
        return clean or 'documento'

    def _owned_party(request_id, party_id):
        row = db.session.execute(text('''
            SELECT sr.id AS request_id, sr.title, sr.user_id, sr.status AS request_status,
                   sp.id AS party_id, sp.code, sp.name, sp.email, sp.phone, sp.status
              FROM signature_requests sr
              JOIN signature_parties sp ON sp.request_id = sr.id
             WHERE sr.id = :request_id
               AND sp.id = :party_id
               AND sr.user_id = :user_id
             LIMIT 1
        '''), {
            'request_id': request_id,
            'party_id': party_id,
            'user_id': request.user.id,
        }).mappings().first()
        return row

    def _add_event(request_id, party_id, event_type, payload):
        db.session.execute(text('''
            INSERT INTO signature_events (id, request_id, party_id, event_type, payload, created_at)
            VALUES (:event_id, :request_id, :party_id, :event_type, CAST(:payload AS jsonb), NOW())
        '''), {
            'event_id': str(uuid.uuid4()),
            'request_id': request_id,
            'party_id': party_id,
            'event_type': event_type,
            'payload': json.dumps(payload, ensure_ascii=False),
        })
        db.session.commit()

    def _email_html(party_name, title, sign_url):
        safe_name = html.escape(party_name or 'Olá')
        safe_title = html.escape(title or 'Documento para assinatura')
        safe_url = html.escape(sign_url, quote=True)
        return f'''<!doctype html>
<html lang="pt-BR">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;background:#f8fafc;font-family:Arial,Helvetica,sans-serif;color:#0f172a;">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="background:#f8fafc;padding:28px 12px;">
<tr><td align="center">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="max-width:600px;background:#ffffff;border-radius:20px;border:1px solid #e2e8f0;overflow:hidden;">
<tr><td style="padding:28px 30px 8px;font-size:24px;line-height:30px;font-weight:700;color:#0f172a;">DocWallet Sign</td></tr>
<tr><td style="padding:8px 30px;font-size:16px;line-height:24px;color:#334155;">Olá, {safe_name}.</td></tr>
<tr><td style="padding:4px 30px;font-size:16px;line-height:24px;color:#334155;">Você recebeu o documento <strong>{safe_title}</strong> para assinatura eletrônica.</td></tr>
<tr><td align="center" style="padding:24px 30px;">
<a href="{safe_url}" style="display:inline-block;background:#4f46e5;color:#ffffff;text-decoration:none;font-size:16px;line-height:20px;font-weight:700;padding:14px 24px;border-radius:12px;">Revisar e assinar</a>
</td></tr>
<tr><td style="padding:0 30px 12px;font-size:13px;line-height:20px;color:#64748b;">O link é individual. Não encaminhe para terceiros.</td></tr>
<tr><td style="padding:0 30px 26px;font-size:12px;line-height:18px;color:#94a3b8;word-break:break-all;">Se o botão não abrir, copie: {safe_url}</td></tr>
</table>
</td></tr></table>
</body></html>'''

    def _send_resend(to_email, party_name, title, sign_url, reminder=False):
        api_key = (os.environ.get('RESEND_API_KEY') or '').strip()
        sender = (os.environ.get('SIGNATURE_EMAIL_FROM') or '').strip()
        if not api_key or not sender:
            raise RuntimeError('E-mail transacional ainda não configurado no servidor.')

        subject = f"{'Lembrete: ' if reminder else ''}{title} — assinatura solicitada"
        text_body = (
            f"Olá, {party_name}.\n\n"
            f"Você recebeu o documento \"{title}\" para assinatura eletrônica no DocWallet.\n\n"
            f"Acesse: {sign_url}\n\n"
            "O link é individual. Não encaminhe para terceiros."
        )
        payload = {
            'from': sender,
            'to': [to_email],
            'subject': subject,
            'text': text_body,
            'html': _email_html(party_name, title, sign_url),
            'tags': [
                {'name': 'product', 'value': 'docwallet-sign'},
                {'name': 'type', 'value': 'signature-reminder' if reminder else 'signature-invite'},
            ],
        }
        req = urllib.request.Request(
            'https://api.resend.com/emails',
            data=json.dumps(payload).encode('utf-8'),
            method='POST',
            headers={
                'Authorization': f'Bearer {api_key}',
                'Content-Type': 'application/json',
                'User-Agent': 'DocWallet-Sign/1.0',
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as response:
                body = response.read().decode('utf-8')
                return json.loads(body or '{}')
        except urllib.error.HTTPError as exc:
            body = exc.read().decode('utf-8', errors='replace')
            try:
                detail = json.loads(body or '{}').get('message') or body
            except Exception:
                detail = body
            raise RuntimeError(f'Falha no provedor de e-mail: {detail or exc.code}')
        except Exception as exc:
            raise RuntimeError(f'Falha ao enviar e-mail: {exc}')

    def _gupshup_config():
        return {
            'api_key': (os.environ.get('GUPSHUP_API_KEY') or '').strip(),
            'source': _clean_phone(os.environ.get('GUPSHUP_BUSINESS_DISPLAY_NUMBER') or ''),
            'app_name': (os.environ.get('GUPSHUP_APP_NAME') or 'DocWallet').strip() or 'DocWallet',
            'invite_template_id': (os.environ.get('GUPSHUP_SIGNATURE_TEMPLATE_ID') or '').strip(),
            'final_template_id': (os.environ.get('GUPSHUP_SIGNATURE_FINAL_TEMPLATE_ID') or '').strip(),
        }

    def _gupshup_ready(config=None):
        config = config or _gupshup_config()
        return bool(config['api_key'] and config['source'] and config['app_name'])

    def _gupshup_post(endpoint, fields, config=None):
        config = config or _gupshup_config()
        if not _gupshup_ready(config):
            raise RuntimeError('Gupshup ainda não está configurada para envio.')

        encoded = urllib.parse.urlencode(fields).encode('utf-8')
        req = urllib.request.Request(
            endpoint,
            data=encoded,
            method='POST',
            headers={
                'apikey': config['api_key'],
                'Content-Type': 'application/x-www-form-urlencoded',
                'Accept': 'application/json',
                'User-Agent': 'DocWallet-Gupshup-Sign/1.0',
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                raw = response.read().decode('utf-8', errors='replace')
                data = json.loads(raw or '{}')
                if str(data.get('status') or '').lower() in {'error', 'failed'}:
                    raise RuntimeError(str(data.get('message') or 'Gupshup recusou a mensagem.'))
                return data
        except urllib.error.HTTPError as exc:
            body = exc.read().decode('utf-8', errors='replace')
            try:
                parsed = json.loads(body or '{}')
                detail = parsed.get('message') or parsed.get('error') or body
            except Exception:
                detail = body
            raise RuntimeError(f'Falha na Gupshup ({exc.code}): {detail or "erro sem detalhe"}')
        except urllib.error.URLError as exc:
            raise RuntimeError(f'Gupshup indisponível: {exc.reason}')

    def _gupshup_session(destination, message, config=None):
        config = config or _gupshup_config()
        return _gupshup_post(
            'https://api.gupshup.io/wa/api/v1/msg',
            {
                'channel': 'whatsapp',
                'source': config['source'],
                'destination': destination,
                'src.name': config['app_name'],
                'message': json.dumps(message, ensure_ascii=False, separators=(',', ':')),
            },
            config,
        )

    def _gupshup_template(destination, template_id, params, message=None, config=None):
        config = config or _gupshup_config()
        fields = {
            'channel': 'whatsapp',
            'source': config['source'],
            'destination': destination,
            'src.name': config['app_name'],
            'template': json.dumps({'id': template_id, 'params': params}, ensure_ascii=False, separators=(',', ':')),
        }
        if message:
            fields['message'] = json.dumps(message, ensure_ascii=False, separators=(',', ':'))
        return _gupshup_post('https://api.gupshup.io/wa/api/v1/template/msg', fields, config)

    def _send_gupshup_invite(phone, party_name, title, sign_url, reminder=False):
        config = _gupshup_config()
        if not _gupshup_ready(config):
            raise RuntimeError('Gupshup ainda não está configurada para envio.')
        template_id = config['invite_template_id']
        if template_id:
            # Expected approved template variables, in order:
            # {{1}} signer name, {{2}} document title, {{3}} individual signing URL.
            return _gupshup_template(phone, template_id, [party_name, title, sign_url], config=config), 'template'

        prefix = 'Lembrete: ' if reminder else ''
        text_message = (
            f"Olá, {party_name}. {prefix}Você recebeu o documento \"{title}\" "
            f"para assinatura eletrônica no DocWallet: {sign_url}"
        )
        return _gupshup_session(phone, {'type': 'text', 'text': text_message, 'previewUrl': True}, config), 'session'

    def _download_serializer():
        secret = (os.environ.get('SIGNATURE_PUBLIC_DOWNLOAD_SECRET') or os.environ.get('JWT_SECRET') or '').strip()
        if not secret:
            raise RuntimeError('Segredo para download temporário não configurado.')
        return URLSafeTimedSerializer(secret, salt='docwallet-signed-pdf-v1')

    def _signed_pdf_token(request_id, party_id, user_id):
        return _download_serializer().dumps({
            'request_id': str(request_id),
            'party_id': str(party_id),
            'user_id': str(user_id),
        })

    def _signed_pdf_url(request_id, party_id, user_id):
        token = _signed_pdf_token(request_id, party_id, user_id)
        return f"{_api_public_url()}/api/signatures/final-document/{urllib.parse.quote(token, safe='')}.pdf"

    def _send_gupshup_final_pdf(phone, party_name, title, pdf_url):
        config = _gupshup_config()
        if not _gupshup_ready(config):
            raise RuntimeError('Gupshup ainda não está configurada para envio.')
        filename = f"docwallet-{_safe_filename(title)}-assinado.pdf"
        document_message = {
            'type': 'document',
            'document': {
                'link': pdf_url,
                'filename': filename,
            },
        }
        if config['final_template_id']:
            # Expected approved template variables: {{1}} signer name, {{2}} document title.
            return _gupshup_template(
                phone,
                config['final_template_id'],
                [party_name, title],
                message=document_message,
                config=config,
            ), 'template'

        # Session API uses "file" + url/filename rather than the template media shape.
        session_message = {
            'type': 'file',
            'url': pdf_url,
            'filename': filename,
            'caption': f'{title} — documento assinado no DocWallet',
        }
        return _gupshup_session(phone, session_message, config), 'session'

    def _share_url(phone, message):
        base = f"https://wa.me/{phone}" if phone else 'https://wa.me/'
        return base + '?text=' + urllib.parse.quote(message)

    @app.get('/api/signatures/final-document/<token>.pdf')
    def public_final_document(token):
        try:
            payload = _download_serializer().loads(token, max_age=7200)
        except SignatureExpired:
            return fail('Este link temporário do PDF expirou.', 410)
        except (BadSignature, Exception):
            return fail('Link de PDF inválido.', 403)

        request_id = str(payload.get('request_id') or '')
        party_id = str(payload.get('party_id') or '')
        user_id = str(payload.get('user_id') or '')
        if not request_id or not party_id or not user_id:
            return fail('Link de PDF inválido.', 403)

        row = db.session.execute(text('''
            SELECT sr.id, sr.user_id, sr.status, sp.id AS party_id
              FROM signature_requests sr
              JOIN signature_parties sp ON sp.request_id = sr.id
             WHERE sr.id = :request_id
               AND sr.user_id = :user_id
               AND sp.id = :party_id
               AND sp.status = 'signed'
             LIMIT 1
        '''), {
            'request_id': request_id,
            'user_id': user_id,
            'party_id': party_id,
        }).mappings().first()
        if not row:
            return fail('Documento final indisponível para este link.', 404)
        if row['status'] != 'completed':
            return fail('O documento ainda não foi concluído.', 409)

        view = app.view_functions.get('download_signed_document')
        original = getattr(view, '__wrapped__', None) if view else None
        if not original:
            return fail('Exportação do PDF final indisponível.', 503)

        request.user = SimpleNamespace(id=user_id)
        return original(request_id)

    @app.get('/api/signatures/delivery/config')
    @auth_required
    def signature_delivery_config():
        config = _gupshup_config()
        return jsonify({
            'success': True,
            'emailConfigured': bool((os.environ.get('RESEND_API_KEY') or '').strip() and (os.environ.get('SIGNATURE_EMAIL_FROM') or '').strip()),
            'publicUrl': _public_url(),
            'whatsappMode': 'gupshup_api' if _gupshup_ready(config) else 'share_link',
            'whatsappConfigured': _gupshup_ready(config),
            'whatsappTemplateConfigured': bool(config['invite_template_id']),
            'whatsappFinalTemplateConfigured': bool(config['final_template_id']),
        })

    @app.post('/api/signatures/<request_id>/deliver')
    @auth_required
    def deliver_signature(request_id):
        return _deliver_core(request_id, request.get_json(silent=True) or {})

    def _deliver_core(request_id, body):
        party_id = str(body.get('party_id') or '').strip()
        channel = str(body.get('channel') or '').strip().lower()
        reminder = bool(body.get('reminder'))
        if not party_id:
            return fail('Informe o destinatário.', 400)
        if channel not in ('email', 'whatsapp'):
            return fail('Canal de envio inválido.', 400)

        party = _owned_party(request_id, party_id)
        if not party:
            return fail('Destinatário não encontrado.', 404)

        sign_url = f"{_public_url()}/sign/{party['code']}"
        if channel == 'whatsapp':
            phone = _clean_phone(body.get('phone') or party.get('phone'))
            message = f"Olá, {party['name']}. Você recebeu o documento \"{party['title']}\" para assinar eletronicamente no DocWallet: {sign_url}"
            if not phone:
                share_url = _share_url('', message)
                _add_event(request_id, party_id, 'delivery.whatsapp.prepared', {
                    'channel': 'whatsapp',
                    'mode': 'share_link',
                    'target_provided': False,
                    'target_last4': None,
                    'reminder': reminder,
                    'prepared_at': dt.datetime.utcnow().isoformat() + 'Z',
                })
                return jsonify({
                    'success': True,
                    'channel': 'whatsapp',
                    'mode': 'share_link',
                    'url': share_url,
                    'signUrl': sign_url,
                })

            config = _gupshup_config()
            if _gupshup_ready(config):
                try:
                    result, mode = _send_gupshup_invite(phone, party['name'], party['title'], sign_url, reminder=reminder)
                    message_id = result.get('messageId') or result.get('message_id') or result.get('id')
                    _add_event(request_id, party_id, 'delivery.whatsapp.sent', {
                        'channel': 'whatsapp',
                        'provider': 'gupshup',
                        'provider_message_id': message_id,
                        'mode': mode,
                        'target_last4': phone[-4:],
                        'reminder': reminder,
                        'sent_at': dt.datetime.utcnow().isoformat() + 'Z',
                    })
                    log('signature.delivery.whatsapp', request.user.id, 'signature', request_id, {
                        'party_id': party_id,
                        'provider': 'gupshup',
                        'mode': mode,
                        'reminder': reminder,
                    })
                    return jsonify({
                        'success': True,
                        'channel': 'whatsapp',
                        'provider': 'gupshup',
                        'mode': mode,
                        'messageId': message_id,
                        'signUrl': sign_url,
                    })
                except RuntimeError as exc:
                    share_url = _share_url(phone, message)
                    _add_event(request_id, party_id, 'delivery.whatsapp.fallback', {
                        'channel': 'whatsapp',
                        'provider': 'gupshup',
                        'target_last4': phone[-4:],
                        'reminder': reminder,
                        'reason': str(exc)[:300],
                        'prepared_at': dt.datetime.utcnow().isoformat() + 'Z',
                    })
                    return jsonify({
                        'success': True,
                        'channel': 'whatsapp',
                        'provider': 'gupshup',
                        'mode': 'share_link',
                        'url': share_url,
                        'signUrl': sign_url,
                        'warning': str(exc),
                    })

            share_url = _share_url(phone, message)
            _add_event(request_id, party_id, 'delivery.whatsapp.prepared', {
                'channel': 'whatsapp',
                'mode': 'share_link',
                'target_provided': True,
                'target_last4': phone[-4:],
                'reminder': reminder,
                'prepared_at': dt.datetime.utcnow().isoformat() + 'Z',
            })
            log('signature.delivery.whatsapp', request.user.id, 'signature', request_id, {
                'party_id': party_id,
                'provider': 'share_link',
                'reminder': reminder,
            })
            return jsonify({
                'success': True,
                'channel': 'whatsapp',
                'mode': 'share_link',
                'url': share_url,
                'signUrl': sign_url,
            })

        if not party['email']:
            return fail('Este destinatário não possui e-mail informado.', 400)
        try:
            result = _send_resend(party['email'], party['name'], party['title'], sign_url, reminder=reminder)
        except RuntimeError as exc:
            return fail(str(exc), 503)

        _add_event(request_id, party_id, 'delivery.email.sent', {
            'channel': 'email',
            'provider': 'resend',
            'provider_message_id': result.get('id'),
            'reminder': reminder,
            'sent_at': dt.datetime.utcnow().isoformat() + 'Z',
        })
        log('signature.delivery.email', request.user.id, 'signature', request_id, {'party_id': party_id, 'reminder': reminder})
        return jsonify({
            'success': True,
            'channel': 'email',
            'provider': 'resend',
            'messageId': result.get('id'),
            'signUrl': sign_url,
        })

    def invite_party_for(user_id, request_id, party_id, channel, reminder=False):
        """Envia convite/lembrete de assinatura fora de uma chamada HTTP (assistente do WhatsApp)."""
        from types import SimpleNamespace
        previous = getattr(request, 'user', None)
        request.user = SimpleNamespace(id=user_id)
        try:
            response = _deliver_core(request_id, {'party_id': party_id, 'channel': channel, 'reminder': reminder})
        finally:
            request.user = previous
        if isinstance(response, tuple):
            response = response[0]
        try:
            return response.get_json(silent=True) or {}
        except Exception:
            return {}

    app.extensions['docwallet_signature_invite'] = invite_party_for

    @app.post('/api/signatures/<request_id>/deliver-final')
    @auth_required
    def deliver_final_signature_document(request_id):
        body = request.get_json(silent=True) or {}
        party_id = str(body.get('party_id') or '').strip()
        if not party_id:
            return fail('Informe o destinatário.', 400)

        party = _owned_party(request_id, party_id)
        if not party:
            return fail('Destinatário não encontrado.', 404)
        if party['request_status'] != 'completed':
            return fail('O PDF final só pode ser enviado depois que todas as assinaturas forem concluídas.', 409)
        if party['status'] != 'signed':
            return fail('O PDF final só pode ser enviado a uma parte que concluiu a assinatura.', 409)

        phone = _clean_phone(body.get('phone') or party.get('phone'))
        pdf_url = _signed_pdf_url(request_id, party_id, party['user_id'])
        if not phone:
            share_url = _share_url(
                '',
                f"Olá, {party['name']}. O documento \"{party['title']}\" foi concluído no DocWallet. PDF final: {pdf_url}",
            )
            _add_event(request_id, party_id, 'delivery.whatsapp.final.prepared', {
                'channel': 'whatsapp',
                'mode': 'share_link',
                'target_provided': False,
                'target_last4': None,
                'prepared_at': dt.datetime.utcnow().isoformat() + 'Z',
            })
            return jsonify({
                'success': True,
                'channel': 'whatsapp',
                'mode': 'share_link',
                'url': share_url,
            })

        config = _gupshup_config()
        if _gupshup_ready(config):
            try:
                result, mode = _send_gupshup_final_pdf(phone, party['name'], party['title'], pdf_url)
                message_id = result.get('messageId') or result.get('message_id') or result.get('id')
                _add_event(request_id, party_id, 'delivery.whatsapp.final.sent', {
                    'channel': 'whatsapp',
                    'provider': 'gupshup',
                    'provider_message_id': message_id,
                    'mode': mode,
                    'target_last4': phone[-4:],
                    'sent_at': dt.datetime.utcnow().isoformat() + 'Z',
                })
                log('signature.delivery.whatsapp.final', request.user.id, 'signature', request_id, {
                    'party_id': party_id,
                    'provider': 'gupshup',
                    'mode': mode,
                })
                return jsonify({
                    'success': True,
                    'channel': 'whatsapp',
                    'provider': 'gupshup',
                    'mode': mode,
                    'messageId': message_id,
                })
            except RuntimeError as exc:
                share_url = _share_url(
                    phone,
                    f"Olá, {party['name']}. O documento \"{party['title']}\" foi concluído no DocWallet. PDF final: {pdf_url}",
                )
                _add_event(request_id, party_id, 'delivery.whatsapp.final.fallback', {
                    'channel': 'whatsapp',
                    'provider': 'gupshup',
                    'target_last4': phone[-4:],
                    'reason': str(exc)[:300],
                    'prepared_at': dt.datetime.utcnow().isoformat() + 'Z',
                })
                return jsonify({
                    'success': True,
                    'channel': 'whatsapp',
                    'provider': 'gupshup',
                    'mode': 'share_link',
                    'url': share_url,
                    'warning': str(exc),
                })

        share_url = _share_url(
            phone,
            f"Olá, {party['name']}. O documento \"{party['title']}\" foi concluído no DocWallet. PDF final: {pdf_url}",
        )
        _add_event(request_id, party_id, 'delivery.whatsapp.final.prepared', {
            'channel': 'whatsapp',
            'mode': 'share_link',
            'target_last4': phone[-4:],
            'prepared_at': dt.datetime.utcnow().isoformat() + 'Z',
        })
        return jsonify({
            'success': True,
            'channel': 'whatsapp',
            'mode': 'share_link',
            'url': share_url,
        })
