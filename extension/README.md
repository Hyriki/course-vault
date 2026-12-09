# CourseVault sign-in helper (Chrome extension)

Optional. Without it, users sign in by copying the `moodlemobile://token=...` address from the browser
console (see the sign-in page). With it, sign-in is one click.

## Install (load unpacked)
1. Download the repo (or just this `extension/` folder).
2. Chrome → `chrome://extensions` → turn on **Developer mode** (top right).
3. **Load unpacked** → pick the `extension/` folder. Pin "CourseVault sign-in helper" to the toolbar.

Works in Chrome, Edge, Brave and other Chromium browsers.

## Use
1. Open your CourseVault address and go to the sign-in page.
2. Click the extension's toolbar button → **Sign in with BK-LMS**.
3. A BK-LMS tab opens. If you're not logged in, log in with HCMUT SSO there. The tab closes by itself and
   you're signed in to CourseVault.

## Check that it works
On any page other than CourseVault, the toolbar button offers **Test my BK-LMS connection**: it gets a key from
BK-LMS the same way and shows only whose key it is (name and LMS user id). The key is not shown or kept.

Verified on 9 Dec 2026 against the real BK-LMS (Chrome, macOS): the extension caught the launch redirect and
BK-LMS confirmed the key for the signed-in student.

## How it works and what it can access
- `host_permissions`: only `https://lms.hcmut.edu.vn/*`, to read the redirect that BK-LMS's
  mobile-app launch page (`/admin/tool/mobile/launch.php`) answers with: `moodlemobile://token=...`.
  Chrome can't open that address, so the extension reads it from the response's `Location` header
  (`webRequest`, observe-only, no blocking or changing of requests).
- `activeTab` + `scripting`: when you click the toolbar button, it may read the CourseVault page you're on
  (to find the "get my key" link, which carries a one-time passport) and later fill and submit that page's
  sign-in form. It gets no access to any other site.
- `storage`: remembers which tabs belong to the sign-in in progress (session storage, cleared by Chrome).
- The key only goes from BK-LMS into the CourseVault form you started from. The extension has no server,
  stores no key and sends nothing anywhere else.
