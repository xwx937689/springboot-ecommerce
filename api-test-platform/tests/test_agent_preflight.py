"""preflight 预检路由器单测：解析/兜底/缓存复用/过滤合并。"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.cli import filter_api_queue
from agent.preflight import _parse_verdict, classify

_TP_DOC = {"id": "TP-001", "kind": "positive", "title": "正向：用例清单中包含开单用例"}
_TP_API = {"id": "TP-002", "kind": "exception", "title": "异常：重复提交订单应只生成一笔"}


def _client(replies: list[str], broken=False):
    calls = []

    def complete(system, user):
        calls.append(user)
        if broken:
            raise RuntimeError("网络炸了")
        return SimpleNamespace(text=replies.pop(0))

    holder = SimpleNamespace(complete=complete, calls=calls)
    return holder


# ---------- _parse_verdict ----------

def test_parse_verdict_valid_domains():
    ok = _parse_verdict('前言 {"domain": "doc_spec", "reason": "检查文档清单"} 后记')
    assert ok == {"domain": "doc_spec", "reason": "检查文档清单"}


def test_parse_verdict_api_is_valid_but_not_filterable():
    assert _parse_verdict('{"domain": "api", "reason": "系统行为"}') is not None


def test_parse_verdict_garbage_returns_none():
    assert _parse_verdict("我觉得是文档类的") is None
    assert _parse_verdict('{"domain": "随便", "reason": "x"}') is None
    assert _parse_verdict("") is None


# ---------- classify ----------

def test_classify_judges_and_caches(tmp_path):
    client = _client([
        '{"domain": "doc_spec", "reason": "验证用例清单条目"}',
        '{"domain": "api", "reason": "重复提交防重"}',
    ])
    cache = classify([_TP_DOC, _TP_API], client, tmp_path / "d.json")
    assert cache["TP-001"]["domain"] == "doc_spec"
    assert cache["TP-002"]["domain"] == "api"
    assert len(client.calls) == 2
    loaded = json.loads((tmp_path / "d.json").read_text(encoding="utf-8"))
    # v2 缓存键绑定内容 hash，键为 v2: 前缀而非 TP ID；返回值仍按 tp_id 索引
    assert all(k.startswith("v2:") for k in loaded)
    assert set(v["tp_id"] for v in loaded.values()) == {"TP-001", "TP-002"}


def test_classify_cache_reuse_zero_cost(tmp_path):
    first = _client(['{"domain": "doc_spec", "reason": "x"}'])
    classify([_TP_DOC], first, tmp_path / "d.json")
    second = _client([])
    cache = classify([_TP_DOC], second, tmp_path / "d.json")
    assert cache["TP-001"]["domain"] == "doc_spec"
    assert second.calls == []                 # 缓存命中，一次调用都没发


def test_classify_failure_defaults_to_api(tmp_path):
    client = _client([], broken=True)
    cache = classify([_TP_DOC], client, tmp_path / "d.json")
    assert cache["TP-001"]["domain"] == "api"          # 宁漏勿误：放行进队列
    assert "预检失败" in cache["TP-001"]["reason"]


def test_classify_limit_controls_budget(tmp_path):
    client = _client(['{"domain": "doc_spec", "reason": "x"}'])
    cache = classify([_TP_DOC, _TP_API], client, tmp_path / "d.json", limit=1)
    assert len(client.calls) == 1 and "TP-002" not in cache


# ---------- filter_api_queue 与预检判定的合并 ----------

def test_filter_merges_preflight_verdicts():
    tps = {"TP-001": _TP_DOC, "TP-002": _TP_API}
    queue = [{"case_id": "TC-1", "tp_id": "TP-001"}, {"case_id": "TC-2", "tp_id": "TP-002"}]
    verdicts = {"TP-001": {"domain": "doc_spec", "reason": "语义判定"}}
    kept, skipped = filter_api_queue(queue, tps, verdicts)
    assert [c["tp_id"] for c in kept] == ["TP-002"]
    assert skipped["doc_spec"] == 1


def test_filter_verdict_loses_to_product_domain():
    # 产物已打标（更权威）时优先于预检判定
    tps = {"TP-X": {"id": "TP-X", "title": "随便", "domain": "api"}}
    queue = [{"case_id": "TC-1", "tp_id": "TP-X"}]
    verdicts = {"TP-X": {"domain": "doc_spec", "reason": "误判"}}
    kept, _ = filter_api_queue(queue, tps, verdicts)
    assert len(kept) == 1

