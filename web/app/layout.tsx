import type { Metadata, Viewport } from "next";
import type { ReactNode } from "react";
import { Footer } from "@/components/Footer";
import { LoginNotice } from "@/components/LoginNotice";
import { Nav } from "@/components/Nav";
import { ServiceWorkerRegistration } from "@/components/Offline";
import { SessionProvider } from "@/lib/session";
import { WorkspaceProvider } from "@/lib/workspace";
import "./globals.css";

export const metadata: Metadata = {
  title: { default: "Logr", template: "%s · Logr" },
  description: "Find hackathons across Devpost, Devfolio, Unstop, Hack2skill and Luma, and never miss a deadline.",
  // Phase 9.5: the installable app (public/manifest.webmanifest, scripts/make_icons.py)
  manifest: "/manifest.webmanifest",
  icons: { icon: "/icons/icon-192.png", apple: "/icons/apple-touch-icon.png" },
};

export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  themeColor: [
    { media: "(prefers-color-scheme: light)", color: "#fafaf9" },
    { media: "(prefers-color-scheme: dark)", color: "#0d0d0f" },
  ],
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body className="min-h-screen overflow-x-hidden">
        <a href="#main" className="sr-only focus:not-sr-only focus:fixed focus:left-4 focus:top-3 focus:z-50 focus:rounded-md focus:bg-surface focus:px-3 focus:py-2 focus:text-sm focus:shadow-pop">
          Skip to content
        </a>
        <SessionProvider>
          {/* Phase 9.2: which board (yours or a workspace's) the pages show */}
          <WorkspaceProvider>
            <Nav />
            <main id="main" className="mx-auto w-full max-w-7xl px-4 pb-24 pt-6 sm:px-6 sm:pt-10">
              <LoginNotice />
              {children}
            </main>
          </WorkspaceProvider>
        </SessionProvider>
        <Footer />
        <ServiceWorkerRegistration />
      </body>
    </html>
  );
}
