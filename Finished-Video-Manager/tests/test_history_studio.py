import unittest
from unittest.mock import Mock

from finished_video_manager.history_studio import parse_listing, verify_link


class HistoryStudioTest(unittest.TestCase):
    def setUp(self):
        self.profile = {"handle": "shop"}
        self.orders = [dict(field_name="play_count", order=2), dict(field_name="post_time", order=2)]
        self.response = Mock()
        self.response.request.post_data_json = dict(query=dict(sort_orders=self.orders), cursor=0)
        self.item = dict(item_id="123", item_type=1, visibility=1, desc="a", play_count="1001", comment_count="3")
        self.response.json.return_value = dict(item_list=[self.item], has_more=True)

    def test_exact_counts_and_unfiltered_positions(self):
        body = self.response.json.return_value
        body["item_list"].extend([dict(self.item, item_id="124", play_count="1000", comment_count="0"),
                                  dict(self.item, item_id="125", play_count="999")])
        rows, more = parse_listing(self.response, self.profile, 7)
        self.assertIs(more, True)
        self.assertEqual(rows[0], dict(id="123", views=1001, count=3, desc="a", private=False, photo=False,
                                      index=7, url="https://www.tiktok.com/@shop/video/123"))
        self.assertEqual([(r["views"], r["index"], r["count"]) for r in rows],
                         [(1001, 7, 3), (1000, 8, 0), (999, 9, 3)])
        self.orders[1]["order"] = 1  # Only the primary play_count sort controls eligibility.
        body.update(item_list=[dict(self.item, play_count="9007199254740993")], has_more=False)
        rows, more = parse_listing(self.response, self.profile, 0)
        self.assertIs(more, False)
        self.assertEqual(rows[0]["views"], 9007199254740993)

    def test_rejects_wrong_sort(self):
        for orders in ([], self.orders[::-1], [dict(self.orders[0], order=1), self.orders[1]]):
            self.response.request.post_data_json["query"]["sort_orders"] = orders
            with self.subTest(orders=orders), self.assertRaises(ValueError):
                parse_listing(self.response, self.profile, 0)

    def test_rejects_malformed_page_or_counts(self):
        for body in (None, dict(item_list=[None], has_more=False), {"item_list": [self.item]},
                     dict(item_list={}, has_more=False), dict(item_list=[self.item], has_more="false")):
            self.response.json.return_value = body
            with self.subTest(body=body), self.assertRaises(ValueError):
                parse_listing(self.response, self.profile, 0)
        for field, value in (("play_count", "1.1K"), ("play_count", 1000.5), ("comment_count", "-1"),
                             ("comment_count", True)):
            self.response.json.return_value = dict(item_list=[{**self.item, field: value}], has_more=False)
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                parse_listing(self.response, self.profile, 0)

    def test_link_must_match_exact_account_and_video(self):
        rows, _ = parse_listing(self.response, self.profile, 0)
        url = "https://www.tiktok.com/@shop/video/123"
        self.assertIsNone(verify_link(rows[0], url))
        for href in (url.replace("@shop", "@other"), url + "4", url.replace("https:", "http:"),
                     url.replace(".com/", ".com.example/"), url + "?x=1"):
            with self.subTest(href=href), self.assertRaises(ValueError):
                verify_link(rows[0], href)
