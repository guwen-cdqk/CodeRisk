from uuid import UUID

from fastapi import APIRouter, Query, Request

from app.core.errors import ModuleError
from app.schemas.models import (
    SQLITE_MAX_INTEGER,
    CreateReviewRequest,
    ErrorResponse,
    ReviewReport,
    ReviewTask,
    TaskList,
)

router = APIRouter(prefix="/api/v1", tags=["reviews"])


@router.get("/tasks", response_model=TaskList)
async def list_tasks(
    request: Request,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0, le=SQLITE_MAX_INTEGER),
) -> TaskList:
    return await request.app.state.review_store.list_tasks(limit, offset)


@router.get("/tasks/{task_id}", response_model=ReviewTask)
async def get_task(task_id: UUID, request: Request) -> ReviewTask:
    task = await request.app.state.review_store.get_task(task_id)
    if task is None:
        raise ModuleError("TASK_NOT_FOUND", "Task not found", status_code=404)
    return task


@router.get(
    "/tasks/{task_id}/report",
    response_model=ReviewReport,
    responses={409: {"model": ErrorResponse}},
)
async def get_report(task_id: UUID, request: Request) -> ReviewReport:
    await get_task(task_id, request)
    report = await request.app.state.review_store.get_report(task_id)
    if report is None:
        raise ModuleError("REPORT_NOT_READY", "Review report is not ready", status_code=409)
    return report


@router.post(
    "/reviews",
    response_model=ReviewTask,
    status_code=202,
    responses={code: {"model": ErrorResponse} for code in (403, 429, 502, 504)},
)
async def create_review(body: CreateReviewRequest, request: Request) -> ReviewTask:
    coordinator = request.app.state.coordinator
    if coordinator is None:
        raise ModuleError("NOT_CONFIGURED", "Review submission is not configured", status_code=503)
    return await coordinator.submit(body)
