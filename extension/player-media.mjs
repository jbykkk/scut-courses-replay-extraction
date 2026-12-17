// Runs in the isolated world of a temporary course tab.
function readPlayer(origin, courseId, subId, path) {
  const page = new URL(location.href);
  if (page.origin !== origin || page.pathname !== "/livingroom" ||
      page.searchParams.get("course_id") !== courseId || page.searchParams.get("sub_id") !== subId) return null;

  for (const video of document.querySelectorAll("video")) {
    const src = video.currentSrc || video.src;
    if (!src) continue;
    const url = new URL(src);
    if (url.origin === origin && url.pathname === path && !url.username && !url.password &&
        url.searchParams.has("clientUUID") && url.searchParams.has("t")) return url.href;
  }
  // The site leaves the dialog in the DOM after dismissal. Clicking it
  // before the lesson has loaded, or repeatedly, can stall initialization.
  if (document.readyState !== "complete" || performance.now() < 2500) return null;
  for (const dialog of document.querySelectorAll(".el-message-box")) {
    if (dialog.getClientRects().length && !dialog.dataset.scutDismissed && dialog.innerText.includes("是否自动播放所有直播视频")) {
      const cancel = [...dialog.querySelectorAll("button")].find(b => b.innerText.trim() === "取消" && !b.disabled);
      if (cancel) {
        dialog.dataset.scutDismissed = "true";
        cancel.click();
      }
    }
  }
  return null;
}

export async function playerMedia(task, subId, tenantCode, mediaUrl, signal) {
  const { origin, courseId } = task;
  const page = new URL("/livingroom", origin);
  page.search = new URLSearchParams({
    course_id: courseId, sub_id: subId, tenant_code: String(tenantCode || 21),
  });
  const path = new URL(mediaUrl).pathname;
  for (let attempt = 0; attempt < 2; attempt++) {
    signal.throwIfAborted();
    const url = await waitForPlayer(page, courseId, subId, path, signal);
    if (url) return url;
  }
  throw new Error("两次打开课时页均未取得播放地址，请确认该课时能正常播放后重试");
}

async function waitForPlayer(page, courseId, subId, path, signal) {
  const tab = await chrome.tabs.create({ url: page.href, active: false });
  try {
    const deadline = Date.now() + 20000;
    while (Date.now() < deadline) {
      signal.throwIfAborted();
      const current = await chrome.tabs.get(tab.id);
      if (current.url === page.href && current.status !== "loading") {
        const [frame] = await chrome.scripting.executeScript({
          target: { tabId: tab.id }, injectImmediately: true, func: readPlayer, args: [page.origin, courseId, subId, path],
        });
        if (frame?.result) return frame.result;
      }
      await new Promise(resolve => setTimeout(resolve, 350));
    }
    return null;
  } finally {
    await chrome.tabs.remove(tab.id).catch(() => {});
  }
}
