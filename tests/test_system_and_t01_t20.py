"""
“新豆瓣”系统全量自动化测试套件（覆盖作业 PDF 第六部分 7 大测试模块 + 《设计决策记录.md》3.6 节 T01~T20 全部 20 项专项验收）。

安全隔离原则：
  - 每次运行自动生成一个不重名的随机临时测试库（`new_douban_test_<hex>`），确认不存在后才创建；
  - 测试结束 teardown 自动关闭连接并清理删除该次创建的临时测试库；
  - 绝不删除或修改正式业务库 `new_douban` 或环境中任何既有的同名数据库。
"""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import threading
import time
import uuid

from dotenv import load_dotenv
from fastapi.testclient import TestClient
import psycopg
from psycopg import sql
from psycopg.rows import dict_row
import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

SCHEMA_PATH = ROOT_DIR / "schema.sql"
SEED_PATH = ROOT_DIR / "data" / "seed_data.json"
TEST_DB_NAME = f"new_douban_test_{uuid.uuid4().hex[:8]}"

load_dotenv(ROOT_DIR / ".env")
os.environ["DB_NAME"] = TEST_DB_NAME

from app.main import app  # noqa: E402
from scripts.clean_seed_data import build_creator_list  # noqa: E402
from scripts.import_seed import import_seed_payload  # noqa: E402


def _base_pg_params() -> dict:
    return {
        "host": os.getenv("DB_HOST", "127.0.0.1"),
        "port": int(os.getenv("DB_PORT", "5432")),
        "user": os.getenv("DB_USER", "postgres"),
        "password": os.getenv("DB_PASSWORD", ""),
    }


def open_test_conn(autocommit: bool = False):
    p = _base_pg_params()
    return psycopg.connect(
        host=p["host"],
        port=p["port"],
        dbname=TEST_DB_NAME,
        user=p["user"],
        password=p["password"],
        row_factory=dict_row,
        autocommit=autocommit,
    )


