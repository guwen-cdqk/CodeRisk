# 前端工作台

第一部分提供任务列表、报告详情、历史入口和仓库/PR 提交表单。页面仅展示接口返回的数据；A-03 默认保留只读 Mock，未装配协调器时合法提交返回 503。关闭 Mock 并配置提交依赖后，202 表示任务已持久化受理，不代表审查已完成。

## 启动与检查

使用项目要求的 Node 22.12+，在 frontend 目录执行：

```sh
npm ci
npm run dev
npm test
npm run build
```

本地后端默认位于 `http://127.0.0.1:8000`，Vite 代理 `/api` 与 `/health`。后端启动方法见根目录 README。可通过 `CODERISK_API_TARGET` 环境变量调整代理目标。

## 浏览器验收

```sh
# Windows 使用本机 Microsoft Edge；Linux 先安装测试浏览器
npx playwright install --with-deps chromium
npm run test:browser
```

Windows 已安装 Edge 时可直接运行 `npm run test:browser`。测试自动启动 4173 端口的 Vite，分别检查桌面和手机尺寸，使用团队共享 fixture 和拦截后的 HTTP 响应，无需密钥。截图保存在 test-results；失败时保留截图和 trace。

`npm test` 覆盖加载/空/错误、列表到详情与历史、任务失败与降级、报告未就绪、分析限制、证据转义、表单校验、提交防重，以及通用 501 错误和 fake 202。浏览器验收中的 501 由拦截响应模拟，不代表 A-03 默认提交状态；Fake 202 只出现在测试里，浏览器 UI 没有成功假开关。

## D 收尾：分页、刷新与重试边界

任务/历史使用服务端 `limit=20&offset=...` 分页，显示当前范围与总数；不将当前页当全库统计。
当前页含 queued/running 或 pending 发布任务时，每次响应完成 3 秒后刷新；详情同样跟踪审查与发布。
终态停止，网络/HTTP 错误停止；可手动重新加载。切页/卸载取消请求与计时器，丢弃迟到响应。
后台刷新不清空已有内容，避免闪烁。详情 409 表示报告未就绪，不展示空成功报告。

服务端截至 main `fd6f6f2` 尚无重试路由。失败/降级任务显示不可用的“重新审查”，发布失败显示不可用的“重发评论”，
并说明刷新不是重试。未向生产发送拟议的 `/retry` 请求；真实重试、重跑时的上次报告标记，等待 A 冻结并实现契约后联调。

## 真实内部链路浏览器测试

将 `CODERISK_P0_E2E=1` 后执行 `npm run test:browser`，测试自动启动 `backend/tests/p0_demo.py`。
默认 Python 命令为 `python`；已有虚拟环境可设置 `CODERISK_PYTHON` 为其绝对路径。
CI 自动安装锁定的 Python 依赖与 Chromium，运行桌面、手机项目，并保留失败截图和 trace 7 天。

P0 演示使用真实 HTTP、GitHub gateway（仅外部传输替身）、Python analyzer、FakeReviewer、协调器与 SQLite。
它验证未授权仓库拒绝、持久化受理与静态报告，不等于真实 GitHub/LLM 线上验收。
默认不开此开关时两项 P0 用例显式跳过；其余页面测试使用拦截响应。
容器部署、停止与恢复见 [协作流程](../docs/development.md#7-docker-与部署基线)。
