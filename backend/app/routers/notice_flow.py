"""航行通告交接签收专项流程路由。

路由同时挂在 ``/api/notice-flow/*`` 与少量 ``/api/notice/*`` 别名下，
业务判断全部在 ``app.services.notice_flow`` 中完成。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request, UploadFile, File, Form
from fastapi.responses import JSONResponse

from app.services.notice_flow import FlowError, service

router = APIRouter(tags=["航行通告交接签收流程"])


async def _json_body(request: Request) -> dict[str, Any]:
    if request.method == "GET":
        return dict(request.query_params)
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            body = await request.json()
        except Exception:
            return {}
        return body if isinstance(body, dict) else {"_body": body}
    if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        try:
            form = await request.form()
        except Exception:
            raw = (await request.body()).decode("utf-8-sig", errors="replace")
            return {"csv": raw} if raw.strip() else {}
        data: dict[str, Any] = {k: v for k, v in form.items() if not hasattr(v, "read")}
        for key in ("csv", "content", "text", "file"):
            upload = form.get(key)
            if hasattr(upload, "read"):
                data["csv"] = (await upload.read()).decode("utf-8-sig", errors="replace")
                if not data.get("filename") and getattr(upload, "filename", None):
                    data["filename"] = upload.filename
        return data
    # 其余情况（如 text/csv 原始报文）直接把请求体当作 CSV 文本
    raw = (await request.body()).decode("utf-8-sig", errors="replace")
    if raw.strip():
        return {"csv": raw}
    return {}


def _query(request: Request) -> dict[str, Any]:
    return {k: v for k, v in request.query_params.items()}


# -- 目录 / 重置 / 一键演练 -------------------------------------------------

@router.get("/api/notice-flow")
def flow_catalog() -> dict[str, Any]:
    return service.catalog()


@router.post("/api/notice-flow/reset")
def flow_reset() -> dict[str, Any]:
    return service.reset()


@router.post("/api/notice-flow/demo/scenario")
def demo_scenario() -> dict[str, Any]:
    from app.services.notice_flow import run_canonical_scenario
    return run_canonical_scenario(service)


# -- CSV 导入（旧列 / 新格式，批量工作站） ----------------------------------

@router.post("/api/notice/import-csv")
async def notice_import_csv_alias(request: Request) -> dict[str, Any]:
    payload = await _json_body(request)
    return service.import_csv(payload)


@router.post("/api/notice-flow/import-csv")
async def flow_import_csv(request: Request) -> dict[str, Any]:
    payload = await _json_body(request)
    return service.import_csv(payload)


@router.post("/api/notice-flow/import-file")
async def flow_import_file(
    file: UploadFile = File(...),
    format: str = Form(default="auto"),
    workstation: str = Form(default=""),
    auto_accept: bool = Form(default=False),
    migrate: bool = Form(default=False),
) -> dict[str, Any]:
    text = (await file.read()).decode("utf-8-sig", errors="replace")
    return service.import_csv({
        "csv": text, "format": format, "workstation": workstation,
        "auto_accept": auto_accept, "migrate": migrate,
        "filename": file.filename or "",
    })


# -- 档案查询 / 旧入口 -----------------------------------------------------

@router.get("/api/notice-flow/archives")
def list_archives(request: Request) -> dict[str, Any]:
    q = _query(request)
    return service.list_archives(
        original_no=q.get("original_no") or q.get("originalNo"),
        keyword=q.get("keyword"),
    )


@router.get("/api/notice-flow/archives/{original_no}")
def get_archive(original_no: str) -> dict[str, Any]:
    return service.get_archive(original_no)


@router.get("/api/notice/by-original/{original_no}")
def notice_by_original(original_no: str) -> dict[str, Any]:
    return service.get_archive(original_no)


@router.get("/api/notice-flow/old-entry/{original_no}")
def old_entry(original_no: str) -> dict[str, Any]:
    return service.old_entry_view(original_no)


# -- 新版本 / 更正补录 / 回执受理 ------------------------------------------

@router.post("/api/notice-flow/versions")
async def create_version(request: Request) -> dict[str, Any]:
    return service.create_version(await _json_body(request))


@router.post("/api/notice-flow/corrections")
async def create_correction(request: Request) -> dict[str, Any]:
    payload = await _json_body(request)
    payload.setdefault("kind", "correction")
    return service.create_version(payload)


@router.get("/api/notice-flow/receipts")
def list_receipts() -> dict[str, Any]:
    items = service.list_receipts()
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/api/notice-flow/receipts/{receipt_no}")
def get_receipt(receipt_no: str) -> dict[str, Any]:
    receipt = service.get_receipt(receipt_no)
    if receipt is None:
        raise FlowError(f"交接档案回执 {receipt_no} 不存在", status_code=404)
    return {"ok": True, "receipt": receipt}


@router.post("/api/notice-flow/receipts/{receipt_no}/accept")
async def accept_receipt(receipt_no: str, request: Request) -> dict[str, Any]:
    payload = await _json_body(request)
    return service.accept_receipt(receipt_no, payload, action="受理")


@router.post("/api/notice-flow/receipts/{receipt_no}/actions")
async def receipt_action(receipt_no: str, request: Request) -> dict[str, Any]:
    payload = await _json_body(request)
    action = str(payload.get("action") or payload.get("动作") or "受理")
    return service.accept_receipt(receipt_no, payload, action=action)


# -- 船次 / 轨迹 / 待办 -----------------------------------------------------

@router.post("/api/notice-flow/voyages")
async def upsert_voyage(request: Request) -> dict[str, Any]:
    return service.upsert_voyage(await _json_body(request))


@router.get("/api/notice-flow/voyages")
def list_voyages() -> dict[str, Any]:
    items = service.list_voyages()
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/api/notice-flow/voyages/{voyage_no}")
def get_voyage(voyage_no: str) -> dict[str, Any]:
    voyage = service.get_voyage(voyage_no)
    if voyage is None:
        raise FlowError(f"船次 {voyage_no} 未登记轨迹", status_code=404)
    signoffs = [s for s in service.list_signoffs() if s["voyage_no"] == voyage_no]
    todos = service.list_todos(voyage_no=voyage_no)
    return {"ok": True, "voyage": voyage, "signoffs": signoffs, "todos": todos}


@router.get("/api/notice-flow/todos")
def list_todos(request: Request) -> dict[str, Any]:
    q = _query(request)
    items = service.list_todos(voyage_no=q.get("voyage_no") or q.get("voyageNo"),
                                status=q.get("status"))
    return {"ok": True, "items": items, "total": len(items)}


@router.post("/api/notice-flow/todos/{todo_id}/complete")
def complete_todo(todo_id: str) -> dict[str, Any]:
    return service.complete_todo(todo_id)


# -- 签收资格 / 提签 / 确认 ------------------------------------------------

@router.get("/api/notice-flow/signability")
def signability(request: Request) -> dict[str, Any]:
    return service.signability(_query(request))


@router.post("/api/notice-flow/signoffs")
async def submit_signoff(request: Request) -> dict[str, Any]:
    return service.submit_signoff(await _json_body(request))


@router.get("/api/notice-flow/signoffs")
def list_signoffs() -> dict[str, Any]:
    items = service.list_signoffs()
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/api/notice-flow/signoffs/{signoff_no}")
def get_signoff(signoff_no: str) -> dict[str, Any]:
    for sign in service.list_signoffs():
        if sign["signoff_no"] == signoff_no:
            return {"ok": True, "signoff": sign}
    raise FlowError(f"签收记录 {signoff_no} 不存在", status_code=404)


@router.post("/api/notice-flow/signoffs/{signoff_no}/confirm")
async def confirm_signoff(signoff_no: str, request: Request) -> dict[str, Any]:
    payload = await _json_body(request)
    return service.confirm_signoff(signoff_no, payload)


@router.post("/api/notice-flow/signoffs/{signoff_no}/actions")
async def signoff_action(signoff_no: str, request: Request) -> dict[str, Any]:
    payload = await _json_body(request)
    action = str(payload.get("action") or payload.get("动作") or "确认签收")
    if action in ("取消", "cancel", "撤回"):
        raise FlowError("签收取消请使用通用撤回流程；专项签收记录一经确认不可删除", status_code=400)
    return service.confirm_signoff(signoff_no, payload)


# -- 待核预约 / 补核排班 ---------------------------------------------------

@router.get("/api/notice-flow/appointments")
def list_appointments() -> dict[str, Any]:
    items = service.list_appointments()
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/api/notice-flow/appointments/{appointment_no}")
def get_appointment(appointment_no: str) -> dict[str, Any]:
    for appt in service.list_appointments():
        if appt["appointment_no"] == appointment_no:
            return {"ok": True, "appointment": appt}
    raise FlowError(f"待核预约 {appointment_no} 不存在", status_code=404)


@router.post("/api/notice-flow/appointments")
async def arrange_appointment(request: Request) -> dict[str, Any]:
    return service.arrange_appointment(await _json_body(request))


@router.post("/api/notice-flow/appointments/{appointment_no}/schedule")
async def reschedule_appointment(appointment_no: str, request: Request) -> dict[str, Any]:
    payload = await _json_body(request)
    payload.setdefault("appointment_no", appointment_no)
    return service.arrange_appointment(payload)


@router.post("/api/notice-flow/appointments/{appointment_no}/complete")
async def complete_appointment(appointment_no: str, request: Request) -> dict[str, Any]:
    payload = await _json_body(request)
    return service.complete_appointment(appointment_no, payload)


@router.get("/api/notice-flow/scheduling-check")
def scheduling_check(request: Request) -> dict[str, Any]:
    return service.scheduling_check(_query(request))


# -- 并发组合提交 ----------------------------------------------------------

@router.post("/api/notice-flow/concurrent-submit")
async def concurrent_submit(request: Request) -> dict[str, Any]:
    return service.concurrent_submit(await _json_body(request))


# -- 历史迁移 --------------------------------------------------------------

@router.post("/api/notice-flow/migrate")
async def migrate(request: Request) -> dict[str, Any]:
    return service.migrate(await _json_body(request))


@router.post("/api/notice-flow/migrate-csv")
async def migrate_csv(request: Request) -> dict[str, Any]:
    payload = await _json_body(request)
    return service.migrate(payload)


@router.post("/api/notice-flow/migrate-notices")
async def migrate_notices(request: Request) -> dict[str, Any]:
    return service.migrate_notices(await _json_body(request))


@router.get("/api/notice-flow/events")
def flow_events() -> dict[str, Any]:
    items = service.events()
    return {"ok": True, "items": items, "total": len(items)}
