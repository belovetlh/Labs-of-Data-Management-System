"""
密码哈希与服务端签名会话鉴权模块：
  - 使用 Python 标准库 PBKDF2-HMAC-SHA256 加随机盐哈希存储密码；
  - 使用 HMAC-SHA256 服务端签名会话令牌（同时支持 HttpOnly Cookie `nd_session` 与 `Authorization: Bearer`），
    严禁从客户端请求参数或请求体读取/信任操作者 user_id（回应 3.5.4 / P12）。
"""

import hashlib
import hmac
import secrets
import time
from typing import Optional

from fastapi import HTTPException, Request

from app.config import get_secret_key
from app.db import get_conn

SESSION_COOKIE_NAME = "nd_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600
PBKDF2_ITERATIONS = 120_000


def hash_password(plain_password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        plain_password.encode("utf-8"),
        salt.encode("utf-8"),
        PBKDF2_ITERATIONS,
    )
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${dk.hex()}"


def verify_password(plain_password: str, stored_hash: Optional[str]) -> bool:
    if not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
    except ValueError:
        return False
    salt, expected_hex = parts[2], parts[3]
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        plain_password.encode("utf-8"),
        salt.encode("utf-8"),
        iterations,
    )
    return hmac.compare_digest(dk.hex(), expected_hex)


def create_session_token(user_id: int) -> str:
    issued_at = int(time.time())
    payload = f"{user_id}:{issued_at}"
    sig = hmac.new(
        get_secret_key().encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload}:{sig}"


def parse_session_token(token: Optional[str]) -> Optional[int]:
    if not token:
        return None
    parts = token.strip().split(":")
    if len(parts) != 3:
        return None
    uid_str, ts_str, sig = parts
    if not uid_str.isdigit() or not ts_str.isdigit():
        return None
    payload = f"{uid_str}:{ts_str}"
    expected_sig = hmac.new(
        get_secret_key().encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return None
    issued_at = int(ts_str)
    if int(time.time()) - issued_at > SESSION_TTL_SECONDS:
        return None
    return int(uid_str)


def extract_token_from_request(request: Request) -> Optional[str]:
    auth_header = request.headers.get("Authorization") or ""
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return request.cookies.get(SESSION_COOKIE_NAME)


def get_optional_current_user(request: Request) -> Optional[dict]:
    token = extract_token_from_request(request)
    uid = parse_session_token(token)
    if uid is None:
        return None
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, username, nickname, is_seed_user, created_at
                  FROM users
                 WHERE id = %s;
                """,
                (uid,),
            )
            user = cur.fetchone()
    if not user or user["is_seed_user"]:
        return None
    return user


def require_current_user(request: Request) -> dict:
    user = get_optional_current_user(request)
    if not user:
        raise HTTPException(
            status_code=401,
            detail={"message": "请先登录后再执行此操作"},
        )
    return user
