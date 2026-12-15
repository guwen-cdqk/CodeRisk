import { usePolling } from "../usePolling";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  ApiError,
  errorMessage,
  get,
  retryTask,
  type RetryScope,
  type ReviewTask,
  type ReviewReport,
} from "../api";
import { ErrorState, Loading } from "../components/Feedback";
import { Report } from "../components/Report";
import {
  formatTime,
  ModeBadge,
  PublicationStatus,
  TaskStatus,
} from "../components/Status";
interface DetailResult {
  task: ReviewTask;
  report: ReviewReport | null;
  reportError: unknown;
  previous: ReviewReport | null;
  previousError: unknown;
}
const pollDetail = ({ task, reportError }: DetailResult) =>
  (!reportError ||
    (reportError instanceof ApiError && reportError.status === 409)) &&
  (task.status === "queued" ||
    task.status === "running" ||
    task.publication_status === "pending");
export function DetailPage({
  id,
  back,
  accepted,
}: {
  id: string;
  back: () => void;
  accepted: boolean;
}) {
  const [pendingScope, setPendingScope] = useState<RetryScope | null>(null);
  const [confirmation, setConfirmation] = useState<RetryScope | null>(null);
  const [retryError, setRetryError] = useState<unknown>(null);
  const [acceptedAttempt, setAcceptedAttempt] = useState(0);
  const [notice, setNotice] = useState("");
  const mutation = useRef<AbortController | null>(null);
  useEffect(() => () => mutation.current?.abort(), [id]);
  const load = useCallback(
    async (signal: AbortSignal): Promise<DetailResult> => {
      const task = await get<ReviewTask>(`/tasks/${id}`, signal);
      let report: ReviewReport | null = null;
      let reportError: unknown = null;
      if (task.status !== "queued" && task.status !== "running") {
        try {
          report = await get<ReviewReport>(`/tasks/${id}/report`, signal);
        } catch (err) {
          reportError = err;
        }
      }
      let previous: ReviewReport | null = null;
      let previousError: unknown = null;
      if (
        (task.status === "queued" || task.status === "running") &&
        task.attempt > 1
      ) {
        try {
          previous = await get<ReviewReport>(
            `/tasks/${id}/report?attempt=${task.attempt - 1}`,
            signal,
          );
        } catch (err) {
          previousError = err;
        }
      }
      return { task, report, reportError, previous, previousError };
    },
    [id],
  );
  const { data, error, loading, polling, reload } = usePolling(
    load,
    pollDetail,
    pendingScope === null,
  );
  async function submitRetry() {
    if (!confirmation || mutation.current) return;
    const scope = confirmation;
    const controller = new AbortController();
    mutation.current = controller;
    setPendingScope(scope);
    setConfirmation(null);
    setRetryError(null);
    setNotice("");
    try {
      const submitted = await retryTask(id, scope, controller.signal);
      if (!controller.signal.aborted && scope === "review")
        setAcceptedAttempt(submitted.attempt);
      if (!controller.signal.aborted)
        setNotice(
          scope === "review"
            ? "重新审查已受理，请以下方最新状态为准。"
            : "评论重试已受理，请以下方发布状态为准。",
        );
    } catch (err) {
      if (!controller.signal.aborted) setRetryError(err);
    } finally {
      if (!controller.signal.aborted) {
        mutation.current = null;
        setPendingScope(null);
        reload();
      }
    }
  }
  const task = data?.task ?? null;
  const report = data?.report ?? null;
  const reportError = data?.reportError ?? null;
  return (
    <>
      <button className="back-link" onClick={back}>
        <span aria-hidden="true">←</span> 返回任务列表
      </button>
      <header className="page-heading detail-heading">
        <div>
          <div className="section-kicker">REVIEW REPORT</div>
          <h1>PR 审查详情</h1>
          <p>
            {task
              ? `${task.repository} / Pull Request #${task.pr_number}`
              : "核对审查结果与代码依据"}
          </p>
        </div>
        <button
          className="button secondary"
          onClick={reload}
          disabled={loading || pendingScope !== null}
        >
          刷新详情
        </button>
      </header>
      <p className="refresh-hint" aria-live="polite">
        {polling
          ? "每 3 秒自动刷新，任务及发布结束后停止。"
          : "自动刷新已停止，可手动刷新详情。"}
      </p>
      {notice && (
        <p className="notice accepted" role="status">
          {notice}
        </p>
      )}
      {retryError != null && (
        <div className="notice danger" role="alert">
          <h2>
            {retryError instanceof ApiError ? "重试未受理" : "重试结果尚未确认"}
          </h2>
          <p>{errorMessage(retryError)}</p>
          {retryError instanceof ApiError && (
            <p>
              错误代码：{retryError.code} · 请求编号：
              {retryError.requestId ?? "未提供"}
            </p>
          )}
          <p>请先刷新核对任务状态，再决定是否重新操作。</p>
        </div>
      )}
      {accepted && (
        <p className="notice accepted" role="status">
          提交已被服务受理。任务详情以服务端返回结果为准。
        </p>
      )}
      {error ? (
        <ErrorState error={error} retry={reload} />
      ) : (
        <>
          {task && (
            <section className="panel snapshot" aria-label="任务与版本信息">
              <div>
                <span className="meta-label">审查状态</span>
                <TaskStatus status={task.status} />
              </div>
              <div>
                <span className="meta-label">GitHub 评论</span>
                <PublicationStatus status={task.publication_status} />
              </div>
              <div>
                <span className="meta-label">数据来源</span>
                <ModeBadge mock={task.is_mock} />
              </div>
              <div>
                <span className="meta-label">Base 版本</span>
                <code className="sha" title={task.base_sha}>
                  {task.base_sha}
                </code>
              </div>
              <div>
                <span className="meta-label">Head 版本</span>
                <code className="sha" title={task.head_sha}>
                  {task.head_sha}
                </code>
              </div>
              <div>
                <span className="meta-label">创建时间（北京）</span>
                <span>{formatTime(task.created_at)}</span>
              </div>
            </section>
          )}
          {task && (
            <p className="refresh-hint">
              审查尝试：第 {task.attempt ?? 1} 次 · 评论尝试：
              {task.publication_attempt ?? 0} 次
            </p>
          )}
          {task?.publication_status === "failed" &&
            task.publication_error_code && (
              <p className="notice danger" role="alert">
                评论发布错误：{task.publication_error_code}
              </p>
            )}
          {loading && <Loading>正在加载审查详情…</Loading>}
          {task?.error && (
            <div className="notice danger" role="alert">
              <h2>
                {task.status === "degraded"
                  ? "审查不完整的原因"
                  : "任务失败原因"}
              </h2>
              <p>{task.error.message}</p>
              <code>{task.error.code}</code>
            </div>
          )}
          {!loading &&
            task &&
            (task.status === "queued" || task.status === "running") && (
              <div className="panel pending-report" role="status">
                <h2>
                  {task.status === "queued" ? "任务正在排队" : "审查正在进行"}
                </h2>
                <p>报告尚未生成，页面将自动刷新；连接失败后可手动刷新。</p>
              </div>
            )}
          {reportError instanceof ApiError && reportError.status === 409 ? (
            <div className="panel pending-report" role="status">
              <h2>报告尚未就绪</h2>
              <p>请稍后刷新详情，当前没有可展示的报告。</p>
            </div>
          ) : (
            reportError != null && (
              <ErrorState error={reportError} retry={reload} />
            )
          )}
          {task &&
            (task.status === "failed" ||
              task.status === "degraded" ||
              task.publication_status === "failed") && (
              <section
                className="notice warning"
                aria-labelledby="retry-title"
                aria-busy={pendingScope !== null}
              >
                <h2 id="retry-title">重试操作</h2>
                <p id="retry-help">
                  重新审查沿用原始代码快照；重发评论只处理已保存报告，不会再次分析代码。操作需要团队认证。
                </p>
                <div className="pagination-actions">
                  {(task.status === "failed" || task.status === "degraded") && (
                    <button
                      className="button secondary"
                      disabled={
                        loading ||
                        pendingScope !== null ||
                        task.publication_status === "pending"
                      }
                      onClick={() => setConfirmation("review")}
                    >
                      重新审查
                    </button>
                  )}
                  {task.publication_status === "failed" &&
                    !task.is_mock &&
                    (task.status === "completed" ||
                      task.status === "degraded") && (
                      <button
                        className="button secondary"
                        disabled={loading || pendingScope !== null}
                        onClick={() => setConfirmation("publication")}
                      >
                        重发评论
                      </button>
                    )}
                </div>
                {pendingScope && (
                  <p role="status">
                    {pendingScope === "review"
                      ? "正在申请重新审查…"
                      : "正在申请重发评论…"}
                  </p>
                )}
                {confirmation && (
                  <div
                    className="retry-confirmation"
                    role="group"
                    aria-labelledby="confirm-title"
                  >
                    <h3 id="confirm-title">
                      {confirmation === "review"
                        ? "确认重新审查？"
                        : "确认重发评论？"}
                    </h3>
                    <p>
                      {confirmation === "review"
                        ? "将创建下一次审查尝试，上次报告会保留；代码版本变化时服务会拒绝受理。"
                        : "将请求发布或核对原报告对应的 GitHub 评论，服务会检查版本及重复发布状态。"}
                    </p>
                    <div className="pagination-actions">
                      <button
                        className="button primary"
                        onClick={() => void submitRetry()}
                      >
                        确认重试
                      </button>
                      <button
                        className="button secondary"
                        onClick={() => setConfirmation(null)}
                      >
                        取消
                      </button>
                    </div>
                  </div>
                )}
              </section>
            )}
          {data?.previous && (
            <section className="previous-report" aria-label="上次审查结果">
              <div className="notice warning">
                <h2>上次结果 · 第 {task!.attempt - 1} 次审查</h2>
                <p>本次审查尚未结束，以下为上次结果，不能代表本次审查结论。</p>
              </div>
              <Report report={data.previous} />
            </section>
          )}
          {data?.previousError != null && (
            <div className="notice warning" role="status">
              上次结果暂时无法读取，本次任务仍会继续刷新。
            </div>
          )}
          {report &&
            (pendingScope === "review" ||
            acceptedAttempt > (task?.attempt ?? 1) ? (
              <section aria-label="上次审查结果">
                <div className="notice warning">
                  <h2>上次结果</h2>
                  <p>正在申请或读取新一次审查状态，以下为上次结果。</p>
                </div>
                <Report report={report} />
              </section>
            ) : (
              <Report report={report} />
            ))}
        </>
      )}
    </>
  );
}
