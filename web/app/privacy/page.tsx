import type { Metadata } from "next";
import Link from "next/link";
import {
  ChannelState,
  ContactEmail,
  EnabledSources,
  ExtractionProvider,
  ExtractionState,
  ForOperator,
  GrievanceContact,
  LegalPage,
  OperatorName,
  Period,
  Section,
  SignInProviders,
} from "@/components/Legal";

export const metadata: Metadata = { title: "Privacy policy" };

// Every statement here must stay true for the code: tests/test_privacy_policy.py
// checks that each table of user data (logr.migrations.USER_TABLES), each
// preference and each outside service is covered. Retention periods are read
// from the server (GET /api/site), not typed in.

export default function PrivacyPage() {
  return (
    <LegalPage
      title="Privacy policy"
      intro="What this Logr server stores about you, why, for how long, who else sees it, and how to see, change or delete it."
    >
      <Section id="who" title="Who is responsible">
        <p>
          This Logr server is run by <OperatorName />. They decide what happens to the data described here: under the
          EU and UK GDPR they are the &quot;controller&quot;, and under India&apos;s Digital Personal Data Protection Act
          2023 (DPDP Act) the &quot;data fiduciary&quot;. Write to them at <ContactEmail />.
        </p>
        <p>
          Questions about your data and complaints (grievances) go to <GrievanceContact />.
        </p>
        <p>
          Logr is open-source software. The people who wrote it are not responsible for this copy unless they also run
          it. <ForOperator>add a postal address if the law where you operate asks for one</ForOperator>
        </p>
        <p className="text-sm text-muted">
          Last updated: <ForOperator>date you reviewed and published this page</ForOperator>
        </p>
      </Section>

      <Section id="short" title="The short version">
        <ul>
          <li>Browsing hackathons needs no account. Apart from routine server logs, nothing is stored about you.</li>
          <li>
            If you sign in, Logr keeps your basic profile from the sign-in provider and what you choose to track. Sign-in
            providers on this server: <SignInProviders />.
          </li>
          <li>
            <strong>Reminders and digests are opt-in.</strong> Logr sends you nothing until you add a destination
            (email, Telegram, Discord, ntfy or a webhook) yourself, and email goes only to an address you have
            confirmed. Every email has a link that stops that kind of email in one click, without signing in; the link
            holds an encrypted code, not your account id.
          </li>
          <li>No adverts, no analytics, no tracking cookies. Your data is not sold or shared for marketing.</li>
          <li>
            You can download all your data and delete your account at any time in{" "}
            <Link href="/settings/#account-h">Settings → Account</Link>.
          </li>
        </ul>
      </Section>

      <Section id="stored" title="What Logr stores about you">
        <p>Only for signed-in users. In each case Logr keeps it only as long as shown.</p>
        <ul>
          <li>
            <strong>Your account.</strong> Your GitHub or Google account id, login name, display name, the address of
            your profile picture, when you joined and when you last signed in. With Google, your login name is your
            email address. Kept until you delete your account; your name and picture are refreshed from the provider
            each time you sign in.
          </li>
          <li>
            <strong>Your sign-in sessions.</strong> For each browser you are signed in on: a fingerprint (hash) of the
            random token in your session cookie, never the token itself; when the session started and was last used
            (updated at most every 10 minutes); and your browser&apos;s user-agent text (first 200 characters), so you can
            tell your sessions apart in Settings. A session ends after <Period k="session_idle_days" /> without use, after{" "}
            <Period k="session_max_days" /> in any case, or when you sign out. Signing out deletes it at once; expired
            ones are deleted at the next clean-up, which runs after every scheduled sync.
          </li>
          <li>
            <strong>Hackathons you track.</strong> Which ones, your status for each and its history (with any note you
            add to a status change), your notes, your project&apos;s repository link, links to your demo, slide deck and
            submission, the outcome you record (your placement, the prize you won, whether it has been paid out and when
            the results came out), the teammates&apos; names you type in, and your to-do list with due dates. Kept until
            you delete your account or stop tracking that hackathon: stopping moves it to the trash, where you can restore
            it for <Period k="trash_days" />; after that it is deleted with its notes, team and to-dos at the next
            clean-up. Archiving a hackathon only takes it out of your lists, reminders and calendar feed; nothing is
            deleted. On a workspace&apos;s board, stopping moves it to the workspace&apos;s trash, which its members
            see and its editors can restore; only its owner can delete one for good. Only add teammates&apos; names they are happy for you to keep; only
            you can see them, or on a workspace&apos;s board its members.
          </li>
          <li>
            <strong>Workspaces you join.</strong> If you are a member of a shared workspace: your membership and role,
            when you joined, and which of its hackathons you muted. Its other members see your GitHub user name, display
            name and profile picture, never your email address (with Google, whose login name is your email address,
            only your display name and picture). What you add to a workspace&apos;s hackathons (status, notes with you as
            their author, teammates&apos; names, to-dos and whom each is assigned to) belongs to the workspace, and its
            other members see it; so does a hackathon you added by hand once it is on the workspace&apos;s board: from
            then on it is the workspace&apos;s (its editors can change it, its owner delete it), it stays with the
            workspace if you leave or delete your account, and it is no longer in your data download. The
            workspace keeps an activity log of who changed a status, added a note or completed a to-do, moved a hackathon
            to the trash, restored, archived or deleted it, and who joined, left or was removed, for as long as the
            workspace exists; your data download lists your workspaces and what you muted on each. An invite keeps a fingerprint (hash) of its link,
            never the link itself; an invite sent by email keeps the address it went to until it is used or revoked, or
            until the clean-up after it expires, and the email shows the inviter&apos;s display name, never their
            address. To stop invitations being used to flood an inbox, the server counts emailed invitations per
            address for a day, in memory only (nothing is stored). Your calendar feed includes your workspaces&apos; hackathons unless you turn that off in Settings.
            When you delete your account, your memberships and mutes are deleted; notes you wrote and your entries in
            activity logs stay, with you shown as &quot;(deleted)&quot;; and a workspace left with no members is deleted
            with everything in it.
          </li>
          <li>
            <strong>Saved searches and preferences.</strong> Your saved filters (and whether each sends you alerts of
            new matches, and when it last did), timezone, default search, Luma places, when to be reminded, your quiet
            hours, which channels get which messages, whether your calendar feed includes your workspaces, and the
            reminder destinations you add: an email address, a Telegram chat id, a Discord webhook address, a ntfy topic
            address and a webhook address with the format it gets (the three addresses are secrets: Logr shows them
            masked and never logs them). Kept until you change or remove them, or delete your account.
          </li>
          <li>
            <strong>Your profile, if you fill it in.</strong> It holds whether you are a student, your country, your age
            and the skills you list. The first three are compared with what a listing says about who may take part, to show
            you a &ldquo;may not be eligible&rdquo; badge; they never hide a listing and nobody else sees them. Also when
            you last looked at Discover, so listings that appeared since then can be marked new. Kept until you change
            or remove them, or delete your account.
          </li>
          <li>
            <strong>Hackathons you add or suggest.</strong> A hackathon you add by hand is stored with the details you
            type and seen only by you, never by other users or in the public list, unless you put it on a
            workspace&apos;s board (see above: then it is the workspace&apos;s). It is kept until you remove it or
            delete your account, and it is in your data download. A hackathon you suggest for everyone waits for an
            administrator with your account noted, and they can correct its details before deciding. If they approve it,
            a copy joins the public list, showing your GitHub user name only if you ticked &ldquo;Credit me&rdquo; (it
            starts unticked). A Google account can&apos;t be credited: its login is your email address, and Logr never
            shows that. You can take your name off at any time, also after approval, on the &ldquo;Add a
            hackathon&rdquo; page, and it is removed if you delete your account. If they reject it or take it down,
            the reason is kept with your suggestion. You see the status of each suggestion on the &ldquo;Add a hackathon&rdquo; page; suggestions are
            in your data download and kept until you delete your account.
          </li>
          <li>
            <strong>Hackathons you hide.</strong> Which listings you marked &ldquo;Not interested&rdquo;, and when. Kept
            until you undo it or delete your account; they are in your data download.
          </li>
          <li>
            <strong>Hackathons read from text.</strong> Where this server offers it, you can ask Logr to read a
            hackathon from text you paste, from a page whose address you give, from an email you forward or from the
            browser extension. Each time, Logr keeps a draft for you to check: the details it read, the words of the
            text each came from, where the text came from (and the page&apos;s address), a fingerprint (hash) of the
            text, the timezone it was read in, and whether you saved or discarded it. The text you send is not kept, only
            those quoted words. An address with a user name or password in it is refused, and the part after a # is
            dropped, so neither is kept or sent to the AI provider.
            Nothing becomes a hackathon until you confirm it, and what you confirm is kept like a hackathon you add by
            hand (above). Drafts are deleted after <Period k="draft_days" />, are in your data download, and are
            deleted with your account.
          </li>
          <li>
            <strong>Forwarding email to Logr.</strong> If you turn it on, Logr gives you a private address to forward
            announcements to and keeps its secret part until you turn it off or delete your account. For each email
            that arrives there, it keeps the email&apos;s message id and when it came, so that no email is read twice,
            for <Period k="ingest_message_days" />. The email itself is read and not kept; what it says becomes a draft
            (above). Logr reads only mail sent from one of your confirmed email addresses; anything else sent to your
            address is dropped unread. Attachments are never read, and each email is deleted from the server&apos;s
            mailbox once it has been read. You can turn the address off or change it in Settings.
          </li>
          <li>
            <strong>Access tokens.</strong> If you create one (for the browser extension or your own scripts): the name
            you give it, a fingerprint (hash) of the token, never the token itself, its first few characters so you can
            tell your tokens apart, when it was created and last used, and when it expires or was revoked. You can
            revoke a token in Settings at any time; a revoked or expired one is deleted{" "}
            <Period k="api_token_gone_days" /> later. Token names are in your data download, never the fingerprints.
            Deleted with your account. A token can only send text or a page to Logr, read the drafts that makes and see
            who it belongs to; it can&apos;t read your tracked hackathons, change your settings or delete anything.
          </li>
          <li>
            <strong>Use of the AI provider.</strong> Each time Logr asks the AI provider (below) to read a text for you:
            when, what for, the model, how many tokens it took, what it cost and whether it worked, to keep to the daily
            limit per person and this server&apos;s monthly budget. These records show who asked for{" "}
            <Period k="llm_usage_user_days" />; after that, and as soon as you delete your account, they no longer say
            whose they were, and they are deleted after <Period k="llm_usage_days" />. So that the same text isn&apos;t
            paid for twice, the server keeps the provider&apos;s answer for a text (the details read and their quoted
            words, not the text and not who sent it) for <Period k="llm_cache_days" />.
          </li>
          <li>
            <strong>Email addresses you confirm.</strong> Each address you asked reminders to go to, when you confirmed
            it, and whether mail to it bounced. While a confirmation link is outstanding, a fingerprint of its token;
            the link works for <Period k="email_link_hours" unit="hours" />. An address you never confirmed is dropped
            when you start confirming another. Kept until you delete your account.
          </li>
          <li>
            <strong>Your calendar feed.</strong> The secret token in your calendar-feed address. Kept until you replace
            it (&quot;rotate&quot;) or delete your account.
          </li>
          <li>
            <strong>Reminder records.</strong> Which reminders and alerts went to which of your channels and when, so
            nothing is sent twice (kept <Period k="sent_log_days" />, except that the record that a prize reminder went
            out is kept while you track that hackathon, so it is sent once); when your last reminder check ran; and, if a
            channel failed to deliver a &quot;deadline moved&quot; alert, its text, so it can be retried (kept at most{" "}
            <Period k="retry_days" />). The same holds a saved-search digest until it is delivered, and a message
            held during your quiet hours until they end. Deleted with your account.
          </li>
          <li>
            <strong>Invites.</strong> If you joined with an invite link, the invite record notes which account used it
            and when. Only a fingerprint of the invite code is stored. An unused invite expires after{" "}
            <Period k="invite_days" /> unless the admin chose another period. Invites are kept for the admin&apos;s
            records; when you delete your account your id in them is replaced with &quot;(deleted)&quot;.
          </li>
          <li>
            <strong>Server logs.</strong> The web server logs every request: your IP address, the time, the address
            requested and the response code. Secret parts of addresses (calendar tokens, sign-in codes, invite codes)
            are blanked first, and so are access tokens and the secret part of your forwarding address. To limit abuse, the server also keeps a timestamp per IP address in its memory only; it is
            never written to disk. Logs are kept for <ForOperator>how long your logs are kept, e.g. two weeks</ForOperator>.
          </li>
        </ul>
      </Section>

      <Section id="not-stored" title="What Logr does not store">
        <ul>
          <li>
            No password: you sign in with GitHub or Google. Logr asks GitHub only for your public profile (the{" "}
            <code>read:user</code> permission) and Google for your basic profile and email address (
            <code>openid email profile</code>). The access token they return is used once to read that profile and is
            not kept.
          </li>
          <li>No payment details, no location tracking, no analytics or advertising data.</li>
        </ul>
      </Section>

      <Section id="listings" title="Hackathon listings">
        <p>
          Listings are public facts about events, taken from the public pages of <EnabledSources />: the title, dates,
          mode and place, prize, team size, themes, links, and the organiser as the source names them, which for a small
          event can be a person&apos;s name. Logr does not copy event descriptions. Listings that users suggested
          appear only once an administrator approves them, and show the suggester&apos;s GitHub user name only if
          they asked for credit; never an email address. If you are named in a listing and
          want it removed, see <Link href="/contact/">Contact and takedown</Link>.
        </p>
      </Section>

      <Section id="third-parties" title="Who else receives data">
        <ul>
          <li>
            <strong>GitHub or Google</strong>, when you sign in: your browser goes to them, and Logr then reads your
            profile from them. When the dashboard shows your profile picture, your browser loads it from their servers,
            so they see your IP address then.
          </li>
          <li>
            <strong>The operator&apos;s email provider</strong>
            <ChannelState channel="email" />, if you add an email address: reminder and confirmation emails go through
            it, so it handles your address and the message text.{" "}
            <ForOperator>name your email provider</ForOperator>
          </li>
          <li>
            <strong>Telegram</strong>
            <ChannelState channel="telegram" />, if you add a Telegram chat id: reminders are sent through
            Telegram&apos;s bot service, which receives the chat id and the message.
          </li>
          <li>
            <strong>Discord</strong>, if you add a Discord webhook: reminders are posted to it, and Discord receives the
            message.
          </li>
          <li>
            <strong>ntfy</strong>, if you add a ntfy topic: notifications are published to that topic on the ntfy server
            you chose (ntfy.sh or your own), which receives the message. Anyone who knows the topic name can read
            it, so pick one that is hard to guess.
          </li>
          <li>
            <strong>Your webhook</strong>, if you add one: each notification is sent to that address, and whoever runs
            it receives the message (its subject, text and links, and the hackathon&apos;s id in Logr).
          </li>
          <li>
            <strong>Hosting and backups:</strong> the server and its backups hold the database.{" "}
            <ForOperator>name your hosting and backup providers and the country the data is in</ForOperator>
          </li>
          <li>
            <strong>An AI (LLM) provider</strong>
            <ExtractionState />, if you ask Logr to read a hackathon from text: the text you paste or forward, or the
            text of the page whose address you give, is sent to it with that address, today&apos;s date and your
            timezone, so it can read the details. Nothing else that identifies you is sent (not your name, email address
            or account), but the text itself may name people, so send only what you are happy for it to read. This
            server sends it to <ExtractionProvider />. Logr itself keeps only a fingerprint (hash) of the text and the
            draft read from it, never the text.{" "}
            <ForOperator>
              name the company behind that address if it isn&apos;t clear, the country they process data in, and
              whether they keep or train on what they are sent
            </ForOperator>
          </li>
          <li>
            <strong>Pages you ask Logr to read:</strong> Logr fetches the page from its site itself, saying it is Logr;
            the site sees this server&apos;s address, not yours. Logr reads no LinkedIn pages and none whose site asks
            automated programs to stay away; for those it asks you to paste the text instead.
          </li>
          <li>
            <strong>The hackathon sources:</strong> when Logr syncs, it fetches their public listings. Nothing about you
            is sent to them. Links in Logr take you to their sites, where their own privacy policies apply.
          </li>
        </ul>
        <p>
          Nobody else. Data is not sold or rented. The operator may disclose data where the law requires it. GitHub,
          Google, Telegram, Discord and ntfy.sh handle data in other countries, including the United States.
        </p>
      </Section>

      <Section id="cookies" title="Cookies and browser storage">
        <ul>
          <li>
            <code>logr_session</code> keeps you signed in. It holds a random token, can&apos;t be read by scripts
            (HttpOnly), isn&apos;t sent with requests from other sites (SameSite=Lax), and travels only over HTTPS when
            the server uses it. It lasts up to <Period k="session_max_days" />, and the server ends it sooner (see
            sessions above).
          </li>
          <li>
            <code>logr_oauth_state</code> exists for 10 minutes while you sign in, to stop forged sign-ins.
          </li>
          <li>
            If you open an invite link, the invite code is kept in your browser&apos;s session storage until you sign in
            or close the tab.
          </li>
          <li>
            If you open a workspace invite link, its code is kept in your browser&apos;s session storage until you join
            or close the tab; it is in the part of the address after <code>#</code>, which browsers don&apos;t send to
            the server. Which board you picked (yours or a workspace&apos;s) is kept there too, until you close the tab.
          </li>
          <li>
            <strong>The offline copy.</strong> Where your browser allows it, the dashboard installs a service worker, so
            it opens without a connection and you can install it as an app. It keeps the dashboard&apos;s own files and,
            once you are signed in, a copy of your &ldquo;My hackathons&rdquo; list (the hackathons you track, with your
            notes, teammates and to-dos, as it last loaded), and of each workspace board you open on it (with what its
            members added), in this browser&apos;s storage, to show when you are offline. It stays in this browser and
            is never sent anywhere; it is replaced each time your list loads, and only ever shown to the account it
            belongs to; the copy of a workspace&apos;s board goes once you are no longer in that workspace. It is deleted when you sign out, sign out everywhere or delete your
            account here, and also when someone else signs in on this browser or the server says your session has ended.
            Nothing else from your account is kept this way. To remove it yourself at any time, sign out, or clear this
            site&apos;s data in your browser&apos;s settings.
          </li>
          <li>
            <strong>The browser extension.</strong> If you install the &ldquo;Save to Logr&rdquo; extension, it keeps
            your Logr server&apos;s address and your access token in the extension&apos;s own storage in that browser
            (<code>chrome.storage.local</code>), and nothing else. It reads a tab only when you click it, and sends Logr
            the page&apos;s address or, if you selected text, only that text; on LinkedIn it sends only text you
            selected, never the page&apos;s address. It has no analytics and sends nothing anywhere but your Logr
            server. Removing the extension deletes what it kept.
          </li>
        </ul>
        <p>
          There are no analytics, advertising or third-party cookies. These cookies are strictly necessary for signing
          in, so Logr does not ask for cookie consent.
        </p>
      </Section>

      <Section id="reminders" title="Reminders are opt-in">
        <p>
          Logr sends you nothing until you add a destination in <Link href="/settings/">Settings → Notifications</Link>.
          An email address must be confirmed through a link first. You choose when reminders come, and you can remove a
          destination at any time; nothing more is sent there. At most 100 messages a day go to one person. Alerts about
          the health of the sync go only to the server&apos;s admins.
        </p>
      </Section>

      <Section id="rights" title="Your rights and how to use them">
        <ul>
          <li>
            <strong>See and take your data:</strong> <Link href="/settings/#account-h">Settings → Account</Link> →
            &quot;Download your data&quot; gives a file with your account, tracked hackathons, saved searches, preferences,
            email addresses, drafts read from text and the names of your access tokens. For anything not in it (for
            example reminder records), write to <ContactEmail />.
          </li>
          <li>
            <strong>Correct it:</strong> change anything you entered in the dashboard. Your name and picture come from
            GitHub or Google: change them there and sign in again.
          </li>
          <li>
            <strong>Delete it:</strong> <Link href="/settings/#account-h">Settings → Account</Link> → &quot;Delete
            account&quot; removes your account and everything listed above at once, except that records of the AI
            provider&apos;s use stay, no longer saying whose they were, so the monthly budget still counts them. Copies
            in backups disappear as the backups are replaced. <ForOperator>how long backups are kept</ForOperator>
          </li>
          <li>
            <strong>Stop reminders:</strong> remove the destination in Settings. <strong>Sign out everywhere:</strong>{" "}
            Settings → Account.
          </li>
          <li>
            <strong>Anything else</strong> (to object, restrict use, ask a question or complain): write to{" "}
            <ContactEmail />. You will get an answer within one month.
          </li>
        </ul>
      </Section>

      <Section id="gdpr" title="If you are in the EU, EEA or UK (GDPR)">
        <ul>
          <li>
            Legal bases: running the service you signed up for (your account, tracking and the reminders you set up:
            contract, Article 6(1)(b)); and legitimate interests in keeping the service secure and working (sessions,
            server logs, abuse limits: Article 6(1)(f)).
          </li>
          <li>
            Your rights: access, correction, erasure, restriction, data portability (the download above) and objection.
            You can also complain to your data protection authority.
          </li>
          <li>Logr makes no automated decisions about you and builds no profile of you.</li>
        </ul>
      </Section>

      <Section id="dpdp" title="If you are in India (DPDP Act 2023)">
        <ul>
          <li>
            By signing in you consent to the processing described on this page, for these purposes only. You can
            withdraw consent at any time by deleting your account, which is as easy as signing up.
          </li>
          <li>
            Your rights: a summary of your data and who it was shared with (this page and the download), correction and
            erasure, grievance redressal, and nominating someone to use these rights for you if you die or cannot.
          </li>
          <li>
            Grievances: write to <GrievanceContact />. If you are not satisfied with the answer, you can complain to the
            Data Protection Board of India.
          </li>
          <li>
            Accounts are for people aged 18 or over: the DPDP Act requires a parent&apos;s verifiable consent for anyone
            younger. Browsing listings needs no account.
          </li>
        </ul>
      </Section>

      <Section id="security" title="Security">
        <p>
          Session tokens, access tokens, confirmation links and invite codes are stored only as fingerprints. The server
          must run over
          HTTPS. Every change needs a header other sites can&apos;t send, and request rates are limited. If a breach puts
          your data at risk, the operator will tell you and the authorities as the law requires.
        </p>
      </Section>

      <Section id="changes" title="Changes to this policy">
        <p>
          Changes are published on this page with a new date. If a change affects how your data is used, signed-in users
          will be told before it applies.
        </p>
      </Section>
    </LegalPage>
  );
}
