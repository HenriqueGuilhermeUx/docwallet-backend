from pathlib import Path

path = Path(__file__).resolve().parent / 'app.py'
text = path.read_text(encoding='utf-8')

snippet = r'''

# BEGIN_DW_REVIEW_USER
@app.post('/api/review/ensure-google-user')
def _dw_ensure_google_review_user():
    """Cria/atualiza a conta de teste do revisor do Google Play.

    Fechado por padrão: só funciona com DOCWALLET_REVIEW_SETUP_SECRET,
    DOCWALLET_REVIEW_EMAIL e DOCWALLET_REVIEW_PASSWORD definidos no ambiente,
    e o segredo vai só no header X-Setup-Secret.
    """
    secret = (os.environ.get('DOCWALLET_REVIEW_SETUP_SECRET') or '').strip()
    provided = (request.headers.get('X-Setup-Secret') or '').strip()
    if not secret or not provided or not hmac.compare_digest(provided, secret):
        return error_response('Acesso negado.', 403)

    email = (os.environ.get('DOCWALLET_REVIEW_EMAIL') or '').strip().lower()
    password = os.environ.get('DOCWALLET_REVIEW_PASSWORD') or ''
    name = os.environ.get('DOCWALLET_REVIEW_NAME') or 'Google Play Reviewer'
    if not email or len(password) < 12:
        return error_response('Conta de revisão não configurada no ambiente.', 503)

    user = User.query.filter_by(email=email).first()
    if user and user.name != name:
        # Nunca reescreve a senha de uma conta que não é a de revisão.
        return error_response('Este e-mail pertence a outra conta.', 409)
    if user:
        user.password_hash = hash_password(password)
        user.plan = user.plan or 'free'
    else:
        user = User(name=name, email=email, password_hash=hash_password(password), plan='free')
        db.session.add(user)
    db.session.commit()
    audit('review.google_user_ready', user.id, 'user', user.id)
    return jsonify({'success': True, 'user': user_to_dict(user), 'email': email})
# END_DW_REVIEW_USER
'''

if 'BEGIN_DW_REVIEW_USER' not in text:
    text = text.replace('\n\nif __name__ == "__main__":', snippet + '\n\nif __name__ == "__main__":')

path.write_text(text, encoding='utf-8')
print('DocWallet review user patch applied.')
