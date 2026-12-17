import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Video Search",
  description: "Search long videos by environment, action and object tags or free text",
};

export default function RootLayout({ children }: LayoutProps<"/">) {
  return (
    <html lang="en" className="h-full antialiased">
      <body className="min-h-full bg-zinc-50 text-zinc-900">{children}</body>
    </html>
  );
}
