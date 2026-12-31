from contextlib import nullcontext
import unittest
from unittest.mock import Mock, patch

from finished_video_manager import message_browser as browser
import test_dm_flow as flow


GROUP = [dict(account_id="11", handle="shop", conv_id=flow.CID, peer_handle="@buyer")]


class Recheck(unittest.TestCase):
    def test_wrong_login_stops_before_reading(self):
        for owner, handle in (("99", "shop"), ("11", "another")):
            engine, save = Mock(), Mock()
            box = (Mock(), Mock(), owner, handle)
            with self.subTest(owner=owner, handle=handle), \
                    patch.object(browser, "inbox", return_value=nullcontext(box)) as opened, \
                    patch.object(browser, "conversations") as scan:
                with self.assertRaises(ValueError):
                    browser.recheck(engine, GROUP, save, box)
                opened.assert_called_once_with(engine, allow_direct=True)
                scan.assert_not_called()
                save.assert_not_called()

    def test_unread_read_target_and_requests_before_close(self):
        from playwright.sync_api import sync_playwright
        doc = flow.LocalBrowser().request_doc() + """<script>
          const toggle=document.querySelector('input'), shortcut=folder.parentElement;
          const unread=row.cloneNode(true);
          unread.dataset.index='1';
          unread.querySelector('[data-conv-id]').dataset.convId='0:1:11:44';
          unread.querySelector('[data-conv-id]').setAttribute('aria-selected','false');
          row.after(unread);
          toggle.onchange=()=>{
            if(toggle.checked){row.remove();shortcut.remove()}
            else unread.before(shortcut,row);
          };
          function show(handle){
            document.querySelector('[data-e2e=chat-uniqueid]').innerText=handle;
            turns.replaceChildren(turns.firstElementChild.cloneNode(true));
          }
          unread.onclick=()=>show('@new');
          row.onclick=()=>show(row.querySelector('[data-conv-id]').dataset.convId.endsWith(':33')
                               ? '@guest' : '@buyer');
          folder.addEventListener('click',()=>unread.remove());
        </script>"""
        with sync_playwright() as pw:
            engine = pw.chromium.launch()
            context = engine.new_context(service_workers="block")
            studio = context.new_page()
            context.route("**/*", lambda route: route.fulfill(content_type="text/html", body=(
                '<iframe src="/messages"></iframe>' if route.request.url == browser.URL else doc)))
            chats = []
            with browser.inbox(engine) as active:
                def store(chat):
                    chats.append(chat)
                    if chat["peer_handle"] == "@guest":
                        active[1].evaluate("""()=>{
                          const reply=turns.firstElementChild.cloneNode(true);
                          reply.querySelector('p').textContent='Thanks';
                          turns.append(reply);
                        }""")

                with patch.object(browser, "inbox", wraps=browser.inbox) as opened:
                    self.assertEqual(browser.recheck(engine, GROUP, store, active), 0)
                    opened.assert_called_once_with(engine, allow_direct=True)
                self.assertCountEqual([c["peer_handle"] for c in chats[:-1]], ["@new", "@buyer", "@guest"])
                self.assertEqual(chats[-1]["peer_handle"], "@buyer")
                self.assertEqual(chats[-1]["messages"][-1]["content_text"], "Thanks")
                self.assertEqual(context.pages, [studio, active[0]])

                doc = flow.IDENTITY + flow.HTML.replace("@buyer", "@Buyer")
                save = Mock()
                with self.assertRaises(ValueError):
                    browser.recheck(engine, GROUP, save, active)
                save.assert_not_called()
                self.assertEqual(context.pages, [studio, active[0]])
            self.assertEqual(context.pages, [studio])
            engine.close()