@pytest.fixture(scope="session", autouse=True)
def setup_isolated_test_db():
    """每次运行创建专属随机名称的隔离测试库，执行正式 schema.sql 并导入真实离线种子数据；结束后自动清理。"""
    assert SEED_PATH.exists(), f"缺少离线种子数据文件: {SEED_PATH}"
    p = _base_pg_params()

    with psycopg.connect(
        host=p["host"],
        port=p["port"],
        dbname="postgres",
        user=p["user"],
        password=p["password"],
        autocommit=True,
    ) as admin_conn:
        with admin_conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s;", (TEST_DB_NAME,))
            if cur.fetchone():
                raise RuntimeError(f"安全拦截：目标临时测试库名 {TEST_DB_NAME!r} 已存在，拒绝覆盖")
            cur.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8';").format(
                    sql.Identifier(TEST_DB_NAME)
                )
            )

    try:
        schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
        with open_test_conn(autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(schema_sql)

        seed_payload = json.loads(SEED_PATH.read_text(encoding="utf-8"))
        cfg = {**p, "dbname": TEST_DB_NAME}
        import_seed_payload(payload=seed_payload, cfg=cfg, enforce_seed_sample_targets=True)
        yield
    finally:
        with psycopg.connect(
            host=p["host"],
            port=p["port"],
            dbname="postgres",
            user=p["user"],
            password=p["password"],
            autocommit=True,
        ) as admin_conn:
            with admin_conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT pg_terminate_backend(pid)
                      FROM pg_stat_activity
                     WHERE datname = %s AND pid <> pg_backend_pid();
                    """,
                    (TEST_DB_NAME,),
                )
                cur.execute(sql.SQL("DROP DATABASE IF EXISTS {};").format(sql.Identifier(TEST_DB_NAME)))


def make_client() -> TestClient:
    return TestClient(app)


def register_and_login(username: str, nickname: str, password: str = "pass123456") -> tuple[TestClient, dict]:
    c = make_client()
    resp = c.post(
        "/api/auth/register",
        json={"username": username, "nickname": nickname, "password": password},
    )
    assert resp.status_code == 201, resp.text
    return c, resp.json()["user"]


def assert_zero_stats_diff():
    """执行 schema.sql 附录 A 的两条全库零差异对账 SQL。"""
    with open_test_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT w.id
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
            assert cur.fetchall() == [], "作品评分冗余统计与明细存在不一致"

            cur.execute(
                """
                SELECT sc.id
                  FROM short_comments AS sc
                  LEFT JOIN (
                      SELECT comment_id, COUNT(*)::INTEGER AS cnt
                        FROM comment_likes
                       GROUP BY comment_id
                  ) AS agg ON agg.comment_id = sc.id
                 WHERE sc.like_count <> COALESCE(agg.cnt, 0);
                """
            )
            assert cur.fetchall() == [], "短评点赞冗余统计与明细存在不一致"


# ============================================================================
# T01 & T02：统计列联合 CHECK 三值逻辑与边界测试（隔离无触发器临时表）
# ============================================================================

def test_t01_t02_works_stats_check_constraint_isolated():
    with open_test_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE TEMP TABLE tmp_works_chk (LIKE works INCLUDING CONSTRAINTS);")

            def _insert_case(idx: int, cnt: int, avg):
                cur.execute(
                    """
                    INSERT INTO tmp_works_chk (
                        id, category, douban_subject_id, title, release_year,
                        summary, douban_rating, douban_rating_count,
                        site_rating_count, site_avg_rating, created_at, updated_at
                    )
                    VALUES (%s, 'movie', %s, '测试作品', 2020, '简介', 8.5, 100, %s, %s, NOW(), NOW());
                    """,
                    (idx, f"chk_{idx}", cnt, avg),
                )

            illegal_cases = [
                (1, None),             # T01: 有人无分
                (0, Decimal("4.00")),  # T02: 零人有分
                (-1, None),            # T02: 负人数
                (1, Decimal("0.50")),  # T02: 均分低于 1.00
                (1, Decimal("5.50")),  # T02: 均分高于 5.00
            ]
            for idx, (cnt, avg) in enumerate(illegal_cases, start=1):
                cur.execute("SAVEPOINT sp_chk;")
                with pytest.raises(psycopg.errors.CheckViolation) as exc_info:
                    _insert_case(idx, cnt, avg)
                assert exc_info.value.sqlstate == "23514"
                assert exc_info.value.diag.constraint_name == "chk_works_site_rating_stats"
                cur.execute("ROLLBACK TO SAVEPOINT sp_chk;")

            legal_cases = [
                (101, 0, None),
                (102, 1, Decimal("1.00")),
                (103, 1, Decimal("5.00")),
            ]
            for idx, cnt, avg in legal_cases:
                _insert_case(idx, cnt, avg)
        conn.rollback()


# ============================================================================
# T03 & 用户账号模块测试：防空白串（含 \t\n 与全角空格 U+3000）、大小写归一化、种子禁登
# ============================================================================

def test_t03_auth_and_whitespace_constraints():
    client = make_client()

    r1 = client.post(
        "/api/auth/register",
        json={"username": "Alice_User", "nickname": "爱丽丝", "password": "password123"},
    )
    assert r1.status_code == 201
    assert r1.json()["user"]["username"] == "alice_user"

    dup = client.post(
        "/api/auth/register",
        json={"username": "alice_user", "nickname": "重复者", "password": "password123"},
    )
    assert dup.status_code == 409

    bad_pwd = client.post("/api/auth/login", json={"username": "alice_user", "password": "wrongpassword"})
    assert bad_pwd.status_code == 401

    ok_login = client.post("/api/auth/login", json={"username": "ALICE_USER", "password": "password123"})
    assert ok_login.status_code == 200
    assert ok_login.json()["user"]["username"] == "alice_user"

    with open_test_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT username FROM users WHERE is_seed_user = TRUE LIMIT 1;")
            seed_uname = cur.fetchone()["username"]

    seed_login = client.post("/api/auth/login", json={"username": seed_uname, "password": "any_password"})
    assert seed_login.status_code == 403

    seed_reg = client.post(
        "/api/auth/register",
        json={"username": "Seed_999999", "nickname": "伪造种子", "password": "password123"},
    )
    assert seed_reg.status_code in (400, 422)

    sample_id = client.get("/api/works?page_size=1").json()["items"][0]["id"]
    for blank in ["   ", "\t\n\r", "\u3000\u3000", " \u3000\t "]:
        res_u = client.post(
            "/api/auth/register",
            json={"username": blank, "nickname": "正常昵称", "password": "password123"},
        )
        assert res_u.status_code in (400, 422)

        res_col = client.post("/api/collections", json={"title": blank, "description": "desc"})
        assert res_col.status_code in (400, 422)
        assert client.post(f"/api/works/{sample_id}/comments", json={"content": blank}).status_code == 422

    # API 规范化合法用户名的首尾空白，数据库则拒绝未规范化的直写。
    trimmed = make_client().post(
        "/api/auth/register",
        json={"username": " \tU_Trim\u3000", "nickname": "测试", "password": "password123"},
    )
    assert trimmed.status_code == 201 and trimmed.json()["user"]["username"] == "u_trim"

    with open_test_conn() as conn:
        with conn.cursor() as cur:
            bad_usernames = [" u_trim ", "\tu_tab", "u_full\u3000", "\u3000\u3000", "Seed_123"]
            for bu in bad_usernames:
                cur.execute("SAVEPOINT sp_u;")
                with pytest.raises(psycopg.errors.CheckViolation):
                    cur.execute(
                        "INSERT INTO users (username, password_hash, nickname, is_seed_user) VALUES (%s, 'hash', '昵称', FALSE);",
                        (bu,),
                    )
                cur.execute("ROLLBACK TO SAVEPOINT sp_u;")

            cur.execute("SELECT id FROM works LIMIT 1;")
            wid = cur.fetchone()["id"]
            uid = ok_login.json()["user"]["id"]
            cur.execute("INSERT INTO ratings (user_id, work_id, rating) VALUES (%s, %s, 4);", (uid, wid))

            for blank_txt in ["   ", "\t\n", "\u3000\u3000"]:
                cur.execute("SAVEPOINT sp_title;")
                with pytest.raises(psycopg.errors.CheckViolation) as exc_title:
                    cur.execute("UPDATE works SET title = %s WHERE id = %s;", (blank_txt, wid))
                assert exc_title.value.diag.constraint_name == "chk_works_title_not_blank"
                cur.execute("ROLLBACK TO SAVEPOINT sp_title;")
                cur.execute("SAVEPOINT sp_sc;")
                with pytest.raises(psycopg.errors.CheckViolation) as exc_sc:
                    cur.execute(
                        "INSERT INTO short_comments (user_id, work_id, content) VALUES (%s, %s, %s);",
                        (uid, wid, blank_txt),
                    )
                assert exc_sc.value.diag.constraint_name == "chk_short_comments_content_not_blank"
                cur.execute("ROLLBACK TO SAVEPOINT sp_sc;")
        conn.rollback()

    out_resp = client.post("/api/auth/logout")
    assert out_resp.status_code == 200
    assert client.get("/api/auth/me").json()["user"] is None


# ============================================================================
# 作品查询检索模块测试：三品类列表、模糊搜索、标签筛选、高分榜、电影原年份与详情 404
# ============================================================================

def test_works_browse_search_filter_and_leaderboard():
    client = make_client()

    all_works = client.get("/api/works?page=1&page_size=60").json()
    assert 45 <= all_works["total"] <= 60
    assert len(all_works["items"]) == all_works["total"]
    for work in all_works["items"]:
        assert work["title"] and work["release_year"] and work["creators"]
        assert len(work["tags"]) >= 2 and work["summary_snippet"].strip()
        assert work["douban_rating"] is not None and work["site_rating_count"] > 0

    for cat in ("movie", "book", "music"):
        cat_res = client.get(f"/api/works?category={cat}&page_size=30").json()
        assert 15 <= cat_res["total"] <= 20
        assert all(item["category"] == cat for item in cat_res["items"])

        tags_res = client.get(f"/api/tags?category={cat}").json()["items"]
        assert len(tags_res) >= 3
        picked_tag = tags_res[0]["name"]
        filtered = client.get("/api/works", params={"category": cat, "tag": picked_tag}).json()
        assert filtered["total"] >= 1
        assert all(picked_tag in it["tags"] for it in filtered["items"])

    # 验证电影采用原条目年份（如肖申克的救赎=1994，控方证人=1957，而非 2025/2026 重映年份）
    shawshank = client.get("/api/works?q=肖申克").json()["items"]
    assert len(shawshank) >= 1 and shawshank[0]["release_year"] == 1994
    by_alt_title = client.get("/api/works", params={"q": "shawshank"}).json()["items"]
    assert shawshank[0]["id"] in {w["id"] for w in by_alt_title}
    witness = client.get("/api/works?q=控方证人").json()["items"]
    assert len(witness) >= 1 and witness[0]["release_year"] == 1957

    # 验证有效作品详情完整性与无效作品 ID 返回 404（F-WORK-04）
    det_ok = client.get(f"/api/works/{shawshank[0]['id']}")
    assert det_ok.status_code == 200
    det_json = det_ok.json()
    assert sum(det_json["rating_distribution"].values()) == det_json["work"]["site_rating_count"]
    assert len(det_json["creators"]) >= 1 and len(det_json["tags"]) >= 2

    det_404 = client.get("/api/works/99999999")
    assert det_404.status_code == 404

    # 高分榜单排序校验
    lb = client.get("/api/works/leaderboard?limit=30").json()["items"]
    assert len(lb) >= 15
    for i in range(len(lb) - 1):
        a, b = lb[i], lb[i + 1]
        assert a["site_rating_count"] > 0
        assert (a["site_avg_rating"], a["site_rating_count"], -a["id"]) >= (
            b["site_avg_rating"],
            b["site_rating_count"],
            -b["id"],
        )


# ============================================================================
# T04、评分与短评生命周期（状态独立、先评星后短评、改分保赞、删评留分、删分级联）
# ============================================================================

def test_t04_and_rating_comment_status_lifecycle():
    c1, u1 = register_and_login("bob_reviewer", "鲍勃")
    c2, u2 = register_and_login("carol_liker", "卡萝尔")

    works = c1.get("/api/works?category=book&page_size=5").json()["items"]
    wid = works[0]["id"]

    # 1. T04: API 严格拒绝非 1..5 纯整数（4.7, "4.7", True, 0, 6, None）
    for invalid_rating in [4.7, "4.7", True, False, 0, 6, None]:
        r_bad = c1.post(f"/api/works/{wid}/ratings", json={"rating": invalid_rating})
        assert r_bad.status_code in (400, 422), f"未拦截非法评分: {invalid_rating!r}"

    with open_test_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SAVEPOINT sp_r;")
            cur.execute("INSERT INTO ratings (user_id, work_id, rating) VALUES (%s, %s, 4.7) RETURNING rating;", (u1["id"], wid))
            assert cur.fetchone()["rating"] == 5
            cur.execute("ROLLBACK TO SAVEPOINT sp_r;")

            for out_of_range in (0, 6):
                cur.execute("SAVEPOINT sp_r2;")
                with pytest.raises(psycopg.errors.CheckViolation) as exc_r:
                    cur.execute("INSERT INTO ratings (user_id, work_id, rating) VALUES (%s, %s, %s);", (u1["id"], wid, out_of_range))
                assert exc_r.value.diag.constraint_name == "chk_ratings_range"
                cur.execute("ROLLBACK TO SAVEPOINT sp_r2;")
        conn.rollback()

    # 2. 未评星先发短评必须返回 409（fk_short_comments_rating）
    no_rate_comment = c1.post(f"/api/works/{wid}/comments", json={"content": "还没打分直接写短评"})
    assert no_rate_comment.status_code == 409

    # 3. 先标记“在读”（doing），随后提交 5 星评分（默认 mark_done=False 绝不覆盖“在读”状态！）
    st_res = c1.put(f"/api/works/{wid}/status", json={"status": "doing"})
    assert st_res.status_code == 200

    before_detail = c1.get(f"/api/works/{wid}").json()
    before_cnt = before_detail["work"]["site_rating_count"]

    rate_res = c1.post(f"/api/works/{wid}/ratings", json={"rating": 5})
    assert rate_res.status_code == 201

    after_rate = c1.get(f"/api/works/{wid}").json()
    assert after_rate["my_interaction"]["status"] == "doing"
    assert after_rate["work"]["site_rating_count"] == before_cnt + 1

    # 4. 补写短评 -> Carol 点赞 -> Bob 修改评分为 2 星 -> 验证短评与点赞均保留！
    cm_res = c1.post(f"/api/works/{wid}/comments", json={"content": "非常深刻的一部作品！"})
    assert cm_res.status_code == 201
    cid = cm_res.json()["comment"]["id"]

    like_res = c2.post(f"/api/comments/{cid}/likes")
    assert like_res.status_code == 201
    assert like_res.json()["like_count"] == 1

    upd_rate = c1.put(f"/api/works/{wid}/ratings", json={"rating": 2})
    assert upd_rate.status_code == 200

    check_after_upd = c1.get(f"/api/works/{wid}").json()
    my_cm = check_after_upd["my_interaction"]["comment"]
    assert my_cm["id"] == cid
    assert my_cm["like_count"] == 1

    # 5. 单独删除短评 -> 星级评分保留，旧赞级联清理；重新发表短评获得新 ID 且赞数从 0 开始
    del_cm = c1.delete(f"/api/comments/{cid}")
    assert del_cm.status_code == 200
    after_del_cm = c1.get(f"/api/works/{wid}").json()
    assert after_del_cm["my_interaction"]["rating"] == 2
    assert after_del_cm["my_interaction"]["comment"] is None

    re_cm = c1.post(f"/api/works/{wid}/comments", json={"content": "重读之后重新写一条短评"})
    assert re_cm.status_code == 201
    new_cid = re_cm.json()["comment"]["id"]
    assert new_cid != cid
    assert re_cm.json()["comment"]["like_count"] == 0
    assert c2.post(f"/api/comments/{new_cid}/likes").status_code == 201

    # 6. 删除星级评分 -> 短评及获赞自动级联删除，状态“在读”依然保留
    del_rate = c1.delete(f"/api/works/{wid}/ratings")
    assert del_rate.status_code == 200
    after_del_rate = c1.get(f"/api/works/{wid}").json()
    assert after_del_rate["my_interaction"]["rating"] is None
    assert after_del_rate["my_interaction"]["comment"] is None
    assert after_del_rate["my_interaction"]["status"] == "doing"
    assert after_del_rate["work"]["site_rating_count"] == before_cnt
    assert_zero_stats_diff()


# ============================================================================
# T05、T06、T08、T14、T18：并发评分锁机制、删除末条评分归零与快照一致性读取
# ============================================================================

def test_t05_t06_t08_t14_t18_concurrency_and_snapshot_consistency():
    with open_test_conn() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO works (
                        category, douban_subject_id, title, release_year,
                        summary, douban_rating, douban_rating_count
                    )
                    VALUES ('movie', '9990001', '并发测试专属电影', 2024, '用于测试并发评分与归零', 8.8, 5000)
                    RETURNING id;
                    """
                )
                wid = cur.fetchone()["id"]
                cur.execute(
                    "INSERT INTO movie_details (work_id, category, region, duration_minutes) VALUES (%s, 'movie', '中国大陆', 120);",
                    (wid,),
                )

    c_u1, u1 = register_and_login("conc_user1", "并发用户1")
    c_u2, u2 = register_and_login("conc_user2", "并发用户2")
    c_u3, u3 = register_and_login("conc_user3", "并发用户3")

    # 1. T05：同一用户并发两次对同一作品发起新增评分 POST -> 仅 1 成功(201)，1 冲突(409)，人数仅 +1
    barrier_same = threading.Barrier(2, timeout=10)

    def _same_user_post():
        local_client = make_client()
        assert local_client.post("/api/auth/login", json={"username": "conc_user3", "password": "pass123456"}).status_code == 200
        barrier_same.wait()
        return local_client.post(f"/api/works/{wid}/ratings", json={"rating": 4}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = sorted(list(pool.map(lambda _: _same_user_post(), range(2))))
    assert codes == [201, 409]
    assert c_u3.delete(f"/api/works/{wid}/ratings").status_code == 200

    lb_ids_empty = [it["id"] for it in c_u1.get("/api/works/leaderboard?limit=60").json()["items"]]
    assert wid not in lb_ids_empty

    # 2. T06：两个不同用户并发对空白作品分别打 3 星和 5 星（2 人、4.00 分，精确核对五星分布）
    barrier_diff = threading.Barrier(2, timeout=10)

    def _diff_user_rate(uname: str, star: int):
        lc = make_client()
        assert lc.post("/api/auth/login", json={"username": uname, "password": "pass123456"}).status_code == 200
        barrier_diff.wait()
        return lc.post(f"/api/works/{wid}/ratings", json={"rating": star}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_diff_user_rate, "conc_user1", 3)
        f2 = pool.submit(_diff_user_rate, "conc_user2", 5)
        assert [f1.result(), f2.result()] == [201, 201]

    det_after_t06 = c_u1.get(f"/api/works/{wid}").json()
    assert det_after_t06["work"]["site_rating_count"] == 2
    assert det_after_t06["work"]["site_avg_rating"] == 4.00
    assert det_after_t06["rating_distribution"] == {"1": 0, "2": 0, "3": 1, "4": 0, "5": 1}

    # 新增恰好等于原均分 (4 星) 的评分 -> 均分保持 4.00 不变
    assert c_u3.post(f"/api/works/{wid}/ratings", json={"rating": 4}).status_code == 201
    det_eq = c_u1.get(f"/api/works/{wid}").json()
    assert det_eq["work"]["site_rating_count"] == 3
    assert det_eq["work"]["site_avg_rating"] == 4.00
    assert det_eq["rating_distribution"] == {"1": 0, "2": 0, "3": 1, "4": 1, "5": 1}
    assert c_u3.delete(f"/api/works/{wid}/ratings").status_code == 200

    # 3. T14：带超时控制、基线同步与异常退出的并发读写快照验证
    def _run_t14_probe(
        writer_fn,
        reader_fetch_fn,
        expected_writes: int = 18,
        barrier_timeout: float = 5.0,
        read_timeout: float = 30.0,
    ) -> tuple[int, set[tuple], list[tuple]]:
        baseline_d = reader_fetch_fn()
        b_dist = baseline_d["rating_distribution"]
        baseline_state = (
            baseline_d["work"]["site_rating_count"],
            b_dist["1"],
            b_dist["2"],
            b_dist["3"],
            b_dist["4"],
            b_dist["5"],
        )
        start_barrier = threading.Barrier(2)
        stop_flag = threading.Event()
        first_change_observed = threading.Event()
        write_ok_count = 0
        snapshot_mismatches: list[tuple] = []
        observed_states: set[tuple] = {baseline_state}

        def _inc_write():
            nonlocal write_ok_count
            write_ok_count += 1

        def _writer_wrapper():
            try:
                writer_fn(
                    start_barrier, barrier_timeout,
                    first_change_observed, stop_flag, _inc_write,
                )
            except BaseException:
                # 登录等操作可能在到达屏障前失败，此时需要唤醒另一方。
                # 正常完成不能 abort，另一方可能还没从 wait() 返回。
                start_barrier.abort()
                raise
            finally:
                stop_flag.set()
                first_change_observed.set()

        def _reader_wrapper():
            try:
                start_barrier.wait(timeout=barrier_timeout)
                deadline = time.monotonic() + read_timeout
                while not stop_flag.is_set() and time.monotonic() < deadline:
                    d = reader_fetch_fn()
                    cnt = d["work"]["site_rating_count"]
                    dist = d["rating_distribution"]
                    dist_sum = sum(dist.values())
                    st = (cnt, dist["1"], dist["2"], dist["3"], dist["4"], dist["5"])
                    observed_states.add(st)
                    if cnt != dist_sum:
                        snapshot_mismatches.append((cnt, dist_sum, dist))
                    if st != baseline_state or len(observed_states) >= 2:
                        first_change_observed.set()
                    time.sleep(0.002)

                # 收到写结束信号后最多补读 1 次最终状态即退出，绝不无限等待
                if stop_flag.is_set():
                    d = reader_fetch_fn()
                    cnt = d["work"]["site_rating_count"]
                    dist = d["rating_distribution"]
                    dist_sum = sum(dist.values())
                    observed_states.add((cnt, dist["1"], dist["2"], dist["3"], dist["4"], dist["5"]))
                    if cnt != dist_sum:
                        snapshot_mismatches.append((cnt, dist_sum, dist))
                elif time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"T14 读循环超过 {read_timeout}s 仍未收到写结束信号; "
                        f"write_ok_count={write_ok_count}, observed_states={observed_states}"
                    )
            finally:
                first_change_observed.set()

        with ThreadPoolExecutor(max_workers=2) as pool:
            fw = pool.submit(_writer_wrapper)
            fr = pool.submit(_reader_wrapper)
            # 优先抛出写线程原始异常，再收集读线程结果，确保异常不丢失且线程池限定时间内退出
            fw.result(timeout=barrier_timeout + read_timeout + 5.0)
            fr.result(timeout=barrier_timeout + read_timeout + 5.0)

        if snapshot_mismatches:
            raise AssertionError(f"详情页单条 SQL 快照出现不一致: {snapshot_mismatches}")
        if write_ok_count != expected_writes:
            raise AssertionError(
                f"T14 写操作成功次数不足: expected={expected_writes}, actual={write_ok_count}, observed_states={observed_states}"
            )
        if len(observed_states) < 2:
            raise AssertionError(
                f"T14 读线程未能观测到至少两种状态变化: write_ok_count={write_ok_count}, observed_states={observed_states}"
            )
        return write_ok_count, observed_states, snapshot_mismatches

    def _real_writer(start_barrier, barrier_timeout, first_change_observed, stop_flag, inc_write):
        lc = make_client()
        assert lc.post("/api/auth/login", json={"username": "conc_user3", "password": "pass123456"}).status_code == 200
        start_barrier.wait(timeout=barrier_timeout)
        for idx, s in enumerate([5, 1, 3, 4, 2, 5]):
            r_post = lc.post(f"/api/works/{wid}/ratings", json={"rating": s})
            assert r_post.status_code == 201, r_post.text
            inc_write()
            if idx == 0:
                # 首次新增提交后限时等待读线程确认观测到人数变化，再继续后续并发增改删
                assert first_change_observed.wait(timeout=5.0), "T14 首次新增后未能及时观测到变化"
            r_put = lc.put(f"/api/works/{wid}/ratings", json={"rating": (s % 5) + 1})
            assert r_put.status_code == 200, r_put.text
            inc_write()
            r_del = lc.delete(f"/api/works/{wid}/ratings")
            assert r_del.status_code == 200, r_del.text
            inc_write()
            time.sleep(0.005)

    rc_main = make_client()

    def _real_reader_fetch():
        resp = rc_main.get(f"/api/works/{wid}")
        assert resp.status_code == 200
        return resp.json()

    w_cnt, obs_states, mismatches = _run_t14_probe(_real_writer, _real_reader_fetch)
    assert w_cnt == 18 and len(obs_states) >= 2 and mismatches == []

    # 受控模拟 3 种 T14 异常分支：均应在限定时间内明确报错退出，绝不无限挂起或误报通过
    def _static_reader_fetch():
        return {
            "work": {"site_rating_count": 2},
            "rating_distribution": {"1": 0, "2": 0, "3": 1, "4": 0, "5": 1},
        }

    # (a) 写线程已完成 18 次写入但读线程始终只观测到单一静态状态 -> 立即退出并报出写次数与已观测状态
    def _noop_18_writer(start_barrier, barrier_timeout, first_change_observed, stop_flag, inc_write):
        # 让读线程先进入屏障，覆盖写线程快速完成、读线程仍在退出屏障的调度顺序。
        until = time.monotonic() + barrier_timeout
        while not start_barrier.n_waiting and time.monotonic() < until:
            time.sleep(0.001)
        start_barrier.wait(timeout=barrier_timeout)
        for _ in range(18):
            inc_write()

    t0 = time.monotonic()
    with pytest.raises(AssertionError, match="write_ok_count=18"):
        _run_t14_probe(_noop_18_writer, _static_reader_fetch, barrier_timeout=1.0, read_timeout=0.5)
    assert time.monotonic() - t0 < 2.5

    # (b) 写线程在到达屏障前失败（模拟登录失败） -> 立即中止屏障，保留原始异常，读线程不死等
    def _fail_before_barrier(start_barrier, barrier_timeout, first_change_observed, stop_flag, inc_write):
        raise RuntimeError("T14 模拟登录失败（屏障前）")

    t1 = time.monotonic()
    with pytest.raises(RuntimeError, match="屏障前"):
        _run_t14_probe(_fail_before_barrier, _static_reader_fetch, barrier_timeout=2.0, read_timeout=2.0)
    assert time.monotonic() - t1 < 1.5

    # (c) 写线程在写入中途抛出异常 -> 读线程按超时/结束标记迅速退出，保留写线程原始异常
    def _fail_mid_write(start_barrier, barrier_timeout, first_change_observed, stop_flag, inc_write):
        start_barrier.wait(timeout=barrier_timeout)
        inc_write()
        raise RuntimeError("T14 模拟写入中途异常")

    t2 = time.monotonic()
    with pytest.raises(RuntimeError, match="写入中途异常"):
        _run_t14_probe(_fail_mid_write, _static_reader_fetch, barrier_timeout=2.0, read_timeout=2.0)
    assert time.monotonic() - t2 < 1.5

    # 4. T18：不同用户对同一作品并发执行“修改评分(3->2)”与“删除评分(5)” -> 结果应为 1 人、2.00 分
    barrier_t18 = threading.Barrier(2, timeout=10)

    def _u1_update():
        lc = make_client()
        assert lc.post("/api/auth/login", json={"username": "conc_user1", "password": "pass123456"}).status_code == 200
        barrier_t18.wait()
        return lc.put(f"/api/works/{wid}/ratings", json={"rating": 2}).status_code

    def _u2_delete():
        lc = make_client()
        assert lc.post("/api/auth/login", json={"username": "conc_user2", "password": "pass123456"}).status_code == 200
        barrier_t18.wait()
        return lc.delete(f"/api/works/{wid}/ratings").status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        r_upd = pool.submit(_u1_update)
        r_del = pool.submit(_u2_delete)
        assert r_upd.result() == 200
        assert r_del.result() == 200

    det_after_t18 = c_u1.get(f"/api/works/{wid}").json()
    assert det_after_t18["work"]["site_rating_count"] == 1
    assert det_after_t18["work"]["site_avg_rating"] == 2.00
    assert det_after_t18["rating_distribution"] == {"1": 0, "2": 1, "3": 0, "4": 0, "5": 0}

    # 5. T08：删除最后一条评分 -> 归零为 (0, NULL)，五星分布全 0，移出高分榜
    assert c_u1.delete(f"/api/works/{wid}/ratings").status_code == 200
    det_after_t08 = c_u1.get(f"/api/works/{wid}").json()
    assert det_after_t08["work"]["site_rating_count"] == 0
    assert det_after_t08["work"]["site_avg_rating"] is None
    assert det_after_t08["rating_distribution"] == {"1": 0, "2": 0, "3": 0, "4": 0, "5": 0}
    assert wid not in [it["id"] for it in c_u1.get("/api/works/leaderboard?limit=60").json()["items"]]
    assert_zero_stats_diff()


