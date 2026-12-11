"""
DocWallet Backend Standalone
API para carteira de documentos, contratos e validação blockchain.
Preparado para Render + PostgreSQL.
"""

import datetime as dt
import hashlib
import hmac
import os
import re
import uuid
import json
import urllib.error
import urllib.parse
import urllib.request
from functools import wraps
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import bcrypt
import jwt
from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_file
from flask_cors import CORS
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from werkzeug.utils import secure_filename

from dw_filesafety import (
    legacy_session_query_allowed,
    make_download_token,
    read_download_token,
    safe_mimetype,
)

try:
    from web3 import Web3
except Exception:  # pragma: no cover
    Web3 = None

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
_REQUESTED_UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", BASE_DIR / "uploads")).resolve()
try:
    _REQUESTED_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR = _REQUESTED_UPLOAD_DIR
except OSError as exc:
    UPLOAD_DIR = (BASE_DIR / "uploads").resolve()
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    print(f"DocWallet storage fallback active: requested={_REQUESTED_UPLOAD_DIR} fallback={UPLOAD_DIR} error={type(exc).__name__}")

MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "25"))
ALLOWED_EXTENSIONS = {"pdf", "png", "jpg", "jpeg", "txt"}
ALLOWED_MIMES = {
    "application/pdf",
    "image/png",
    "image/jpeg",
    "text/plain",
    "application/octet-stream",
}

_INSECURE_JWT_SECRETS = {"", "dev-docwallet-change-me", "troque-por-uma-chave-grande-e-segura"}
JWT_SECRET = (os.environ.get("JWT_SECRET") or "").strip()
if JWT_SECRET in _INSECURE_JWT_SECRETS:
    if os.environ.get("DOCWALLET_ALLOW_DEV_JWT_SECRET", "").lower() == "true":
        JWT_SECRET = "dev-docwallet-change-me"
        print("ATENÇÃO: JWT_SECRET de desenvolvimento em uso. Nunca use isso em produção.")
    else:
        raise RuntimeError(
            "JWT_SECRET ausente ou inseguro. Defina uma chave longa e aleatória no ambiente "
            "(ou DOCWALLET_ALLOW_DEV_JWT_SECRET=true só para desenvolvimento local)."
        )
JWT_EXPIRES_HOURS = int(os.environ.get("JWT_EXPIRES_HOURS", "168"))

NEXA_API_URL = os.environ.get("NEXA_API_URL", "https://nexa-backend-p2u0.onrender.com/api/v1").rstrip("/")
NEXA_SSO_ENABLED = os.environ.get("NEXA_SSO_ENABLED", "false").lower() == "true"
NEXA_SSO_TIMEOUT_SECONDS = int(os.environ.get("NEXA_SSO_TIMEOUT_SECONDS", "10"))

NEXA_ECOSYSTEM_ATTENTION_ENABLED = os.environ.get("NEXA_ECOSYSTEM_ATTENTION_ENABLED", "false").lower() == "true"

DOCWALLET_TREASURY_ADDRESS = os.environ.get("DOCWALLET_TREASURY_ADDRESS", "").strip()
DOCWALLET_CHAIN_ID = int(os.environ.get("DOCWALLET_CHAIN_ID", "137"))
DOCWALLET_NETWORK_NAME = os.environ.get("DOCWALLET_NETWORK_NAME", "Polygon")
DOCWALLET_RPC_URL = os.environ.get("DOCWALLET_RPC_URL", "https://polygon-rpc.com")
DOCWALLET_EXPLORER_URL = os.environ.get("DOCWALLET_EXPLORER_URL", "https://polygonscan.com/tx")
DOCWALLET_NOTARIZATION_PRICE_NATIVE = os.environ.get("DOCWALLET_NOTARIZATION_PRICE_NATIVE", "0.01")
DOCWALLET_NATIVE_SYMBOL = os.environ.get("DOCWALLET_NATIVE_SYMBOL", "POL")
DOCWALLET_REQUIRE_ONCHAIN_VERIFY = os.environ.get("DOCWALLET_REQUIRE_ONCHAIN_VERIFY", "true").lower() == "true"
DOCWALLET_ALLOW_UNVERIFIED_TX = os.environ.get("DOCWALLET_ALLOW_UNVERIFIED_TX", "false").lower() == "true"

# BEGIN_DW_COMPACT_DB_SWITCH
_USE_COMPACT_DATABASE = os.environ.get("USE_COMPACT_DATABASE", "false").lower() == "true"
DATABASE_URL = (
    os.environ.get("TARGET_DATABASE_URL")
    if _USE_COMPACT_DATABASE and os.environ.get("TARGET_DATABASE_URL")
    else os.environ.get("DATABASE_URL")
)
# END_DW_COMPACT_DB_SWITCH
if DATABASE_URL and DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

app = Flask(__name__)
app.config["SQLALCHEMY_DATABASE_URI"] = DATABASE_URL or f"sqlite:///{BASE_DIR / 'docwallet.db'}"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
    "pool_pre_ping": True,
    "pool_recycle": int(os.environ.get("DB_POOL_RECYCLE_SECONDS", "300")),
}
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024

CORS_ORIGINS = os.environ.get("CORS_ORIGINS", "*")
if CORS_ORIGINS == "*":
    origins = "*"
else:
    origins = [item.strip() for item in CORS_ORIGINS.split(",") if item.strip()]
    # Capacitor/Android app origins. Without these, the APK WebView can fail with
    # "Failed to fetch" even when the backend is online.
    for app_origin in [
        "https://localhost",
        "http://localhost",
        "capacitor://localhost",
        "ionic://localhost",
        "https://docwallet.netlify.app",
    ]:
        if app_origin not in origins:
            origins.append(app_origin)
CORS(app, resources={r"/api/*": {"origins": origins}}, supports_credentials=False)


@app.after_request
def _dw_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    return response

db = SQLAlchemy(app)


class User(db.Model):
    __tablename__ = "users"

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    name = db.Column(db.String(160), nullable=False)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    plan = db.Column(db.String(40), nullable=False, default="free")
    nexa_user_id = db.Column(db.String(80), nullable=True, unique=True, index=True)
    nexa_id = db.Column(db.String(120), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=dt.datetime.utcnow, nullable=False)


class Document(db.Model):
    __tablename__ = "documents"

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = db.Column(db.String(36), db.ForeignKey("users.id"), nullable=False, index=True)
    name = db.Column(db.String(255), nullable=False)
    original_filename = db.Column(db.String(255), nullable=False)
    stored_filename = db.Column(db.String(255), nullable=False)
    file_path = db.Column(db.Text, nullable=False)
    file_type = db.Column(db.String(120), nullable=True)
    file_size = db.Column(db.Integer, nullable=False, default=0)
    file_hash = db.Column(db.String(64), nullable=False, index=True)
    doc_type = db.Column(db.String(80), nullable=False, default="other")
    category = db.Column(db.String(80), nullable=False, default="other")
    is_notarized = db.Column(db.Boolean, default=False, nullable=False)
    certificate_id = db.Column(db.String(80), nullable=True)
    notarized_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=dt.datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=dt.datetime.utcnow, onupdate=dt.datetime.utcnow, nullable=False)


