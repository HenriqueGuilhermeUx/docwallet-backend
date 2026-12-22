def install_payments(app, db, auth_required, fail, log):
    import datetime as dt
    import json
    import os
    import uuid
    import urllib.parse
    import urllib.request
    import urllib.error
    from flask import request, jsonify
    from sqlalchemy import text

    class PaymentIntent(db.Model):
        __tablename__ = 'payment_intents'
        id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
        user_id = db.Column(db.String(36), nullable=False, index=True)
        product_type = db.Column(db.String(40), nullable=False)
        method = db.Column(db.String(40), nullable=False)
        amount_cents = db.Column(db.Integer, nullable=False)
        currency = db.Column(db.String(10), default='BRL', nullable=False)
        status = db.Column(db.String(40), default='pending', nullable=False)
        provider = db.Column(db.String(40), nullable=True)
        provider_ref = db.Column(db.String(120), nullable=True)
        payload = db.Column(db.JSON, nullable=True)
        created_at = db.Column(db.DateTime, default=dt.datetime.utcnow, nullable=False)

    with app.app_context():
        db.create_all()
        db.session.execute(text("""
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
        """))
        db.session.commit()
        try:
            db.session.execute(text("ALTER TABLE dw_subscriptions ADD COLUMN seats INTEGER"))
            db.session.commit()
        except Exception:
            db.session.rollback()  # coluna já existe

    import dw_plans

    # Plano: pro_monthly, pro_annual, team_monthly:<usuários>, team_annual:<usuários>.
    # Pacotes: pack_signatures_20, pack_icp_10, pack_whatsapp_500.
    # Avulsos antigos: document, contract.
    PERIOD_DAYS = {'monthly': 30, 'annual': 365}

    def normalize_product(product_type, seats=None):
        value = (product_type or '').strip().lower()
        aliases = {
            'document_validation': 'document',
            'contract_validation': 'contract',
            'pro': 'pro_monthly',
            'team': 'team_monthly',
            'plus': 'plus_monthly',
            'empresa_plus': 'plus_monthly',
        }
        value = aliases.get(value, value)
        base, _, seat_part = value.partition(':')
        if base.startswith(('team_', 'plus_')):
            plan = base.partition('_')[0]
            return f"{base}:{dw_plans.normalize_seats(seats or seat_part or None, plan)}"
        return base

    def split_product(product_type):
        """('team', 'monthly', 8) / ('pro', 'annual', 1) / (None, None, None)."""
        base, _, seat_part = (product_type or '').partition(':')
        plan, _, cycle = base.partition('_')
        if plan in ('pro', 'team', 'plus') and cycle in PERIOD_DAYS:
            seats = dw_plans.normalize_seats(seat_part or None, plan) if plan in ('team', 'plus') else 1
            return plan, cycle, seats
        return None, None, None

    def price_for(product_type):
        if product_type == 'contract':
            return 790
        if product_type == 'document':
            return 390
        base, _, seat_part = product_type.partition(':')
        return dw_plans.price_cents(base, int(seat_part) if seat_part else None)

    def product_label(product_type):
        if product_type == 'contract':
            return 'Contrato DocWallet com assinatura e hash'
        if product_type == 'document':
            return 'Validacao de documento DocWallet'
        if product_type in dw_plans.PACKS:
            return 'DocWallet ' + dw_plans.PACKS[product_type]['label']
        plan, cycle, seats = split_product(product_type)
        if plan == 'pro':
            return 'DocWallet Autônomo - ' + ('12 meses' if cycle == 'annual' else '30 dias')
        if plan == 'team':
            return f"DocWallet Empresa ({seats} usuários) - " + ('12 meses' if cycle == 'annual' else '30 dias')
        if plan == 'plus':
            return f"DocWallet Empresa Plus ({seats} usuários) - " + ('12 meses' if cycle == 'annual' else '30 dias')
        return 'DocWallet'

    def grant_pack_if_paid(item):
        pack = dw_plans.PACKS.get(item.product_type)
        if item.status != 'paid' or not pack:
            return False
        done = db.session.execute(text('SELECT 1 FROM dw_plan_credit_grants WHERE payment_id = :p'), {'p': item.id}).first()
        if done:
            return False
        account, _ = dw_plans.account_for(item.user_id)
        db.session.execute(text("""
            INSERT INTO dw_plan_credit_grants (payment_id, account_id, kind, amount, created_at)
            VALUES (:p, :a, :k, :n, :now)
        """), {'p': item.id, 'a': account, 'k': pack['kind'], 'n': pack['amount'], 'now': dt.datetime.utcnow()})
        dw_plans.add_credits(account, pack['kind'], pack['amount'])
        db.session.commit()
        log('plan.pack_granted', item.user_id, 'payment', item.id, {'pack': item.product_type, 'account': account})
        return True

    def activate_plan_if_paid(item):
        if grant_pack_if_paid(item):
            return True
        product, cycle, seats = split_product(item.product_type)
        if item.status != 'paid' or not product:
            return False

        existing = db.session.execute(text("""
            SELECT plan, status, provider_ref, current_period_end
              FROM dw_subscriptions
             WHERE user_id = :u
             LIMIT 1
        """), {'u': item.user_id}).mappings().first()

        activation_ref = item.id
        if existing and existing['provider_ref'] == activation_ref and existing['status'] == 'active':
            return False

        now = dt.datetime.utcnow()
        start = now
        existing_end = existing['current_period_end'] if existing else None
        if isinstance(existing_end, str):
            try:
                existing_end = dt.datetime.fromisoformat(existing_end.rstrip('Z'))
            except ValueError:
                existing_end = None
        # Renovação do mesmo plano soma ao período que falta; troca de plano vale já.
        if existing_end and existing_end > now and existing and existing['plan'] == product and existing['status'] == 'active':
            start = existing_end
        end = start + dt.timedelta(days=PERIOD_DAYS[cycle])

        params = {
            'plan': product,
            'provider': item.provider or 'woovi',
            'provider_ref': activation_ref,
            'period_start': start,
            'period_end': end,
            'seats': seats,
            'now': now,
            'u': item.user_id,
        }
        if existing:
            db.session.execute(text("""
                UPDATE dw_subscriptions
                   SET plan = :plan,
                       status = 'active',
                       provider = :provider,
                       provider_ref = :provider_ref,
                       current_period_start = :period_start,
                       current_period_end = :period_end,
                       seats = :seats,
                       updated_at = :now
                 WHERE user_id = :u
            """), params)
        else:
            db.session.execute(text("""
                INSERT INTO dw_subscriptions (
                    user_id, plan, status, provider, provider_ref,
                    current_period_start, current_period_end, seats, created_at, updated_at
                ) VALUES (
                    :u, :plan, 'active', :provider, :provider_ref,
                    :period_start, :period_end, :seats, :now, :now
                )
            """), params)

        db.session.execute(
            text("UPDATE users SET plan = :plan WHERE id = :u"),
            {'plan': product, 'u': item.user_id},
        )
        db.session.commit()
        log('subscription.activated', item.user_id, 'subscription', item.user_id, {
            'plan': product,
            'cycle': cycle,
            'seats': seats,
            'payment_id': item.id,
            'period_end': end.isoformat() + 'Z',
        })
        return True

    def normalize_woovi_url(url):
        # OpenPix virou Woovi: env antiga é normalizada na leitura, sem
        # precisar mexer no Render. Só os hosts de produção antigos são
        # reescritos; qualquer outro host (sandbox, por exemplo) fica como
        # está. O path legado /api/openpix/v1 vira /api/v1.
        parsed = urllib.parse.urlsplit(url.strip())
        host = (parsed.hostname or '').lower()
        if host in ('api.openpix.com', 'api.openpix.com.br'):
            netloc = 'api.woovi.com'
            if parsed.port:
                netloc += ':' + str(parsed.port)
            parsed = parsed._replace(scheme='https', netloc=netloc)
        path = parsed.path
        if path.rstrip('/').endswith('/api/openpix/v1'):
            # Base antiga com o sufixo legado: remove, pois quem chama
            # acrescenta /api/v1/charge em seguida.
            path = path.rstrip('/')[:-len('/api/openpix/v1')]
        elif '/api/openpix/v1/' in path:
            path = path.replace('/api/openpix/v1/', '/api/v1/', 1)
        return urllib.parse.urlunsplit(parsed._replace(path=path))

    def woovi_charge_url():
        direct_url = os.environ.get('WOOVI_CHARGE_URL', '').strip()
        if direct_url:
            return normalize_woovi_url(direct_url)
        base_url = os.environ.get('WOOVI_BASE_URL', '').strip() or 'https://api.woovi.com'
        return normalize_woovi_url(base_url).rstrip('/') + '/api/v1/charge'

    def woovi_auth_headers():
        token = os.environ.get('WOOVI_APP_ID', '').strip()
        if not token:
            return None
        auth_value = token if token.lower().startswith('bearer ') else 'Bearer ' + token
        return {
            'Content-Type': 'application/json',
            'Authorization': auth_value,
        }

    def request_json(url, method='GET', payload=None):
        headers = woovi_auth_headers()
        if not headers:
            raise RuntimeError('WOOVI_APP_ID precisa ser configurado no Render.')

        data = None
        if payload is not None:
            data = json.dumps(payload).encode('utf-8')

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=25) as response:
            raw = response.read().decode('utf-8')
            return json.loads(raw) if raw else {}

    def charge_from_payload(provider_payload):
        if not isinstance(provider_payload, dict):
            return {}
        return provider_payload.get('charge') or provider_payload.get('pixQrCode') or provider_payload

    def pix_from_charge(charge):
        payment_methods = charge.get('paymentMethods') or {}
        return payment_methods.get('pix') or {}

    def normalize_provider_status(status):
        value = (status or '').strip().upper()
        if value in ('COMPLETED', 'PAID', 'APPROVED', 'CONCLUDED', 'CONFIRMED'):
            return 'paid'
        if value in ('EXPIRED', 'CANCELED', 'CANCELLED'):
            return 'expired'
        if value in ('ACTIVE', 'PENDING', 'CREATED'):
            return 'pending'
        return value.lower() or 'pending'

    def payment_to_dict(item):
        payload = item.payload or {}
        charge = charge_from_payload(payload)
        pix = pix_from_charge(charge)
        return {
            'id': item.id,
            'product_type': item.product_type,
            'method': item.method,
            'amount_cents': item.amount_cents,
            'amount_label': 'R$ ' + format(item.amount_cents / 100, '.2f').replace('.', ','),
            'currency': item.currency,
            'status': item.status,
            'provider': item.provider,
            'provider_ref': item.provider_ref,
            'br_code': charge.get('brCode') or pix.get('brCode'),
            'qr_code_image': charge.get('qrCodeImage') or pix.get('qrCodeImage'),
            'payment_link_url': charge.get('paymentLinkUrl'),
            'correlation_id': charge.get('correlationID') or item.provider_ref,
            'tx_id': charge.get('txId') or pix.get('txId') or pix.get('transactionID'),
            'created_at': item.created_at.isoformat() + 'Z' if item.created_at else None,
            'paid_at': None,
        }

    def refresh_woovi_status(item):
        if item.provider != 'woovi' or not item.provider_ref:
            return item

        encoded_ref = urllib.parse.quote(item.provider_ref, safe='')
        url = woovi_charge_url().rstrip('/') + '/' + encoded_ref
        provider_payload = request_json(url, method='GET')
        charge = charge_from_payload(provider_payload)
        pix = pix_from_charge(charge)
        provider_status = charge.get('status') or pix.get('status')
        item.status = normalize_provider_status(provider_status)
        item.payload = provider_payload
        db.session.commit()
        return item

    @app.get('/api/payments/products')
    def payment_products():
        catalog = dw_plans.public_catalog()
        products = {
            'document_storage': {'amount_cents': 0, 'label': 'Guardar e compartilhar documentos'},
            'document_validation': {'amount_cents': 390, 'label': 'Validacao avancada de documento'},
            'contract_validation': {'amount_cents': 790, 'label': 'Validacao avancada de contrato'},
        }
        for product in ('pro_monthly', 'pro_annual', 'team_monthly', 'team_annual', 'plus_monthly', 'plus_annual'):
            products[product] = {'amount_cents': dw_plans.price_cents(product), 'label': product_label(normalize_product(product))}
        for pack_id, pack in dw_plans.PACKS.items():
            products[pack_id] = {'amount_cents': pack['price'], 'label': pack['label']}
        return jsonify({'success': True, 'products': products, 'plans': catalog['plans'], 'packs': catalog['packs']})

    @app.post('/api/payments/intent')
    @auth_required
    def create_payment_intent():
        body = request.get_json(silent=True) or {}
        product_type = normalize_product(body.get('product_type') or 'document', body.get('seats'))
        method = body.get('method') or 'wallet'
        try:
            amount = price_for(product_type)
        except ValueError as exc:
            return fail(str(exc), 400)
        item = PaymentIntent(user_id=request.user.id, product_type=product_type, method=method, amount_cents=amount, provider='docwallet')
        db.session.add(item)
        db.session.commit()
        log('payment.intent', request.user.id, 'payment', item.id, {'product_type': product_type, 'method': method})
        return jsonify({'success': True, 'payment': payment_to_dict(item)}), 201

    @app.post('/api/payments/woovi')
    @auth_required
    def create_woovi_payment():
        body = request.get_json(silent=True) or {}
        product_type = normalize_product(body.get('product_type') or 'document', body.get('seats'))
        try:
            amount = price_for(product_type)
        except ValueError as exc:
            return fail(str(exc), 400)
        if not os.environ.get('WOOVI_APP_ID', '').strip():
            item = PaymentIntent(user_id=request.user.id, product_type=product_type, method='pix', amount_cents=amount, provider='woovi', status='config_required')
            db.session.add(item)
            db.session.commit()
            return jsonify({'success': False, 'error': 'WOOVI_APP_ID precisa ser configurado no Render.', 'payment': payment_to_dict(item)}), 400

        item = PaymentIntent(user_id=request.user.id, product_type=product_type, method='pix', amount_cents=amount, provider='woovi', status='pending')
        db.session.add(item)
        db.session.commit()

        correlation_id = 'dw_' + item.id.replace('-', '')
        payload = {
            'correlationID': correlation_id,
            'value': amount,
            'comment': product_label(product_type),
            'expiresIn': 1800,
            'customer': {
                'name': getattr(request.user, 'name', None) or request.user.email,
                'email': request.user.email,
            },
            'additionalInfo': [
                {'key': 'Product', 'value': product_label(product_type)},
                {'key': 'PaymentID', 'value': item.id},
            ],
        }

        url = woovi_charge_url()
        separator = '&' if '?' in url else '?'
        url = url + separator + 'return_existing=true'

        try:
            provider_payload = request_json(url, method='POST', payload=payload)
        except urllib.error.HTTPError as exc:
            body_text = exc.read().decode('utf-8') if exc.fp else ''
            item.status = 'failed'
            item.payload = {'error': body_text[:500]}
            db.session.commit()
            return fail('Erro ao criar cobrança Pix Woovi: ' + body_text[:200], 400)
        except Exception as exc:
            item.status = 'failed'
            item.payload = {'error': str(exc)}
            db.session.commit()
            return fail('Erro ao conectar com Woovi: ' + str(exc), 400)

        charge = charge_from_payload(provider_payload)
        pix = pix_from_charge(charge)
        item.provider_ref = charge.get('correlationID') or correlation_id
        item.status = normalize_provider_status(charge.get('status') or pix.get('status') or 'ACTIVE')
        item.payload = provider_payload
        db.session.commit()
        log('payment.woovi.created', request.user.id, 'payment', item.id, {'product_type': product_type, 'amount_cents': amount, 'provider_ref': item.provider_ref})
        return jsonify({'success': True, 'payment': payment_to_dict(item)}), 201

    @app.get('/api/payments/<payment_id>')
    @auth_required
    def get_payment(payment_id):
        item = PaymentIntent.query.filter_by(id=payment_id, user_id=request.user.id).first()
        if not item:
            return fail('Pagamento não encontrado.', 404)

        if item.provider == 'woovi' and item.provider_ref:
            try:
                item = refresh_woovi_status(item)
                activate_plan_if_paid(item)
            except urllib.error.HTTPError as exc:
                body_text = exc.read().decode('utf-8') if exc.fp else ''
                return fail('Erro ao consultar pagamento Woovi: ' + body_text[:200], 400)
            except Exception as exc:
                return fail('Erro ao consultar pagamento Woovi: ' + str(exc), 400)

        return jsonify({'success': True, 'payment': payment_to_dict(item)})

    @app.post('/api/payments/woovi/webhook')
    def woovi_webhook():
        body = request.get_json(silent=True) or {}
        charge = charge_from_payload(body)
        pix = pix_from_charge(charge)
        correlation_id = charge.get('correlationID') or pix.get('correlationID')
        if not correlation_id:
            return jsonify({'success': True, 'ignored': True})

        item = PaymentIntent.query.filter_by(provider='woovi', provider_ref=correlation_id).first()
        if not item:
            return jsonify({'success': True, 'ignored': True})

        # Do not activate a plan from the webhook body alone. Re-read the
        # canonical charge at Woovi before trusting a paid status.
        item.payload = body
        db.session.commit()
        verified = False
        try:
            item = refresh_woovi_status(item)
            activate_plan_if_paid(item)
            verified = True
        except Exception as exc:
            log('payment.woovi.webhook_verify_failed', item.user_id, 'payment', item.id, {
                'error': str(exc)[:300],
            })

        log('payment.woovi.webhook', item.user_id, 'payment', item.id, {
            'status': item.status,
            'provider_verified': verified,
        })
        return jsonify({'success': True, 'providerVerified': verified})
