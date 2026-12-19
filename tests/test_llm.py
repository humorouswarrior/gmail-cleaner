"""AI settings: saved in the config folder (mode 600), env vars first, the key never exposed; backends tested."""

import json
import os
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from gmail_cleaner import auth, llm
from gmail_cleaner.store import Store

KEY = "gsk_test_SECRET_key_1234abcd"
ENV = ("LLM_BACKEND", "LLM_BASE_URL", "LLM_MODEL", "LLM_CLOUD_URL", "LLM_CLOUD_MODEL", "LLM_CLOUD_KEY_FILE", "LLM_CLOUD_KEY")


@pytest.fixture(autouse=True)
def config_dir(tmp_path, monkeypatch):
    d = tmp_path / "config"
    monkeypatch.setattr(auth, "CONFIG_DIR", str(d))
    for v in ENV:
        monkeypatch.delenv(v, raising=False)
    return d


class FakeAI:
    """A tiny OpenAI-compatible server: /models and /chat/completions, answering with a set status."""

    def __init__(self):
        self.status = 200
        self.seen = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path.endswith("/models"):
                    return self._send(200, {"data": [{"id": "small-model", "status": {"value": "loaded"}}, {"id": "big-model"}]})
                self._send(404, {})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.seen.append({"auth": self.headers.get("Authorization"), "body": body})
                if fake.status != 200:
                    return self._send(fake.status, {"error": {"message": "nope"}})
                if "response_format" in body:  # classify
                    payload = json.loads(body["messages"][1]["content"])
                    answer = {
                        "senders": [
                            {"address": p["address"], "category": "marketing", "suggestion": "unsubscribe", "summary": "Sends offers."}
                            for p in payload
                        ]
                    }
                    return self._send(200, {"choices": [{"message": {"content": json.dumps(answer)}}]})
                self._send(200, {"choices": [{"message": {"content": "OK"}}]})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/v1"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def fake():
    f = FakeAI()
    yield f
    f.close()


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_defaults_and_presets():
    s = llm.settings()
    assert s["default_backend"] == "local"
    assert s["local"]["base_url"] == "http://127.0.0.1:8080/v1"
    assert s["cloud"] == {
        "provider": "groq",
        "base_url": "https://api.groq.com/openai/v1",
        "model": "openai/gpt-oss-20b",
        "key_set": False,
        "key_hint": "",
    }
    assert set(s["presets"]["local"]) == {"llama.cpp", "ollama", "lmstudio"}
    assert set(s["presets"]["cloud"]) == {"groq", "openrouter", "openai", "custom"}
    assert llm.default_backend() == "local"


def test_round_trip_merge_and_file_modes(config_dir):
    llm.save_settings({"local": {"preset": "ollama"}})
    s = llm.save_settings({"cloud": {"provider": "openai"}, "default_backend": "cloud", "unknown": 1})
    assert s["local"]["base_url"] == "http://127.0.0.1:11434/v1"  # the earlier partial update is kept
    assert s["cloud"]["base_url"] == "https://api.openai.com/v1" and s["cloud"]["model"] == "gpt-4o-mini"
    assert s["default_backend"] == "cloud" and llm.default_backend() == "cloud"
    s = llm.save_settings({"local": {"model": "coder"}, "cloud": {"provider": "custom", "base_url": "https://ai.example/v1", "model": "m"}})
    assert s["local"]["model"] == "coder" and s["cloud"]["base_url"] == "https://ai.example/v1"
    assert mode(config_dir / "ai.json") == 0o600 and mode(config_dir) == 0o700
    assert "unknown" not in (config_dir / "ai.json").read_text()


def test_the_key_is_never_exposed(config_dir):
    s = llm.set_cloud_key(f"  {KEY}\n")
    assert s["cloud"]["key_set"] and s["cloud"]["key_hint"] == "••••abcd"
    assert mode(config_dir / "cloud_key") == 0o600 and (config_dir / "cloud_key").read_text() == KEY
    for value in (s, llm.settings(), llm.save_settings({"default_backend": "cloud"}), llm.clear_cloud_key()):
        assert KEY not in json.dumps(value) and "SECRET" not in json.dumps(value)
    assert not (config_dir / "cloud_key").exists() and not llm.settings()["cloud"]["key_set"]


