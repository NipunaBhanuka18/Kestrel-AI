import type { Metadata } from "next";
import { Geist, Geist_Mono } from "next/font/google";

import { AmbientBackground } from "@/components/AmbientBackground";
import { THEME_BOOT_SCRIPT } from "@/lib/theme";
import "./globals.css";

const geistSans = Geist({ variable: "--font-geist-sans", subsets: ["latin"] });
const geistMono = Geist_Mono({ variable: "--font-geist-mono", subsets: ["latin"] });

export const metadata: Metadata = {
  title: "Kestrel — Verified AI Code Review",
  description:
    "Kestrel breaks your pull requests in a sandbox and only reports bugs it can prove, with reproduction tests and minimal fix patches.",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    // The boot script may add `dark` before hydration, so the class attribute can legitimately differ.
    // Font variables live on <html> because `html { font-family: var(--font-geist-sans) }` reads them there.
    <html lang="en" className={`${geistSans.variable} ${geistMono.variable}`} suppressHydrationWarning>
      <head>
        <script dangerouslySetInnerHTML={{ __html: THEME_BOOT_SCRIPT }} />
      </head>
      <body className="min-h-dvh">
        <AmbientBackground />
        {children}
      </body>
    </html>
  );
}
