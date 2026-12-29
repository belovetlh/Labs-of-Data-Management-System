# 新豆瓣 —— 基于 PostgreSQL 的影音书评分与兴趣社区系统

> **当代数据管理系统 · 第二次大作业**  
> 技术栈：**PostgreSQL 14+** + **Python 3** + **FastAPI** + **psycopg3（原生参数化 SQL）** + **原生 HTML/CSS/JS 极简前端**

---

## 一、项目简介

本项目围绕关系型数据库设计、数据完整性约束、受控冗余统计同步与并发事务一致性，从零设计并实现了一个支持 **电影（`movie`）、图书（`book`）、音乐发行物（`music`）** 三品类的“新豆瓣”评分与兴趣社区原型系统。

核心功能涵盖：
1. **用户账号与个人主页**：注册、登录、退出、服务端签名会话鉴权；查看个人标记过的作品状态、发表过的评分与短评、创建的豆列及关注/粉丝关系（区分普通注册用户与禁登的豆瓣历史示例种子用户）。
2. **三品类作品浏览与检索**：作品分页列表、正副标题双侧模糊搜索（`pg_trgm` GIN 三元组索引 + `ILIKE`）、按品类与分类标签精确筛选、多字段白名单安全排序。
3. **双轨评分展示与一致性详情快照**：保留豆瓣原站 10 分制参考评分独立展示；站内采用 **1~5 星整数评分**，统计站内平均分、评分总人数、1~5 星各档人数分布及**站内高分榜单**（单条 SQL 共享快照读取，并发写入下五星人数之和恒等于评分总人数）。
4. **状态、评分与短评解耦生命周期**：状态标记（想看/在看/看过 等按品类语义展示）与评分完全独立；支持仅评星不写短评，发表短评通过复合外键强制依赖星级评分（先评星、后短评），支持分别修改或单独删除短评、删除评分级联清理短评与点赞。
5. **社区互动**：跨品类豆列（片单/书单/歌单）与推荐语增删改查；短评点赞/取消点赞（防重赞、数据库触发器防自赞）；用户关注/取消关注（防重关、防关注自己）及所关注用户近期评价动态流。

---

## 二、目录结构

```text
.
├── schema.sql                       # PostgreSQL 正式建表、约束、触发器、索引与统计对账/重建 SQL
├── requirements.txt                 # Python 依赖清单（含 Pydantic 2 显式版本要求）
├── pytest.ini                       # pytest 测试配置（指定 pythonpath = .，确保可直接导入 app）
├── .env.example                     # 环境变量配置模板（实际 .env 不入库）
├── data/
│   └── seed_data.json               # 离线清洗后的豆瓣三品类真实示例数据集（54 部作品，验收无需联网爬取）
├── docs/
│   └── screenshots/                 # 实验报告使用的 4 张应用界面截图（广场、详情、主页、豆列）
├── scripts/
│   ├── init_db.py                   # 创建独立 UTF-8 数据库并执行 schema.sql + 区域设置与目录核验
│   ├── import_seed.py               # 单一顶层事务幂等导入离线种子数据 + 提交前完备性与零差异对账核验
│   ├── crawl_douban.py              # 豆瓣公开样本合规限速采集脚本（含本地缓存）
│   ├── clean_seed_data.py           # 原始样本清洗、同源创作者消歧与离线一致性断言脚本
│   └── inspect_query_plans.py       # 典型查询 EXPLAIN (ANALYZE, BUFFERS) 执行计划提取脚本
├── app/
│   ├── main.py                      # FastAPI 服务入口（同源托管 API 与静态前端）
│   ├── config.py                    # 环境变量读取
│   ├── db.py                        # psycopg3 连接管理、事务包装、死锁有界重试与 SQLSTATE 错误映射
│   ├── auth.py                      # PBKDF2-SHA256 密码哈希与服务端 HMAC 会话鉴权
│   ├── schemas.py                   # Pydantic 请求严格校验模型（如 StrictInt 1..5、全角空白拦截）
│   ├── routers/
│   │   ├── users.py                 # 注册、登录、退出、个人记录与用户主页 API
│   │   ├── works.py                 # 作品列表、模糊检索、标签筛选、高分榜与详情快照 API
│   │   ├── reviews.py               # 状态标记、星级评分、短评与短评点赞 API
│   │   └── community.py             # 豆列管理、用户关注与关注动态流 API
│   └── static/                      # 极简无构建依赖前端（index.html / styles.css / app.js）
├── tests/
│   └── test_system_and_t01_t20.py   # 自动化测试套件（每次运行独立随机临时库并自动清理，覆盖全部模块与 T01~T20）
├── 数据库设计文档.md                 # 独立 PostgreSQL 数据库设计文档（含 ER 图、16 张表详表与设计问答）
├── 测试用例与测试结果.md             # 完整测试用例、约束拦截、并发实验与实测结果报告
├── AI使用日志.md                     # 13 条完整 AI 协作记录，项目完成报告第 6.6 节节选其中 5 条
├── 项目完成报告.md                   # 项目完成报告（含 AI 使用日志与批判性使用说明）
└── 设计决策记录.md                   # 项目全周期分阶段设计决策与交叉审查归档记录
```

