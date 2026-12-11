"""Planos, franquias e travas."""
import datetime as dt
import os
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB_PATH = tempfile.mktemp(prefix="docwallet-plans-", suffix=".db")
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH
os.environ["UPLOAD_DIR"] = tempfile.mkdtemp(prefix="docwallet-plans-uploads-")
os.environ["JWT_SECRET"] = "plans-ci-secret-0123456789abcdef0123"
os.environ["PLAN_ENFORCEMENT"] = "on"
os.environ.pop("PLAN_LAUNCH_AT", None)
os.environ.pop("PLAN_LEGACY_GRACE_UNTIL", None)

from app import app, db  # noqa: E402
import dw_plans  # noqa: E402

client = app.test_client()


def register(email):
    res = client.post("/api/auth/register", json={"name": "Teste " + email[:4], "email": email, "password": "senha-forte-123"})
    assert res.status_code == 201, res.get_json()
    data = res.get_json()
    return {"Authorization": "Bearer " + data["token"]}, data["user"]["id"]


def age(user_id, days=40):
    with app.app_context():
        db.session.execute(db.text("UPDATE users SET created_at = :d WHERE id = :u"),
                           {"d": dt.datetime.utcnow() - dt.timedelta(days=days), "u": user_id})
        db.session.commit()


def pay(user_id, plan, seats=None, days=30):
    now = dt.datetime.utcnow()
    with app.app_context():
        db.session.execute(db.text("DELETE FROM dw_subscriptions WHERE user_id = :u"), {"u": user_id})
        db.session.execute(db.text("""
            INSERT INTO dw_subscriptions (user_id, plan, status, provider, provider_ref,
                current_period_start, current_period_end, seats, created_at, updated_at)
            VALUES (:u, :p, 'active', 'test', :ref, :s, :e, :seats, :s, :s)
        """), {"u": user_id, "p": plan, "ref": str(uuid.uuid4()), "s": now, "e": now + dt.timedelta(days=days), "seats": seats})
        db.session.commit()


def usage(headers):
    res = client.get("/api/plan/usage", headers=headers)
    assert res.status_code == 200, res.get_json()
    return res.get_json()["usage"]


def sign(headers):
    return client.post("/api/signatures/request", headers=headers, json={
        "title": "Contrato teste",
        "contract_content": "Conteúdo do contrato de teste.",
        "parties": [{"name": "Fulano", "email": "fulano@example.com"}],
    })


# Preços
assert dw_plans.price_cents("pro_monthly") == 4990
assert dw_plans.price_cents("pro_annual") == 49900
assert dw_plans.price_cents("team_monthly", 5) == 9990
assert dw_plans.price_cents("team_monthly", 8) == 9990 + 3 * 1490
assert dw_plans.price_cents("team_annual", 6) == 99900 + 14900
assert dw_plans.price_cents("team_monthly", 1) == 9990  # mínimo 5 usuários
catalog = client.get("/api/plans").get_json()
ids = [p["id"] for p in catalog["plans"]]
assert ids == ["free", "pro", "team", "plus", "business"], ids
assert catalog["packs"]

# 1) Conta nova: 14 dias de Equipe para testar.
new_h, new_id = register("novo-plans@example.com")
u = usage(new_h)
assert u["plan"] == "team" and u["source"] == "trial", u
assert client.post("/api/workspaces", headers=new_h, json={"name": "Empresa teste"}).status_code == 201

# 2) Conta antiga sem pagar: Grátis.
free_h, free_id = register("gratis-plans@example.com")
age(free_id)
u = usage(free_h)
assert u["plan"] == "free", u
for _ in range(3):
    assert sign(free_h).status_code == 201
res = sign(free_h)
assert res.status_code == 402, res.status_code
body = res.get_json()
assert body["code"] == "plan_limit" and body["limit"]["kind"] == "signatures" and body["limit"]["upgradeTo"] == "pro", body

res = client.post("/api/workspaces", headers=free_h, json={"name": "Sem plano"})
assert res.status_code == 402 and res.get_json()["limit"]["kind"] == "workspace"

res = client.post("/api/inbox/whatsapp/link-code", headers=free_h)
assert res.status_code == 402 and res.get_json()["limit"]["kind"] == "whatsapp_feature"