class Certificate(db.Model):
    __tablename__ = "certificates"

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = db.Column(db.String(36), db.ForeignKey("users.id"), nullable=False, index=True)
    document_id = db.Column(db.String(36), db.ForeignKey("documents.id"), nullable=True, index=True)
    document_name = db.Column(db.String(255), nullable=False)
    file_hash = db.Column(db.String(64), nullable=False, index=True)
    certificate_id = db.Column(db.String(80), unique=True, nullable=False, index=True)
    wallet_address = db.Column(db.String(80), nullable=False)
    tx_hash = db.Column(db.String(120), unique=True, nullable=False, index=True)
    chain_id = db.Column(db.Integer, nullable=False)
    network_name = db.Column(db.String(80), nullable=False)
    block_number = db.Column(db.Integer, nullable=True)
    explorer_url = db.Column(db.Text, nullable=True)
    price_paid = db.Column(db.String(80), nullable=True)
    currency = db.Column(db.String(20), nullable=True)
    status = db.Column(db.String(40), nullable=False, default="confirmed")
    verification_payload = db.Column(db.JSON, nullable=True)
    created_at = db.Column(db.DateTime, default=dt.datetime.utcnow, nullable=False)


class Contract(db.Model):
    __tablename__ = "contracts"

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = db.Column(db.String(36), db.ForeignKey("users.id"), nullable=False, index=True)
    contract_type = db.Column(db.String(80), nullable=False)
    title = db.Column(db.String(255), nullable=False)
    party_a = db.Column(db.String(255), nullable=False)
    party_b = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text, nullable=False)
    content = db.Column(db.Text, nullable=False)
    content_hash = db.Column(db.String(64), nullable=False, index=True)
    certificate_id = db.Column(db.String(80), nullable=True)
    status = db.Column(db.String(40), nullable=False, default="draft")
    created_at = db.Column(db.DateTime, default=dt.datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=dt.datetime.utcnow, onupdate=dt.datetime.utcnow, nullable=False)


class AuditLog(db.Model):
    __tablename__ = "audit_logs"

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = db.Column(db.String(36), nullable=True, index=True)
    action = db.Column(db.String(120), nullable=False)
    resource_type = db.Column(db.String(80), nullable=True)
    resource_id = db.Column(db.String(80), nullable=True)
    details = db.Column(db.JSON, nullable=True)
    created_at = db.Column(db.DateTime, default=dt.datetime.utcnow, nullable=False)


with app.app_context():
    db.create_all()
    for migration_sql in [
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS nexa_user_id VARCHAR(80)",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS nexa_id VARCHAR(120)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_nexa_user_id ON users(nexa_user_id) WHERE nexa_user_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_users_nexa_id ON users(nexa_id)",
        "CREATE INDEX IF NOT EXISTS idx_documents_user_hash ON documents(user_id, file_hash)",
        "CREATE INDEX IF NOT EXISTS idx_certificates_hash_status ON certificates(file_hash, status)",
    ]:
        try:
            db.session.execute(text(migration_sql))
            db.session.commit()
        except Exception:
            db.session.rollback()


def now_iso() -> str:
    return dt.datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))


def create_token(user: User) -> str:
    payload = {
        "sub": user.id,
        "email": user.email,
        "iat": dt.datetime.utcnow(),
        "exp": dt.datetime.utcnow() + dt.timedelta(hours=JWT_EXPIRES_HOURS),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


def decode_token(token: str) -> Dict[str, Any]:
    return jwt.decode(token, JWT_SECRET, algorithms=["HS256"])


class TransientDatabaseError(Exception):
    pass


def _reset_db_session():
    try:
        db.session.remove()
    except Exception:
        pass


def current_user_from_request() -> Optional[User]:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth.replace("Bearer ", "", 1).strip()
    return user_from_session_token(token)


def user_from_session_token(token: str) -> Optional[User]:
    if not token:
        return None
    try:
        payload = decode_token(token)
    except Exception:
        return None
    if payload.get("purpose"):
        # Tokens de uso restrito (ex.: download de um arquivo) não valem como sessão.
        return None

    user_id = payload.get("sub")
    try:
        return db.session.get(User, user_id)
    except OperationalError:
        _reset_db_session()
        try:
            return db.session.get(User, user_id)
        except OperationalError as exc:
            _reset_db_session()
            raise TransientDatabaseError() from exc


def require_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            user = current_user_from_request()
        except TransientDatabaseError:
            return error_response("Banco temporariamente indisponível. Tente novamente em instantes.", 503)
        if not user:
            return error_response("Token inválido ou ausente.", 401)
        request.user = user
        return fn(*args, **kwargs)
    return wrapper


def error_response(message: str, status: int = 400, extra: Optional[Dict[str, Any]] = None):
    payload = {"success": False, "error": message}
    if extra:
        payload.update(extra)
    return jsonify(payload), status


def user_to_dict(user: User) -> Dict[str, Any]:
    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "plan": user.plan,
        "created_at": user.created_at.isoformat() + "Z",
    }


def document_to_dict(document: Document) -> Dict[str, Any]:
    return {
        "id": document.id,
        "user_id": document.user_id,
        "name": document.name,
        "original_filename": document.original_filename,
        "file_type": document.file_type,
        "file_size": document.file_size,
        "file_hash": document.file_hash,
        "type": document.doc_type,
        "category": document.category,
        "is_notarized": document.is_notarized,
        "certificate_id": document.certificate_id,
        "created_at": document.created_at.isoformat() + "Z",
        "download_url": f"/api/documents/{document.id}/download",
        # URL que funciona sem a sessão: o token vale só para este arquivo e expira.
        "file_url": f"/api/documents/{document.id}/download?dt="
        + make_download_token(document.user_id, f"doc:{document.id}"),
    }


def certificate_to_dict(cert: Certificate) -> Dict[str, Any]:
    return {
        "id": cert.id,
        "user_id": cert.user_id,
        "document_id": cert.document_id,
        "document_name": cert.document_name,
        "file_hash": cert.file_hash,
        "certificate_id": cert.certificate_id,
        "wallet_address": cert.wallet_address,
        "tx_hash": cert.tx_hash,
        "chain_id": cert.chain_id,
        "network_name": cert.network_name,
        "block_number": cert.block_number,
        "explorer_url": cert.explorer_url,
        "price_paid": cert.price_paid,
        "currency": cert.currency,
        "status": cert.status,
        "created_at": cert.created_at.isoformat() + "Z",
    }


def contract_to_dict(contract: Contract) -> Dict[str, Any]:
    return {
        "id": contract.id,
        "title": contract.title,
        "contract_type": contract.contract_type,
        "party_a": contract.party_a,
        "party_b": contract.party_b,
        "description": contract.description,
        "content": contract.content,
        "content_hash": contract.content_hash,
        "certificate_id": contract.certificate_id,
        "status": contract.status,
        "created_at": contract.created_at.isoformat() + "Z",
    }


