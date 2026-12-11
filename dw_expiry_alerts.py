"""Alerta PROATIVO de vencimento (job diário, flag DESLIGADA por padrão).

Hoje o DocWallet gera ``document_alert`` e responde "Pendências" no
WhatsApp, mas ninguém avisa antes de vencer. Este módulo fecha o ciclo:

- ``DOCWALLET_EXPIRY_ALERTS_ENABLED=false`` (default): o job não envia
  nada e nem cria tabela. Ligar é decisão do Henrique, depois de aprovar
  o template WhatsApp na Meta/Gupshup e criar o cron diário no Render.
- Marcos de envio (dias até vencer): 30, 7, 3, 1, 0 e 1 dia após vencer.
  Configurável em ``DOCWALLET_EXPIRY_ALERT_MILESTONES`` (ex.: "30,7,1,0").
- Idempotência: ``dw_expiry_alert_dispatches`` com chave única
  alerta+canal+dia; rodar o job 2x no mesmo dia não duplica envio.
- WhatsApp: SOMENTE template aprovado (janela de 24h da Meta não vale
  para aviso proativo). Sem ``DOCWALLET_EXPIRY_WHATSAPP_TEMPLATE_ID`` o
  canal é pulado e registrado — nunca manda texto livre proativo.
  Parâmetros do template, nesta ordem: {{1}} nome, {{2}} documento,
  {{3}} data de vencimento (dd/mm/aaaa).
- E-mail: Resend (``RESEND_API_KEY`` + ``DOCWALLET_ALERT_EMAIL_FROM`` ou
  ``SIGNATURE_EMAIL_FROM``).
- ``--dry-run``: lista o que enviaria, sem enviar e sem gravar dispatch.

Uso (cron diário, ex. Render Cron Job chamando o mesmo serviço):
    python -m dw_expiry_alerts --dry-run
    python -m dw_expiry_alerts
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Dict, List, Optional

FLAG = "DOCWALLET_EXPIRY_ALERTS_ENABLED"
DEFAULT_MILESTONES = (30, 7, 3, 1, 0, -1)

DISPATCH_DDL = """
CREATE TABLE IF NOT EXISTS dw_expiry_alert_dispatches (
    id VARCHAR(36) PRIMARY KEY,
    alert_id VARCHAR(36) NOT NULL,
    user_id VARCHAR(36) NOT NULL,
    channel VARCHAR(20) NOT NULL,
    dispatch_date VARCHAR(10) NOT NULL,
    dedupe_key VARCHAR(120) NOT NULL UNIQUE,
    status VARCHAR(30) NOT NULL,
    detail TEXT,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL
)
"""


def enabled() -> bool:
    return os.environ.get(FLAG, "false").strip().lower() == "true"


def milestones() -> List[int]:
    raw = (os.environ.get("DOCWALLET_EXPIRY_ALERT_MILESTONES") or "").strip()
    if not raw:
        return list(DEFAULT_MILESTONES)
    out = []
    for part in raw.split(","):
        try:
            out.append(int(part.strip()))
        except ValueError:
            continue
    return out or list(DEFAULT_MILESTONES)


def _as_date(value) -> Optional[dt.date]:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except Exception:
        return None


def due_candidates(db, today: dt.date) -> List[Dict[str, Any]]:
    """Alertas ativos cujo vencimento cai num marco de envio hoje."""
    from sqlalchemy import text
    marks = milestones()
    if not marks:
        return []
    earliest = today + dt.timedelta(days=min(marks))
    latest = today + dt.timedelta(days=max(marks))
    try:
        rows = db.session.execute(text(
            "SELECT a.id AS alert_id, a.user_id, a.document_id, a.title, a.message, "
            "a.due_date, a.severity, u.name AS user_name, u.email AS user_email, "
            "d.name AS document_name "
            "FROM document_alert a "
            "JOIN users u ON u.id = a.user_id "
            "LEFT JOIN documents d ON d.id = a.document_id "
            "WHERE a.status = 'active' AND a.due_date IS NOT NULL "
            "AND a.due_date >= :earliest AND a.due_date <= :latest "
            "ORDER BY a.due_date, a.id"
        ), {"earliest": earliest, "latest": latest}).mappings().all()
    except Exception:
        db.session.rollback()
        return []
    out = []
    for row in rows:
        due = _as_date(row["due_date"])
        if due is None or (due - today).days not in marks:
            continue
        item = dict(row)
        item["due_date"] = due
        item["days_until"] = (due - today).days
        item["phone"] = _phone_for(db, item["user_id"])
        out.append(item)
    return out


def _phone_for(db, user_id: str) -> Optional[str]:
    from sqlalchemy import text
    try:
        row = db.session.execute(text(
            "SELECT phone_e164 FROM dw_user_profiles WHERE user_id = :u LIMIT 1"),
            {"u": user_id}).mappings().first()
        return row["phone_e164"] if row else None
    except Exception:
        db.session.rollback()
        return None


def alert_text(item: Dict[str, Any]) -> str:
    due = item["due_date"].strftime("%d/%m/%Y")
    name = item.get("document_name") or item.get("title") or "documento"
    if item["days_until"] > 0:
        when = f"vence em {item['days_until']} dia(s), em {due}"
    elif item["days_until"] == 0:
        when = f"vence hoje ({due})"
    else:
        when = f"venceu em {due}"
    return f"DocWallet: \"{name}\" {when}. Veja suas pendências no app."


# ------------------------------------------------------------------ envios
def send_email(item: Dict[str, Any]) -> bool:
    api_key = (os.environ.get("RESEND_API_KEY") or "").strip()
    sender = (os.environ.get("DOCWALLET_ALERT_EMAIL_FROM")
              or os.environ.get("SIGNATURE_EMAIL_FROM") or "").strip()
    to = (item.get("user_email") or "").strip()
    if not api_key or not sender or not to:
        return False
    body = json.dumps({
        "from": sender, "to": [to],
        "subject": "DocWallet: documento vencendo",
        "text": alert_text(item),
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.resend.com/emails", data=body, method="POST",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        return True
    except Exception:
        return False


def send_whatsapp_template(item: Dict[str, Any]) -> Optional[bool]:
    """True/False envio; None = sem template configurado (não enviar)."""
    template_id = (os.environ.get("DOCWALLET_EXPIRY_WHATSAPP_TEMPLATE_ID") or "").strip()
    api_key = (os.environ.get("GUPSHUP_API_KEY") or "").strip()
    source = re.sub(r"\D+", "", os.environ.get("GUPSHUP_BUSINESS_DISPLAY_NUMBER") or "")
    dest = re.sub(r"\D+", "", str(item.get("phone") or ""))
    if len(dest) in (10, 11):
        dest = "55" + dest
    if not template_id:
        return None
    if not api_key or not source or not dest:
        return False
    fields = {
        "channel": "whatsapp", "source": source, "destination": dest,
        "src.name": (os.environ.get("GUPSHUP_APP_NAME") or "DocWallet").strip() or "DocWallet",
        "template": json.dumps({"id": template_id, "params": [
            (item.get("user_name") or "").split(" ")[0] or "Olá",
            item.get("document_name") or item.get("title") or "documento",
            item["due_date"].strftime("%d/%m/%Y"),
        ]}, ensure_ascii=False),
    }
    req = urllib.request.Request(
        "https://api.gupshup.io/wa/api/v1/template/msg",
        data=urllib.parse.urlencode(fields).encode("utf-8"), method="POST",
        headers={"apikey": api_key, "Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        return True
    except Exception:
        return False


# ------------------------------------------------------------------ job
def _ensure_table(db) -> None:
    from sqlalchemy import text
    db.session.execute(text(DISPATCH_DDL))
    db.session.commit()


def _claim(db, item, channel: str, today: dt.date) -> Optional[str]:
    """Reserva o envio do dia. None = já houve dispatch (idempotente)."""
    from sqlalchemy import text
    dedupe = f"{item['alert_id']}:{channel}:{today.isoformat()}"
    dispatch_id = str(uuid.uuid4())
    now = dt.datetime.utcnow()
    try:
        db.session.execute(text(
            "INSERT INTO dw_expiry_alert_dispatches (id, alert_id, user_id, channel, "
            "dispatch_date, dedupe_key, status, created_at, updated_at) "
            "VALUES (:id, :a, :u, :c, :d, :k, 'pending', :now, :now)"
        ), {"id": dispatch_id, "a": item["alert_id"], "u": item["user_id"],
            "c": channel, "d": today.isoformat(), "k": dedupe, "now": now})
        db.session.commit()
        return dispatch_id
    except Exception:
        db.session.rollback()
        return None


def _finish(db, dispatch_id: str, status: str, detail: str = "") -> None:
    from sqlalchemy import text
    db.session.execute(text(
        "UPDATE dw_expiry_alert_dispatches SET status = :s, detail = :d, updated_at = :now "
        "WHERE id = :id"), {"s": status, "d": detail[:500], "now": dt.datetime.utcnow(),
                            "id": dispatch_id})
    db.session.commit()


def run_daily(db, today: Optional[dt.date] = None, dry_run: bool = False,
              senders: Optional[Dict[str, Callable]] = None) -> Dict[str, Any]:
    """Roda o job uma vez. Flag desligada = não faz nada (nem dry-run envia)."""
    today = today or dt.date.today()
    if not enabled() and not dry_run:
        return {"enabled": False, "dryRun": False, "candidates": 0, "sent": 0,
                "skipped": 0, "failed": 0, "detail": f"{FLAG}=false: nada enviado."}
    items = due_candidates(db, today)
    senders = senders or {"email": send_email, "whatsapp": send_whatsapp_template}
    result = {"enabled": enabled(), "dryRun": dry_run, "candidates": len(items),
              "sent": 0, "skipped": 0, "failed": 0, "items": []}
    if dry_run:
        for item in items:
            result["items"].append({"alertId": item["alert_id"], "daysUntil": item["days_until"],
                                    "channels": [c for c in ("email", "whatsapp")
                                                 if c == "email" and item.get("user_email")
                                                 or c == "whatsapp" and item.get("phone")],
                                    "text": alert_text(item)})
        return result
    _ensure_table(db)
    for item in items:
        for channel in ("email", "whatsapp"):
            if channel == "email" and not item.get("user_email"):
                continue
            if channel == "whatsapp" and not item.get("phone"):
                continue
            dispatch_id = _claim(db, item, channel, today)
            if not dispatch_id:
                result["skipped"] += 1
                continue
            try:
                outcome = senders[channel](item)
            except Exception as exc:  # sender nunca derruba o job inteiro
                outcome, detail = False, str(exc)
            else:
                detail = ""
            if outcome is None:
                _finish(db, dispatch_id, "skipped_no_template",
                        "Template WhatsApp não configurado; texto livre proativo não é enviado.")
                result["skipped"] += 1
            elif outcome:
                _finish(db, dispatch_id, "sent", detail)
                result["sent"] += 1
                if channel == "whatsapp":
                    try:
                        import dw_plans
                        dw_plans.record(item["user_id"], "whatsapp", 1, commit=True)
                    except Exception:
                        pass
            else:
                _finish(db, dispatch_id, "failed", detail or "envio recusado/sem configuração")
                result["failed"] += 1
    return result


def install_expiry_alerts(app, db, log):
    """Só registra o comando CLI. Nenhuma rota nova, nenhum envio no boot."""
    import click

    @app.cli.command("expiry-alerts")
    @click.option("--dry-run", is_flag=True, help="Lista candidatos sem enviar.")
    def expiry_alerts_command(dry_run):
        outcome = run_daily(db, dry_run=dry_run)
        print(json.dumps(outcome, ensure_ascii=False, default=str))
        log("expiry_alerts.run", None, "job", None,
            {k: outcome.get(k) for k in ("enabled", "dryRun", "candidates", "sent", "skipped", "failed")})

    app.extensions["docwallet_expiry_alerts"] = run_daily
    print(f"DocWallet expiry alerts installed (enabled={enabled()}).")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Alerta proativo de vencimento DocWallet")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    from app import app, db  # noqa: E402
    with app.app_context():
        print(json.dumps(run_daily(db, dry_run=args.dry_run), ensure_ascii=False, default=str))
