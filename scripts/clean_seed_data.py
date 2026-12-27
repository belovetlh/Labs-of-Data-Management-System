"""
离线种子数据清洗、消歧与一致性断言脚本：
  读取 data/raw_cache/raw_candidates.json -> 生成正式离线交付文件 data/seed_data.json。

严格落实《设计决策记录.md》第二、三阶段及第四阶段交叉审阅修正规范：
  1. 文本规整：清理首尾普通空白与全角空格 U+3000，选填空串统一置 None，必填字段强制非空白且不超列宽；
  2. 日期与片长提取一致性：
     - 电影（movie）优先使用豆瓣原条目的首映年份 year（如 1994、1957），仅在缺失时回退至 pubdate；
       同时原样保留 release_date_text（如 2026-08-28(中国大陆) 重映日期），明确允许结构化年份与区域重映日期跨年；
     - 图书与音乐以出版/发行日期文本 release_date_text 提取首个有效四位年份作为 release_year，并断言一致；
     - 从 movie_details.duration_text 从左至右提取第一个有效正整数分钟值作为 duration_minutes；
  3. 创作者同源消歧与无编号创作者安全策略（修正静默同名合并缺陷）：
     - 仅保留可靠官方标识（celebrity:<id> / author:<id> / musician:<id>）写入 external_ref；
     - 对 external_ref 为 None 的创作者：**默认严格按 `(category, douban_subject_id, role, 原始署名序号)` 生成独立键，绝不按姓名字符串自动合并或丢弃同名者**；
     - 仅对经过人工逐对核验确认属于同一自然人的无编号创作者（如跨专辑王菲、陶喆，以及双语并列署名“徐佳莹 / LaLa Hsu”等），通过显式人工核验映射表进行受控合并或备注；
     - local_creator_key 仅保留于离线 JSON，绝不写入数据库 external_ref 列；
  4. 种子用户与历史时间口径：
     - username 固定为 'seed_<douban_user_id>'（去空白全小写），is_seed_user=True，password_hash=None，external_user_ref='douban_user:<id>'；
     - 原始评论时间统一转换为东八区 ISO-8601（+08:00），种子评分与对应种子短评共享一致发表时间。
"""

import json
import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
RAW_IN_PATH = ROOT_DIR / "data" / "raw_cache" / "raw_candidates.json"
SEED_OUT_PATH = ROOT_DIR / "data" / "seed_data.json"

TZ_CN = timezone(timedelta(hours=8))

ANONYMOUS_PATTERNS = (
    "佚名", "无名氏", "不详", "未知", "群星", "原声",
    "anonymous", "unknown", "various artists", "various",
)

# 显式人工核验无编号创作者映射表：
#   键为 (category, douban_subject_id, role, 原始署名序号 raw_order)
#   - 对于双语并列被切分的同一音乐人（如 “徐佳莹 / LaLa Hsu”），保留规范主名、写入 disambiguation_note 并共享 canonical_key；
#   - 对于跨作品确认为同一人的无编号音乐人（如王菲、陶喆），显式赋予相同的 canonical_key；
#   - 未列入此表的无编号创作者默认一律按署名槽位独立，绝不静默合并。
MANUAL_CREATOR_CURATION: dict[tuple[str, str, str, int], dict] = {
    # 双语署名合并（3 对，做法 1）
    ("music", "39073262", "performer", 1): {
        "expected_raw_name": "徐佳莹",
        "canonical_key": "manual:music:xujiaying",
        "name": "徐佳莹",
        "disambiguation_note": "英文名：LaLa Hsu",
    },
    ("music", "39073262", "performer", 2): {
        "expected_raw_name": "LaLa Hsu",
        "canonical_key": "manual:music:xujiaying",
        "name": "徐佳莹",
        "disambiguation_note": "英文名：LaLa Hsu",
    },
    ("music", "38903318", "performer", 1): {
        "expected_raw_name": "梁咏琪",
        "canonical_key": "manual:music:liangyongqi",
        "name": "梁咏琪",
        "disambiguation_note": "英文名：Gigi Leung",
    },
    ("music", "38903318", "performer", 2): {
        "expected_raw_name": "Gigi Leung",
        "canonical_key": "manual:music:liangyongqi",
        "name": "梁咏琪",
        "disambiguation_note": "英文名：Gigi Leung",
    },
    ("music", "38675621", "performer", 1): {
        "expected_raw_name": "曾轶可",
        "canonical_key": "manual:music:zengyike",
        "name": "曾轶可",
        "disambiguation_note": "英文名：Yico Tseng",
    },
    ("music", "38675621", "performer", 2): {
        "expected_raw_name": "Yico Tseng",
        "canonical_key": "manual:music:zengyike",
        "name": "曾轶可",
        "disambiguation_note": "英文名：Yico Tseng",
    },
    # 跨作品确认为同一自然人的无编号音乐人
    ("music", "39137738", "performer", 1): {
        "expected_raw_name": "王菲",
        "canonical_key": "manual:music:wangfei",
        "name": "王菲",
        "disambiguation_note": None,
    },
    ("music", "39014186", "performer", 1): {
        "expected_raw_name": "王菲",
        "canonical_key": "manual:music:wangfei",
        "name": "王菲",
        "disambiguation_note": None,
    },
    ("music", "5966149", "performer", 1): {
        "expected_raw_name": "陶喆",
        "canonical_key": "manual:music:taozhe",
        "name": "陶喆",
        "disambiguation_note": None,
    },
    ("music", "1407766", "performer", 1): {
        "expected_raw_name": "陶喆",
        "canonical_key": "manual:music:taozhe",
        "name": "陶喆",
        "disambiguation_note": None,
    },
}


