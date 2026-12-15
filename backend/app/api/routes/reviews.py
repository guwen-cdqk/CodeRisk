from hmac import compare_digest
from uuid import UUID

from fastapi import APIRouter, Query, Request

from app.core.errors import ModuleError
from app.schemas.models import (
    SQLITE_MAX_INTEGER,
    CreateReviewRequest,
    ErrorResponse,
    RetryTaskRequest,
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
async def get_report(
    task_id: UUID,
    request: Request,
    attempt: int | None = Query(None, ge=1, le=SQLITE_MAX_INTEGER),
) -> ReviewReport:
    store = request.app.state.review_store
    if attempt is not None and not request.app.state.settings.mock_enabled:
        report = await store.get_attempt_report(task_id, attempt)
    else:
        task = await get_task(task_id, request)
        if attempt is not None and attempt != task.attempt:
            raise ModuleError("ATTEMPT_NOT_FOUND", "Review attempt not found", status_code=404)
        report = await store.get_report(task_id)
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
    return await _coordinator(request).submit(body)


def _coordinator(request: Request):
    if (failure := request.app.state.review_start_error) is not None:
        raise ModuleError(
            failure.code,
            failure.message,
            status_code=failure.status_code,
            retryable=failure.retryable,
        )
    coordinator = request.app.state.coordinator
    if coordinator is None:
        raise ModuleError("NOT_CONFIGURED", "Review submission is not configured", status_code=503)
    return coordinator


@router.post(
    "/tasks/{task_id}/retry",
    response_model=ReviewTask,
    status_code=202,
    responses={code: {"model": ErrorResponse} for code in (401, 403, 409, 429, 502, 504)},
)
async def retry_task(task_id: UUID, body: RetryTaskRequest, request: Request) -> ReviewTask:
    secret = request.app.state.settings.retry_token
    if secret is None or not secret.get_secret_value():
        raise ModuleError("RETRY_NOT_CONFIGURED", "Task retry is not configured", status_code=503)
    headers = request.headers.getlist("Authorization")
    scheme, _, provided = headers[0].partition(" ") if len(headers) == 1 else ("", "", "")
    if scheme.casefold() != "bearer" or not compare_digest(
        provided.encode(), secret.get_secret_value().encode()
    ):
        raise ModuleError(
            "RETRY_UNAUTHORIZED", "Task retry requires authentication", status_code=401
        )
    return await _coordinator(request).retry(task_id, body)
