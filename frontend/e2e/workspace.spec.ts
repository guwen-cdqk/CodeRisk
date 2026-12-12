import { test, expect, type Page } from "@playwright/test";
import shared from "../../backend/tests/fixtures/review_example.json" with { type: "json" };

async function mockApi(page: Page) {
  await page.route("**/health", (route) =>
    route.fulfill({
      json: { mode: "mock", status: "ok", service: "CodeRisk" },
    }),
  );
  await page.route("**/api/v1/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/v1/tasks")
      return route.fulfill({
        json: { items: [shared.task], total: 1, offset: 0, limit: 20 },
      });
    if (path.endsWith("/report")) return route.fulfill({ json: shared.report });
    if (path === `/api/v1/tasks/${shared.task.id}`)
      return route.fulfill({ json: shared.task });
    return route.fulfill({
      status: 501,
      json: {
        error: {
          code: "NOT_IMPLEMENTED",
          message: "Review submission is not implemented",
        },
        request_id: "browser-test",
      },
    });
  });
}
test("list, evidence, history and responsive layout", async ({
  page,
}, info) => {
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await mockApi(page);
  await page.goto("/");
  await expect(
    page.getByRole("button", { name: "查看 demo/coderisk #1 报告" }),
  ).toBeVisible();
  await expect(page.getByRole("note")).toContainText("未执行真实审查");
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({ path: info.outputPath("tasks.png"), fullPage: true });
  await page
    .getByRole("button", { name: "查看 demo/coderisk #1 报告" })
    .click();
  await expect(
    page.getByText("return eval(text)", { exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "分析限制与处理说明" }),
  ).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: info.outputPath("report.png"),
    fullPage: true,
  });
  await page.getByRole("button", { name: "返回任务列表" }).click();
  await page.getByRole("button", { name: /02.*历史记录/ }).click();
  await expect(page.getByRole("table")).toContainText("demo/coderisk");
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: info.outputPath("history.png"),
    fullPage: true,
  });
  expect(errors).toEqual([]);
});
test("validates inputs and displays the real 501 contract without fake success", async ({
  page,
}, info) => {
  await mockApi(page);
  let submissions = 0;
  page.on("request", (req) => {
    if (req.method() === "POST") submissions++;
  });
  await page.goto("/");
  await page.getByRole("button", { name: "开始审查" }).click();
  await expect(page.getByLabel("GitHub 仓库")).toBeFocused();
  expect(submissions).toBe(0);
  await page.getByLabel("GitHub 仓库").fill("team/project");
  await page.getByLabel("Pull Request 编号").fill("12");
  await page.getByRole("button", { name: "开始审查" }).click();
  await expect(page.getByRole("alert")).toContainText("本次未创建任务");
  await expect(page.getByRole("alert")).toBeFocused();
  expect(submissions).toBe(1);
  await expect(
    page.getByRole("heading", { name: "把每一次修改，看清楚。" }),
  ).toBeVisible();
  await page.screenshot({
    path: info.outputPath("submission.png"),
    fullPage: true,
  });
});
test("keyboard can reach and open the report", async ({ page }) => {
  await mockApi(page);
  await page.goto("/");
  await expect(
    page.getByRole("button", { name: "查看 demo/coderisk #1 报告" }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "查看 demo/coderisk #1 报告" })
    .focus();
  await page.keyboard.press("Enter");
  await expect(
    page.getByRole("heading", { name: "PR 审查详情" }),
  ).toBeVisible();
  await expect(
    page.getByText("return eval(text)", { exact: true }),
  ).toBeVisible();
});

test("pagination is server-driven in both lists", async ({ page }, info) => {
  await mockApi(page);
  const offsets: number[] = [];
  await page.route("**/api/v1/tasks?**", (route) => {
    const offset = Number(
      new URL(route.request().url()).searchParams.get("offset"),
    );
    offsets.push(offset);
    const items = Array.from({ length: offset === 0 ? 20 : 1 }, (_, index) => ({
      ...shared.task,
      id: `page-${offset + index}`,
      pr_number: offset + index + 1,
    }));
    return route.fulfill({ json: { items, total: 21, limit: 20, offset } });
  });
  await page.goto("/");
  await expect(page.getByText("第 1–20 条 / 共 21 条")).toBeVisible();
  await expect(page.getByRole("button", { name: "上一页" })).toBeDisabled();
  await page.getByRole("button", { name: "下一页" }).click();
  await expect(page.getByText("第 21–21 条 / 共 21 条")).toBeVisible();
  await expect(page.getByRole("button", { name: "下一页" })).toBeDisabled();
  await page.getByRole("button", { name: /02.*历史记录/ }).click();
  await expect(page.getByRole("table")).toContainText("#21");
  await page.getByRole("button", { name: "上一页" }).click();
  await expect(page.getByText("第 1–20 条 / 共 21 条")).toBeVisible();
  expect(offsets.slice(-3)).toEqual([0, 20, 0]);
  expect(offsets.every((value) => value === 0 || value === 20)).toBe(true);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: info.outputPath("pagination.png"),
    fullPage: true,
  });
});

