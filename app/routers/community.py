"""
豆列（片单/书单/歌单）、用户关注与关注动态流路由模块。
严格对应《设计决策记录.md》2.4、3.1.7 及 3.5.4：
  - 豆列支持跨品类作品收录与选填推荐语；增删改条目同事务刷新 collections.updated_at；
  - 严格区分 404（豆列/条目不存在）与 403（操作他人豆列）；
  - 关注防重（复合 PK）、防关注自己（CHECK）；
  - 关注动态按 GREATEST(r.created_at, COALESCE(sc.created_at, r.created_at)) DESC, r.work_id DESC, r.user_id DESC 实时查询。
"""

from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query

from app.auth import require_current_user
from app.db import get_conn, run_db_transaction
from app.schemas import (
    CollectionCreateRequest,
    CollectionItemAddRequest,
    CollectionItemUpdateRequest,
    CollectionUpdateRequest,
)

router = APIRouter(tags=["豆列、用户关注与动态"])


def _verify_collection_owner(cur, collection_id: int, current_uid: int) -> dict:
    cur.execute(
        "SELECT id, user_id, title, description FROM collections WHERE id = %s;",
        (collection_id,),
    )
    col = cur.fetchone()
    if not col:
        raise HTTPException(status_code=404, detail={"message": "目标豆列不存在"})
    if col["user_id"] != current_uid:
        raise HTTPException(status_code=403, detail={"message": "无权修改或删除他人创建的豆列"})
    return col


# ============================================================================
# 1. 豆列（片单 / 书单 / 歌单）管理
# ============================================================================

@router.get("/api/collections")
def list_collections(
    user_id: Optional[int] = None,
    limit: int = Query(default=30, ge=1, le=100),
):
    params: list = []
    where_sql = ""
    if user_id is not None:
        where_sql = "WHERE c.user_id = %s"
        params.append(user_id)
    params.append(limit)

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT c.id,
                       c.user_id,
                       u.username,
                       u.nickname,
                       c.title,
                       c.description,
                       c.created_at,
                       c.updated_at,
                       COUNT(ci.work_id)::INTEGER AS item_count
                  FROM collections AS c
                  JOIN users AS u ON u.id = c.user_id
                  LEFT JOIN collection_items AS ci ON ci.collection_id = c.id
                  {where_sql}
                 GROUP BY c.id, u.username, u.nickname
                 ORDER BY c.updated_at DESC, c.id DESC
                 LIMIT %s;
                """,
                params,
            )
            return {"items": cur.fetchall()}


@router.post("/api/collections", status_code=201)
def create_collection(
    body: CollectionCreateRequest,
    current_user: dict = Depends(require_current_user),
):
    uid = current_user["id"]

    def _op(cur):
        cur.execute(
            """
            INSERT INTO collections (user_id, title, description)
            VALUES (%s, %s, %s)
            RETURNING id, user_id, title, description, created_at, updated_at;
            """,
            (uid, body.title, body.description),
        )
        col = cur.fetchone()
        for item in body.initial_items:
            cur.execute(
                """
                INSERT INTO collection_items (collection_id, work_id, recommendation)
                VALUES (%s, %s, %s);
                """,
                (col["id"], item.work_id, item.recommendation),
            )
        return {"collection": col}

    return run_db_transaction(_op)


@router.get("/api/collections/{collection_id}")
def get_collection_detail(collection_id: int):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT c.id,
                       c.user_id,
                       u.username,
                       u.nickname,
                       c.title,
                       c.description,
                       c.created_at,
                       c.updated_at
                  FROM collections AS c
                  JOIN users AS u ON u.id = c.user_id
                 WHERE c.id = %s;
                """,
                (collection_id,),
            )
            col = cur.fetchone()
            if not col:
                raise HTTPException(status_code=404, detail={"message": "豆列不存在"})

            cur.execute(
                """
                SELECT ci.work_id,
                       ci.recommendation,
                       ci.added_at,
                       w.category,
                       w.title,
                       w.alt_title,
                       w.release_year,
                       w.cover_url,
                       w.site_avg_rating::FLOAT AS site_avg_rating,
                       w.site_rating_count,
                       w.douban_rating::FLOAT AS douban_rating
                  FROM collection_items AS ci
                  JOIN works AS w ON w.id = ci.work_id
                 WHERE ci.collection_id = %s
                 ORDER BY ci.added_at DESC, ci.work_id DESC;
                """,
                (collection_id,),
            )
            items = cur.fetchall()

    return {"collection": col, "items": items}


