"""
作品状态标记、星级评分、短评（先评星后短评）及短评点赞路由模块。
严格对应《设计决策记录.md》：
  - 2.3：状态独立（评分默认不自动覆盖状态，仅用户主动勾选 mark_done 时同步标记 done）；
  - 2.3：允许仅打分无短评；发表短评须依托 ratings 复合外键；删除评分级联删除短评与点赞；单独删除短评保留评分；
  - 3.1.7：编辑正文/评分显式更新 updated_at = NOW()，获赞与获评回写绝不污染 updated_at（对应 T20）；
  - 3.5.4：全部操作者 user_id 取自服务端会话；精确区分 404（不存在/0 行未命中，T15）与 403（非本人资源，T16）。
"""

from fastapi import APIRouter, Depends, HTTPException

from app.auth import require_current_user
from app.db import run_db_transaction
from app.schemas import (
    CommentUpsertRequest,
    RatingCreateRequest,
    RatingUpdateRequest,
    StatusUpsertRequest,
)

router = APIRouter(tags=["状态、评分、短评与点赞"])


# ============================================================================
# 1. 作品状态标记（wish / doing / done，与评分完全独立）
# ============================================================================

@router.put("/api/works/{work_id}/status")
def upsert_work_status(
    work_id: int,
    body: StatusUpsertRequest,
    current_user: dict = Depends(require_current_user),
):
    uid = current_user["id"]

    def _op(cur):
        cur.execute(
            """
            INSERT INTO user_work_statuses (user_id, work_id, status, updated_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (user_id, work_id) DO UPDATE
               SET status     = EXCLUDED.status,
                   updated_at = NOW()
            RETURNING user_id, work_id, status, updated_at;
            """,
            (uid, work_id, body.status),
        )
        return cur.fetchone()

    row = run_db_transaction(_op)
    return {"status_record": row}


