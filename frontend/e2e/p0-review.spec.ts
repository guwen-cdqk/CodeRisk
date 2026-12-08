import { expect, test } from "@playwright/test";

test("通过本地后端提交任务、查看静态报告和处理拒绝", async ({ page }) => {
  test.skip(process.env.CODERISK_P0_E2E !== "1", "需要启动 P0 离线后端");

  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.goto("/");
  await expect(page.getByText("SQLite 任务服务")).toBeVisible();

  const repository = page.getByLabel("GitHub 仓库");
  const number = page.getByLabel("Pull Request 编号");
  const submit = page.getByRole("button", { name: "开始审查" });
  const submitResponse = () =>
    page.waitForResponse(
      (response) =>
        new URL(response.url()).pathname === "/api/v1/reviews" &&
        response.request().method() === "POST",
    );

  await repository.fill("unlisted/repo");
  await number.fill("1");
  const denied = submitResponse();
  await submit.click();
  const rejection = await denied;
  expect(rejection.status()).toBe(403);
  await expect(page.getByRole("alert")).toContainText("REPOSITORY_NOT_ALLOWED");
  await expect(page.getByRole("alert")).toContainText(
    rejection.headers()["x-request-id"],
  );

  await repository.fill("demo/repo");
  const accepted = submitResponse();
  await submit.click();
  const response = await accepted;
  expect(response.status()).toBe(202);
  const task = await response.json();
  expect(task).toMatchObject({ repository: "demo/repo", is_mock: true });
  await expect(page.getByRole("heading", { name: "PR 审查详情" })).toBeVisible();
  await expect(page.getByText(/提交已被服务受理/)).toBeVisible();

  const reportPath = `/api/v1/tasks/${task.id}/report`;
  await expect
    .poll(async () => (await page.request.get(reportPath)).status())
    .toBe(200);
  const report = await (await page.request.get(reportPath)).json();
  expect(report).toMatchObject({
    task_id: task.id,
    base_sha: task.base_sha,
    head_sha: task.head_sha,
    is_mock: true,
  });
  await page.getByRole("button", { name: "刷新详情" }).click();
  await expect(page.getByText("PY-DEFAULT-001")).toBeVisible();
  await expect(page.getByText("def collect(items=[]):")).toBeVisible();
  await expect(page.getByText("静态规则")).toBeVisible();
  await expect(page.getByText("MOCK 示例")).toHaveCount(2);
  await expect(page.getByText(/未执行 AI 审查/)).toBeVisible();
  expect(errors).toEqual([]);
});
