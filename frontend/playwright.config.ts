import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: "./tests/browser",
  fullyParallel: true,
  use: { baseURL: "http://127.0.0.1:4173", trace: "retain-on-failure", screenshot: "only-on-failure" },
  projects: [
    { name: "iphone-webkit", use: { ...devices["iPhone 13"] } },
    { name: "small-phone", use: { ...devices["iPhone SE"], viewport: { width: 320, height: 568 } } },
    { name: "landscape-webkit", use: { ...devices["iPhone 13 landscape"] } },
    { name: "wide-phone-landscape", use: { ...devices["iPhone 13 landscape"], viewport: { width: 956, height: 440 } } },
    { name: "desktop-chrome", use: { browserName: "chromium", channel: "chrome", viewport: { width: 1440, height: 1000 } } },
  ],
  webServer: { command: "node tests/browser/server.mjs", url: "http://127.0.0.1:4173", reuseExistingServer: !process.env.CI },
});
