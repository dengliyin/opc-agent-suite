import re
import unittest

from finished_video_manager.web import HTML


class VideoPreviewLayoutTest(unittest.TestCase):
    def test_portrait_preview_preserves_the_entire_frame(self) -> None:
        styles = HTML.split("<style>", 1)[1].split("</style>", 1)[0]
        rule = re.search(r"(?:^|\})\s*video\s*\{([^{}]*)\}", styles)
        self.assertIsNotNone(rule)
        declarations = dict(
            part.strip().split(":", 1)
            for part in rule.group(1).split(";") if ":" in part
        )
        self.assertEqual(declarations["aspect-ratio"].strip(), "9/16")
        self.assertEqual(declarations["object-fit"].strip(), "contain")


if __name__ == "__main__":
    unittest.main()
