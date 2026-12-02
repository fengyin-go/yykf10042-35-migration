"""航行通告领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class NoticeService(BaseModuleService):
    MODULE = "notice"
    ENTITY = "航行通告"
    OPERATION_TERM = "确认通告"
    ACTION_HOLD = None
    # 上线后的通告固定列在原七列基础上增加「交接格式 / 辖段 / 签发依据 / 范围状态」，
    # 旧列 CSV 导入与新旧交接流程见 app.services.notice_flow。
    LIST_FIELDS = ["通告编号", "发布单位", "发布时间", "有效期限", "交接格式",
                   "辖段", "签发依据", "范围状态", "登记编号", "负责人", "附注"]
    REQUIRED_FIELDS = ["通告编号", "发布单位", "发布时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认通告": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
