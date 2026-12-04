import type { Metadata } from "next";
import Link from "next/link";
import { ContactEmail, EnabledSources, ForOperator, LegalPage, OperatorName, Section } from "@/components/Legal";

export const metadata: Metadata = { title: "Terms of use" };

export default function TermsPage() {
  return (
    <LegalPage title="Terms of use" intro="The rules for using this Logr server, in plain words.">
      <Section id="what" title="What Logr is">
        <p>
          Logr collects hackathon listings from <EnabledSources /> and helps you keep track of their deadlines. This
          server is run by <OperatorName />. It is free to use. <ForOperator>say if this ever changes</ForOperator>
        </p>
        <p className="text-sm text-muted">
          Last updated: <ForOperator>date you reviewed and published this page</ForOperator>
        </p>
      </Section>

      <Section id="listings" title="Listings come from other sites">
        <ul>
          <li>
            Listings are copied automatically from public pages a few times a day. Dates, prizes and rules can change or
            be wrong. <strong>Always check the deadline on the organiser&apos;s own page</strong> before you rely on it.
            Logr links to it on every listing.
          </li>
          <li>
            Logr is not the organiser of any hackathon and has no say over who can enter, who wins, or whether prizes
            are paid.
          </li>
          <li>
            Each listing belongs to its source and organiser. Logr keeps only facts and a link back, never copied
            descriptions. A source or organiser who wants a listing removed can ask: see{" "}
            <Link href="/contact/">Contact and takedown</Link>.
          </li>
        </ul>
      </Section>

      <Section id="account" title="Your account">
        <ul>
          <li>You need to be 18 or older to create an account. Browsing listings needs no account.</li>
          <li>
            You sign in with GitHub or Google; keep that account secure. You can sign out of every device and delete
            your account in <Link href="/settings/">Settings</Link> at any time.
          </li>
          <li>
            The admin may limit who can sign up (for example, by invite only) and may disable an account that breaks
            these terms.
          </li>
        </ul>
      </Section>

      <Section id="use" title="Fair use">
        <ul>
          <li>Don&apos;t use Logr to send messages to people who didn&apos;t ask for them.</li>
          <li>
            Don&apos;t try to get around the limits, break in, or overload the server; don&apos;t scrape the site in bulk
            (the listings come from the sources, so go to them).
          </li>
          <li>
            What you write in Logr (notes, teammates&apos; names, to-dos) must be yours to write, and is visible only to
            you.
          </li>
        </ul>
      </Section>

      <Section id="no-warranty" title="No guarantees">
        <p>
          Logr is provided as it is, without any warranty. A reminder can arrive late or not at all, and a listing can be
          missing or out of date. To the extent the law allows, the operator is not liable for a missed deadline or any
          loss that comes from using Logr. Nothing here limits rights you have by law that can&apos;t be limited.
        </p>
      </Section>

      <Section id="changes" title="Changes and contact">
        <p>
          These terms can change; the new version is published here with its date. Questions: <ContactEmail />.{" "}
          <ForOperator>add the law and courts that apply, e.g. &quot;the laws of India; courts in Bengaluru&quot;</ForOperator>
        </p>
        <p>
          How your data is handled is explained in the <Link href="/privacy/">Privacy policy</Link>.
        </p>
      </Section>
    </LegalPage>
  );
}
