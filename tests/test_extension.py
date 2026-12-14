"""Offline popup regression tests. Run: uv run python -m unittest discover -s tests -v."""

import base64
from collections import Counter
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from urllib.parse import parse_qs, urlparse, urlencode
import zipfile

from playwright.sync_api import sync_playwright, expect


EXTENSION = Path(__file__).resolve().parents[1] / "extension"
ORIGIN = "https://video.jw.scut.edu.cn"
EXTERNAL_ORIGIN = "https://video-jw-443.webvpn.scut.edu.cn"
ITEMS = [{"BeginSec": 1, "EndSec": 3, "Text": "测试字幕"}]
NO_SUBTITLE = {"code": 10002, "msg": "未查询到语音数据", "total": 0, "list": []}


def lesson(sid, status="6", start="1700000000"):
    return {"sub_id": sid, "title": f"课时 {sid}", "status": status, "start_at": start}


class ExtensionBrowserCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.context = self.browser.new_context()
        self.page = self.context.new_page()
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.rows = [lesson("1")]
        self.subtitles = {}
        self.requests = []
        self.http_attempts = {}
        self.transient_failure = set()
        self.catalogue_body = None
        self.metadata_error = False
        self.course_title_body = {"code": 0, "data": [{"course_title": "测试课程"}]}
        self.origin = ORIGIN
        self.media = {}
        self.media_error = False
        self.range_media = False
        self.malformed_range = False
        self.media_requests = []
        self.media_request_paths = []
        self.media_modes = {}
        self.page.add_init_script("""(() => {
            window.downloads = [];
            window.openedTabs = [];
            window.downloadListeners = new Set();
            window.downloadStates = new Map();
            window.pageRequests = [];
            window.courseTab = {id: 7, url: `${location.origin}/livingroom?course_id=42&sub_id=1`};
            const nativeFetch = window.fetch.bind(window);
            window.fetch = (url, options) => {
                if (window.blockDirectRequests && !window.inPageRequest && String(url).includes('/courseapi/')) {
                    return Promise.reject(new TypeError('Failed to fetch'));
                }
                if (window.pauseMedia && String(url).includes('/media/')) {
                    return new Promise((resolve, reject) => options.signal.addEventListener('abort',
                        () => reject(new DOMException('Cancelled', 'AbortError')), {once: true}));
                }
                return nativeFetch(url, options);
            };
            window.chrome = {
                tabs: {query: async () => [window.courseTab], get: async () => window.courseTab,
                    create: async (options) => {
                        if (window.tabError) throw new Error('无法打开新标签页');
                        window.openedTabs.push(options); return {id: 8};
                    }},
                scripting: {executeScript: async ({target, func, args}) => {
                    if (target.tabId !== window.courseTab.id) throw new Error('Invalid tab');
                    window.pageRequests.push(args[0]);
                    window.inPageRequest = true;
                    try {
                        return [{result: await func(...args)}];
                    } finally {
                        window.inPageRequest = false;
                    }
                }},
                runtime: {getURL: (path) => `${location.origin}/${path}`},
                downloads: {
                  onChanged: {addListener: (listener) => window.downloadListeners.add(listener),
                    removeListener: (listener) => window.downloadListeners.delete(listener)},
                  search: ({id}, callback) => callback([{id, state: window.downloadStates.get(id) || 'complete'}]),
                  cancel: (id, callback) => {window.downloadStates.set(id, 'interrupted'); callback();},
                  download: async (options, callback) => {
                    if (window.downloadError) {
                        chrome.runtime.lastError = {message: '下载被阻止'};
                        callback();
                        delete chrome.runtime.lastError;
                        return;
                    }
                    const blob = await (await fetch(options.url)).blob();
                    const bytes = new Uint8Array(await blob.arrayBuffer());
                    let binary = '';
                    for (const byte of bytes) binary += String.fromCharCode(byte);
                    window.downloads.push({filename: options.filename, base64: btoa(binary)});
                    window.downloadStates.set(window.downloads.length, window.interruptDownload ? 'interrupted' : 'complete');
                    if (window.holdDownload) await new Promise((resolve) => {window.releaseDownload = resolve;});
                    callback(window.downloads.length);
                }}
            };
        })()""")
        for origin in (ORIGIN, EXTERNAL_ORIGIN):
            self.page.route(f"{origin}/**", self.route)

    def tearDown(self):
        self.context.close()
        self.assertEqual(self.errors, [])

    def route(self, route):
        url = urlparse(route.request.url)
        if url.path.startswith("/courseapi/"):
            if "catalogue" in url.path:
                body = self.catalogue_body or {"success": True, "result": {"code": 200, "data": self.rows}}
            elif "search-trans-result" in url.path:
                sid = parse_qs(url.query)["sub_id"][0]
                self.requests.append(sid)
                self.http_attempts[sid] = self.http_attempts.get(sid, 0) + 1
                if sid in self.transient_failure and self.http_attempts[sid] == 1:
                    route.fulfill(status=503, body="unavailable")
                    return
                body = self.subtitles.get(sid, {"code": 0, "list": [{"all_content": ITEMS}]})
            elif self.metadata_error:
                body = {"code": 5002, "msg": "未传入token"}
            elif "get-sub-info" in url.path:
                sid = parse_qs(url.query)["sub_id"][0]
                body = self.media.get(sid) or {"code": 0, "data": {"lecturer_name": "教师", "sub_title": "当前课时"}}
            else:
                body = self.course_title_body
            route.fulfill(json=body)
        elif url.path == '/play/replay.mp4':
            self.media_requests.append(route.request.headers.get('range'))
            if url.query == 'clientUUID=test&t=temporary':
                route.fulfill(path=Path(__file__).parent / 'fixtures/replay-aac.mp4', content_type='video/mp4')
            else:
                route.fulfill(status=500, body='unavailable')
        elif url.path.startswith('/media/'):
            range_header = route.request.headers.get('range')
            self.media_requests.append(range_header)
            self.media_request_paths.append(url.path)
            mode = self.media_modes.get(url.path)
            supports_range = mode == 'range' or (mode is None and self.range_media)
            if self.media_error or mode == 'error':
                route.fulfill(status=503, body='unavailable')
            elif supports_range and range_header:
                data = (Path(__file__).parent / 'fixtures/replay-aac.mp4').read_bytes()
                ranges = []
                for item in range_header.removeprefix('bytes=').split(','):
                    first, last = map(int, item.split('-'))
                    ranges.append((first, min(last + 1, len(data))))
                if self.malformed_range:
                    route.fulfill(status=206, body=data, content_type='video/mp4')
                elif len(ranges) == 1:
                    first, end = ranges[0]
                    route.fulfill(status=206, body=data[first:end], content_type='video/mp4',
                                  headers={'Content-Range': f'bytes {first}-{end - 1}/{len(data)}'})
                else:
                    body = b''.join(
                        f'\r\n--audio-test\r\nContent-Type: video/mp4\r\nContent-Range: bytes {first}-{end - 1}/{len(data)}\r\n\r\n'.encode() + data[first:end]
                        for first, end in ranges
                    ) + b'\r\n--audio-test--\r\n'
                    route.fulfill(status=206, body=body, content_type='multipart/byteranges; boundary="audio-test"')
            else:
                route.fulfill(path=Path(__file__).parent / 'fixtures/replay-aac.mp4', content_type='video/mp4')
        else:
            file = EXTENSION / url.path.lstrip('/')
            route.fulfill(path=file)

    def open_batch(self):
        self.page.goto(f"{self.origin}/popup.html")
        expect(self.page.locator("#lesson-count")).not_to_have_text("加载中...")
        self.page.locator('[data-tab="batch"]').click()

    def export(self):
        self.page.locator("#batch-download-btn").click()
        expect(self.page.locator("#status-batch")).not_to_have_class("status loading")
        expect(self.page.locator("#batch-download-btn")).to_be_enabled()

    def downloaded_zip(self):
        self.page.wait_for_function("window.downloads.length > 0")
        download = self.page.evaluate("window.downloads[0]")
        return zipfile.ZipFile(io.BytesIO(base64.b64decode(download["base64"])))


