/** @type {import('tailwindcss').Config} */
export default {
  darkMode: "class",
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      fontFamily: {
        sans: [
          "Inter",
          "-apple-system",
          "BlinkMacSystemFont",
          '"Segoe UI"',
          '"PingFang SC"',
          '"Microsoft YaHei"',
          "sans-serif",
        ],
        mono: [
          '"JetBrains Mono"',
          '"Cascadia Code"',
          "Consolas",
          "monospace",
        ],
      },
      colors: {
        studio: {
          bg: "#090D16",
          panel: "#0F1623",
          surface: "#151F30",
          border: "#223049",
          gold: "#FFCC00",
        },
      },
    },
  },
  plugins: [],
};
