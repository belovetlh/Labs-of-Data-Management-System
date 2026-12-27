"""
离线种子数据单一顶层事务幂等导入与提交前全量核验脚本（scripts/import_seed.py）。

严格遵循《设计决策记录.md》3.5 全部规范：
  1. 单一顶层事务原子性（3.5.1 / P4）：
     - 开启 with conn.transaction(): 前严格断言连接处于 IDLE 非事务态，防止退化为局部 SAVEPOINT；
     - 全部实体关联写入 + 末尾完备性体检 + 附录 A 统计零差异对账均在同一顶层事务内完成，任一失败整批回滚。
  2. 无外部编号创作者按精确署名槽位找回（3.5.2 / P10）：
     - 单进程串行导入，内存维护 local_creator_key -> creator_id；
     - 对 external_ref IS NULL 的创作者，首次遇到 local_creator_key 时按 (work_id, role, display_order) 槽位反查复用；
       若槽位既有记录姓名或 external_ref 属性不符，立即抛出歧义异常回滚，绝不静默误合；
     - local_creator_key 仅在导入内存中使用，绝不写入数据库 creators.external_ref 列。
  3. 同文件重复导入 100% 幂等且保护普通用户业务数据（3.5.3 / P11）：
     - 冲突未更新不返回行时按唯一键二次查回 ID；
     - 绝不覆盖或重置 works.site_rating_count / site_avg_rating / updated_at 及 short_comments.like_count；
     - 绝不触碰 is_seed_user = FALSE 的普通注册用户及其评分、短评、点赞、状态、豆列与关注数据。
"""

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
import psycopg
from psycopg.pq import TransactionStatus

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_SEED_PATH = ROOT_DIR / "data" / "seed_data.json"


def get_db_config(dbname_override: Optional[str] = None) -> dict:
    load_dotenv(ROOT_DIR / ".env")
    dbname = dbname_override or os.getenv("DB_NAME", "new_douban")
    if dbname in ("postgres", "template0", "template1"):
        raise ValueError(f"安全拦截：禁止向系统数据库 {dbname!r} 导入业务种子数据")
    return {
        "host": os.getenv("DB_HOST", "127.0.0.1"),
        "port": int(os.getenv("DB_PORT", "5432")),
        "dbname": dbname,
        "user": os.getenv("DB_USER", "postgres"),
        "password": os.getenv("DB_PASSWORD", ""),
    }


def upsert_seed_user(cur: psycopg.Cursor, u: dict) -> int:
    ext_ref = u["external_user_ref"]
    username = u["username"].strip().lower()
    nickname = u["nickname"].strip()

    if not u.get("is_seed_user") or not ext_ref or not username.startswith("seed_"):
        raise ValueError(f"非法种子用户定义: {u}")

    cur.execute(
        """
        INSERT INTO users (username, password_hash, nickname, is_seed_user, external_user_ref)
        VALUES (%s, NULL, %s, TRUE, %s)
        ON CONFLICT (external_user_ref) DO UPDATE
           SET nickname = EXCLUDED.nickname
         WHERE users.is_seed_user = TRUE
           AND users.nickname IS DISTINCT FROM EXCLUDED.nickname
        RETURNING id;
        """,
        (username, nickname, ext_ref),
    )
    row = cur.fetchone()
    if row:
        return int(row[0])

    cur.execute(
        "SELECT id, username, is_seed_user FROM users WHERE external_user_ref = %s;",
        (ext_ref,),
    )
    existing = cur.fetchone()
    if not existing:
        raise RuntimeError(f"种子用户写入后无法查回: external_user_ref={ext_ref!r}")
    uid, db_uname, db_is_seed = existing
    if not db_is_seed or db_uname != username:
        raise RuntimeError(
            f"种子用户身份冲突: external_user_ref={ext_ref!r} 对应 username={db_uname!r}, is_seed={db_is_seed}"
        )
    return int(uid)