# ============================================================================
# T07、T15、T16、T20 及社区互动全路径（含取消点赞/取关/豆列编辑与移除）
# ============================================================================

def test_t07_t15_t16_t20_community_permissions_and_timestamps():
    ca, ua = register_and_login("dave_author", "戴夫")
    cb, ub = register_and_login("erin_peer", "艾琳")
    cc, uc = register_and_login("frank_peer", "弗兰克")

    works = ca.get("/api/works?category=movie&page_size=6").json()["items"]
    w1_id = works[0]["id"]
    w2_id = ca.get("/api/works?category=book&page_size=1").json()["items"][0]["id"]

    with open_test_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT updated_at FROM works WHERE id = %s;", (w1_id,))
            w1_updated_before = cur.fetchone()["updated_at"]

    res_create = ca.post(
        f"/api/works/{w1_id}/ratings",
        json={"rating": 4, "comment": "Dave 的初始短评正文", "mark_done": True},
    )
    assert res_create.status_code == 201
    cid = res_create.json()["comment"]["id"]

    with open_test_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT updated_at FROM works WHERE id = %s;", (w1_id,))
            w1_updated_after_rate = cur.fetchone()["updated_at"]
            cur.execute("SELECT updated_at FROM short_comments WHERE id = %s;", (cid,))
            sc_updated_initial = cur.fetchone()["updated_at"]

    assert w1_updated_after_rate == w1_updated_before

    # T07：本人自赞被数据库触发器 chk_comment_likes_no_self 拒绝（API 400）
    self_like = ca.post(f"/api/comments/{cid}/likes")
    assert self_like.status_code == 400
    assert self_like.json()["detail"]["constraint"] == "chk_comment_likes_no_self"

    # T07：Erin 与 Frank 并发点赞 -> 均成功 (like_count=2)，不改 updated_at；重复点赞 409；成功取消点赞 (like_count=1)
    barrier_like = threading.Barrier(2, timeout=10)

    def _peer_like(uname: str):
        lc = make_client()
        assert lc.post("/api/auth/login", json={"username": uname, "password": "pass123456"}).status_code == 200
        barrier_like.wait()
        return lc.post(f"/api/comments/{cid}/likes").status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        l1 = pool.submit(_peer_like, "erin_peer")
        l2 = pool.submit(_peer_like, "frank_peer")
        assert [l1.result(), l2.result()] == [201, 201]

    assert cb.post(f"/api/comments/{cid}/likes").status_code == 409

    # 成功取消点赞正常路径（F-COM-02）
    unlike_ok = cc.delete(f"/api/comments/{cid}/likes")
    assert unlike_ok.status_code == 200
    assert unlike_ok.json()["like_count"] == 1

    with open_test_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT like_count, updated_at FROM short_comments WHERE id = %s;", (cid,))
            sc_after_likes = cur.fetchone()
    assert sc_after_likes["like_count"] == 1
    assert sc_after_likes["updated_at"] == sc_updated_initial

    # T20：作者本人编辑短评正文 -> updated_at 显式推进，且保留 1 个赞
    time.sleep(0.05)
    upd_cm = ca.put(f"/api/comments/{cid}", json={"content": "Dave 修订后的短评正文"})
    assert upd_cm.status_code == 200
    assert upd_cm.json()["comment"]["like_count"] == 1
    with open_test_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT updated_at FROM short_comments WHERE id = %s;", (cid,))
            assert cur.fetchone()["updated_at"] > sc_updated_initial

    # 豆列创建、跨作品收录、编辑推荐语、移除条目与删除豆列正常路径（F-COM-01）
    col_res = ca.post(
        "/api/collections",
        json={
            "title": "Dave 的跨品类精选豆列",
            "description": "收录喜爱的影音书",
            "initial_items": [{"work_id": w1_id, "recommendation": "首推佳作"}],
        },
    )
    assert col_res.status_code == 201
    col_id = col_res.json()["collection"]["id"]

    assert ca.post(
        f"/api/collections/{col_id}/items",
        json={"work_id": w2_id, "recommendation": "第二部推荐"},
    ).status_code == 201
    assert ca.post(
        f"/api/collections/{col_id}/items",
        json={"work_id": w2_id, "recommendation": "重复添加"},
    ).status_code == 409

    # 修改推荐语正常路径
    edit_rec = ca.put(
        f"/api/collections/{col_id}/items/{w2_id}",
        json={"recommendation": "修订后的推荐语"},
    )
    assert edit_rec.status_code == 200
    assert edit_rec.json()["item"]["recommendation"] == "修订后的推荐语"
    # 他人可以查看豆列的两部作品及推荐语，只有创建者能修改。
    viewed = cb.get(f"/api/collections/{col_id}").json()
    assert viewed["collection"]["created_at"]
    assert {it["category"] for it in viewed["items"]} == {"movie", "book"}
    assert {it["work_id"]: it["recommendation"] for it in viewed["items"]} == {
        w1_id: "首推佳作", w2_id: "修订后的推荐语",
    }
    records = ca.get("/api/me/records").json()
    assert col_id in {col["id"] for col in records["collections"]}
    assert any(s["work_id"] == w1_id and s["status"] == "done" for s in records["statuses"])
    assert any(r["work_id"] == w1_id and r["comment_id"] == cid for r in records["reviews"])

    # 移除豆列条目正常路径
    rm_item = ca.delete(f"/api/collections/{col_id}/items/{w2_id}")
    assert rm_item.status_code == 200
    col_items_now = ca.get(f"/api/collections/{col_id}").json()["items"]
    assert [it["work_id"] for it in col_items_now] == [w1_id]

    # T16：Erin 尝试修改或删除 Dave 的短评、豆列及豆列条目 -> 全部返回 403 Forbidden
    assert cb.put(f"/api/comments/{cid}", json={"content": "篡改他人短评"}).status_code == 403
    assert cb.delete(f"/api/comments/{cid}").status_code == 403
    assert cb.put(f"/api/collections/{col_id}", json={"title": "篡改豆列", "description": None}).status_code == 403
    assert cb.post(f"/api/collections/{col_id}/items", json={"work_id": works[2]["id"]}).status_code == 403
    assert cb.delete(f"/api/collections/{col_id}/items/{w1_id}").status_code == 403
    assert cb.delete(f"/api/collections/{col_id}").status_code == 403

    # 删除豆列正常路径 & 验证 collection_items 级联清空为 0 行
    del_col_ok = ca.delete(f"/api/collections/{col_id}")
    assert del_col_ok.status_code == 200
    assert ca.get(f"/api/collections/{col_id}").status_code == 404
    with open_test_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS c FROM collection_items WHERE collection_id = %s;", (col_id,))
            assert cur.fetchone()["c"] == 0

    # T15：0 行未命中操作 -> 全部返回 404
    assert cc.put(f"/api/works/{w2_id}/ratings", json={"rating": 3}).status_code == 404
    assert cc.delete(f"/api/works/{w2_id}/ratings").status_code == 404
    assert cc.delete(f"/api/works/{w2_id}/status").status_code == 404
    assert ca.delete(f"/api/comments/{cid}/likes").status_code == 404
    assert cb.delete(f"/api/users/{ua['id']}/follow").status_code == 404
    assert ca.put("/api/comments/9999999", json={"content": "不存在的短评"}).status_code == 404

    # 关注、列表、动态时间语义与成功取关（F-COM-03 / F-COM-04）
    assert cb.post(f"/api/users/{ub['id']}/follow").status_code == 400
    assert cb.post(f"/api/users/{ua['id']}/follow").status_code == 201
    assert cb.post(f"/api/users/{ua['id']}/follow").status_code == 409

    assert len(cb.get(f"/api/users/{ub['id']}/following").json()["items"]) == 1
    assert len(cb.get(f"/api/users/{ua['id']}/followers").json()["items"]) == 1

    time.sleep(0.05)
    assert ca.post(f"/api/works/{w2_id}/ratings", json={"rating": 5}).status_code == 201
    feed1 = cb.get("/api/feed").json()["items"]
    assert feed1[0]["work_id"] == w2_id and feed1[1]["work_id"] == w1_id

    time.sleep(0.05)
    assert ca.put(f"/api/comments/{cid}", json={"content": "仅仅修正错别字不应刷动态"}).status_code == 200
    feed2 = cb.get("/api/feed").json()["items"]
    assert feed2[0]["work_id"] == w2_id and feed2[1]["work_id"] == w1_id

    # 成功取消关注正常路径
    unfollow_ok = cb.delete(f"/api/users/{ua['id']}/follow")
    assert unfollow_ok.status_code == 200
    assert cb.get(f"/api/users/{ub['id']}/following").json()["items"] == []
    assert cb.get("/api/feed").json()["items"] == []