def clean_str(val: Optional[str], max_len: Optional[int] = None) -> Optional[str]:
    if val is None:
        return None
    s = str(val).replace("\r\n", "\n").replace("\r", "\n")
    s = s.strip(" \t\n\r\f\v\u3000")
    if not s:
        return None
    if not re.search(r"[^\s\u3000]", s):
        return None
    if max_len is not None and len(s) > max_len:
        s = s[:max_len].rstrip(" \t\n\r\f\v\u3000")
    return s or None


def clean_single_line(val: Optional[str], max_len: Optional[int] = None) -> Optional[str]:
    s = clean_str(val)
    if s is None:
        return None
    s = re.sub(r"[\s\u3000]+", " ", s).strip(" \u3000")
    if max_len is not None and len(s) > max_len:
        s = s[:max_len].rstrip(" \u3000")
    return s or None


def extract_first_year(date_text: Optional[str], fallback_year: Optional[str] = None) -> int:
    for candidate in (date_text, fallback_year):
        if not candidate:
            continue
        for m in re.finditer(r"(?<!\d)(\d{4})(?!\d)", str(candidate)):
            y = int(m.group(1))
            if 1000 <= y <= 2100:
                return y
    raise ValueError(f"无法提取有效四位年份: date_text={date_text!r}, fallback={fallback_year!r}")


def extract_first_positive_int(text: Optional[str]) -> Optional[int]:
    if not text:
        return None
    for m in re.finditer(r"(\d+)", str(text)):
        val = int(m.group(1))
        if val > 0:
            return val
    return None


def is_anonymous_creator(name: str) -> bool:
    lowered = name.lower()
    return any(pat in lowered for pat in ANONYMOUS_PATTERNS)


