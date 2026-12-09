import { usePolling } from "../usePolling";
import { useCallback } from "react";
import { ApiError, get, type ReviewTask, type ReviewReport } from "../api";
import { ErrorState, Loading } from "../components/Feedback";
import { Report } from "../components/Report";
import {
  formatTime,
  ModeBadge,
  PublicationStatus,
  TaskStatus,
} from "../components/Status";
interface DetailResult { task: ReviewTask; report: ReviewReport | null; reportError: unknown }
const pollDetail = ({task, reportError}: DetailResult) => !reportError && (task.status === "queued" || task.status === "running" || task.publication_status === "pending");
export function DetailPage({
  id,
  back,
  accepted,
}: {
  id: string;
  back: () => void;
  accepted: boolean;
}) {
  const load = useCallback(async (signal: AbortSignal): Promise<DetailResult> => {
    const task = await get<ReviewTask>(`/tasks/${id}`, signal);
    let report: ReviewReport | null = null;
    let reportError: unknown = null;
    if (task.status !== "queued" && task.status !== "running") {
      try { report = await get<ReviewReport>(`/tasks/${id}/report`, signal); }
      catch (err) { reportError = err; }
    }
    return {task, report, reportError};
  }, [id]);
  const {data, error, loading, polling, reload} = usePolling(load, pollDetail);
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
          disabled={loading}
        >
          刷新详情
        </button>
      </header>
      <p className="refresh-hint" aria-live="polite">{polling ? "每 3 秒自动刷新，任务及发布结束后停止。" : "自动刷新已停止，可手动刷新详情。"}</p>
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
          {loading && <Loading>正在加载审查详情…</Loading>}
          {task?.error && (
            <div className="notice danger" role="alert">
              <h2>
                {task.status === "degraded" ? "审查不完整的原因" : "任务失败原因"}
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
              <ErrorState
                error={reportError}
                retry={reload}
              />
            )
          )}
          {task && (task.status === "failed" || task.status === "degraded" || task.publication_status === "failed") && (
            <section className="notice warning" aria-labelledby="retry-title">
              <h2 id="retry-title">重试操作</h2>
              <p id="retry-help">重试接口待接入：当前服务未提供审查或评论重试接口。刷新只重新读取状态，不会重新执行审查或发布。</p>
              <div className="pagination-actions">
                {(task.status === "failed" || task.status === "degraded") && <button className="button secondary" disabled aria-describedby="retry-help">重新审查（待接入）</button>}
                {task.publication_status === "failed" && <button className="button secondary" disabled aria-describedby="retry-help">重发评论（待接入）</button>}
              </div>
            </section>
          )}
          {report && <Report report={report} />}
        </>
      )}
    </>
  );
}