---

## 三、本地环境要求与完整运行步骤

### 1. 环境准备
- **PostgreSQL**：14 及以上版本（需包含标准内置扩展 `pg_trgm`），本地服务已启动。
- **Python**：3.10 及以上版本。

安装 Python 依赖：

```powershell
python -m pip install -r requirements.txt
```

### 2. 配置环境变量
将仓库根目录下的 `.env.example` 复制为 `.env`，并填入本地 PostgreSQL 连接信息：

```powershell
Copy-Item .env.example .env
```

编辑 `.env`（示例）：

```ini
DB_HOST=127.0.0.1
DB_PORT=5432
DB_NAME=new_douban
DB_USER=postgres
DB_PASSWORD=请替换为您的本地PostgreSQL密码

APP_HOST=127.0.0.1
APP_PORT=8000
APP_SECRET_KEY=replace_with_any_random_local_secret
```

### 3. 创建数据库并初始化表结构（`schema.sql`）

**方式一（推荐，自动检测并创建独立 UTF-8 数据库 `new_douban`、执行 `schema.sql` 并输出核验摘要）：**

```powershell
python scripts/init_db.py
```

> 如需在已有 `new_douban` 库中清空 `public` 模式重新建表，可执行：`python scripts/init_db.py --reset-schema`。

**方式二（使用原生 `psql` 手动建库并执行 `schema.sql`）：**

```powershell
createdb -h 127.0.0.1 -p 5432 -U postgres -E UTF8 new_douban
psql -h 127.0.0.1 -p 5432 -U postgres -d new_douban -v ON_ERROR_STOP=1 -f schema.sql
```

### 4. 离线导入豆瓣三品类清洗示例数据

仓库已内置清洗完毕的离线示例数据 `data/seed_data.json`（电影、图书、音乐各 18 部，共 54 部真实豆瓣作品、多标签及带 1~5 星评级的历史短评），**无需联网访问或登录豆瓣即可直接导入**（支持重复幂等执行）：

```powershell
python scripts/import_seed.py
```

### 5. 启动后端与前端网页服务

```powershell
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

启动后在浏览器访问：
- **系统前端主页**：http://127.0.0.1:8000
- **FastAPI 交互式接口文档（Swagger UI）**：http://127.0.0.1:8000/docs

---

## 四、运行自动化测试套件

测试脚本会在 PostgreSQL 实例上**每次运行自动创建一个不重名的随机临时测试数据库（`new_douban_test_<hex>`）**，确认不存在同名库后才建表导数运行，测试结束后自动关闭连接并删除该次创建的临时库，**绝不会修改或误删正式业务数据库 `new_douban` 及其他已有数据库**：

```powershell
python -m pytest -v
```

> 仓库已配置 `pytest.ini`（`pythonpath = .`）并在测试脚本中补充根目录路径注册，因此直接执行 `pytest -v` 亦可正确导入 `app` 模块。

---

## 五、（可选）重新运行豆瓣数据采集与离线清洗脚本

> 仅在需要重新抓取或更新离线样本时使用；正常验收请直接执行第三节第 4 步导入 `data/seed_data.json`。

```powershell
python scripts/crawl_douban.py
python scripts/clean_seed_data.py
```
