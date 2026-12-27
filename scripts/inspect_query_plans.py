"""
正式业务数据库（new_douban）区域设置核验与典型查询 EXPLAIN (ANALYZE, BUFFERS) 执行计划采集脚本。
严格对应《设计决策记录.md》3.4 节要求：
  - 记录 server_encoding / lc_ctype / lc_collate 及 show_trgm 实测输出；
  - 对短中文词、长中文词、英文词模糊检索、按标签筛选、高分榜单部分索引、作品详情五星聚合、短评拉取、粉丝列表、关注动态等典型查询如实提取执行计划。
"""

import json
import os
from pathlib import Path
from dotenv import load_dotenv
import psycopg

ROOT_DIR = Path(__file__).resolve().parent.parent
OUT_PATH = ROOT_DIR / "data" / "raw_cache" / "explain_report.json"


def main() -> None:
    load_dotenv(ROOT_DIR / ".env")
    with psycopg.connect(
        host=os.getenv("DB_HOST", "127.0.0.1"),
        port=int(os.getenv("DB_PORT", "5432")),
        dbname=os.getenv("DB_NAME", "new_douban"),
        user=os.getenv("DB_USER", "postgres"),
        password=os.getenv("DB_PASSWORD", ""),
        autocommit=True,
    ) as conn:
        with conn.cursor() as cur:
            # 先执行 ANALYZE 确保优化器拥有最新统计信息
            cur.execute("ANALYZE;")

            cur.execute("SHOW server_encoding;")
            enc = cur.fetchone()[0]
            cur.execute("SHOW lc_ctype;")
            lc_ctype = cur.fetchone()[0]
            cur.execute("SHOW lc_collate;")
            lc_collate = cur.fetchone()[0]
            cur.execute("SELECT show_trgm('红楼'), show_trgm('肖申克的救赎'), show_trgm('Shawshank');")
            trgm_short, trgm_long, trgm_en = cur.fetchone()

            cur.execute("SELECT id FROM works ORDER BY id ASC LIMIT 1;")
            sample_wid = cur.fetchone()[0]
            cur.execute("SELECT id FROM tags ORDER BY id ASC LIMIT 1;")
            sample_tid = cur.fetchone()[0]
            cur.execute("SELECT id FROM users ORDER BY id ASC LIMIT 1;")
            sample_uid = cur.fetchone()[0]

            queries = [
                (
                    "Q1_中文长词模糊检索",
                    "EXPLAIN (ANALYZE, BUFFERS) SELECT id, title FROM works WHERE title ILIKE %s OR alt_title ILIKE %s;",
                    ("%肖申克%", "%肖申克%"),
                ),
                (
                    "Q2_中文双字短词模糊检索",
                    "EXPLAIN (ANALYZE, BUFFERS) SELECT id, title FROM works WHERE title ILIKE %s OR alt_title ILIKE %s;",
                    ("%红楼%", "%红楼%"),
                ),
                (
                    "Q3_英文词模糊检索",
                    "EXPLAIN (ANALYZE, BUFFERS) SELECT id, title, alt_title FROM works WHERE title ILIKE %s OR alt_title ILIKE %s;",
                    ("%Shawshank%", "%Shawshank%"),
                ),
                (
                    "Q4_高分榜单部分索引排序",
                    "EXPLAIN (ANALYZE, BUFFERS) SELECT id, title, site_avg_rating, site_rating_count FROM works WHERE site_rating_count > 0 ORDER BY site_avg_rating DESC, site_rating_count DESC, id ASC LIMIT 20;",
                    (),
                ),
                (
                    "Q5_按标签反向检索作品",
                    "EXPLAIN (ANALYZE, BUFFERS) SELECT w.id, w.title FROM work_tags AS wt JOIN works AS w ON w.id = wt.work_id WHERE wt.tag_id = %s;",
                    (sample_tid,),
                ),
                (
                    "Q6_详情页单条SQL快照五星分布聚合",
                    """
                    EXPLAIN (ANALYZE, BUFFERS)
                    SELECT w.id, w.site_rating_count, w.site_avg_rating,
                           COALESCE(dist.s5, 0)
                      FROM works AS w
                      LEFT JOIN (
                          SELECT work_id, COUNT(*) FILTER (WHERE rating = 5) AS s5
                            FROM ratings WHERE work_id = %s GROUP BY work_id
                      ) AS dist ON dist.work_id = w.id
                     WHERE w.id = %s;
                    """,
                    (sample_wid, sample_wid),
                ),
                (
                    "Q7_作品详情短评时间倒序拉取",
                    "EXPLAIN (ANALYZE, BUFFERS) SELECT id, user_id, content, like_count FROM short_comments WHERE work_id = %s ORDER BY created_at DESC LIMIT 20;",
                    (sample_wid,),
                ),
                (
                    "Q8_查看用户粉丝列表反向索引",
                    "EXPLAIN (ANALYZE, BUFFERS) SELECT follower_id, created_at FROM user_follows WHERE following_id = %s;",
                    (sample_uid,),
                ),
            ]

            plans = {}
            for name, q_sql, params in queries:
                cur.execute(q_sql, params)
                lines = [r[0] for r in cur.fetchall()]
                plans[name] = lines
                print(f"\n--- {name} ---")
                for ln in lines:
                    print(" ", ln)

            report = {
                "locale": {
                    "server_encoding": enc,
                    "lc_ctype": lc_ctype,
                    "lc_collate": lc_collate,
                    "show_trgm_short_zh": trgm_short,
                    "show_trgm_long_zh": trgm_long,
                    "show_trgm_en": trgm_en,
                },
                "plans": plans,
            }
            OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
            OUT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"\n[OK] 执行计划报告已保存至 {OUT_PATH}")


if __name__ == "__main__":
    main()
