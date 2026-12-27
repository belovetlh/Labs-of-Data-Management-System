"""系统环境变量与数据库配置模块（运行时动态读取环境变量，支持测试隔离切换数据库）。"""

import os
from pathlib import Path
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")


def get_db_settings() -> dict:
    dbname = os.getenv("DB_NAME", "new_douban")
    if dbname in ("postgres", "template0", "template1"):
        raise RuntimeError(f"安全拦截：禁止将系统库 {dbname!r} 配置为业务数据库")
    return {
        "host": os.getenv("DB_HOST", "127.0.0.1"),
        "port": int(os.getenv("DB_PORT", "5432")),
        "dbname": dbname,
        "user": os.getenv("DB_USER", "postgres"),
        "password": os.getenv("DB_PASSWORD", ""),
    }


def get_secret_key() -> str:
    return os.getenv("APP_SECRET_KEY", "new-douban-local-dev-secret-key-2026")