# ============================================================================
# 并发删除阻塞回归测试：目标短评或豆列被事务 A 并发删除时，事务 B 的 PUT/DELETE 绝不能误报 200
# ============================================================================

def test_concurrent_delete_commit_and_rollback_returns_404_or_200():
    c_owner, _ = register_and_login("conc_del_owner", "并发删改作者")
    wid = c_owner.get("/api/works?page_size=2").json()["items"][0]["id"]
    assert c_owner.post(f"/api/works/{wid}/ratings", json={"rating": 4}).status_code == 201

    def _run_case(method: str, commit_delete: bool, table: str, obj_id: int, url: str, body: dict) -> int:
        # 先由 A 持有删除锁，B 在独立连接上发出写请求。
        with open_test_conn() as conn_a, ThreadPoolExecutor(max_workers=1) as pool:
            conn_a.execute(
                sql.SQL("DELETE FROM {} WHERE id = %s").format(sql.Identifier(table)),
                (obj_id,),
            )
            if method == "PUT":
                fut_b = pool.submit(c_owner.put, url, json=body)
            else:
                fut_b = pool.submit(c_owner.delete, url)

            # 无论监控查询或断言是否失败，都须在线程池等待 B 之前释放 A 的锁。
            try:
                deadline = time.monotonic() + 5.0
                with open_test_conn(autocommit=True) as mon:
                    while time.monotonic() < deadline:
                        row = mon.execute(
                            """
                            SELECT 1 FROM pg_stat_activity
                             WHERE datname = %s AND %s = ANY(pg_blocking_pids(pid))
                            """,
                            (TEST_DB_NAME, conn_a.info.backend_pid),
                        ).fetchone()
                        if row:
                            break
                        if fut_b.done():
                            pytest.fail(f"{method} {table} 未等待删除锁，提前返回 {fut_b.result().status_code}")
                        time.sleep(0.02)
                    else:
                        pytest.fail(f"未观测到客户端 B 等待事务 A 的行锁 ({method} {table})")
                if commit_delete:
                    conn_a.commit()
            finally:
                # 已提交时 rollback 为空操作，未提交时覆盖回滚分支和异常路径。
                conn_a.rollback()
            return fut_b.result(timeout=10).status_code

    def _run_comment_case(method: str, commit_delete: bool) -> int:
        cm_resp = c_owner.post(f"/api/works/{wid}/comments", json={"content": f"竞争更新-{method}-{commit_delete}"})
        assert cm_resp.status_code == 201
        cid = cm_resp.json()["comment"]["id"]
        result = _run_case(method, commit_delete, "short_comments", cid,
                           f"/api/comments/{cid}", {"content": "竞争更新"})
        if not commit_delete and method == "PUT":
            assert c_owner.delete(f"/api/comments/{cid}").status_code == 200
        return result

    def _run_collection_case(method: str, commit_delete: bool) -> int:
        col_resp = c_owner.post("/api/collections", json={"title": f"并发豆列-{method}-{commit_delete}"})
        assert col_resp.status_code == 201
        col_id = col_resp.json()["collection"]["id"]
        return _run_case(method, commit_delete, "collections", col_id,
                         f"/api/collections/{col_id}", {"title": "竞争更新豆列", "description": None})

    # 提交删除分支 -> 客户端 B 必须全部返回 404（绝不能误报 200！）
    assert _run_comment_case("PUT", commit_delete=True) == 404
    assert _run_comment_case("DELETE", commit_delete=True) == 404
    assert _run_collection_case("PUT", commit_delete=True) == 404
    assert _run_collection_case("DELETE", commit_delete=True) == 404

    # 回滚删除分支 -> 目标行恢复可用，客户端 B 全部成功返回 200
    assert _run_comment_case("PUT", commit_delete=False) == 200
    assert _run_comment_case("DELETE", commit_delete=False) == 200
    assert _run_collection_case("PUT", commit_delete=False) == 200
    assert _run_collection_case("DELETE", commit_delete=False) == 200


