"""
豆瓣三品类（电影 / 图书 / 音乐）公开样本合规采集脚本。
设计遵循《设计决策记录.md》第一～三阶段规范：
  1. 绝不破解或绕过任何验证码 / sec.douban.com 安全挑战；遇到非 200 或风控跳转立即安全跳过；
  2. 请求间隔温和限速（1.2s ~ 1.8s），所有原始响应缓存至 data/raw_cache/（已加入 .gitignore），支持断点续跑；
  3. 电影（movie）：通过 Top 250 公开列表发现候选，结合移动端公开接口获取详情、演职员官方 celebrity ID、类型/标签及带星短评；
  4. 图书（book）与音乐（music）：通过公开分类标签页（/tag/<标签>）交叉采集建立真实 subject_id -> 多标签映射，
     结合桌面详情页（提取 #info 结构化字段及图书 /author/<id> 官方作者编号，音乐排除 /albums/<id> 版本聚合链接）
     与移动端公开短评接口（获取永久数字 user.id、1~5 星评分及精确发表时间）；
  5. 原始候选汇总输出至 data/raw_cache/raw_candidates.json，供 scripts/clean_seed_data.py 清洗生成正式离线文件 data/seed_data.json。
"""

import hashlib
import json
import os
import random
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Optional

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT_DIR / "data" / "raw_cache"
HTML_CACHE_DIR = CACHE_DIR / "html"
JSON_CACHE_DIR = CACHE_DIR / "json"
RAW_OUT_PATH = CACHE_DIR / "raw_candidates.json"

TARGET_PER_CATEGORY = 18  # 三品类各 18 条，合计 54 条（处于 45~60 条目标区间正中）

BOOK_TAGS = [
    "小说", "文学", "经典", "中国文学", "外国文学", "历史",
    "科幻", "推理", "日本文学", "哲学", "社会学", "散文",
    "传记", "心理", "古典文学", "名著",
]

MUSIC_TAGS = [
    "流行", "摇滚", "民谣", "华语", "欧美", "经典",
    "原声", "独立", "电子", "爵士", "R&B", "英伦",
    "说唱", "台湾", "香港", "日本",
]


