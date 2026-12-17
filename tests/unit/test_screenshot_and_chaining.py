import asyncio
import unittest
from unittest.mock import MagicMock, patch

from agent.executor import AgentExecutor
from agent.planner import Planner, Step
from tools.system import SystemTool


class TestScreenshotAndChaining(unittest.TestCase):
    def test_is_direct_chat_false_for_can_you_screenshot_whatsapp(self):
        ex = AgentExecutor()
        self.assertFalse(
            ex._is_direct_chat("can you take a screenshot of VS Code and send it to nextgen-ai on WhatsApp")
        )
        self.assertFalse(ex._is_direct_chat("can you capture brave window and send it to Mohit"))

    def test_planner_infers_dependencies_for_step_output_refs(self):
        p = Planner()
        raw = (
            '1 | Capture VS Code | screenshot | {"window": "VS Code"}\n'
            '2 | Send to group | whatsapp_send_file | {"phone": "nextgen-ai", "file_path": "{{step_1.output}}"}\n'
        )
        steps = p._parse_steps(raw)
        self.assertEqual(len(steps), 2)
        self.assertEqual(steps[1].depends_on, ["1"])

    def test_executor_chains_screenshot_path_to_whatsapp_send_file(self):
        captured_calls = []

        def fake_screenshot(window=None):
            captured_calls.append(("screenshot", window))
            return "/tmp/jarvis_screenshot_20261217_173000.png"

        def fake_send_file(phone, file_path, caption=""):
            captured_calls.append(("whatsapp_send_file", phone, file_path))
            return f"Sent file '{file_path}' to {phone}"

        tools = {
            "screenshot": {"handler": fake_screenshot},
            "whatsapp_send_file": {"handler": fake_send_file},
        }
        ex = AgentExecutor(tool_registry=tools)
        ex.set_mode("power")

        steps = [
            Step(id="1", description="Capture VS Code", tool="screenshot", args={"window": "VS Code"}),
            Step(
                id="2",
                description="Send to group",
                tool="whatsapp_send_file",
                args={"phone": "nextgen-ai", "file_path": "{{step_1.output}}"},
                depends_on=["1"],
            ),
        ]

        async def _run():
            with patch.object(ex.planner, "plan", return_value=steps), \
                 patch.object(ex, "_check_goal", return_value=True):
                chunks = []
                async for c in ex.execute_stream(
                    "take screenshot of VS Code and send to nextgen-ai on whatsapp",
                    config={"execution_mode": "power"},
                ):
                    chunks.append(c)
                return "".join(chunks)

        out = asyncio.run(_run())
        self.assertEqual(
            captured_calls,
            [
                ("screenshot", "VS Code"),
                ("whatsapp_send_file", "nextgen-ai", "/tmp/jarvis_screenshot_20261217_173000.png"),
            ],
        )
        self.assertIn("/tmp/jarvis_screenshot_20261217_173000.png", out)

    def test_executor_replaces_stale_placeholder_path_after_screenshot(self):
        step1 = Step(id="1", description="Shot", tool="screenshot", args={"window": "VS Code"})
        step2 = Step(
            id="2",
            description="Send",
            tool="whatsapp_send_file",
            args={"phone": "nextgen-ai", "file_path": "/tmp/jarvis_screenshot.png"},
        )
        outputs = {}
        from agent.actor import ToolResult
        AgentExecutor._record_step_output(step1, ToolResult(success=True, data="/tmp/jarvis_screenshot_real.png"), outputs)
        with patch("os.path.exists", return_value=False):
            AgentExecutor._resolve_step_args(step2, outputs)
        self.assertEqual(step2.args["file_path"], "/tmp/jarvis_screenshot_real.png")

    def test_system_tool_screenshot_raises_when_all_backends_fail(self):
        tool = SystemTool()
        with patch.object(tool, "_capture_fullscreen", return_value=False), \
             patch.object(tool, "_find_x11_window", return_value=None), \
             patch("subprocess.run", side_effect=FileNotFoundError("missing")):
            with self.assertRaises(RuntimeError):
                tool.screenshot(window="VS Code")


if __name__ == "__main__":
    unittest.main()
