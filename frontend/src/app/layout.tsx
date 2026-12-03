import type { Metadata } from "next";
import "../index.css";

export const metadata: Metadata = {
  title: "DocPulse",
  description: "Workspace pages with live collaborative editing",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
