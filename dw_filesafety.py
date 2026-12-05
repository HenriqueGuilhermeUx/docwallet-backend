"""Regras de segurança para servir e baixar arquivos do DocWallet.

- O tipo do arquivo vem da extensão, nunca do que o cliente declarou no upload.
  Assim um ``.txt`` enviado como ``text/html`` não vira página no domínio da API.
- Tokens de download valem para UM arquivo e por pouco tempo, para que a URL
  (que acaba em logs e no histórico do navegador) não carregue a sessão inteira.
"""
from __future__ import annotations

import datetime as dt
import os
from pathlib import PurePath
from typing import Optional

import jwt

EXTENSION_MIMES = {
    "pdf": "application/pdf",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
    "heic": "image/heic",
    "txt": "text/plain",
}

# Tipos que podem abrir dentro do navegador. Todo o resto vai como download.
INLINE_SAFE = {"application/pdf", "image/png", "image/jpeg", "image/webp", "image/gif", "text/plain"}

DOWNLOAD_TOKEN_PURPOSE = "dw-download"


def safe_mimetype(filename: Optional[str]) -> str:
    """Tipo MIME derivado só da extensão do arquivo guardado."""
    suffix = PurePath(str(filename or "")).suffix.lower().lstrip(".")
    return EXTENSION_MIMES.get(suffix, "application/octet-stream")


def inline_allowed(filename: Optional[str]) -> bool:
    return safe_mimetype(filename) in INLINE_SAFE


def _secret() -> str:
    return os.environ.get("JWT_SECRET", "")


def _ttl_minutes() -> int:
    try:
        value = int(os.environ.get("DOWNLOAD_TOKEN_TTL_MINUTES", "720"))
    except ValueError:
        value = 720
    return max(5, min(value, 24 * 60))


def make_download_token(user_id: str, scope: str) -> str:
    """Token que só serve para baixar o arquivo ``scope`` (ex.: ``doc:<id>``)."""
    now = dt.datetime.now(dt.timezone.utc)
    payload = {
        "sub": user_id,
        "scope": scope,
        "purpose": DOWNLOAD_TOKEN_PURPOSE,
        "iat": now,
        "exp": now + dt.timedelta(minutes=_ttl_minutes()),
    }
    return jwt.encode(payload, _secret(), algorithm="HS256")


def read_download_token(token: str, scope: str) -> Optional[str]:
    """Devolve o user_id se o token for válido para este ``scope``; senão None."""
    if not token:
        return None
    try:
        payload = jwt.decode(token, _secret(), algorithms=["HS256"])
    except Exception:
        return None
    if payload.get("purpose") != DOWNLOAD_TOKEN_PURPOSE or payload.get("scope") != scope:
        return None
    return payload.get("sub") or None


def legacy_session_query_allowed() -> bool:
    """APKs antigos ainda mandam a sessão em ``?s=``. Desligue quando todos atualizarem."""
    return os.environ.get("DOWNLOAD_ALLOW_LEGACY_SESSION_QUERY", "true").strip().lower() in {"1", "true", "yes"}
