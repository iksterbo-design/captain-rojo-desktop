import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL(".", import.meta.url)); // pin root: never watch C:\Users\ikste

export default defineConfig({
  root,
  plugins: [react()],
  clearScreen: false,
  envPrefix: ["VITE_", "TAURI_ENV_"],
  server: {
    host: "127.0.0.1",
    port: 1420,
    strictPort: true,
    watch: {
      ignored: [
        "**/target/**",
        "**/AppData/**", "**/Cookies*", "**/UnistoreDB/**", "**/store.jfm",
        "**/src-tauri/target/**", "**/src-tauri/**", "**/*.exe",
        "**/node_modules/**", "**/dist/**", "**/.git/**", "**/build.log", "**/nul",
      ],
    },
  },
  build: { outDir: "dist", emptyOutDir: true, target: "es2021" },
});