# Pacote extra libera a 4ª assinatura.
with app.app_context():
    dw_plans.add_credits(free_id, "signatures", 1)
    db.session.commit()
assert sign(free_h).status_code == 201
assert sign(free_h).status_code == 402

# Limite de documentos no Grátis.
with app.app_context():
    for i in range(50):
        db.session.execute(db.text("""
            INSERT INTO documents (id, user_id, name, original_filename, stored_filename, file_path,
                file_type, file_size, file_hash, doc_type, category, is_notarized, created_at, updated_at)
            VALUES (:id, :u, 'doc', 'doc.txt', 'doc.txt', '/tmp/x', 'text/plain', 1, :h, 'other', 'other', 0, :now, :now)
        """), {"id": str(uuid.uuid4()), "u": free_id, "h": "a" * 64, "now": dt.datetime.utcnow()})
    db.session.commit()
import io  # noqa: E402
res = client.post("/api/documents/upload", headers=free_h,
                  data={"file": (io.BytesIO(b"oi"), "nota.txt", "text/plain")}, content_type="multipart/form-data")
assert res.status_code == 402 and res.get_json()["limit"]["kind"] == "documents", res.get_json()

# 3) Pro pago: 30 assinaturas, WhatsApp liberado, sem empresa.
pro_h, pro_id = register("pro-plans@example.com")
age(pro_id)
pay(pro_id, "pro")
u = usage(pro_h)
assert u["plan"] == "pro" and u["source"] == "paid" and u["limits"]["signatures"] == 30, u
assert client.post("/api/inbox/whatsapp/link-code", headers=pro_h).status_code != 402
assert client.post("/api/workspaces", headers=pro_h, json={"name": "Pro"}).status_code == 402

# Plano vencido volta para Grátis.
pay(pro_id, "pro", days=-1)
assert usage(pro_h)["plan"] == "free"

# 4) Equipe com 5 usuários: dono + 4 convidados; o 6º precisa de assento.
owner_h, owner_id = register("dono-plans@example.com")
age(owner_id)
pay(owner_id, "team", seats=5)
ws = client.post("/api/workspaces", headers=owner_h, json={"name": "Equipe teste"}).get_json()["workspace"]["id"]
members = []
for i in range(5):
    h, uid = register(f"membro{i}-plans@example.com")
    age(uid)
    members.append((h, uid))
for i in range(4):
    res = client.post(f"/api/workspaces/{ws}/members", headers=owner_h, json={"email": f"membro{i}-plans@example.com"})
    assert res.status_code == 200, res.get_json()
res = client.post(f"/api/workspaces/{ws}/members", headers=owner_h, json={"email": "membro4-plans@example.com"})
assert res.status_code == 402 and res.get_json()["limit"]["kind"] == "seats", res.get_json()
# Reconvidar quem já está não gasta assento.
assert client.post(f"/api/workspaces/{ws}/members", headers=owner_h, json={"email": "membro0-plans@example.com", "role": "manager"}).status_code == 200

# Membro usa o plano do dono e o consumo cai na conta do dono.
member_h, member_id = members[0]
u = usage(member_h)
assert u["plan"] == "team" and u["source"] == "team_member" and u["isAccountOwner"] is False, u
assert sign(member_h).status_code == 201
assert usage(owner_h)["usage"]["signatures"] == 1

# Mais usuários: 8 assentos liberam o convite e aumentam a franquia.
pay(owner_id, "team", seats=8)
res = client.post(f"/api/workspaces/{ws}/members", headers=owner_h, json={"email": "membro4-plans@example.com"})
assert res.status_code == 200, res.get_json()
assert usage(owner_h)["limits"]["signatures"] == 100 + 3 * 10

# 5) Checkout calcula o preço com assentos.
res = client.post("/api/payments/intent", headers=owner_h, json={"product_type": "team_monthly", "seats": 8, "method": "pix"})
assert res.status_code == 201, res.get_json()
assert res.get_json()["payment"]["amount_cents"] == 9990 + 3 * 1490
res = client.post("/api/payments/intent", headers=owner_h, json={"product_type": "pack_icp_10", "method": "pix"})
assert res.get_json()["payment"]["amount_cents"] == 990

print("DocWallet plans: OK")
