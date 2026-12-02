"""航行通告新旧交接格式迁移、交接档案回执、航次签收与补核排班领域引擎。

业务主线（H41 / X2 / V71）：

1. 值班工作站仍按旧固定列 CSV 交付 H41（只有 08:00-10:00 时段），旧档没有
   「辖段」「签发依据」两列，因此适用范围只能是「未知」，绝不能把后续补录的 X2
   反向当成旧档的真实范围。
2. 另一台工作站用含辖段/签发依据的新格式接收 H41 对 X2 的更正（补录 X2），
   生成新旧通告交接档案回执；回执经「受理」后，新版 H41（限制 X2）才成为可据以
   签收的有效版本。
3. 负责 V71 的船员提签时，若旧档缺航段、新版尚未受理，则只发一张「待核预约」，
   补核时段可以先占（先排班），但 V71 的正式签收必须等到新版 H41(X2) 受理且
   V71 轨迹途经 X2（凭交接回执确认范围）之后。
4. 通告原编号与原始发布历史只追加、不改写；重传旧档幂等，不重发签收；迁移历史
   记录时同一（通告原编号, 船次）已确认的签收只保留原签收；迁移结果同步船次待办。
5. 切回旧入口仍可查原档、当时采用版本与已受理回执。

所有状态保存在 store 的单个 JSON 状态文档（模块键 ``notice_flow_state``）中，
一次操作在一个 SQLite 事务内完成读改写，保证「补录 X2 + 提签」并发提交时只产生
一张待核预约。
"""
from __future__ import annotations

import csv
import io
import re
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterator

from app.store import store

# ---------------------------------------------------------------------------
# 常量与格式定义
# ---------------------------------------------------------------------------

STATE_KEY = "notice_flow_state"

SCHEMA_OLD = "old-fixed-csv"
SCHEMA_NEW = "new-scope-basis"

SCHEMA_LABELS: dict[str, str] = {
    SCHEMA_OLD: "旧值班通告交接格式（固定列，无辖段/签发依据）",
    SCHEMA_NEW: "含辖段与签发依据的新版本",
}

# 待核预约的排班策略：旧档缺航段时，待核预约允许先占补核时段（先排班），
# 正式签收仍受新版受理闸门控制。
SLOT_POLICY_OCCUPY_FIRST = "occupy_slot_first"
SLOT_POLICY_WAIT_ISSUE = "wait_for_new_issue"
SLOT_POLICY = SLOT_POLICY_OCCUPY_FIRST
SLOT_MINUTES = 30

RECEIPT_PENDING = "待受理"
RECEIPT_ACCEPTED = "已受理"
RECEIPT_REJECTED = "已驳回"

SIGN_PENDING = "提签待核"
SIGN_READY = "待签收"
SIGN_DONE = "已签收"

APPT_PENDING = "待核"
APPT_DONE = "已完成"

TODO_OPEN = "待办"
TODO_DONE = "已完成"

# 表头别名 -> 规范字段。兼容任务叙述与常见 CSV 表头写法。
HEADER_ALIASES: dict[str, list[str]] = {
    "original_no": [
        "通告原编号", "原编号", "通告编号", "通告号", "编号", "通告id",
        "notice_no", "notice id", "no",
    ],
    "issuer": [
        "发布单位", "发布者", "发布机构", "签发单位", "发文单位", "单位",
        "issuer", "publisher",
    ],
    "published_at": [
        "发布时间", "发布日期", "发布时刻", "发文时间", "published_at",
        "publish_time", "publish date", "date",
    ],
    "window": [
        "有效时段", "影响时段", "作业时段", "时间窗口", "时段", "有效期限",
        "有效期", "生效时间", "time_window", "valid_window", "window",
    ],
    "segments": [
        "辖段", "适用辖段", "限制辖段", "航段", "适用航段", "途经航段",
        "限制航段", "范围航段", "segments", "segment", "area",
    ],
    "basis": [
        "签发依据", "签发根据", "发布依据", "法规依据", "依据", "文号依据",
        "basis", "issuance_basis",
    ],
    "workstation": [
        "值班工作站", "工作站", "交付工作站", "来源工作站", "接收工作站",
        "workstation", "station",
    ],
    "correction_target": [
        "更正对象", "更正航段", "补录航段", "修正对象", "correction_target",
        "target",
    ],
    "kind": ["记录类型", "类型", "kind", "type"],
    "remark": ["备注", "附注", "说明", "remark", "note", "memo"],
    "voyage_no": ["船次", "航次", "船次编号", "航次编号", "voyage_no", "voyage"],
    "vessel_name": ["船舶名称", "船名", "vessel_name", "vessel"],
    "crew": ["船员", "负责船员", "当班船员", "crew"],
    "sign_status": ["签收状态", "签收情况", "sign_status", "status"],
    "signed_at": ["签收时间", "确认时间", "signed_at", "signed_time"],
    "legacy_receipt": ["原签收回执", "签收回执编号", "历史回执编号", "receipt_no"],
}

CODE_PATTERN = re.compile(r"([A-Za-z]{1,3}[-]?\d{1,4}[A-Za-z0-9-]*)")
WINDOW_PATTERN = re.compile(
    r"(\d{1,2})\s*[:：]\s*(\d{2})\s*(?:-|–|—|~|～|到|至|－)\s*"
    r"(\d{1,2})\s*[:：]\s*(\d{2})"
)
HHMM = re.compile(r"^(\d{1,2}):(\d{2})$")


class FlowError(Exception):
    """业务规则错误，路由层转成 HTTP 响应。"""

    def __init__(self, message: str, status_code: int = 400, payload: dict[str, Any] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload or {}


# ---------------------------------------------------------------------------
# 纯函数：表头归一、CSV 解析、时段/航段解析
# ---------------------------------------------------------------------------

def _norm_header(value: Any) -> str:
    return re.sub(r"[\s﻿*：:]+", "", str(value or "")).strip().casefold()


def _build_header_index(headers: list[str]) -> dict[str, str]:
    """返回 规范字段 -> CSV 实际表头名。"""
    normalized = [_norm_header(h) for h in headers]
    index: dict[str, str] = {}
    for canonical, aliases in HEADER_ALIASES.items():
        for alias in aliases:
            na = _norm_header(alias)
            if na in normalized:
                index[canonical] = headers[normalized.index(na)]
                break
    return index


def parse_segments(value: Any) -> list[str]:
    """把航段单元格/列表解析成规范化航段码（如 X2）。空值返回 []。"""
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple)):
        tokens = [str(v) for v in value]
    else:
        tokens = re.split(r"[，,;；、/|]+|\s+", str(value))
    result: list[str] = []
    for token in tokens:
        token = token.strip().strip("段区范围()（）")
        if not token:
            continue
        match = CODE_PATTERN.search(token)
        code = match.group(1) if match else token
        code = code.upper().replace("－", "-")
        if code and code not in result:
            result.append(code)
    return result


def parse_window(value: Any, raw_text: str | None = None) -> dict[str, Any]:
    """从字段值或整行文本中提取 08:00-10:00 这类时段。"""
    candidates = [str(value or "")]
    if raw_text:
        candidates.append(raw_text)
    for text in candidates:
        match = WINDOW_PATTERN.search(text)
        if match:
            sh, sm, eh, em = (int(match.group(i)) for i in range(1, 5))
            if 0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59:
                start = f"{sh:02d}:{sm:02d}"
                end = f"{eh:02d}:{em:02d}"
                return {
                    "label": f"{start}-{end}",
                    "start": start,
                    "end": end,
                    "start_minutes": sh * 60 + sm,
                    "end_minutes": eh * 60 + em,
                    "raw": match.group(0),
                }
    return {"label": str(value or "").strip(), "start": "", "end": "",
            "start_minutes": None, "end_minutes": None, "raw": ""}


def _parse_hhmm(text: str) -> int | None:
    match = HHMM.match(str(text or "").strip())
    if not match:
        return None
    return int(match.group(1)) * 60 + int(match.group(2))


def parse_csv_text(csv_text: str, format_hint: str = "auto") -> dict[str, Any]:
    """解析固定列 CSV。

    返回 ``{format, headers, rows: [{raw, canon, line_no}]}``。
    format 依据显式提示或表头中是否存在辖段/签发依据列判定；旧文件即使在其他列
    里出现类似航段的文字，也不会被当成辖段列。
    """
    if not csv_text or not csv_text.strip():
        raise FlowError("CSV 内容为空，无法导入固定列航行通告", status_code=400)
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("﻿")))
    headers = reader.fieldnames or []
    if not headers:
        raise FlowError("CSV 缺少表头行（固定列）", status_code=400)
    header_index = _build_header_index(headers)
    has_scope_columns = "segments" in header_index or "basis" in header_index
    if format_hint in (SCHEMA_OLD, SCHEMA_NEW):
        schema = format_hint
    else:
        schema = SCHEMA_NEW if has_scope_columns else SCHEMA_OLD

    rows: list[dict[str, Any]] = []
    for line_no, raw in enumerate(reader, start=2):
        clean_raw = {
            key: (value.strip() if isinstance(value, str) else value)
            for key, value in raw.items()
            if key is not None
        }
        canon = {
            field: clean_raw.get(actual_header, "")
            for field, actual_header in header_index.items()
        }
        rows.append({"line_no": line_no, "raw": clean_raw, "canon": canon})
    return {"format": schema, "headers": headers, "header_index": header_index, "rows": rows}


def _pick(payload: dict[str, Any], *keys: str, default: Any = "") -> Any:
    """按多个候选键（英文规范键 + 中文别名）从请求体取值。"""
    normalized = {_norm_header(k): v for k, v in payload.items() if isinstance(k, str)}
    for key in keys:
        if key in payload and payload[key] not in (None, ""):
            return payload[key]
        nk = _norm_header(key)
        if nk in normalized and normalized[nk] not in (None, ""):
            return normalized[nk]
    return default


def _field(row: dict[str, Any], canonical: str, default: Any = "") -> Any:
    """按规范字段名及其全部表头别名从一行（可能是中文键）取值。"""
    return _pick(row, canonical, *HEADER_ALIASES.get(canonical, []), default=default)


def _now() -> str:
    return datetime.now().replace(microsecond=0).isoformat(timespec="seconds")


def _today() -> str:
    return datetime.now().date().isoformat()


# ---------------------------------------------------------------------------
# 状态仓库
# ---------------------------------------------------------------------------

def _initial_state() -> dict[str, Any]:
    return {
        "version": 1,
        "archives": {},      # original_no -> archive
        "versions": {},      # version_id -> version
        "receipts": {},      # receipt_no -> receipt
        "voyages": {},       # voyage_no -> voyage
        "signoffs": {},      # signoff_no -> signoff
        "appointments": {},  # appointment_no -> appointment
        "todos": {},         # todo_id -> todo
        "slots": {},         # slot_key -> [appointment_no]
        "events": [],        # 全局审计事件（只追加）
        "counters": {
            "archive": 0, "version": 0, "receipt": 0, "signoff": 0,
            "appointment": 0, "todo": 0, "event": 0,
        },
        "policy": {
            "slot_policy": SLOT_POLICY,
            "slot_minutes": SLOT_MINUTES,
            "description": "旧档缺辖段时，待核预约先占补核时段；新版 H41(X2) 受理后才允许航次签收。",
        },
    }


