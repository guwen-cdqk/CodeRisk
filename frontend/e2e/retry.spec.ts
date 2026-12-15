import { test, expect } from "@playwright/test";
test.skip(
  process.env.CODERISK_RETRY_E2E !== "1",
  "requires offline A-04 fixture",
);
// One browser mutates a fresh fixture; viewport behavior is checked in workspace.spec.ts.
test("real retry API, archived report, publication failure and scoped retry", async ({
  page,
}, info) => {
  test.skip(
    info.project.name !== "desktop",
    "real mutation fixture runs once; responsive retry is covered separately",
  );
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.goto("http://127.0.0.1:4174");
  await page.getByRole("button", { name: "查看 demo/repo #1 报告" }).click();
  await expect(page.getByRole("button", { name: "重新审查" })).toBeEnabled();
  const taskResponse = await page.request.get(
    "http://127.0.0.1:8001/api/v1/tasks",
  );
  const id = (await taskResponse.json()).items[0].id;
  const unauthorized = await page.request.post(
    `http://127.0.0.1:8001/api/v1/tasks/${id}/retry`,
    { data: { scope: "review" } },
  );
  expect(unauthorized.status()).toBe(401);
  await page.getByRole("button", { name: "重新审查" }).click();
  await page.getByRole("button", { name: "取消", exact: true }).click();
  let submissions = 0;
  page.on("request", (r) => {
    if (r.method() === "POST" && r.url().endsWith("/retry")) submissions++;
  });
  await page.getByRole("button", { name: "重新审查" }).click();
  const accepted = page.waitForResponse(
    (r) => r.request().method() === "POST" && r.url().endsWith("/retry"),
  );
  await page.getByRole("button", { name: "确认重试" }).dblclick();
  expect((await accepted).status()).toBe(202);
  await expect(
    page.getByRole("heading", { name: "上次结果 · 第 1 次审查" }),
  ).toBeVisible();
  await expect(page.getByText("发布失败", { exact: true })).toBeVisible({
    timeout: 15000,
  });
  await expect(page.getByText("PY-DEFAULT-001")).toBeVisible();
  const before = await (
    await page.request.get("http://127.0.0.1:8001/test-metrics")
  ).json();
  expect(before.model_calls).toBe(1);
  await page.screenshot({
    path: info.outputPath("retry-publication-failed.png"),
    fullPage: true,
  });
  await page.getByRole("button", { name: "重发评论" }).click();
  const published = page.waitForResponse(
    (r) => r.request().method() === "POST" && r.url().endsWith("/retry"),
  );
  await page.getByRole("button", { name: "确认重试" }).click();
  expect((await published).status()).toBe(202);
  await expect(page.getByText("已发布", { exact: true })).toBeVisible({
    timeout: 15000,
  });
  expect(submissions).toBe(2);
  const after = await (
    await page.request.get("http://127.0.0.1:8001/test-metrics")
  ).json();
  expect(after.model_calls).toBe(before.model_calls);
  expect(after.writes).toBe(1);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: info.outputPath("retry-published.png"),
    fullPage: true,
  });
  expect(errors).toEqual([]);
});
