"""
FastAPI 请求入参校验模型（Pydantic v2）：
  1. 评分采用 StrictInt + ge=1, le=5，严格拒绝浮点数 4.7、小数串 "4.7"、布尔值 true 及越界整数 0/6（对应 T04）；
  2. 必填字符串执行普通空白与全角空格 U+3000 非空白校验（对应 T03）；
  3. 选填字符串自动 strip 并将空串归一化为 None（对应 3.1 第 1 项）。
"""

import re
from typing import Literal, Optional
from pydantic import BaseModel, Field, StrictBool, StrictInt, field_validator


def strip_all_spaces(value: str) -> str:
    return value.strip(" \t\n\r\f\v\u3000")


def ensure_non_blank(value: str, field_label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_label}必须为字符串")
    cleaned = strip_all_spaces(value)
    if not cleaned or not re.search(r"[^\s\u3000]", cleaned):
        raise ValueError(f"{field_label}不能为空或仅包含空白字符")
    return cleaned


def normalize_optional_str(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = strip_all_spaces(value)
    if not cleaned or not re.search(r"[^\s\u3000]", cleaned):
        return None
    return cleaned


class RegisterRequest(BaseModel):
    username: str = Field(..., max_length=64)
    password: str = Field(..., min_length=6, max_length=128)
    nickname: str = Field(..., max_length=64)

    @field_validator("username")
    @classmethod
    def validate_username(cls, v: str) -> str:
        cleaned = ensure_non_blank(v, "用户名").lower()
        if re.search(r"[\s\u3000]", cleaned):
            raise ValueError("用户名中间不能包含空白字符")
        if cleaned.startswith("seed_"):
            raise ValueError("用户名禁止使用系统保留前缀 seed_")
        return cleaned

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str) -> str:
        ensure_non_blank(v, "密码")
        return v

    @field_validator("nickname")
    @classmethod
    def validate_nickname(cls, v: str) -> str:
        return ensure_non_blank(v, "昵称")


class LoginRequest(BaseModel):
    username: str = Field(..., max_length=64)
    password: str = Field(..., min_length=1, max_length=128)

    @field_validator("username")
    @classmethod
    def validate_username(cls, v: str) -> str:
        return ensure_non_blank(v, "用户名").lower()


class StatusUpsertRequest(BaseModel):
    status: Literal["wish", "doing", "done"]


class RatingCreateRequest(BaseModel):
    rating: StrictInt = Field(..., ge=1, le=5)
    comment: Optional[str] = Field(default=None, max_length=2000)
    mark_done: StrictBool = False

    @field_validator("comment")
    @classmethod
    def validate_optional_comment(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        # 若请求中显式携带了非 None 的 comment 字段，若为纯空白则拒绝（防止误提交空短评）
        if v == "":
            return None
        return ensure_non_blank(v, "短评正文")


class RatingUpdateRequest(BaseModel):
    rating: StrictInt = Field(..., ge=1, le=5)


class CommentUpsertRequest(BaseModel):
    content: str = Field(..., max_length=2000)

    @field_validator("content")
    @classmethod
    def validate_content(cls, v: str) -> str:
        return ensure_non_blank(v, "短评正文")


class CollectionInitialItem(BaseModel):
    work_id: StrictInt = Field(..., ge=1)
    recommendation: Optional[str] = Field(default=None, max_length=1000)

    @field_validator("recommendation")
    @classmethod
    def validate_rec(cls, v: Optional[str]) -> Optional[str]:
        return normalize_optional_str(v)


class CollectionCreateRequest(BaseModel):
    title: str = Field(..., max_length=150)
    description: Optional[str] = Field(default=None, max_length=2000)
    initial_items: list[CollectionInitialItem] = Field(default_factory=list)

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: str) -> str:
        return ensure_non_blank(v, "豆列名称")

    @field_validator("description")
    @classmethod
    def validate_desc(cls, v: Optional[str]) -> Optional[str]:
        return normalize_optional_str(v)


class CollectionUpdateRequest(BaseModel):
    title: str = Field(..., max_length=150)
    description: Optional[str] = Field(default=None, max_length=2000)

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: str) -> str:
        return ensure_non_blank(v, "豆列名称")

    @field_validator("description")
    @classmethod
    def validate_desc(cls, v: Optional[str]) -> Optional[str]:
        return normalize_optional_str(v)


class CollectionItemAddRequest(BaseModel):
    work_id: StrictInt = Field(..., ge=1)
    recommendation: Optional[str] = Field(default=None, max_length=1000)

    @field_validator("recommendation")
    @classmethod
    def validate_rec(cls, v: Optional[str]) -> Optional[str]:
        return normalize_optional_str(v)


class CollectionItemUpdateRequest(BaseModel):
    recommendation: Optional[str] = Field(default=None, max_length=1000)

    @field_validator("recommendation")
    @classmethod
    def validate_rec(cls, v: Optional[str]) -> Optional[str]:
        return normalize_optional_str(v)
