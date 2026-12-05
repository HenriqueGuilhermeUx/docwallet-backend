# Scripts *_patch.py (legado)

Até 12/2026 o Render rodava 11 scripts no start que reescreviam `app.py`, `dw_sign.py`
e `dw_icp_signature.py` a cada boot. O resultado agora está comitado no código e o
start é só `gunicorn`.

- Os scripts continuam no repo e são idempotentes: rodar de novo não muda nada
  (o CI verifica isso). Servem de histórico e para o caso de o Start Command antigo
  ainda estar configurado no painel do Render.
- **Não crie patch novo.** Edite `app.py` / `dw_*.py` direto.
- Depois que o Start Command do painel estiver só com `gunicorn ...`, os scripts
  podem ser apagados num PR futuro.
