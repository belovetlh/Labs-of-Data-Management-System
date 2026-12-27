"""
初始化“新豆瓣”独立业务数据库（默认库名 new_douban）并执行 schema.sql。
安全规范：
  1. 仅操作 .env 中指定的独立项目数据库（默认 new_douban），绝不触碰其他已有数据库；
  2. 默认仅在目标库不存在时创建库、在 public 下无表时执行 schema.sql；
  3. 仅当命令行显式传入 --reset-schema 时才清空目标项目库内的 public 模式对象重建；
  4. 建表后自动执行 P4 规定的区域设置（server_encoding / lc_ctype / lc_collate）与 pg_trgm 只读核验。
"""

import argparse
import os
import sys
from pathlib import Path
from dotenv import load_dotenv
import psycopg
from psycopg import sql

ROOT_DIR = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT_DIR / "schema.sql"


def get_db_config() -> dict:
    load_dotenv(ROOT_DIR / ".env")
    cfg = {
        "host": os.getenv("DB_HOST", "127.0.0.1"),
        "port": int(os.getenv("DB_PORT", "5432")),
        "dbname": os.getenv("DB_NAME", "new_douban"),
        "user": os.getenv("DB_USER", "postgres"),
        "password": os.getenv("DB_PASSWORD", ""),
    }
    if cfg["dbname"] in ("postgres", "template0", "template1"):
        raise ValueError(f"安全拦截：禁止将系统库 {cfg['dbname']!r} 作为项目业务库，请使用独立库名如 new_douban")
    return cfg


def ensure_database_exists(cfg: dict) -> bool:
    """连接维护库 postgres，检查目标独立库是否存在，不存在则以 UTF8 创建。"""
    with psycopg.connect(
        host=cfg["host"],
        port=cfg["port"],
        dbname="postgres",
        user=cfg["user"],
        password=cfg["password"],
        autocommit=True,
    ) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s;", (cfg["dbname"],))
            if cur.fetchone():
                print(f"[INFO] 数据库 {cfg['dbname']!r} 已存在。")
                return False

            # 检查 template1 编码是否为 UTF8，若不是则基于 template0 指定 UTF8 创建
            cur.execute("SELECT pg_encoding_to_char(encoding) FROM pg_database WHERE datname = 'template1';")
            tpl1_enc = cur.fetchone()[0]
            if tpl1_enc.upper() == "UTF8":
                cur.execute(
                    sql.SQL("CREATE DATABASE {} ENCODING 'UTF8';").format(
                        sql.Identifier(cfg["dbname"])
                    )
                )
            else:
                cur.execute(
                    sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8';").format(
                        sql.Identifier(cfg["dbname"])
                    )
                )
            print(f"[OK] 已创建独立 UTF-8 数据库：{cfg['dbname']!r}")
            return True


def apply_schema(cfg: dict, reset_schema: bool = False) -> None:
    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    with psycopg.connect(
        host=cfg["host"],
        port=cfg["port"],
        dbname=cfg["dbname"],
        user=cfg["user"],
        password=cfg["password"],
        autocommit=True,
    ) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM pg_tables WHERE schemaname = 'public';")
            existing_tables = cur.fetchone()[0]

            if existing_tables > 0 and not reset_schema:
                print(f"[INFO] {cfg['dbname']!r} 中已存在 {existing_tables} 张表，跳过建表（如需重建请传入 --reset-schema）。")
            else:
                if existing_tables > 0 and reset_schema:
                    print(f"[WARN] 正在重置 {cfg['dbname']!r} 的 public 模式...")
                    cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
                print(f"[INFO] 正在执行 {SCHEMA_PATH.name} ...")
                cur.execute(schema_sql)
                print(f"[OK] {SCHEMA_PATH.name} 执行成功。")

            # 目录核验与 P4 区域设置 / pg_trgm 只读诊断
            cur.execute("SELECT COUNT(*) FROM pg_tables WHERE schemaname = 'public';")
            t_cnt = cur.fetchone()[0]
            cur.execute(
                "SELECT COUNT(*), "
                "COUNT(*) FILTER (WHERE confdeltype = 'c'), "
                "COUNT(*) FILTER (WHERE confdeltype = 'r') "
                "FROM pg_constraint WHERE contype = 'f' AND connamespace = 'public'::regnamespace;"
            )
            fk_total, fk_cas, fk_res = cur.fetchone()
            cur.execute("SELECT COUNT(*) FROM pg_indexes WHERE schemaname = 'public' AND indexname LIKE 'idx_%';")
            idx_cnt = cur.fetchone()[0]
            cur.execute("SHOW server_encoding;")
            enc = cur.fetchone()[0]
            cur.execute("SHOW lc_ctype;")
            lc_ctype = cur.fetchone()[0]
            cur.execute("SHOW lc_collate;")
            lc_collate = cur.fetchone()[0]
            cur.execute("SELECT show_trgm('流浪地球'), show_trgm('肖申克的救赎'), show_trgm('Interstellar');")
            trgm_zh1, trgm_zh2, trgm_en = cur.fetchone()

            print("\n=== 正式数据库目录与区域设置只读核验报告 ===")
            print(f"  数据库名       : {cfg['dbname']}")
            print(f"  表 / 外键 / 索引: {t_cnt} 张表 | {fk_total} 条外键 ({fk_cas} CASCADE + {fk_res} RESTRICT) | {idx_cnt} 个手工索引")
            print(f"  server_encoding: {enc}")
            print(f"  lc_ctype       : {lc_ctype}")
            print(f"  lc_collate     : {lc_collate}")
            print(f"  show_trgm('流浪地球')    : {trgm_zh1}")
            print(f"  show_trgm('肖申克的救赎'): {trgm_zh2}")
            print(f"  show_trgm('Interstellar'): {trgm_en}")


def main():
    parser = argparse.ArgumentParser(description="初始化新豆瓣 PostgreSQL 数据库")
    parser.add_argument("--reset-schema", action="store_true", help="重置目标项目库的 public 模式并重新执行 schema.sql")
    args = parser.parse_args()

    cfg = get_db_config()
    ensure_database_exists(cfg)
    apply_schema(cfg, reset_schema=args.reset_schema)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[ERROR] 数据库初始化失败：{exc}", file=sys.stderr)
        sys.exit(1)