def normalize_hash(value: str) -> str:
    clean = re.sub(r"^0x", "", (value or "").strip().lower())
    if not re.fullmatch(r"[0-9a-f]{64}", clean):
        raise ValueError("Hash SHA-256 inválido.")
    return clean


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def extension_allowed(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def create_certificate_id(prefix: str = "DW-CERT") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:4].upper()}-{uuid.uuid4().hex[:4].upper()}-{uuid.uuid4().hex[:8].upper()}"


def audit(action: str, user_id: Optional[str] = None, resource_type: Optional[str] = None, resource_id: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None):
    try:
        log = AuditLog(
            user_id=user_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            details=metadata or {},
        )
        db.session.add(log)
        db.session.commit()
    except Exception:
        db.session.rollback()


def treasury_address_normalized() -> Optional[str]:
    if not DOCWALLET_TREASURY_ADDRESS:
        return None
    try:
        if Web3:
            return Web3.to_checksum_address(DOCWALLET_TREASURY_ADDRESS)
    except Exception:
        return DOCWALLET_TREASURY_ADDRESS.lower()
    return DOCWALLET_TREASURY_ADDRESS.lower()


def verify_onchain_transaction(tx_hash: str, expected_hash: str) -> Tuple[bool, Dict[str, Any]]:
    if not DOCWALLET_RPC_URL:
        return False, {"reason": "DOCWALLET_RPC_URL não configurada."}
    if not DOCWALLET_TREASURY_ADDRESS:
        return False, {"reason": "DOCWALLET_TREASURY_ADDRESS não configurada."}
    if Web3 is None:
        return False, {"reason": "web3 não está disponível no backend."}

    w3 = Web3(Web3.HTTPProvider(DOCWALLET_RPC_URL, request_kwargs={"timeout": 20}))
    if not w3.is_connected():
        return False, {"reason": "Não foi possível conectar ao RPC da blockchain."}

    try:
        tx = w3.eth.get_transaction(tx_hash)
        receipt = w3.eth.get_transaction_receipt(tx_hash)
    except Exception as exc:
        return False, {"reason": f"Transação não encontrada ou RPC indisponível: {str(exc)}"}

    tx_to = tx.get("to")
    expected_to = treasury_address_normalized()
    if tx_to and expected_to and tx_to.lower() != expected_to.lower():
        return False, {"reason": "Transação não foi enviada para a carteira recebedora configurada."}

    data_hex = tx.get("input", "") or ""
    if isinstance(data_hex, bytes):
        data_hex = data_hex.hex()
    data_hex = str(data_hex).lower().replace("0x", "")
    if expected_hash not in data_hex:
        return False, {"reason": "Hash do documento não está presente no calldata da transação."}

    required_wei = w3.to_wei(float(DOCWALLET_NOTARIZATION_PRICE_NATIVE), "ether")
    if int(tx.get("value", 0)) < required_wei:
        return False, {"reason": "Valor pago é menor que o preço configurado."}

    if receipt and receipt.get("status") != 1:
        return False, {"reason": "Transação existe, mas falhou na blockchain."}

    return True, {
        "tx_hash": tx_hash,
        "from": tx.get("from"),
        "to": tx_to,
        "value_wei": str(tx.get("value", 0)),
        "block_number": receipt.get("blockNumber") if receipt else None,
        "gas_used": receipt.get("gasUsed") if receipt else None,
        "calldata_contains_hash": True,
    }


CONTRACT_TEMPLATES = [
    {"id": "prestacao_servicos", "name": "Prestação de Serviços", "category": "Comercial"},
    {"id": "compra_venda", "name": "Compra e Venda", "category": "Bens"},
    {"id": "locacao_comercial", "name": "Locação Comercial", "category": "Imóveis"},
    {"id": "emprestimo_p2p", "name": "Empréstimo P2P", "category": "Financeiro"},
    {"id": "confissao_divida", "name": "Confissão de Dívida", "category": "Financeiro"},
    {"id": "nda", "name": "NDA / Confidencialidade", "category": "Empresarial"},
    {"id": "parceria_empresarial", "name": "Parceria Empresarial", "category": "Comercial"},
    {"id": "cessao_direitos", "name": "Cessão de Direitos", "category": "Financeiro"},
]


def generate_contract_content(contract_type: str, party_a: str, party_b: str, description: str) -> Tuple[str, str]:
    today = dt.date.today().strftime("%d/%m/%Y")
    title_map = {item["id"]: item["name"] for item in CONTRACT_TEMPLATES}
    title = title_map.get(contract_type, "Contrato Personalizado")

    clauses: Dict[str, str] = {
        "prestacao_servicos": f"""CLÁUSULA 1ª — DO OBJETO\nO presente contrato tem por objeto a prestação dos seguintes serviços: {description}\n\nCLÁUSULA 2ª — DAS OBRIGAÇÕES\nO contratado obriga-se a executar os serviços com diligência, qualidade e boa-fé. O contratante obriga-se a fornecer informações e realizar pagamentos nas condições acordadas.\n\nCLÁUSULA 3ª — DA VALIDADE DIGITAL\nAs partes reconhecem a validade deste instrumento em meio eletrônico e sua integridade poderá ser verificada pelo hash registrado no DocWallet.""",
        "compra_venda": f"""CLÁUSULA 1ª — DO OBJETO\nO vendedor vende ao comprador o bem ou direito descrito: {description}\n\nCLÁUSULA 2ª — DO PREÇO E ENTREGA\nAs partes acordam livremente as condições de preço, pagamento e entrega.\n\nCLÁUSULA 3ª — DA INTEGRIDADE\nO conteúdo deste contrato poderá ser validado por hash e certificado DocWallet.""",
        "locacao_comercial": f"""CLÁUSULA 1ª — DO OBJETO\nO locador cede ao locatário o uso comercial do bem descrito: {description}\n\nCLÁUSULA 2ª — DO USO\nO locatário compromete-se a utilizar o espaço para finalidade lícita, conservando-o conforme recebido.\n\nCLÁUSULA 3ª — DA VALIDADE DIGITAL\nEste instrumento poderá ser assinado eletronicamente e validado por registro de hash.""",
        "emprestimo_p2p": f"""CLÁUSULA 1ª — DO EMPRÉSTIMO\nO credor concede ao devedor o empréstimo descrito: {description}\n\nCLÁUSULA 2ª — DO PAGAMENTO\nO devedor compromete-se a restituir o valor nas condições pactuadas entre as partes.\n\nCLÁUSULA 3ª — DA PROVA DIGITAL\nO hash deste instrumento poderá ser registrado em blockchain para prova de integridade.""",
        "confissao_divida": f"""CLÁUSULA 1ª — DA CONFISSÃO\nO devedor reconhece, de forma livre, a existência da obrigação descrita: {description}\n\nCLÁUSULA 2ª — DO PAGAMENTO\nO pagamento ocorrerá conforme condições pactuadas entre credor e devedor.\n\nCLÁUSULA 3ª — DA INTEGRIDADE\nA autenticidade do conteúdo poderá ser verificada pelo certificado DocWallet.""",
        "nda": f"""CLÁUSULA 1ª — DAS INFORMAÇÕES CONFIDENCIAIS\nAs informações relacionadas a {description} serão tratadas como confidenciais.\n\nCLÁUSULA 2ª — DAS OBRIGAÇÕES\nA parte receptora compromete-se a não divulgar informações confidenciais a terceiros sem autorização.\n\nCLÁUSULA 3ª — DA VIGÊNCIA\nO dever de confidencialidade permanecerá pelo prazo acordado entre as partes.""",
        "parceria_empresarial": f"""CLÁUSULA 1ª — DA PARCERIA\nAs partes estabelecem parceria para: {description}\n\nCLÁUSULA 2ª — DAS RESPONSABILIDADES\nCada parte responderá por suas obrigações específicas, sem formação automática de sociedade.\n\nCLÁUSULA 3ª — DA PROVA DIGITAL\nO conteúdo poderá ser validado por hash registrado no DocWallet.""",
        "cessao_direitos": f"""CLÁUSULA 1ª — DA CESSÃO\nO cedente transfere ao cessionário os direitos descritos: {description}\n\nCLÁUSULA 2ª — DAS GARANTIAS\nO cedente declara possuir legitimidade para realizar a cessão, salvo disposição diversa entre as partes.\n\nCLÁUSULA 3ª — DA INTEGRIDADE\nA integridade do contrato poderá ser certificada por hash.""",
    }

    body = clauses.get(contract_type, f"OBJETO\n{description}\n\nAs partes celebram o presente instrumento conforme condições livremente pactuadas.")
    content = f"""{title.upper()}\n\nDATA: {today}\n\nPARTE A: {party_a}\nPARTE B: {party_b}\n\n{body}\n\nASSINATURAS\n\n______________________________\n{party_a}\n\n______________________________\n{party_b}\n\nDocumento gerado pelo DocWallet. A validade do conteúdo pode ser comprovada por hash SHA-256 e certificado blockchain."""
    return title, content


