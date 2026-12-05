"""Download, tipo de arquivo, login e conta de revisão: regras de segurança."""
import io
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB_PATH = tempfile.mktemp(prefix="docwallet-filesafety-", suffix=".db")
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH
os.environ["UPLOAD_DIR"] = tempfile.mkdtemp(prefix="docwallet-filesafety-uploads-")
os.environ["JWT_SECRET"] = "filesafety-ci-secret-0123456789abcdef"
os.environ["LOGIN_MAX_FAILS_PER_EMAIL"] = "3"
os.environ["DOWNLOAD_ALLOW_LEGACY_SESSION_QUERY"] = "true"
os.environ.pop("DOCWALLET_REVIEW_SETUP_SECRET", None)

from app import app  # noqa: E402
from dw_filesafety import make_download_token, read_download_token, safe_mimetype  # noqa: E402

client = app.test_client()


def register(email):
    res = client.post("/api/auth/register", json={"name": "Teste", "email": email, "password": "senha-forte-123"})
    assert res.status_code == 201, res.get_json()
    data = res.get_json()
    return data["token"], data["user"]["id"]


def auth(token):
    return {"Authorization": "Bearer " + token}


# 1) O tipo vem da extensão, não do cliente.
assert safe_mimetype("a.pdf") == "application/pdf"
assert safe_mimetype("a.TXT") == "text/plain"
assert safe_mimetype("a.html") == "application/octet-stream"
assert safe_mimetype(None) == "application/octet-stream"

token_a, user_a = register("a-filesafety@example.com")
token_b, _ = register("b-filesafety@example.com")

payload = b"<html><script>alert(1)</script></html>"
res = client.post(
    "/api/documents/upload",
    headers=auth(token_a),
    data={"file": (io.BytesIO(payload), "nota.txt", "text/html")},
    content_type="multipart/form-data",
)
assert res.status_code == 201, res.get_json()
doc = res.get_json()["document"]
assert doc["file_type"] == "text/plain", doc["file_type"]
assert "?dt=" in doc["file_url"]

# Nome que o secure_filename apaga inteiro não derruba o upload.
res = client.post(
    "/api/documents/upload",
    headers=auth(token_a),
    data={"file": (io.BytesIO(b"x"), "документ.txt", "text/plain")},
    content_type="multipart/form-data",
)
assert res.status_code == 201, res.get_json()
assert res.get_json()["document"]["original_filename"].endswith(".txt")

# 2) Download: header, token do próprio arquivo e (por enquanto) ?s= legado.
download = f"/api/documents/{doc['id']}/download"
res = client.get(download, headers=auth(token_a))
assert res.status_code == 200
assert res.headers["Content-Type"].startswith("text/plain")
assert res.headers.get("X-Content-Type-Options") == "nosniff"

res = client.get(doc["file_url"])
assert res.status_code == 200, res.get_json()

res = client.get(download + "?s=" + token_a)
assert res.status_code == 200

res = client.get(download)
assert res.status_code == 401

# Token de download de um arquivo não abre outro arquivo...
other = make_download_token(user_a, "doc:outro-id")
assert read_download_token(other, f"doc:{doc['id']}") is None
res = client.get(download + "?dt=" + other)
assert res.status_code == 401

# ...e não vale como sessão.
dt_token = doc["file_url"].split("?dt=", 1)[1]
res = client.get("/api/documents", headers=auth(dt_token))
assert res.status_code == 401

# A sessão em ?s= só vale nas rotas de download.
res = client.get("/api/documents?s=" + token_a)
assert res.status_code == 401

# Outro usuário não baixa documento alheio, nem com a própria sessão.
res = client.get(download, headers=auth(token_b))
assert res.status_code == 404

# 3) Link compartilhado nunca entrega HTML.
res = client.post("/api/shared", headers=auth(token_a), json={"document_id": doc["id"], "expires_hours": 1})
assert res.status_code in (200, 201), res.get_json()
code = res.get_json()["share"]["code"]
res = client.get(f"/api/shared/{code}/open")
assert res.status_code == 200
assert res.headers["Content-Type"].startswith("text/plain"), res.headers["Content-Type"]
assert res.headers.get("X-Content-Type-Options") == "nosniff"

# 4) Login com limite de tentativas.
for _ in range(3):
    res = client.post("/api/auth/login", json={"email": "a-filesafety@example.com", "password": "errada"})
    assert res.status_code == 401
res = client.post("/api/auth/login", json={"email": "a-filesafety@example.com", "password": "senha-forte-123"})
assert res.status_code == 429, res.status_code

# 5) Conta de revisão fechada sem segredo, e sem GET.
res = client.post("/api/review/ensure-google-user")
assert res.status_code == 403
res = client.get("/api/review/ensure-google-user")
assert res.status_code == 405

print("DocWallet file safety: OK")
