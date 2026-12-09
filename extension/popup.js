// Runs when the toolbar button is clicked. "activeTab" lets us look at the current tab only.
(async () => {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  let launch = null;
  try {
    const [res] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: () => {
        const a = document.getElementById("lms-launch");
        return a && document.getElementById("lms-login") ? a.href : null;
      },
    });
    launch = res && res.result;
  } catch (e) { /* chrome:// pages and the like */ }

  if (!launch) {
    document.getElementById("notcv").hidden = false;
    document.getElementById("test").addEventListener("click", async () => {
      const r = await chrome.runtime.sendMessage({ type: "start", cvTabId: null, launch: null });
      if (r && r.ok) window.close();
      else document.getElementById("msg").textContent = (r && r.error) || "Something went wrong";
    });
    return;
  }
  document.getElementById("ready").hidden = false;
  document.getElementById("go").addEventListener("click", async () => {
    const r = await chrome.runtime.sendMessage({ type: "start", cvTabId: tab.id, launch });
    if (r && r.ok) window.close();
    else document.getElementById("msg").textContent = (r && r.error) || "Something went wrong";
  });
})();
