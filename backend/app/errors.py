"""业务规则错误：路由层统一转换成 ``ActionResult(ok=False)``（HTTP 200）。"""
from __future__ import annotations

from typing import Any


class BusinessError(Exception):
    """可预期的业务失败（如来源编号歧义、数字身份不存在）。"""

    def __init__(self, message: str, *, candidates: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.message = message
        self.candidates = candidates