def upsert_work_and_details(cur: psycopg.Cursor, w: dict) -> int:
    cat = w["category"]
    sid = w["douban_subject_id"]

    # 注意：绝不更新 site_rating_count、site_avg_rating 与 updated_at
    cur.execute(
        """
        INSERT INTO works (
            category, douban_subject_id, title, alt_title,
            release_year, release_date_text, cover_url, summary,
            douban_rating, douban_rating_count
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (category, douban_subject_id) DO UPDATE
           SET title               = EXCLUDED.title,
               alt_title           = EXCLUDED.alt_title,
               release_year        = EXCLUDED.release_year,
               release_date_text   = EXCLUDED.release_date_text,
               cover_url           = EXCLUDED.cover_url,
               summary             = EXCLUDED.summary,
               douban_rating       = EXCLUDED.douban_rating,
               douban_rating_count = EXCLUDED.douban_rating_count
         WHERE (
                   works.title, works.alt_title, works.release_year, works.release_date_text,
                   works.cover_url, works.summary, works.douban_rating, works.douban_rating_count
               ) IS DISTINCT FROM (
                   EXCLUDED.title, EXCLUDED.alt_title, EXCLUDED.release_year, EXCLUDED.release_date_text,
                   EXCLUDED.cover_url, EXCLUDED.summary, EXCLUDED.douban_rating, EXCLUDED.douban_rating_count
               )
        RETURNING id;
        """,
        (
            cat,
            sid,
            w["title"],
            w.get("alt_title"),
            w["release_year"],
            w.get("release_date_text"),
            w.get("cover_url"),
            w["summary"],
            w["douban_rating"],
            w["douban_rating_count"],
        ),
    )
    row = cur.fetchone()
    if row:
        work_id = int(row[0])
    else:
        cur.execute(
            "SELECT id FROM works WHERE category = %s AND douban_subject_id = %s;",
            (cat, sid),
        )
        r2 = cur.fetchone()
        if not r2:
            raise RuntimeError(f"作品写入后无法查回: {(cat, sid)}")
        work_id = int(r2[0])

    det = w.get("details") or {}
    if cat == "movie":
        cur.execute(
            """
            INSERT INTO movie_details (work_id, category, region, language, duration_text, duration_minutes)
            VALUES (%s, 'movie', %s, %s, %s, %s)
            ON CONFLICT (work_id) DO UPDATE
               SET region           = EXCLUDED.region,
                   language         = EXCLUDED.language,
                   duration_text    = EXCLUDED.duration_text,
                   duration_minutes = EXCLUDED.duration_minutes
             WHERE (
                       movie_details.region, movie_details.language,
                       movie_details.duration_text, movie_details.duration_minutes
                   ) IS DISTINCT FROM (
                       EXCLUDED.region, EXCLUDED.language,
                       EXCLUDED.duration_text, EXCLUDED.duration_minutes
                   );
            """,
            (work_id, det.get("region"), det.get("language"), det.get("duration_text"), det.get("duration_minutes")),
        )
    elif cat == "book":
        cur.execute(
            """
            INSERT INTO book_details (work_id, category, publisher, isbn, pages, binding)
            VALUES (%s, 'book', %s, %s, %s, %s)
            ON CONFLICT (work_id) DO UPDATE
               SET publisher = EXCLUDED.publisher,
                   isbn      = EXCLUDED.isbn,
                   pages     = EXCLUDED.pages,
                   binding   = EXCLUDED.binding
             WHERE (
                       book_details.publisher, book_details.isbn,
                       book_details.pages, book_details.binding
                   ) IS DISTINCT FROM (
                       EXCLUDED.publisher, EXCLUDED.isbn,
                       EXCLUDED.pages, EXCLUDED.binding
                   );
            """,
            (work_id, det.get("publisher"), det.get("isbn"), det.get("pages"), det.get("binding")),
        )
    elif cat == "music":
        cur.execute(
            """
            INSERT INTO music_details (work_id, category, genre, album_type, medium, publisher)
            VALUES (%s, 'music', %s, %s, %s, %s)
            ON CONFLICT (work_id) DO UPDATE
               SET genre      = EXCLUDED.genre,
                   album_type = EXCLUDED.album_type,
                   medium     = EXCLUDED.medium,
                   publisher  = EXCLUDED.publisher
             WHERE (
                       music_details.genre, music_details.album_type,
                       music_details.medium, music_details.publisher
                   ) IS DISTINCT FROM (
                       EXCLUDED.genre, EXCLUDED.album_type,
                       EXCLUDED.medium, EXCLUDED.publisher
                   );
            """,
            (work_id, det.get("genre"), det.get("album_type"), det.get("medium"), det.get("publisher")),
        )
    else:
        raise ValueError(f"未知作品品类: {cat!r}")

    return work_id