class PopupTests(ExtensionBrowserCase):
    def test_default_txt_only_applies_to_single_and_batch_downloads(self):
        self.open_batch()
        for prefix in ('', 'batch-'):
            expect(self.page.locator(f'#{prefix}fmt-srt')).not_to_be_checked()
            expect(self.page.locator(f'#{prefix}fmt-txt')).to_be_checked()
            expect(self.page.locator(f'#{prefix}fmt-json')).not_to_be_checked()
        self.page.locator('[data-tab="single"]').click()
        self.page.locator('#download-btn').click()
        expect(self.page.locator('#status-single')).to_have_text('已下载 1 条字幕')
        files = self.page.evaluate('window.downloads')
        self.assertEqual([item['filename'] for item in files], ['subtitle_1.txt'])
        self.assertEqual(base64.b64decode(files[0]['base64']).decode(), '测试字幕')
        self.page.locator('[data-tab="batch"]').click()
        self.export()
        self.page.wait_for_function('window.downloads.length === 2')
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(self.page.evaluate('window.downloads[1].base64')))) as archive:
            names = archive.namelist()
            self.assertEqual(len(names), 2)
            self.assertEqual(sum(name.endswith('.txt') for name in names), 1)
            self.assertIn('字幕导出结果.json', names)
            self.assertFalse(any(name.endswith('.srt') for name in names))

    def test_course_name_uses_current_lesson_when_title_request_fails(self):
        self.media['1'] = {'code': 0, 'data': {'course_title': '  当前课程  ', 'sub_title': '当前课时'}}
        self.course_title_body = {'code': 5002, 'msg': '未传入token'}
        self.open_batch()
        expect(self.page.locator('#course-name')).to_have_text('当前课程')
        expect(self.page.locator('#course-name')).to_have_attribute('title', '当前课程')
        self.export()
        self.assertEqual(self.page.evaluate('window.downloads[0].filename'), '当前课程.zip')
        with self.downloaded_zip() as archive:
            self.assertEqual(json.loads(archive.read('字幕导出结果.json'))['course_title'], '当前课程')

    def test_course_name_prefers_current_lesson_over_other_title(self):
        self.media['1'] = {'code': 0, 'data': {'course_title': '当前课程'}}
        self.course_title_body = {'code': 0, 'data': [{'course_title': '其他课程'}]}
        self.open_batch()
        expect(self.page.locator('#course-name')).to_have_text('当前课程')

    def test_course_name_falls_back_to_object_or_array_metadata(self):
        self.media['1'] = {'code': 0, 'data': {'course_title': '   '}}
        for body in (
            {'code': 0, 'data': {'course_title': '  备用课程  '}},
            {'code': 0, 'data': [{'course_title': '备用课程'}]},
            {'code': 0, 'result': {'code': 200, 'data': {'course_title': '备用课程'}}},
            {'code': 0, 'result': {'code': 200, 'data': [{'course_title': '备用课程'}]}},
        ):
            with self.subTest(body=body):
                self.course_title_body = body
                self.open_batch()
                expect(self.page.locator('#course-name')).to_have_text('备用课程')

    def test_only_past_replays_are_selected_and_missing_subtitles_are_reported(self):
        # Same distribution as the reported course: 4 with subtitles, 3 without,
        # 1 live, 2 without replay, 13 future. Numeric IDs also exercise normalization.
        self.rows = [lesson(i) for i in range(1, 8)]
        self.rows += [lesson("101", "1"), lesson("102", "5"), lesson("103", "3")]
        self.rows += [lesson(str(200 + i), "2", "4102444800") for i in range(13)]
        self.rows += [lesson("300", "6", "4102444800000"), lesson(1), lesson("../../escaped")]
        self.subtitles = {str(i): NO_SUBTITLE for i in range(5, 8)}
        self.open_batch()
        expect(self.page.locator(".lesson-check")).to_have_count(7)
        expect(self.page.locator(".lesson-check:checked")).to_have_count(7)
        expect(self.page.locator("#catalogue-note")).to_have_text("已识别 7 节课")
        self.page.locator('#batch-fmt-srt').check()
        self.export()
        self.assertEqual(self.requests, list(map(str, range(1, 8))))
        expect(self.page.locator("#catalogue-note")).to_have_text("已识别 7 节课 · 3 节异常")
        expect(self.page.locator("#status-batch")).to_have_text("完成：4 次回放已导出，3 次暂无字幕，0 次请求失败")
        expect(self.page.locator("#status-batch")).to_have_class("status warning")
        expect(self.page.locator("#batch-details-text")).to_contain_text("未查询到语音数据")
        with self.downloaded_zip() as archive:
            self.assertEqual(len(archive.namelist()), 9)  # 4 SRT, 4 TXT, 1 report
            report = json.loads(archive.read("字幕导出结果.json"))
            self.assertEqual([r["status"] for r in report["results"]], ["exported"] * 4 + ["no_subtitle"] * 3)
            self.assertEqual(report["excluded"], {"upcoming": 14, "live": 1, "unavailable": 2})
            srt = next(name for name in archive.namelist() if name.endswith(".srt"))
            self.assertIn("00:00:01,000 --> 00:00:03,000", archive.read(srt).decode())

    def test_all_missing_and_auth_errors_have_separate_reasons_and_downloadable_report(self):
        self.rows = [lesson("1"), lesson("2")]
        self.subtitles = {"1": NO_SUBTITLE, "2": {"code": 5002, "msg": "未传入token"}}
        self.open_batch()
        self.export()
        expect(self.page.locator("#status-batch")).to_contain_text("1 次暂无字幕，1 次请求失败")
        expect(self.page.locator("#batch-details-text")).to_contain_text("未传入token")
        self.assertEqual(self.page.evaluate("window.downloads.length"), 0)
        self.page.locator("#report-download-btn").click()
        self.page.wait_for_function("window.downloads.length === 1")
        download = self.page.evaluate("window.downloads[0]")
        report = json.loads(base64.b64decode(download["base64"]))
        self.assertEqual([r["status"] for r in report["results"]], ["no_subtitle", "error"])

    def test_catalogue_error_is_visible_and_disables_batch_download(self):
        self.catalogue_body = {"success": False, "result": {"code": 403, "msg": "请重新登录"}}
        self.open_batch()
        expect(self.page.locator("#status-batch")).to_have_text("请重新登录")
        expect(self.page.locator("#batch-download-btn")).to_be_disabled()
        expect(self.page.locator("#select-all")).not_to_be_checked()

    def test_download_failure_restores_controls_and_keeps_report(self):
        self.open_batch()
        self.page.evaluate("window.downloadError = true")
        self.export()
        expect(self.page.locator("#status-batch")).to_have_text("导出失败：浏览器未能创建下载任务：下载被阻止")
        expect(self.page.locator("#select-all")).to_be_enabled()
        expect(self.page.locator("#report-download-btn")).to_be_visible()
        self.page.evaluate("window.downloadError = false")
        self.export()
        expect(self.page.locator("#status-batch")).to_have_class("status success")

    def test_metadata_failure_does_not_block_export_and_transient_failure_is_retried(self):
        self.metadata_error = True
        self.transient_failure = {"1"}
        self.subtitles = {"1": {"code": 0, "data": {"result": {"list": [{"all_content": ITEMS}]}}}}
        self.open_batch()
        self.export()
        self.assertEqual(self.http_attempts["1"], 2)
        expect(self.page.locator("#status-batch")).to_have_text("完成：1 次回放已导出，0 次暂无字幕，0 次请求失败")
        expect(self.page.locator("#catalogue-note")).to_have_text("已识别 1 节课 · 0 节异常")
        with self.downloaded_zip() as archive:
            self.assertEqual(len(archive.namelist()), 2)
            self.assertFalse(any(name.endswith('.srt') for name in archive.namelist()))

    def test_select_all_and_partial_selection_only_export_selected_lessons(self):
        self.rows = [lesson("1"), lesson("2")]
        self.open_batch()
        self.page.locator('.lesson-check[data-sub-id="2"]').uncheck()
        self.assertTrue(self.page.locator("#select-all").evaluate("el => el.indeterminate"))
        expect(self.page.locator("#lesson-count")).to_have_text("已选 1 / 2 次回放")
        self.export()
        self.assertEqual(self.requests, ["1"])
        expect(self.page.locator("#catalogue-note")).to_have_text("已识别 2 节课")

    def test_no_past_replays_disables_selection(self):
        self.rows = [lesson("101", "2", "4102444800"), lesson("102", "5")]
        self.open_batch()
        expect(self.page.locator("#lesson-count")).to_have_text("当前没有可导出的回放")
        expect(self.page.locator("#batch-download-btn")).to_be_disabled()
        expect(self.page.locator("#select-all")).to_be_disabled()

    def test_webvpn_fallback_keeps_filtering_and_subtitle_report(self):
        self.origin = EXTERNAL_ORIGIN
        self.rows = [lesson("1"), lesson("2"), lesson("3", "2", "4102444800")]
        self.subtitles = {"2": NO_SUBTITLE}
        self.page.add_init_script("window.blockDirectRequests = true")
        self.open_batch()
        expect(self.page.locator("#site-name")).to_have_text("校外 WebVPN")
        expect(self.page.locator(".lesson-check")).to_have_count(2)
        self.export()
        self.assertEqual(self.requests, ["1", "2"])
        expect(self.page.locator("#catalogue-note")).to_have_text("已识别 2 节课 · 1 节异常")
        page_requests = self.page.evaluate("window.pageRequests")
        self.assertTrue(page_requests)
        self.assertTrue(all(urlparse(url).netloc == urlparse(EXTERNAL_ORIGIN).netloc for url in page_requests))
        with self.downloaded_zip() as archive:
            report = json.loads(archive.read("字幕导出结果.json"))
            self.assertEqual([r["status"] for r in report["results"]], ["exported", "no_subtitle"])

    def test_page_fallback_rejects_tab_switched_to_another_origin(self):
        self.open_batch()
        self.page.evaluate("""() => {
            window.blockDirectRequests = true;
            window.courseTab.url = 'https://example.com/livingroom?course_id=42&sub_id=1';
        }""")
        self.export()
        self.assertEqual(self.requests, [])
        self.assertEqual(self.page.evaluate("window.pageRequests"), [])
        expect(self.page.locator("#batch-details-text")).to_contain_text("课程标签页已经切换")

    def test_single_subtitle_formats_still_download(self):
        self.open_batch()
        self.page.locator('[data-tab="single"]').click()
        self.page.locator('#fmt-srt').check()
        self.page.locator('#fmt-json').check()
        self.page.locator('#download-btn').click()
        expect(self.page.locator('#status-single')).to_have_text('已下载 1 条字幕')
        files = self.page.evaluate('window.downloads')
        self.assertEqual([file['filename'] for file in files], ['subtitle_1.srt', 'subtitle_1.txt', 'subtitle_1.json'])
        self.assertEqual(json.loads(base64.b64decode(files[2]['base64'])), ITEMS)

    def test_audio_buttons_open_independent_page_for_current_and_selected_lessons(self):
        self.rows = [lesson('1'), lesson('2')]
        self.open_batch()
        self.page.locator('.lesson-check[data-sub-id="1"]').uncheck()
        self.page.locator('#batch-audio-btn').click()
        self.page.wait_for_function('window.openedTabs.length === 1')
        params = parse_qs(urlparse(self.page.evaluate('window.openedTabs[0].url')).query)
        self.assertEqual(params['sub_ids'], ['2'])
        self.assertEqual(params['origin'], [ORIGIN])
        self.assertEqual(params['course_title'], ['测试课程'])
        self.page.locator('[data-tab="single"]').click()
        self.page.locator('#audio-download-btn').click()
        self.page.wait_for_function('window.openedTabs.length === 2')
        self.assertEqual(self.requests, [])
        params = parse_qs(urlparse(self.page.evaluate('window.openedTabs[1].url')).query)
        self.assertEqual(params['sub_ids'], ['1'])

    def test_selected_audio_uses_select_all_and_downloads_available_replays(self):
        self.rows = [lesson('1'), lesson('2'), lesson('3', '2', '4102444800'),
                     lesson('4', '1'), lesson('5', '5'), lesson('6', '6', '4102444800'), lesson('1')]
        for sid in ('1', '2'):
            self.media[sid] = {'code': 0, 'data': {'sub_title': f'测试回放 {sid}',
                'content': {'save_playback': {'contents': f'{ORIGIN}/media/replay.mp4'}}}}
        self.open_batch()
        self.page.locator('.lesson-check[data-sub-id="2"]').uncheck()
        expect(self.page.locator('#batch-audio-btn')).to_have_text('下载已选课程音频（1 次）')
        self.page.locator('#select-all').check()
        expect(self.page.locator('#batch-audio-btn')).to_have_text('下载已选课程音频（2 次）')
        self.page.locator('#batch-audio-btn').click()
        self.page.wait_for_function('window.openedTabs.length === 1')
        target = self.page.evaluate('window.openedTabs[0].url')
        params = parse_qs(urlparse(target).query)
        self.assertEqual(params['sub_ids'], ['1,2'])
        expect(self.page.locator('.lesson-check[data-sub-id="2"]')).to_be_checked()
        self.assertEqual(self.requests, [])
        self.page.goto(target)
        expect(self.page.locator('#audio-summary')).to_have_text('完成：2 次音频已保存，0 次失败，0 次未完成')
        downloads = self.page.evaluate('window.downloads')
        self.assertEqual(len(downloads), 2)
        self.assertEqual(len({item['filename'] for item in downloads}), 2)
        self.assertTrue(all(item['filename'].endswith('.m4a') for item in downloads))
        folders = {item['filename'].split('/')[0] for item in downloads}
        self.assertEqual(len(folders), 1)
        self.assertRegex(folders.pop(), r'^audio_测试课程_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$')

    def test_audio_selection_supports_select_all_and_clear_all(self):
        self.rows = [lesson('1'), lesson('2')]
        self.open_batch()
        expect(self.page.locator('#all-audio-btn')).to_have_count(0)
        expect(self.page.locator('#batch-audio-btn')).to_have_text('下载已选课程音频（2 次）')
        self.page.locator('#select-all').uncheck()
        expect(self.page.locator('#batch-audio-btn')).to_have_text('下载已选课程音频（0 次）')
        expect(self.page.locator('#batch-audio-btn')).to_be_disabled()
        self.page.locator('.lesson-check[data-sub-id="1"]').check()
        expect(self.page.locator('#batch-audio-btn')).to_have_text('下载已选课程音频（1 次）')
        expect(self.page.locator('#batch-audio-btn')).to_be_enabled()

    def test_missing_audio_button_only_selects_no_subtitle_not_errors(self):
        self.rows = [lesson('1'), lesson('2'), lesson('3')]
        self.subtitles = {'2': NO_SUBTITLE, '3': {'code': 5002, 'msg': '未传入token'}}
        self.open_batch()
        self.export()
        self.page.locator('#missing-audio-btn').click()
        self.page.wait_for_function('window.openedTabs.length === 1')
        params = parse_qs(urlparse(self.page.evaluate('window.openedTabs[0].url')).query)
        self.assertEqual(params['sub_ids'], ['2'])
        with self.downloaded_zip() as archive:
            self.assertEqual(json.loads(archive.read('字幕导出结果.json'))['results'][0]['status'], 'exported')

    def test_audio_open_failure_does_not_prevent_subtitle_download(self):
        self.open_batch()
        self.page.locator('[data-tab="single"]').click()
        self.page.evaluate('window.tabError = true')
        self.page.locator('#audio-download-btn').click()
        expect(self.page.locator('#status-single')).to_contain_text('无法打开音频下载')
        self.page.locator('#download-btn').click()
        expect(self.page.locator('#status-single')).to_have_text('已下载 1 条字幕')
        self.assertEqual(self.page.evaluate('window.downloads.length'), 1)

    def test_audio_controls_cannot_interrupt_subtitle_zip(self):
        self.open_batch()
        self.page.evaluate('window.holdDownload = true')
        self.page.locator('#batch-download-btn').click()
        self.page.wait_for_function('typeof window.releaseDownload === "function"')
        expect(self.page.locator('#batch-audio-btn')).to_be_disabled()
        expect(self.page.locator('#audio-download-btn')).to_be_disabled()
        self.page.evaluate('window.releaseDownload()')
        expect(self.page.locator('#status-batch')).to_have_class('status success')
        expect(self.page.locator('#batch-audio-btn')).to_be_enabled()