# ============================================================================
# T09、T10、T11：多级级联删除同步、RESTRICT 字典保护与事务中途约束失败回滚
# ============================================================================

def test_t09_t10_t11_cascades_restrict_and_tx_rollback():
    c_victim, u_victim = register_and_login("victim_user", "待清理测试用户")
    c_other, u_other = register_and_login("other_author", "互动对照用户")
    c_liker, u_liker = register_and_login("t10_liker", "T10点赞验证者")

    works = c_victim.get("/api/works?page_size=3").json()["items"]
    target_wid = works[0]["id"]

    r_other = c_other.post(
        f"/api/works/{target_wid}/ratings",
        json={"rating": 5, "comment": "Other 用户的短评"},
    )
    assert r_other.status_code == 201
    other_cid = r_other.json()["comment"]["id"]

    assert c_victim.post(
        f"/api/works/{target_wid}/ratings",
        json={"rating": 1, "comment": "Victim 的短评", "mark_done": True},
    ).status_code == 201
    assert c_victim.post(f"/api/comments/{other_cid}/likes").status_code == 201

    # T09：在数据库层删除 victim_user -> 级联清理其评分/短评/点赞/状态，作品与他人点赞数重算一致
    with open_test_conn() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("DELETE FROM users WHERE id = %s;", (u_victim["id"],))
                cur.execute("SELECT like_count FROM short_comments WHERE id = %s;", (other_cid,))
                assert cur.fetchone()["like_count"] == 0
    assert_zero_stats_diff()

    # T10：新建测试作品并挂载全部子表与互动行（含状态标记与短评点赞），删除作品后全链级联清空且保留共享字典与豆列主表
    col_keep = c_other.post("/api/collections", json={"title": "保留豆列主表测试"}).json()["collection"]
    with open_test_conn() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM tags LIMIT 1;")
                shared_tag_id = cur.fetchone()["id"]
                cur.execute("SELECT id FROM creators LIMIT 1;")
                shared_creator_id = cur.fetchone()["id"]

                cur.execute("SAVEPOINT sp_res1;")
                with pytest.raises(psycopg.errors.ForeignKeyViolation) as exc_tag:
                    cur.execute("DELETE FROM tags WHERE id = %s;", (shared_tag_id,))
                assert exc_tag.value.sqlstate == "23503"
                assert exc_tag.value.diag.constraint_name == "fk_work_tags_tag"
                cur.execute("ROLLBACK TO SAVEPOINT sp_res1;")

                cur.execute("SAVEPOINT sp_res2;")
                with pytest.raises(psycopg.errors.ForeignKeyViolation) as exc_cr:
                    cur.execute("DELETE FROM creators WHERE id = %s;", (shared_creator_id,))
                assert exc_cr.value.sqlstate == "23503"
                assert exc_cr.value.diag.constraint_name == "fk_work_creators_creator"
                cur.execute("ROLLBACK TO SAVEPOINT sp_res2;")

                cur.execute(
                    """
                    INSERT INTO works (category, douban_subject_id, title, release_year, summary, douban_rating, douban_rating_count)
                    VALUES ('book', '9990002', '待删除级联验证图书', 2023, '简介', 8.1, 200)
                    RETURNING id;
                    """
                )
                del_wid = cur.fetchone()["id"]
                cur.execute("INSERT INTO book_details (work_id, category, publisher) VALUES (%s, 'book', '测试社');", (del_wid,))
                cur.execute("INSERT INTO work_tags (work_id, tag_id) VALUES (%s, %s);", (del_wid, shared_tag_id))
                cur.execute("INSERT INTO work_creators (work_id, creator_id, role, display_order) VALUES (%s, %s, 'author', 1);", (del_wid, shared_creator_id))
                cur.execute("INSERT INTO user_work_statuses (user_id, work_id, status) VALUES (%s, %s, 'wish');", (u_other["id"], del_wid))
                cur.execute("INSERT INTO collection_items (collection_id, work_id, recommendation) VALUES (%s, %s, '测试');", (col_keep["id"], del_wid))
                cur.execute("INSERT INTO ratings (user_id, work_id, rating) VALUES (%s, %s, 4);", (u_other["id"], del_wid))
                cur.execute("INSERT INTO short_comments (user_id, work_id, content) VALUES (%s, %s, '随作品级联删除') RETURNING id;", (u_other["id"], del_wid))
                del_cid = cur.fetchone()["id"]
                cur.execute("INSERT INTO comment_likes (comment_id, user_id) VALUES (%s, %s);", (del_cid, u_liker["id"]))

                cur.execute("DELETE FROM works WHERE id = %s;", (del_wid,))

                for tbl, col in [
                    ("book_details", "work_id"),
                    ("work_tags", "work_id"),
                    ("work_creators", "work_id"),
                    ("user_work_statuses", "work_id"),
                    ("collection_items", "work_id"),
                    ("ratings", "work_id"),
                    ("short_comments", "work_id"),
                ]:
                    cur.execute(f"SELECT COUNT(*) AS c FROM {tbl} WHERE {col} = %s;", (del_wid,))
                    assert cur.fetchone()["c"] == 0, f"{tbl} 未随作品删除级联清空"
                cur.execute("SELECT COUNT(*) AS c FROM comment_likes WHERE comment_id = %s;", (del_cid,))
                assert cur.fetchone()["c"] == 0

                cur.execute("SELECT COUNT(*) AS c FROM tags WHERE id = %s;", (shared_tag_id,))
                assert cur.fetchone()["c"] == 1
                cur.execute("SELECT COUNT(*) AS c FROM creators WHERE id = %s;", (shared_creator_id,))
                assert cur.fetchone()["c"] == 1
                cur.execute("SELECT COUNT(*) AS c FROM collections WHERE id = %s;", (col_keep["id"],))
                assert cur.fetchone()["c"] == 1

    # T11：同一数据库事务内先成功写入合法评分，随后短评触发 DB 约束错误 -> 整笔回滚
    from app.db import run_db_transaction
    from fastapi import HTTPException

    before_w = c_other.get(f"/api/works/{works[2]['id']}").json()["work"]

    def _failing_composite_tx(cur):
        cur.execute(
            "INSERT INTO ratings (user_id, work_id, rating) VALUES (%s, %s, 5);",
            (u_other["id"], works[2]["id"]),
        )
        cur.execute("SELECT site_rating_count FROM works WHERE id = %s;", (works[2]["id"],))
        assert cur.fetchone()["site_rating_count"] == before_w["site_rating_count"] + 1
        cur.execute(
            "INSERT INTO short_comments (user_id, work_id, content) VALUES (%s, %s, %s);",
            (u_other["id"], works[2]["id"], "\u3000\u3000"),
        )

    with pytest.raises(HTTPException) as exc_t11:
        run_db_transaction(_failing_composite_tx)
    assert exc_t11.value.status_code == 400

    after_w = c_other.get(f"/api/works/{works[2]['id']}").json()
    assert after_w["work"]["site_rating_count"] == before_w["site_rating_count"]
    assert after_w["my_interaction"]["rating"] is None


