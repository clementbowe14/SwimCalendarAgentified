import { defineConfig, devices } from "@playwright/test";
import { fileURLToPath } from "node:url";

const liveApiUrl = process.env.VITE_INSTRUCTOR_API_URL?.trim() ?? "";
const clientInviteServer = /^https?:\/\//i.test(liveApiUrl) ? [{
  cwd: fileURLToPath(new URL("../frontend-client-invite", import.meta.url)),
  command: "npm run dev -- --strictPort",
  env: {
    VITE_USE_MOCK_API: "false",
    VITE_CLIENT_INVITE_API_URL: liveApiUrl.replace(/\/+$/, "") + "/public",
    VITE_CLIENT_INVITE_TOKEN: "",
  },
  url: "http://127.0.0.1:3001",
  reuseExistingServer: false,
}] : [];

export default defineConfig({
  testDir: "./e2e",
  reporter: "list",
  use: {
    baseURL: "http://127.0.0.1:5174",
    trace: "on-first-retry",
  },
  webServer: [{
    command: "npm run dev",
    env: {
      ...process.env,
      VITE_USE_MOCK_API: process.env.VITE_USE_MOCK_API ?? "",
      VITE_INSTRUCTOR_API_URL: process.env.VITE_INSTRUCTOR_API_URL ?? "",
      VITE_INSTRUCTOR_COMMAND_DATE: process.env.VITE_INSTRUCTOR_COMMAND_DATE ?? "2026-08-27",
    },
    url: "http://127.0.0.1:5174",
    reuseExistingServer: false,
  }, ...clientInviteServer],
  projects: [
    {
      name: "desktop-chrome",
      use: { ...devices["Desktop Chrome"] },
    },
  ],
});
