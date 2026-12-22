"""廉价预检路由器——meta TP 根治：语义域分类替代关键词打地鼠。

背景（2026-12-06 数据侦查结论）：
  - 词表过滤到 112/581 后收益递减（TP-020"价值链/痛点/亮点"类特征词千变万化）；
  - 模块级路由被数据否证：M024 等模块混有真 API TP（体检单盖章校验）与文档检查 TP，
    按模块一刀切会误杀。
本模块 = 路由器模式：廉价分类器（~0.3k token/条）挡在昂贵执行器（~14k token/条）前面，
进 Agent 循环之前做语义域判定。

纪律：
  - 解析失败/调用异常 -> 默认 api 放行（宁可进队列白跑，不可误杀真 TP）——宁漏勿误；
  - 判定带 reason 落盘缓存（原子写，可审计可复用），二次运行零成本增量；
  - 缓存键绑定 TP 内容 + 需求源版本 Hash（v2:），PRD 改了 TP-001 的内容或版本后
    自动失效重判，不再沿用旧 ID 的过期域分类；
  - 只有 doc_spec/data_layer 判定参与过滤，api 永不过滤。
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

DOMAINS = ("api", "doc_spec", "data_layer", "ui")
FILTERABLE = {"doc_spec", "data_layer", "ui"}   # 只有这三类参与队列过滤
CLASSIFIER_VERSION = "v5"                 # 分类判据版本：改 PROMPT 必须升版本（缓存自动失效）

PROMPT_SYSTEM = (
    "你是需求测试点的适用域分类器。背景：当前接口库是电商系统的 HTTP API（auth/cart/order/"
    "product/inventory/coupon 等）。给定测试点，判断其验证对象属于：\n"
    "api=电商系统 HTTP 接口的请求/响应行为（如登录、下单、加购、库存扣减、优惠券校验）；\n"
    "doc_spec=检查需求文档自身（文档元数据/表格条目：版本号、创建日期、审核人、"
    "最后修改时间、变更记录/变更日志、章节清单/矩阵/术语条目是否齐备）；\n"
    "ui=前端页面呈现/样式/布局/文案（如「字段以红字样式呈现」「页面显示金额」），"
    "接口自动化无法断言，属 UI 测试范畴；\n"
    "data_layer=后端数据加工一致性（无直接接口出口：OMS 等上下游系统的数据链路、"
    "渠道号流转/重编号、渠道清单治理、支付行/对账字段、数据补齐）。\n"
    "判据 1：若测试点要验证的字段属于需求文档自身的元数据或清单条目"
    "（如「版本号字段的值为迭代 11」「审核人为张三」「变更内容为空」），"
    "一律归 doc_spec，即使它看起来像「字段值校验」——它不是系统接口响应字段。\n"
    "判据 2：若验证对象是 OMS/财务等外部系统的数据流转、渠道号（channelId/num）重发、"
    "渠道清单配置、对账/支付行字段等——当前电商 HTTP API 无对应接口出口——"
    "一律归 data_layer，不要因为「可映射到订单查询接口」就归 api。\n"
    "判据 3：若验证对象是页面渲染样式/颜色/布局/文案呈现（如「红字样式呈现」），"
    "归 ui。\n"
    '只输出一个 JSON 对象，格式：{"domain": "api|doc_spec|data_layer|ui", "reason": "一句话依据"}'
)


def _parse_verdict(raw: str) -> dict | None:
    """从回复中提取首个 JSON 对象；domain 非法视为解析失败（返回 None）。"""
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        return None
    if obj.get("domain") not in DOMAINS:
        return None
    obj["reason"] = str(obj.get("reason", ""))[:200]
    return obj


def cache_key(tp: dict, source_version: str = "",
              classifier_version: str = CLASSIFIER_VERSION) -> str:
    """缓存键 = SHA256(tp_id + kind + title + 源版本 + 分类器版本)，任一变化自动失效。"""
    payload = "|".join((str(tp.get("id", "")), str(tp.get("kind", "")),
                        str(tp.get("title", "")), str(source_version),
                        str(classifier_version)))
    return f"{classifier_version}:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


def classify(tps: list[dict], client, cache_path: Path,
             limit: int | None = None, source_version: str = "") -> dict:
    """对未分类的 TP 逐条做预检，结果并入缓存并原子落盘。返回 {tp_id: verdict}。

    已在缓存中（内容/源版本/分类器版本 Hash 一致）的 TP 直接复用（零成本）；
    limit 控制单次实弹预算。任何异常/不可解析 -> 该 TP 记 api 放行（宁漏勿误，且失败原因入档可审计）。
    """
    cache: dict = {}
    if cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            cache = {}                      # 缓存损坏则重建，不炸主流程

    keys = {t["id"]: cache_key(t, source_version) for t in tps}
    verdicts: dict = {t["id"]: cache[keys[t["id"]]]
                      for t in tps if keys[t["id"]] in cache}
    todo = [t for t in tps if t["id"] not in verdicts]
    if limit is not None:
        todo = todo[:max(limit, 0)]

    for t in todo:
        user = f"测试点 {t.get('id', '?')}（{t.get('kind', '?')}）：{t.get('title', '')}"
        verdict = None
        try:
            reply = client.complete(PROMPT_SYSTEM, user)
            verdict = _parse_verdict(reply.text)
        except Exception:
            verdict = None
        if verdict is None:
            verdict = {"domain": "api",
                       "reason": "预检失败或不可解析，默认放行（宁漏勿误）"}
        verdict["tp_id"] = t.get("id", "")
        verdict["cache_key"] = keys[t["id"]]
        cache[keys[t["id"]]] = verdict
        verdicts[t["id"]] = verdict

    if todo:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(cache_path) + ".tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, cache_path)
    return verdicts
