"""
PostgreSQL 原生连接管理、事务封装、瞬态死锁有界重试及数据库异常到 HTTP 响应映射模块。
严格对应《设计决策记录.md》1.3.2、3.1 及 3.5.4 规范。
"""

from contextlib import contextmanager
import time
from typing import Callable, TypeVar

from fastapi import HTTPException
import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from app.config import get_db_settings

T = TypeVar("T")


@contextmanager
def get_conn():
    """获取独立 psycopg3 连接（dict_row 字典行工厂，异常自动关闭释放）。"""
    cfg = get_db_settings()
    conn = psycopg.connect(
        host=cfg["host"],
        port=cfg["port"],
        dbname=cfg["dbname"],
        user=cfg["user"],
        password=cfg["password"],
        row_factory=dict_row,
        autocommit=False,
    )
    try:
        yield conn
    finally:
        conn.close()


def map_db_error(exc: psycopg.Error) -> HTTPException:
    """
    将 PostgreSQL 原生 SQLSTATE 与显式约束名映射为清晰的 HTTP 状态码与中文业务提示。
    """
    sqlstate = getattr(exc, "sqlstate", None) or ""
    diag = getattr(exc, "diag", None)
    cname = (getattr(diag, "constraint_name", None) or "").strip()
    primary_msg = (getattr(diag, "message_primary", None) or str(exc)).strip()

    # 1. 唯一性冲突 23505 -> 409 Conflict
    if sqlstate == "23505":
        unique_messages = {
            "uq_users_username": "该用户名已被注册，请更换其他用户名",
            "uq_users_external_user_ref": "外部用户标识已存在",
            "pk_ratings": "您已对该作品打过分，同一用户对同一作品只能打分一次（如需调整请修改评分）",
            "uq_short_comments_user_work": "您已对该作品发表过短评，请直接修改现有短评",
            "pk_collection_items": "该作品已收录在此豆列中，不能重复添加",
            "pk_comment_likes": "您已给该条短评点过赞，不能重复点赞",
            "pk_user_follows": "您已关注该用户，无需重复关注",
            "uq_tags_name": "同名标签已存在",
            "uq_works_category_douban_subject": "该豆瓣条目作品已存在",
        }
        detail = unique_messages.get(cname, f"数据唯一约束冲突 ({cname or sqlstate})")
        return HTTPException(
            status_code=409,
            detail={"message": detail, "sqlstate": sqlstate, "constraint": cname},
        )

    # 2. 检查约束或业务触发器检查冲突 23514 -> 400 Bad Request
    if sqlstate == "23514":
        check_messages = {
            "chk_ratings_range": "评分分值必须在 1~5 星整数范围内",
            "chk_user_follows_no_self": "不能关注自己",
            "chk_comment_likes_no_self": "不能给自己的短评点赞",
            "chk_users_seed_consistency": "用户名不合法（禁止使用保留前缀 seed_ 或违反账号类型约束）",
            "chk_users_username_lowercase": "用户名必须为小写格式",
            "chk_users_username_trimmed": "用户名首尾不能包含空白字符",
            "chk_stats_managed_by_trigger": "派生统计列由数据库触发器自动维护，禁止手动修改",
            "chk_user_work_statuses_status": "状态取值必须为 wish、doing 或 done",
        }
        if cname in check_messages:
            detail = check_messages[cname]
        elif cname.endswith("_not_blank"):
            detail = "必填文本内容不能为空或仅包含空白字符（含全角空格）"
        else:
            detail = f"数据合法性校验未通过 ({cname or sqlstate}): {primary_msg}"
        return HTTPException(
            status_code=400,
            detail={"message": detail, "sqlstate": sqlstate, "constraint": cname},
        )

    # 3. 外键引用冲突 23503 -> 409 Conflict（业务前置依赖/RESTRICT 保护）或 404 Not Found（目标不存在）
    if sqlstate == "23503":
        if cname == "fk_short_comments_rating":
            return HTTPException(
                status_code=409,
                detail={
                    "message": "发表短评前请先为该作品提交 1~5 星评分",
                    "sqlstate": sqlstate,
                    "constraint": cname,
                },
            )
        if cname in ("fk_work_creators_creator", "fk_work_tags_tag"):
            return HTTPException(
                status_code=409,
                detail={
                    "message": "该创作者或标签仍被作品引用，受 RESTRICT 外键保护禁止删除",
                    "sqlstate": sqlstate,
                    "constraint": cname,
                },
            )
        fk_not_found_messages = {
            "fk_ratings_work": "目标作品不存在",
            "fk_user_work_statuses_work": "目标作品不存在",
            "fk_collection_items_work": "目标作品不存在",
            "fk_collection_items_collection": "目标豆列不存在",
            "fk_comment_likes_comment": "目标短评不存在",
            "fk_user_follows_following": "目标关注用户不存在",
            "fk_user_follows_follower": "当前操作用户不存在",
        }
        detail = fk_not_found_messages.get(cname, f"关联的目标资源不存在 ({cname or sqlstate})")
        return HTTPException(
            status_code=404,
            detail={"message": detail, "sqlstate": sqlstate, "constraint": cname},
        )

    # 4. 非空约束冲突 23502 -> 400 Bad Request
    if sqlstate == "23502":
        return HTTPException(
            status_code=400,
            detail={"message": f"缺少必填非空字段: {primary_msg}", "sqlstate": sqlstate, "constraint": cname},
        )

    return HTTPException(
        status_code=500,
        detail={"message": f"数据库执行错误: {primary_msg}", "sqlstate": sqlstate, "constraint": cname},
    )


def run_db_transaction(fn: Callable[[psycopg.Cursor], T], max_deadlock_retries: int = 2) -> T:
    """
    在单一显式顶层数据库事务中执行纯数据库操作函数 fn(cur)：
      - 仅当捕获瞬态并发死锁 40P01（或序列化冲突 40001）时，在完整回滚后最多有界重试 2 次；
      - 任何 23xxx 完整性约束错误及 HTTPException 严禁重试，回滚后立即转换抛出。
    """
    attempt = 0
    while True:
        with get_conn() as conn:
            if conn.info.transaction_status != TransactionStatus.IDLE:
                conn.rollback()
            try:
                with conn.transaction():
                    with conn.cursor() as cur:
                        return fn(cur)
            except HTTPException:
                raise
            except (psycopg.errors.DeadlockDetected, psycopg.errors.SerializationFailure) as exc:
                # with conn.transaction() 退出时已自动执行完整 ROLLBACK
                if attempt < max_deadlock_retries:
                    attempt += 1
                    time.sleep(0.02 * attempt)
                    continue
                raise map_db_error(exc) from exc
            except psycopg.Error as exc:
                raise map_db_error(exc) from exc