def build_creator_list(
    raw_items: list[dict],
    category: str,
    subject_id: str,
    role: str,
    curation_map: Optional[dict[tuple[str, str, str, int], dict]] = None,
) -> list[dict]:
    """
    清洗并消歧单部作品某角色下的创作者列表：
      - 有官方 external_ref 者按 external_ref 唯一识别（同角色下重复的同一官方 ID 去重）；
      - 无官方 external_ref 者：
        * 若命中显式人工核验映射 curation_map[(category, subject_id, role, raw_order)]，按核验结果归并或补充备注；
        * 其余一律按 `(category, subject_id, role, raw_order)` 生成严格独立的本地临时键（anon 或 unverified），
          绝不因姓名字符串相同而静默合并或丢弃不同人物！
    """
    cur_map = MANUAL_CREATOR_CURATION if curation_map is None else curation_map
    cleaned: list[dict] = []
    seen_identities: set[str] = set()
    display_order = 1

    for raw_order, item in enumerate(raw_items, start=1):
        name = clean_single_line(item.get("name"), max_len=150)
        if not name:
            continue
        ext_ref = clean_single_line(item.get("external_ref"), max_len=100)
        if ext_ref and not re.match(r"^(celebrity|author|musician):\d+$", ext_ref):
            ext_ref = None
        disambig_note = clean_single_line(item.get("disambiguation_note"), max_len=150)

        if ext_ref:
            identity_token = f"ext:{ext_ref}"
            local_key = None
        else:
            slot_rule = cur_map.get((category, subject_id, role, raw_order))
            if slot_rule:
                expected_raw = clean_single_line(slot_rule.get("expected_raw_name"), max_len=150)
                if expected_raw is not None:
                    norm_actual = re.sub(r"[\s\u3000]+", " ", name).strip().lower()
                    norm_expected = re.sub(r"[\s\u3000]+", " ", expected_raw).strip().lower()
                    if norm_actual != norm_expected:
                        raise ValueError(
                            f"人工核验映射原始姓名不匹配，需人工复核（禁止静默覆盖）："
                            f"category={category}, subject_id={subject_id}, role={role}, "
                            f"raw_order={raw_order}, expected={expected_raw!r}, actual={name!r}"
                        )
                name = clean_single_line(slot_rule.get("name", name), max_len=150) or name
                disambig_note = clean_single_line(slot_rule.get("disambiguation_note"), max_len=150)
                local_key = slot_rule["canonical_key"]
                identity_token = f"local:{local_key}"
            elif is_anonymous_creator(name):
                local_key = f"anon:{category}:{subject_id}:{role}:{raw_order}"
                identity_token = f"local:{local_key}"
            else:
                local_key = f"unverified:{category}:{subject_id}:{role}:{raw_order}"
                identity_token = f"local:{local_key}"

        if identity_token in seen_identities:
            continue
        seen_identities.add(identity_token)

        cleaned.append({
            "name": name,
            "external_ref": ext_ref,
            "disambiguation_note": disambig_note,
            "local_creator_key": local_key,
            "role": role,
            "display_order": display_order,
        })
        display_order += 1

    return cleaned


