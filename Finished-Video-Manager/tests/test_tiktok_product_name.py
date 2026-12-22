from unittest.mock import patch

import test_tiktok_editor_onboarding_browser as browser_fixture
from finished_video_manager import web


class TikTokProductNameTest(browser_fixture.OfflineChromiumTestCase):
    def load(self, label="Nama produk", add="Tambah"):
        self.page.set_content(f"""
            <script>window.clicks = []</script>
            <div data-e2e="anchor_container"></div>
            <div role="dialog" aria-label="Tambah tautan">
              <button class="TUXButton--primary" onclick="clicks.push('next')">Berikutnya</button>
            </div>
            <div role="dialog" id="product" aria-label="Tambah tautan produk">
              <label for="alias">{label}</label>
              <input id="alias" type="text" placeholder="{label}" value="【500ML HEMAT】Cat Rambut Bubble">
              <button onclick="clicks.push('cancel')">Batal</button>
              <button id="add" onclick="clicks.push('add');
                  document.querySelector('[data-e2e]').textContent=document.querySelector('#alias').value;
                  this.parentElement.remove()">{add}</button>
            </div>
            <input class="TUXTextInputCore-input" value="unrelated">
            <button class="TUXButton--primary" onclick="clicks.push('post')">Posting</button>
        """)

    def test_waits_for_editable_alias_then_uses_only_its_own_add_button(self):
        for label, add in (("Nama produk", "Tambah"), ("Nama produk", "Tambahkan"),
                           ("Product name", "Add"), ("Pangalan ng produkto", "Idagdag")):
            with self.subTest(label=label, add=add):
                self.load(label, add)
                self.page.evaluate("""() => {
                    const alias = document.querySelector('#alias');
                    alias.disabled = true;
                    setTimeout(() => alias.disabled = false, 100);
                }""")
                web.confirm_tiktok_product_name(self.page, "500ML Shampoo Pewarna")
                self.assertEqual(self.page.locator("[data-e2e]").inner_text(), "500ML Shampoo Pewarna")
                self.assertEqual(self.page.locator(".TUXTextInputCore-input").input_value(), "unrelated")
                self.assertEqual(self.page.evaluate("clicks"), ["add"])

    def test_missing_field_or_add_button_does_not_fall_back_to_other_primary_buttons(self):
        for missing in ("#alias", "#add"):
            with self.subTest(missing=missing):
                self.load()
                self.page.locator(missing).evaluate("e => e.remove()")
                with patch.object(web, "TIKTOK_PRODUCT_NAME_TIMEOUT_MS", 250):
                    with self.assertRaisesRegex(RuntimeError, "商品名称"):
                        web.confirm_tiktok_product_name(self.page, "500ML Shampoo Pewarna")
                self.assertEqual(self.page.evaluate("clicks"), [])
                self.assertEqual(self.page.locator(".TUXTextInputCore-input").input_value(), "unrelated")
