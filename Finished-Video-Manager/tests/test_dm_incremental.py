from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from finished_video_manager import message_browser as browser, messages as dm
import test_dm_flow as flow


class Incremental(unittest.TestCase):
    def test_only_skip_confirmed_historical_rows(self):
        def day(n):
            return datetime(2025, 3, n, 12, tzinfo=timezone.utc)

        prior = dict(last_msg_at=day(4).timestamp(), checked_at=day(8).timestamp(),
                     last_msg_type="text", last_msg_preview="Hi", needs_sync=0)

        def matches(row=prior, label="3/4/2025", text="Hi", first_day=False):
            return browser.unchanged_row(row, label, text, timezone.utc, first_day, day(9).date())

        self.assertTrue(matches())
        self.assertTrue(matches(label="04/03/2025", first_day=True))
        self.assertFalse(matches(label="04/03/2025"))
        self.assertFalse(matches(None))
        self.assertFalse(matches(label=None))
        self.assertFalse(matches(text="New message"))
        self.assertFalse(matches(dict(prior, needs_sync=2)))
        self.assertFalse(matches(dict(prior, checked_at=day(4).timestamp())))
        self.assertFalse(matches(dict(prior, last_msg_at=day(9).timestamp()), label="3/9/2025"))
        self.assertTrue(matches(dict(prior, last_msg_type="unsupported", last_msg_preview="[This message isn’t supported]"),
                                text="This message isn't supported"))

    def test_direct_scan_skips_old_peer_rows_with_zero_checkpoint_but_checks_requests(self):
        from playwright.sync_api import sync_playwright
        profile = dict(flow.PROFILE, name="MY-shop-A-main-shop")
        doc = flow.LocalBrowser().request_doc() + """<script>
          document.documentElement.lang='en';
          document.querySelector('input').remove();
          const old=row.querySelector('[data-conv-id]');
          old.insertAdjacentHTML('beforeend','<p>Harga?</p><span>3/23/2025</span>');
          const rows=[row];
          for (let i=23;i<33;i++){
            const dup=row.cloneNode(true);
            dup.dataset.index=String(i);
            dup.querySelector('[data-conv-id]').dataset.convId='0:1:11:'+i;
            row.after(dup); rows.push(dup);
          }
          for (const r of rows) r.onclick=()=>changed(r.querySelector('[data-conv-id]').dataset.convId);
          folder.addEventListener('click',()=>{
            rows.slice(1).forEach(e=>e.remove());
            document.querySelector('[data-e2e=dm-new-time-separator]').innerText='July 26, 2025 18:42';
          });
        </script>"""
        stamp = int(datetime(2025, 3, 23, 4, tzinfo=timezone.utc).timestamp())
        with sync_playwright() as pw, tempfile.TemporaryDirectory() as tmp:
            engine = pw.chromium.launch()
            context = engine.new_context(timezone_id="Asia/Kuala_Lumpur", service_workers="block")
            clicks = []
            context.expose_function("changed", lambda cid: clicks.append(cid))

            def respond(route):
                if route.request.url == browser.URL:
                    route.fulfill(content_type="text/html", body="<script>onload=()=>location.replace('/messages')</script>")
                else:
                    route.fulfill(content_type="text/html", body=doc)

            context.route("**/*", respond)
            path = Path(tmp) / "tmp.sqlite"
            dm.bind(path, profile, "11", "shop")
            for i in range(22, 33):
                row = dict(sender="peer", msg_type="text", content_text="Harga?", media_ref="",
                           msg_hash=str(i), sent_at=stamp)
                dm.save(path, "11", "shop", dict(peer_name="Buyer", peer_handle=f"@test{i}",
                                                 conv_id=f"0:1:11:{i}", messages=[row]))
            self.assertEqual(dm.history(path)["accounts"][0]["checkpoint"], 0)
            result = browser.collect(engine, path, profile, False, scheduled=True)
            self.assertTrue(result["complete"], result)
            self.assertEqual((result["unchanged"], result["received"], result["requests"]), (11, 1, 1))
            self.assertEqual(clicks, ["0:1:11:33"])
            self.assertEqual(len(dm.history(path)["threads"]), 12)
            self.assertFalse(context.pages)
            engine.close()

    def test_unrecognized_empty_unread_view_restores_list_without_opening_old_rows(self):
        from playwright.sync_api import sync_playwright
        doc = flow.IDENTITY + flow.HTML + """<script>
          const row=document.querySelector('[data-conv-id]'), input=document.querySelector('input');
          const pane=row.parentElement;
          row.insertAdjacentHTML('beforeend','<p>Harga?</p><span>3/23/2025</span>');
          input.onchange=()=>input.checked ? row.remove() : pane.append(row);
          row.onclick=()=>clicked();
        </script>"""
        with sync_playwright() as pw, tempfile.TemporaryDirectory() as tmp:
            engine = pw.chromium.launch()
            context = engine.new_context(timezone_id="UTC", service_workers="block")
            clicks = []
            context.expose_function("clicked", lambda: clicks.append(True))
            context.route("**/*", lambda route: route.fulfill(content_type="text/html", body=(
                '<iframe src="/messages"></iframe>' if route.request.url == browser.URL else doc)))
            path = Path(tmp) / "tmp.sqlite"
            dm.bind(path, flow.PROFILE, "11", "shop")
            row = dict(sender="peer", msg_type="text", content_text="Harga?", media_ref="", msg_hash="1",
                       sent_at=int(datetime(2025, 3, 23, 4, tzinfo=timezone.utc).timestamp()))
            dm.save(path, "11", "shop", dict(peer_name="Buyer", peer_handle="@buyer", conv_id=flow.CID, messages=[row]))
            result = browser.collect(engine, path, flow.PROFILE, False)
            self.assertTrue(result["complete"] and result["unread_fallback"], result)
            self.assertEqual((clicks, result["unchanged"], result["received"]), ([], 1, 0))
            full = browser.collect(engine, path, flow.PROFILE, True)
            self.assertEqual((clicks, full["unchanged"], full["received"]), ([True], 0, 1))
            engine.close()
