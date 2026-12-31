"""Phase 21 - Web 服务：需求文档 → 生成用例 → 执行 → 报告，一条流水线跑通。

零新依赖（标准库 http.server），四阶段复用既有 CLI 子进程隔离执行：
  parse    : python -m requirements.cli   -> requirements.json（需求质量 + 测试点）
  generate : python -m generator.cli      -> testcases.json（可执行用例）
  execute  : python -m executor.cli       -> results.json + report.html
  report   : 汇总 results.json -> summary.json（前端卡片展示，report.html 为完整报告）

用法：
  python -m web.server --host 127.0.0.1 --port 8765
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import shutil
import subprocess
import sys
import threading
import uuid
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from . import agent_data

ROOT = Path(__file__).resolve().parent.parent
ARTIFACTS = ROOT / "artifacts"
RUNS = ARTIFACTS / "web_runs"
STATIC = Path(__file__).resolve().parent / "static"
ENDPOINTS = ARTIFACTS / "endpoints.json"

STAGES = ("parse", "generate", "execute", "report")
ALLOWED_DOC_EXT = {".md", ".markdown", ".txt", ".docx"}
_LOG_LIMIT = 4000                      # 单阶段日志返回上限（字符）
_RUN_ID_RE = re.compile(r"^[a-f0-9]{12}$")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_name(name: str) -> str:
    """文件名清洗：只保留基名并限制扩展名，防路径穿越。"""
    base = Path(name.replace("\\", "/")).name
    if Path(base).suffix.lower() not in ALLOWED_DOC_EXT:
        raise ValueError(f"不支持的文档格式：{Path(base).suffix or '(无扩展名)'}")
    if not base or base.startswith("."):
        raise ValueError("非法文件名")
    return base


def _run_cmd(args: list[str], log_path: Path, timeout: int = 1800) -> dict:
    """子进程执行 CLI，stdout/stderr 实时流式落盘（长文档 LLM 解析可达十余分钟，
    页面可随时查看进度），返回 {returncode, log}。"""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8") as lf:
        proc = subprocess.Popen(
            [sys.executable, "-m", *args],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert proc.stdout is not None
        tail: list[str] = []

        def _drain():
            for line in proc.stdout:
                lf.write(line)
                lf.flush()
                tail.append(line)
                if len(tail) > 200:
                    tail.pop(0)

        reader = threading.Thread(target=_drain, daemon=True)
        reader.start()
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            lf.write(f"\n[TIMEOUT] 超过 {timeout}s 已终止\n")
            lf.flush()
            return {"returncode": -1, "log": "".join(tail)[-_LOG_LIMIT:]}
        reader.join(timeout=5)
    log = "".join(tail)
    return {"returncode": rc, "log": log[-_LOG_LIMIT:]}


def _find_prd(run_dir: Path) -> Path | None:
    docs = sorted(p for p in (run_dir / "input").iterdir()
                  if p.is_file() and p.suffix.lower() in ALLOWED_DOC_EXT) \
        if (run_dir / "input").exists() else []
    return docs[0] if docs else None


def _summarize_report(run_dir: Path) -> dict:
    """从 results.json 汇总前端卡片数据；report.html 仍为完整报告。"""
    res_path = run_dir / "results.json"
    if not res_path.exists():
        raise RuntimeError("缺少 results.json，执行阶段可能失败")
    data = json.loads(res_path.read_text(encoding="utf-8"))
    summary = data["summary"]
    results = data["results"]
    failed = [r for r in results if not r.get("ok")]
    by_service = summary.get("by", {}).get("service", {})
    return {
        "total": summary.get("total", len(results)),
        "passed": summary.get("passed", 0),
        "failed": summary.get("failed", len(failed)),
        "pass_rate": summary.get("pass_rate", 0.0),
        "by_service": by_service,
        "failures": [
            {"case_id": r.get("case_id"), "service": r.get("service"),
             "name": r.get("name"), "method": r.get("method"),
             "url": r.get("url"), "status": r.get("status"),
             "expected": r.get("expected")}
            for r in failed[:50]
        ],
        "report_url": f"/runs/{run_dir.name}/report.html",
        "results_url": f"/runs/{run_dir.name}/results.json",
        "testcases_url": f"/runs/{run_dir.name}/testcases.json",
    }


def run_pipeline(run_id: str, steps: tuple[str, ...] = STAGES,
                 provider: str | None = None, workers: int = 4) -> dict:
    """执行流水线，返回每个阶段的状态与日志（同步；由 HTTP 层放后台线程调用）。"""
    if not _RUN_ID_RE.fullmatch(run_id):
        raise ValueError("非法 run_id")
    run_dir = RUNS / run_id
    if not run_dir.exists():
        raise FileNotFoundError("运行目录不存在")

    provider_args = ["--provider", provider] if provider and provider != "auto" else []
    stages: dict[str, dict] = {}
    log_dir = run_dir / "logs"

    def _stage(name: str, fn) -> bool:
        stages[name] = {"started_at": _now(), "status": "running"}
        try:
            out = fn()
            stages[name].update(out, status="ok" if out["returncode"] == 0 else "failed")
        except Exception as exc:  # noqa: BLE001
            stages[name].update(status="failed", returncode=-1, log=f"{type(exc).__name__}: {exc}")
        stages[name]["finished_at"] = _now()
        return stages[name]["status"] == "ok"

    if "parse" in steps:
        prd = _find_prd(run_dir)
        if prd is None:
            stages["parse"] = {"status": "failed", "returncode": -1,
                               "log": "尚未上传需求文档"}
            return {"run_id": run_id, "status": "failed", "stages": stages}
        ok = _stage("parse", lambda: _run_cmd(
            ["requirements.cli", "--prd", str(prd),
             "--out", str(run_dir / "requirements.json"), *provider_args],
            log_dir / "parse.log",
        ))
        if not ok:
            return {"run_id": run_id, "status": "failed", "stages": stages}

    if "generate" in steps:
        if not ENDPOINTS.exists():
            stages["generate"] = {"status": "failed", "returncode": -1,
                                  "log": f"缺少接口契约 {ENDPOINTS}"}
            return {"run_id": run_id, "status": "failed", "stages": stages}
        shutil.copy2(ENDPOINTS, run_dir / "endpoints.json")   # executor 鉴权归一化依赖
        ok = _stage("generate", lambda: _run_cmd(
            ["generator.cli", "--endpoints", str(ENDPOINTS),
             "--out", str(run_dir / "testcases.json"),
             "--requirements", str(run_dir / "requirements.json"),
             *provider_args],
            log_dir / "generate.log",
        ))
        if not ok:
            return {"run_id": run_id, "status": "failed", "stages": stages}

    if "execute" in steps:
        ok = _stage("execute", lambda: _run_cmd(
            ["executor.cli", "--cases", str(run_dir / "testcases.json"),
             "--out", str(run_dir), "--workers", str(workers)],
            log_dir / "execute.log",
        ))
        if not ok:
            return {"run_id": run_id, "status": "failed", "stages": stages}

    if "report" in steps:
        def _report():
            summary = _summarize_report(run_dir)
            (run_dir / "summary.json").write_text(
                json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            return {"returncode": 0, "log": json.dumps(summary, ensure_ascii=False)[:_LOG_LIMIT],
                    "summary": summary}
        if not _stage("report", _report):
            return {"run_id": run_id, "status": "failed", "stages": stages}

    return {"run_id": run_id, "status": "succeeded", "stages": stages,
            "summary": stages.get("report", {}).get("summary")}


# ---------- 任务状态表（内存，单进程足够） ----------

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


def _start_job(run_id: str, steps: tuple[str, ...], provider: str | None,
               workers: int) -> str:
    job_id = uuid.uuid4().hex[:12]
    with _jobs_lock:
        _jobs[job_id] = {"job_id": job_id, "run_id": run_id, "status": "queued",
                         "created_at": _now(), "stages": {}, "summary": None, "error": None}

    def _worker():
        with _jobs_lock:
            _jobs[job_id]["status"] = "running"
        try:
            res = run_pipeline(run_id, steps, provider, workers)
            with _jobs_lock:
                _jobs[job_id].update(status=res["status"], stages=res["stages"],
                                     summary=res.get("summary"))
        except Exception as exc:  # noqa: BLE001
            with _jobs_lock:
                _jobs[job_id].update(status="failed", error=f"{type(exc).__name__}: {exc}")

    threading.Thread(target=_worker, daemon=True).start()
    return job_id


def _start_agent_job(body: dict) -> str:
    """触发 agent.cli 闭环（预检分类 / 用例生成 / Eval 聚合），复用 _jobs 状态表。"""
    action = body.get("action", "run")
    limit = max(0, min(73, int(body.get("limit", 8))))
    deadline = max(10, min(900, int(body.get("deadline", 180))))
    max_turns = max(1, min(20, int(body.get("max_turns", 8))))

    if action == "preflight":
        steps = [["preflight", ["agent.cli", "--preflight", "--preflight-limit", "73", "--limit", "0"]]]
    elif action == "eval":
        steps = [["eval", ["agent.eval", "--records", "artifacts/agent-cases.json",
                           "--endpoints", "artifacts/endpoints.json"]]]
    else:
        cmd = ["agent.cli", "--preflight", "--limit", str(limit),
               "--deadline", str(deadline), "--max-turns", str(max_turns)]
        if body.get("resume"):
            cmd.append("--resume")
        if limit == 0:
            cmd = ["agent.cli", "--preflight", "--preflight-limit", "73", "--limit", "0"]
        steps = [["agent_loop", cmd]]

    job_id = uuid.uuid4().hex[:12]
    with _jobs_lock:
        _jobs[job_id] = {"job_id": job_id, "run_id": None, "action": action,
                         "status": "queued", "created_at": _now(),
                         "stages": {}, "summary": None, "error": None}

    def _worker():
        with _jobs_lock:
            _jobs[job_id]["status"] = "running"
        stage_out = {}
        status = "succeeded"
        try:
            for name, cmd in steps:
                stage_out[name] = {"started_at": _now(), "status": "running"}
                with _jobs_lock:
                    _jobs[job_id]["stages"] = dict(stage_out)
                res = _run_cmd(cmd, ARTIFACTS / "web_runs" / "agent_logs" / f"{job_id}_{name}.log")
                stage_out[name].update(res, status="ok" if res["returncode"] == 0 else "failed",
                                       finished_at=_now())
                if res["returncode"] != 0:
                    status = "failed"
                    break
            if status == "succeeded":
                try:
                    summary = agent_data.overview()
                    with _jobs_lock:
                        _jobs[job_id]["summary"] = {"eval": summary["eval"],
                                                    "preflight": summary["preflight"],
                                                    "agent": summary["agent"]["stats"]}
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            status = "failed"
            stage_out.setdefault("error", {"status": "failed", "log": f"{type(exc).__name__}: {exc}"})
        with _jobs_lock:
            _jobs[job_id].update(status=status, stages=stage_out)

    threading.Thread(target=_worker, daemon=True).start()
    return job_id


class Handler(BaseHTTPRequestHandler):
    server_version = "APITestPlatformWeb/0.5"

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[WEB] " + (fmt % args) + "\n")

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, payload: dict) -> None:
        self._send(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 32 * 1024 * 1024:
            raise ValueError("请求体过大（上限 32MB）")
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        path = unquote(urlparse(self.path).path)
        if path == "/" or path == "/index.html":
            self._serve_file(STATIC / "index.html", "text/html; charset=utf-8")
            return
        if path.startswith("/static/"):
            name = Path(path[len("/static/"):]).name
            self._serve_file(STATIC / name, None)
            return
        if path.startswith("/runs/"):
            parts = path[len("/runs/"):].split("/", 1)
            if len(parts) == 2 and _RUN_ID_RE.fullmatch(parts[0]):
                target = (RUNS / parts[0] / parts[1]).resolve()
                base = (RUNS / parts[0]).resolve()
                if ".." not in parts[1] and target.is_relative_to(base):
                    self._serve_file(target, None)
                    return
            self._json(HTTPStatus.BAD_REQUEST, {"error": "非法产物路径"})
            return
        if path == "/api/runs":
            items = []
            if RUNS.exists():
                for d in sorted(RUNS.iterdir(), reverse=True):
                    if d.is_dir() and _RUN_ID_RE.fullmatch(d.name):
                        prd = _find_prd(d)
                        s = d / "summary.json"
                        logs = d / "logs"
                        if s.exists():
                            state = "完成"
                        elif (logs / "parse.log").exists():
                            # 有 parse 日志但无后续产物 -> 看是否真的失败
                            plog = (logs / "parse.log").read_text(encoding="utf-8", errors="replace")
                            state = "解析失败" if ("Traceback" in plog or "ERROR" in plog) else "进行中"
                        elif (logs / "generate.log").exists():
                            state = "进行中"
                        else:
                            state = "待运行/解析中"
                        items.append({
                            "run_id": d.name,
                            "created_at": datetime.fromtimestamp(d.stat().st_mtime,
                                                                 timezone.utc).isoformat(timespec="seconds"),
                            "filename": prd.name if prd else "(未上传)",
                            "status": state,
                            "summary": json.loads(s.read_text(encoding="utf-8")) if s.exists() else None,
                        })
            self._json(HTTPStatus.OK, {"runs": items})
            return
        if path.startswith("/api/jobs/"):
            job_id = path[len("/api/jobs/"):]
            with _jobs_lock:
                job = _jobs.get(job_id)
            if job is None:
                self._json(HTTPStatus.NOT_FOUND, {"error": "任务不存在"})
            else:
                self._json(HTTPStatus.OK, {"job": job})
            return
        if path == "/api/agent/overview":
            self._json(HTTPStatus.OK, agent_data.overview())
            return
        if path == "/api/agent/domains":
            self._json(HTTPStatus.OK, {"domains": agent_data.domain_details()})
            return
        if path == "/api/agent/findings":
            self._json(HTTPStatus.OK, {"findings": agent_data.requirement_findings()})
            return
        if path.startswith("/api/agent/session/"):
            detail = agent_data.session_detail(path[len("/api/agent/session/"):])
            if detail is None:
                self._json(HTTPStatus.NOT_FOUND, {"error": "会话不存在"})
            else:
                self._json(HTTPStatus.OK, {"session": detail})
            return
        self._json(HTTPStatus.NOT_FOUND, {"error": "未找到接口"})

    def _serve_file(self, file: Path, content_type: str | None) -> None:
        if not file.is_file() or not file.exists():
            self._json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"})
            return
        ctype = content_type or {
            ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8", ".json": "application/json; charset=utf-8",
            ".md": "text/markdown; charset=utf-8", ".txt": "text/plain; charset=utf-8",
        }.get(file.suffix.lower(), "application/octet-stream")
        self._send(HTTPStatus.OK, file.read_bytes(), ctype)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self._read_json()
        except (ValueError, json.JSONDecodeError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": f"无效请求体：{exc}"})
            return

        if path == "/api/upload":
            try:
                name = _safe_name(str(body.get("filename", "")))
                raw = base64.b64decode(str(body.get("content_b64", "")), validate=True)
                if not raw:
                    raise ValueError("文件内容为空")
            except (ValueError, Exception) as exc:  # noqa: BLE001
                self._json(HTTPStatus.BAD_REQUEST, {"error": f"上传失败：{exc}"})
                return
            run_id = uuid.uuid4().hex[:12]
            in_dir = RUNS / run_id / "input"
            in_dir.mkdir(parents=True, exist_ok=True)
            (in_dir / name).write_bytes(raw)
            self._json(HTTPStatus.OK, {"run_id": run_id, "filename": name,
                                       "size": len(raw), "created_at": _now()})
            return

        if path == "/api/pipeline":
            run_id = str(body.get("run_id", ""))
            if not _RUN_ID_RE.fullmatch(run_id) or not (RUNS / run_id).exists():
                self._json(HTTPStatus.BAD_REQUEST, {"error": "无效 run_id"})
                return
            steps = body.get("steps") or list(STAGES)
            if not isinstance(steps, list) or any(s not in STAGES for s in steps):
                self._json(HTTPStatus.BAD_REQUEST, {"error": f"steps 必须为 {STAGES} 子集"})
                return
            provider = body.get("provider") or None
            workers = max(1, min(16, int(body.get("workers", 4))))
            job_id = _start_job(run_id, tuple(steps), provider, workers)
            self._json(HTTPStatus.ACCEPTED, {"job_id": job_id, "run_id": run_id,
                                             "steps": steps})
            return

        if path == "/api/agent/run":
            job_id = _start_agent_job(body)
            self._json(HTTPStatus.ACCEPTED, {"job_id": job_id, "action": body.get("action", "run")})
            return

        self._json(HTTPStatus.NOT_FOUND, {"error": "未找到接口"})


def _build_server(host: str, port: int) -> ThreadingHTTPServer:
    RUNS.mkdir(parents=True, exist_ok=True)
    return ThreadingHTTPServer((host, port), Handler)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="AI 接口测试平台 Web UI")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args(argv)
    srv = _build_server(args.host, args.port)
    print(f"[WEB] 服务已启动: http://{args.host}:{args.port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
