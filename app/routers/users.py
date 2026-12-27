"""
用户注册、登录、退出、会话查询及个人记录 / 用户主页路由模块。
"""

from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from app.auth import (
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    create_session_token,
    get_optional_current_user,
    hash_password,
    require_current_user,
    verify_password,
)
from app.db import get_conn, run_db_transaction
from app.schemas import LoginRequest, RegisterRequest

router = APIRouter(tags=["用户与鉴权"])


def _set_auth_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        path="/",
    )


@router.post("/api/auth/register", status_code=201)
def register(body: RegisterRequest, response: Response):
    pwd_hash = hash_password(body.password)

    def _op(cur):
        cur.execute(
            """
            INSERT INTO users (username, password_hash, nickname, is_seed_user, external_user_ref)
            VALUES (%s, %s, %s, FALSE, NULL)
            RETURNING id, username, nickname, is_seed_user, created_at;
            """,
            (body.username, pwd_hash, body.nickname),
        )
        return cur.fetchone()

    user = run_db_transaction(_op)
    token = create_session_token(user["id"])
    _set_auth_cookie(response, token)
    return {"user": user, "token": token}


@router.post("/api/auth/login")
def login(body: LoginRequest, response: Response):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, username, password_hash, nickname, is_seed_user, created_at
                  FROM users
                 WHERE username = %s;
                """,
                (body.username,),
            )
            row = cur.fetchone()

    if not row:
        raise HTTPException(status_code=401, detail={"message": "用户名或密码错误"})
    if row["is_seed_user"] or row["password_hash"] is None:
        raise HTTPException(
            status_code=403,
            detail={"message": "豆瓣示例种子账号无本地密码，仅用于历史评价展示，禁止登录"},
        )
    if not verify_password(body.password, row["password_hash"]):
        raise HTTPException(status_code=401, detail={"message": "用户名或密码错误"})

    user_info = {
        "id": row["id"],
        "username": row["username"],
        "nickname": row["nickname"],
        "is_seed_user": row["is_seed_user"],
        "created_at": row["created_at"],
    }
    token = create_session_token(row["id"])
    _set_auth_cookie(response, token)
    return {"user": user_info, "token": token}


@router.post("/api/auth/logout")
def logout(response: Response):
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"message": "已退出登录"}


@router.get("/api/auth/me")
def get_me(request: Request):
    return {"user": get_optional_current_user(request)}


def _build_user_profile(target_user_id: int, viewer_id: Optional[int]) -> dict:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, username, nickname, is_seed_user, created_at
                  FROM users
                 WHERE id = %s;
                """,
                (target_user_id,),
            )
            user = cur.fetchone()
            if not user:
                raise HTTPException(status_code=404, detail={"message": "用户不存在"})

            cur.execute(
                """
                SELECT
                    (SELECT COUNT(*)::INTEGER FROM user_follows WHERE follower_id = %s) AS following_count,
                    (SELECT COUNT(*)::INTEGER FROM user_follows WHERE following_id = %s) AS followers_count,
                    CASE
                        WHEN %s::BIGINT IS NULL THEN FALSE
                        ELSE EXISTS (
                            SELECT 1 FROM user_follows WHERE follower_id = %s AND following_id = %s
                        )
                    END AS is_following;
                """,
                (target_user_id, target_user_id, viewer_id, viewer_id, target_user_id),
            )
            social = cur.fetchone()

            # 1. 标记过的作品状态列表（利用 idx_user_work_statuses_user_status）
            cur.execute(
                """
                SELECT uws.work_id,
                       uws.status,
                       uws.updated_at,
                       w.category,
                       w.title,
                       w.release_year,
                       w.cover_url,
                       w.site_avg_rating::FLOAT AS site_avg_rating,
                       w.site_rating_count
                  FROM user_work_statuses AS uws
                  JOIN works AS w ON w.id = uws.work_id
                 WHERE uws.user_id = %s
                 ORDER BY uws.updated_at DESC, uws.work_id DESC;
                """,
                (target_user_id,),
            )
            statuses = cur.fetchall()

            # 2. 发表过的评分与短评列表（利用 idx_ratings_user_created_at）
            cur.execute(
                """
                SELECT r.work_id,
                       w.category,
                       w.title,
                       w.release_year,
                       w.cover_url,
                       r.rating,
                       r.created_at AS rating_created_at,
                       r.updated_at AS rating_updated_at,
                       sc.id AS comment_id,
                       sc.content AS comment_content,
                       sc.like_count,
                       sc.created_at AS comment_created_at,
                       sc.updated_at AS comment_updated_at
                  FROM ratings AS r
                  JOIN works AS w ON w.id = r.work_id
                  LEFT JOIN short_comments AS sc
                    ON sc.user_id = r.user_id AND sc.work_id = r.work_id
                 WHERE r.user_id = %s
                 ORDER BY GREATEST(r.created_at, COALESCE(sc.created_at, r.created_at)) DESC,
                          r.work_id DESC;
                """,
                (target_user_id,),
            )
            reviews = cur.fetchall()

            # 3. 创建的豆列列表（利用 idx_collections_user_created_at）
            cur.execute(
                """
                SELECT c.id,
                       c.user_id,
                       c.title,
                       c.description,
                       c.created_at,
                       c.updated_at,
                       COUNT(ci.work_id)::INTEGER AS item_count
                  FROM collections AS c
                  LEFT JOIN collection_items AS ci ON ci.collection_id = c.id
                 WHERE c.user_id = %s
                 GROUP BY c.id
                 ORDER BY c.created_at DESC, c.id DESC;
                """,
                (target_user_id,),
            )
            collections = cur.fetchall()

    return {
        "user": user,
        "social": social,
        "statuses": statuses,
        "reviews": reviews,
        "collections": collections,
    }


@router.get("/api/me/records")
def get_my_records(current_user: dict = Depends(require_current_user)):
    return _build_user_profile(current_user["id"], current_user["id"])


@router.get("/api/users/{user_id}/profile")
def get_user_profile(user_id: int, request: Request):
    viewer = get_optional_current_user(request)
    return _build_user_profile(user_id, viewer["id"] if viewer else None)


@router.get("/api/users")
def list_active_users(
    request: Request,
    limit: int = Query(default=24, ge=1, le=100),
):
    """列出社区活跃用户（优先展示注册用户与评价较多的评论者，方便互相关注与演示动态流）。"""
    viewer = get_optional_current_user(request)
    viewer_id = viewer["id"] if viewer else None

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT u.id,
                       u.username,
                       u.nickname,
                       u.is_seed_user,
                       u.created_at,
                       COUNT(DISTINCT r.work_id)::INTEGER AS review_count,
                       (SELECT COUNT(*)::INTEGER FROM user_follows AS uf WHERE uf.following_id = u.id) AS followers_count,
                       CASE
                           WHEN %s::BIGINT IS NULL THEN FALSE
                           ELSE EXISTS (
                               SELECT 1 FROM user_follows AS uf2
                                WHERE uf2.follower_id = %s AND uf2.following_id = u.id
                           )
                       END AS is_following
                  FROM users AS u
                  LEFT JOIN ratings AS r ON r.user_id = u.id
                 GROUP BY u.id
                 ORDER BY u.is_seed_user ASC, COUNT(DISTINCT r.work_id) DESC, u.id ASC
                 LIMIT %s;
                """,
                (viewer_id, viewer_id, limit),
            )
            items = cur.fetchall()
    return {"items": items}
