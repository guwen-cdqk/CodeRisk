import logging
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from app.analyzers.analyzer import PythonCodeAnalyzer
from app.api.routes.reviews import router as reviews_router
from app.api.routes.webhooks import router as webhooks_router
from app.core.config import Settings, configure_logging
from app.core.errors import ModuleError
from app.db.sqlite import SQLiteReviewRepository
from app.integrations.github_comments import PublishingGitHubGateway as GitHubGateway
from app.reviewers.fake import FakeReviewer
from app.schemas.models import ErrorDetail, ErrorResponse, HealthResponse
from app.services.contracts import AIReviewer, CodeAnalyzer, PullRequestSource
from app.services.coordinator import ReviewCoordinator
from app.services.mock_store import MockReadStore
from app.services.webhook_deliveries import WebhookDeliveryStore, WebhookSubmitter

logger = logging.getLogger("coderisk")


def create_app(
    settings: Settings | None = None,
    *,
    webhook_submitter: WebhookSubmitter | None = None,
    gateway: PullRequestSource | None = None,
    analyzer: CodeAnalyzer | None = None,
    reviewer: AIReviewer | None = None,
    reviewer_factory: Callable[[httpx.AsyncClient], AIReviewer] | None = None,
) -> FastAPI:
    if reviewer is not None and reviewer_factory is not None:
        raise ValueError("Pass either reviewer or reviewer_factory")
    settings = settings or Settings()
    configure_logging(settings.log_level)
    repository = None if settings.mock_enabled else SQLiteReviewRepository(settings.review_db)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if repository is None:
            yield
            return
        async with AsyncExitStack() as resources:
            try:
                resources.enter_context(repository.execution_lock())
                await repository.recover_interrupted()
            except ModuleError as error:
                await resources.aclose()
                app.state.review_start_error = error

                async def unavailable(_snapshot):
                    failure = app.state.review_start_error
                    raise ModuleError(
                        failure.code,
                        failure.message,
                        status_code=failure.status_code,
                        retryable=failure.retryable,
                    )

                if webhook_submitter is None:
                    app.state.webhook_submitter = unavailable
                try:
                    yield
                finally:
                    app.state.review_start_error = None
                    app.state.webhook_submitter = webhook_submitter
                return
            snapshot_gateway = gateway
            token = (
                settings.github_token.get_secret_value().strip() if settings.github_token else ""
            )
            if snapshot_gateway is None and token:
                client = await resources.enter_async_context(
                    httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"})
                )
                snapshot_gateway = GitHubGateway(
                    client, allowed_repositories=settings.github_allowed_repositories
                )
            code_analyzer = analyzer if analyzer is not None else PythonCodeAnalyzer()
            review_engine = reviewer if reviewer is not None else FakeReviewer()
            if reviewer_factory is not None:
                model_client = await resources.enter_async_context(httpx.AsyncClient())
                review_engine = reviewer_factory(model_client)
            coordinator = ReviewCoordinator(
                snapshot_gateway,
                code_analyzer,
                review_engine,
                repository,
                reviewer_is_mock=isinstance(review_engine, FakeReviewer),
                snapshot_verifier=snapshot_gateway
                if isinstance(snapshot_gateway, GitHubGateway)
                else None,
                publisher=(
                    snapshot_gateway
                    if settings.github_publish_enabled
                    and isinstance(snapshot_gateway, GitHubGateway)
                    else None
                ),
            )
            app.state.coordinator = coordinator
            if webhook_submitter is None:
                app.state.webhook_submitter = coordinator.submit_webhook
            if snapshot_gateway is not None:
                app.state.mode = "real"
            try:
                yield
            finally:
                try:
                    await coordinator.close()
                finally:
                    await repository.recover_interrupted()
                app.state.coordinator = None
                app.state.webhook_submitter = webhook_submitter
                app.state.mode = "unconfigured"

    application = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        lifespan=lifespan,
        responses={code: {"model": ErrorResponse} for code in (404, 422, 500, 503)},
    )
    application.state.settings = settings
    application.state.coordinator = None
    application.state.review_start_error = None
    application.state.mode = "mock" if settings.mock_enabled else "unconfigured"
    application.state.review_store = repository if repository is not None else MockReadStore()
    application.state.webhook_submitter = webhook_submitter
    application.state.webhook_deliveries = WebhookDeliveryStore(settings.github_webhook_delivery_db)

    def error_response(request: Request, status: int, error: ErrorDetail) -> JSONResponse:
        request_id = getattr(request.state, "request_id", str(uuid4()))
        body = ErrorResponse(error=error, request_id=request_id)
        return JSONResponse(
            status_code=status,
            content=body.model_dump(mode="json"),
            headers={"X-Request-ID": request_id},
        )

    @application.middleware("http")
    async def request_context(request: Request, call_next):
        request.state.request_id = str(uuid4())
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        # Do not log URLs, query parameters, request bodies or exception text.
        logger.info(
            "request_id=%s method=%s status=%s",
            request.state.request_id,
            request.method,
            response.status_code,
        )
        return response

    @application.exception_handler(ModuleError)
    async def module_error(request: Request, exc: ModuleError):
        return error_response(
            request,
            exc.status_code,
            ErrorDetail(code=exc.code, message=exc.message, retryable=exc.retryable),
        )

    @application.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        return error_response(
            request, 422, ErrorDetail(code="VALIDATION_ERROR", message="Invalid request")
        )

    @application.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        return error_response(
            request, exc.status_code, ErrorDetail(code="HTTP_ERROR", message="Request rejected")
        )

    @application.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception):
        logger.error("request_id=%s error_type=%s", request.state.request_id, type(exc).__name__)
        return error_response(
            request, 500, ErrorDetail(code="INTERNAL_ERROR", message="Internal server error")
        )

    @application.get("/health", response_model=HealthResponse, tags=["health"])
    def health() -> HealthResponse:
        return HealthResponse(service=settings.app_name, mode=application.state.mode)

    application.include_router(reviews_router)
    application.include_router(webhooks_router)
    return application


app = create_app()