@app.get("/")
def root():
    return jsonify({
        "service": "DocWallet Backend",
        "status": "online",
        "version": "1.0.0",
        "docs": "/api/health",
    })


@app.get("/api/health")
def health():
    return jsonify({
        "success": True,
        "status": "online",
        "service": "DocWallet Backend",
        "timestamp": now_iso(),
        "database": "connected",
        "storage_dir": str(UPLOAD_DIR),
        "chain_id": DOCWALLET_CHAIN_ID,
        "network": DOCWALLET_NETWORK_NAME,
    })


@app.post("/api/auth/register")
def register():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    if not name or not email or not password:
        return error_response("Nome, e-mail e senha são obrigatórios.")
    if len(password) < 6:
        return error_response("A senha deve ter no mínimo 6 caracteres.")

    existing = User.query.filter_by(email=email).first()
    if existing:
        return error_response("E-mail já cadastrado.", 409)

    user = User(name=name, email=email, password_hash=hash_password(password))
    db.session.add(user)
    db.session.commit()
    audit("auth.register", user.id, "user", user.id)

    return jsonify({"success": True, "token": create_token(user), "user": user_to_dict(user)}), 201


LOGIN_WINDOW_SECONDS = int(os.environ.get("LOGIN_RATE_WINDOW_SECONDS", "900"))
LOGIN_MAX_FAILS_PER_EMAIL = int(os.environ.get("LOGIN_MAX_FAILS_PER_EMAIL", "8"))
LOGIN_MAX_FAILS_PER_IP = int(os.environ.get("LOGIN_MAX_FAILS_PER_IP", "30"))
_login_failures: Dict[str, list] = {}


def _client_ip() -> str:
    # Render coloca o IP real do cliente no primeiro item do X-Forwarded-For.
    forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return forwarded or (request.remote_addr or "unknown")