def test_validation():
    for bad in (
        {"default_backend": "gpu"},
        {"local": {"base_url": "ftp://x"}},
        {"local": {"preset": "nope"}},
        {"cloud": {"base_url": "http://ai.example/v1"}},
        {"cloud": {"model": ""}},
        {"cloud": {"model": "x" * 201}},
        {"cloud": {"provider": "acme"}},
    ):
        with pytest.raises(llm.LLMError):
            llm.save_settings(bad)
    llm.save_settings({"cloud": {"base_url": "http://localhost:9000/v1"}})  # plain http is fine on this computer
    for bad in ("", "   ", "two words", "x" * 501, 42):
        with pytest.raises(llm.LLMError):
            llm.set_cloud_key(bad)


def test_env_overrides_the_saved_settings(monkeypatch, tmp_path):
    llm.save_settings({"local": {"model": "saved"}, "cloud": {"model": "saved-cloud"}, "default_backend": "local"})
    llm.set_cloud_key("file-key-0000")
    monkeypatch.setenv("LLM_MODEL", "from-env")
    monkeypatch.setenv("LLM_CLOUD_MODEL", "env-cloud")
    monkeypatch.setenv("LLM_BACKEND", "cloud")
    kf = tmp_path / "k"
    kf.write_text("env-key-9999")
    monkeypatch.setenv("LLM_CLOUD_KEY_FILE", str(kf))
    assert llm.config("local")["model"] == "from-env"
    cfg = llm.config("cloud")
    assert cfg["model"] == "env-cloud" and cfg["key"] == "env-key-9999"
    assert llm.default_backend() == "cloud" and llm.settings()["cloud"]["key_hint"] == "••••9999"


def test_available_cloud_follows_the_key():
    assert llm.available("cloud") is False
    llm.set_cloud_key(KEY)
    assert llm.available("cloud") is True
    llm.clear_cloud_key()
    assert llm.available("cloud") is False


def test_local_models_and_availability(fake):
    llm.save_settings({"local": {"base_url": fake.url}})
    assert llm.local_models() == ["small-model", "big-model"]
    assert llm.available("local") is True
    assert llm.local_models("http://127.0.0.1:9/v1") == []


def test_backend_test_results(fake):
    llm.save_settings(
        {
            "local": {"base_url": fake.url},
            "cloud": {"provider": "custom", "base_url": fake.url.replace("127.0.0.1", "localhost"), "model": "openai/gpt-oss-20b"},
        }
    )
    r = llm.test_backend("local")
    assert r["ok"] and r["model"] == "small-model" and r["error"] is None  # the loaded model
    assert fake.seen[-1]["body"]["chat_template_kwargs"]["enable_thinking"] is False
    assert llm.test_backend("cloud")["error"] == "the cloud model needs an API key: add one in AI settings (or set LLM_CLOUD_KEY_FILE)"
    llm.set_cloud_key(KEY)
    r = llm.test_backend("cloud")
    assert r["ok"] and fake.seen[-1]["auth"] == f"Bearer {KEY}" and fake.seen[-1]["body"]["reasoning_effort"] == "low"
    for status, msg in (
        (401, "the API key was refused"),
        (403, "the API key was refused"),
        (404, "model not found"),
        (429, "rate limit or quota used up"),
    ):
        fake.status = status
        r = llm.test_backend("cloud")
        assert not r["ok"] and r["error"] == msg and KEY not in json.dumps(r)
    llm.save_settings({"cloud": {"base_url": "http://localhost:9/v1"}})
    r = llm.test_backend("cloud")
    assert r["error"] == "can't reach http://localhost:9/v1" and KEY not in json.dumps(r)


def test_classify_uses_the_saved_cloud_settings(fake, tmp_path):
    from gmail_cleaner import fake as fake_gmail

    store = Store(str(tmp_path / "s.sqlite3"))
    for i in range(3):
        store.upsert(
            {
                "id": f"m{i}",
                "threadId": f"t{i}",
                "labelIds": ["INBOX"],
                "snippet": "50% off",
                "sizeEstimate": 100,
                "internalDate": "1700000000000",
                "payload": {"headers": [{"name": "From", "value": "Shop <deals@shop.example>"}, {"name": "Subject", "value": "Sale"}]},
            }
        )
    llm.save_settings({"cloud": {"provider": "custom", "base_url": fake.url.replace("127.0.0.1", "localhost"), "model": "cloud-m"}})
    llm.set_cloud_key(KEY)
    from gmail_cleaner import analyze

    rows = analyze.senders(store, fake_gmail.ME)
    seen = []
    r = llm.classify(store, rows, backend="cloud", progress=seen.append)
    assert r["classified"] == 1 and r["model"] == "cloud:cloud-m" and seen
    assert fake.seen[-1]["auth"] == f"Bearer {KEY}" and fake.seen[-1]["body"]["model"] == "cloud-m"
    assert store.ai_labels()["deals@shop.example"]["suggestion"] == "unsubscribe"
