"""Planos, franquias e travas do DocWallet.

Fonte única de verdade para preço, limites e uso. Os outros módulos chamam:

- ``consume(user_id, kind, n)``   gasta franquia (assinaturas, ICP, WhatsApp) ou levanta PlanLimit
- ``require_feature(user_id, f)`` exige recurso do plano (workspace, whatsapp)
- ``check_documents(user_id)``    limite de documentos guardados (plano Grátis)
- ``check_seat(owner_id, ...)``   limite de usuários do plano Equipe
- ``record(user_id, kind, n)``    só conta (mensagens que o DocWallet envia)

Quem paga: se a pessoa é membro de uma empresa cujo dono tem plano Equipe
(ou Business/parceiro), o consumo vai para a conta do dono. Senão, para ela mesma.

``PlanLimit`` vira HTTP 402 com ``code: plan_limit`` e o que falta para liberar.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional, Tuple

from flask import jsonify
from sqlalchemy import text

_db = None
_log = None

TRIAL_DAYS = int(os.environ.get("PLAN_TRIAL_DAYS", "14"))

# Preços em centavos. Limites mensais; None = sem limite.
CATALOG: Dict[str, Dict[str, Any]] = {
    "free": {
        "name": "Grátis",
        "tagline": "Para organizar seus documentos pessoais.",
        "audience": "Pessoa física",
        "monthly": 0,
        "annual": 0,
        "seats": 1,
        "limits": {"documents": 50, "signatures": 3, "icp": 0, "whatsapp": 0},
        "features": {"whatsapp": False, "workspace": False, "expenses": False},
        "highlights": [
            "Até 50 documentos guardados",
            "3 assinaturas eletrônicas por mês",
            "Leitura e organização de PDF e foto",
            "Modelos de contrato prontos",
            "Links de compartilhamento com prazo",
        ],
    },
    # Id legado "pro" = Autônomo (assinantes e códigos de pagamento antigos
    # continuam válidos; só nome/limites mudam).
    "pro": {
        "name": "Autônomo",
        "tagline": "Para o profissional que resolve tudo pelo celular.",
        "audience": "Autônomos e profissionais",
        "monthly": 4990,
        "annual": 49900,
        "seats": 1,
        "limits": {"documents": 500, "signatures": 30, "icp": 10, "whatsapp": 300},
        "features": {"whatsapp": True, "workspace": False, "expenses": False},
        "highlights": [
            "Até 500 documentos ativos guardados",
            "DocWallet no seu WhatsApp (300 mensagens/mês)",
            "30 assinaturas eletrônicas por mês",
            "10 assinaturas ICP-Brasil por mês",
            "Leitura e organização de PDF e foto",
            "Pendências e vencimentos",
        ],
    },
    # Id legado "team" = Empresa. ICP 25 p/ novos; quem já assinava mantém
    # 40 via dw_subscriptions.icp_limit_override (grandfather, ver install).
    "team": {
        "name": "Empresa",
        "tagline": "Para a empresa que recebe comprovante e contrato de muita gente.",
        "audience": "Pequenas e médias empresas",
        "monthly": 9990,
        "annual": 99900,
        "seats": 5,
        "extra_seat_monthly": 1490,
        "extra_seat_annual": 14900,
        "max_seats": 200,
        "limits": {"documents": 2000, "signatures": 100, "icp": 25, "whatsapp": 1500},
        "per_extra_seat": {"signatures": 10, "whatsapp": 150},
        "features": {"whatsapp": True, "workspace": True, "expenses": True},
        "highlights": [
            "5 usuários incluídos (+R$ 14,90 por usuário extra)",
            "Equipe envia comprovantes pelo WhatsApp",
            "Aprovação de despesas, orçamento de viagem e relatório",
            "Até 2.000 documentos ativos guardados",
            "100 assinaturas eletrônicas por mês",
            "25 assinaturas ICP-Brasil por mês",
            "1.500 mensagens de WhatsApp por mês",
            "Painel do gestor e projetos",
        ],
    },
    "plus": {
        "name": "Empresa Plus",
        "tagline": "Para a operação que guarda documento de muita gente, todo dia.",
        "audience": "Empresas em crescimento",
        "monthly": 19990,
        "annual": 199900,
        "seats": 15,
        "extra_seat_monthly": 1490,
        "extra_seat_annual": 14900,
        "max_seats": 200,
        "limits": {"documents": 10000, "signatures": 300, "icp": 60, "whatsapp": 4000},
        "per_extra_seat": {"signatures": 10, "whatsapp": 150},
        "features": {"whatsapp": True, "workspace": True, "expenses": True},
        "highlights": [
            "15 usuários incluídos (+R$ 14,90 por usuário extra)",
            "Até 10.000 documentos ativos guardados",
            "300 assinaturas eletrônicas por mês",
            "60 assinaturas ICP-Brasil por mês",
            "4.000 mensagens de WhatsApp por mês",
            "Equipe envia comprovantes pelo WhatsApp",
            "Painel do gestor e projetos",
        ],
    },
    "business": {
        "name": "Business",
        "tagline": "Para operações com volume, integrações e API.",
        "audience": "Operações sob medida",
        "monthly": None,
        "annual": None,
        "seats": None,
        "limits": {"documents": None, "signatures": None, "icp": None, "whatsapp": None},
        "features": {"whatsapp": True, "workspace": True, "expenses": True},
        "highlights": [
            "Tudo do Empresa Plus, sem franquias fixas",
            "DocFlow: processos com etapas e aprovações",
            "API e integrações",
            "Número de WhatsApp dedicado",
            "Contrato e SLA",
        ],
    },
    # Contas ligadas ao NexOffice: o NexOffice cobra o cliente final.
    "partner": {
        "name": "Parceiro NexOffice",
        "tagline": "",
        "audience": "",
        "monthly": None,
        "annual": None,
        "seats": None,
        "limits": {"documents": None, "signatures": None, "icp": None, "whatsapp": None},
        "features": {"whatsapp": True, "workspace": True, "expenses": True},
        "highlights": [],
        "hidden": True,
    },
}

PACKS: Dict[str, Dict[str, Any]] = {
    "pack_signatures_20": {"kind": "signatures", "amount": 20, "price": 1990, "label": "+20 assinaturas eletrônicas"},
    "pack_icp_10": {"kind": "icp", "amount": 10, "price": 990, "label": "+10 assinaturas ICP-Brasil"},
    "pack_whatsapp_500": {"kind": "whatsapp", "amount": 500, "price": 2990, "label": "+500 mensagens de WhatsApp"},
    # Capacidade extra de documentos ativos. A cobrança é mensal no catálogo,
    # mas o crédito atual não expira sozinho: renovação/expiração é manual
    # até existir assinatura recorrente de pacote (ver docs/tinindo-backend.md).
    "pack_documents_1000": {"kind": "documents", "amount": 1000, "price": 1990, "label": "+1.000 documentos ativos"},
}

# Nomes novos -> ids legados (códigos antigos nunca quebram).
LEGACY_PLAN_ALIASES = {
    "autonomo": "pro", "autônomo": "pro",
    "empresa": "team", "equipe": "team",
    "empresa_plus": "plus", "empresa-plus": "plus", "plus": "plus",
}


def normalize_plan(value) -> str:
    plan = str(value or "free").strip().lower()
    return LEGACY_PLAN_ALIASES.get(plan, plan)

RANK = {"free": 0, "pro": 1, "team": 2, "plus": 3, "business": 4, "partner": 4}

KIND_LABEL = {
    "documents": "documentos guardados",
    "signatures": "assinaturas eletrônicas",
    "icp": "assinaturas ICP-Brasil",
    "whatsapp": "mensagens de WhatsApp",
    "seats": "usuários",
    "workspace": "empresa e equipe",
    "whatsapp_feature": "WhatsApp",
}


class PlanLimit(Exception):
    def __init__(self, kind: str, plan: str, limit: Optional[int] = None, used: Optional[int] = None, message: str = ""):
        self.kind = kind
        self.plan = plan
        self.limit = limit
        self.used = used
        self.upgrade_to = suggest_upgrade(plan, kind)
        self.message = message or default_message(kind, plan, limit)
        super().__init__(self.message)

    def payload(self) -> Dict[str, Any]:
        pack = next((pid for pid, p in PACKS.items() if p["kind"] == self.kind), None)
        return {
            "success": False,
            "error": self.message,
            "code": "plan_limit",
            "limit": {
                "kind": self.kind,
                "label": KIND_LABEL.get(self.kind, self.kind),
                "plan": self.plan,
                "planName": CATALOG.get(self.plan, {}).get("name", self.plan),
                "limit": self.limit,
                "used": self.used,
                "upgradeTo": self.upgrade_to,
                "pack": pack if self.plan in ("pro", "team", "plus") else None,
                "upgradeUrl": public_url() + "/planos",
            },
        }


def public_url() -> str:
    return (os.environ.get("DOCWALLET_PUBLIC_URL") or "https://docwallet.netlify.app").rstrip("/")


def suggest_upgrade(plan: str, kind: str) -> Optional[str]:
    plan = normalize_plan(plan)
    if kind in ("workspace", "seats") or (kind == "whatsapp" and plan == "pro"):
        return {"free": "team", "pro": "team", "team": "plus", "plus": "business"}.get(plan)
    return {"free": "pro", "pro": "team", "team": "plus", "plus": "business"}.get(plan)


def default_message(kind: str, plan: str, limit: Optional[int]) -> str:
    name = CATALOG.get(plan, {}).get("name", plan)
    if kind == "workspace":
        return "Empresa, equipe e despesas fazem parte dos planos Empresa e Empresa Plus."
    if kind == "whatsapp_feature":
        return "O DocWallet no WhatsApp está nos planos Autônomo, Empresa e Empresa Plus."
    if kind == "seats":
        return f"Seu plano {name} tem {limit} usuários. Aumente o número de usuários para convidar mais pessoas."
    if kind == "documents":
        return f"O plano {name} guarda até {limit} documentos ativos. Compre +1.000 documentos ou mude de plano."
    label = KIND_LABEL.get(kind, kind)
    return f"Você usou as {limit} {label} do plano {name} neste mês. Compre um pacote extra ou mude de plano."


def limit_response(exc: PlanLimit):
    return jsonify(exc.payload()), 402


# ---------------------------------------------------------------- datas e SQL

def _now() -> dt.datetime:
    return dt.datetime.utcnow()


def _as_dt(value) -> Optional[dt.datetime]:
    if value is None or isinstance(value, dt.datetime):
        return value
    try:
        return dt.datetime.fromisoformat(str(value).rstrip("Z").replace(" ", "T"))
    except ValueError:
        return None


def _env_dt(name: str) -> Optional[dt.datetime]:
    raw = (os.environ.get(name) or "").strip()
    return _as_dt(raw) if raw else None


def period_key(when: Optional[dt.datetime] = None) -> str:
    return (when or _now()).strftime("%Y-%m")


def _row(sql: str, params: Dict[str, Any]):
    return _db.session.execute(text(sql), params).mappings().first()


def _rows(sql: str, params: Dict[str, Any]):
    return _db.session.execute(text(sql), params).mappings().all()


def enforcement_on() -> bool:
    return (os.environ.get("PLAN_ENFORCEMENT", "on").strip().lower()) not in {"off", "observe", "false", "0"}


# ---------------------------------------------------------------- plano de cada conta

def own_plan(user_id: str) -> Dict[str, Any]:
    """Plano da própria pessoa: pago, manual, parceiro, teste ou grátis."""
    user = _row("SELECT id, plan, created_at FROM users WHERE id = :u", {"u": user_id})
    if not user:
        return {"plan": "free", "source": "none", "seats": 1, "until": None}
    manual = normalize_plan(user["plan"])
    if manual in ("business", "partner"):
        return {"plan": manual, "source": "manual", "seats": None, "until": None}

    try:
        sub = _row(
            "SELECT plan, status, current_period_end, seats, icp_limit_override "
            "FROM dw_subscriptions WHERE user_id = :u",
            {"u": user_id},
        )
    except Exception:
        # Banco ainda sem a coluna do grandfather (migration não rodou):
        # cai para a consulta antiga em vez de quebrar o plano de todo mundo.
        _db.session.rollback()
        sub = _row(
            "SELECT plan, status, current_period_end, seats FROM dw_subscriptions WHERE user_id = :u",
            {"u": user_id},
        )
    now = _now()
    if sub and sub["status"] == "active":
        end = _as_dt(sub["current_period_end"])
        sub_plan = normalize_plan(sub["plan"])
        if end and end > now and sub_plan in CATALOG:
            seats = sub["seats"] or CATALOG[sub_plan]["seats"]
            override = sub["icp_limit_override"] if "icp_limit_override" in sub.keys() else None
            return {"plan": sub_plan, "source": "paid", "seats": seats, "until": end,
                    "icp_limit_override": override}

    try:
        partner = _row(
            "SELECT 1 FROM nexoffice_connections WHERE user_id = :u AND status = 'active' LIMIT 1",
            {"u": user_id},
        )
    except Exception:
        partner = None
    if partner:
        return {"plan": "partner", "source": "nexoffice", "seats": None, "until": None}

    if not sub and manual in ("pro", "team", "plus"):
        # Concedido à mão (sem cobrança registrada). Team manual já tinha
        # 40 ICP: grandfather também vale aqui.
        return {"plan": manual, "source": "manual", "seats": CATALOG[manual]["seats"], "until": None,
                "icp_limit_override": 40 if manual == "team" else None}

    created = _as_dt(user["created_at"])
    if created:
        trial_end = created + dt.timedelta(days=TRIAL_DAYS)
        if now < trial_end:
            return {"plan": "team", "source": "trial", "seats": CATALOG["team"]["seats"], "until": trial_end}
        launch = _env_dt("PLAN_LAUNCH_AT")
        grace = _env_dt("PLAN_LEGACY_GRACE_UNTIL")
        if launch and grace and created < launch and now < grace:
            return {"plan": "team", "source": "legacy_grace", "seats": CATALOG["team"]["seats"],
                    "until": grace, "icp_limit_override": 40}

    return {"plan": "free", "source": "free", "seats": 1, "until": None}


def account_for(user_id: str) -> Tuple[str, Dict[str, Any]]:
    """(conta que paga, plano dela). Membro de empresa usa o plano do dono."""
    own = own_plan(user_id)
    best_owner, best = user_id, own
    try:
        owners = _rows(
            """
            SELECT DISTINCT w.owner_user_id AS owner
              FROM dw_workspace_members m
              JOIN dw_workspaces w ON w.id = m.workspace_id
             WHERE m.user_id = :u AND m.status = 'active' AND w.owner_user_id <> :u
            """,
            {"u": user_id},
        )
    except Exception:
        owners = []
    for row in owners:
        info = own_plan(row["owner"])
        if CATALOG[info["plan"]]["features"]["workspace"] and RANK[info["plan"]] > RANK[best["plan"]]:
            best_owner, best = row["owner"], dict(info, source="team_member")
    return best_owner, best


def limits_for(info: Dict[str, Any]) -> Dict[str, Optional[int]]:
    plan = CATALOG[info["plan"]]
    limits = dict(plan["limits"])
    base_seats = plan.get("seats") or 0
    seats = info.get("seats") or base_seats
    extra = max(0, (seats or 0) - (base_seats or 0))
    for kind, per in (plan.get("per_extra_seat") or {}).items():
        if limits.get(kind) is not None:
            limits[kind] += per * extra
    override = info.get("icp_limit_override")
    if override and limits.get("icp") is not None:
        limits["icp"] = max(limits["icp"], int(override))
    limits["seats"] = seats
    return limits


def usage_for(account_id: str, kind: str, period: Optional[str] = None) -> int:
    row = _row(
        "SELECT used FROM dw_plan_usage WHERE account_id = :a AND period = :p AND kind = :k",
        {"a": account_id, "p": period or period_key(), "k": kind},
    )
    return int(row["used"]) if row else 0


def credits_for(account_id: str, kind: str) -> int:
    row = _row("SELECT balance FROM dw_plan_credits WHERE account_id = :a AND kind = :k", {"a": account_id, "k": kind})
    return int(row["balance"]) if row else 0


def _add_usage(account_id: str, kind: str, n: int, period: Optional[str] = None) -> None:
    _db.session.execute(
        text(
            """
            INSERT INTO dw_plan_usage (account_id, period, kind, used, updated_at)
            VALUES (:a, :p, :k, :n, :now)
            ON CONFLICT (account_id, period, kind)
            DO UPDATE SET used = dw_plan_usage.used + :n, updated_at = :now
            """
        ),
        {"a": account_id, "p": period or period_key(), "k": kind, "n": n, "now": _now()},
    )


def add_credits(account_id: str, kind: str, n: int) -> None:
    _db.session.execute(
        text(
            """
            INSERT INTO dw_plan_credits (account_id, kind, balance, updated_at)
            VALUES (:a, :k, :n, :now)
            ON CONFLICT (account_id, kind)
            DO UPDATE SET balance = dw_plan_credits.balance + :n, updated_at = :now
            """
        ),
        {"a": account_id, "k": kind, "n": n, "now": _now()},
    )


# ---------------------------------------------------------------- travas

def consume(user_id: str, kind: str, n: int = 1) -> Dict[str, Any]:
    """Gasta ``n`` da franquia do mês; usa créditos de pacote quando a franquia acaba.

    Não faz commit: entra na mesma transação da ação que está sendo cobrada.
    """
    account, info = account_for(user_id)
    limit = limits_for(info).get(kind)
    if limit is None:
        _add_usage(account, kind, n)
        return {"account": account, "plan": info["plan"]}
    used = usage_for(account, kind)
    over = max(0, used + n - limit)
    if over:
        balance = credits_for(account, kind)
        if balance < over:
            if enforcement_on():
                raise PlanLimit(kind, info["plan"], limit, used)
            _log_safe("plan.limit_observed", user_id, {"kind": kind, "plan": info["plan"], "used": used, "limit": limit})
        else:
            _db.session.execute(
                text("UPDATE dw_plan_credits SET balance = balance - :n, updated_at = :now WHERE account_id = :a AND kind = :k"),
                {"n": over, "a": account, "k": kind, "now": _now()},
            )
    _add_usage(account, kind, n)
    return {"account": account, "plan": info["plan"]}


def record(user_id: Optional[str], kind: str, n: int = 1, commit: bool = False) -> None:
    """Conta sem bloquear (ex.: mensagens que o próprio DocWallet envia).

    O commit normalmente vem junto com o da ação em andamento (as tabelas
    são criadas na instalação, então a escrita não falha por falta delas).
    """
    if not user_id:
        return
    try:
        account, _ = account_for(user_id)
        _add_usage(account, kind, n)
        if commit:
            _db.session.commit()
    except Exception:
        pass


def require_feature(user_id: str, feature: str) -> Dict[str, Any]:
    account, info = account_for(user_id)
    if not CATALOG[info["plan"]]["features"].get(feature):
        if enforcement_on():
            raise PlanLimit("whatsapp_feature" if feature == "whatsapp" else feature, info["plan"])
        _log_safe("plan.feature_observed", user_id, {"feature": feature, "plan": info["plan"]})
    return {"account": account, "plan": info["plan"]}


def whatsapp_allowed(user_id: str) -> Tuple[bool, Optional[PlanLimit]]:
    """Pode processar mais uma mensagem de WhatsApp desta pessoa?"""
    try:
        require_feature(user_id, "whatsapp")
        consume(user_id, "whatsapp", 1)
        _db.session.commit()
        return True, None
    except PlanLimit as exc:
        _db.session.rollback()
        return False, exc


def documents_used(account_id: str) -> int:
    """Documentos ativos da conta que paga (dono + membros da empresa)."""
    try:
        row = _row(
            """
            SELECT COUNT(*) AS n FROM documents
             WHERE user_id = :a
                OR user_id IN (
                    SELECT m.user_id FROM dw_workspace_members m
                      JOIN dw_workspaces w ON w.id = m.workspace_id
                     WHERE w.owner_user_id = :a AND m.status = 'active')
            """,
            {"a": account_id},
        )
    except Exception:
        _db.session.rollback()
        row = _row("SELECT COUNT(*) AS n FROM documents WHERE user_id = :a", {"a": account_id})
    return int(row["n"]) if row else 0


def check_documents(user_id: str, adding: int = 1) -> None:
    account, info = account_for(user_id)
    limit = limits_for(info).get("documents")
    if limit is None:
        return
    try:
        limit = limit + credits_for(account, "documents")
    except Exception:
        _db.session.rollback()
    used = documents_used(account)
    if used + adding > limit:
        if enforcement_on():
            raise PlanLimit("documents", info["plan"], limit, used)
        _log_safe("plan.limit_observed", user_id, {"kind": "documents", "used": used, "limit": limit})


def seats_used(owner_id: str) -> int:
    row = _row(
        """
        SELECT COUNT(DISTINCT m.user_id) AS n
          FROM dw_workspace_members m
          JOIN dw_workspaces w ON w.id = m.workspace_id
         WHERE w.owner_user_id = :o AND m.status = 'active'
        """,
        {"o": owner_id},
    )
    return int(row["n"]) if row else 0


def check_seat(owner_id: str, new_user_id: str) -> None:
    """Convidar ``new_user_id`` para uma empresa de ``owner_id`` cabe no plano?"""
    info = own_plan(owner_id)
    if not CATALOG[info["plan"]]["features"]["workspace"]:
        if enforcement_on():
            raise PlanLimit("workspace", info["plan"])
        return
    seats = limits_for(info).get("seats")
    if seats is None:
        return
    already = _row(
        """
        SELECT 1 FROM dw_workspace_members m
          JOIN dw_workspaces w ON w.id = m.workspace_id
         WHERE w.owner_user_id = :o AND m.user_id = :u AND m.status = 'active'
         LIMIT 1
        """,
        {"o": owner_id, "u": new_user_id},
    )
    if already:
        return
    used = seats_used(owner_id)
    if used + 1 > seats and enforcement_on():
        raise PlanLimit("seats", info["plan"], seats, used)


def notice_once_per_day(account_or_user: str, kind: str) -> bool:
    """True na primeira vez do dia (para não repetir aviso de limite no WhatsApp)."""
    day = _now().strftime("%Y-%m-%d")
    if usage_for(account_or_user, "notice_" + kind, day) > 0:
        return False
    _add_usage(account_or_user, "notice_" + kind, 1, day)
    _db.session.commit()
    return True


def send_whatsapp_text(phone: str, body: str) -> bool:
    api_key = (os.environ.get("GUPSHUP_API_KEY") or "").strip()
    digits = re.sub(r"\D+", "", str(os.environ.get("GUPSHUP_BUSINESS_DISPLAY_NUMBER") or ""))
    dest = re.sub(r"\D+", "", str(phone or ""))
    if len(dest) in (10, 11):
        dest = "55" + dest
    if not api_key or not digits or not dest:
        return False
    fields = {
        "channel": "whatsapp",
        "source": digits,
        "destination": dest,
        "src.name": (os.environ.get("GUPSHUP_APP_NAME") or "DocWallet").strip() or "DocWallet",
        "message": json.dumps({"type": "text", "text": body, "previewUrl": True}, ensure_ascii=False),
    }
    req = urllib.request.Request(
        "https://api.gupshup.io/wa/api/v1/msg",
        data=urllib.parse.urlencode(fields).encode("utf-8"),
        method="POST",
        headers={"apikey": api_key, "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            response.read()
        return True
    except Exception:
        return False


def whatsapp_limit_notice(user_id: str, phone: str, exc: PlanLimit) -> None:
    if not notice_once_per_day(user_id, "whatsapp"):
        return
    if exc.kind == "whatsapp_feature":
        body = (
            "O DocWallet no WhatsApp faz parte dos planos Autônomo, Empresa e Empresa Plus. "
            f"Seus documentos continuam salvos no app. Veja os planos: {public_url()}/planos"
        )
    else:
        body = (
            "Sua franquia de mensagens do DocWallet acabou neste mês. "
            f"Compre +500 mensagens ou mude de plano em {public_url()}/planos"
        )
    if send_whatsapp_text(phone, body):
        record(user_id, "whatsapp", 1, commit=True)


def record_whatsapp_out(phone: str, n: int = 1) -> None:
    """Conta mensagem enviada pelo DocWallet para um telefone vinculado."""
    digits = re.sub(r"\D+", "", str(phone or ""))
    if not digits:
        return
    candidates = sorted({"+" + digits, "+55" + digits} if len(digits) in (10, 11) else {"+" + digits})
    params = {f"p{i}": value for i, value in enumerate(candidates)}
    placeholders = ",".join(":" + key for key in params)
    try:
        row = _row(f"SELECT user_id FROM dw_user_profiles WHERE phone_e164 IN ({placeholders}) LIMIT 1", params)
    except Exception:
        return
    if row:
        record(row["user_id"], "whatsapp", n)


# ---------------------------------------------------------------- preços

def price_cents(product: str, seats: Optional[int] = None) -> int:
    if product in PACKS:
        return PACKS[product]["price"]
    plan, _, cycle = product.partition("_")
    plan = normalize_plan(plan)
    if plan not in ("pro", "team", "plus") or cycle not in ("monthly", "annual"):
        raise ValueError("Produto de pagamento inválido.")
    entry = CATALOG[plan]
    base = entry["monthly"] if cycle == "monthly" else entry["annual"]
    if entry.get("extra_seat_monthly"):
        seats = normalize_seats(seats, plan)
        extra = seats - entry["seats"]
        base += extra * (entry["extra_seat_monthly"] if cycle == "monthly" else entry["extra_seat_annual"])
    return base


def normalize_seats(seats, plan: str = "team") -> int:
    entry = CATALOG[normalize_plan(plan)]
    try:
        value = int(seats or entry["seats"])
    except (TypeError, ValueError):
        value = entry["seats"]
    return max(entry["seats"], min(value, entry["max_seats"]))


def public_catalog() -> Dict[str, Any]:
    plans = []
    for pid, p in CATALOG.items():
        if p.get("hidden"):
            continue
        plans.append({
            "id": pid,
            "name": p["name"],
            "tagline": p["tagline"],
            "audience": p["audience"],
            "amountCents": p["monthly"],
            "annualCents": p["annual"],
            "seats": p["seats"],
            "extraSeatCents": p.get("extra_seat_monthly"),
            "extraSeatAnnualCents": p.get("extra_seat_annual"),
            "limits": p["limits"],
            "features": p["highlights"],
        })
    packs = [{"id": k, **v} for k, v in PACKS.items()]
    return {"plans": plans, "packs": packs, "trialDays": TRIAL_DAYS}


def usage_summary(user_id: str) -> Dict[str, Any]:
    account, info = account_for(user_id)
    limits = limits_for(info)
    usage = {k: usage_for(account, k) for k in ("signatures", "icp", "whatsapp")}
    usage["documents"] = documents_used(account)
    try:
        usage["seats"] = seats_used(account)
    except Exception:
        usage["seats"] = 1
    until = info.get("until")
    return {
        "plan": info["plan"],
        "planName": CATALOG[info["plan"]]["name"],
        "source": info["source"],
        "isAccountOwner": account == user_id,
        "until": (until.isoformat() + "Z") if until else None,
        "period": period_key(),
        "limits": limits,
        "usage": usage,
        "credits": {k: credits_for(account, k) for k in ("signatures", "icp", "whatsapp", "documents")},
        "features": CATALOG[info["plan"]]["features"],
    }


def _log_safe(event: str, user_id: Optional[str], details: Dict[str, Any]) -> None:
    if _log:
        try:
            _log(event, user_id, "plan", user_id, details)
        except Exception:
            pass


# ---------------------------------------------------------------- instalação

def _migrate_icp_grandfather(db) -> None:
    """Snapshot único: quem já assinava Empresa (team) mantém 40 ICP/mês.

    Aditivo e idempotente: coluna nova anulável + marcador de migration.
    Assinante novo nasce com override NULL e cai no catálogo (25). Se algo
    falhar (ex.: dw_subscriptions ainda não existe), o boot segue e a
    próxima subida tenta de novo — own_plan tolera a coluna ausente.
    """
    try:
        db.session.execute(text(
            "CREATE TABLE IF NOT EXISTS dw_plan_catalog_migrations ("
            "migration_id VARCHAR(80) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
        ))
        db.session.commit()
        dialect = db.engine.dialect.name
        if dialect == "postgresql":
            db.session.execute(text(
                "ALTER TABLE dw_subscriptions ADD COLUMN IF NOT EXISTS icp_limit_override INTEGER"))
        elif dialect == "sqlite":
            cols = {r[1] for r in db.session.execute(text("PRAGMA table_info(dw_subscriptions)")).fetchall()}
            if cols and "icp_limit_override" not in cols:
                db.session.execute(text(
                    "ALTER TABLE dw_subscriptions ADD COLUMN icp_limit_override INTEGER"))
        db.session.commit()
        claimed = db.session.execute(text(
            "INSERT INTO dw_plan_catalog_migrations (migration_id, applied_at) "
            "VALUES ('team_icp_grandfather_40_v1', :now) ON CONFLICT DO NOTHING"
        ), {"now": _now()})
        if claimed.rowcount == 1:
            db.session.execute(text(
                "UPDATE dw_subscriptions SET icp_limit_override = 40 "
                "WHERE plan IN ('team', 'empresa', 'equipe') AND status = 'active' "
                "AND icp_limit_override IS NULL"
            ))
        db.session.commit()
    except Exception:
        db.session.rollback()


def install_plans(app, db, auth_required, fail, log):
    global _db, _log
    _db, _log = db, log
    from flask import request

    with app.app_context():
        db.session.execute(text(
            """
            CREATE TABLE IF NOT EXISTS dw_plan_usage (
                account_id VARCHAR(36) NOT NULL,
                period VARCHAR(10) NOT NULL,
                kind VARCHAR(40) NOT NULL,
                used INTEGER NOT NULL DEFAULT 0,
                updated_at TIMESTAMP NOT NULL,
                PRIMARY KEY (account_id, period, kind)
            )
            """
        ))
        db.session.execute(text(
            """
            CREATE TABLE IF NOT EXISTS dw_plan_credits (
                account_id VARCHAR(36) NOT NULL,
                kind VARCHAR(40) NOT NULL,
                balance INTEGER NOT NULL DEFAULT 0,
                updated_at TIMESTAMP NOT NULL,
                PRIMARY KEY (account_id, kind)
            )
            """
        ))
        db.session.execute(text(
            """
            CREATE TABLE IF NOT EXISTS dw_plan_credit_grants (
                payment_id VARCHAR(36) PRIMARY KEY,
                account_id VARCHAR(36) NOT NULL,
                kind VARCHAR(40) NOT NULL,
                amount INTEGER NOT NULL,
                created_at TIMESTAMP NOT NULL
            )
            """
        ))
        db.session.commit()
        _migrate_icp_grandfather(db)

    app.register_error_handler(PlanLimit, limit_response)
    app.extensions["docwallet_plans"] = __import__(__name__)

    @app.get("/api/plan/usage")
    @auth_required
    def plan_usage():
        return jsonify({"success": True, "usage": usage_summary(request.user.id)})

    print("DocWallet plans installed.")