def _recent_failures(key: str, now: float) -> list:
    items = [t for t in _login_failures.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
    if items:
        _login_failures[key] = items
    else:
        _login_failures.pop(key, None)
    return items


def login_blocked_for(email: str) -> int:
    """Segundos até liberar, ou 0. Limite em memória por worker (simples, sem Redis)."""
    import time
    now = time.time()
    for key, limit in ((f"e:{email}", LOGIN_MAX_FAILS_PER_EMAIL), (f"i:{_client_ip()}", LOGIN_MAX_FAILS_PER_IP)):
        items = _recent_failures(key, now)
        if len(items) >= limit:
            return max(1, int(LOGIN_WINDOW_SECONDS - (now - items[0])))
    return 0


def register_login_failure(email: str) -> None:
    import time
    now = time.time()
    for key in (f"e:{email}", f"i:{_client_ip()}"):
        _login_failures.setdefault(key, []).append(now)
    if len(_login_failures) > 20000:  # evita crescer sem limite
        for key in list(_login_failures)[:5000]:
            _login_failures.pop(key, None)


def clear_login_failures(email: str) -> None:
    _login_failures.pop(f"e:{email}", None)


@app.post("/api/auth/login")
def login():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    blocked = login_blocked_for(email)
    if blocked:
        return error_response("Muitas tentativas. Aguarde alguns minutos e tente de novo.", 429, {"retryAfterSeconds": blocked})

    user = User.query.filter_by(email=email).first()
    if not user or not verify_password(password, user.password_hash):
        register_login_failure(email)
        return error_response("E-mail ou senha incorretos.", 401)

    clear_login_failures(email)
    audit("auth.login", user.id, "user", user.id)
    return jsonify({"success": True, "token": create_token(user), "user": user_to_dict(user)})


def validate_nexa_sso_token(token: str) -> Dict[str, Any]:
    if not NEXA_SSO_ENABLED:
        raise RuntimeError("Nexa ID federation is disabled")

    encoded = urllib.parse.quote(token, safe="")
    url = f"{NEXA_API_URL}/nexa-id/validate/{encoded}"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Accept": "application/json",
            "User-Agent": "DocWallet-Nexa-Federation/1.0",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=NEXA_SSO_TIMEOUT_SECONDS) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ValueError(f"Nexa ID validation failed with status {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise ConnectionError("Nexa ID validation service unavailable") from exc

    if payload.get("success") is not True or not isinstance(payload.get("user"), dict):
        raise ValueError("Nexa ID token is invalid or expired")

    return payload["user"]


def validate_nexa_staff_token(token: str) -> Dict[str, Any]:
    url = f"{NEXA_API_URL}/staff/validate-token"
    body = json.dumps({"token": token}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "DocWallet-Nexa-Attention/1.0",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=NEXA_SSO_TIMEOUT_SECONDS) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ValueError(f"Nexa Staff validation failed with status {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise ConnectionError("Nexa Staff validation service unavailable") from exc

    if payload.get("valid") is not True or not isinstance(payload.get("user"), dict):
        raise ValueError("Nexa Staff token is invalid or expired")

    return payload["user"]


def require_nexa_attention_service(nexa_user_id: str):
    if not NEXA_ECOSYSTEM_ATTENTION_ENABLED:
        return error_response("Integração de atenção Nexa ainda não está habilitada.", 503)

    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return error_response("Token Staff ausente.", 401)

    token = auth.replace("Bearer ", "", 1).strip()
    if not token:
        return error_response("Token Staff ausente.", 401)

    try:
        staff_user = validate_nexa_staff_token(token)
    except ValueError:
        return error_response("Token Staff inválido ou expirado.", 401)
    except ConnectionError:
        return error_response("Não foi possível validar o Staff agora.", 502)

    validated_user_id = str(
        staff_user.get("userId")
        or staff_user.get("id")
        or staff_user.get("sub")
        or ""
    ).strip()

    if validated_user_id != nexa_user_id:
        return error_response("Identidade Staff não corresponde ao usuário Nexa.", 401)

    return None


@app.get("/api/nexa/attention")
def nexa_attention():
    nexa_user_id = (request.headers.get("X-Nexa-User-ID") or "").strip()
    if not nexa_user_id or len(nexa_user_id) > 120:
        return error_response("Identidade Nexa inválida.", 400)

    denied = require_nexa_attention_service(nexa_user_id)
    if denied:
        return denied

    user = User.query.filter_by(nexa_user_id=nexa_user_id).first()
    if not user:
        return jsonify({
            "success": True,
            "enabled": True,
            "source": "docwallet",
            "mode": "read_only_minimum_context",
            "items": [],
            "sensitivePayloadIncluded": False,
        })

    pending_count = 0
    latest_created_at = None

    try:
        rows = db.session.execute(
            text(
                """
                SELECT request_id, created_at
                FROM (
                    SELECT DISTINCT sp.request_id AS request_id, sr.created_at AS created_at
                    FROM signature_parties sp
                    JOIN signature_requests sr ON sr.id = sp.request_id
                    WHERE LOWER(COALESCE(sp.email, '')) = :email
                      AND COALESCE(sp.status, 'pending') <> 'signed'
                      AND COALESCE(sr.status, 'pending') <> 'completed'

                    UNION

                    SELECT sr.id AS request_id, sr.created_at AS created_at
                    FROM signature_requests sr
                    WHERE sr.user_id = :user_id
                      AND COALESCE(sr.status, 'pending') <> 'completed'
                ) pending
                ORDER BY created_at DESC
                """
            ),
            {"email": user.email.lower(), "user_id": user.id},
        ).fetchall()

        pending_count = len(rows)
        if rows:
            latest_created_at = rows[0][1]
    except Exception as exc:
        db.session.rollback()
        app.logger.warning("Nexa attention signature query unavailable: %s", type(exc).__name__)

    items = []
    if pending_count > 0:
        items.append({
            "id": "docwallet-signature-pending",
            "kind": "document.signature.pending",
            "title": "Assinatura pendente",
            "summary": (
                "Há 1 assinatura aguardando sua atenção no DocWallet."
                if pending_count == 1
                else f"Há {pending_count} assinaturas aguardando sua atenção no DocWallet."
            ),
            "dueAt": (
                latest_created_at.isoformat() + "Z"
                if hasattr(latest_created_at, "isoformat")
                else str(latest_created_at)
            ) if latest_created_at else None,
            "count": pending_count,
        })

    return jsonify({
        "success": True,
        "enabled": True,
        "source": "docwallet",
        "mode": "read_only_minimum_context",
        "items": items,
        "sensitivePayloadIncluded": False,
    })


@app.post("/api/auth/nexa")
def login_with_nexa():
    if not NEXA_SSO_ENABLED:
        return error_response("Integração Nexa ID ainda não está habilitada.", 503)

    data = request.get_json(silent=True) or {}
    token = (data.get("token") or "").strip()
    if not token:
        return error_response("Token Nexa ID é obrigatório.", 400)

    try:
        nexa_user = validate_nexa_sso_token(token)
    except ValueError as exc:
        return error_response(str(exc), 401)
    except ConnectionError:
        return error_response("Não foi possível validar o Nexa ID agora.", 502)

    email = str(nexa_user.get("email") or "").strip().lower()
    name = str(nexa_user.get("fullName") or nexa_user.get("name") or "").strip()
    nexa_user_id = str(nexa_user.get("id") or "").strip()
    nexa_id = str(nexa_user.get("nexaId") or "").strip()

    if not email or not nexa_user_id:
        return error_response("Nexa ID não retornou identidade suficiente.", 401)

    user = User.query.filter_by(nexa_user_id=nexa_user_id).first()
    created = False

    if not user:
        existing_email_user = User.query.filter_by(email=email).first()
        if existing_email_user:
            return error_response(
                "Já existe uma conta DocWallet com este e-mail. Entre nela uma vez para vincular seu Nexa ID com segurança.",
                409,
            )

        user = User(
            name=name or email.split("@", 1)[0],
            email=email,
            password_hash=hash_password(f"nexa-federated-{uuid.uuid4().hex}"),
            nexa_user_id=nexa_user_id,
            nexa_id=nexa_id or None,
        )
        db.session.add(user)
        db.session.commit()
        created = True
    else:
        changed = False
        if nexa_id and user.nexa_id != nexa_id:
            user.nexa_id = nexa_id
            changed = True
        if name and user.name != name:
            user.name = name
            changed = True
        if changed:
            db.session.commit()

    audit(
        "auth.nexa",
        user.id,
        "user",
        user.id,
        {
            "nexa_user_id": nexa_user_id,
            "nexa_id": nexa_id or None,
            "created": created,
        },
    )

    return jsonify({
        "success": True,
        "token": create_token(user),
        "user": user_to_dict(user),
        "federation": {
            "source": "nexa",
            "nexa_user_id": nexa_user_id,
            "nexa_id": nexa_id or None,
        },
    })


@app.post("/api/auth/nexa/link")
@require_auth
def link_nexa_identity():
    if not NEXA_SSO_ENABLED:
        return error_response("Integração Nexa ID ainda não está habilitada.", 503)

    data = request.get_json(silent=True) or {}
    token = (data.get("token") or "").strip()
    if not token:
        return error_response("Token Nexa ID é obrigatório.", 400)

    try:
        nexa_user = validate_nexa_sso_token(token)
    except ValueError as exc:
        return error_response(str(exc), 401)
    except ConnectionError:
        return error_response("Não foi possível validar o Nexa ID agora.", 502)

    email = str(nexa_user.get("email") or "").strip().lower()
    name = str(nexa_user.get("fullName") or nexa_user.get("name") or "").strip()
    nexa_user_id = str(nexa_user.get("id") or "").strip()
    nexa_id = str(nexa_user.get("nexaId") or "").strip()
    current_user = request.user

    if not email or not nexa_user_id:
        return error_response("Nexa ID não retornou identidade suficiente.", 401)

    if str(current_user.email or "").strip().lower() != email:
        return error_response(
            "O e-mail da conta DocWallet atual não corresponde ao Nexa ID.",
            403,
        )

    if current_user.nexa_user_id and current_user.nexa_user_id != nexa_user_id:
        return error_response(
            "Esta conta DocWallet já está vinculada a outro Nexa ID.",
            409,
        )

    linked_user = User.query.filter_by(nexa_user_id=nexa_user_id).first()
    if linked_user and linked_user.id != current_user.id:
        return error_response(
            "Este Nexa ID já está vinculado a outra conta DocWallet.",
            409,
        )

    current_user.nexa_user_id = nexa_user_id
    if nexa_id:
        current_user.nexa_id = nexa_id
    if name and not current_user.name:
        current_user.name = name
    db.session.commit()

    audit(
        "auth.nexa.link",
        current_user.id,
        "user",
        current_user.id,
        {
            "nexa_user_id": nexa_user_id,
            "nexa_id": nexa_id or None,
        },
    )

    return jsonify({
        "success": True,
        "token": create_token(current_user),
        "user": user_to_dict(current_user),
        "federation": {
            "source": "nexa",
            "nexa_user_id": nexa_user_id,
            "nexa_id": nexa_id or None,
            "linked": True,
        },
    })


@app.get("/api/auth/me")
@require_auth
def me():
    return jsonify({"success": True, "user": user_to_dict(request.user)})


@app.post("/api/documents/upload")
@require_auth
def upload_document():
    if "file" not in request.files:
        return error_response("Arquivo não enviado.")

    file = request.files["file"]
    if not file.filename:
        return error_response("Nome do arquivo inválido.")

    if not extension_allowed(file.filename):
        return error_response("Formato não suportado. Use PDF, JPG, PNG ou TXT.")

    dw_plans.check_documents(request.user.id)  # plano Grátis: até 50 documentos

    name = (request.form.get("name") or file.filename).strip()
    doc_type = (request.form.get("type") or "other").strip()
    category = (request.form.get("category") or "other").strip()

    ext = file.filename.rsplit(".", 1)[1].lower()
    # secure_filename pode apagar o nome inteiro (ex.: só caracteres não latinos).
    safe_original = secure_filename(file.filename)
    if not safe_original.lower().endswith("." + ext):
        safe_original = f"documento.{ext}"
    stored_filename = f"{uuid.uuid4().hex}.{ext}"
    user_dir = UPLOAD_DIR / request.user.id
    user_dir.mkdir(parents=True, exist_ok=True)
    file_path = user_dir / stored_filename
    file.save(file_path)

    file_hash = sha256_file(file_path)
    file_size = file_path.stat().st_size
    # Nunca confie no Content-Type enviado pelo cliente.
    file_type = safe_mimetype(stored_filename)

    document = Document(
        user_id=request.user.id,
        name=name,
        original_filename=safe_original,
        stored_filename=stored_filename,
        file_path=str(file_path),
        file_type=file_type,
        file_size=file_size,
        file_hash=file_hash,
        doc_type=doc_type,
        category=category,
    )
    db.session.add(document)
    db.session.commit()
    audit("document.upload", request.user.id, "document", document.id, {"file_hash": file_hash})

    return jsonify({"success": True, "document": document_to_dict(document)}), 201


@app.get("/api/documents")
@require_auth
def list_documents():
    docs = Document.query.filter_by(user_id=request.user.id).order_by(Document.created_at.desc()).all()
    return jsonify({"success": True, "documents": [document_to_dict(doc) for doc in docs]})


@app.get("/api/documents/<document_id>")
@require_auth
def get_document(document_id: str):
    document = Document.query.filter_by(id=document_id, user_id=request.user.id).first()
    if not document:
        return error_response("Documento não encontrado.", 404)
    return jsonify({"success": True, "document": document_to_dict(document)})


def user_for_file_download(scope: str) -> Optional[User]:
    """Aceita: header Authorization, token de download do próprio arquivo (?dt=)
    ou, enquanto houver APK antigo em uso, a sessão em ?s= (só nesta rota)."""
    user = current_user_from_request()
    if user:
        return user
    user_id = read_download_token(request.args.get("dt") or "", scope)
    if user_id:
        return db.session.get(User, user_id)
    legacy = request.args.get("s") or ""
    if legacy and legacy_session_query_allowed():
        return user_from_session_token(legacy)
    return None


@app.get("/api/documents/<document_id>/download")
def download_document(document_id: str):
    try:
        user = user_for_file_download(f"doc:{document_id}")
    except TransientDatabaseError:
        return error_response("Banco temporariamente indisponível. Tente novamente em instantes.", 503)
    if not user:
        return error_response("Token inválido ou ausente.", 401)
    document = Document.query.filter_by(id=document_id, user_id=user.id).first()
    if not document:
        return error_response("Documento não encontrado.", 404)
    path = Path(document.file_path)
    if not path.exists():
        return error_response("Arquivo não encontrado no storage.", 404)
    return send_file(path, as_attachment=True, download_name=document.original_filename, mimetype=safe_mimetype(path.name))


@app.delete("/api/documents/<document_id>")
@require_auth
def delete_document(document_id: str):
    document = Document.query.filter_by(id=document_id, user_id=request.user.id).first()
    if not document:
        return error_response("Documento não encontrado.", 404)
    path = Path(document.file_path)
    if path.exists():
        path.unlink()
    db.session.delete(document)
    db.session.commit()
    audit("document.delete", request.user.id, "document", document_id)
    return jsonify({"success": True, "message": "Documento excluído."})


@app.post("/api/blockchain/prepare")
@require_auth
def prepare_notarization():
    data = request.get_json(silent=True) or {}
    document_id = data.get("document_id")
    file_hash = data.get("file_hash")
    document_name = data.get("document_name") or "Documento DocWallet"

    document = None
    if document_id:
        document = Document.query.filter_by(id=document_id, user_id=request.user.id).first()
        if not document:
            return error_response("Documento não encontrado.", 404)
        file_hash = document.file_hash
        document_name = document.name

    try:
        normalized_hash = normalize_hash(file_hash)
    except ValueError as exc:
        return error_response(str(exc))

    return jsonify({
        "success": True,
        "document_id": document.id if document else None,
        "document_name": document_name,
        "file_hash": normalized_hash,
        "calldata": "0x" + normalized_hash,
        "treasury_address": DOCWALLET_TREASURY_ADDRESS,
        "chain_id": DOCWALLET_CHAIN_ID,
        "network_name": DOCWALLET_NETWORK_NAME,
        "rpc_url": DOCWALLET_RPC_URL,
        "explorer_url": DOCWALLET_EXPLORER_URL,
        "price_native": DOCWALLET_NOTARIZATION_PRICE_NATIVE,
        "currency": DOCWALLET_NATIVE_SYMBOL,
    })


@app.post("/api/blockchain/confirm")
@require_auth
def confirm_notarization():
    data = request.get_json(silent=True) or {}
    tx_hash = (data.get("tx_hash") or "").strip()
    document_id = data.get("document_id")
    document_name = (data.get("document_name") or "Documento DocWallet").strip()

    if not tx_hash:
        return error_response("tx_hash é obrigatório.")

    document = None
    if document_id:
        document = Document.query.filter_by(id=document_id, user_id=request.user.id).first()
        if not document:
            return error_response("Documento não encontrado.", 404)
        file_hash = document.file_hash
        document_name = document.name
    else:
        file_hash = data.get("file_hash")

    try:
        normalized_hash = normalize_hash(file_hash)
    except ValueError as exc:
        return error_response(str(exc))

    existing = Certificate.query.filter_by(tx_hash=tx_hash).first()
    if existing:
        return jsonify({"success": True, "certificate": certificate_to_dict(existing), "message": "Transação já registrada."})

    verified, verification_payload = verify_onchain_transaction(tx_hash, normalized_hash)
    if not verified and DOCWALLET_REQUIRE_ONCHAIN_VERIFY and not DOCWALLET_ALLOW_UNVERIFIED_TX:
        return error_response("Não foi possível confirmar a transação on-chain.", 400, {"verification": verification_payload})

    certificate_id = create_certificate_id()
    explorer = f"{DOCWALLET_EXPLORER_URL.rstrip('/')}/{tx_hash}"
    cert = Certificate(
        user_id=request.user.id,
        document_id=document.id if document else None,
        document_name=document_name,
        file_hash=normalized_hash,
        certificate_id=certificate_id,
        wallet_address=(verification_payload.get("from") or data.get("wallet_address") or "unknown"),
        tx_hash=tx_hash,
        chain_id=DOCWALLET_CHAIN_ID,
        network_name=DOCWALLET_NETWORK_NAME,
        block_number=verification_payload.get("block_number"),
        explorer_url=explorer,
        price_paid=DOCWALLET_NOTARIZATION_PRICE_NATIVE,
        currency=DOCWALLET_NATIVE_SYMBOL,
        status="confirmed" if verified else "pending_manual_review",
        verification_payload=verification_payload,
    )
    db.session.add(cert)

    if document:
        document.is_notarized = True
        document.certificate_id = certificate_id
        document.notarized_at = dt.datetime.utcnow()

    db.session.commit()
    audit("blockchain.confirm", request.user.id, "certificate", cert.id, {"tx_hash": tx_hash, "verified": verified})

    return jsonify({"success": True, "verified": verified, "certificate": certificate_to_dict(cert), "verification": verification_payload}), 201


@app.get("/api/blockchain/certificates")
@require_auth
def list_certificates():
    certs = Certificate.query.filter_by(user_id=request.user.id).order_by(Certificate.created_at.desc()).all()
    return jsonify({"success": True, "certificates": [certificate_to_dict(cert) for cert in certs]})


@app.get("/api/blockchain/certificates/<certificate_id>")
def get_certificate(certificate_id: str):
    cert = Certificate.query.filter_by(certificate_id=certificate_id).first()
    if not cert:
        return error_response("Certificado não encontrado.", 404)
    return jsonify({"success": True, "certificate": certificate_to_dict(cert)})


@app.get("/api/blockchain/verify/<file_hash>")
def verify_hash_route(file_hash: str):
    try:
        normalized_hash = normalize_hash(file_hash)
    except ValueError as exc:
        return error_response(str(exc))
    cert = Certificate.query.filter_by(file_hash=normalized_hash).order_by(Certificate.created_at.desc()).first()
    return jsonify({
        "success": True,
        "authentic": bool(cert),
        "certificate": certificate_to_dict(cert) if cert else None,
        "message": "Documento encontrado e certificado." if cert else "Hash não encontrado nos certificados DocWallet.",
    })


@app.post("/api/blockchain/verify-file")
def verify_file_route():
    if "file" not in request.files:
        return error_response("Arquivo não enviado.")
    file = request.files["file"]
    data = file.read()
    file_hash = sha256_bytes(data)
    cert = Certificate.query.filter_by(file_hash=file_hash).order_by(Certificate.created_at.desc()).first()
    return jsonify({
        "success": True,
        "file_hash": file_hash,
        "authentic": bool(cert),
        "certificate": certificate_to_dict(cert) if cert else None,
        "message": "Documento autêntico: certificado encontrado." if cert else "Documento não encontrado nos certificados DocWallet.",
    })


@app.get("/api/contracts/templates")
def contract_templates():
    return jsonify({"success": True, "templates": CONTRACT_TEMPLATES})


@app.post("/api/contracts/create")
@require_auth
def create_contract():
    data = request.get_json(silent=True) or {}
    contract_type = (data.get("type") or "prestacao_servicos").strip()
    party_a = (data.get("party_a") or "").strip()
    party_b = (data.get("party_b") or "").strip()
    description = (data.get("description") or "").strip()

    if not party_a or not party_b or not description:
        return error_response("Parte A, Parte B e descrição são obrigatórios.")

    title, content = generate_contract_content(contract_type, party_a, party_b, description)
    content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    contract = Contract(
        user_id=request.user.id,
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
    audit("contract.create", request.user.id, "contract", contract.id, {"content_hash": content_hash})

    return jsonify({"success": True, "contract": contract_to_dict(contract)}), 201


@app.get("/api/contracts")
@require_auth
def list_contracts():
    contracts = Contract.query.filter_by(user_id=request.user.id).order_by(Contract.created_at.desc()).all()
    return jsonify({"success": True, "contracts": [contract_to_dict(contract) for contract in contracts]})


@app.get("/api/contracts/<contract_id>")
@require_auth
def get_contract(contract_id: str):
    contract = Contract.query.filter_by(id=contract_id, user_id=request.user.id).first()
    if not contract:
        return error_response("Contrato não encontrado.", 404)
    return jsonify({"success": True, "contract": contract_to_dict(contract)})


@app.post("/api/contracts/<contract_id>/save-as-document")
@require_auth
def save_contract_as_document(contract_id: str):
    contract = Contract.query.filter_by(id=contract_id, user_id=request.user.id).first()
    if not contract:
        return error_response("Contrato não encontrado.", 404)

    user_dir = UPLOAD_DIR / request.user.id
    user_dir.mkdir(parents=True, exist_ok=True)
    stored_filename = f"contract-{contract.id}.txt"
    path = user_dir / stored_filename
    path.write_text(contract.content, encoding="utf-8")

    document = Document(
        user_id=request.user.id,
        name=contract.title,
        original_filename=f"{contract.title}.txt",
        stored_filename=stored_filename,
        file_path=str(path),
        file_type="text/plain",
        file_size=path.stat().st_size,
        file_hash=contract.content_hash,
        doc_type="contract",
        category="contracts",
    )
    db.session.add(document)
    db.session.commit()
    audit("contract.save_as_document", request.user.id, "document", document.id, {"contract_id": contract.id})

    return jsonify({"success": True, "document": document_to_dict(document)}), 201


@app.errorhandler(413)
def too_large(_):
    return error_response(f"Arquivo muito grande. Limite: {MAX_UPLOAD_MB} MB.", 413)


@app.errorhandler(404)
def not_found(_):
    return error_response("Rota não encontrada.", 404)


@app.errorhandler(500)
def internal_error(exc):
    db.session.rollback()
    return error_response("Erro interno do servidor.", 500, {"detail": str(exc) if os.environ.get("FLASK_DEBUG") else None})


# BEGIN_DW_BRIDGE_INSTALL
from dw_bridge import install_bridge as _dw_install_bridge
_dw_install_bridge(app, db, User, hash_password, create_token, user_to_dict, error_response, audit)
# END_DW_BRIDGE_INSTALL


# BEGIN_DW_LINKS_INSTALL
from dw_links import install_links as _dw_install_links
_dw_install_links(app, db, Document, require_auth, error_response, audit)
# END_DW_LINKS_INSTALL


# BEGIN_DW_PAY_INSTALL
from dw_payments import install_payments as _dw_install_pay
_dw_install_pay(app, db, require_auth, error_response, audit)
# END_DW_PAY_INSTALL

# BEGIN_DW_PLANS_INSTALL
import dw_plans
from dw_plans import install_plans as _dw_install_plans
_dw_install_plans(app, db, require_auth, error_response, audit)
# END_DW_PLANS_INSTALL


# BEGIN_DW_PAID_CERT_INSTALL
from dw_paid_cert import install_paid_certificates as _dw_install_paid_certificates
_dw_install_paid_certificates(app, db, require_auth, error_response, audit, Certificate, certificate_to_dict, create_certificate_id, normalize_hash)
# END_DW_PAID_CERT_INSTALL


# BEGIN_DW_SIGN_INSTALL
from dw_sign import install_sign as _dw_install_sign
_dw_install_sign(app, db, require_auth, error_response, audit)
# END_DW_SIGN_INSTALL

# BEGIN_DW_SIGNATURE_DELIVERY_INSTALL
from dw_signature_delivery import install_signature_delivery as _dw_install_signature_delivery
_dw_install_signature_delivery(app, db, require_auth, error_response, audit)
# END_DW_SIGNATURE_DELIVERY_INSTALL

# BEGIN_DW_SIGNATURE_IDENTITY_INSTALL
from dw_signature_identity import install_signature_identity as _dw_install_signature_identity
_dw_install_signature_identity(app, db, error_response, audit)
# END_DW_SIGNATURE_IDENTITY_INSTALL

# BEGIN_DW_SIGNED_DOCUMENT_INSTALL
from dw_signed_document import install_signed_document as _dw_install_signed_document
_dw_install_signed_document(app, db, require_auth, error_response, audit)
# END_DW_SIGNED_DOCUMENT_INSTALL





# BEGIN_DW_INTELLIGENCE_INSTALL
from dw_intelligence import install_intelligence as _dw_install_intelligence
_dw_install_intelligence(app, db, Document, require_auth, error_response, audit)
# END_DW_INTELLIGENCE_INSTALL


# BEGIN_DW_DOCFLOW_INSTALL
from dw_docflow import install_docflow as _dw_install_docflow
_dw_install_docflow(app, db, Document, require_auth, error_response, audit)
# END_DW_DOCFLOW_INSTALL

# BEGIN_DW_DOCFLOW_SIGN_BRIDGE_INSTALL
from dw_docflow_sign_bridge import install_docflow_sign_bridge as _dw_install_docflow_sign_bridge
_dw_install_docflow_sign_bridge(app, db, require_auth, error_response, audit)
# END_DW_DOCFLOW_SIGN_BRIDGE_INSTALL

# BEGIN_DW_WORKSPACE_INSTALL
from dw_workspace import install_workspace as _dw_install_workspace
_dw_install_workspace(app, db, Document, require_auth, error_response, audit, user_for_file_download)
# END_DW_WORKSPACE_INSTALL

# BEGIN_DW_GROWTH_INSTALL
from dw_growth import install_growth as _dw_install_growth
_dw_install_growth(app, db, Document, require_auth, error_response, audit)
# END_DW_GROWTH_INSTALL

# BEGIN_DW_EXPENSES_INSTALL
from dw_expenses import install_expenses as _dw_install_expenses
_dw_install_expenses(app, db, Document, require_auth, error_response, audit)
# END_DW_EXPENSES_INSTALL

# BEGIN_DW_WHATSAPP_ASSISTANT_INSTALL
from dw_whatsapp_assistant import install_whatsapp_assistant as _dw_install_whatsapp_assistant
_dw_install_whatsapp_assistant(app, db, require_auth, error_response, audit, Contract, generate_contract_content)
# END_DW_WHATSAPP_ASSISTANT_INSTALL








# BEGIN_DW_ICP_SIGNATURE_INSTALL
from dw_icp_signature import install_icp_signature as _dw_install_icp_signature
_dw_install_icp_signature(app, db, require_auth, error_response, audit)
# END_DW_ICP_SIGNATURE_INSTALL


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


# BEGIN_DW_NEXOFFICE_INSTALL
from dw_nexoffice import install_nexoffice_bridge as _dw_install_nexoffice_bridge
_dw_install_nexoffice_bridge(app, db, User, Document, require_auth, error_response, audit)
# END_DW_NEXOFFICE_INSTALL

# BEGIN_DW_NEXOFFICE_SIGNATURE_MODES_INSTALL
from dw_nexoffice_signature_modes import install_nexoffice_signature_modes as _dw_install_nexoffice_signature_modes
_dw_install_nexoffice_signature_modes(app, db, User, error_response, audit)
# END_DW_NEXOFFICE_SIGNATURE_MODES_INSTALL

# BEGIN_DW_NEXOFFICE_UPLOAD_INSTALL
from dw_nexoffice_upload import install_nexoffice_upload_bridge as _dw_install_nexoffice_upload_bridge
_dw_install_nexoffice_upload_bridge(app, db, User, Document, error_response, audit)
# END_DW_NEXOFFICE_UPLOAD_INSTALL

# BEGIN_DW_CONTRACT_TEMPLATES_INSTALL
# Rodada 2 (11/12): fiação dos contratos por modelo (frente C).
# DESLIGADO por padrão: as rotas só respondem com
# DOCWALLET_CONTRACT_TEMPLATES_ENABLED=true no ambiente, e só depois de o
# Henrique revisar/aprovar as cláusulas dos 7 modelos (minutas, ainda NÃO
# aprovadas). Merge/deploy deste bloco, sozinho, não expõe rota nova.
from dw_contract_templates import install_contract_templates as _dw_install_contract_templates
_dw_install_contract_templates(app, db, Contract, Document, require_auth, error_response, audit, UPLOAD_DIR, document_to_dict)
# END_DW_CONTRACT_TEMPLATES_INSTALL


# BEGIN_DW_TININDO_INSTALL
# Frente A "tinindo" (11/12): PDF real, alerta proativo (flag off) e API de
# serviço do ecossistema (flag off). Módulos aditivos; nada aqui envia
# mensagem, cobra ou muda comportamento com as flags desligadas.
from dw_pdf_signing import install_pdf_signing as _dw_install_pdf_signing
_dw_install_pdf_signing(app, db, require_auth, error_response, audit)

from dw_expiry_alerts import install_expiry_alerts as _dw_install_expiry_alerts
_dw_install_expiry_alerts(app, db, audit)

from dw_service_api import install_service_api as _dw_install_service_api
_dw_install_service_api(app, db, require_auth, error_response, audit)
# END_DW_TININDO_INSTALL




if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=os.environ.get("FLASK_DEBUG", "false").lower() == "true")
