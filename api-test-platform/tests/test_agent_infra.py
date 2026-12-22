"""Permission / Skill / Session 基础设施单测。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.permissions import PermissionPolicy
from agent.session import Session
from agent.skills import VALIDATORS, available_skills, load_skill

# ---------- PermissionPolicy ----------

def test_allow_none_permits_everything():
    assert PermissionPolicy(allow=None).check("任意工具") is None


def test_allowlist_permits_listed():
    p = PermissionPolicy(allow={"lookup_interfaces", "submit_case"})
    assert p.check("lookup_interfaces") is None


def test_allowlist_denies_unlisted_with_reason():
    p = PermissionPolicy(allow={"lookup_interfaces"})
    reason = p.check("submit_case")
    assert reason is not None and "授权清单" in reason and "submit_case" in reason


# ---------- Skill 加载 ----------

def test_load_builtin_skill():
    s = load_skill("testcase-generation")
    assert s.name == "testcase-generation"
    assert set(s.tools) == {"lookup_interfaces", "search_examples", "submit_case"}
    assert s.terminal_tool == "submit_case"
    assert s.output_validator in VALIDATORS
    assert "禁止编造" in s.instructions          # 不编造纪律必须写进 instructions
    assert "禁止继续更换关键词反复检索" in s.instructions   # Phase 19 盲搜止损纪律


def test_load_missing_skill_raises():
    with pytest.raises(FileNotFoundError):
        load_skill("不存在的skill")


def test_load_malformed_manifest_raises(tmp_path):
    d = tmp_path / "bad-skill" / "SKILL.json"
    d.parent.mkdir(parents=True)
    d.write_text(json.dumps({"name": "bad"}), encoding="utf-8")   # 缺必填字段
    with pytest.raises(ValueError):
        load_skill("bad-skill", base_dir=tmp_path)


def test_unknown_validator_rejected(tmp_path):
    d = tmp_path / "v-skill" / "SKILL.json"
    d.parent.mkdir(parents=True)
    d.write_text(json.dumps({
        "name": "v-skill", "description": "", "instructions": "",
        "tools": ["x"], "terminal_tool": "x",
        "output_validator": "不存在的方法"}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_skill("v-skill", base_dir=tmp_path)


def test_available_skills_lists_builtin():
    assert "testcase-generation" in available_skills()


def test_validator_semantics():
    v = VALIDATORS["validate_submit_payload"]
    bad = {"preconditions": "", "steps": ["a"], "expected_results": "x"}
    assert v(bad) is not None
    ok = {"preconditions": "已登录", "steps": ["a"], "expected_results": "x"}
    assert v(ok) is None


# ---------- Session ----------

def _filled_session() -> Session:
    s = Session(skill="testcase-generation", session_id="TC-001-20261201-000000")
    s.messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "u"}]
    s.trace = [{"tool": "lookup_interfaces", "args": "kw", "result": "ok"}]
    s.add_usage({"prompt_tokens": 10, "completion_tokens": 5})
    return s


def test_session_roundtrip(tmp_path):
    s = _filled_session()
    path = tmp_path / "sessions" / "x.json"
    s.save(path)
    loaded = Session.load(path)
    assert loaded.id == s.id and loaded.skill == s.skill
    assert loaded.messages == s.messages
    assert loaded.trace == s.trace
    assert loaded.usage == {"prompt_tokens": 10, "completion_tokens": 5}


def test_session_save_is_atomic(tmp_path):
    s = _filled_session()
    path = tmp_path / "x.json"
    s.save(path)
    assert path.exists() and not Path(str(path) + ".tmp").exists()


def test_session_add_usage_defaults():
    s = Session(skill="s")
    s.add_usage({})                      # 空增量/None 不炸
    s.add_usage(None)
    assert s.usage == {"prompt_tokens": 0, "completion_tokens": 0}


def test_session_load_minimal_doc_defaults(tmp_path):
    path = tmp_path / "minimal.json"
    path.write_text(json.dumps({"skill": "s", "id": "i"}), encoding="utf-8")
    s = Session.load(path)
    assert s.messages == [] and s.trace == []
    assert s.usage == {"prompt_tokens": 0, "completion_tokens": 0}