def upsert_tag_and_link(cur: psycopg.Cursor, work_id: int, tag_name: str, tag_cache: dict[str, int]) -> None:
    if tag_name not in tag_cache:
        cur.execute(
            """
            INSERT INTO tags (name)
            VALUES (%s)
            ON CONFLICT (name) DO NOTHING
            RETURNING id;
            """,
            (tag_name,),
        )
        row = cur.fetchone()
        if row:
            tag_cache[tag_name] = int(row[0])
        else:
            cur.execute("SELECT id FROM tags WHERE name = %s;", (tag_name,))
            r2 = cur.fetchone()
            if not r2:
                raise RuntimeError(f"标签写入后无法查回: {tag_name!r}")
            tag_cache[tag_name] = int(r2[0])

    cur.execute(
        """
        INSERT INTO work_tags (work_id, tag_id)
        VALUES (%s, %s)
        ON CONFLICT (work_id, tag_id) DO NOTHING;
        """,
        (work_id, tag_cache[tag_name]),
    )


def resolve_creator_and_bind(
    cur: psycopg.Cursor,
    work_id: int,
    c: dict,
    local_key_map: dict[str, int],
) -> int:
    name = c["name"]
    ext_ref = c.get("external_ref")
    disambig_note = c.get("disambiguation_note")
    local_key = c.get("local_creator_key")
    role = c["role"]
    order = int(c["display_order"])

    if ext_ref is not None:
        cur.execute(
            """
            INSERT INTO creators (name, external_ref, disambiguation_note)
            VALUES (%s, %s, %s)
            ON CONFLICT (external_ref) DO UPDATE
               SET name                = EXCLUDED.name,
                   disambiguation_note = EXCLUDED.disambiguation_note
             WHERE (creators.name, creators.disambiguation_note)
                   IS DISTINCT FROM (EXCLUDED.name, EXCLUDED.disambiguation_note)
            RETURNING id;
            """,
            (name, ext_ref, disambig_note),
        )
        row = cur.fetchone()
        if row:
            creator_id = int(row[0])
        else:
            cur.execute("SELECT id FROM creators WHERE external_ref = %s;", (ext_ref,))
            r2 = cur.fetchone()
            if not r2:
                raise RuntimeError(f"创作者写入后无法查回: external_ref={ext_ref!r}")
            creator_id = int(r2[0])
    else:
        if not local_key:
            raise ValueError(f"无 external_ref 的创作者缺少离线 local_creator_key: {c}")

        if local_key in local_key_map:
            creator_id = local_key_map[local_key]
        else:
            # P10 核心逻辑：按作品下的唯一署名槽位 (work_id, role, display_order) 反查既有无编号创作者
            cur.execute(
                """
                SELECT wc.creator_id, cr.name, cr.external_ref, cr.disambiguation_note
                  FROM work_creators AS wc
                  JOIN creators AS cr ON cr.id = wc.creator_id
                 WHERE wc.work_id = %s
                   AND wc.role = %s
                   AND wc.display_order = %s;
                """,
                (work_id, role, order),
            )
            slot_row = cur.fetchone()
            if slot_row:
                slot_cid, slot_name, slot_ext, slot_note = slot_row
                if slot_name != name or slot_ext is not None or slot_note != disambig_note:
                    raise RuntimeError(
                        f"P10 署名槽位身份歧义冲突: work_id={work_id}, role={role}, order={order} "
                        f"库内既有 ({slot_name!r}, {slot_ext!r}, {slot_note!r}) != 待导入 ({name!r}, None, {disambig_note!r})"
                    )
                creator_id = int(slot_cid)
            else:
                # 首次导入：新建无编号创作者（external_ref 保持 NULL，绝不写入 local_creator_key）
                cur.execute(
                    "INSERT INTO creators (name, external_ref, disambiguation_note) VALUES (%s, NULL, %s) RETURNING id;",
                    (name, disambig_note),
                )
                creator_id = int(cur.fetchone()[0])

            local_key_map[local_key] = creator_id

    # P11 核心逻辑：同时校验 PK (work_id, creator_id, role) 与 UQ (work_id, role, display_order)
    cur.execute(
        "SELECT display_order FROM work_creators WHERE work_id = %s AND creator_id = %s AND role = %s;",
        (work_id, creator_id, role),
    )
    pk_row = cur.fetchone()

    cur.execute(
        "SELECT creator_id FROM work_creators WHERE work_id = %s AND role = %s AND display_order = %s;",
        (work_id, role, order),
    )
    uq_row = cur.fetchone()

    if pk_row is None and uq_row is None:
        cur.execute(
            """
            INSERT INTO work_creators (work_id, creator_id, role, display_order)
            VALUES (%s, %s, %s, %s);
            """,
            (work_id, creator_id, role, order),
        )
    elif pk_row is not None and uq_row is not None and int(pk_row[0]) == order and int(uq_row[0]) == creator_id:
        # 同文件幂等重放完全匹配，安全跳过
        pass
    else:
        raise RuntimeError(
            f"P11 署名顺序或身份冲突，拒绝掩盖: work_id={work_id}, creator_id={creator_id}, "
            f"role={role}, order={order}, pk_existing={pk_row}, uq_existing={uq_row}"
        )

    return creator_id


