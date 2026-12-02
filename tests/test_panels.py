import unittest
import base64

from bowxt.panels import validate_panel_document


class PanelProtocolTests(unittest.TestCase):
    def test_tree_protocol_normalizes_supported_fields(self):
        value = validate_panel_document({
            "version": 1,
            "type": "tree",
            "empty_text": "暂无",
            "nodes": [{
                "id": "group:1",
                "label": "群聊",
                "meta": "1 个会话",
                "expanded": True,
                "children": [{"label": "消息", "value": "你好", "tone": "info"}],
            }],
        })
        self.assertEqual(value["nodes"][0]["children"][0]["value"], "你好")

    def test_tree_protocol_rejects_executable_or_unknown_content(self):
        with self.assertRaisesRegex(ValueError, "accept only"):
            validate_panel_document({
                "version": 1,
                "type": "tree",
                "nodes": [{"label": "x", "html": "<script>alert(1)</script>"}],
            })

    def test_tree_protocol_accepts_only_bounded_inline_png_images(self):
        png = b"\x89PNG\r\n\x1a\n" + b"test"
        data_url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        value = validate_panel_document({
            "version": 1,
            "type": "tree",
            "nodes": [{"label": "扫码", "image": {"data_url": data_url, "alt": "二维码"}}],
        })
        self.assertEqual(value["nodes"][0]["image"]["data_url"], data_url)
        with self.assertRaisesRegex(ValueError, "inline PNG"):
            validate_panel_document({
                "version": 1,
                "type": "tree",
                "nodes": [{"label": "远程图片", "image": {"data_url": "https://example.com/x.png"}}],
            })


if __name__ == "__main__":
    unittest.main()
