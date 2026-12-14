import hashlib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from app.tools.builtin.web import download_public_file


class DownloadTests(unittest.TestCase):
    def test_public_download_writes_only_inside_workspace(self):
        payload = b"real data sample\n"
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, content=payload, request=request)
        )
        client = httpx.Client
        with TemporaryDirectory() as directory, \
             patch("app.tools.builtin.web.public_url", return_value=True), \
             patch("app.tools.builtin.web.httpx.Client",
                   side_effect=lambda **kwargs: client(transport=transport)):
            root = Path(directory)
            result = download_public_file(root, "https://example.com/data.txt", "data.txt", 1)
            self.assertEqual((root / "data.txt").read_bytes(), payload)
            self.assertEqual(result["sha256"], hashlib.sha256(payload).hexdigest())
            with self.assertRaises(FileExistsError):
                download_public_file(root, "https://example.com/data.txt", "data.txt", 1)
            with self.assertRaises(ValueError):
                download_public_file(root, "https://example.com/data.txt", "../outside.txt", 1)

    def test_redirect_to_private_address_is_rejected(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(
            302, headers={"location": "http://127.0.0.1/private"}, request=request,
        ))
        client = httpx.Client
        with TemporaryDirectory() as directory, \
             patch("app.tools.builtin.web.public_url",
                   side_effect=lambda url: url == "https://example.com/data.txt"), \
             patch("app.tools.builtin.web.httpx.Client",
                   side_effect=lambda **kwargs: client(transport=transport)):
            root = Path(directory)
            with self.assertRaisesRegex(ValueError, "公开"):
                download_public_file(root, "https://example.com/data.txt", "data.txt")
            self.assertFalse((root / "data.txt").exists())


if __name__ == "__main__":
    unittest.main()