@router.put("/api/collections/{collection_id}")
def update_collection(
    collection_id: int,
    body: CollectionUpdateRequest,
    current_user: dict = Depends(require_current_user),
):
    uid = current_user["id"]

    def _op(cur):
        _verify_collection_owner(cur, collection_id, uid)
        cur.execute(
            """
            UPDATE collections
               SET title       = %s,
                   description = %s,
                   updated_at  = NOW()
             WHERE id = %s
               AND user_id = %s
            RETURNING id, user_id, title, description, created_at, updated_at;
            """,
            (body.title, body.description, collection_id, uid),
        )
        updated = cur.fetchone()
        if not updated:
            raise HTTPException(status_code=404, detail={"message": "目标豆列不存在"})
        return {"collection": updated}

    return run_db_transaction(_op)


@router.delete("/api/collections/{collection_id}")
def delete_collection(
    collection_id: int,
    current_user: dict = Depends(require_current_user),
):
    uid = current_user["id"]

    def _op(cur):
        _verify_collection_owner(cur, collection_id, uid)
        cur.execute("DELETE FROM collections WHERE id = %s AND user_id = %s;", (collection_id, uid))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail={"message": "目标豆列不存在"})
        return {"message": "豆列及其全部收录条目已删除"}

    return run_db_transaction(_op)


@router.post("/api/collections/{collection_id}/items", status_code=201)
def add_collection_item(
    collection_id: int,
    body: CollectionItemAddRequest,
    current_user: dict = Depends(require_current_user),
):
    uid = current_user["id"]

    def _op(cur):
        _verify_collection_owner(cur, collection_id, uid)
        cur.execute(
            """
            INSERT INTO collection_items (collection_id, work_id, recommendation)
            VALUES (%s, %s, %s)
            RETURNING collection_id, work_id, recommendation, added_at;
            """,
            (collection_id, body.work_id, body.recommendation),
        )
        item = cur.fetchone()
        cur.execute("UPDATE collections SET updated_at = NOW() WHERE id = %s;", (collection_id,))
        return {"item": item}

    return run_db_transaction(_op)


@router.put("/api/collections/{collection_id}/items/{work_id}")
def update_collection_item(
    collection_id: int,
    work_id: int,
    body: CollectionItemUpdateRequest,
    current_user: dict = Depends(require_current_user),
):
    uid = current_user["id"]

    def _op(cur):
        _verify_collection_owner(cur, collection_id, uid)
        cur.execute(
            """
            UPDATE collection_items
               SET recommendation = %s
             WHERE collection_id = %s
               AND work_id = %s
            RETURNING collection_id, work_id, recommendation, added_at;
            """,
            (body.recommendation, collection_id, work_id),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"message": "该作品未收录在此豆列中"})
        cur.execute("UPDATE collections SET updated_at = NOW() WHERE id = %s;", (collection_id,))
        return {"item": row}

    return run_db_transaction(_op)