def upsert_seed_review(cur: psycopg.Cursor, user_id: int, work_id: int, rev: dict) -> None:
    rating = int(rev["rating"])
    content = rev["content"]
    pub_time = rev["published_at"]

    # 1. 种子评分：分值未变时跳过 UPDATE，避免无意义触发作品统计触发器重算
    cur.execute(
        """
        INSERT INTO ratings (user_id, work_id, rating, created_at, updated_at)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (user_id, work_id) DO UPDATE
           SET rating     = EXCLUDED.rating,
               updated_at = EXCLUDED.updated_at
         WHERE ratings.rating IS DISTINCT FROM EXCLUDED.rating
           AND EXISTS (
               SELECT 1 FROM users AS u WHERE u.id = ratings.user_id AND u.is_seed_user = TRUE
           );
        """,
        (user_id, work_id, rating, pub_time, pub_time),
    )

    # 2. 种子短评：保留原 id、原始 created_at 与已获 like_count；正文未变时跳过 UPDATE
    cur.execute(
        """
        INSERT INTO short_comments (user_id, work_id, content, created_at, updated_at)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (user_id, work_id) DO UPDATE
           SET content    = EXCLUDED.content,
               updated_at = NOW()
         WHERE short_comments.content IS DISTINCT FROM EXCLUDED.content
           AND EXISTS (
               SELECT 1 FROM users AS u WHERE u.id = short_comments.user_id AND u.is_seed_user = TRUE
           );
        """,
        (user_id, work_id, content, pub_time, pub_time),
    )


