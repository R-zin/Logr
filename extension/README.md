# Save to Logr (browser extension)

One button: it sends the page you're on, or the text you selected on it, to your
Logr server, then opens the draft Logr made so you can check it. Nothing is saved
until you confirm the draft.

- **On LinkedIn it sends only the text you select**, never the page's address
  (Logr never reads LinkedIn pages). Select the post's text, then click.
- Elsewhere it sends the selected text if there is any, else the page's address.

## Load it unpacked (Chrome, Edge, Brave)

1. In Logr, open **Settings → Sending hackathons to Logr** and create an access
   token. Copy it: it is shown once.
2. Open `chrome://extensions`, turn on **Developer mode**, click **Load
   unpacked** and pick this `extension/` folder.
3. The options page opens (or right-click the button → **Options**). Enter your
   Logr address (`https://…`; `http://` only for `localhost` or `127.0.0.1`) and
   the token, click **Save** and allow access to that one site when the browser
   asks. **Test connection** checks both.

To stop it, revoke the token in Logr's Settings, or click **Forget** on the
options page, or remove the extension.

## What it may do

- Permissions: `activeTab` (read the tab you clicked on, only then), `scripting`
  (read the selection in that tab), `storage` (the address and the token, in
  `chrome.storage.local` in this browser only). Access to your Logr server is
  asked for when you save it, for that site only.
- The token can only send text or a page to Logr, read the drafts that makes and
  see whose token it is. It can't read your tracked hackathons, change settings
  or delete anything.
- No remote code, no analytics, a strict content security policy; requests send
  no cookies and follow no redirects.

## Tests

`node --test extension/test/extension.test.mjs` from the repository root (no browser; `chrome.*` is faked).
