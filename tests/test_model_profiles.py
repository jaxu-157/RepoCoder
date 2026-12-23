"""Exercise the real SDK wire protocol against a local, in-memory transport."""

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage, ToolMessage
from langgraph.checkpoint.sqlite import SqliteSaver

from app.agent.context.compaction import _message_record
from app.agent.context.protocol import paired_history
from app.agent.model import ProviderChat, client, create_model
from app.agent.profiles import for_run, resolve
from app.agent.usage import invoke
from app.agent.workflow.review import review_model
from app.execution import runner
from app.gui.server import create_app
from app.integrations.mcp import MCPCatalog
from app.persistence import db
from app.persistence.coordination import connection, rows

TOOL = {
    "type": "function",
    "function": {"name": "read", "parameters": {"type": "object", "properties": {}}},
}


class ModelProfiles(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(db, "DB_PATH", self.root / "test.db"))
        self.enterContext(patch.object(runner, "CHECKPOINT_DB", self.root / "ck.db"))
        self.enterContext(patch.dict(os.environ))
        for key in list(os.environ):
            if key.startswith("REPOCODER_"):
                del os.environ[key]
        os.environ.update(
            REPOCODER_MODEL="deepseek-flash",
            REPOCODER_API_KEY="stub-ds",
            REPOCODER_PROVIDER="deepseek",
            REPOCODER_BASE_URL="http://127.0.0.1:1/ds",
            REPOCODER_PRICES="2,4,1",
            REPOCODER_PROFILES="qwen,openai",
            REPOCODER_QWEN_MODEL="qwen3.8-flash",
            REPOCODER_QWEN_BASE_URL="http://127.0.0.1:1/qwen",
            REPOCODER_QWEN_API_KEY="stub-qwen",
            REPOCODER_OPENAI_MODEL="gpt-test",
            REPOCODER_OPENAI_BASE_URL="http://127.0.0.1:1/oa",
            REPOCODER_OPENAI_API_KEY="stub-oa",
        )
        self.addCleanup(client.cache_clear)
        self.requests = []
        self.replies = []

        def send(request):
            self.requests.append(
                (
                    request.url.path,
                    request.headers["authorization"],
                    json.loads(request.content),
                )
            )
            msg = self.replies.pop(0)
            return httpx.Response(
                200,
                request=request,
                json={
                    "id": "completion",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "served-model",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls"
                            if "tool_calls" in msg
                            else "stop",
                            "message": {"role": "assistant", **msg},
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 100,
                        "completion_tokens": 20,
                        "total_tokens": 120,
                        "prompt_cache_hit_tokens": 60,
                        "completion_tokens_details": {"reasoning_tokens": 8},
                    },
                },
            )

        transport = self.enterContext(httpx.Client(transport=httpx.MockTransport(send)))
        self.enterContext(
            patch(
                "app.agent.model.ProviderChat",
                side_effect=lambda **kw: ProviderChat(
                    **kw, http_client=transport, http_socket_options=()
                ),
            )
        )

    def test_checkpoint_replay_and_provider_isolation(self):
        self.replies = [
            {
                "content": None,
                "reasoning_content": "private-test-marker",
                "tool_calls": [
                    {
                        "id": "call1",
                        "type": "function",
                        "function": {"name": "read", "arguments": "{}"},
                    }
                ],
            },
            *[{"content": "ok"}] * 4,
        ]
        model = create_model().bind_tools([TOOL])
        user = HumanMessage(content="test")
        first = model.request(resolve("default:high"), [user])
        with SqliteSaver.from_conn_string(str(self.root / "ck.db")) as saver:
            restored = saver.serde.loads_typed(saver.serde.dumps_typed(first))
        self.assertNotIn("private-test-marker", json.dumps(_message_record(restored)))
        history = paired_history(
            [user, restored, ToolMessage(content="test", tool_call_id="call1")]
        )
        for spec in ("default:max", "default:off", "qwen:on", "openai:medium"):
            model.request(resolve(spec), history)
        _, _, body = self.requests[1]
        self.assertEqual(body["thinking"]["type"], "enabled")
        self.assertEqual(body["reasoning_effort"], "max")
        self.assertEqual(
            body["messages"][1]["reasoning_content"], "private-test-marker"
        )
        self.assertEqual(body["messages"][2]["tool_call_id"], "call1")
        self.assertNotIn("private-test-marker", str(self.requests[2:]))
        self.assertEqual(self.requests[2][2]["thinking"]["type"], "disabled")
        self.assertEqual(
            self.requests[3][:2], ("/qwen/chat/completions", "Bearer stub-qwen")
        )
        self.assertTrue(self.requests[3][2]["enable_thinking"])
        host, auth, body = self.requests[4]
        self.assertEqual((host, auth), ("/oa/chat/completions", "Bearer stub-oa"))
        self.assertEqual(body["reasoning_effort"], "medium")
        self.assertNotIn("thinking", body)
        self.assertNotIn("enable_thinking", body)

    def test_upgrade_preserves_legacy_history(self):
        with patch.object(db, "_model_settings"):
            db.init_db()
        with connection() as conn:
            conn.execute("PRAGMA user_version=6")
            tid = conn.execute(
                "INSERT INTO tasks(repo_path,objective,status,max_model_calls) VALUES(?,?,?,?)",
                (str(self.root), "legacy", "paused", 50),
            ).lastrowid
            rid = conn.execute(
                "INSERT INTO runs(task_id,repo_path,question,status) VALUES(?,?,?,?)",
                (tid, str(self.root), "legacy question", "completed"),
            ).lastrowid
            conn.execute(
                "INSERT INTO model_calls(run_id,purpose,input_tokens) VALUES(?,?,?)",
                (rid, "execution", 100),
            )
        db.init_db()
        self.assertEqual(db.get_task(tid)["objective"], "legacy")
        self.assertEqual(db.get_run(rid)["question"], "legacy question")
        self.assertEqual(for_run(rid, "execution").mode, "off")
        self.assertEqual(
            rows("SELECT input_tokens,cost_cny FROM model_calls"),
            [{"input_tokens": 100, "cost_cny": None}],
        )

    def test_task_switch_and_role_accounting(self):
        os.environ["REPOCODER_SUMMARY_PROFILE"] = "qwen:off"
        tid = runner.start_task(str(self.root), "test", model_profile="default:high")
        rid = db.start_task_run(tid, str(self.root), "test")
        self.replies = [{"content": '{"decision":"waiting"}'}, {"content": "summary"}]
        messages = [HumanMessage(content="test")]
        self.assertEqual(
            invoke(review_model, messages, "review", run_id=rid).decision, "waiting"
        )
        self.assertEqual(
            self.requests[0][2]["response_format"], {"type": "json_object"}
        )
        invoke(create_model(), messages, "summary", run_id=rid)
        self.assertFalse(self.requests[1][2]["enable_thinking"])
        data = rows("SELECT * FROM model_calls WHERE run_id=? ORDER BY id", rid)
        self.assertEqual(data[0]["served_model"], "served-model")
        self.assertEqual(data[0]["reasoning_tokens"], 8)
        self.assertAlmostEqual(data[0]["cost_cny"], 0.00022)
        self.assertEqual(data[1]["provider"], "qwen")
        self.assertIsNone(data[1]["cost_cny"])
        db.finish_run(rid, "test", 2)
        with TestClient(
            create_app(),
            base_url="http://localhost",
            headers={"X-RepoCoder-Workbench": "1"},
        ) as gui:
            response = gui.get("/api/models")
            self.assertNotIn("stub-", response.text)
            key = response.json()["models"][2]["id"] + ":auto"
            path = f"/api/tasks/{tid}/model"
            self.assertEqual(
                gui.post(path, json={"model_profile": "unknown"}).status_code, 400
            )
            self.assertEqual(
                gui.post(path, json={"model_profile": key}).json()["model_profile"], key
            )
            self.assertEqual(
                gui.get(f"/api/tasks/{tid}").json()["monitor"]["usage"][0]["calls"], 1
            )
        self.assertEqual(for_run(rid, "execution").mode, "high")
        rid2 = db.start_task_run(tid, str(self.root), "next")
        self.assertEqual(for_run(rid2, "execution").provider, "openai")
        os.environ["REPOCODER_OPENAI_MODEL"] = "changed"
        with self.assertRaises(ValueError):
            for_run(rid2, "execution")

    def test_default_tool_review_and_empty_usage(self):
        self.replies = [
            {
                "content": None,
                "tool_calls": [
                    {
                        "id": "c",
                        "type": "function",
                        "function": {
                            "name": "ReviewResult",
                            "arguments": '{"decision":"waiting"}',
                        },
                    }
                ],
            }
        ]
        result = invoke(review_model, [HumanMessage(content="test")], "review")
        self.assertEqual(result.decision, "waiting")
        self.assertEqual(
            self.requests[0][2]["tool_choice"]["function"]["name"], "ReviewResult"
        )
        self.assertIsNone(resolve().cost(100, 20, None))
        with self.assertRaises(ValueError):
            resolve("qwen:max")

    def test_actual_agent_reopens_checkpoint_after_tool_and_pause(self):
        root = self.root / "workspace"
        root.mkdir()
        (root / "example.txt").write_text("ready", encoding="utf8")
        self.replies = [
            {
                "content": None,
                "reasoning_content": "tool-marker",
                "tool_calls": [
                    {
                        "id": "call-list",
                        "type": "function",
                        "function": {"name": "list_files", "arguments": "{}"},
                    }
                ],
            },
            {"content": "[[pause]]\npaused", "reasoning_content": "pause-marker"},
            {"content": "[[pause]]\nresumed", "reasoning_content": "resume-marker"},
        ]
        with patch.object(
            runner, "load_mcp_catalog", return_value=MCPCatalog((), {}, "")
        ):
            tid = runner.start_task(str(root), "list", model_profile="default:low")
            runner.run_task_turn(tid)
            runner.run_task_turn(tid, "continue")
        self.assertEqual(len(self.requests), 3)
        self.assertIn("example.txt", self.requests[1][2]["messages"][-1]["content"])
        self.assertEqual(self.requests[2][2]["reasoning_effort"], "low")
        markers = [
            m["reasoning_content"]
            for m in self.requests[2][2]["messages"]
            if m["role"] == "assistant"
        ]
        self.assertEqual(markers, ["tool-marker", "pause-marker"])
        self.assertEqual(len(rows("SELECT id FROM model_calls WHERE mode='low'")), 3)
