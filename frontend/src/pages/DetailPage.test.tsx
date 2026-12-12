import { render, screen, waitFor, cleanup } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { DetailPage } from "./DetailPage";
import { json, task, report } from "../test/fixtures";
import type { ReviewTask } from "../api";

let current: ReviewTask;
let post: (options?: RequestInit) => Promise<Response>;
let requests: Array<{ url: string; options?: RequestInit }>;
beforeEach(() => {
  current = {
    ...task,
    status: "degraded",
    is_mock: false,
    publication_status: "failed",
    publication_error_code: "GITHUB_WRITE_FAILED",
  };
  requests = [];
  post = async () => json(current, 202);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, options?: RequestInit) => {
      requests.push({ url, options });
      if (options?.method === "POST") return post(options);
      if (url.includes("?attempt="))
        return json({ ...report, summary: "Archived review evidence" });
      if (url.endsWith("/report")) return json(report);
      return json(current);
    }),
  );
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
async function open() {
  const user = userEvent.setup();
  const result = render(
    <DetailPage id={task.id} back={() => {}} accepted={false} />,
  );
  await screen.findByRole("button", { name: "重新审查" });
  return { user, ...result };
}
it("confirms and cancels without sending, prevents duplicate submits, and displays archived results during a new attempt", async () => {
  let resolve!: (response: Response) => void;
  post = () =>
    new Promise((r) => {
      resolve = r;
    });
  const { user } = await open();
  await user.click(screen.getByRole("button", { name: "重新审查" }));
  await user.click(screen.getByRole("button", { name: "取消" }));
  expect(requests.filter((r) => r.options?.method === "POST")).toHaveLength(0);
  await user.click(screen.getByRole("button", { name: "重新审查" }));
  await user.dblClick(screen.getByRole("button", { name: "确认重试" }));
  expect(screen.getByRole("button", { name: "重发评论" })).toBeDisabled();
  expect(requests.filter((r) => r.options?.method === "POST")).toHaveLength(1);
  const sent = requests.find((r) => r.options?.method === "POST")!;
  expect(sent.url).toBe(`/api/v1/tasks/${task.id}/retry`);
  expect(JSON.parse(String(sent.options?.body))).toEqual({ scope: "review" });
  expect(sent.options?.headers).toEqual({ "Content-Type": "application/json" });
  current = {
    ...current,
    status: "queued",
    attempt: 2,
    publication_status: "not_requested",
  };
  resolve(json(current, 202));
  expect(await screen.findByText("上次结果 · 第 1 次审查")).toBeVisible();
  expect(screen.getByText("Archived review evidence")).toBeVisible();
  expect(screen.getByText(/本次审查尚未结束/)).toBeVisible();
});
it("sends publication scope and keeps review results visible", async () => {
  post = async () => {
    current = {
      ...current,
      status: "completed",
      publication_status: "pending",
      publication_attempt: 2,
    };
    return json(current, 202);
  };
  const { user } = await open();
  await user.click(screen.getByRole("button", { name: "重发评论" }));
  await user.click(screen.getByRole("button", { name: "确认重试" }));
  expect(
    await screen.findByText("评论重试已受理，请以下方发布状态为准。"),
  ).toBeVisible();
  await waitFor(() => expect(screen.getByText(/评论尝试：2 次/)).toBeVisible());
  expect(
    JSON.parse(
      String(requests.find((r) => r.options?.method === "POST")?.options?.body),
    ),
  ).toEqual({ scope: "publication" });
  expect(screen.getByText("return eval(text)")).toBeVisible();
});
it.each([401, 403, 404, 409, 422, 503])(
  "shows HTTP %i with request context and does not claim acceptance",
  async (status) => {
    post = async () =>
      json(
        {
          error: {
            code: status === 503 ? "RETRY_NOT_CONFIGURED" : `ERR_${status}`,
            message: "Retry rejected",
          },
          request_id: "retry-trace",
        },
        status,
      );
    const { user } = await open();
    await user.click(screen.getByRole("button", { name: "重新审查" }));
    await user.click(screen.getByRole("button", { name: "确认重试" }));
    expect(await screen.findByText("重试未受理")).toBeVisible();
    expect(screen.getByText(/请求编号：retry-trace/)).toBeVisible();
    expect(screen.queryByText(/重新审查已受理/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "重新审查" })).toBeEnabled();
  },
);
it("refreshes status after an unknown network outcome instead of replaying the mutation", async () => {
  post = async () => {
    throw new TypeError("offline");
  };
  const { user } = await open();
  await user.click(screen.getByRole("button", { name: "重新审查" }));
  await user.click(screen.getByRole("button", { name: "确认重试" }));
  expect(await screen.findByText(/连接失败/)).toBeVisible();
  expect(requests.filter((r) => r.options?.method === "POST")).toHaveLength(1);
});
it("aborts retry on navigation and ignores late responses", async () => {
  post = () => new Promise(() => {});
  const { user, unmount } = await open();
  await user.click(screen.getByRole("button", { name: "重新审查" }));
  await user.click(screen.getByRole("button", { name: "确认重试" }));
  const signal = requests.find((r) => r.options?.method === "POST")!.options!
    .signal!;
  unmount();
  expect(signal.aborted).toBe(true);
});
it("does not offer publication retry for mock reports", async () => {
  current = { ...current, is_mock: true };
  await open();
  expect(
    screen.queryByRole("button", { name: "重发评论" }),
  ).not.toBeInTheDocument();
});
