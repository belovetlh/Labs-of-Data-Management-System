"""
作品浏览、关键词模糊搜索、分类/标签筛选、高分榜单与一致性单语句快照详情路由模块。
严格对应《设计决策记录.md》1.3.2（白名单防注入）、3.3.3（P3 方案 A 单条 SQL 统计快照）、3.3.4（P9 榜单口径）。
"""

from typing import Literal, Optional
from fastapi import APIRouter, HTTPException, Query, Request

from app.auth import get_optional_current_user
from app.db import get_conn
from app.schemas import normalize_optional_str

router = APIRouter(tags=["作品检索与榜单"])

# 严格服务端固定白名单字典映射 ORDER BY 子句（杜绝动态标识符 SQL 注入，回应 C-1）
SORT_SQL_WHITELIST: dict[tuple[str, str], str] = {
    ("site_rating", "desc"): "w.site_avg_rating DESC NULLS LAST, w.site_rating_count DESC, w.id ASC",
    ("site_rating", "asc"): "w.site_avg_rating ASC NULLS LAST, w.site_rating_count ASC, w.id ASC",
    ("douban_rating", "desc"): "w.douban_rating DESC, w.douban_rating_count DESC, w.id ASC",
    ("douban_rating", "asc"): "w.douban_rating ASC, w.douban_rating_count ASC, w.id ASC",
    ("release_year", "desc"): "w.release_year DESC, w.id DESC",
    ("release_year", "asc"): "w.release_year ASC, w.id ASC",
    ("rating_count", "desc"): "w.site_rating_count DESC, w.site_avg_rating DESC NULLS LAST, w.id ASC",
    ("rating_count", "asc"): "w.site_rating_count ASC, w.site_avg_rating ASC NULLS LAST, w.id ASC",
    ("title", "asc"): "w.title ASC, w.id ASC",
    ("title", "desc"): "w.title DESC, w.id DESC",
}


def escape_like_pattern(raw: str) -> str:
    escaped = raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _attach_creators_and_tags(cur, works: list[dict]) -> list[dict]:
    if not works:
        return works
    work_ids = [w["id"] for w in works]

    cur.execute(
        """
        SELECT wc.work_id, wc.role, wc.display_order, cr.id AS creator_id, cr.name
          FROM work_creators AS wc
          JOIN creators AS cr ON cr.id = wc.creator_id
         WHERE wc.work_id = ANY(%s)
         ORDER BY wc.work_id ASC, wc.role ASC, wc.display_order ASC;
        """,
        (work_ids,),
    )
    creators_by_work: dict[int, list[dict]] = {wid: [] for wid in work_ids}
    for row in cur.fetchall():
        creators_by_work[row["work_id"]].append(row)

    cur.execute(
        """
        SELECT wt.work_id, t.id AS tag_id, t.name
          FROM work_tags AS wt
          JOIN tags AS t ON t.id = wt.tag_id
         WHERE wt.work_id = ANY(%s)
         ORDER BY wt.work_id ASC, t.id ASC;
        """,
        (work_ids,),
    )
    tags_by_work: dict[int, list[str]] = {wid: [] for wid in work_ids}
    for row in cur.fetchall():
        tags_by_work[row["work_id"]].append(row["name"])

    for w in works:
        if w.get("site_avg_rating") is not None:
            w["site_avg_rating"] = float(w["site_avg_rating"])
        if w.get("douban_rating") is not None:
            w["douban_rating"] = float(w["douban_rating"])
        w["creators"] = creators_by_work.get(w["id"], [])
        w["tags"] = tags_by_work.get(w["id"], [])
    return works


@router.get("/api/tags")
def list_tags(category: Optional[Literal["movie", "book", "music"]] = None):
    with get_conn() as conn:
        with conn.cursor() as cur:
            if category:
                cur.execute(
                    """
                    SELECT t.id, t.name, COUNT(wt.work_id)::INTEGER AS work_count
                      FROM tags AS t
                      JOIN work_tags AS wt ON wt.tag_id = t.id
                      JOIN works AS w ON w.id = wt.work_id
                     WHERE w.category = %s
                     GROUP BY t.id, t.name
                     ORDER BY work_count DESC, t.name ASC;
                    """,
                    (category,),
                )
            else:
                cur.execute(
                    """
                    SELECT t.id, t.name, COUNT(wt.work_id)::INTEGER AS work_count
                      FROM tags AS t
                      JOIN work_tags AS wt ON wt.tag_id = t.id
                     GROUP BY t.id, t.name
                     ORDER BY work_count DESC, t.name ASC;
                    """
                )
            return {"items": cur.fetchall()}


