// Runs in the isolated world of a temporary course tab.
function readPlayer(origin, courseId, subId, path) {
  const page = new URL(location.href);
  if (page.origin !== origin || page.pathname !== "/livingroom" ||
      page.searchParams.get("course_id") !== courseId || page.searchParams.get("sub_id") !== subId) return null;

  // This prompt blocks creation of the video element. Decline autoplay only in this tab.
  for (const dialog of document.querySelectorAll(".el-message-box")) {
    if (dialog.innerText.includes("是否自动播放所有直播视频")) {
      [...dialog.querySelectorAll("button")].find(b => b.innerText.trim() === "取消")?.click();
    }
  }
  for (const video of document.querySelectorAll("video")) {
    const src = video.currentSrc || video.src;
    if (!src) continue;
    const url = new URL(src);
    if (url.origin === origin && url.pathname === path && !url.username && !url.password &&
        url.searchParams.has("clientUUID") && url.searchParams.has("t")) return url.href;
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
  signal.throwIfAborted();
  const tab = await chrome.tabs.create({ url: page.href, active: false });
  try {
    const deadline = Date.now() + 20000;
    while (Date.now() < deadline) {
      signal.throwIfAborted();
      const current = await chrome.tabs.get(tab.id);
      if (current.url === page.href) {
        const [frame] = await chrome.scripting.executeScript({
          target: { tabId: tab.id }, injectImmediately: true, func: readPlayer, args: [origin, courseId, subId, path],
        });
        if (frame?.result) return frame.result;
      }
      await new Promise(resolve => setTimeout(resolve, 350));
    }
    throw new Error("回放地址返回 HTTP 500，未能取得临时播放地址，请确认该课时能正常播放后重试");
  } finally {
    await chrome.tabs.remove(tab.id).catch(() => {});
  }
}
