import { defineConfig } from "vite";

export default defineConfig({
  server: {
    host: "127.0.0.1",
    proxy: {
      "/api": {
        target: process.env.CODERISK_API_TARGET || "http://127.0.0.1:8000",
        configure(proxy) {
          // Local development only: keep the operator credential in the Vite process.
          proxy.on("proxyReq", (request, incoming) => {
            if (
              incoming.method === "POST" &&
              /^\/api\/v1\/tasks\/[^/]+\/retry$/.test(incoming.url ?? "")
            ) {
              request.removeHeader("authorization");
              if (process.env.CODERISK_RETRY_TOKEN)
                request.setHeader(
                  "Authorization",
                  `Bearer ${process.env.CODERISK_RETRY_TOKEN}`,
                );
            }
          });
        },
      },
      "/health": process.env.CODERISK_API_TARGET || "http://127.0.0.1:8000",
    },
  },
});
