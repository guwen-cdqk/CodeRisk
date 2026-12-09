import type { TaskList } from "../api";

export interface PagingProps {
  offset: number;
  changeOffset: (offset: number) => void;
  loading: boolean;
  polling: boolean;
}
export function Pagination({ tasks, offset, changeOffset, loading, polling }: PagingProps & { tasks: TaskList | null }) {
  const current = tasks?.offset === offset ? tasks : null;
  return <div className="pagination" aria-label="任务分页" aria-busy={loading}>
    <p aria-live="polite">{loading ? "正在更新…" : current ?
      `第 ${current.items.length ? current.offset + 1 : 0}–${current.items.length ? current.offset + current.items.length : 0} 条 / 共 ${current.total} 条` : "分页数据待加载"}
      <span className="refresh-hint">{polling ? "当前页每 3 秒自动刷新" : "自动刷新已停止，可手动刷新"}</span>
    </p>
    <div className="pagination-actions">
      <button className="button secondary" disabled={loading || offset === 0} onClick={() => changeOffset(Math.max(0, offset - 20))}>上一页</button>
      <button className="button secondary" disabled={loading || !current || offset + current.limit >= current.total} onClick={() => changeOffset(offset + (current?.limit ?? 20))}>下一页</button>
    </div>
  </div>;
}
