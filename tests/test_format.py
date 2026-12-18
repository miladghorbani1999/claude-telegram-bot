import unittest
import xml.etree.ElementTree as ET

from claude_tg_bot.bot_format import plain_chunks, telegram_html


class TelegramFormatTests(unittest.TestCase):
    def test_supported_markdown_and_escaping(self):
        text = "# A < B & C\n**bold** and `a>b`\n```python\nprint('<&>')\n```\n<tag>"
        [(rendered, plain)] = list(telegram_html(text))
        self.assertIn("<b>A &lt; B &amp; C</b>", rendered)
        self.assertIn("<b>bold</b> and <code>a&gt;b</code>", rendered)
        self.assertIn("<pre><code>print('&lt;&amp;&gt;')\n</code></pre>", rendered)
        self.assertTrue(rendered.endswith("&lt;tag&gt;"))
        self.assertIn("A < B & C", plain)
        self.assertNotIn("```", plain)

    def test_code_does_not_parse_inline_markdown(self):
        [(rendered, _)] = list(telegram_html("`**literal**` and **`<abc>`**"))
        self.assertEqual(rendered, "<code>**literal**</code> and <b><code>&lt;abc&gt;</code></b>")

    def test_long_fence_is_closed_and_reopened(self):
        code = "&<🚀>**x**\n" * 100
        chunks = list(telegram_html(f"```\n{code}```", limit=90))
        self.assertGreater(len(chunks), 2)
        self.assertEqual("".join(plain for _, plain in chunks), code)
        for rendered, plain in chunks:
            self.assertTrue(rendered.startswith("<pre><code>"))
            self.assertTrue(rendered.endswith("</code></pre>"))
            self.assertLessEqual(len(rendered.encode("utf-16-le")) // 2, 90)
            node = ET.fromstring(rendered)
            self.assertEqual(node.find("code").text, plain)

    def test_unclosed_fence_and_unsupported_markup(self):
        [(rendered, _)] = list(telegram_html("<script>\n```\n# text"))
        self.assertEqual(rendered, "&lt;script&gt;\n<pre><code># text</code></pre>")

    def test_plain_chunks_count_astral_characters(self):
        self.assertEqual(list(plain_chunks("🚀🚀ab", 3)), ["🚀", "🚀a", "b"])


if __name__ == "__main__":
    unittest.main()
