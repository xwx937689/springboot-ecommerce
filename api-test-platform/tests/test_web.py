"""Phase 21 - Web 层单测：上传安全、流水线编排、报告汇总、HTTP 路由。"""
import base64
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from web import server


def _runs(monkeypatch, tmp_path: Path) -> Path:
    d = tmp_path / "web_runs"
    d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(server, "RUNS", d)
    return d


def _upload(run_id: str, filename: str = "prd.md", content: str = "# 章节\n") -> dict:
    run_dir = server.RUNS / run_id
    (run_dir / "input").mkdir(parents=True, exist_ok=True)
    (run_dir / "input" / filename).write_text(content, encoding="utf-8")
    return {"run_id": run_id}


def test_safe_name_blocks_traversal():
    assert server._safe_name("../../etc/passwd.md") == "passwd.md"
    assert server._safe_name("dir\\sub\\PRD.docx") == "PRD.docx"


def test_safe_name_rejects_bad_ext():
    with pytest.raises(ValueError):
        server._safe_name("evil.exe")
    with pytest.raises(ValueError):
        server._safe_name(".hidden")


def test_run_pipeline_missing_prd_fails(monkeypatch, tmp_path):
    _runs(monkeypatch, tmp_path)
    (server.RUNS / ("a" * 12)).mkdir()
    res = server.run_pipeline("a" * 12)
    assert res["status"] == "failed" and "上传" in res["stages"]["parse"]["log"]


def test_run_pipeline_rejects_bad_run_id(monkeypatch, tmp_path):
    _runs(monkeypatch, tmp_path)
    with pytest.raises(ValueError):
        server.run_pipeline("../escape")


def test_run_pipeline_orchestration_and_summary(monkeypatch, tmp_path):
    runs = _runs(monkeypatch, tmp_path)
    rid = "b" * 12
    _upload(rid)
    calls = []

    def fake_cmd(args, log_path, timeout=900):
        calls.append(args[0])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("ok", encoding="utf-8")
        if args[0] == "executor.cli":
            out = Path(args[args.index("--out") + 1])
            (out / "results.json").write_text(json.dumps({
                "summary": {"total": 2, "passed": 1, "failed": 1, "pass_rate": 50.0,
                            "by": {"service": {"cart-service": {"passed": 1, "total": 2}}}},
                "results": [{"case_id": "C1", "ok": True},
                            {"case_id": "C2", "ok": False, "service": "cart-service",
                             "name": "add", "method": "POST", "url": "/api/cart/items",
                             "status": 404, "expected": {"status_class": "2xx"}}],
            }), encoding="utf-8")
        return {"returncode": 0, "log": "ok"}

    monkeypatch.setattr(server, "_run_cmd", fake_cmd)
    monkeypatch.setattr(server, "ENDPOINTS", tmp_path / "endpoints.json")
    (tmp_path / "endpoints.json").write_text("{}", encoding="utf-8")

    res = server.run_pipeline(rid)
    assert res["status"] == "succeeded"
    assert calls == ["requirements.cli", "generator.cli", "executor.cli"]
    assert (runs / rid / "endpoints.json").exists()   # executor 归一化依赖
    s = res["summary"]
    assert s["pass_rate"] == 50.0 and len(s["failures"]) == 1
    assert (runs / rid / "summary.json").exists()


def test_http_routes(monkeypatch, tmp_path):
    _runs(monkeypatch, tmp_path)
    srv = server._build_server("127.0.0.1", 0)
    port = srv.server_address[1]
    import threading
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        import httpx
        with httpx.Client(base_url=f"http://127.0.0.1:{port}") as c:
            assert c.get("/").status_code == 200
            assert "AI 接口自动化" in c.get("/").text
            assert c.get("/api/runs").json() == {"runs": []}
            # 上传后 /api/runs 带 status（便于前端区分失败/进行中）
            r0 = c.post("/api/upload", json={"filename": "a.md",
                                             "content_b64": base64.b64encode(b"# x").decode()}).json()
            items = c.get("/api/runs").json()["runs"]
            assert items[0]["run_id"] == r0["run_id"] and "status" in items[0]
            assert c.get("/api/jobs/nope").status_code == 404
            # 上传
            r = c.post("/api/upload", json={
                "filename": "需求.md",
                "content_b64": base64.b64encode("# 需求".encode("utf-8")).decode(),
            })
            assert r.status_code == 200
            rid = r.json()["run_id"]
            assert (server.RUNS / rid / "input" / "需求.md").read_text(encoding="utf-8") == "# 需求"
            # 非法扩展名
            assert c.post("/api/upload", json={
                "filename": "x.exe", "content_b64": base64.b64encode(b"x").decode(),
            }).status_code == 400
            # 启动异步任务
            r = c.post("/api/pipeline", json={"run_id": rid, "steps": ["parse"]})
            assert r.status_code == 202
            jid = r.json()["job_id"]
            assert c.get(f"/api/jobs/{jid}").status_code == 200
            assert c.get("/runs/BADID123456/report.html").status_code == 400
            assert c.get("/runs/" + rid + "/logs/parse.log").status_code in (200, 404)  # 合法子路径
            assert c.get("/runs/" + rid + "/../escape").status_code == 400
    finally:
        srv.shutdown()
        srv.server_close()


def test_agent_data_overview_shape():
    from web.agent_data import overview, domain_details, session_detail, requirement_findings
    d = overview()
    assert set(d) == {"preflight", "eval", "agent", "harness", "requirements"}
    assert set(d["preflight"]["domains"]) == {"api", "doc_spec", "data_layer", "ui"}
    assert d["harness"]["skill"]["terminal_tool"] == "submit_case"
    assert d["harness"]["permission"]["scope_check_sample"] is True
    assert len(d["harness"]["tool_schemas"]) >= 3
    assert isinstance(domain_details(), list)
    assert isinstance(requirement_findings(), list)
    assert session_detail("../escape") is None
    assert session_detail("__not_exist__") is None


def test_agent_http_routes():
    import threading
    import httpx
    srv = server._build_server("127.0.0.1", 0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}") as c:
            ov = c.get("/api/agent/overview").json()
            assert "eval" in ov and "harness" in ov
            assert "domains" in c.get("/api/agent/domains").json()
            assert "findings" in c.get("/api/agent/findings").json()
            assert c.get("/api/agent/session/..%2Fescape").status_code == 404
            # 触发一次 Eval 刷新任务（廉价、不烧 token）
            r = c.post("/api/agent/run", json={"action": "eval"})
            assert r.status_code == 202
            jid = r.json()["job_id"]
            assert c.get(f"/api/jobs/{jid}").status_code == 200
    finally:
        srv.shutdown()
        srv.server_close()
