/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{js,ts,jsx,tsx}"],
  theme: {
    extend: {
      colors: {
        vk: {
          yellow: "#FACC15",
          yellowHover: "#EAB308",
          yellowSoft: "#FEF9C3",
          cream: "#FFFBEB",
          creamAlt: "#FEFCE8",
          creamBorder: "#FDE68A",
          charcoal: "#1E293B",
          charcoalMuted: "#475569",
          canvas: "#F8FAFC",
          surface: "#FFFFFF",
          subtleGrey: "#F3F4F6",
        },
      },
      fontFamily: {
        sans: ['"Plus Jakarta Sans"', "system-ui", "sans-serif"],
        mono: ['"JetBrains Mono"', "ui-monospace", "monospace"],
      },
      borderRadius: {
        card: "1.25rem",
      },
    },
  },
  plugins: [],
};