@router.get("/api/works")
def list_works(
    category: Optional[Literal["movie", "book", "music"]] = None,
    tag: Optional[str] = None,
    q: Optional[str] = None,
    sort: Literal["site_rating", "douban_rating", "release_year", "rating_count", "title"] = "site_rating",
    order: Literal["asc", "desc"] = "desc",
    page: int = Query(default=1, ge=1, le=500),
    page_size: int = Query(default=18, ge=1, le=100),
):
    order_clause = SORT_SQL_WHITELIST.get((sort, order))
    if not order_clause:
        raise HTTPException(status_code=400, detail={"message": "不支持的排序参数"})

    where_clauses: list[str] = []
    params: list = []

    if category:
        where_clauses.append("w.category = %s")
        params.append(category)

    clean_tag = normalize_optional_str(tag)
    if clean_tag:
        where_clauses.append(
            """
            EXISTS (
                SELECT 1
                  FROM work_tags AS wt
                  JOIN tags AS t ON t.id = wt.tag_id
                 WHERE wt.work_id = w.id
                   AND t.name = %s
            )
            """
        )
        params.append(clean_tag)

    clean_q = normalize_optional_str(q)
    if clean_q:
        like_pat = escape_like_pattern(clean_q)
        where_clauses.append(
            "(w.title ILIKE %s ESCAPE '\\' OR w.alt_title ILIKE %s ESCAPE '\\')"
        )
        params.extend([like_pat, like_pat])

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
    offset = (page - 1) * page_size

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*)::INTEGER AS total FROM works AS w {where_sql};", params)
            total = cur.fetchone()["total"]

            cur.execute(
                f"""
                SELECT w.id,
                       w.category,
                       w.douban_subject_id,
                       w.title,
                       w.alt_title,
                       w.release_year,
                       w.release_date_text,
                       w.cover_url,
                       CASE
                           WHEN char_length(w.summary) > 140 THEN LEFT(w.summary, 140) || '...'
                           ELSE w.summary
                       END AS summary_snippet,
                       w.douban_rating,
                       w.douban_rating_count,
                       w.site_rating_count,
                       w.site_avg_rating
                  FROM works AS w
                  {where_sql}
                 ORDER BY {order_clause}
                 LIMIT %s OFFSET %s;
                """,
                [*params, page_size, offset],
            )
            items = _attach_creators_and_tags(cur, cur.fetchall())

    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": items,
    }