@router.delete("/api/works/{work_id}/status")
def delete_work_status(
    work_id: int,
    current_user: dict = Depends(require_current_user),
):
    uid = current_user["id"]

    def _op(cur):
        cur.execute(
            "DELETE FROM user_work_statuses WHERE user_id = %s AND work_id = %s;",
            (uid, work_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(
                status_code=404,
                detail={"message": "尚未对该作品标记状态或目标作品不存在"},
            )
        return {"message": "已取消作品状态标记"}

    return run_db_transaction(_op)


# ============================================================================
# 2. 星级评分（1~5 星整数，支持同事务联合提交短评与可选状态勾选）
# ============================================================================

@router.post("/api/works/{work_id}/ratings", status_code=201)
def create_rating(
    work_id: int,
    body: RatingCreateRequest,
    current_user: dict = Depends(require_current_user),
):
    uid = current_user["id"]

    def _op(cur):
        cur.execute(
            """
            INSERT INTO ratings (user_id, work_id, rating)
            VALUES (%s, %s, %s)
            RETURNING user_id, work_id, rating, created_at, updated_at;
            """,
            (uid, work_id, body.rating),
        )
        rating_row = cur.fetchone()

        comment_row = None
        if body.comment is not None:
            cur.execute(
                """
                INSERT INTO short_comments (user_id, work_id, content)
                VALUES (%s, %s, %s)
                RETURNING id, user_id, work_id, content, like_count, created_at, updated_at;
                """,
                (uid, work_id, body.comment),
            )
            comment_row = cur.fetchone()

        status_row = None
        if body.mark_done:
            cur.execute(
                """
                INSERT INTO user_work_statuses (user_id, work_id, status, updated_at)
                VALUES (%s, %s, 'done', NOW())
                ON CONFLICT (user_id, work_id) DO UPDATE
                   SET status     = 'done',
                       updated_at = NOW()
                RETURNING user_id, work_id, status, updated_at;
                """,
                (uid, work_id),
            )
            status_row = cur.fetchone()

        return {
            "rating": rating_row,
            "comment": comment_row,
            "status_record": status_row,
        }

    return run_db_transaction(_op)


@router.put("/api/works/{work_id}/ratings")
def update_rating(
    work_id: int,
    body: RatingUpdateRequest,
    current_user: dict = Depends(require_current_user),
):
    uid = current_user["id"]

    def _op(cur):
        cur.execute(
            """
            UPDATE ratings
               SET rating     = %s,
                   updated_at = NOW()
             WHERE user_id = %s
               AND work_id = %s
            RETURNING user_id, work_id, rating, created_at, updated_at;
            """,
            (body.rating, uid, work_id),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(
                status_code=404,
                detail={"message": "您尚未对该作品发表过评分，无法修改"},
            )
        return {"rating": row}

    return run_db_transaction(_op)


@router.delete("/api/works/{work_id}/ratings")
def delete_rating(
    work_id: int,
    current_user: dict = Depends(require_current_user),
):
    uid = current_user["id"]

    def _op(cur):
        cur.execute(
            "DELETE FROM ratings WHERE user_id = %s AND work_id = %s;",
            (uid, work_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(
                status_code=404,
                detail={"message": "您尚未对该作品发表过评分，无法删除"},
            )
        return {"message": "评分已删除（如有从属短评及点赞已自动级联清理）"}

    return run_db_transaction(_op)


# ============================================================================
# 3. 短评（必须先有星级评分；支持单独新增、编辑正文与单独删除）
# ============================================================================

@router.post("/api/works/{work_id}/comments", status_code=201)
def create_short_comment(
    work_id: int,
    body: CommentUpsertRequest,
    current_user: dict = Depends(require_current_user),
):
    uid = current_user["id"]

    def _op(cur):
        # 先检查作品是否存在，以便准确区分 404（作品不存在）与 409（未先评星，由复合外键拦截）
        cur.execute("SELECT 1 FROM works WHERE id = %s;", (work_id,))
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail={"message": "目标作品不存在"})

        cur.execute(
            """
            INSERT INTO short_comments (user_id, work_id, content)
            VALUES (%s, %s, %s)
            RETURNING id, user_id, work_id, content, like_count, created_at, updated_at;
            """,
            (uid, work_id, body.content),
        )
        return {"comment": cur.fetchone()}

    return run_db_transaction(_op)


@router.put("/api/comments/{comment_id}")
def update_short_comment(
    comment_id: int,
    body: CommentUpsertRequest,
    current_user: dict = Depends(require_current_user),
):
    uid = current_user["id"]

    def _op(cur):
        cur.execute("SELECT id, user_id FROM short_comments WHERE id = %s;", (comment_id,))
        existing = cur.fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail={"message": "目标短评不存在"})
        if existing["user_id"] != uid:
            raise HTTPException(status_code=403, detail={"message": "无权修改他人发表的短评"})

        cur.execute(
            """
            UPDATE short_comments
               SET content    = %s,
                   updated_at = NOW()
             WHERE id = %s
               AND user_id = %s
            RETURNING id, user_id, work_id, content, like_count, created_at, updated_at;
            """,
            (body.content, comment_id, uid),
        )
        updated = cur.fetchone()
        if not updated:
            raise HTTPException(status_code=404, detail={"message": "目标短评不存在"})
        return {"comment": updated}

    return run_db_transaction(_op)


@router.delete("/api/comments/{comment_id}")
def delete_short_comment(
    comment_id: int,
    current_user: dict = Depends(require_current_user),
):
    uid = current_user["id"]

    def _op(cur):
        cur.execute("SELECT id, user_id FROM short_comments WHERE id = %s;", (comment_id,))
        existing = cur.fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail={"message": "目标短评不存在"})
        if existing["user_id"] != uid:
            raise HTTPException(status_code=403, detail={"message": "无权删除他人发表的短评"})

        cur.execute("DELETE FROM short_comments WHERE id = %s AND user_id = %s;", (comment_id, uid))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail={"message": "目标短评不存在"})
        return {"message": "短评已删除（您的星级评分仍然保留）"}

    return run_db_transaction(_op)


# ============================================================================
# 4. 短评点赞（禁重赞由复合主键保障，禁自赞由数据库触发器与后端共同保障）
# ============================================================================

@router.post("/api/comments/{comment_id}/likes", status_code=201)
def like_short_comment(
    comment_id: int,
    current_user: dict = Depends(require_current_user),
):
    uid = current_user["id"]

    def _op(cur):
        cur.execute(
            """
            INSERT INTO comment_likes (comment_id, user_id)
            VALUES (%s, %s);
            """,
            (comment_id, uid),
        )
        cur.execute("SELECT id, like_count FROM short_comments WHERE id = %s;", (comment_id,))
        sc = cur.fetchone()
        return {"comment_id": comment_id, "like_count": sc["like_count"] if sc else 0}

    return run_db_transaction(_op)


@router.delete("/api/comments/{comment_id}/likes")
def unlike_short_comment(
    comment_id: int,
    current_user: dict = Depends(require_current_user),
):
    uid = current_user["id"]

    def _op(cur):
        cur.execute(
            "DELETE FROM comment_likes WHERE comment_id = %s AND user_id = %s;",
            (comment_id, uid),
        )
        if cur.rowcount == 0:
            raise HTTPException(
                status_code=404,
                detail={"message": "您尚未给该条短评点赞或短评不存在"},
            )
        cur.execute("SELECT id, like_count FROM short_comments WHERE id = %s;", (comment_id,))
        sc = cur.fetchone()
        return {"comment_id": comment_id, "like_count": sc["like_count"] if sc else 0}

    return run_db_transaction(_op)
