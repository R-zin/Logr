import type { Metadata } from "next";
import Link from "next/link";
import { ContactEmail, ForOperator, GrievanceContact, LegalPage, OperatorName, Section } from "@/components/Legal";

export const metadata: Metadata = { title: "Contact and takedown" };

export default function ContactPage() {
  return (
    <LegalPage
      title="Contact and takedown"
      intro="How to reach whoever runs this Logr server, and how a site, an organiser or a person asks for something to be removed."
    >
      <Section id="contact" title="Contact">
        <p>
          This server is run by <OperatorName />. Write to <ContactEmail />.
        </p>
        <p>
          Questions about your personal data, and complaints (grievances): <GrievanceContact />. See the{" "}
          <Link href="/privacy/">Privacy policy</Link> for what Logr stores.
        </p>
        <p>
          You will get a reply within <ForOperator>e.g. 7 days</ForOperator>, and requests about personal data are
          completed within one month.
        </p>
      </Section>

      <Section id="source" title="If you run a site Logr lists hackathons from">
        <p>
          Logr reads only public listings, keeps facts and a link back to your page (never your descriptions), syncs a
          few times a day, and one sync serves every user. If you would rather Logr didn&apos;t list your site, or want
          to set conditions, write to <ContactEmail /> with &quot;Takedown&quot; and your site&apos;s name in the
          subject. What happens next:
        </p>
        <ul>
          <li>
            The operator turns your site off in Logr&apos;s settings. From then on Logr sends no requests to your site,
            and its listings disappear from every public list, search and calendar on this server.
          </li>
          <li>
            Stored listings from your site are deleted at the next clean-up, which runs after every scheduled sync (or at
            once, by hand).
          </li>
          <li>
            One exception: a listing a user had already tracked keeps its title, dates and link for that one user only,
            so their reminders keep working. Say so if you need those removed as well.
          </li>
        </ul>
      </Section>

      <Section id="organiser" title="If you organise a hackathon, or are named in a listing">
        <p>
          Logr copies listings from the site where the hackathon is published, so the quickest fix is to correct or
          remove it there: Logr follows within a day. If that isn&apos;t possible, for example because your name appears
          as the organiser and you want it removed, write to <ContactEmail /> with the link to the listing on Logr and
          what you would like changed.
        </p>
      </Section>

      <Section id="user" title="If you use Logr">
        <p>
          You can download or delete everything Logr keeps about you yourself, in{" "}
          <Link href="/settings/#account-h">Settings → Account</Link>. For anything else, write to <ContactEmail />.
        </p>
      </Section>

      <Section id="include" title="What to include">
        <ul>
          <li>The link to the listing or page on Logr (or the source site&apos;s name).</li>
          <li>Who you are: the site&apos;s owner, the organiser, the person named, or a user.</li>
          <li>What you want removed or changed.</li>
        </ul>
        <p>Please don&apos;t send passwords or other secrets.</p>
      </Section>
    </LegalPage>
  );
}
