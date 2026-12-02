import React from "react";
import ReactDOM from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter } from "react-router-dom";
import App from "./App";
import { initClient } from "./api/client";
import "./index.css";
import "./mobile.css";

// A navigation-only offline fallback; live API and authenticated HTML are never cached.
if (import.meta.env.PROD && "serviceWorker" in navigator) {
  window.addEventListener("load", () => {
    void navigator.serviceWorker.register("/sw.js", { updateViaCache: "none" }).catch((error) => {
      console.warn("Pullarr offline support is unavailable", error);
    });
  });
}

const queryClient = new QueryClient({
  defaultOptions: {
    queries: { refetchOnWindowFocus: false, retry: 1 },
  },
});

initClient()
  .then((initialized) => {
    if (!initialized) return;
    ReactDOM.createRoot(document.getElementById("root")!).render(
      <React.StrictMode>
        <QueryClientProvider client={queryClient}>
          <BrowserRouter>
            <App />
          </BrowserRouter>
        </QueryClientProvider>
      </React.StrictMode>,
    );
  })
  .catch((err) => {
    const root = document.getElementById("root")!;
    root.textContent = "";
    const wrap = document.createElement("div");
    wrap.style.cssText = "padding:40px;font-family:sans-serif;color:#e1e2e6";
    const title = document.createElement("h2");
    title.textContent = "Pullarr could not start";
    const message = document.createElement("p");
    message.textContent = err.message;
    wrap.append(title, message);
    root.append(wrap);
  });