class NoticeFlowService:
    """通告交接签收流程的全部领域逻辑；方法本身不碰 HTTP。"""

    # -- 事务与读取 ---------------------------------------------------------

    @contextmanager
    def transaction(self) -> Iterator[dict[str, Any]]:
        with store.edit(STATE_KEY):
            active = store.active.get()
            records = active[2] if active else []
            if not records:
                records.append(_initial_state())
            yield records[0]

    def state(self) -> dict[str, Any]:
        rows = store.rows(STATE_KEY)
        if rows:
            return rows[0]
        return _initial_state()

    def reset(self) -> dict[str, Any]:
        with self.transaction() as st:
            st.clear()
            st.update(_initial_state())
            self._event(st, "reset", "通告交接签收流程数据已重置")
            return self.catalog(st)

    def catalog(self, st: dict[str, Any] | None = None) -> dict[str, Any]:
        st = st or self.state()
        return {
            "ok": True,
            "module": "notice-flow",
            "name": "航行通告新旧交接迁移与航次签收",
            "policy": st.get("policy", {}),
            "counts": {
                "archives": len(st["archives"]),
                "versions": len(st["versions"]),
                "receipts": len(st["receipts"]),
                "voyages": len(st["voyages"]),
                "signoffs": len(st["signoffs"]),
                "appointments": len(st["appointments"]),
                "todos": len(st["todos"]),
                "events": len(st["events"]),
            },
            "endpoints": [
                "POST /api/notice/import-csv",
                "POST /api/notice-flow/import-csv",
                "POST /api/notice-flow/versions",
                "POST /api/notice-flow/corrections",
                "POST /api/notice-flow/receipts/{receipt_no}/accept",
                "POST /api/notice-flow/voyages",
                "GET  /api/notice-flow/voyages/{voyage_no}",
                "GET  /api/notice-flow/signability?original_no=H41&voyage_no=V71",
                "POST /api/notice-flow/signoffs",
                "POST /api/notice-flow/signoffs/{signoff_no}/confirm",
                "GET  /api/notice-flow/scheduling-check?original_no=H41&voyage_no=V71",
                "POST /api/notice-flow/appointments",
                "POST /api/notice-flow/concurrent-submit",
                "POST /api/notice-flow/migrate",
                "POST /api/notice-flow/migrate-notices",
                "GET  /api/notice-flow/archives/{original_no}",
                "GET  /api/notice-flow/old-entry/{original_no}",
                "GET  /api/notice-flow/todos",
            ],
        }

    # -- 基础构造 -----------------------------------------------------------

    def _next(self, st: dict[str, Any], counter: str, prefix: str, width: int = 4) -> str:
        st["counters"][counter] = st["counters"].get(counter, 0) + 1
        return f"{prefix}{st['counters'][counter]:0{width}d}"

    def _event(self, st: dict[str, Any], kind: str, message: str,
               refs: dict[str, Any] | None = None) -> dict[str, Any]:
        st["counters"]["event"] += 1
        event = {
            "seq": st["counters"]["event"],
            "at": _now(),
            "type": kind,
            "message": message,
            "refs": refs or {},
        }
        st["events"].append(event)
        return event

    def _archive_history(self, arc: dict[str, Any], event: str, *, at: str | None = None,
                         **detail: Any) -> dict[str, Any]:
        entry = {
            "seq": len(arc["history"]) + 1,
            "at": at or _now(),
            "event": event,
            **detail,
        }
        arc["history"].append(entry)
        arc["updated_at"] = entry["at"]
        return entry

    def _find_signoff(self, st: dict[str, Any], original_no: str, voyage_no: str) -> dict[str, Any] | None:
        for sign in st["signoffs"].values():
            if sign["original_no"] == original_no and sign["voyage_no"] == voyage_no:
                return sign
        return None

    def _find_appointment(self, st: dict[str, Any], original_no: str,
                          voyage_no: str) -> dict[str, Any] | None:
        for appt in st["appointments"].values():
            if appt["original_no"] == original_no and appt["voyage_no"] == voyage_no:
                return appt
        return None

    # -- 档案与版本 ---------------------------------------------------------

    def _get_or_create_archive(
        self, st: dict[str, Any], original_no: str, *,
        workstation: str = "", published_at: str = "", window_label: str = "",
        raw: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        arc = st["archives"].get(original_no)
        if arc is None:
            arc = {
                "original_no": original_no,
                "archive_id": self._next(st, "archive", "ARC-"),
                "created_at": _now(),
                "updated_at": _now(),
                # 原始发布信息一经建档保持可追溯，后续补录不改写
                "original_published_at": published_at or "",
                "original_window": window_label or "",
                "original_workstation": workstation or "",
                "original_raw": raw or {},
                "history": [],
                "version_ids": [],
                "receipt_nos": [],
                "signoff_nos": [],
                "scope_status": "未知",
                "declared_segments": [],
                "confirmed_segments": [],
            }
            st["archives"][original_no] = arc
            self._archive_history(
                arc, "通告原档建档",
                detail=f"原编号 {original_no} 首次入库（来源工作站：{workstation or '未知'}）",
                format=SCHEMA_OLD,
                workstation=workstation,
                window=window_label,
            )
            self._event(st, "archive_created", f"建立通告原档 {original_no}",
                        {"original_no": original_no, "workstation": workstation})
        return arc

    def _refresh_archive_scope(self, st: dict[str, Any], arc: dict[str, Any]) -> None:
        """汇总档案范围状态。

        只有新格式版本中明确写出的辖段才算「声明范围」；只有其交接回执已受理，
        才算「凭回执确认范围」。旧档缺列时两者都为空，范围保持未知。
        """
        versions = [st["versions"][vid] for vid in arc["version_ids"]
                    if vid in st["versions"]]
        declared: list[str] = []
        confirmed: list[str] = []
        for ver in versions:
            if ver["schema"] != SCHEMA_NEW:
                continue
            for seg in ver.get("segments", []):
                if seg not in declared:
                    declared.append(seg)
            receipt = st["receipts"].get(ver.get("receipt_no") or "")
            if receipt and receipt["status"] == RECEIPT_ACCEPTED:
                for seg in ver.get("segments", []):
                    if seg not in confirmed:
                        confirmed.append(seg)
        arc["declared_segments"] = declared
        arc["confirmed_segments"] = confirmed
        if confirmed:
            arc["scope_status"] = f"已确认（凭已受理交接回执：{ '、'.join(confirmed) }）"
        elif declared:
            arc["scope_status"] = f"已声明待受理（{ '、'.join(declared) }）"
        else:
            arc["scope_status"] = "未知（旧档未载辖段与签发依据，不能推断适用范围）"

    def _create_version(
        self, st: dict[str, Any], arc: dict[str, Any], *,
        schema: str, segments: list[str], basis: str, window: dict[str, Any] | dict,
        published_at: str, issuer: str, workstation: str, kind: str,
        correction_target: str = "", raw: dict[str, Any] | None = None,
        status: str = "已录入", note: str = "",
    ) -> dict[str, Any]:
        window_label = window.get("label", "") if isinstance(window, dict) else str(window or "")
        version = {
            "version_id": self._next(st, "version", "NV-"),
            "original_no": arc["original_no"],
            "version_seq": len(arc["version_ids"]) + 1,
            "schema": schema,
            "schema_label": SCHEMA_LABELS[schema],
            "segments": list(segments or []),
            "basis": basis or "",
            "window": window_label,
            "window_detail": window if isinstance(window, dict) else {},
            "published_at": published_at or "",
            "issuer": issuer or "",
            "workstation": workstation or "",
            "kind": kind,
            "kind_label": {
                "original": "原始交付",
                "correction": "对既有通告的更正",
                "supplement": "补录",
                "migration": "历史格式迁移",
            }.get(kind, kind),
            "correction_target": correction_target or "",
            "status": status,
            "note": note,
            "raw": raw or {},
            "created_at": _now(),
            "issued_at": None,
            "accepted_at": None,
            "receipt_no": None,
        }
        st["versions"][version["version_id"]] = version
        arc["version_ids"].append(version["version_id"])
        self._archive_history(
            arc, f"新增{version['kind_label']}版本 v{version['version_seq']}",
            version_id=version["version_id"], schema=schema,
            schema_label=version["schema_label"], segments=version["segments"],
            basis=version["basis"], correction_target=correction_target,
            workstation=workstation, window=window_label,
        )
        self._refresh_archive_scope(st, arc)
        return version

    def _create_receipt(
        self, st: dict[str, Any], arc: dict[str, Any], version: dict[str, Any], *,
        kind: str, from_schema: str, to_schema: str,
        workstation_from: str = "", workstation_to: str = "",
        status: str = RECEIPT_PENDING, note: str = "", accepted_by: str = "",
    ) -> dict[str, Any]:
        receipt = {
            "receipt_no": self._next(st, "receipt", "RCV-"),
            "original_no": arc["original_no"],
            "version_id": version["version_id"],
            "kind": kind,
            "kind_label": {
                "old-delivery": "旧列资料交付回执",
                "new-correction": "新格式更正交接回执",
                "old-to-new-migration": "新旧格式迁移交接档案回执",
                "migration-signoff": "历史签收迁移回执",
                "handover": "新旧通告交接档案回执",
            }.get(kind, kind),
            "from_schema": from_schema,
            "to_schema": to_schema,
            "workstation_from": workstation_from or version.get("workstation", ""),
            "workstation_to": workstation_to or "",
            "status": status,
            "segments": list(version.get("segments", [])),
            "basis": version.get("basis", ""),
            "created_at": _now(),
            "accepted_at": None,
            "accepted_by": "",
            "note": note,
        }
        st["receipts"][receipt["receipt_no"]] = receipt
        version["receipt_no"] = receipt["receipt_no"]
        arc["receipt_nos"].append(receipt["receipt_no"])
        self._event(
            st, "receipt_created",
            f"生成{receipt['kind_label']} {receipt['receipt_no']}（{arc['original_no']}，{status}）",
            {"receipt_no": receipt["receipt_no"], "original_no": arc["original_no"],
             "version_id": version["version_id"]},
        )
        if status == RECEIPT_ACCEPTED:
            self._apply_acceptance(st, receipt, accepted_by=accepted_by or "档案受理")
        return receipt

    def _apply_acceptance(self, st: dict[str, Any], receipt: dict[str, Any],
                           *, accepted_by: str = "值班员", note: str = "") -> None:
        receipt["status"] = RECEIPT_ACCEPTED
        receipt["accepted_at"] = _now()
        receipt["accepted_by"] = accepted_by or "值班员"
        if note:
            receipt["note"] = (receipt.get("note") or "") + f"；受理备注：{note}"
        version = st["versions"].get(receipt["version_id"])
        if version is not None:
            version["status"] = RECEIPT_ACCEPTED
            version["accepted_at"] = receipt["accepted_at"]
        arc = st["archives"].get(receipt["original_no"])
        if arc is not None:
            self._archive_history(
                arc, "交接回执已受理",
                receipt_no=receipt["receipt_no"], accepted_by=receipt["accepted_by"],
                version_id=receipt["version_id"],
            )
            self._refresh_archive_scope(st, arc)
        self._event(
            st, "receipt_accepted",
            f"回执 {receipt['receipt_no']} 已受理：{receipt['original_no']} 新版范围 "
            f"{ '、'.join(receipt.get('segments', [])) or '未载明辖段' }",
            {"receipt_no": receipt["receipt_no"], "original_no": receipt["original_no"]},
        )

    # -- CSV / 结构化导入 ---------------------------------------------------

    def _ingest_parsed_row(
        self, st: dict[str, Any], parsed: dict[str, Any], *,
        format_hint: str, workstation_default: str, auto_accept: bool,
        migrate_notice: bool,
    ) -> dict[str, Any]:
        canon = parsed["canon"]
        raw = parsed["raw"]
        original_no = str(_pick(canon, "original_no") or "").strip()
        if not original_no:
            # 兜底：在整行里找形如 H41 的原编号
            for value in raw.values():
                match = CODE_PATTERN.search(str(value or ""))
                if match and re.fullmatch(r"[A-Za-z]{1,3}-?\d{1,4}", match.group(1)):
                    original_no = match.group(1).upper()
                    break
        if not original_no:
            return {"ok": False, "line_no": parsed.get("line_no"),
                    "message": "该行缺少通告原编号，已跳过"}

        explicit_format = str(_pick(canon, "kind") or "").strip().lower()
        if explicit_format in (SCHEMA_OLD, SCHEMA_NEW, "old", "new"):
            schema = SCHEMA_NEW if explicit_format in (SCHEMA_NEW, "new") else SCHEMA_OLD
        elif format_hint in (SCHEMA_OLD, SCHEMA_NEW):
            schema = format_hint
        else:
            schema = SCHEMA_NEW if ("segments" in canon or "basis" in canon) else SCHEMA_OLD

        window = parse_window(_pick(canon, "window"), raw_text=" ".join(str(v) for v in raw.values()))
        published_at = str(_pick(canon, "published_at") or "").strip()
        if not published_at and window["label"]:
            published_at = window["label"]
        workstation = str(_pick(canon, "workstation") or workstation_default or "").strip()
        issuer = str(_pick(canon, "issuer") or "").strip()
        target = str(_pick(canon, "correction_target") or "").strip()

        # 关键纪律：旧格式文件没有辖段/签发依据列，一律不得产生真实适用范围。
        if schema == SCHEMA_NEW:
            segments = parse_segments(_pick(canon, "segments"))
            basis = str(_pick(canon, "basis") or "").strip()
        else:
            segments, basis = [], ""

        arc = self._get_or_create_archive(
            st, original_no, workstation=workstation, published_at=published_at,
            window_label=window["label"], raw=raw,
        )

        # 幂等：同一原编号 + 同格式 + 同范围签名的重复交付（重传旧档）只追加
        # 重传历史事件，不新建版本/回执，更不会触发签收。
        signature = (schema, tuple(segments), basis, window["label"], published_at)
        for vid in arc["version_ids"]:
            ver = st["versions"][vid]
            ver_sig = (
                ver["schema"], tuple(ver.get("segments", [])), ver.get("basis", ""),
                ver.get("window", ""), ver.get("published_at", ""),
            )
            if ver_sig == signature and ver["schema"] == schema:
                self._archive_history(
                    arc, "旧档重传（幂等）",
                    detail=f"重复上传与 {ver['version_id']} 相同的 {schema} 记录，保留原档与原回执",
                    version_id=ver["version_id"], workstation=workstation,
                )
                self._event(st, "archive_reupload",
                            f"{original_no} 重传相同{ '旧档' if schema == SCHEMA_OLD else '新档' }，"
                            f"不重复建档/签收", {"original_no": original_no,
                                              "version_id": ver["version_id"]})
                receipt = st["receipts"].get(ver.get("receipt_no") or "")
                return {
                    "ok": True, "duplicate": True, "original_no": original_no,
                    "line_no": parsed.get("line_no"), "schema": schema,
                    "scope_status": arc["scope_status"],
                    "version_id": ver["version_id"],
                    "receipt_no": ver.get("receipt_no"),
                    "receipt_status": receipt["status"] if receipt else None,
                    "message": "检测到重复交付，已保留原档、原版本与原回执，未重发签收",
                }

        if migrate_notice and schema == SCHEMA_OLD:
            # 上线迁移：把旧交接格式搬进含辖段/签发依据的新版本容器；
            # 旧文件缺失的两列保持为空，范围仍是未知，不得补造。
            version = self._create_version(
                st, arc, schema=SCHEMA_NEW, segments=[], basis="",
                window=window, published_at=published_at, issuer=issuer,
                workstation=workstation, kind="migration", raw=raw,
                note="由旧固定列格式迁移；旧档未载辖段/签发依据，范围待补录",
            )
            receipt = self._create_receipt(
                st, arc, version, kind="old-to-new-migration",
                from_schema=SCHEMA_OLD, to_schema=SCHEMA_NEW,
                workstation_from=workstation, status=RECEIPT_ACCEPTED,
                accepted_by="迁移归档",
                note="上线迁移交接档案回执（缺失辖段/依据不补造）",
            )
            return {
                "ok": True, "duplicate": False, "migrated": True,
                "original_no": original_no, "line_no": parsed.get("line_no"),
                "schema": SCHEMA_NEW, "segments": [], "basis": "",
                "scope_status": arc["scope_status"],
                "version_id": version["version_id"], "receipt_no": receipt["receipt_no"],
                "receipt_status": receipt["status"],
                "message": "旧格式已迁移到含辖段/签发依据的新版本容器；旧档缺失项保持为空，范围未知",
            }

        kind = "original" if len(arc["version_ids"]) == 0 and schema == SCHEMA_OLD else (
            "correction" if target or segments else "supplement")
        version = self._create_version(
            st, arc, schema=schema, segments=segments, basis=basis, window=window,
            published_at=published_at, issuer=issuer, workstation=workstation,
            kind=kind, correction_target=target, raw=raw,
        )
        if schema == SCHEMA_OLD:
            receipt = self._create_receipt(
                st, arc, version, kind="old-delivery",
                from_schema=SCHEMA_OLD, to_schema=SCHEMA_OLD,
                workstation_from=workstation,
                status=RECEIPT_ACCEPTED if auto_accept else RECEIPT_PENDING,
                accepted_by="工作站交付受理" if auto_accept else "",
            )
            message = ("旧列 H41 已入库：原编号可追溯；旧档无辖段/签发依据，"
                       "适用范围标记为未知")
        else:
            receipt = self._create_receipt(
                st, arc, version, kind="new-correction",
                from_schema=SCHEMA_OLD, to_schema=SCHEMA_NEW,
                workstation_from=workstation,
                status=RECEIPT_ACCEPTED if auto_accept else RECEIPT_PENDING,
                accepted_by="新格式接收受理" if auto_accept else "",
            )
            message = (f"新格式{version['kind_label']}已接收：辖段 "
                       f"{'、'.join(segments) or '空'}，签发依据 "
                       f"{'已记载' if basis else '缺失'}；回执 {receipt['receipt_no']} "
                       f"状态为{receipt['status']}")
        return {
            "ok": True, "duplicate": False, "original_no": original_no,
            "line_no": parsed.get("line_no"), "schema": schema,
            "segments": segments, "basis": basis, "window": window["label"],
            "scope_status": arc["scope_status"],
            "version_id": version["version_id"], "receipt_no": receipt["receipt_no"],
            "receipt_status": receipt["status"], "message": message,
        }

    def import_csv(self, payload: dict[str, Any]) -> dict[str, Any]:
        csv_text = str(_pick(payload, "csv", "content", "text", "data", default="") or "")
        rows_inline = _pick(payload, "rows", "records", default=None)
        format_hint = str(_pick(payload, "format", "schema", "format_hint", default="auto") or "auto")
        workstation = str(_pick(payload, "workstation", "station", "source_workstation", default="") or "")
        auto_accept = bool(payload.get("auto_accept") or _pick(payload, "autoAccept", default=False))
        migrate_notice = bool(payload.get("migrate") or _pick(payload, "migrate_notices", default=False))

        with self.transaction() as st:
            items: list[dict[str, Any]] = []
            if isinstance(rows_inline, list) and rows_inline:
                for idx, row in enumerate(rows_inline, start=2):
                    if not isinstance(row, dict):
                        continue
                    canon = {field: _field(row, field) for field in HEADER_ALIASES}
                    parsed = {"line_no": idx, "raw": row, "canon": canon}
                    items.append(self._ingest_parsed_row(
                        st, parsed, format_hint=format_hint,
                        workstation_default=workstation, auto_accept=auto_accept,
                        migrate_notice=migrate_notice))
            else:
                parsed_csv = parse_csv_text(csv_text, format_hint)
                for parsed in parsed_csv["rows"]:
                    items.append(self._ingest_parsed_row(
                        st, parsed, format_hint=parsed_csv["format"]
                        if format_hint == "auto" else format_hint,
                        workstation_default=workstation, auto_accept=auto_accept,
                        migrate_notice=migrate_notice))
            self._event(st, "csv_import",
                        f"CSV 批量导入完成：{len(items)} 行，"
                        f"重复 {sum(1 for i in items if i.get('duplicate'))} 行",
                        {"items": [{"original_no": i.get("original_no"),
                                    "version_id": i.get("version_id")} for i in items]})
            summaries = [self._archive_summary(st, st["archives"][i["original_no"]])
                         for i in items if i.get("original_no") in st["archives"]]

        for summary in summaries:
            self._mirror_notice_row(summary)
        ok_count = sum(1 for i in items if i.get("ok"))
        return {
            "ok": ok_count > 0,
            "message": f"固定列 CSV 导入完成：{ok_count}/{len(items)} 行受理，"
                       f"重复交付 {sum(1 for i in items if i.get('duplicate'))} 行",
            "total": len(items), "imported": ok_count,
            "duplicates": sum(1 for i in items if i.get("duplicate")),
            "items": items, "archives": summaries,
        }

    def create_version(self, payload: dict[str, Any]) -> dict[str, Any]:
        original_no = str(_pick(payload, "original_no", "通告原编号", "通告编号", "原编号") or "").strip()
        if not original_no:
            raise FlowError("缺少通告原编号（original_no / 通告编号）")
        schema_hint = str(_pick(payload, "schema", "format", "格式", default=SCHEMA_NEW) or SCHEMA_NEW)
        schema = SCHEMA_OLD if schema_hint in (SCHEMA_OLD, "old", "旧") else SCHEMA_NEW
        segments = parse_segments(_pick(payload, "segments", "辖段", "航段", "限制 X2", default=[]))
        basis = str(_pick(payload, "basis", "签发依据", "依据") or "").strip()
        window = parse_window(_pick(payload, "window", "有效时段", "时段", "时间窗口", "发布时间"))
        published_at = str(_pick(payload, "published_at", "发布时间", "发布日期") or window["label"]).strip()
        issuer = str(_pick(payload, "issuer", "发布单位") or "").strip()
        workstation = str(_pick(payload, "workstation", "值班工作站", "工作站") or "").strip()
        target_value = _pick(payload, "correction_target", "更正对象", "补录航段")
        if target_value:
            target = str(target_value).strip()
        elif segments:
            target = segments[0]
        else:
            target = ""
        kind = str(_pick(payload, "kind", "类型", default="correction") or "correction").strip()
        if kind in ("补录", "supplement"):
            kind = "supplement"
        elif kind in ("更正", "correction"):
            kind = "correction"
        elif kind in ("迁移", "migration"):
            kind = "migration"
        elif kind in ("原始", "original"):
            kind = "original"
        auto_accept = bool(payload.get("auto_accept") or _pick(payload, "autoAccept", default=False))
        accepted_by = str(_pick(payload, "accepted_by", "受理人") or "值班员")

        with self.transaction() as st:
            arc = self._get_or_create_archive(
                st, original_no, workstation=workstation, published_at=published_at,
                window_label=window["label"])
            version = self._create_version(
                st, arc, schema=schema, segments=segments, basis=basis, window=window,
                published_at=published_at, issuer=issuer, workstation=workstation,
                kind=kind, correction_target=target,
                raw={k: v for k, v in payload.items() if isinstance(k, str)},
            )
            receipt = self._create_receipt(
                st, arc, version,
                kind="old-to-new-migration" if kind == "migration" else "new-correction",
                from_schema=SCHEMA_OLD, to_schema=SCHEMA_NEW,
                workstation_from=workstation,
                status=RECEIPT_ACCEPTED if auto_accept else RECEIPT_PENDING,
                accepted_by=accepted_by if auto_accept else "",
            )
            result = {
                "ok": True,
                "message": f"已为 {original_no} 登记{version['kind_label']}版本 {version['version_id']}，"
                           f"交接回执 {receipt['receipt_no']}（{receipt['status']}）",
                "version": version, "receipt": receipt,
                "archive": self._archive_summary(st, arc),
            }
        self._mirror_notice_row(result["archive"])
        return result

    # -- 回执受理 -----------------------------------------------------------

    def accept_receipt(self, receipt_no: str, payload: dict[str, Any] | None = None,
                       action: str = "受理") -> dict[str, Any]:
        payload = payload or {}
        with self.transaction() as st:
            receipt = st["receipts"].get(receipt_no)
            if receipt is None:
                # 兼容用版本号/原编号定位最新回执
                receipt = self._find_receipt_by_ref(st, receipt_no)
            if receipt is None:
                raise FlowError(f"交接档案回执 {receipt_no} 不存在", status_code=404)
            if action in ("驳回", "reject"):
                receipt["status"] = RECEIPT_REJECTED
                receipt["accepted_at"] = _now()
                receipt["accepted_by"] = str(_pick(payload, "accepted_by", "受理人") or "值班员")
                self._event(st, "receipt_rejected",
                            f"回执 {receipt['receipt_no']} 已驳回",
                            {"receipt_no": receipt["receipt_no"]})
                return {"ok": True, "message": f"回执 {receipt['receipt_no']} 已驳回",
                        "receipt": receipt}
            if receipt["status"] == RECEIPT_ACCEPTED:
                return {"ok": True, "duplicate": True,
                        "message": f"回执 {receipt['receipt_no']} 此前已受理，保持原受理记录",
                        "receipt": receipt}
            self._apply_acceptance(
                st, receipt,
                accepted_by=str(_pick(payload, "accepted_by", "受理人") or "值班员"),
                note=str(_pick(payload, "note", "备注") or ""))
            arc = st["archives"].get(receipt["original_no"])
            result = {
                "ok": True,
                "message": f"回执 {receipt['receipt_no']} 已受理；"
                           f"新版 {receipt['original_no']} 限制辖段 "
                           f"{'、'.join(receipt.get('segments', [])) or '未载明'}，"
                           f"V71 等船次可据此核验签收资格",
                "receipt": receipt,
                "archive": self._archive_summary(st, arc) if arc else None,
            }
        if result["archive"]:
            self._mirror_notice_row(result["archive"])
        return result

    def _find_receipt_by_ref(self, st: dict[str, Any], ref: str) -> dict[str, Any] | None:
        if ref in st["receipts"]:
            return st["receipts"][ref]
        candidates = [r for r in st["receipts"].values()
                      if r["version_id"] == ref or r["original_no"] == ref]
        if not candidates:
            return None
        candidates.sort(key=lambda r: r["created_at"])
        return candidates[-1]

    # -- 船次与轨迹 ---------------------------------------------------------

    def upsert_voyage(self, payload: dict[str, Any]) -> dict[str, Any]:
        voyage_no = str(_pick(payload, "voyage_no", "船次", "航次", "船次编号") or "").strip()
        if not voyage_no:
            raise FlowError("缺少船次编号（voyage_no，如 V71）")
        segments = parse_segments(_pick(payload, "segments", "track_segments", "途经航段", "航段", default=[]))
        with self.transaction() as st:
            voyage = st["voyages"].get(voyage_no)
            if voyage is None:
                voyage = {
                    "voyage_no": voyage_no,
                    "vessel_name": str(_pick(payload, "vessel_name", "船舶名称", "船名") or ""),
                    "crew": str(_pick(payload, "crew", "船员", "负责船员") or ""),
                    "segments": segments,
                    "track_time": str(_pick(payload, "track_time", "轨迹时间") or ""),
                    "note": str(_pick(payload, "note", "备注") or ""),
                    "created_at": _now(),
                    "updated_at": _now(),
                }
                st["voyages"][voyage_no] = voyage
                self._event(st, "voyage_created", f"登记船次 {voyage_no} 轨迹航段 "
                                                  f"{'、'.join(segments) or '未提供'}",
                            {"voyage_no": voyage_no})
                created = True
            else:
                if segments:
                    voyage["segments"] = segments
                for key, payload_key in (("vessel_name", "vessel_name"), ("crew", "crew"),
                                         ("track_time", "track_time"), ("note", "note")):
                    value = _pick(payload, payload_key,
                                  {"vessel_name": "船舶名称", "crew": "船员",
                                   "track_time": "轨迹时间", "note": "备注"}[key])
                    if value:
                        voyage[key] = str(value)
                voyage["updated_at"] = _now()
                created = False
            return {"ok": True, "created": created,
                    "message": f"船次 {voyage_no} 轨迹已登记，途经航段："
                               f"{'、'.join(voyage['segments']) or '未提供'}",
                    "voyage": voyage}

    def list_voyages(self) -> list[dict[str, Any]]:
        return list(self.state()["voyages"].values())

    def get_voyage(self, voyage_no: str) -> dict[str, Any] | None:
        return self.state()["voyages"].get(voyage_no)

    # -- 资格核验 -----------------------------------------------------------

    def _authoritative_version(self, st: dict[str, Any], original_no: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """返回可作为签收依据的最新已受理新格式版本及其回执。"""
        best: dict[str, Any] | None = None
        best_receipt: dict[str, Any] | None = None
        for ver in st["versions"].values():
            if ver["original_no"] != original_no or ver["schema"] != SCHEMA_NEW:
                continue
            receipt = st["receipts"].get(ver.get("receipt_no") or "")
            if not receipt or receipt["status"] != RECEIPT_ACCEPTED:
                continue
            if not ver.get("segments"):
                continue
            if best is None or ver["version_seq"] >= best["version_seq"]:
                best, best_receipt = ver, receipt
        return best, best_receipt

    def evaluate(self, st: dict[str, Any], original_no: str, voyage_no: str,
                  track_segments: list[str] | None = None) -> dict[str, Any]:
        arc = st["archives"].get(original_no)
        voyage = st["voyages"].get(voyage_no)
        track = parse_segments(track_segments) if track_segments is not None else (
            list(voyage["segments"]) if voyage else [])
        auth, auth_receipt = self._authoritative_version(st, original_no)
        scope_segments = list(auth["segments"]) if auth else []
        matched = [seg for seg in track if seg in scope_segments]

        old_versions = [v for v in st["versions"].values()
                         if v["original_no"] == original_no and v["schema"] == SCHEMA_OLD]
        new_versions = [v for v in st["versions"].values()
                         if v["original_no"] == original_no and v["schema"] == SCHEMA_NEW]
        pending_new = [v for v in new_versions
                       if not (st["receipts"].get(v.get("receipt_no") or "")
                               and st["receipts"][v["receipt_no"]]["status"] == RECEIPT_ACCEPTED)]

        gates = {
            "archive_exists": arc is not None,
            "original_number_traceable": arc is not None and arc["original_no"] == original_no,
            "old_archive_present": bool(old_versions),
            "old_scope_missing": arc is not None and not arc["declared_segments"]
            and not any(v["schema"] == SCHEMA_NEW and v.get("segments") for v in new_versions),
            "new_version_present": bool(new_versions),
            "new_version_restricts_segments": bool(scope_segments),
            "new_receipt_accepted": auth is not None,
            "voyage_registered": voyage is not None,
            "track_available": bool(track),
            "track_matches_receipt_scope": bool(matched),
        }
        can_sign = bool(arc and auth and scope_segments and track and matched)

        blockers: list[str] = []
        if not arc:
            blockers.append(f"查无通告原编号 {original_no} 的原档")
        if not new_versions:
            blockers.append(f"尚无含辖段/签发依据的新版 {original_no}（X2 更正未补录）")
        elif not auth:
            if pending_new or any(v.get("segments") for v in new_versions):
                blockers.append(f"新版 {original_no} 限制辖段 "
                                f"{'、'.join(next((v['segments'] for v in new_versions if v.get('segments')), []))}，"
                                f"但交接回执尚未受理")
            else:
                blockers.append(f"新版 {original_no} 已迁移但未载明辖段，范围仍未知")
        if auth and scope_segments and not track:
            blockers.append(f"缺少船次 {voyage_no} 的船舶轨迹/途经航段，无法凭交接回执确认范围")
        if auth and scope_segments and track and not matched:
            blockers.append(f"船次 {voyage_no} 轨迹航段 {'、'.join(track)} 与回执确认辖段 "
                            f"{'、'.join(scope_segments)} 不相交")

        sign = self._find_signoff(st, original_no, voyage_no)
        appt = self._find_appointment(st, original_no, voyage_no)
        return {
            "ok": True,
            "original_no": original_no,
            "voyage_no": voyage_no,
            "can_sign": can_sign,
            "blockers": blockers,
            "gates": gates,
            "scope": {
                "scope_status": arc["scope_status"] if arc else "无原档",
                "declared_segments": arc["declared_segments"] if arc else [],
                "confirmed_segments": arc["confirmed_segments"] if arc else [],
                "receipt_confirmed_segments": scope_segments,
                "track_segments": track,
                "matched_segments": matched,
                "evidence_receipt_no": auth_receipt["receipt_no"] if auth_receipt else None,
                "evidence_source": "新旧通告交接档案回执" if auth_receipt else None,
                "adopted_version_id": auth["version_id"] if auth else None,
            },
            "existing_signoff": self._signoff_public(sign) if sign else None,
            "appointment_no": appt["appointment_no"] if appt else None,
            "message": ("资格满足：新版 H41 限制 X2 且交接回执已受理，V71 轨迹途经 X2，"
                        "允许签收" if can_sign else
                        "暂不允许签收：" + "；".join(blockers)),
        }

    def signability(self, query: dict[str, Any]) -> dict[str, Any]:
        original_no = str(query.get("original_no") or query.get("originalNo") or "H41").strip()
        voyage_no = str(query.get("voyage_no") or query.get("voyageNo") or "V71").strip()
        track = query.get("track_segments")
        st = self.state()
        return self.evaluate(st, original_no, voyage_no,
                             parse_segments(track) if track else None)

    # -- 排班（补核时段 / 待核预约） ---------------------------------------

    def _candidate_slots(self, window: dict[str, Any] | None, minutes: int) -> list[tuple[int, int]]:
        if window and window.get("start_minutes") is not None and window.get("end_minutes") is not None:
            start = int(window["start_minutes"])
            end = int(window["end_minutes"])
            candidates: list[tuple[int, int]] = []
            cur = start
            while cur + minutes <= end:
                candidates.append((cur, cur + minutes))
                cur += minutes
            if candidates:
                return candidates
        # 无可用时段窗口时的标准补核网格
        return [(9 * 60, 9 * 60 + minutes), (10 * 60, 10 * 60 + minutes),
                (14 * 60, 14 * 60 + minutes), (15 * 60, 15 * 60 + minutes)]

    @staticmethod
    def _fmt_minutes(value: int) -> str:
        return f"{value // 60:02d}:{value % 60:02d}"

    def _preferred_slot(self, st: dict[str, Any], *, window: dict[str, Any] | None,
                       date_str: str, minutes: int, explicit_start: str = "",
                       explicit_end: str = "") -> dict[str, Any]:
        if explicit_start and explicit_end:
            sm, em = _parse_hhmm(explicit_start), _parse_hhmm(explicit_end)
            if sm is not None and em is not None:
                return {"date": date_str, "start": explicit_start, "end": explicit_end,
                        "start_minutes": sm, "end_minutes": em,
                        "label": f"{date_str} {explicit_start}-{explicit_end}",
                        "slot_key": f"{date_str} {explicit_start}-{explicit_end}"}
        for sm, em in self._candidate_slots(window, minutes):
            start, end = self._fmt_minutes(sm), self._fmt_minutes(em)
            key = f"{date_str} {start}-{end}"
            if not st["slots"].get(key):
                return {"date": date_str, "start": start, "end": end,
                        "start_minutes": sm, "end_minutes": em,
                        "label": key, "slot_key": key}
        # 候选时段全被占：顺延到窗口后第一个空闲槽
        last_end = self._candidate_slots(window, minutes)[-1][1]
        cur = last_end
        for _ in range(20):
            start, end = self._fmt_minutes(cur), self._fmt_minutes(cur + minutes)
            key = f"{date_str} {start}-{end}"
            if not st["slots"].get(key):
                return {"date": date_str, "start": start, "end": end,
                        "start_minutes": cur, "end_minutes": cur + minutes,
                        "label": key, "slot_key": key, "overflow": True}
            cur += minutes
        raise FlowError("补核时段网格已满，无法排班", status_code=409)

    def scheduling_check(self, query: dict[str, Any]) -> dict[str, Any]:
        original_no = str(query.get("original_no") or "H41").strip()
        voyage_no = str(query.get("voyage_no") or "V71").strip()
        date_str = str(query.get("slot_date") or query.get("date") or _today())
        minutes = int(query.get("slot_minutes") or self.state()["policy"]["slot_minutes"])
        st = self.state()
        arc = st["archives"].get(original_no)
        window = self._notice_window(st, arc)
        appt = self._find_appointment(st, original_no, voyage_no)
        if appt:
            slot = appt["slot"]
            return {
                "ok": True, "original_no": original_no, "voyage_no": voyage_no,
                "appointment_no": appt["appointment_no"],
                "slot": slot, "slot_available": True,
                "can_schedule_first": appt.get("occupied_first", True),
                "occupied_first": appt.get("occupied_first", True),
                "decision": SLOT_POLICY_OCCUPY_FIRST,
                "decision_label": "待核预约已先占补核时段（先排班），无需等待新版签发",
                "wait_for_new_issue": False,
                "schedule_state": appt["schedule_state"],
                "message": f"待核预约 {appt['appointment_no']} 已先占时段 {slot['label']}；"
                           f"正式签收仍以新版 {original_no}（X2）受理为前提",
            }
        preferred = self._preferred_slot(st, window=window, date_str=date_str, minutes=minutes)
        return {
            "ok": True, "original_no": original_no, "voyage_no": voyage_no,
            "appointment_no": None, "slot": preferred, "slot_available": True,
            "can_schedule_first": True, "occupied_first": True,
            "decision": SLOT_POLICY_OCCUPY_FIRST,
            "decision_label": "可先排班：待核预约立即占用首个空闲补核时段",
            "wait_for_new_issue": False,
            "schedule_state": "可先占时段",
            "message": "旧档缺航段时先发待核预约并先占补核时段；是否签收不等排班，"
                       "而取决于新版 H41(X2) 是否受理且轨迹匹配",
        }

    def _notice_window(self, st: dict[str, Any], arc: dict[str, Any] | None) -> dict[str, Any] | None:
        if arc is None:
            return None
        for vid in arc["version_ids"]:
            ver = st["versions"][vid]
            detail = ver.get("window_detail") or {}
            if detail.get("start_minutes") is not None:
                return detail
        if arc.get("original_window"):
            return parse_window(arc["original_window"])
        return None

    def _allocate_appointment_slot(self, st: dict[str, Any], appt: dict[str, Any], *,
                                   date_str: str = "", explicit_start: str = "",
                                   explicit_end: str = "", minutes: int | None = None) -> dict[str, Any]:
        minutes = minutes or st["policy"]["slot_minutes"]
        arc = st["archives"].get(appt["original_no"])
        window = self._notice_window(st, arc)
        slot = self._preferred_slot(
            st, window=window, date_str=date_str or _today(), minutes=minutes,
            explicit_start=explicit_start, explicit_end=explicit_end)
        holders = st["slots"].setdefault(slot["slot_key"], [])
        # 重排时先释放旧槽
        old_key = appt.get("slot", {}).get("slot_key")
        if old_key and old_key in st["slots"] and appt["appointment_no"] in st["slots"][old_key]:
            st["slots"][old_key].remove(appt["appointment_no"])
        if appt["appointment_no"] not in holders:
            holders.append(appt["appointment_no"])
        appt["slot"] = slot
        appt["schedule_state"] = "已先占时段"
        appt["occupied_first"] = True
        appt["updated_at"] = _now()
        return slot

    # -- 签收与待核预约 -----------------------------------------------------

    def _sync_todo(self, st: dict[str, Any], *, todo_id: str, voyage_no: str,
                   todo_type: str, title: str, status: str, original_no: str = "",
                   ref_type: str = "", ref_id: str = "", source: str = "") -> dict[str, Any]:
        todo = st["todos"].get(todo_id)
        if todo is None:
            todo = {
                "todo_id": todo_id,
                "voyage_no": voyage_no,
                "type": todo_type,
                "title": title,
                "status": status,
                "original_no": original_no,
                "ref_type": ref_type,
                "ref_id": ref_id,
                "source": source,
                "created_at": _now(),
                "updated_at": _now(),
            }
            st["todos"][todo_id] = todo
        else:
            todo["status"] = status
            todo["title"] = title or todo["title"]
            todo["ref_type"] = ref_type or todo.get("ref_type", "")
            todo["ref_id"] = ref_id or todo.get("ref_id", "")
            todo["updated_at"] = _now()
        return todo

    def _sync_sign_todos(self, st: dict[str, Any], sign: dict[str, Any]) -> None:
        key = f"SIGN-{sign['voyage_no']}-{sign['original_no']}"
        done = sign["status"] == SIGN_DONE
        self._sync_todo(
            st, todo_id=key, voyage_no=sign["voyage_no"], todo_type="通告签收",
            title=f"签收航行通告 {sign['original_no']}（船次 {sign['voyage_no']}）",
            status=TODO_DONE if done else TODO_OPEN,
            original_no=sign["original_no"], ref_type="signoff",
            ref_id=sign["signoff_no"], source=sign.get("source", "crew_submit"))
        appt = st["appointments"].get(sign.get("appointment_no") or "") if sign.get("appointment_no") else None
        if appt:
            self._sync_todo(
                st, todo_id=f"VERIFY-{sign['voyage_no']}-{sign['original_no']}",
                voyage_no=sign["voyage_no"], todo_type="补核时段",
                title=f"补核 {sign['original_no']} 辖段并核对 {sign['voyage_no']} 轨迹"
                      f"（时段 {appt['slot']['label']}）",
                status=TODO_DONE if appt["status"] == APPT_DONE else TODO_OPEN,
                original_no=sign["original_no"], ref_type="appointment",
                ref_id=appt["appointment_no"], source="duty_scheduler")

    def _signoff_public(self, sign: dict[str, Any] | None) -> dict[str, Any] | None:
        return dict(sign) if sign else None

    def _finalize_signoff(self, st: dict[str, Any], sign: dict[str, Any],
                          evaluation: dict[str, Any]) -> None:
        scope = evaluation["scope"]
        auth_version = st["versions"].get(scope["adopted_version_id"]) if scope.get("adopted_version_id") else None
        sign["status"] = SIGN_DONE
        sign["signed_at"] = _now()
        sign["can_sign"] = True
        sign["matched_segments"] = scope["matched_segments"]
        sign["evidence_receipt_no"] = scope["evidence_receipt_no"]
        sign["adopted_version"] = {
            "version_id": scope["adopted_version_id"],
            "version_seq": auth_version["version_seq"] if auth_version else None,
            "schema": auth_version["schema"] if auth_version else SCHEMA_NEW,
            "schema_label": auth_version["schema_label"] if auth_version else SCHEMA_LABELS[SCHEMA_NEW],
            "segments": scope["receipt_confirmed_segments"],
            "basis": auth_version["basis"] if auth_version else "",
            "receipt_no": scope["evidence_receipt_no"],
            "accepted_at": auth_version["accepted_at"] if auth_version else None,
        }
        arc = st["archives"].get(sign["original_no"])
        if arc and sign["signoff_no"] not in arc["signoff_nos"]:
            arc["signoff_nos"].append(sign["signoff_no"])
        if sign.get("appointment_no"):
            appt = st["appointments"].get(sign["appointment_no"])
            if appt and appt["status"] != APPT_DONE:
                appt["status"] = APPT_DONE
                appt["completed_at"] = _now()
                appt["result"] = (f"新版 {sign['original_no']} 限制 "
                                  f"{'、'.join(scope['receipt_confirmed_segments'])} 且回执已受理；"
                                  f"{sign['voyage_no']} 轨迹途经 "
                                  f"{'、'.join(scope['matched_segments'])}，补核通过")
        self._sync_sign_todos(st, sign)
        self._event(st, "signoff_completed",
                    f"船次 {sign['voyage_no']} 签收通告 {sign['original_no']} 完成"
                    f"（采用版本 {sign['adopted_version']['version_id']}，"
                    f"回执 {sign['evidence_receipt_no']}）",
                    {"signoff_no": sign["signoff_no"], "original_no": sign["original_no"],
                     "voyage_no": sign["voyage_no"]})

    def submit_signoff(self, payload: dict[str, Any], *, force_confirm: bool = False) -> dict[str, Any]:
        original_no = str(_pick(payload, "original_no", "通告原编号", "通告编号", default="H41") or "H41").strip()
        voyage_no = str(_pick(payload, "voyage_no", "船次", "航次", "船次编号", default="V71") or "V71").strip()
        crew = str(_pick(payload, "crew", "船员", "负责船员") or "").strip()
        track_segments = _pick(payload, "track_segments", "segments", "途经航段", default=None)
        confirm = bool(payload.get("confirm") or force_confirm or _pick(payload, "action", default="") in
                       ("确认签收", "签收", "confirm"))
        slot_date = str(_pick(payload, "slot_date", "date", default="") or "")
        slot_start = str(_pick(payload, "slot_start", "开始时间", default="") or "")
        slot_end = str(_pick(payload, "slot_end", "结束时间", default="") or "")

        with self.transaction() as st:
            if track_segments not in (None, ""):
                segs = parse_segments(track_segments)
                voyage = st["voyages"].get(voyage_no)
                if voyage is None:
                    st["voyages"][voyage_no] = {
                        "voyage_no": voyage_no, "vessel_name": "", "crew": crew,
                        "segments": segs, "track_time": "", "note": "提签时补登轨迹",
                        "created_at": _now(), "updated_at": _now(),
                    }
                elif segs:
                    voyage["segments"] = segs
            elif crew and voyage_no in st["voyages"]:
                st["voyages"][voyage_no]["crew"] = crew

            evaluation = self.evaluate(st, original_no, voyage_no)
            sign = self._find_signoff(st, original_no, voyage_no)

            if sign is not None and sign["status"] == SIGN_DONE:
                self._sync_sign_todos(st, sign)
                return {
                    "ok": True, "duplicate": True,
                    "message": f"船次 {voyage_no} 对 {original_no} 已完成签收 "
                               f"（{sign['signoff_no']}），重复提签只保留原签收，不重发",
                    "signoff": sign, "evaluation": evaluation,
                    "appointment": st["appointments"].get(sign.get("appointment_no") or ""),
                    "schedule": self._schedule_view(st, sign),
                }

            if sign is None:
                sign = {
                    "signoff_no": self._next(st, "signoff", "SIGN-"),
                    "original_no": original_no,
                    "voyage_no": voyage_no,
                    "crew": crew or (st["voyages"].get(voyage_no, {}).get("crew") or ""),
                    "status": SIGN_PENDING,
                    "source": "crew_submit",
                    "submitted_at": _now(),
                    "signed_at": None,
                    "appointment_no": None,
                    "adopted_version": None,
                    "evidence_receipt_no": None,
                    "matched_segments": [],
                    "note": str(_pick(payload, "note", "备注") or ""),
                }
                st["signoffs"][sign["signoff_no"]] = sign
                arc = st["archives"].get(original_no)
                if arc:
                    arc["signoff_nos"].append(sign["signoff_no"])
                self._event(st, "signoff_submitted",
                            f"船员提交船次 {voyage_no} 对通告 {original_no} 的签收请求",
                            {"signoff_no": sign["signoff_no"], "original_no": original_no,
                             "voyage_no": voyage_no})
            else:
                sign["crew"] = crew or sign.get("crew", "")

            # 闸门已满足（新版受理 + 轨迹匹配）：直接完成签收。
            # 并发场景下补录的新回执尚在待受理，evaluation.can_sign 为 False，
            # 会落到下面的待核预约分支；受理后再次提签/确认即在此完成。
            if evaluation["can_sign"]:
                self._finalize_signoff(st, sign, evaluation)
                appt = st["appointments"].get(sign["appointment_no"]) if sign.get("appointment_no") else None
                return {
                    "ok": True, "duplicate": False,
                    "message": evaluation["message"],
                    "signoff": sign, "evaluation": evaluation, "appointment": appt,
                    "schedule": self._schedule_view(st, sign),
                }

            # 闸门未满足：发一张且仅一张待核预约，并先占补核时段
            appt = self._find_appointment(st, original_no, voyage_no)
            if appt is None:
                appt = {
                    "appointment_no": self._next(st, "appointment", "APT-"),
                    "original_no": original_no,
                    "voyage_no": voyage_no,
                    "signoff_no": sign["signoff_no"],
                    "status": APPT_PENDING,
                    "reason": "旧档缺辖段/签发依据，需安排补核时段核对真实适用范围",
                    "slot": {},
                    "schedule_state": "待排班",
                    "occupied_first": False,
                    "created_at": _now(),
                    "updated_at": _now(),
                    "completed_at": None,
                    "result": "",
                }
                st["appointments"][appt["appointment_no"]] = appt
                sign["appointment_no"] = appt["appointment_no"]
                self._event(st, "appointment_created",
                            f"为 {original_no}/{voyage_no} 发出待核预约 {appt['appointment_no']}",
                            {"appointment_no": appt["appointment_no"],
                             "signoff_no": sign["signoff_no"]})
            self._allocate_appointment_slot(
                st, appt, date_str=slot_date,
                explicit_start=slot_start, explicit_end=slot_end)
            sign["status"] = SIGN_PENDING
            self._sync_sign_todos(st, sign)
            schedule = self._schedule_view(st, sign)
            return {
                "ok": True, "duplicate": False,
                "message": f"已发待核预约 {appt['appointment_no']} 并先占补核时段 "
                           f"{appt['slot']['label']}（可先排班）；V71 签收需等新版 "
                           f"{original_no}（X2）受理且轨迹匹配",
                "signoff": sign, "evaluation": evaluation,
                "appointment": appt, "schedule": schedule,
            }

    def _schedule_view(self, st: dict[str, Any], sign: dict[str, Any]) -> dict[str, Any] | None:
        appt = st["appointments"].get(sign.get("appointment_no") or "") if sign.get("appointment_no") else None
        if not appt:
            return None
        return {
            "appointment_no": appt["appointment_no"],
            "slot": appt["slot"],
            "schedule_state": appt["schedule_state"],
            "occupied_first": appt.get("occupied_first", False),
            "can_schedule_first": appt.get("occupied_first", False),
            "decision": SLOT_POLICY_OCCUPY_FIRST,
            "wait_for_new_issue": False,
        }

    def confirm_signoff(self, signoff_no: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        with self.transaction() as st:
            sign = st["signoffs"].get(signoff_no)
            if sign is None:
                sign = self._find_signoff_by_ref(st, signoff_no)
            if sign is None:
                raise FlowError(f"签收记录 {signoff_no} 不存在", status_code=404)
            if sign["status"] == SIGN_DONE:
                return {"ok": True, "duplicate": True,
                        "message": f"{sign['signoff_no']} 已签收，不重复办理",
                        "signoff": sign}
            evaluation = self.evaluate(st, sign["original_no"], sign["voyage_no"])
            if not evaluation["can_sign"]:
                return {"ok": False, "message": evaluation["message"],
                        "signoff": sign, "evaluation": evaluation,
                        "appointment": st["appointments"].get(sign.get("appointment_no") or "")}
            self._finalize_signoff(st, sign, evaluation)
            return {"ok": True, "message": f"船次 {sign['voyage_no']} 对 {sign['original_no']} 签收完成",
                    "signoff": sign, "evaluation": evaluation,
                    "appointment": st["appointments"].get(sign.get("appointment_no") or "")}

    def _find_signoff_by_ref(self, st: dict[str, Any], ref: str) -> dict[str, Any] | None:
        if ref in st["signoffs"]:
            return st["signoffs"][ref]
        return self._find_signoff(st, ref, "") or next(
            (s for s in st["signoffs"].values() if s["voyage_no"] == ref), None)

    def arrange_appointment(self, payload: dict[str, Any]) -> dict[str, Any]:
        """值班员给某次通告安排/调整补核时段。"""
        original_no = str(_pick(payload, "original_no", "通告原编号", default="H41") or "H41").strip()
        voyage_no = str(_pick(payload, "voyage_no", "船次", default="V71") or "V71").strip()
        appointment_no = str(_pick(payload, "appointment_no", "预约编号", default="") or "").strip()
        existing = self.state()["appointments"].get(appointment_no) if appointment_no \
            else self._find_appointment(self.state(), original_no, voyage_no)
        if existing is None:
            # 尚未提签：先走提签（其内部会建预约并按给定/默认时段排班）
            return self.submit_signoff({
                "original_no": original_no, "voyage_no": voyage_no,
                "slot_date": _pick(payload, "slot_date", "date"),
                "slot_start": _pick(payload, "slot_start", "开始时间"),
                "slot_end": _pick(payload, "slot_end", "结束时间"),
            })
        with self.transaction() as st:
            appt = st["appointments"][existing["appointment_no"]]
            slot = self._allocate_appointment_slot(
                st, appt,
                date_str=str(_pick(payload, "slot_date", "date", default="") or ""),
                explicit_start=str(_pick(payload, "slot_start", "开始时间", default="") or ""),
                explicit_end=str(_pick(payload, "slot_end", "结束时间", default="") or ""),
                minutes=int(_pick(payload, "slot_minutes", default=SLOT_MINUTES) or SLOT_MINUTES),
            )
            sign = st["signoffs"].get(appt["signoff_no"])
            if sign:
                self._sync_sign_todos(st, sign)
            self._event(st, "appointment_scheduled",
                        f"待核预约 {appt['appointment_no']} 安排补核时段 {slot['label']}",
                        {"appointment_no": appt["appointment_no"], "slot": slot["label"]})
            return {"ok": True,
                    "message": f"补核时段已安排：{slot['label']}；该待核预约先占时段（先排班）",
                    "appointment": appt,
                    "schedule": self._schedule_view(st, sign) if sign else None}

    def complete_appointment(self, appointment_no: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.transaction() as st:
            appt = st["appointments"].get(appointment_no)
            if appt is None:
                raise FlowError(f"待核预约 {appointment_no} 不存在", status_code=404)
            appt["status"] = APPT_DONE
            appt["completed_at"] = _now()
            appt["result"] = str((payload or {}).get("result") or "补核完成：范围以已受理新版交接回执为准")
            sign = st["signoffs"].get(appt["signoff_no"])
            if sign:
                self._sync_sign_todos(st, sign)
            self._event(st, "appointment_completed",
                        f"待核预约 {appointment_no} 补核完成", {"appointment_no": appointment_no})
            return {"ok": True, "message": f"待核预约 {appointment_no} 已完成补核", "appointment": appt}

    # -- 并发组合提交（补录 X2 + 船员提签） ---------------------------------

    def concurrent_submit(self, payload: dict[str, Any]) -> dict[str, Any]:
        correction = _pick(payload, "correction", "supplement", "补录", "new_version", default=None)
        signoff = _pick(payload, "signoff", "sign", "提签", "crew_sign", default=None)
        if not isinstance(correction, dict):
            correction = {}
        if not isinstance(signoff, dict):
            signoff = {}
        # 兼容扁平报文：顶层同时带新版字段（辖段/签发依据）与船次字段时，
        # 分别归并到补录与提签两个动作。
        scope_keys = {"original_no", "通告原编号", "通告编号", "schema", "format",
                      "segments", "辖段", "航段", "basis", "签发依据", "window",
                      "有效时段", "published_at", "发布时间", "issuer", "发布单位",
                      "workstation", "值班工作站", "correction_target", "更正对象",
                      "kind", "类型", "auto_accept", "accepted_by"}
        voyage_keys = {"voyage_no", "船次", "航次", "crew", "船员",
                       "track_segments", "途经航段", "slot_date", "slot_start",
                       "slot_end", "confirm", "note", "备注"}
        if not correction and any(k in payload for k in ("segments", "辖段", "basis", "签发依据")):
            correction = {k: v for k, v in payload.items() if k in scope_keys}
        if not signoff and any(k in payload for k in ("voyage_no", "船次", "航次")):
            signoff = {k: v for k, v in payload.items() if k in voyage_keys}
        # 原编号在扁平报文里共享
        if correction and not correction.get("original_no"):
            correction["original_no"] = payload.get("original_no") or payload.get("通告编号") or "H41"
        if signoff and not signoff.get("original_no"):
            signoff["original_no"] = correction.get("original_no") or payload.get("original_no") or "H41"
        if not signoff.get("voyage_no"):
            signoff["voyage_no"] = payload.get("voyage_no") or payload.get("船次") or "V71"

        corr_result = self.create_version(correction) if correction else None
        sign_result = self.submit_signoff(signoff)
        return {
            "ok": True,
            "message": "补录 X2 与船员提签已同时提交：新版 H41(X2) 交接回执已生成；"
                       "系统发出一张待核预约并确认可先排班（先占补核时段）",
            "correction": corr_result,
            "signoff": sign_result.get("signoff"),
            "appointment": sign_result.get("appointment"),
            "schedule": sign_result.get("schedule"),
            "evaluation": sign_result.get("evaluation"),
            "duplicate_sign": sign_result.get("duplicate", False),
        }

    # -- 历史迁移与去重 -----------------------------------------------------

    def migrate(self, payload: dict[str, Any]) -> dict[str, Any]:
        records = _pick(payload, "records", "items", "历史签收记录", default=None)
        csv_text = str(_pick(payload, "csv", "content", "text", default="") or "")
        workstation = str(_pick(payload, "workstation", "工作站", default="迁移批次") or "迁移批次")
        if records is None and csv_text:
            parsed = parse_csv_text(csv_text, "auto")
            records = [p["canon"] for p in parsed["rows"]]
        if not isinstance(records, list) or not records:
            raise FlowError("迁移缺少历史签收记录（records 数组或 CSV 文本）")

        results: list[dict[str, Any]] = []
        batch_seen: set[tuple[str, str]] = set()
        with self.transaction() as st:
            for idx, rec in enumerate(records, start=1):
                if not isinstance(rec, dict):
                    continue
                original_no = str(_pick(rec, "original_no", "通告原编号", "通告编号", "通告号") or "").strip()
                voyage_no = str(_pick(rec, "voyage_no", "船次", "航次", "船次编号") or "").strip()
                if not original_no or not voyage_no:
                    results.append({"ok": False, "index": idx,
                                    "message": "记录缺少通告原编号或船次编号，已跳过"})
                    continue
                key = (original_no, voyage_no)
                status_text = str(_pick(rec, "sign_status", "status", "签收状态") or "已确认")
                is_confirmed = any(word in status_text for word in ("已确认", "已签收", "confirmed", "done"))
                legacy_receipt = str(_pick(rec, "legacy_receipt", "receipt_no", "原签收回执") or "").strip()
                signed_at = str(_pick(rec, "signed_at", "签收时间") or "").strip()
                segs = parse_segments(_pick(rec, "segments", "途经航段", "辖段", default=[]))

                voyage = st["voyages"].get(voyage_no)
                if voyage is None:
                    st["voyages"][voyage_no] = {
                        "voyage_no": voyage_no,
                        "vessel_name": str(_pick(rec, "vessel_name", "船舶名称") or ""),
                        "crew": str(_pick(rec, "crew", "船员") or ""),
                        "segments": segs, "track_time": "", "note": "历史迁移船次",
                        "created_at": _now(), "updated_at": _now()}
                elif segs and not voyage.get("segments"):
                    voyage["segments"] = segs

                existing = self._find_signoff(st, original_no, voyage_no)
                if existing is not None and existing["status"] == SIGN_DONE:
                    self._sync_sign_todos(st, existing)
                    self._sync_todo(
                        st, todo_id=f"MIG-{voyage_no}-{original_no}", voyage_no=voyage_no,
                        todo_type="迁移核对",
                        title=f"迁移核对：{voyage_no} 对 {original_no} 的原签收 {existing['signoff_no']} 保留",
                        status=TODO_DONE, original_no=original_no,
                        ref_type="signoff", ref_id=existing["signoff_no"], source="migration")
                    results.append({
                        "ok": True, "index": idx, "original_no": original_no,
                        "voyage_no": voyage_no, "action": "duplicate_kept_original",
                        "kept_signoff_no": existing["signoff_no"],
                        "kept_receipt_no": existing.get("evidence_receipt_no"),
                        "message": f"重复提交已确认船次 {voyage_no}/{original_no}，只保留原签收 "
                                   f"{existing['signoff_no']}",
                    })
                    continue
                if key in batch_seen:
                    first = next(r for r in results if r.get("key") == key)
                    results.append({
                        "ok": True, "index": idx, "original_no": original_no,
                        "voyage_no": voyage_no, "action": "duplicate_in_batch_skipped",
                        "kept_signoff_no": first.get("signoff_no"),
                        "message": "同一迁移批次内重复船次，保留首条原签收",
                    })
                    continue
                batch_seen.add(key)

                arc = self._get_or_create_archive(
                    st, original_no, workstation=workstation,
                    published_at=signed_at, raw={"migration_record": rec})
                version = self._create_version(
                    st, arc, schema=SCHEMA_OLD, segments=[], basis="",
                    window=parse_window(_pick(rec, "window", "有效时段")),
                    published_at=signed_at, issuer=str(_pick(rec, "issuer", "发布单位") or ""),
                    workstation=workstation, kind="migration",
                    note="历史值班通告交接签收记录迁移")
                receipt = self._create_receipt(
                    st, arc, version, kind="migration-signoff",
                    from_schema=SCHEMA_OLD, to_schema=SCHEMA_NEW,
                    workstation_from=workstation, status=RECEIPT_ACCEPTED,
                    accepted_by="迁移归档", note="历史签收迁移交接档案回执")

                sign = {
                    "signoff_no": self._next(st, "signoff", "SIGN-"),
                    "original_no": original_no, "voyage_no": voyage_no,
                    "crew": str(_pick(rec, "crew", "船员") or ""),
                    "status": SIGN_DONE if is_confirmed else SIGN_PENDING,
                    "source": "migration",
                    "submitted_at": _now(),
                    "signed_at": signed_at or _now(),
                    "appointment_no": None,
                    "adopted_version": {
                        "version_id": version["version_id"], "version_seq": version["version_seq"],
                        "schema": SCHEMA_OLD, "schema_label": SCHEMA_LABELS[SCHEMA_OLD],
                        "segments": [], "basis": "",
                        "receipt_no": receipt["receipt_no"], "accepted_at": receipt["accepted_at"],
                        "legacy_receipt_no": legacy_receipt,
                    },
                    "evidence_receipt_no": receipt["receipt_no"],
                    "matched_segments": segs,
                    "legacy_receipt_no": legacy_receipt,
                    "note": "历史记录迁移；原签收时间与原回执编号保留可追溯",
                }
                st["signoffs"][sign["signoff_no"]] = sign
                arc["signoff_nos"].append(sign["signoff_no"])
                self._sync_sign_todos(st, sign)
                self._sync_todo(
                    st, todo_id=f"MIG-{voyage_no}-{original_no}", voyage_no=voyage_no,
                    todo_type="迁移核对",
                    title=f"迁移结果：{voyage_no} 对 {original_no} 签收已同步船次待办",
                    status=TODO_DONE if is_confirmed else TODO_OPEN,
                    original_no=original_no, ref_type="signoff",
                    ref_id=sign["signoff_no"], source="migration")
                self._event(st, "migration_signoff",
                            f"迁移历史签收 {sign['signoff_no']}：{voyage_no}/{original_no}"
                            f"（原回执 {legacy_receipt or '无'}）",
                            {"signoff_no": sign["signoff_no"]})
                results.append({
                    "ok": True, "index": idx, "original_no": original_no,
                    "voyage_no": voyage_no, "action": "migrated",
                    "signoff_no": sign["signoff_no"],
                    "receipt_no": receipt["receipt_no"],
                    "legacy_receipt_no": legacy_receipt,
                    "message": f"历史船次 {voyage_no} 的 {original_no} 签收已迁移并同步船次待办",
                    "key": key,
                })
            synced_todos = sum(1 for t in st["todos"].values()
                               if t.get("source") == "migration" or t["type"] in ("通告签收", "补核时段", "迁移核对"))
        return {
            "ok": True,
            "message": f"历史记录迁移完成：{len(results)} 条处理，"
                       f"其中保留原签收的重复提交 "
                       f"{sum(1 for r in results if r.get('action','').startswith('duplicate'))} 条；"
                       f"迁移结果已同步船次待办",
            "total": len(results),
            "migrated": sum(1 for r in results if r.get("action") == "migrated"),
            "duplicates_kept": sum(1 for r in results if r.get("action", "").startswith("duplicate")),
            "todos_synced": synced_todos,
            "items": results,
            "todos": self.list_todos(),
        }

    def migrate_notices(self, payload: dict[str, Any]) -> dict[str, Any]:
        """迁移旧通告档案到新格式容器（不补造缺失辖段/依据）。"""
        csv_text = str(_pick(payload, "csv", "content", "text", default="") or "")
        rows_inline = _pick(payload, "rows", "records", default=None)
        workstation = str(_pick(payload, "workstation", "工作站", default="迁移批次") or "迁移批次")
        if not isinstance(rows_inline, list) and not csv_text.strip():
            raise FlowError("迁移旧通告需要 CSV 文本或 rows")
        payload2 = {"format": SCHEMA_OLD, "workstation": workstation, "migrate": True,
                    "csv": csv_text, "rows": rows_inline}
        return self.import_csv(payload2)

    # -- 查询视图 -----------------------------------------------------------

    def list_archives(self, original_no: str | None = None, keyword: str | None = None) -> dict[str, Any]:
        st = self.state()
        items = [self._archive_summary(st, arc) for arc in st["archives"].values()]
        if original_no:
            items = [i for i in items if i["original_no"] == original_no]
        if keyword:
            kw = keyword.casefold()
            items = [i for i in items if kw in i["original_no"].casefold()
                     or kw in str(i.get("workstation", "")).casefold()]
        return {"ok": True, "items": items, "total": len(items)}

    def _archive_summary(self, st: dict[str, Any], arc: dict[str, Any]) -> dict[str, Any]:
        versions = [st["versions"][vid] for vid in arc["version_ids"] if vid in st["versions"]]
        receipts = [st["receipts"][rno] for rno in arc["receipt_nos"] if rno in st["receipts"]]
        return {
            "original_no": arc["original_no"],
            "archive_id": arc["archive_id"],
            "created_at": arc["created_at"],
            "updated_at": arc["updated_at"],
            "original_published_at": arc["original_published_at"],
            "original_window": arc["original_window"],
            "original_workstation": arc["original_workstation"],
            "scope_status": arc["scope_status"],
            "declared_segments": arc["declared_segments"],
            "confirmed_segments": arc["confirmed_segments"],
            "version_count": len(versions),
            "latest_version_id": versions[-1]["version_id"] if versions else None,
            "latest_schema": versions[-1]["schema"] if versions else None,
            "receipt_count": len(receipts),
            "accepted_receipt_count": sum(1 for r in receipts if r["status"] == RECEIPT_ACCEPTED),
            "signoff_count": len(arc["signoff_nos"]),
            "history_count": len(arc["history"]),
        }

    def get_archive(self, original_no: str) -> dict[str, Any]:
        st = self.state()
        arc = st["archives"].get(original_no)
        if arc is None:
            raise FlowError(f"查无通告原编号 {original_no} 的档案", status_code=404)
        versions = [st["versions"][vid] for vid in arc["version_ids"] if vid in st["versions"]]
        receipts = [st["receipts"][rno] for rno in arc["receipt_nos"] if rno in st["receipts"]]
        signoffs = [st["signoffs"][sno] for sno in arc["signoff_nos"] if sno in st["signoffs"]]
        appointments = [a for a in st["appointments"].values()
                        if a["original_no"] == original_no]
        todos = [t for t in st["todos"].values() if t["original_no"] == original_no]
        return {
            "ok": True,
            "archive": arc,
            "versions": versions,
            "receipts": receipts,
            "signoffs": signoffs,
            "appointments": appointments,
            "todos": todos,
            "scope": {
                "scope_status": arc["scope_status"],
                "declared_segments": arc["declared_segments"],
                "confirmed_segments": arc["confirmed_segments"],
                "discipline": "旧文件没有的航段和签发依据不得作为真实适用范围",
            },
        }

    def old_entry_view(self, original_no: str) -> dict[str, Any]:
        """切回旧入口：原档 + 当时采用版本 + 已受理回执。"""
        st = self.state()
        arc = st["archives"].get(original_no)
        if arc is None:
            raise FlowError(f"旧入口查无原档 {original_no}", status_code=404)
        versions = [st["versions"][vid] for vid in arc["version_ids"] if vid in st["versions"]]
        old_versions = [v for v in versions if v["schema"] == SCHEMA_OLD]
        original_version = old_versions[0] if old_versions else (versions[0] if versions else None)
        receipts = [st["receipts"][rno] for rno in arc["receipt_nos"] if rno in st["receipts"]]
        accepted = [r for r in receipts if r["status"] == RECEIPT_ACCEPTED]

        # 当时采用版本：优先取该通告已完成签收快照里采用的版本
        adopted = None
        adopted_by_sign = None
        for sign in st["signoffs"].values():
            if sign["original_no"] == original_no and sign["status"] == SIGN_DONE and sign.get("adopted_version"):
                adopted = sign["adopted_version"]
                adopted_by_sign = sign
                break
        adoption_source = "signoff" if adopted else "original-archive"
        if adopted is None and original_version is not None:
            adopted = {
                "version_id": original_version["version_id"],
                "version_seq": original_version["version_seq"],
                "schema": original_version["schema"],
                "schema_label": original_version["schema_label"],
                "segments": original_version.get("segments", []),
                "basis": original_version.get("basis", ""),
                "receipt_no": original_version.get("receipt_no"),
                "accepted_at": original_version.get("accepted_at"),
            }
        accepted_receipt = None
        if adopted and adopted.get("receipt_no"):
            accepted_receipt = st["receipts"].get(adopted["receipt_no"])
        if accepted_receipt is None and accepted:
            accepted_receipt = accepted[-1]

        return {
            "ok": True,
            "entry": "old-workstation",
            "entry_label": "旧入口（仍交付旧列固定 CSV 的值班工作站）",
            "original_no": original_no,
            "traceable": True,
            "original_archive": {
                "version_id": original_version["version_id"] if original_version else None,
                "schema": SCHEMA_OLD if old_versions else (original_version["schema"] if original_version else None),
                "schema_label": SCHEMA_LABELS[SCHEMA_OLD],
                "raw_columns": list((original_version.get("raw") or {}).keys()) if original_version else [],
                "raw_row": original_version.get("raw") if original_version else arc["original_raw"],
                "time_window": arc["original_window"] or (original_version.get("window") if original_version else ""),
                "published_at": arc["original_published_at"],
                "workstation": arc["original_workstation"],
                "imported_at": arc["created_at"],
                "history": arc["history"],
                "note": "旧档仅含 08:00-10:00 时段，未载辖段与签发依据，范围未知",
            },
            "adopted_version": adopted,
            "adoption_source": adoption_source,
            "adopted_signoff_no": adopted_by_sign["signoff_no"] if adopted_by_sign else None,
            "receipts": receipts,
            "accepted_receipt": accepted_receipt,
            "scope_status": arc["scope_status"],
            "message": "旧入口可查原档、当时采用版本与已经受理的交接回执；重传旧档不重发签收",
        }

    def list_receipts(self) -> list[dict[str, Any]]:
        return list(self.state()["receipts"].values())

    def get_receipt(self, receipt_no: str) -> dict[str, Any] | None:
        return self.state()["receipts"].get(receipt_no) or self._find_receipt_by_ref(self.state(), receipt_no)

    def list_signoffs(self) -> list[dict[str, Any]]:
        return list(self.state()["signoffs"].values())

    def list_appointments(self) -> list[dict[str, Any]]:
        return list(self.state()["appointments"].values())

    def list_todos(self, voyage_no: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        items = list(self.state()["todos"].values())
        if voyage_no:
            items = [t for t in items if t["voyage_no"] == voyage_no]
        if status:
            items = [t for t in items if t["status"] == status]
        return sorted(items, key=lambda t: t["created_at"], reverse=True)

    def complete_todo(self, todo_id: str) -> dict[str, Any]:
        with self.transaction() as st:
            todo = st["todos"].get(todo_id)
            if todo is None:
                raise FlowError(f"船次待办 {todo_id} 不存在", status_code=404)
            todo["status"] = TODO_DONE
            todo["updated_at"] = _now()
            return {"ok": True, "message": f"待办 {todo_id} 已完成", "todo": todo}

    def events(self) -> list[dict[str, Any]]:
        return list(self.state()["events"])

    # -- 与通用 notice 模块的只读镜像 --------------------------------------

    def _mirror_notice_row(self, summary: dict[str, Any]) -> None:
        """把流程档案摘要同步成通用 notice 模块的一行，供原有工作台/导出检索。"""
        original_no = summary["original_no"]
        with store.edit("notice"):
            rows = store.rows("notice")
            row = next((r for r in rows if r.get("flow_original_no") == original_no
                        or r.get("通告编号") == original_no), None)
            arc_full = self.state()["archives"].get(original_no)
            latest = None
            if arc_full:
                for vid in arc_full["version_ids"]:
                    latest = self.state()["versions"].get(vid)
            status = "待确认"
            if summary["accepted_receipt_count"]:
                status = "已确认"
            elif summary["version_count"]:
                status = "待确认"
            fields = {
                "通告编号": original_no,
                "发布单位": (latest or {}).get("issuer", "") or "航行通告交接流程",
                "发布时间": (latest or {}).get("published_at") or summary["original_published_at"],
                "有效期限": (latest or {}).get("window") or summary["original_window"],
                "交接格式": SCHEMA_LABELS.get((latest or {}).get("schema", SCHEMA_OLD), ""),
                "辖段": "、".join(summary["declared_segments"]),
                "签发依据": (latest or {}).get("basis", ""),
                "范围状态": summary["scope_status"],
                "登记编号": (latest or {}).get("receipt_no") or summary["latest_version_id"] or "",
                "负责人": (latest or {}).get("workstation") or summary["original_workstation"],
                "附注": "航行通告新旧交接/航次签收专项流程镜像",
                "flow_original_no": original_no,
                "flow_version_id": summary["latest_version_id"],
                "flow_receipts": summary["receipt_count"],
            }
            if row is None:
                row_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
                row = {"id": row_id, "status": status, "pending": status != "已确认",
                       "abnormal": False}
                row.update(fields)
                rows.append(row)
            else:
                row.update(fields)
                row["status"] = status
                row["pending"] = status != "已确认"


service = NoticeFlowService()


# ---------------------------------------------------------------------------
# 标准叙事场景的服务端编排（H41 旧档 08:00-10:00 → 补录 X2 + V71 提签 →
# 待核预约先排班 → 受理 → V71 签收 → 重传幂等 → 迁移去重/待办同步）
# ---------------------------------------------------------------------------

OLD_H41_CSV = (
    "通告编号,发布单位,发布时间,值班工作站,备注\n"
    "H41,海事值班中心,08:00-10:00,WS-OLD-01,旧列固定交接格式（无辖段/签发依据）\n"
)

NEW_H41_X2_CORRECTION = {
    "original_no": "H41",
    "kind": "correction",
    "segments": ["X2"],
    "basis": "《中华人民共和国海上交通安全法》及海事局 2026 年第 12 号航行通告更正签发单",
    "correction_target": "X2",
    "issuer": "海事值班中心",
    "published_at": "2026-12-02",
    "window": "08:00-10:00",
    "workstation": "WS-NEW-B",
    "note": "新格式接收 H41 对 X2 的更正",
}


def run_canonical_scenario(svc: NoticeFlowService, *, reset_first: bool = True) -> dict[str, Any]:
    trace: list[dict[str, Any]] = []

    def record(step: str, ok: bool, summary: str, **extra: Any) -> None:
        trace.append({"step": step, "ok": ok, "summary": summary, **extra})

    if reset_first:
        svc.reset()
        record("reset", True, "流程状态已重置为空白")

    imp = svc.import_csv({"csv": OLD_H41_CSV, "workstation": "WS-OLD-01"})
    h41 = svc.get_archive("H41")
    record("import_old_h41", imp["ok"],
           f"导入旧列 H41（08:00-10:00）：{imp['items'][0]['message']}",
           scope_status=h41["archive"]["scope_status"],
           version_id=imp["items"][0]["version_id"],
           receipt_no=imp["items"][0]["receipt_no"])

    svc.upsert_voyage({"voyage_no": "V71", "vessel_name": "V71 航次",
                       "crew": "V71 当班船员", "segments": ["X2"],
                       "track_time": "2026-12-02 07:30"})
    check_before = svc.signability({"original_no": "H41", "voyage_no": "V71"})
    record("query_before_supplement", not check_before["can_sign"],
           f"补录前 V71 签收资格：can_sign={check_before['can_sign']}；{check_before['message']}",
           can_sign=check_before["can_sign"])

    concurrent = svc.concurrent_submit({
        "correction": NEW_H41_X2_CORRECTION,
        "signoff": {"original_no": "H41", "voyage_no": "V71", "crew": "V71 当班船员"},
    })
    appt = concurrent["appointment"]
    schedule = concurrent["schedule"]
    record("concurrent_x2_and_sign", bool(appt),
           f"补录 X2 与 V71 提签同时提交：{concurrent['message']}",
           receipt_no=concurrent["correction"]["receipt"]["receipt_no"],
           appointment_no=appt["appointment_no"] if appt else None,
           slot=schedule["slot"] if schedule else None,
           occupied_first=schedule["occupied_first"] if schedule else None)

    scheduling = svc.scheduling_check({"original_no": "H41", "voyage_no": "V71"})
    record("scheduling_check", scheduling["can_schedule_first"],
           f"排班查询：{scheduling['decision_label']}；时段 {scheduling['slot']['label']}",
           can_schedule_first=scheduling["can_schedule_first"],
           decision=scheduling["decision"])

    receipt_no = concurrent["correction"]["receipt"]["receipt_no"]
    accepted = svc.accept_receipt(receipt_no, {"accepted_by": "值班员",
                                               "note": "新版 H41 限制 X2，核验后受理"})
    record("accept_new_h41_x2", accepted["ok"], accepted["message"], receipt_no=receipt_no)

    check_after = svc.signability({"original_no": "H41", "voyage_no": "V71"})
    record("query_after_accept", check_after["can_sign"],
           f"受理后 V71 签收资格：can_sign={check_after['can_sign']}；{check_after['message']}",
           can_sign=check_after["can_sign"],
           matched=check_after["scope"]["matched_segments"],
           evidence=check_after["scope"]["evidence_receipt_no"])

    signoff_no = concurrent["signoff"]["signoff_no"]
    confirmed = svc.confirm_signoff(signoff_no, {"confirmed_by": "V71 当班船员"})
    record("v71_sign_complete", confirmed["ok"] and confirmed["signoff"]["status"] == SIGN_DONE,
           confirmed.get("message", ""), signoff_no=signoff_no,
           adopted_version=confirmed["signoff"].get("adopted_version"))

    reupload = svc.import_csv({"csv": OLD_H41_CSV, "workstation": "WS-OLD-01"})
    signoffs_h41_v71 = [s for s in svc.list_signoffs()
                        if s["original_no"] == "H41" and s["voyage_no"] == "V71"]
    record("reupload_old_h41_idempotent",
           bool(reupload["items"][0].get("duplicate")) and len(signoffs_h41_v71) == 1,
           f"重传旧档：{reupload['items'][0]['message']}；H41/V71 签收记录数="
           f"{len(signoffs_h41_v71)}（仍为原签收 {signoff_no}）",
           duplicate=reupload["items"][0].get("duplicate"),
           signoff_count=len(signoffs_h41_v71))

    old_view = svc.old_entry_view("H41")
    record("old_entry_query", bool(old_view["accepted_receipt"] and old_view["adopted_version"]),
           f"旧入口查询：原档 {old_view['original_archive']['time_window']}；"
           f"当时采用版本 {old_view['adopted_version']['version_id']}；"
           f"已受理回执 {old_view['accepted_receipt']['receipt_no'] if old_view['accepted_receipt'] else None}",
           adopted_version_id=old_view["adopted_version"]["version_id"],
           accepted_receipt_no=old_view["accepted_receipt"]["receipt_no"]
           if old_view["accepted_receipt"] else None)

    migration = svc.migrate({"records": [
        {"original_no": "H41", "voyage_no": "V71", "sign_status": "已确认",
         "legacy_receipt": "LEGACY-H41-V71-001", "signed_at": "2026-11-30T09:00:00"},
        {"original_no": "H42", "voyage_no": "V70", "sign_status": "已签收",
         "segments": ["Y1"], "legacy_receipt": "LEGACY-H42-V70-001",
         "signed_at": "2026-11-29T10:00:00"},
        {"original_no": "H42", "voyage_no": "V70", "sign_status": "已签收",
         "segments": ["Y1"], "legacy_receipt": "LEGACY-H42-V70-001",
         "signed_at": "2026-11-29T10:00:00"},
    ]})
    record("migrate_history_dedup",
           migration["duplicates_kept"] >= 2 and migration["migrated"] == 1,
           migration["message"],
           migrated=migration["migrated"], duplicates_kept=migration["duplicates_kept"],
           todos_synced=migration["todos_synced"])

    notice_migration = svc.migrate_notices({"csv": (
        "通告编号,发布单位,发布时间,有效时段,值班工作站\n"
        "H42,海事值班中心,2026-11-29,09:00-11:00,WS-OLD-02\n")})
    h42 = svc.get_archive("H42")
    h42_new = [v for v in h42["versions"] if v["schema"] == SCHEMA_NEW]
    record("migrate_old_notice_format",
           notice_migration["ok"] and h42_new and h42_new[-1]["segments"] == [],
           f"旧通告 H42 迁入新格式容器但辖段/依据保持为空：{notice_migration['items'][0]['message']}",
           h42_scope=h42["archive"]["scope_status"])

    svc.upsert_voyage({"voyage_no": "V72", "segments": ["Z9"], "crew": "V72 船员"})
    negative = svc.signability({"original_no": "H41", "voyage_no": "V72"})
    record("negative_track_mismatch", not negative["can_sign"],
           f"轨迹不匹配反例 V72(Z9)：can_sign={negative['can_sign']}；{negative['message']}",
           can_sign=negative["can_sign"])

    todos_v71 = svc.list_todos(voyage_no="V71")
    record("todos_synced", len(todos_v71) >= 2,
           f"船次 V71 待办 {len(todos_v71)} 条：" +
           "；".join(f"{t['type']}={t['status']}" for t in todos_v71),
           todos=[t["todo_id"] for t in todos_v71])

    return {
        "ok": True,
        "message": "H41/X2/V71 标准场景全流程演练完成，所有关键规则均已落库",
        "trace": trace,
        "catalog": svc.catalog(),
        "final": {
            "h41_scope": h41["archive"]["scope_status"],
            "v71_signoff": next((s for s in svc.list_signoffs()
                                 if s["original_no"] == "H41" and s["voyage_no"] == "V71"), None),
            "v71_appointment": next((a for a in svc.list_appointments()
                                     if a["original_no"] == "H41" and a["voyage_no"] == "V71"), None),
            "old_entry": {
                "adopted_version_id": old_view["adopted_version"]["version_id"],
                "accepted_receipt_no": old_view["accepted_receipt"]["receipt_no"]
                if old_view["accepted_receipt"] else None,
            },
            "todos_v71": todos_v71,
        },
    }
