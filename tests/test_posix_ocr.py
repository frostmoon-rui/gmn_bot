import io
import unittest
from unittest.mock import patch

from PIL import Image
import vision_answer as vision


class LocalOCRTests(unittest.IsolatedAsyncioTestCase):
    async def test_pipe_and_missing_binary(self):
        stream = io.BytesIO()
        Image.new("RGB", (60, 20)).save(stream, "PNG")
        with patch.object(vision, "os") as system, patch.object(vision.subprocess, "run") as run:
            system.name = "posix"
            system.environ = {}
            run.return_value.stdout = b"Test 123"
            self.assertEqual(await vision.local_text(stream.getvalue()), "Test 123")
            self.assertEqual(run.call_args.args[0][:3], ["tesseract", "stdin", "stdout"])
            self.assertTrue(run.call_args.kwargs["input"].startswith(b"\x89PNG"))
            run.side_effect = FileNotFoundError
            self.assertEqual(await vision.local_text(stream.getvalue()+b"x"), "")
