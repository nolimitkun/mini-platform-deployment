"""serving_probe.py against a local HTTP server that drops some response bodies."""
import http.server
import importlib.util
import json
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("serving_probe", ROOT / "scripts" / "serving_probe.py")
sp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sp)

OK = json.dumps({"choices": [{"message": {"content": "bonjour"}}]}).encode()


def test_classify():
    assert sp.classify(200, OK) == "ok"
    assert sp.classify(200, b"") == "empty"
    assert sp.classify(200, b"<html>") == "bad_json"
    assert sp.classify(200, b'{"error": "x"}') == "bad_json"
    assert sp.classify(503, b"no healthy upstream") == "http_503"


def test_summarize_threshold():
    ok = [{"kind": "ok"}] * 999
    assert sp.summarize(ok + [{"kind": "empty"}], 0.001)["verdict"] == "pass"     # 0.1% = at the limit
    s = sp.summarize(ok[:990] + [{"kind": "empty"}] * 10, 0.001)
    assert s["verdict"] == "fail" and s["kinds"]["empty"] == 10 and "empty=10" in s["failures"][0]
    assert s["examples"]["empty"] == {"kind": "empty"}


@pytest.fixture
def server():
    calls = {"n": 0}

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            calls["n"] += 1
            assert self.headers["Authorization"] == "Bearer k"
            body = b"" if calls["n"] % 10 == 0 else OK        # every 10th: 200, empty body
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/model-hprd/m"
    srv.shutdown()


def test_probe_end_to_end(server, tmp_path, monkeypatch):
    monkeypatch.setenv("API_KEY", "k")
    monkeypatch.setattr("sys.argv", ["p", "--base-url", server, "--model", "m", "--requests", "50",
                                     "--concurrency", "4", "--out-dir", str(tmp_path)])
    with pytest.raises(SystemExit) as e:
        sp.main()
    s = json.loads((tmp_path / "summary.json").read_text())
    assert e.value.code == 1 and s["verdict"] == "fail"
    assert s["kinds"] == {"ok": 45, "empty": 5} and s["invalid_rate"] == 0.1


def test_probe_with_background_load(server, tmp_path, monkeypatch):
    prompts = tmp_path / "prompts.jsonl"
    prompts.write_text("\n".join(json.dumps({"prompt": f"long {i}"}) for i in range(5)))
    monkeypatch.setenv("API_KEY", "k")
    monkeypatch.setattr(sp.time, "sleep", lambda s: None)
    monkeypatch.setattr("sys.argv", ["p", "--base-url", server, "--model", "m", "--requests", "40",
                                     "--concurrency", "4", "--load-prompts", str(prompts),
                                     "--load-concurrency", "2", "--out-dir", str(tmp_path)])
    with pytest.raises(SystemExit):
        sp.main()
    s = json.loads((tmp_path / "summary.json").read_text())
    assert s["probe_requests"] == 40 and s["load_requests"] > 0
    assert s["requests"] == s["probe_requests"] + s["load_requests"]
    assert s["kinds"].get("empty", 0) >= 4          # the server drops every 10th body, load included
