import os
import unittest
from unittest.mock import patch

from app.agent.model import create_model


class ModelConfigTests(unittest.TestCase):
    def test_model_requests_have_bounded_timeout_and_sdk_retries(self):
        with patch.dict(os.environ, {
            "REPOCODER_MODEL": "test-model",
            "REPOCODER_API_KEY": "test-key",
            "REPOCODER_BASE_URL": "http://127.0.0.1:1",
            "ALL_PROXY": "",
            "HTTP_PROXY": "",
            "HTTPS_PROXY": "",
        }):
            model = create_model()

        self.assertEqual(model.max_retries, 2)
        self.assertEqual(model.request_timeout, 600)

    def test_deepseek_disables_thinking_for_tool_call_round_trips(self):
        with patch.dict(os.environ, {
            "REPOCODER_MODEL": "deepseek-flash",
            "REPOCODER_API_KEY": "test-key",
            "REPOCODER_BASE_URL": "https://api.deepseek.com",
            "ALL_PROXY": "",
            "HTTP_PROXY": "",
            "HTTPS_PROXY": "",
        }):
            model = create_model()

        self.assertEqual(model.extra_body, {"thinking": {"type": "disabled"}})


if __name__ == "__main__":
    unittest.main()