def verify_before_commit(
    cur: psycopg.Cursor,
    imported_work_ids: list[int],
    enforce_seed_sample_targets: bool = True,
    inject_verify_failure: bool = False,
) -> dict:
    """在同一顶层事务提交前执行 3.5.1 规定的全量完备性与附录 A 零差异对账核验。"""
    if inject_verify_failure:
        raise RuntimeError("T12 注入测试：模拟提交前完备性核验失败，触发顶层事务整批回滚")

    # 体检 1：全库每部作品必须恰好存在 1 条品类匹配的详情子表记录
    cur.execute(
        """
        SELECT w.id, w.category,
               (CASE WHEN md.work_id IS NOT NULL THEN 1 ELSE 0 END) +
               (CASE WHEN bd.work_id IS NOT NULL THEN 1 ELSE 0 END) +
               (CASE WHEN mud.work_id IS NOT NULL THEN 1 ELSE 0 END) AS detail_cnt
          FROM works AS w
          LEFT JOIN movie_details AS md  ON md.work_id = w.id
          LEFT JOIN book_details  AS bd  ON bd.work_id = w.id
          LEFT JOIN music_details AS mud ON mud.work_id = w.id
         WHERE (w.category = 'movie' AND md.work_id IS NULL)
            OR (w.category = 'book'  AND bd.work_id IS NULL)
            OR (w.category = 'music' AND mud.work_id IS NULL)
            OR (
                (CASE WHEN md.work_id IS NOT NULL THEN 1 ELSE 0 END) +
                (CASE WHEN bd.work_id IS NOT NULL THEN 1 ELSE 0 END) +
                (CASE WHEN mud.work_id IS NOT NULL THEN 1 ELSE 0 END)
            ) <> 1;
        """
    )
    bad_details = cur.fetchall()
    if bad_details:
        raise RuntimeError(f"完备性核验失败：以下作品详情子表缺失或重复: {bad_details}")

    # 体检 2：每部导入作品必须具备对应品类主要创作者与有效标签
    cur.execute(
        """
        SELECT w.id, w.category, w.title
          FROM works AS w
         WHERE w.id = ANY(%s)
           AND NOT EXISTS (
               SELECT 1
                 FROM work_creators AS wc
                WHERE wc.work_id = w.id
                  AND (
                      (w.category = 'movie' AND wc.role = 'director') OR
                      (w.category = 'book'  AND wc.role = 'author')   OR
                      (w.category = 'music' AND wc.role = 'performer')
                  )
           );
        """,
        (imported_work_ids,),
    )
    missing_primary_creators = cur.fetchall()
    if missing_primary_creators:
        raise RuntimeError(f"完备性核验失败：作品缺少核心品类创作者: {missing_primary_creators}")

    if enforce_seed_sample_targets:
        # 检查正式种子作品的多标签（>=2）及种子用户带星短评（4~6 条，按 is_seed_user=TRUE 独立统计）
        cur.execute(
            """
            SELECT w.id, w.title,
                   (SELECT COUNT(*) FROM work_tags AS wt WHERE wt.work_id = w.id) AS tag_cnt,
                   (
                       SELECT COUNT(*)
                         FROM short_comments AS sc
                         JOIN users AS u ON u.id = sc.user_id
                        WHERE sc.work_id = w.id AND u.is_seed_user = TRUE
                   ) AS seed_comment_cnt,
                   (
                       SELECT COUNT(*)
                         FROM ratings AS r
                         JOIN users AS u ON u.id = r.user_id
                        WHERE r.work_id = w.id AND u.is_seed_user = TRUE
                   ) AS seed_rating_cnt
              FROM works AS w
             WHERE w.id = ANY(%s);
            """,
            (imported_work_ids,),
        )
        for wid, wtitle, tag_cnt, sc_cnt, sr_cnt in cur.fetchall():
            if tag_cnt < 2:
                raise RuntimeError(f"种子作品多标签核验未通过 (<2): work_id={wid} ({wtitle}), tag_cnt={tag_cnt}")
            if not (4 <= sc_cnt <= 6) or sc_cnt != sr_cnt:
                raise RuntimeError(
                    f"种子作品带星短评核验未通过: work_id={wid} ({wtitle}), "
                    f"seed_comments={sc_cnt}, seed_ratings={sr_cnt}"
                )

    # 体检 3：附录 A 全库作品评分统计与短评点赞数零差异对账（使用 IS DISTINCT FROM 覆盖 NULL 均分）
    cur.execute(
        """
        SELECT w.id, w.title,
               w.site_rating_count AS stored_count, COALESCE(agg.cnt, 0) AS actual_count,
               w.site_avg_rating   AS stored_avg,   agg.avg_score        AS actual_avg
          FROM works AS w
          LEFT JOIN (
              SELECT work_id,
                     COUNT(*)::INTEGER AS cnt,
                     ROUND(AVG(rating)::NUMERIC, 2) AS avg_score
                FROM ratings
               GROUP BY work_id
          ) AS agg ON agg.work_id = w.id
         WHERE w.site_rating_count <> COALESCE(agg.cnt, 0)
            OR w.site_avg_rating IS DISTINCT FROM agg.avg_score;
        """
    )
    rating_diffs = cur.fetchall()
    if rating_diffs:
        raise RuntimeError(f"评分统计零差异对账失败: {rating_diffs}")

    cur.execute(
        """
        SELECT sc.id,
               sc.like_count AS stored_likes,
               COALESCE(agg.cnt, 0) AS actual_likes
          FROM short_comments AS sc
          LEFT JOIN (
              SELECT comment_id, COUNT(*)::INTEGER AS cnt
                FROM comment_likes
               GROUP BY comment_id
          ) AS agg ON agg.comment_id = sc.id
         WHERE sc.like_count <> COALESCE(agg.cnt, 0);
        """
    )
    like_diffs = cur.fetchall()
    if like_diffs:
        raise RuntimeError(f"短评点赞数零差异对账失败: {like_diffs}")

    # 汇总当前库统计快照返回
    cur.execute("SELECT COUNT(*) FROM works;")
    total_works = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM creators;")
    total_creators = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM work_creators;")
    total_wc = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM tags;")
    total_tags = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM users WHERE is_seed_user = TRUE;")
    total_seed_users = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM ratings;")
    total_ratings = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM short_comments;")
    total_comments = cur.fetchone()[0]

    return {
        "works": total_works,
        "creators": total_creators,
        "work_creators": total_wc,
        "tags": total_tags,
        "seed_users": total_seed_users,
        "ratings": total_ratings,
        "short_comments": total_comments,
    }


