import { defineConfig, devices } from "@playwright/test";
export default defineConfig({
  testDir: "./e2e",
  fullyParallel: true,
  workers: process.env.CI ? 2 : 4,
  retries: 0,
  use: {
    baseURL: "http://127.0.0.1:4173",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    channel: process.platform === "win32" ? "msedge" : undefined,
  },
  projects: [
    {
      name: "desktop",
      use: {
        ...devices["Desktop Chrome"],
        viewport: { width: 1440, height: 960 },
      },
    },
    {
      name: "mobile",
      use: {
        viewport: { width: 390, height: 844 },
        isMobile: true,
        hasTouch: true,
      },
    },
  ],
  webServer: [
    ...(process.env.CODERISK_RETRY_E2E === "1"
      ? [
          {
            command: `"${process.env.CODERISK_PYTHON || "python"}" tests/d_retry_demo.py --db ../retry-browser.sqlite3 --port 8001`,
            cwd: "../backend",
            url: "http://127.0.0.1:8001/health",
            reuseExistingServer: false,
            env: { PYTHONPATH: "." },
          },
          {
            command: "npm run dev -- --host 127.0.0.1 --port 4174 --strictPort",
            url: "http://127.0.0.1:4174",
            reuseExistingServer: false,
            env: {
              CODERISK_API_TARGET: "http://127.0.0.1:8001",
              CODERISK_RETRY_TOKEN: "offline-browser-operator",
            },
          },
        ]
      : []),
    ...(process.env.CODERISK_P0_E2E === "1"
      ? [
          {
            command: `"${process.env.CODERISK_PYTHON || "python"}" tests/p0_demo.py --db ../p0-browser.sqlite3 --port 8000`,
            cwd: "../backend",
            url: "http://127.0.0.1:8000/health",
            reuseExistingServer: !process.env.CI,
            env: { PYTHONPATH: "." },
          },
        ]
      : []),
    {
      command: "npm run dev -- --host 127.0.0.1 --port 4173 --strictPort",
      url: "http://127.0.0.1:4173",
      reuseExistingServer: !process.env.CI,
    },
  ],
});
