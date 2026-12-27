"""
FastAPI 应用入口（统一同源托管 RESTful JSON API 与极简静态前端页面，回应决策点 D）。
"""

from pathlib import Path
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.routers import community, reviews, users, works

STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(
    title="新豆瓣 —— 影音书评分与兴趣社区系统",
    description="当代数据管理系统课程第二次大作业（PostgreSQL 14 + FastAPI + psycopg3 原生参数化 SQL）",
    version="1.0.0",
)

app.include_router(users.router)
app.include_router(works.router)
app.include_router(reviews.router)
app.include_router(community.router)


@app.get("/api/health")
def health_check():
    return {"status": "ok"}


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
def index_page():
    return FileResponse(str(STATIC_DIR / "index.html"))