def import_seed_payload(
    payload: dict,
    cfg: Optional[dict] = None,
    enforce_seed_sample_targets: bool = True,
    inject_verify_failure: bool = False,
) -> dict:
    """执行单一顶层事务种子导入，可供命令行与 pytest（T12 / T13 / T19）直接调用。"""
    db_cfg = cfg or get_db_config()

    with psycopg.connect(
        host=db_cfg["host"],
        port=db_cfg["port"],
        dbname=db_cfg["dbname"],
        user=db_cfg["user"],
        password=db_cfg["password"],
        autocommit=False,
    ) as conn:
        # 3.5.1 强制检查：进入顶层 conn.transaction() 前连接必须处于 IDLE 非事务状态
        if conn.info.transaction_status != TransactionStatus.IDLE:
            raise RuntimeError(
                f"连接在开启顶层导入事务前并非 IDLE 状态: {conn.info.transaction_status}"
            )

        with conn.transaction():
            with conn.cursor() as cur:
                ext_user_to_id: dict[str, int] = {}
                for u in payload.get("seed_users", []):
                    uid = upsert_seed_user(cur, u)
                    ext_user_to_id[u["external_user_ref"]] = uid

                tag_cache: dict[str, int] = {}
                local_creator_key_map: dict[str, int] = {}
                imported_work_ids: list[int] = []

                for w in payload.get("works", []):
                    work_id = upsert_work_and_details(cur, w)
                    imported_work_ids.append(work_id)

                    for tname in w.get("tags", []):
                        upsert_tag_and_link(cur, work_id, tname, tag_cache)

                    for c in w.get("creators", []):
                        resolve_creator_and_bind(cur, work_id, c, local_creator_key_map)

                    for rev in w.get("reviews", []):
                        ext_u = rev["external_user_ref"]
                        if ext_u not in ext_user_to_id:
                            raise RuntimeError(f"评论引用的种子用户未在 seed_users 中定义: {ext_u!r}")
                        upsert_seed_review(cur, ext_user_to_id[ext_u], work_id, rev)

                summary = verify_before_commit(
                    cur,
                    imported_work_ids=imported_work_ids,
                    enforce_seed_sample_targets=enforce_seed_sample_targets,
                    inject_verify_failure=inject_verify_failure,
                )
        return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="单一顶层事务幂等导入新豆瓣离线种子数据")
    parser.add_argument("--seed-file", type=Path, default=DEFAULT_SEED_PATH, help="离线种子 JSON 文件路径")
    parser.add_argument("--dbname", type=str, default=None, help="可选覆盖目标数据库名称（用于隔离测试库）")
    parser.add_argument("--inject-verify-failure", action="store_true", help="模拟提交前体检失败以测试整批回滚（T12）")
    args = parser.parse_args()

    if not args.seed_file.exists():
        print(f"[ERROR] 种子数据文件不存在: {args.seed_file}", file=sys.stderr)
        sys.exit(1)

    payload = json.loads(args.seed_file.read_text(encoding="utf-8"))
    cfg = get_db_config(dbname_override=args.dbname)
    summary = import_seed_payload(
        payload=payload,
        cfg=cfg,
        enforce_seed_sample_targets=True,
        inject_verify_failure=args.inject_verify_failure,
    )
    print(f"[OK] 种子数据单一顶层事务导入与全量对账核验成功（数据库: {cfg['dbname']}）：")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[ERROR] 种子导入失败并已整批回滚：{exc}", file=sys.stderr)
        sys.exit(1)
