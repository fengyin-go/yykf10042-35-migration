"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。

notice_flow 专项路由必须在通用 resource 路由之前注册：它包含
``/api/notice-flow/...`` 与 ``/api/notice/import-csv`` 等显式路径，
先注册可避免被 ``/api/{module}/{entry_id}`` 动态路由抢先匹配。
"""
from __future__ import annotations

from app.routers import notice_flow, resource

ROUTERS = [notice_flow, resource]
