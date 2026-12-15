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

已按 [A-04 接口](../docs/a04-retry-recovery.md)接入 `POST /tasks/{id}/retry`，分别提交 review/publication scope。
操作先确认，提交期间禁止重复操作，受理后重新读取状态并恢复自动刷新；失败显示错误及请求编号，不自动重放 POST。
审查重跑期间读取 `report?attempt=N` 并明确标记“上次结果”；评论重试不会重新分析代码，Mock 报告不提供评论重试。
本分支依赖 A-04 PR #17，整合顺序为 A-04 后 D。

重试凭证由服务端管理。仅本机开发时，为后端和 Vite 进程设置相同的 `CODERISK_RETRY_TOKEN`；Vite 只为重试路由注入认证头。
不使用 `VITE_` 前缀，不把凭证保存到浏览器或构建产物。Compose 默认保持 Mock 和禁用重试。
共享部署应通过完成团队认证的服务端代理注入认证头，具体访问控制由维护者配置。

## 真实内部链路浏览器测试

将 `CODERISK_P0_E2E=1` 后执行 `npm run test:browser`，测试自动启动 `backend/tests/p0_demo.py`。
默认 Python 命令为 `python`；已有虚拟环境可设置 `CODERISK_PYTHON` 为其绝对路径。
CI 自动安装锁定的 Python 依赖与 Chromium，运行桌面、手机项目，并保留失败截图和 trace 7 天。

P0 演示使用真实 HTTP、GitHub gateway（仅外部传输替身）、Python analyzer、FakeReviewer、协调器与 SQLite。
它验证未授权仓库拒绝、持久化受理与静态报告，不等于真实 GitHub/LLM 线上验收。
默认不开此开关时两项 P0 用例显式跳过；其余页面测试使用拦截响应。
容器部署、停止与恢复见 [协作流程](../docs/development.md#7-docker-与部署基线)。


设置 `CODERISK_RETRY_E2E=1` 可同时启用重试浏览器验收。测试自动启动独立的 8001 后端和 4174 代理，
使用每次新建的临时 SQLite、真实 A/B/C、离线 GitHub 传输和离线模型 Provider，验证 review 202、历史报告、
发布失败和 publication 202→published、模型调用次数不增加，以及无认证直连返回 401。
测试中的固定口令只对本机合成服务有效；不连接真实 GitHub 或模型。桌面执行一次真实状态变更，桌面/手机均覆盖响应式页面。