class AudioPageTests(ExtensionBrowserCase):
    def setUp(self):
        super().setUp()
        self.media['1'] = self.audio_info()

    def audio_info(self):
        return {'code': 0, 'data': {'sub_title': '测试回放', 'sub_status': '6', 'is_m3u8': 'no',
                'content': {'save_playback': {'contents': f'{ORIGIN}/media/replay.mp4'}}}}

    def open_audio(self, ids='1', course_title=None):
        params = {'origin': self.origin, 'course_id': '42', 'sub_ids': ids, 'tab_id': '7'}
        if course_title is not None:
            params['course_title'] = course_title
        query = urlencode(params)
        self.page.goto(f'{self.origin}/audio.html?{query}')

    def wait_complete(self, count=1):
        expect(self.page.locator('#audio-summary')).to_contain_text(f'{count} 次音频已保存')
        expect(self.page.locator('#cancel-audio')).to_be_disabled()

    def test_real_mp4_is_remuxed_to_audio_and_report_matches_saved_file(self):
        self.open_audio()
        self.wait_complete()
        download = self.page.evaluate('window.downloads[0]')
        self.assertTrue(download['filename'].endswith('.m4a'))
        self.assertRegex(download['filename'].split('/')[0], r'^audio_42_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$')
        content = base64.b64decode(download['base64'])
        self.assertGreater(len(content), 0)
        if shutil.which('ffprobe'):
            with tempfile.TemporaryDirectory() as temp:
                output = Path(temp) / 'audio.m4a'
                output.write_bytes(content)
                info = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries',
                    'stream=codec_type,codec_name:format=duration', '-of', 'json', str(output)]))
                self.assertEqual([(track['codec_type'], track['codec_name']) for track in info['streams']], [('audio', 'aac')])
                self.assertAlmostEqual(float(info['format']['duration']), 2.021333, places=3)
                if shutil.which('ffmpeg'):
                    def packets(path):
                        return subprocess.check_output(['ffmpeg', '-v', 'error', '-i', str(path),
                            '-map', '0:a:0', '-c', 'copy', '-f', 'data', '-'])
                    self.assertEqual(packets(output), packets(Path(__file__).parent / 'fixtures/replay-aac.mp4'))
        self.page.locator('#audio-report-btn').click()
        self.page.wait_for_function('window.downloads.length === 2')
        report = json.loads(base64.b64decode(self.page.evaluate('window.downloads[1].base64')))
        self.assertEqual(report['items'][0]['size_bytes'], len(content))
        self.assertEqual(report['items'][0]['status'], 'downloaded')
        self.assertEqual(report['items'][0]['audio_file'], download['filename'])
        self.assertEqual(report['items'][0]['download_method'], 'full')
        self.assertEqual(report['items'][0]['transferred_bytes'], (Path(__file__).parent / 'fixtures/replay-aac.mp4').stat().st_size)
        self.assertEqual(self.media_requests, ['bytes=0-65535', None])
        self.assertEqual(self.page.evaluate('window.downloads[1].filename'),
                         f"{download['filename'].split('/')[0]}/媒体地址.json")
        self.assertEqual(self.page.evaluate('window.downloadListeners.size'), 0)
        self.assertEqual(self.requests, [])

    def test_partial_failure_and_retry_keep_successful_download(self):
        self.page.clock.set_fixed_time(1793427600000)
        self.media['1'] = {'code': 10002, 'msg': '没有回放'}
        self.media['2'] = self.audio_info()
        self.media['2']['data']['course_title'] = '数字系统设计'
        self.open_audio('1,2')
        self.wait_complete()
        expect(self.page.locator('#audio-summary')).to_contain_text('1 次失败')
        folder = self.page.evaluate('window.downloads[0].filename').split('/')[0]
        self.assertTrue(folder.startswith('audio_数字系统设计_'))
        self.page.clock.set_fixed_time(1793514000000)
        self.media['1'] = self.audio_info()
        self.media['1']['data']['course_title'] = '不同的标题'
        self.page.locator('#retry-audio').click()
        self.wait_complete(2)
        self.assertEqual(self.page.evaluate('window.downloads.length'), 2)
        self.assertEqual(self.page.evaluate('window.downloads[1].filename').split('/')[0], folder)
        expect(self.page.locator('#retry-audio')).to_be_disabled()
        self.page.locator('#audio-report-btn').click()
        self.page.wait_for_function('window.downloads.length === 3')
        self.assertEqual(self.page.evaluate('window.downloads[2].filename'), f'{folder}/媒体地址.json')

    def test_passed_course_name_is_kept_when_metadata_has_another_name(self):
        self.media['1']['data']['course_title'] = '备用名称'
        self.open_audio(course_title=' 数字系统设计 ')
        self.wait_complete()
        folder = self.page.evaluate('window.downloads[0].filename').split('/')[0]
        self.assertRegex(folder, r'^audio_数字系统设计_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$')

    def test_mixed_batch_retry_preserves_completed_files_methods_and_folder(self):
        self.page.clock.set_fixed_time(1793427600000)
        paths = [f'/media/replay-{sid}.mp4' for sid in ('1', '2', '3')]
        for sid, path in zip(('1', '2', '3'), paths):
            self.media[sid] = self.audio_info()
            self.media[sid]['data']['content']['save_playback']['contents'] = f'{ORIGIN}{path}'
        self.media_modes = dict(zip(paths, ('range', 'full', 'error')))
        self.open_audio('1,2,3', course_title='测试课程')
        self.wait_complete(2)
        expect(self.page.locator('#audio-summary')).to_contain_text('1 次失败')
        self.assertEqual(self.page.evaluate('window.downloads.length'), 2)
        self.page.locator('#audio-report-btn').click()
        self.page.wait_for_function('window.downloads.length === 3')
        first_report = json.loads(base64.b64decode(self.page.evaluate('window.downloads[2].base64')))
        self.assertEqual([item['status'] for item in first_report['results']], ['downloaded', 'downloaded', 'error'])
        self.assertEqual([item['download_method'] for item in first_report['items']], ['ranges', 'full'])
        self.assertEqual([item['media_requests'] for item in first_report['items']], [1, 2])
        self.assertNotIn('fallback_reason', first_report['items'][0])
        self.assertIn('fallback_reason', first_report['items'][1])
        folder = first_report['items'][0]['audio_file'].split('/')[0]
        self.assertTrue(folder.startswith('audio_测试课程_'))

        before = Counter(self.media_request_paths)
        self.page.clock.set_fixed_time(1793514000000)
        self.media_modes[paths[2]] = 'range'
        self.page.locator('#retry-audio').click()
        self.wait_complete(3)
        expect(self.page.locator('#retry-audio')).to_be_disabled()
        self.assertEqual(self.page.evaluate('window.downloads.length'), 4)
        after = Counter(self.media_request_paths)
        self.assertEqual([after[path] for path in paths], [before[paths[0]], before[paths[1]], before[paths[2]] + 1])
        self.page.locator('#audio-report-btn').click()
        self.page.wait_for_function('window.downloads.length === 5')
        final_report = json.loads(base64.b64decode(self.page.evaluate('window.downloads[4].base64')))
        self.assertEqual([item['status'] for item in final_report['results']], ['downloaded'] * 3)
        self.assertEqual([item['download_method'] for item in final_report['items']], ['ranges', 'full', 'ranges'])
        self.assertEqual(final_report['items'][:2], first_report['items'])
        self.assertTrue(all(item['audio_file'].split('/')[0] == folder for item in final_report['items']))
        files = self.page.evaluate('window.downloads')
        self.assertTrue(all(item['filename'].split('/')[0] == folder for item in files))
        self.assertEqual([item['filename'] for item in files if item['filename'].endswith('.m4a')],
                         [item['audio_file'] for item in final_report['items']])
        self.assertEqual(self.page.evaluate('window.downloadListeners.size'), 0)

    def test_selective_download_works_in_browser_and_records_transfer_method(self):
        self.range_media = True
        self.open_audio()
        self.wait_complete()
        self.assertEqual(self.media_requests, ['bytes=0-65535'])
        self.page.locator('#audio-report-btn').click()
        self.page.wait_for_function('window.downloads.length === 2')
        report = json.loads(base64.b64decode(self.page.evaluate('window.downloads[1].base64')))
        item = report['items'][0]
        self.assertEqual(item['download_method'], 'ranges')
        self.assertEqual(item['media_requests'], 1)
        self.assertEqual(item['transferred_bytes'], (Path(__file__).parent / 'fixtures/replay-aac.mp4').stat().st_size)
        self.assertNotIn('fallback_reason', item)

    def test_portable_module_extracts_multipart_audio_without_node_globals(self):
        self.range_media = True
        self.page.goto(f'{self.origin}/popup.html')
        result = self.page.evaluate('''async () => {
            const {inspectAudio, downloadIndexedAudio} = await import('/mp4-audio-range.mjs');
            const index = await inspectAudio(location.origin + '/media/replay.mp4', {chunkSize: 256});
            const {blob, summary} = await downloadIndexedAudio(index, {batchSize: 8});
            return {size: blob.size, codec: summary.codec, nodeBuffer: typeof Buffer};
        }''')
        self.assertEqual(result['nodeBuffer'], 'undefined')
        self.assertEqual(result['codec'], 'mp4a.40.2')
        self.assertGreater(result['size'], 0)
        self.assertTrue(any(',' in header for header in self.media_requests))

    def prepare_player(self, ready=True):
        self.media['1']['data']['content']['save_playback']['contents'] = f'{ORIGIN}/play/replay.mp4'
        self.page.route(f'{ORIGIN}/livingroom?*', lambda route: route.fulfill(
            content_type='text/html', body="""
                <video preload="none" src="/play/other.mp4?clientUUID=test&amp;t=wrong"></video>
                <div class="el-message-box">是否自动播放所有直播视频?
                <button onclick="document.querySelector('#player').src='/play/replay.mp4?clientUUID=test&amp;t=temporary'">取消</button></div>
                <video id="player" preload="none"></video>
            """ if ready else '<p>Loading</p>'))
        self.page.add_init_script("""document.addEventListener('DOMContentLoaded', () => {
            let frame;
            chrome.tabs.create = async options => {
                window.openedTabs.push(options);
                frame = document.createElement('iframe');
                const loaded = new Promise(resolve => frame.onload = resolve);
                frame.src = options.url;
                document.body.append(frame);
                await loaded;
                return {id: 8};
            };
            chrome.tabs.get = async id => ({id, url: frame.src});
            chrome.tabs.remove = async id => {window.closedTab = id; frame.remove()};
            chrome.scripting.executeScript = async ({func, args}) => {
                const read = frame.contentWindow.eval('(' + func.toString() + ')');
                return [{result: read(...args)}];
            };
        })""")

    def test_player_retry_after_initial_500_keeps_temporary_url_out_of_report(self):
        self.prepare_player()
        self.open_audio()
        self.wait_complete()
        self.assertEqual(self.media_requests, ['bytes=0-65535', None])
        self.assertEqual(self.page.evaluate('window.closedTab'), 8)
        self.assertEqual(self.page.evaluate('window.openedTabs'), [{
            'active': False, 'url': f'{ORIGIN}/livingroom?course_id=42&sub_id=1&tenant_code=21'}])
        self.page.locator('#audio-report-btn').click()
        self.page.wait_for_function('window.downloads.length === 2')
        report = base64.b64decode(self.page.evaluate('window.downloads[1].base64'))
        self.assertNotIn(b'clientUUID', report)
        item = json.loads(report)['items'][0]
        self.assertEqual(item['download_method'], 'full')
        self.assertEqual(item['media_requests'], 2)
        self.assertIn('HTTP 500', item['fallback_reason'])

    def test_cancel_waiting_for_player_closes_background_tab(self):
        self.prepare_player(ready=False)
        self.open_audio()
        self.page.wait_for_function('window.openedTabs.length === 1')
        self.page.locator('#cancel-audio').click()
        expect(self.page.locator('#audio-summary')).to_contain_text('已取消')
        self.assertEqual(self.page.evaluate('window.closedTab'), 8)
        self.assertEqual(self.media_requests, ['bytes=0-65535'])

    def test_invalid_range_response_automatically_uses_full_download(self):
        self.range_media = True
        self.malformed_range = True
        self.open_audio()
        self.wait_complete()
        self.assertEqual(self.media_requests, ['bytes=0-65535', None])

    def test_webvpn_selective_download_keeps_the_external_media_origin(self):
        self.origin = EXTERNAL_ORIGIN
        self.range_media = True
        self.open_audio()
        self.wait_complete()
        self.assertEqual(self.media_requests, ['bytes=0-65535'])

    def test_media_http_failure_and_download_interruption_are_reported(self):
        self.media_error = True
        self.open_audio()
        expect(self.page.locator('#audio-summary')).to_contain_text('1 次失败')
        expect(self.page.locator('.audio-state')).to_contain_text('HTTP 503')
        self.media_error = False
        self.page.evaluate('window.downloadError = true')
        self.page.locator('#retry-audio').click()
        expect(self.page.locator('.audio-state')).to_contain_text('浏览器未能创建下载任务')
        self.page.evaluate('window.downloadError = false')
        self.page.evaluate('window.interruptDownload = true')
        self.page.locator('#retry-audio').click()
        expect(self.page.locator('.audio-state')).to_contain_text('文件保存失败')
        self.assertEqual(self.page.evaluate('window.downloadListeners.size'), 0)

    def test_cancel_and_retry_release_network_task(self):
        self.page.add_init_script('window.pauseMedia = true')
        self.open_audio()
        expect(self.page.locator('.audio-state')).to_contain_text('正在读取回放')
        self.page.locator('#cancel-audio').click()
        expect(self.page.locator('#audio-summary')).to_contain_text('已取消')
        self.assertEqual(self.page.evaluate('window.downloads.length'), 0)
        self.page.evaluate('window.pauseMedia = false')
        self.page.locator('#retry-audio').click()
        self.wait_complete()

    def test_webvpn_fallback_and_media_origin_remain_external(self):
        self.origin = EXTERNAL_ORIGIN
        self.page.add_init_script('window.blockDirectRequests = true')
        self.open_audio()
        self.wait_complete()
        requests = self.page.evaluate('window.pageRequests')
        self.assertTrue(requests)
        self.assertTrue(all(urlparse(url).netloc == urlparse(EXTERNAL_ORIGIN).netloc for url in requests))

    def test_invalid_task_and_hls_fail_without_saving_video(self):
        self.page.goto(f'{ORIGIN}/audio.html?origin=https://example.com&course_id=42&sub_ids=1&tab_id=7')
        expect(self.page.locator('#audio-summary')).to_have_class('status error')
        self.media['1']['data']['is_m3u8'] = 'yes'
        self.open_audio()
        expect(self.page.locator('.audio-state')).to_contain_text('HLS')
        self.assertEqual(self.page.evaluate('window.downloads.length'), 0)


if __name__ == "__main__":
    unittest.main()