# ============================================================================
# T12、T13、T19：顶层导入失败回滚、全内容核验的幂等重放、清洗->导入端到端创作者消歧
# ============================================================================

def test_t12_t13_t19_idempotent_seed_import_and_p10_creators():
    cfg = {**_base_pg_params(), "dbname": TEST_DB_NAME}
    seed_payload = json.loads(SEED_PATH.read_text(encoding="utf-8"))

    # 普通注册用户先产生评价、点赞与豆列业务数据，确保 T13 重放完整保留这些关键内容与 ID
    c_norm, u_norm = register_and_login("replay_guard_user", "重放保护测试者")
    sample_wid = c_norm.get("/api/works?page_size=2").json()["items"][0]["id"]
    assert c_norm.post(f"/api/works/{sample_wid}/ratings", json={"rating": 5, "comment": "普通用户原短评"}).status_code == 201
    norm_col = c_norm.post(
        "/api/collections",
        json={"title": "普通用户受保护豆列", "initial_items": [{"work_id": sample_wid, "recommendation": "必看"}]},
    ).json()["collection"]
    assert norm_col["user_id"] == u_norm["id"]

    with open_test_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT sc.id, sc.like_count
                  FROM short_comments AS sc
                  JOIN users AS u ON u.id = sc.user_id
                 WHERE u.is_seed_user = TRUE
                 LIMIT 1;
                """
            )
            seed_sc = cur.fetchone()

    assert c_norm.post(f"/api/comments/{seed_sc['id']}/likes").status_code == 201

    def _snapshot_db():
        # 课程样本很小，直接逐表比较所有字段。序列值不属于表行，回滚后允许跳号。
        with open_test_conn() as conn:
            tables = conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
            ).fetchall()
            assert len(tables) == 16
            return {
                row["tablename"]: conn.execute(
                    sql.SQL("SELECT * FROM public.{} AS r ORDER BY r").format(sql.Identifier(row["tablename"]))
                ).fetchall()
                for row in tables
            }

    snap_before = _snapshot_db()

    # 1. T12：构造含新作品的导入并在提交前体检失败 -> 顶层事务完全回滚，原库丝毫不变
    mutated_payload = json.loads(json.dumps(seed_payload))
    extra_work = json.loads(json.dumps(mutated_payload["works"][0]))
    extra_work["douban_subject_id"] = "t12_rollback_99999"
    extra_work["title"] = "不应留存的回滚作品"
    mutated_payload["works"].append(extra_work)

    with pytest.raises(RuntimeError, match="T12"):
        import_seed_payload(
            payload=mutated_payload,
            cfg=cfg,
            enforce_seed_sample_targets=True,
            inject_verify_failure=True,
        )
    assert _snapshot_db() == snap_before

    # 2. T13：使用同一份 seed_data.json 连续重放导入 -> 全量明细、标签、普通用户豆列/评分/点赞及种子短评 ID 与获赞 100% 不变
    import_seed_payload(payload=seed_payload, cfg=cfg, enforce_seed_sample_targets=True)
    assert _snapshot_db() == snap_before

    # 验证正式样本中人工核验的跨专辑同人（王菲）与双语备注（徐佳莹）在库内结构正确
    with open_test_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name, disambiguation_note FROM creators WHERE name = '王菲' AND external_ref IS NULL;")
            wf_rows = cur.fetchall()
            assert len(wf_rows) == 1
            cur.execute("SELECT COUNT(*) AS c FROM work_creators WHERE creator_id = %s;", (wf_rows[0]["id"],))
            assert cur.fetchone()["c"] == 2

            cur.execute("SELECT name, disambiguation_note FROM creators WHERE name = '徐佳莹' AND external_ref IS NULL;")
            xjy_row = cur.fetchone()
            assert xjy_row and xjy_row["disambiguation_note"] == "英文名：LaLa Hsu"

    # 校验 MANUAL_CREATOR_CURATION 原始姓名防护反例（禁止姓名不匹配时静默覆盖）
    with pytest.raises(ValueError, match="39073262.*performer.*raw_order=1.*Example A"):
        build_creator_list(
            [{"name": "Example A", "external_ref": None}, {"name": "Example B", "external_ref": None}],
            "music",
            "39073262",
            "performer",
        )

    # 3. T19 端到端全链路测试：直接从未经人工标注的原始创作者输入调用 build_creator_list -> 连续两轮导入！
    raw_homonym_authors = [
        {"name": "张伟", "external_ref": None},
        {"name": "张伟", "external_ref": None},
    ]
    raw_cross_book_homonym = [
        {"name": "张伟", "external_ref": None},
    ]
    # 使用显式人工核验规则标注同人自导自演（无官方 ID 时共享同一 canonical_key）
    t19_curation = {
        ("movie", "t19_movie_raw", "director", 1): {
            "canonical_key": "t19:manual:indie_filmmaker",
            "name": "独立影人甲",
            "disambiguation_note": None,
        },
        ("movie", "t19_movie_raw", "actor", 1): {
            "canonical_key": "t19:manual:indie_filmmaker",
            "name": "独立影人甲",
            "disambiguation_note": None,
        },
    }

    book1_creators = (
        build_creator_list(raw_homonym_authors, "book", "t19_book_raw1", "author", curation_map={})
        + build_creator_list([{"name": "佚名", "external_ref": None}], "book", "t19_book_raw1", "translator", curation_map={})
    )
    # 断言清洗函数本身保留全部 2 位同书同名无编号作者且生成不同 local_creator_key！
    assert len([c for c in book1_creators if c["role"] == "author"]) == 2
    assert book1_creators[0]["local_creator_key"] != book1_creators[1]["local_creator_key"]

    book2_creators = build_creator_list(raw_cross_book_homonym, "book", "t19_book_raw2", "author", curation_map={})
    assert book2_creators[0]["local_creator_key"] != book1_creators[0]["local_creator_key"]

    movie_creators = (
        build_creator_list([{"name": "独立影人甲", "external_ref": None}], "movie", "t19_movie_raw", "director", curation_map=t19_curation)
        + build_creator_list(
            [{"name": "独立影人甲", "external_ref": None}, {"name": "佚名", "external_ref": None}],
            "movie",
            "t19_movie_raw",
            "actor",
            curation_map=t19_curation,
        )
    )

    t19_payload = {
        "seed_users": [],
        "works": [
            {
                "category": "book",
                "douban_subject_id": "t19_book_raw1",
                "title": "清洗到入库同书同名双作者测试书",
                "alt_title": None,
                "release_year": 2021,
                "release_date_text": "2021-05",
                "cover_url": None,
                "summary": "端到端测试同书两位无编号同名作者张伟绝不被清洗误合并",
                "douban_rating": 8.2,
                "douban_rating_count": 300,
                "details": {"publisher": "测试社", "isbn": None, "pages": 260, "binding": "平装"},
                "tags": ["文学", "小说"],
                "creators": book1_creators,
                "reviews": [],
            },
            {
                "category": "book",
                "douban_subject_id": "t19_book_raw2",
                "title": "清洗到入库跨书同名作者测试书",
                "alt_title": None,
                "release_year": 2022,
                "release_date_text": "2022-03",
                "cover_url": None,
                "summary": "端到端测试跨书无编号同名作者张伟同样保持独立",
                "douban_rating": 8.0,
                "douban_rating_count": 150,
                "details": {"publisher": "测试社", "isbn": None, "pages": 200, "binding": "平装"},
                "tags": ["文学", "随笔"],
                "creators": book2_creators,
                "reviews": [],
            },
            {
                "category": "movie",
                "douban_subject_id": "t19_movie_raw",
                "title": "同人自导自演与跨作品佚名测试片",
                "alt_title": None,
                "release_year": 2022,
                "release_date_text": "2022",
                "cover_url": None,
                "summary": "端到端测试核验同人多职复用与跨作品佚名分离",
                "douban_rating": 8.5,
                "douban_rating_count": 400,
                "details": {"region": "中国", "language": "汉语普通话", "duration_text": "110分钟", "duration_minutes": 110},
                "tags": ["剧情", "独立"],
                "creators": movie_creators,
                "reviews": [],
            },
        ],
    }

    res_round1 = import_seed_payload(payload=t19_payload, cfg=cfg, enforce_seed_sample_targets=False)
    res_round2 = import_seed_payload(payload=t19_payload, cfg=cfg, enforce_seed_sample_targets=False)
    assert res_round1 == res_round2

    with open_test_conn() as conn:
        with conn.cursor() as cur:
            # 3 个无编号同名“张伟”分别独立建行（同书 2 个 + 跨书 1 个）
            cur.execute(
                """
                SELECT DISTINCT wc.creator_id
                  FROM work_creators AS wc
                  JOIN works AS w ON w.id = wc.work_id
                  JOIN creators AS cr ON cr.id = wc.creator_id
                 WHERE w.douban_subject_id IN ('t19_book_raw1', 't19_book_raw2')
                   AND cr.name = '张伟';
                """
            )
            assert len(cur.fetchall()) == 3

            # 自导自演的“独立影人甲”共享同一个 creator_id
            cur.execute(
                """
                SELECT DISTINCT wc.creator_id
                  FROM work_creators AS wc
                  JOIN works AS w ON w.id = wc.work_id
                  JOIN creators AS cr ON cr.id = wc.creator_id
                 WHERE w.douban_subject_id = 't19_movie_raw' AND cr.name = '独立影人甲';
                """
            )
            assert len(cur.fetchall()) == 1

            # 跨作品两个“佚名”各自独立 creator_id
            cur.execute(
                """
                SELECT DISTINCT wc.creator_id
                  FROM work_creators AS wc
                  JOIN works AS w ON w.id = wc.work_id
                  JOIN creators AS cr ON cr.id = wc.creator_id
                 WHERE w.douban_subject_id IN ('t19_book_raw1', 't19_movie_raw')
                   AND cr.name = '佚名';
                """
            )
            assert len(cur.fetchall()) == 2


# ============================================================================
# T17：统计列写保护触发器、全库对账与隔离库 TRUNCATE 归零触发器（置于套件末尾执行）
# ============================================================================

def test_t17_z_stats_write_guard_and_truncate_triggers():
    assert_zero_stats_diff()

    with open_test_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SAVEPOINT sp_g1;")
            with pytest.raises(psycopg.errors.CheckViolation) as exc1:
                cur.execute(
                    """
                    INSERT INTO works (
                        category, douban_subject_id, title, release_year, summary,
                        douban_rating, douban_rating_count, site_rating_count, site_avg_rating
                    )
                    VALUES ('movie', 'guard_bad_1', '伪造统计作品', 2020, '简介', 8.0, 100, 5, 4.50);
                    """
                )
            assert exc1.value.sqlstate == "23514"
            assert exc1.value.diag.constraint_name == "chk_stats_managed_by_trigger"
            cur.execute("ROLLBACK TO SAVEPOINT sp_g1;")

            cur.execute("SELECT id FROM works LIMIT 1;")
            any_wid = cur.fetchone()["id"]
            cur.execute("SAVEPOINT sp_g2;")
            with pytest.raises(psycopg.errors.CheckViolation) as exc2:
                cur.execute("UPDATE works SET site_rating_count = site_rating_count + 10 WHERE id = %s;", (any_wid,))
            assert exc2.value.diag.constraint_name == "chk_stats_managed_by_trigger"
            cur.execute("ROLLBACK TO SAVEPOINT sp_g2;")

            cur.execute("SELECT id FROM short_comments LIMIT 1;")
            any_cid = cur.fetchone()["id"]
            cur.execute("SAVEPOINT sp_g3;")
            with pytest.raises(psycopg.errors.CheckViolation) as exc3:
                cur.execute("UPDATE short_comments SET like_count = 999 WHERE id = %s;", (any_cid,))
            assert exc3.value.diag.constraint_name == "chk_stats_managed_by_trigger"
            cur.execute("ROLLBACK TO SAVEPOINT sp_g3;")
        conn.rollback()

    with open_test_conn() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("TRUNCATE TABLE comment_likes;")
                cur.execute("SELECT COUNT(*) AS c FROM short_comments WHERE like_count <> 0;")
                assert cur.fetchone()["c"] == 0

    with open_test_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SAVEPOINT sp_trunc_r;")
            with pytest.raises(psycopg.errors.FeatureNotSupported) as exc_tr:
                cur.execute("TRUNCATE TABLE ratings;")
            assert exc_tr.value.sqlstate == "0A000"
            cur.execute("ROLLBACK TO SAVEPOINT sp_trunc_r;")
        conn.rollback()

    with open_test_conn() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("TRUNCATE TABLE ratings, short_comments, comment_likes;")
                cur.execute(
                    "SELECT COUNT(*) AS c FROM works WHERE site_rating_count <> 0 OR site_avg_rating IS NOT NULL;"
                )
                assert cur.fetchone()["c"] == 0
    assert_zero_stats_diff()
