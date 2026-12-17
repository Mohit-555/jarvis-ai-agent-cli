import os
import tempfile
import unittest
from pathlib import Path
import sys

jarvis_agent_dir = str(Path(__file__).resolve().parent.parent.parent)
if jarvis_agent_dir not in sys.path:
    sys.path.insert(0, jarvis_agent_dir)

from tools.messaging.whatsapp import WhatsAppTool, _open_chat_by_search
from tools.registry import ToolRegistry
from daemon import Daemon
from agent.executor import AgentExecutor


class TestWhatsAppFile(unittest.TestCase):
    def setUp(self):
        self.tool = WhatsAppTool()

    def test_group_search_matching_and_no_blind_fallback(self):
        from unittest.mock import MagicMock

        def _make_row(label):
            row = MagicMock()
            row.is_visible.return_value = True
            el = MagicMock()
            el.is_visible.return_value = True
            el.get_attribute.return_value = label
            loc = MagicMock()
            loc.first = el
            row.locator.return_value = loc
            return row

        def _make_page(rows):
            page = MagicMock()
            search_box = MagicMock()
            search_box.is_visible.return_value = True
            search_loc = MagicMock()
            search_loc.first = search_box

            row_loc = MagicMock()
            row_loc.all.return_value = rows

            def locator(sel):
                if "textbox" in sel or "Search" in sel:
                    return search_loc
                return row_loc

            page.locator.side_effect = locator
            return page

        # Matches "NextGen AI" for query "nextgen-ai"
        other_row = _make_row("Random Contact")
        group_row = _make_row("NextGen AI")
        page = _make_page([other_row, group_row])
        err = _open_chat_by_search(page, "nextgen-ai")
        self.assertIsNone(err)
        other_row.click.assert_not_called()
        group_row.click.assert_called_once()

        # Refuses to send to unrelated first row if nothing matches
        unrelated = _make_row("Mom")
        page_miss = _make_page([unrelated])
        err_miss = _open_chat_by_search(page_miss, "nextgen-ai")
        self.assertIsNotNone(err_miss)
        self.assertIn("No chat or group matching", err_miss)
        unrelated.click.assert_not_called()

    def test_nonexistent_file_rejection(self):
        res = self.tool.send_file(phone="9315878702", file_path="/tmp/non_existent_file_12345.pdf")
        self.assertIn("File does not exist", res)

    def test_directory_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            res = self.tool.send_file(phone="9315878702", file_path=td)
            self.assertIn("Path is not a regular file", res)

    def test_invalid_phone_rejection(self):
        with tempfile.NamedTemporaryFile() as tf:
            # An invalid number like "+" or empty
            res = self.tool.send_file(phone="+", file_path=tf.name)
            self.assertIn("Invalid phone number", res)

    def test_daemon_registration(self):
        d = Daemon()
        reg = ToolRegistry()
        d._register_all_tools(reg)
        tool = reg.get("whatsapp_send_file")
        self.assertIsNotNone(tool, "whatsapp_send_file should be registered in daemon")
        self.assertIn("phone", tool["parameters"]["required"])
        self.assertIn("file_path", tool["parameters"]["required"])

    def test_executor_direct_chat_routing(self):
        executor = AgentExecutor()
        # Direct chat should NOT bypass file sending or WhatsApp commands
        self.assertFalse(executor._is_direct_chat("send /tmp/doc.pdf to 9315878702 on whatsapp"))
        self.assertFalse(executor._is_direct_chat("whatsapp pe photo bhej do"))
        self.assertFalse(executor._is_direct_chat("send document to Mohit on whatsapp"))


if __name__ == "__main__":
    unittest.main()