@router.get("/api/works/leaderboard")
def get_top_rated_leaderboard(
    category: Optional[Literal["movie", "book", "music"]] = None,
    limit: int = Query(default=20, ge=1, le=60),
):
    """
    站内高分榜单（严格遵循 3.3.4 / P9 选项 1）：
      - 固定过滤 site_rating_count > 0（无站内评分作品不进高分榜，精准命中 idx_works_top_rated 部分索引）；
      - 按已舍入存储的两位小数 site_avg_rating DESC、site_rating_count DESC、id ASC 稳定排序。
    """
    params: list = []
    cat_clause = ""
    if category:
        cat_clause = "AND w.category = %s"
        params.append(category)
    params.append(limit)

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT w.id,
                       w.category,
                       w.douban_subject_id,
                       w.title,
                       w.alt_title,
                       w.release_year,
                       w.cover_url,
                       w.douban_rating,
                       w.douban_rating_count,
                       w.site_rating_count,
                       w.site_avg_rating
                  FROM works AS w
                 WHERE w.site_rating_count > 0
                   {cat_clause}
                 ORDER BY w.site_avg_rating DESC, w.site_rating_count DESC, w.id ASC
                 LIMIT %s;
                """,
                params,
            )
            items = _attach_creators_and_tags(cur, cur.fetchall())
            for rank, item in enumerate(items, start=1):
                item["rank"] = rank

    return {"items": items}


@router.get("/api/works/{work_id}")
def get_work_detail(work_id: int, request: Request):
    """
    单个作品详情页查询（严格落实 3.3.3 / P3 方案 A 单条 SQL 快照读取，满足 T14）：
      - 在单条 SELECT 中同时读取 works 统计列与独立预聚合的 1~5 星人数分布子查询；
      - 共享同一语句快照，确保并发评分期间 sum(1..5 星人数) 恒等于 site_rating_count；
      - 标签、创作者与短评列表分语句独立读取，杜绝多表混连扇出重复计数。
    """
    viewer = get_optional_current_user(request)
    viewer_id = viewer["id"] if viewer else None

    with get_conn() as conn:
        with conn.cursor() as cur:
            # P3 方案 A：单条 SQL 共享同一语句快照读取作品主表与五星人数分布
            cur.execute(
                """
                SELECT w.id,
                       w.category,
                       w.douban_subject_id,
                       w.title,
                       w.alt_title,
                       w.release_year,
                       w.release_date_text,
                       w.cover_url,
                       w.summary,
                       w.douban_rating,
                       w.douban_rating_count,
                       w.site_rating_count,
                       w.site_avg_rating,
                       w.created_at,
                       w.updated_at,
                       COALESCE(dist.star_1, 0) AS star_1,
                       COALESCE(dist.star_2, 0) AS star_2,
                       COALESCE(dist.star_3, 0) AS star_3,
                       COALESCE(dist.star_4, 0) AS star_4,
                       COALESCE(dist.star_5, 0) AS star_5
                  FROM works AS w
                  LEFT JOIN (
                      SELECT work_id,
                             COUNT(*) FILTER (WHERE rating = 1)::INTEGER AS star_1,
                             COUNT(*) FILTER (WHERE rating = 2)::INTEGER AS star_2,
                             COUNT(*) FILTER (WHERE rating = 3)::INTEGER AS star_3,
                             COUNT(*) FILTER (WHERE rating = 4)::INTEGER AS star_4,
                             COUNT(*) FILTER (WHERE rating = 5)::INTEGER AS star_5
                        FROM ratings
                       WHERE work_id = %s
                       GROUP BY work_id
                  ) AS dist ON dist.work_id = w.id
                 WHERE w.id = %s;
                """,
                (work_id, work_id),
            )
            work = cur.fetchone()
            if not work:
                raise HTTPException(status_code=404, detail={"message": "作品不存在"})

            rating_distribution = {
                "1": work.pop("star_1"),
                "2": work.pop("star_2"),
                "3": work.pop("star_3"),
                "4": work.pop("star_4"),
                "5": work.pop("star_5"),
            }
            work["site_avg_rating"] = float(work["site_avg_rating"]) if work["site_avg_rating"] is not None else None
            work["douban_rating"] = float(work["douban_rating"])

            # 按 category 连接对应的唯一 1:1 详情子表
            cat = work["category"]
            if cat == "movie":
                cur.execute(
                    "SELECT region, language, duration_text, duration_minutes FROM movie_details WHERE work_id = %s;",
                    (work_id,),
                )
            elif cat == "book":
                cur.execute(
                    "SELECT publisher, isbn, pages, binding FROM book_details WHERE work_id = %s;",
                    (work_id,),
                )
            else:
                cur.execute(
                    "SELECT genre, album_type, medium, publisher FROM music_details WHERE work_id = %s;",
                    (work_id,),
                )
            details = cur.fetchone() or {}

            # 创作者列表（按角色与 display_order 排序）
            cur.execute(
                """
                SELECT cr.id AS creator_id,
                       cr.name,
                       cr.external_ref,
                       cr.disambiguation_note,
                       wc.role,
                       wc.display_order
                  FROM work_creators AS wc
                  JOIN creators AS cr ON cr.id = wc.creator_id
                 WHERE wc.work_id = %s
                 ORDER BY CASE wc.role
                              WHEN 'director'   THEN 1
                              WHEN 'author'     THEN 1
                              WHEN 'performer'  THEN 1
                              WHEN 'translator' THEN 2
                              WHEN 'actor'      THEN 3
                              ELSE 9
                          END ASC,
                          wc.display_order ASC;
                """,
                (work_id,),
            )
            creators = cur.fetchall()

            # 关联标签列表
            cur.execute(
                """
                SELECT t.id, t.name
                  FROM work_tags AS wt
                  JOIN tags AS t ON t.id = wt.tag_id
                 WHERE wt.work_id = %s
                 ORDER BY t.id ASC;
                """,
                (work_id,),
            )
            tags = cur.fetchall()

            # 短评列表（关联 ratings 展示评论者星级，利用 idx_short_comments_work_created_at）
            cur.execute(
                """
                SELECT sc.id,
                       sc.user_id,
                       u.username,
                       u.nickname,
                       u.is_seed_user,
                       r.rating,
                       sc.content,
                       sc.like_count,
                       sc.created_at,
                       sc.updated_at,
                       CASE
                           WHEN %s::BIGINT IS NULL THEN FALSE
                           ELSE EXISTS (
                               SELECT 1 FROM comment_likes AS cl
                                WHERE cl.comment_id = sc.id AND cl.user_id = %s
                           )
                       END AS liked_by_me
                  FROM short_comments AS sc
                  JOIN ratings AS r
                    ON r.user_id = sc.user_id AND r.work_id = sc.work_id
                  JOIN users AS u
                    ON u.id = sc.user_id
                 WHERE sc.work_id = %s
                 ORDER BY sc.created_at DESC, sc.id DESC;
                """,
                (viewer_id, viewer_id, work_id),
            )
            comments = cur.fetchall()

            my_interaction = None
            if viewer_id is not None:
                cur.execute(
                    "SELECT status, updated_at FROM user_work_statuses WHERE user_id = %s AND work_id = %s;",
                    (viewer_id, work_id),
                )
                my_status = cur.fetchone()
                cur.execute(
                    "SELECT rating, created_at, updated_at FROM ratings WHERE user_id = %s AND work_id = %s;",
                    (viewer_id, work_id),
                )
                my_rating = cur.fetchone()
                cur.execute(
                    "SELECT id, content, like_count, created_at, updated_at FROM short_comments WHERE user_id = %s AND work_id = %s;",
                    (viewer_id, work_id),
                )
                my_comment = cur.fetchone()
                my_interaction = {
                    "status": my_status["status"] if my_status else None,
                    "rating": my_rating["rating"] if my_rating else None,
                    "comment": my_comment,
                }

    return {
        "work": work,
        "details": details,
        "rating_distribution": rating_distribution,
        "creators": creators,
        "tags": tags,
        "comments": comments,
        "my_interaction": my_interaction,
    }