test("detail refreshes queued work and publication then stops, with separate retry scopes", async ({
  page,
}, info) => {
  await mockApi(page);
  await page.clock.install();
  let calls = 0;
  let status = "queued";
  let publication_status = "not_requested";
  await page.route(`**/api/v1/tasks/${shared.task.id}`, (route) => {
    calls++;
    return route.fulfill({
      json: { ...shared.task, status, publication_status, is_mock: false },
    });
  });
  await page.goto("/");
  await page
    .getByRole("button", { name: "查看 demo/coderisk #1 报告" })
    .click();
  await expect(page.getByText("任务正在排队")).toBeVisible();
  const initialCalls = calls;
  status = "running";
  await page.clock.runFor(3100);
  await expect(page.getByText("审查正在进行", { exact: true })).toBeVisible();
  status = "completed";
  publication_status = "pending";
  await page.clock.runFor(3100);
  await expect(page.getByText("等待发布", { exact: true })).toBeVisible();
  await expect(
    page.getByText("return eval(text)", { exact: true }),
  ).toBeVisible();
  publication_status = "failed";
  await page.clock.runFor(3100);
  await expect(page.getByText("发布失败", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "重发评论" })).toBeEnabled();
  await expect(page.getByRole("button", { name: "重新审查" })).toHaveCount(0);
  await page.clock.runFor(12000);
  expect(calls).toBe(initialCalls + 3);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: info.outputPath("publication-retry.png"),
    fullPage: true,
  });
});

test("network errors pause polling and manual refresh resumes it", async ({
  page,
}) => {
  await mockApi(page);
  await page.clock.install();
  let calls = 0;
  let failed = false;
  let status = "running";
  await page.route(`**/api/v1/tasks/${shared.task.id}`, (route) => {
    calls++;
    if (failed) return route.abort("failed");
    return route.fulfill({ json: { ...shared.task, status } });
  });
  await page.goto("/");
  await page
    .getByRole("button", { name: "查看 demo/coderisk #1 报告" })
    .click();
  await expect(page.getByText("审查正在进行", { exact: true })).toBeVisible();
  const initialCalls = calls;
  failed = true;
  await page.clock.runFor(3100);
  await expect(page.getByRole("alert")).toContainText("连接失败");
  await page.clock.runFor(12000);
  expect(calls).toBe(initialCalls + 1);
  failed = false;
  status = "completed";
  await page.getByRole("button", { name: "重新加载" }).click();
  await expect(
    page.getByText("return eval(text)", { exact: true }),
  ).toBeVisible();
  expect(calls).toBe(initialCalls + 2);
});

test("retry confirmation is usable on both viewports and submits no browser credential", async ({
  page,
}, info) => {
  await mockApi(page);
  let submitted = false;
  await page.route(`**/api/v1/tasks/${shared.task.id}`, (route) =>
    route.fulfill({
      json: {
        ...shared.task,
        is_mock: false,
        status: submitted ? "queued" : "degraded",
        publication_status: "not_requested",
        attempt: submitted ? 2 : 1,
      },
    }),
  );
  await page.route(`**/api/v1/tasks/${shared.task.id}/retry`, async (route) => {
    expect(route.request().method()).toBe("POST");
    expect(route.request().postDataJSON()).toEqual({ scope: "review" });
    expect(route.request().headers()["authorization"]).toBeUndefined();
    submitted = true;
    await route.fulfill({
      status: 202,
      json: { ...shared.task, status: "queued", attempt: 2 },
    });
  });
  await page.goto("/");
  await page
    .getByRole("button", { name: "查看 demo/coderisk #1 报告" })
    .click();
  await page.getByRole("button", { name: "重新审查" }).click();
  await expect(
    page.getByRole("heading", { name: "确认重新审查？" }),
  ).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: info.outputPath("retry-confirmation.png"),
    fullPage: true,
  });
  await page.getByRole("button", { name: "确认重试" }).click();
  await expect(
    page.getByRole("heading", { name: "上次结果 · 第 1 次审查" }),
  ).toBeVisible();
});
