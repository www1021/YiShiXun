"""匿名用户身份：Node BFF 通过 X-User-Id 请求头透传每个浏览器客户端的匿名 userId。

设计边界：
- 这是「多用户数据隔离」而不是鉴权：userId 由浏览器生成并保存在 cookie，BFF 透传给
  Python Agent Service；清空 cookie 即换一个新用户；
- 请求未携带合法 userId 时退回 ``default``，兼容本地脚本与旧数据。
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from fastapi import Request

DEFAULT_USER_ID = "default"
_USER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def is_valid_user_id(value: str | None) -> bool:
    return bool(_USER_ID_RE.match((value or "").strip()))


def resolve_user_id(request: Request) -> str:
    raw = (request.headers.get("x-user-id") or "").strip()
    return raw if is_valid_user_id(raw) else DEFAULT_USER_ID


def user_namespace(user_id: str) -> tuple[str, str]:
    return ("user", user_id)


def student_type_namespace(user_id: str, student_type: str) -> tuple[str, str, str]:
    return ("student_type", user_id, student_type)


def namespace_owned_by(namespace: Sequence[str], user_id: str) -> bool:
    """判断命名空间是否属于该用户。

    - 用户记忆：``("user", <userId>)``
    - 学生表现记忆：``("student_type", <userId>, <studentType>)``
    - 兼容旧数据：default 用户的 ``("student_type", <studentType>)``
    """
    labels = tuple(str(label) for label in namespace)
    if labels[:1] == ("user",):
        return len(labels) == 2 and labels[1] == user_id
    if labels[:1] == ("student_type",):
        if len(labels) == 3:
            return labels[1] == user_id
        return user_id == DEFAULT_USER_ID and len(labels) == 2
    return False
