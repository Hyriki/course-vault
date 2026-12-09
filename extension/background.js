// CourseVault sign-in helper (service worker).
//
// Flow: the popup (opened on the CourseVault sign-in page) sends us that tab's id and the page's
// "get my BK-LMS key" link. We open the link in a new tab. BK-LMS (after HCMUT SSO, if needed) answers
// with a redirect to moodlemobile://token=..., which Chrome cannot open. We read that redirect address
// here, close the LMS tab, and put it into the CourseVault sign-in form, which then submits itself.
// CourseVault checks the key with BK-LMS; this extension never stores or sends the key anywhere else.

const LAUNCH = "https://lms.hcmut.edu.vn/admin/tool/mobile/launch.php*";
const TIMEOUT_MS = 5 * 60 * 1000;

// Listeners are registered at the top level so Chrome can wake the worker for them.
chrome.webRequest.onHeadersReceived.addListener(
  (d) => {
    const loc = (d.responseHeaders || []).find((h) => h.name.toLowerCase() === "location");
    if (loc && loc.value && loc.value.startsWith("moodlemobile://token=")) found(d.tabId, loc.value);
  },
  { urls: [LAUNCH] },
  ["responseHeaders"]
);
chrome.webRequest.onBeforeRedirect.addListener(
  (d) => {
    if (d.redirectUrl && d.redirectUrl.startsWith("moodlemobile://token=")) found(d.tabId, d.redirectUrl);
  },
  { urls: [LAUNCH] }
);

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  if (msg?.type !== "start") return;
  start(msg.cvTabId, msg.launch).then(() => reply({ ok: true }), (e) => reply({ ok: false, error: String(e) }));
  return true; // async reply
});

async function start(cvTabId, launch) {
  if (!/^https:\/\/lms\.hcmut\.edu\.vn\/admin\/tool\/mobile\/launch\.php\?/.test(launch)) {
    throw new Error("Unexpected link on the sign-in page");
  }
  const tab = await chrome.tabs.create({ url: launch, active: true });
  await chrome.storage.session.set({ pending: { cvTabId, lmsTabId: tab.id, started: Date.now() } });
}

async function found(tabId, address) {
  const { pending } = await chrome.storage.session.get("pending");
  if (!pending || pending.lmsTabId !== tabId || Date.now() - pending.started > TIMEOUT_MS) return;
  await chrome.storage.session.remove("pending");
  try { await chrome.tabs.remove(tabId); } catch (e) { /* already closed */ }
  await chrome.tabs.update(pending.cvTabId, { active: true });
  await chrome.scripting.executeScript({
    target: { tabId: pending.cvTabId },
    func: (value) => {
      const form = document.getElementById("lms-login");
      const input = form && form.querySelector('input[name="lms_key"]');
      if (!input) return false;
      input.value = value;
      form.submit();
      return true;
    },
    args: [address],
  });
}