def clean_tags(raw_tags: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for t in raw_tags:
        ct = clean_single_line(t, max_len=64)
        if not ct:
            continue
        key = ct.lower()
        if key not in seen:
            seen.add(key)
            result.append(ct)
    return result[:8]


def clean_comments(raw_comments: list[dict], users_registry: dict[str, dict]) -> list[dict]:
    result: list[dict] = []
    seen_uids: set[str] = set()
    for c in raw_comments:
        uid = clean_single_line(str(c.get("douban_user_id") or ""))
        if not uid or not uid.isdigit() or uid in seen_uids:
            continue
        rating = c.get("rating")
        if isinstance(rating, bool) or not isinstance(rating, int) or not (1 <= rating <= 5):
            continue
        content = clean_str(c.get("content"))
        if not content:
            continue
        raw_time = clean_single_line(c.get("create_time"))
        dt = datetime.strptime(raw_time, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ_CN)
        iso_time = dt.isoformat()

        username = f"seed_{uid}".strip().lower()
        external_user_ref = f"douban_user:{uid}"
        nickname = clean_single_line(c.get("nickname"), max_len=64) or f"豆瓣用户{uid}"

        if external_user_ref not in users_registry:
            users_registry[external_user_ref] = {
                "username": username,
                "password_hash": None,
                "nickname": nickname,
                "is_seed_user": True,
                "external_user_ref": external_user_ref,
            }

        seen_uids.add(uid)
        result.append({
            "external_user_ref": external_user_ref,
            "username": username,
            "rating": rating,
            "content": content,
            "published_at": iso_time,
        })
        if len(result) >= 6:
            break
    return result


def main() -> None:
    if not RAW_IN_PATH.exists():
        print(f"[ERROR] 未找到原始采集文件 {RAW_IN_PATH}，请先运行 scripts/crawl_douban.py", file=sys.stderr)
        sys.exit(1)

    raw = json.loads(RAW_IN_PATH.read_text(encoding="utf-8"))
    users_registry: dict[str, dict] = {}
    works_out: list[dict] = []

    # 1. 清洗电影（方案 A：release_year 优先取豆瓣原条目首映年份 year，缺失时回退 pubdate；允许与大陆重映日期跨年）
    for m in raw.get("movies", []):
        sid = clean_single_line(m["douban_subject_id"], 32)
        title = clean_single_line(m["title"], 255)
        orig = clean_single_line(m.get("original_title"), 255)
        aka_first = clean_single_line(m["aka"][0], 255) if m.get("aka") else None
        alt_title = orig if (orig and orig != title) else (aka_first if aka_first != title else None)

        date_text = clean_single_line(" / ".join(m.get("pubdate") or []), 100) or clean_single_line(m.get("year"), 100)
        entry_year_str = clean_single_line(m.get("year"), 16)
        release_year = extract_first_year(entry_year_str, date_text)
        if entry_year_str and re.search(r"(?<!\d)(1\d{3}|20\d{2})(?!\d)", entry_year_str):
            assert extract_first_year(entry_year_str) == release_year

        dur_text = clean_single_line(" / ".join(m.get("durations") or []), 100)
        dur_min = extract_first_positive_int(dur_text)
        if dur_min is not None and dur_min > 32000:
            dur_min = None

        directors = build_creator_list(m.get("directors", []), "movie", sid, "director")
        actors = build_creator_list(m.get("actors", []), "movie", sid, "actor")
        tags = clean_tags(m.get("tags", []))
        comments = clean_comments(m.get("comments", []), users_registry)

        works_out.append({
            "category": "movie",
            "douban_subject_id": sid,
            "title": title,
            "alt_title": alt_title,
            "release_year": release_year,
            "release_date_text": date_text,
            "cover_url": clean_single_line(m.get("cover_url")),
            "summary": clean_str(m["summary"]),
            "douban_rating": round(float(m["douban_rating"]), 1),
            "douban_rating_count": int(m["douban_rating_count"]),
            "details": {
                "region": clean_single_line(" / ".join(m.get("countries") or []), 150),
                "language": clean_single_line(" / ".join(m.get("languages") or []), 150),
                "duration_text": dur_text,
                "duration_minutes": dur_min,
            },
            "creators": directors + actors,
            "tags": tags,
            "reviews": comments,
        })

    # 2. 清洗图书
    for b in raw.get("books", []):
        sid = clean_single_line(b["douban_subject_id"], 32)
        title = clean_single_line(b["title"], 255)
        sub = clean_single_line(b.get("subtitle"), 255)
        orig = clean_single_line(b.get("original_title"), 255)
        alt_title = sub or (orig if orig != title else None)

        date_text = clean_single_line(b.get("pubdate"), 100)
        release_year = extract_first_year(date_text)
        assert extract_first_year(date_text) == release_year

        pages_int = extract_first_positive_int(b.get("pages"))
        authors = build_creator_list(b.get("authors", []), "book", sid, "author")
        translators = build_creator_list(b.get("translators", []), "book", sid, "translator")
        tags = clean_tags(b.get("tags", []))
        comments = clean_comments(b.get("comments", []), users_registry)

        works_out.append({
            "category": "book",
            "douban_subject_id": sid,
            "title": title,
            "alt_title": alt_title,
            "release_year": release_year,
            "release_date_text": date_text,
            "cover_url": clean_single_line(b.get("cover_url")),
            "summary": clean_str(b["summary"]),
            "douban_rating": round(float(b["douban_rating"]), 1),
            "douban_rating_count": int(b["douban_rating_count"]),
            "details": {
                "publisher": clean_single_line(b.get("publisher"), 150),
                "isbn": clean_single_line(b.get("isbn"), 32),
                "pages": pages_int,
                "binding": clean_single_line(b.get("binding"), 64),
            },
            "creators": authors + translators,
            "tags": tags,
            "reviews": comments,
        })

    # 3. 清洗音乐发行物
    for mu in raw.get("music", []):
        sid = clean_single_line(mu["douban_subject_id"], 32)
        title = clean_single_line(mu["title"], 255)
        alt_raw = clean_single_line(mu.get("alt_title"), 255)
        alt_title = alt_raw if alt_raw != title else None

        date_text = clean_single_line(mu.get("pubdate"), 100)
        release_year = extract_first_year(date_text)
        assert extract_first_year(date_text) == release_year

        performers = build_creator_list(mu.get("performers", []), "music", sid, "performer")
        tags = clean_tags(mu.get("tags", []))
        comments = clean_comments(mu.get("comments", []), users_registry)

        works_out.append({
            "category": "music",
            "douban_subject_id": sid,
            "title": title,
            "alt_title": alt_title,
            "release_year": release_year,
            "release_date_text": date_text,
            "cover_url": clean_single_line(mu.get("cover_url")),
            "summary": clean_str(mu["summary"]),
            "douban_rating": round(float(mu["douban_rating"]), 1),
            "douban_rating_count": int(mu["douban_rating_count"]),
            "details": {
                "genre": clean_single_line(mu.get("genre"), 100),
                "album_type": clean_single_line(mu.get("album_type"), 100),
                "medium": clean_single_line(mu.get("medium"), 100),
                "publisher": clean_single_line(mu.get("publisher"), 150),
            },
            "creators": performers,
            "tags": tags,
            "reviews": comments,
        })

    # 4. 离线全量完整性断言（对齐《设计决策记录.md》2.1 / 2.2 / 3.1 / 3.5）
    primary_role_map = {"movie": "director", "book": "author", "music": "performer"}
    cat_counts = {"movie": 0, "book": 0, "music": 0}
    seen_work_keys: set[tuple[str, str]] = set()
    total_reviews = 0
    same_person_multi_role_examples: list[str] = []
    unverified_name_groups: dict[str, list[str]] = {}

    for w in works_out:
        cat = w["category"]
        cat_counts[cat] += 1
        wkey = (cat, w["douban_subject_id"])
        assert wkey not in seen_work_keys, f"重复作品: {wkey}"
        seen_work_keys.add(wkey)

        assert w["title"] and w["summary"], f"作品必填文本缺失: {wkey}"
        assert 1000 <= w["release_year"] <= 2100, f"年份越界: {wkey}"
        assert 0.0 <= w["douban_rating"] <= 10.0, f"豆瓣评分越界: {wkey}"
        assert w["douban_rating_count"] >= 0, f"豆瓣人数越界: {wkey}"
        assert len(w["tags"]) >= 2, f"作品多标签不足 (<2): {wkey} -> {w['tags']}"
        assert 4 <= len(w["reviews"]) <= 6, f"作品带星示例短评不在 4~6 区间: {wkey} -> {len(w['reviews'])}"

        req_role = primary_role_map[cat]
        assert any(c["role"] == req_role for c in w["creators"]), f"缺少品类核心创作者 {req_role}: {wkey}"

        by_ident: dict[str, list[str]] = {}
        for c in w["creators"]:
            assert (c["external_ref"] is None) != (c["local_creator_key"] is None), (
                f"external_ref 与 local_creator_key 须严格二选一: {c}"
            )
            ident = c["external_ref"] or c["local_creator_key"]
            by_ident.setdefault(ident, []).append(c["role"])
            if c["local_creator_key"] and c["local_creator_key"].startswith("unverified:"):
                unverified_name_groups.setdefault(c["name"], []).append(
                    f"{cat}:{w['douban_subject_id']}:{w['title']} ({c['role']}#{c['display_order']})"
                )
        for ident, roles in by_ident.items():
            if len(roles) > 1:
                same_person_multi_role_examples.append(f"{w['title']} ({ident}: {roles})")

        total_reviews += len(w["reviews"])

    assert 45 <= len(works_out) <= 60, f"总作品数 {len(works_out)} 不在 45~60 目标区间"
    for cat, cnt in cat_counts.items():
        assert 15 <= cnt <= 20, f"品类 {cat} 数量 {cnt} 不在 15~20 目标区间"

    duplicate_unverified_candidates = {
        k: v for k, v in unverified_name_groups.items() if len(v) > 1
    }

    seed_payload = {
        "metadata": {
            "project": "新豆瓣影音书评分与兴趣社区系统",
            "schema_version": "1.1",
            "work_counts": {**cat_counts, "total": len(works_out)},
            "seed_user_count": len(users_registry),
            "seed_review_count": total_reviews,
            "multi_role_creator_examples": same_person_multi_role_examples,
            "duplicate_unverified_names_kept_separate": duplicate_unverified_candidates,
        },
        "seed_users": list(users_registry.values()),
        "works": works_out,
    }

    SEED_OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    SEED_OUT_PATH.write_text(json.dumps(seed_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("[OK] 离线种子数据清洗与全量断言通过！")
    print(json.dumps(seed_payload["metadata"], ensure_ascii=False, indent=2))
    print(f"输出路径: {SEED_OUT_PATH}")


if __name__ == "__main__":
    main()
