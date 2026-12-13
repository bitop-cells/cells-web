import { defineConfig } from "vite";

export default defineConfig(({ mode }) => ({
  publicDir: mode === "portal" ? false : "public",
  build: {
    rolldownOptions: {
      input: mode === "portal" ? ["work.html"] : ["index.html", "work.html"],
    },
  },
}));