@router.delete("/api/collections/{collection_id}/items/{work_id}")
def remove_collection_item(
    collection_id: int,
    work_id: int,
    current_user: dict = Depends(require_current_user),
):
    uid = current_user["id"]

    def _op(cur):
        _verify_collection_owner(cur, collection_id, uid)
        cur.execute(
            "DELETE FROM collection_items WHERE collection_id = %s AND work_id = %s;",
            (collection_id, work_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail={"message": "该作品未收录在此豆列中"})
        cur.execute("UPDATE collections SET updated_at = NOW() WHERE id = %s;", (collection_id,))
        return {"message": "已从豆列中移除该作品"}

    return run_db_transaction(_op)


# ============================================================================
# 2. 用户关注（有向自关联）与关注动态流
# ============================================================================

@router.post("/api/users/{target_user_id}/follow", status_code=201)
def follow_user(
    target_user_id: int,
    current_user: dict = Depends(require_current_user),
):
    uid = current_user["id"]

    def _op(cur):
        cur.execute(
            """
            INSERT INTO user_follows (follower_id, following_id)
            VALUES (%s, %s)
            RETURNING follower_id, following_id, created_at;
            """,
            (uid, target_user_id),
        )
        return {"follow": cur.fetchone()}

    return run_db_transaction(_op)


@router.delete("/api/users/{target_user_id}/follow")
def unfollow_user(
    target_user_id: int,
    current_user: dict = Depends(require_current_user),
):
    uid = current_user["id"]

    def _op(cur):
        cur.execute(
            "DELETE FROM user_follows WHERE follower_id = %s AND following_id = %s;",
            (uid, target_user_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail={"message": "您尚未关注该用户"})
        return {"message": "已取消关注"}

    return run_db_transaction(_op)


@router.get("/api/users/{user_id}/following")
def list_following(user_id: int):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM users WHERE id = %s;", (user_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail={"message": "用户不存在"})

            cur.execute(
                """
                SELECT u.id,
                       u.username,
                       u.nickname,
                       u.is_seed_user,
                       uf.created_at AS followed_at
                  FROM user_follows AS uf
                  JOIN users AS u ON u.id = uf.following_id
                 WHERE uf.follower_id = %s
                 ORDER BY uf.created_at DESC, u.id ASC;
                """,
                (user_id,),
            )
            return {"items": cur.fetchall()}


@router.get("/api/users/{user_id}/followers")
def list_followers(user_id: int):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM users WHERE id = %s;", (user_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail={"message": "用户不存在"})

            cur.execute(
                """
                SELECT u.id,
                       u.username,
                       u.nickname,
                       u.is_seed_user,
                       uf.created_at AS followed_at
                  FROM user_follows AS uf
                  JOIN users AS u ON u.id = uf.follower_id
                 WHERE uf.following_id = %s
                 ORDER BY uf.created_at DESC, u.id ASC;
                """,
                (user_id,),
            )
            return {"items": cur.fetchall()}


@router.get("/api/feed")
def get_following_feed(
    current_user: dict = Depends(require_current_user),
    page: int = Query(default=1, ge=1, le=200),
    page_size: int = Query(default=20, ge=1, le=100),
):
    """
    查看所关注用户最近发表的评分与短评动态（严格遵循 2.4 / P8 与 3.5.4 确定性排序）：
      - 按 GREATEST(r.created_at, COALESCE(sc.created_at, r.created_at)) DESC, r.work_id DESC, r.user_id DESC 排序；
      - 补写短评会以新发表时间浮现，单纯编辑修改错别字（updated_at）不会把旧动态刷到最前；
      - 单独删除短评后评分动态仍保留，删除评分后整条动态消失。
    """
    uid = current_user["id"]
    offset = (page - 1) * page_size

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*)::INTEGER AS total
                  FROM user_follows AS uf
                  JOIN ratings AS r ON r.user_id = uf.following_id
                 WHERE uf.follower_id = %s;
                """,
                (uid,),
            )
            total = cur.fetchone()["total"]

            cur.execute(
                """
                SELECT r.user_id,
                       u.username,
                       u.nickname,
                       u.is_seed_user,
                       r.work_id,
                       w.category,
                       w.title AS work_title,
                       w.release_year,
                       w.cover_url,
                       r.rating,
                       r.created_at AS rating_created_at,
                       sc.id AS comment_id,
                       sc.content AS comment_content,
                       sc.like_count,
                       sc.created_at AS comment_created_at,
                       GREATEST(r.created_at, COALESCE(sc.created_at, r.created_at)) AS activity_at
                  FROM user_follows AS uf
                  JOIN ratings AS r
                    ON r.user_id = uf.following_id
                  JOIN users AS u
                    ON u.id = r.user_id
                  JOIN works AS w
                    ON w.id = r.work_id
                  LEFT JOIN short_comments AS sc
                    ON sc.user_id = r.user_id AND sc.work_id = r.work_id
                 WHERE uf.follower_id = %s
                 ORDER BY GREATEST(r.created_at, COALESCE(sc.created_at, r.created_at)) DESC,
                          r.work_id DESC,
                          r.user_id DESC
                 LIMIT %s OFFSET %s;
                """,
                (uid, page_size, offset),
            )
            items = cur.fetchall()

    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": items,
    }
