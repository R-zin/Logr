import Link from "next/link";

/** Site footer (Phase 7.4): the legal pages are one click from everywhere. */
export function Footer() {
  return (
    <footer className="border-t border-line">
      <nav aria-label="Legal" className="mx-auto flex max-w-7xl flex-wrap items-center gap-x-5 gap-y-2 px-4 py-6 text-sm text-muted sm:px-6">
        <span className="mr-auto">Logr: hackathon deadlines from many sources, with links back to each.</span>
        <Link href="/privacy/" className="hover:text-ink">
          Privacy
        </Link>
        <Link href="/terms/" className="hover:text-ink">
          Terms
        </Link>
        <Link href="/contact/" className="hover:text-ink">
          Contact and takedown
        </Link>
      </nav>
    </footer>
  );
}