class PoliteFetcher:
    def __init__(self) -> None:
        load_dotenv(ROOT_DIR / ".env")
        HTML_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        JSON_CACHE_DIR.mkdir(parents=True, exist_ok=True)

        cookie = (os.getenv("DOUBAN_COOKIE") or "").strip()

        self.desktop_session = requests.Session()
        self.desktop_session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        })
        if cookie:
            self.desktop_session.headers["Cookie"] = cookie

        self.mobile_session = requests.Session()
        self.mobile_session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                "Version/16.6 Mobile/15E148 Safari/604.1"
            ),
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        })
        if cookie:
            self.mobile_session.headers["Cookie"] = cookie

    @staticmethod
    def _sleep() -> None:
        time.sleep(random.uniform(1.15, 1.65))

    def get_html(self, url: str, cache_key: str) -> Optional[str]:
        safe_name = re.sub(r"[^a-zA-Z0-9_\-\u4e00-\u9fff]", "_", cache_key)
        h = hashlib.md5(url.encode("utf-8")).hexdigest()[:8]
        cache_path = HTML_CACHE_DIR / f"{safe_name}_{h}.html"
        if cache_path.exists():
            return cache_path.read_text(encoding="utf-8")

        self._sleep()
        try:
            resp = self.desktop_session.get(url, timeout=18, allow_redirects=True)
        except requests.RequestException as exc:
            print(f"[WARN] HTML 请求异常 {url}: {exc}")
            return None

        if resp.status_code != 200 or "sec.douban.com" in resp.url:
            print(f"[SKIP] 访问受限或非 200 ({resp.status_code} -> {resp.url})，合规跳过: {url}")
            return None

        text = resp.text
        if "<title>禁止访问</title>" in text or "sec.douban.com" in text[:1500]:
            print(f"[SKIP] 页面检测到访问限制提示，合规跳过: {url}")
            return None

        cache_path.write_text(text, encoding="utf-8")
        return text

    def get_rexxar_json(self, url: str, referer: str, cache_key: str) -> Optional[dict]:
        safe_name = re.sub(r"[^a-zA-Z0-9_\-]", "_", cache_key)
        cache_path = JSON_CACHE_DIR / f"{safe_name}.json"
        if cache_path.exists():
            try:
                return json.loads(cache_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass

        self._sleep()
        try:
            resp = self.mobile_session.get(
                url,
                headers={"Referer": referer},
                timeout=18,
                allow_redirects=True,
            )
        except requests.RequestException as exc:
            print(f"[WARN] JSON 请求异常 {url}: {exc}")
            return None

        if resp.status_code != 200 or "sec.douban.com" in resp.url:
            print(f"[SKIP] 接口受限或非 200 ({resp.status_code} -> {resp.url})，合规跳过: {url}")
            return None

        try:
            data = resp.json()
        except ValueError:
            print(f"[SKIP] 接口未返回有效 JSON，合规跳过: {url}")
            return None

        if isinstance(data, dict) and data.get("code") and not data.get("title") and "interests" not in data and "items" not in data:
            print(f"[SKIP] 接口返回业务错误 {data.get('code')}: {data.get('msg')} ({url})")
            return None

        cache_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return data


def parse_info_block(info_div) -> tuple[dict[str, str], dict[str, list[tuple[str, Optional[str]]]]]:
    """
    解析豆瓣读书 / 音乐详情页 #info 区块：
      - kv_text: 字段名 -> 纯文本值（如 '出版社' -> '人民文学出版社'）
      - kv_links: 字段名 -> [(链接文本, href), ...]（用于精确提取作者/译者/表演者官方链接）
    """
    kv_text: dict[str, str] = {}
    kv_links: dict[str, list[tuple[str, Optional[str]]]] = {}
    if not info_div:
        return kv_text, kv_links

    # 豆瓣 #info 中有两种常见结构：
    #   结构 A: <span><span class="pl">作者</span>: <a href="...">...</a> / <a ...>...</a></span>
    #   结构 B: <span class="pl">出版社:</span> 人民文学出版社 <br/>
    for pl in info_div.find_all("span", class_="pl"):
        raw_label = re.sub(r"\s+", " ", pl.get_text(" ", strip=True)).rstrip(":：").strip()
        if not raw_label:
            continue

        parent = pl.parent
        if parent and parent != info_div and parent.name == "span":
            # 结构 A：整个字段包裹在外层 span 内
            links = [
                (re.sub(r"\s+", " ", a.get_text(" ", strip=True)), a.get("href"))
                for a in parent.find_all("a")
                if re.sub(r"\s+", " ", a.get_text(" ", strip=True))
            ]
            full_txt = re.sub(r"\s+", " ", parent.get_text(" ", strip=True))
            val_txt = re.sub(rf"^{re.escape(raw_label)}\s*[:：]\s*", "", full_txt).strip()
            if val_txt:
                kv_text[raw_label] = val_txt
            if links:
                kv_links[raw_label] = links
        else:
            # 结构 B：向后遍历兄弟节点直至 <br> 或下一个 span.pl
            parts: list[str] = []
            links = []
            sib = pl.next_sibling
            while sib is not None:
                if getattr(sib, "name", None) == "br":
                    break
                if getattr(sib, "name", None) == "span" and "pl" in (sib.get("class") or []):
                    break
                if getattr(sib, "name", None) == "a":
                    a_txt = re.sub(r"\s+", " ", sib.get_text(" ", strip=True))
                    if a_txt:
                        links.append((a_txt, sib.get("href")))
                        parts.append(a_txt)
                elif hasattr(sib, "get_text"):
                    t = re.sub(r"\s+", " ", sib.get_text(" ", strip=True))
                    if t:
                        parts.append(t)
                else:
                    t = re.sub(r"\s+", " ", str(sib)).strip()
                    if t:
                        parts.append(t)
                sib = sib.next_sibling

            val_txt = re.sub(r"^[:：]\s*", "", " ".join(parts)).strip()
            if val_txt:
                kv_text[raw_label] = val_txt
            if links:
                kv_links[raw_label] = links

    return kv_text, kv_links


def extract_html_summary(soup: BeautifulSoup) -> Optional[str]:
    candidates = [
        soup.select_one("#link-report-intra span.all.hidden .intro"),
        soup.select_one("#link-report span.all.hidden .intro"),
        soup.select_one("#link-report-intra span.all.hidden"),
        soup.select_one("#link-report span.all.hidden"),
        soup.select_one("span[property='v:summary']"),
        soup.select_one("#link-report-intra .intro"),
        soup.select_one("#link-report .intro"),
    ]
    for el in candidates:
        if not el:
            continue
        # 过滤掉“(展开全部)”按钮文本
        txt = "\n".join(
            re.sub(r"[ \t]+", " ", p.strip())
            for p in el.get_text("\n").splitlines()
            if p.strip() and "展开全部" not in p
        ).strip()
        if len(txt) >= 15:
            return txt
    return None


def extract_starred_comments(interests_data: Optional[dict]) -> list[dict]:
    """从 rexxar /interests 响应提取带 1~5 星整数评分、有效用户数字 ID、时间与非空正文的短评。"""
    if not interests_data or not isinstance(interests_data.get("interests"), list):
        return []
    results: list[dict] = []
    seen_users: set[str] = set()
    for item in interests_data["interests"]:
        if not isinstance(item, dict):
            continue
        rating_obj = item.get("rating")
        if not isinstance(rating_obj, dict):
            continue
        val = rating_obj.get("value")
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        star = int(val)
        if star != val or not (1 <= star <= 5):
            continue

        comment_txt = (item.get("comment") or "").replace("\u3000", " ").strip()
        if not comment_txt:
            continue

        user_obj = item.get("user") or {}
        uid = str(user_obj.get("id") or "").strip()
        if not uid or not uid.isdigit() or uid in seen_users:
            continue

        ctime = str(item.get("create_time") or "").strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$", ctime):
            continue

        seen_users.add(uid)
        results.append({
            "douban_comment_id": str(item.get("id") or ""),
            "douban_user_id": uid,
            "nickname": (user_obj.get("name") or "").replace("\u3000", " ").strip() or f"豆瓣用户{uid}",
            "rating": star,
            "content": comment_txt,
            "create_time": ctime,
        })
    return results


def crawl_movies(fetcher: PoliteFetcher) -> list[dict]:
    print("\n=== [1/3] 采集电影（movie）样本 ===")
    candidate_ids: list[str] = []
    for start in (0, 25):
        html = fetcher.get_html(f"https://movie.douban.com/top250?start={start}", f"movie_top250_{start}")
        if not html:
            continue
        for sid in re.findall(r"https://movie\.douban\.com/subject/(\d+)/", html):
            if sid not in candidate_ids:
                candidate_ids.append(sid)

    print(f"[INFO] 电影候选池共发现 {len(candidate_ids)} 个条目，目标精选 {TARGET_PER_CATEGORY} 条。")
    movies: list[dict] = []
    for sid in candidate_ids:
        if len(movies) >= TARGET_PER_CATEGORY:
            break
        referer = f"https://m.douban.com/movie/subject/{sid}/"
        detail = fetcher.get_rexxar_json(
            f"https://m.douban.com/rexxar/api/v2/movie/{sid}?for_mobile=1",
            referer,
            f"movie_detail_{sid}",
        )
        if not detail:
            continue
        credits = fetcher.get_rexxar_json(
            f"https://m.douban.com/rexxar/api/v2/movie/{sid}/credits",
            referer,
            f"movie_credits_{sid}",
        )
        interests = fetcher.get_rexxar_json(
            f"https://m.douban.com/rexxar/api/v2/movie/{sid}/interests?count=25&order_by=hot&start=0&for_mobile=1",
            referer,
            f"movie_interests_{sid}",
        )

        comments = extract_starred_comments(interests)
        summary = (detail.get("intro") or "").strip()
        rating_info = detail.get("rating") or {}
        raw_tags = list(detail.get("genres") or []) + [
            t.get("name") for t in (detail.get("tags") or []) if isinstance(t, dict) and t.get("name")
        ]

        directors: list[dict] = []
        actors: list[dict] = []
        for item in (credits or {}).get("items", []):
            if not isinstance(item, dict):
                continue
            cname = (item.get("name") or "").strip()
            if not cname:
                continue
            cid = str(item.get("id") or "").strip()
            ext_ref = f"celebrity:{cid}" if cid.isdigit() else None
            char_desc = str(item.get("character") or "")
            if char_desc.startswith("导演") or "Director" in char_desc:
                directors.append({"name": cname, "external_ref": ext_ref})
            elif char_desc.startswith("演员") or char_desc.startswith("配音") or "Actor" in char_desc or "Voice" in char_desc:
                if len(actors) < 5:
                    actors.append({"name": cname, "external_ref": ext_ref})

        # 若 /credits 未返回导演则回退 detail.directors（无外部 ID）
        if not directors:
            for d_item in detail.get("directors") or []:
                if isinstance(d_item, dict) and d_item.get("name"):
                    directors.append({"name": d_item["name"].strip(), "external_ref": None})

        if not summary or not directors or len(raw_tags) < 2 or len(comments) < 4 or not rating_info.get("value"):
            print(f"[SKIP] 电影 {sid} 字段或带星短评不足，跳过。")
            continue

        movies.append({
            "category": "movie",
            "douban_subject_id": sid,
            "title": detail.get("title"),
            "original_title": detail.get("original_title"),
            "aka": detail.get("aka") or [],
            "year": detail.get("year"),
            "pubdate": detail.get("pubdate") or [],
            "cover_url": (detail.get("pic") or {}).get("normal") or (detail.get("pic") or {}).get("large"),
            "summary": summary,
            "douban_rating": rating_info.get("value"),
            "douban_rating_count": rating_info.get("count"),
            "countries": detail.get("countries") or [],
            "languages": detail.get("languages") or [],
            "durations": detail.get("durations") or [],
            "tags": raw_tags,
            "directors": directors,
            "actors": actors,
            "comments": comments[:6],
        })
        print(f"  [OK] ({len(movies)}/{TARGET_PER_CATEGORY}) 电影 {sid}: {detail.get('title')} | 导演={len(directors)} 主演={len(actors)} 标签={len(raw_tags)} 短评={len(comments[:6])}")

    return movies


def discover_tagged_subjects(fetcher: PoliteFetcher, domain: str, tag_list: list[str]) -> tuple[dict[str, list[str]], dict[str, int]]:
    """通过公开 /tag/<标签>?type=T 与 ?type=S 页面构建 subject_id -> 真实豆瓣标签列表 与 评价人数粗排权重。"""
    tag_map: dict[str, list[str]] = {}
    vote_hint: dict[str, int] = {}
    for tag in tag_list:
        encoded = urllib.parse.quote(tag)
        for sort_type in ("T", "S"):
            url = f"https://{domain}.douban.com/tag/{encoded}?type={sort_type}"
            html = fetcher.get_html(url, f"{domain}_tag_{tag}_{sort_type}")
            if not html:
                continue
            soup = BeautifulSoup(html, "lxml")
            for a in soup.find_all("a", href=re.compile(rf"https://{domain}\.douban\.com/subject/\d+/")):
                m = re.search(r"/subject/(\d+)/", a.get("href", ""))
                if not m:
                    continue
                sid = m.group(1)
                tag_map.setdefault(sid, [])
                if tag not in tag_map[sid]:
                    tag_map[sid].append(tag)

                # 尝试读取列表项附近的评价人数用于优先挑选大众熟知条目
                li = a.find_parent(["li", "tr", "div"])
                if li and sid not in vote_hint:
                    vm = re.search(r"\((\d+)人评价\)", li.get_text(" ", strip=True))
                    if vm:
                        vote_hint[sid] = int(vm.group(1))
    return tag_map, vote_hint


def parse_creator_names_and_refs(
    raw_text: Optional[str],
    links: list[tuple[str, Optional[str]]],
    id_prefix: str,
    href_regex: str,
) -> list[dict]:
    """
    从豆瓣 #info 提取创作者列表：
      - 仅当 href 严格匹配官方人物路径（如图书 /author/\\d+、音乐 /musician/\\d+）时写入 external_ref；
      - 绝不将音乐 /albums/\\d+ 或 /search/... 当作人物 ID！
    """
    creators: list[dict] = []
    if links:
        for name_txt, href in links:
            clean_name = re.sub(r"\s+", " ", (name_txt or "")).strip()
            if not clean_name or clean_name in ("全部", "更多"):
                continue
            ext_ref = None
            if href:
                m = re.search(href_regex, href)
                if m:
                    ext_ref = f"{id_prefix}:{m.group(1)}"
            creators.append({"name": clean_name, "external_ref": ext_ref})
    if not creators and raw_text:
        for part in re.split(r"\s*/\s*|\s*、\s*", raw_text):
            clean_name = part.strip()
            if clean_name:
                creators.append({"name": clean_name, "external_ref": None})
    return creators


def crawl_books(fetcher: PoliteFetcher) -> list[dict]:
    print("\n=== [2/3] 采集图书（book）样本 ===")
    tag_map, vote_hint = discover_tagged_subjects(fetcher, "book", BOOK_TAGS)

    # 优先选择命中 >= 2 个真实分类标签且评价人数高的经典图书
    ranked_sids = sorted(
        [sid for sid, tlist in tag_map.items() if len(tlist) >= 2],
        key=lambda s: (min(len(tag_map[s]), 4), vote_hint.get(s, 0)),
        reverse=True,
    )
    print(f"[INFO] 图书命中 >=2 个真实标签的候选共 {len(ranked_sids)} 条，目标精选 {TARGET_PER_CATEGORY} 条。")

    books: list[dict] = []
    seen_base_titles: set[str] = set()
    # 将最具代表性的人民文学出版社《红楼梦》(1007305) 排在同书名候选前面，避免同一名著收录五六个不同版本影响展示多样性
    if "1007305" in ranked_sids:
        ranked_sids.remove("1007305")
        ranked_sids.insert(0, "1007305")

    for sid in ranked_sids:
        if len(books) >= TARGET_PER_CATEGORY:
            break

        html = fetcher.get_html(f"https://book.douban.com/subject/{sid}/", f"book_detail_{sid}")
        if not html:
            continue
        referer = f"https://m.douban.com/book/subject/{sid}/"
        m_detail = fetcher.get_rexxar_json(
            f"https://m.douban.com/rexxar/api/v2/book/{sid}?for_mobile=1",
            referer,
            f"book_rexxar_{sid}",
        )
        interests = fetcher.get_rexxar_json(
            f"https://m.douban.com/rexxar/api/v2/book/{sid}/interests?count=25&order_by=hot&start=0&for_mobile=1",
            referer,
            f"book_interests_{sid}",
        )

        soup = BeautifulSoup(html, "lxml")
        title_el = soup.select_one("h1 span[property='v:itemreviewed']") or soup.find("h1")
        title = title_el.get_text(" ", strip=True) if title_el else (m_detail or {}).get("title")
        if title:
            base_t = re.sub(r"[（(].*?[)）]|脂评汇校本|大字本|全集", "", title).strip().lower() or title.strip().lower()
            if "红楼梦" in title:
                base_t = "红楼梦"
            if base_t in seen_base_titles:
                print(f"[SKIP] 图书 {sid} ({title}) 与已入选书目同源重复，跳过以提升样本多样性。")
                continue

        info_div = soup.find("div", id="info")
        kv_text, kv_links = parse_info_block(info_div)

        authors = parse_creator_names_and_refs(
            kv_text.get("作者"),
            kv_links.get("作者", []),
            "author",
            r"/author/(\d+)",
        )
        if not authors and m_detail and m_detail.get("author"):
            authors = [{"name": a.strip(), "external_ref": None} for a in m_detail["author"] if a and a.strip()]

        translators = parse_creator_names_and_refs(
            kv_text.get("译者"),
            kv_links.get("译者", []),
            "author",
            r"/author/(\d+)",
        )

        summary = extract_html_summary(soup) or ((m_detail or {}).get("intro") or "").strip()

        rating_el = soup.select_one("strong.rating_num, strong[property='v:average']")
        votes_el = soup.select_one("span[property='v:votes']")
        r_str = rating_el.get_text(strip=True) if rating_el else ""
        v_str = votes_el.get_text(strip=True) if votes_el else ""
        r_val = float(r_str) if re.match(r"^\d+(\.\d+)?$", r_str) else ((m_detail or {}).get("rating") or {}).get("value")
        v_val = int(v_str) if v_str.isdigit() else ((m_detail or {}).get("rating") or {}).get("count")

        cover_el = soup.select_one("#mainpic img")
        cover_url = (cover_el.get("src") if cover_el else None) or ((m_detail or {}).get("pic") or {}).get("normal")

        pubdate_str = kv_text.get("出版年") or kv_text.get("出版时间") or (
            (m_detail.get("pubdate")[0] if m_detail and m_detail.get("pubdate") else None)
        )
        comments = extract_starred_comments(interests)

        if (
            not title
            or not pubdate_str
            or not re.search(r"(1[0-9]{3}|20[0-9]{2})", str(pubdate_str))
            or not summary
            or not authors
            or r_val is None
            or v_val is None
            or len(comments) < 4
        ):
            print(f"[SKIP] 图书 {sid} ({title}) 必填字段或带星短评不足，跳过。")
            continue

        seen_base_titles.add(base_t)
        books.append({
            "category": "book",
            "douban_subject_id": sid,
            "title": title,
            "subtitle": kv_text.get("副标题"),
            "original_title": kv_text.get("原作名"),
            "pubdate": pubdate_str,
            "cover_url": cover_url,
            "summary": summary,
            "douban_rating": r_val,
            "douban_rating_count": v_val,
            "publisher": kv_text.get("出版社") or (m_detail.get("press")[0] if m_detail and m_detail.get("press") else None),
            "isbn": kv_text.get("ISBN"),
            "pages": kv_text.get("页数") or (m_detail.get("pages")[0] if m_detail and m_detail.get("pages") else None),
            "binding": kv_text.get("装帧"),
            "tags": tag_map[sid],
            "authors": authors,
            "translators": translators,
            "comments": comments[:6],
        })
        print(f"  [OK] ({len(books)}/{TARGET_PER_CATEGORY}) 图书 {sid}: {title} | 作者={len(authors)} 标签={tag_map[sid]} 短评={len(comments[:6])}")

    return books


def crawl_music(fetcher: PoliteFetcher) -> list[dict]:
    print("\n=== [3/3] 采集音乐发行物（music）样本 ===")
    tag_map, vote_hint = discover_tagged_subjects(fetcher, "music", MUSIC_TAGS)

    ranked_sids = sorted(
        [sid for sid, tlist in tag_map.items() if len(tlist) >= 2],
        key=lambda s: (min(len(tag_map[s]), 4), vote_hint.get(s, 0)),
        reverse=True,
    )
    print(f"[INFO] 音乐命中 >=2 个真实标签的候选共 {len(ranked_sids)} 条，目标精选 {TARGET_PER_CATEGORY} 条。")

    albums: list[dict] = []
    for sid in ranked_sids:
        if len(albums) >= TARGET_PER_CATEGORY:
            break

        html = fetcher.get_html(f"https://music.douban.com/subject/{sid}/", f"music_detail_{sid}")
        if not html:
            continue
        referer = f"https://m.douban.com/music/subject/{sid}/"
        m_detail = fetcher.get_rexxar_json(
            f"https://m.douban.com/rexxar/api/v2/music/{sid}?for_mobile=1",
            referer,
            f"music_rexxar_{sid}",
        )
        interests = fetcher.get_rexxar_json(
            f"https://m.douban.com/rexxar/api/v2/music/{sid}/interests?count=25&order_by=hot&start=0&for_mobile=1",
            referer,
            f"music_interests_{sid}",
        )

        soup = BeautifulSoup(html, "lxml")
        title_el = soup.select_one("h1 span") or soup.find("h1")
        title = title_el.get_text(" ", strip=True) if title_el else (m_detail or {}).get("title")

        info_div = soup.find("div", id="info")
        kv_text, kv_links = parse_info_block(info_div)

        # 注意：音乐页仅接受明确的 /musician/\d+ 官方音乐人链接，严禁误用 /albums/\d+ 版本聚合链接
        performers = parse_creator_names_and_refs(
            kv_text.get("表演者"),
            kv_links.get("表演者", []),
            "musician",
            r"/musician/(\d+)",
        )
        if not performers and m_detail and m_detail.get("singer"):
            performers = [
                {"name": s["name"].strip(), "external_ref": None}
                for s in m_detail["singer"]
                if isinstance(s, dict) and s.get("name") and s["name"].strip()
            ]

        summary = extract_html_summary(soup) or ((m_detail or {}).get("intro") or "").strip()

        rating_el = soup.select_one("strong.rating_num, strong[property='v:average']")
        votes_el = soup.select_one("span[property='v:votes']")
        r_str = rating_el.get_text(strip=True) if rating_el else ""
        v_str = votes_el.get_text(strip=True) if votes_el else ""
        r_val = float(r_str) if re.match(r"^\d+(\.\d+)?$", r_str) else ((m_detail or {}).get("rating") or {}).get("value")
        v_val = int(v_str) if v_str.isdigit() else ((m_detail or {}).get("rating") or {}).get("count")

        cover_el = soup.select_one("#mainpic img")
        cover_url = (cover_el.get("src") if cover_el else None) or ((m_detail or {}).get("pic") or {}).get("normal")

        pubdate_str = kv_text.get("发行时间") or (
            (m_detail.get("pubdate")[0] if m_detail and m_detail.get("pubdate") else None)
        )
        genre_str = kv_text.get("流派") or (
            " / ".join(m_detail.get("genres")) if m_detail and m_detail.get("genres") else None
        )

        merged_tags = list(tag_map[sid])
        if genre_str:
            for g in re.split(r"[/、,，]", genre_str):
                gt = g.strip()
                if gt and gt not in merged_tags:
                    merged_tags.append(gt)

        comments = extract_starred_comments(interests)

        if (
            not title
            or not pubdate_str
            or not re.search(r"(1[0-9]{3}|20[0-9]{2})", str(pubdate_str))
            or not summary
            or not performers
            or r_val is None
            or v_val is None
            or len(merged_tags) < 2
            or len(comments) < 4
        ):
            print(f"[SKIP] 音乐 {sid} ({title}) 必填字段（如简介）或带星短评不足，跳过。")
            continue

        albums.append({
            "category": "music",
            "douban_subject_id": sid,
            "title": title,
            "alt_title": kv_text.get("又名"),
            "pubdate": pubdate_str,
            "cover_url": cover_url,
            "summary": summary,
            "douban_rating": r_val,
            "douban_rating_count": v_val,
            "genre": genre_str,
            "album_type": kv_text.get("专辑类型"),
            "medium": kv_text.get("介质"),
            "publisher": kv_text.get("出版者"),
            "tags": merged_tags,
            "performers": performers,
            "comments": comments[:6],
        })
        print(f"  [OK] ({len(albums)}/{TARGET_PER_CATEGORY}) 音乐 {sid}: {title} | 表演者={len(performers)} 标签={merged_tags} 短评={len(comments[:6])}")

    return albums


def main() -> None:
    fetcher = PoliteFetcher()
    movies = crawl_movies(fetcher)
    books = crawl_books(fetcher)
    music = crawl_music(fetcher)

    payload = {
        "counts": {
            "movie": len(movies),
            "book": len(books),
            "music": len(music),
            "total": len(movies) + len(books) + len(music),
        },
        "movies": movies,
        "books": books,
        "music": music,
    }
    RAW_OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[DONE] 原始候选采集完成：{payload['counts']} -> {RAW_OUT_PATH}")
    if len(movies) < 15 or len(books) < 15 or len(music) < 15:
        print("[ERROR] 某品类有效样本不足 15 条，请检查网络或候选池！", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
