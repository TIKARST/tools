#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
墨矢工坊 (Vector Studio) · 本地 Ollama 智能意图解析与 SVG 精修代理服务 v2.2

v2.2 重构亮点（双设备笔记本/台式机通用）：
- 修复 SVG_NS / XLINK_NS 字符串被 Markdown 链接污染的 Bug。
- 新增 Ollama /api/ps 热模型探测与模型名别名归一化（兼容 gemma4:e4b 与 gemma4-e4b:latest）。
- /api/health 返回 installed_models、loaded_models 与 runtime config，供前端自动同步超时。
- Windows 禁用 SO_REUSEADDR 防双进程抢端口；本地请求强制绕过 Clash/v2ray 代理。
"""

from __future__ import annotations

import argparse
import errno
import http.client
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple, Union

for _stream in (sys.stdout, sys.stderr):
    try:
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _parse_keep_alive(raw: str) -> Union[int, str]:
    s = (raw or "").strip()
    if not s:
        return "15m"
    try:
        return int(s)
    except ValueError:
        return s


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        print(f"[警告] 环境变量 {name}={raw!r} 不是有效整数，已回退默认值 {default}", file=sys.stderr)
        return default


def _parse_allowed_origins(raw: str) -> List[str]:
    defaults = [
        "https://tikarst.github.io",
        "http://127.0.0.1",
        "http://localhost",
        "null",
    ]
    extra = [item.strip().rstrip("/") for item in (raw or "").split(",") if item.strip()]
    seen = set()
    result: List[str] = []
    for item in defaults + extra:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _is_origin_allowed(origin: str, allowed_origins: List[str]) -> bool:
    if not origin:
        return False
    norm = origin.rstrip("/")
    if norm in allowed_origins:
        return True
    # 兼容本地 http://127.0.0.1:<port> 与 http://localhost:<port>
    if re.match(r"^http://(127\.0\.0\.1|localhost)(:\d+)?$", norm, re.IGNORECASE):
        return ("http://127.0.0.1" in allowed_origins) or ("http://localhost" in allowed_origins)
    return False


# ==================== 默认配置（支持环境变量 / CLI 覆盖） ====================
DEFAULT_HOST = os.environ.get("SVG_PROXY_HOST", "127.0.0.1")
DEFAULT_PORT = _env_int("SVG_PROXY_PORT", _env_int("PORT", 8787))
DEFAULT_OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
DEFAULT_MODEL = os.environ.get("MODEL", os.environ.get("OLLAMA_MODEL", "gemma4:e4b")).strip()

DEFAULT_TIMEOUT = _env_int("REQUEST_TIMEOUT", 180)
DEFAULT_INTENT_TIMEOUT = _env_int("INTENT_TIMEOUT", 120)
DEFAULT_NUM_CTX = _env_int("OLLAMA_NUM_CTX", 8192)
DEFAULT_INTENT_NUM_CTX = _env_int("INTENT_NUM_CTX", 2048)
DEFAULT_INTENT_NUM_PREDICT = _env_int("INTENT_NUM_PREDICT", 384)
DEFAULT_KEEP_ALIVE = os.environ.get("OLLAMA_KEEP_ALIVE", "15m")
DEFAULT_MAX_SVG_CHARS = _env_int("MAX_SVG_CHARS", 60000)
ALLOWED_ORIGINS = _parse_allowed_origins(os.environ.get("ALLOWED_ORIGINS", ""))

MAX_BODY_BYTES = 2 * 1024 * 1024
PROXY_VERSION = "2.2"

# 直连本地 Ollama，绕过系统代理
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

INTENT_SYSTEM_PROMPT = """你是「墨矢工坊 · Vector Studio」的口语化图形指令解析器。
你的唯一任务：把用户的中文/英文口语修改要求，严格翻译成一条纯 JSON 指令，不要输出任何解释、注释或 Markdown 围栏。

JSON 结构必须严格如下（用户未明确提及的字段必须填 null，绝对不要瞎猜或擅自改动！）：
{
  "preprocess": {
    "removeWhite": null,
    "denoise": null,
    "invert": null,
    "edgeLineart": null
  },
  "trace": {
    "mode": null,
    "depth": null,
    "colorCount": null
  },
  "vectorOps": []
}

规则说明：
1. preprocess（仅当用户明确提到像素预处理时才填 true/false，否则保持 null）：
   - removeWhite: 去白底 / 保留内部白色
   - denoise: 去杂色 / 去噪点 / 清理背景灰点
   - invert: 反白 / 黑底白字反转 / 取消反白
   - edgeLineart: 照片转线稿 / 边缘检测 / 提取照片轮廓
2. trace（仅当用户明确提到描摹模式/平滑度/色彩数时才填，否则保持 null）：
   - mode: "calligraphy"（书法水墨/毛笔）或 "graphic"（彩色图形/导视/图标）
   - depth: 0~100 整数（平滑纠偏力度；克制保真约 15~25，日常平衡约 40~60，强力平滑/几何纠偏/粗实约 75~95）
   - colorCount: 2~24 整数（仅彩色图形色彩分层数量）
3. vectorOps（按顺序执行的矢量后处理算子数组，可包含 0 到多个对象）：
   - 统一改色：{"op": "recolor", "color": "#16a34a"}
   - 填色转空心线稿/描边：{"op": "toStroke", "color": "#16a34a", "width": 2, "dash": false}
   - 添加外轮廓/垫底描边：{"op": "addOutline", "color": "#ffffff", "width": 4}
   - 在图形笔画内部镂空填充几何形状：{"op": "cutout", "shape": "triangle", "count": 20, "size": null, "minDistance": null}
     （shape 可选："triangle" | "circle" | "square" | "diamond" | "star"；count 为 1~200 整数）
   - 清理过小碎点路径：{"op": "cleanSmall", "minArea": 40}
   - 矢量反色（黑白互换）：{"op": "invertColors"}
   - 合并为单色黑：{"op": "recolor", "color": "#111111"}
4. 常见中文颜色名映射为标准 Hex：
   黑=#111111, 白=#ffffff, 红=#dc2626, 绿=#16a34a, 翠绿=#10b981, 蓝=#2563eb, 深蓝=#1e3a8a, 天蓝=#38bdf8, 黄=#eab308, 金=#d4af37, 橙=#f97316, 紫=#9333ea, 粉=#ec4899, 灰=#6b7280, 棕=#92400e。
5. 如果用户只要求改色/转线稿/镂空三角形，preprocess 和 trace 中的所有字段必须全是 null！
6. 严禁添加白底背景矩形指令。只输出合法的 JSON 对象。"""

SYSTEM_PROMPT = (
    "你是专业的 SVG 矢量图形精修工程师。"
    "你的任务是优化用户提供的描摹 SVG 代码，改善路径语义结构、几何平滑度与噪点清理。"
    "严格遵守以下规则：\n"
    "1. 只输出完整、合法的纯 SVG 代码，必须以 <svg 开头、以 </svg> 结尾。\n"
    "2. 严禁输出任何 Markdown 代码块围栏、注释、前后解释或多余文字。\n"
    "3. 保留原始 viewBox、宽高比例、透明背景。\n"
    "4. 严禁包含 <script>、<foreignObject>、<iframe>、<object>、<embed> 或任何 on* 事件属性。\n"
    "5. 尽量使用标准的 <path> 及基础几何图元，颜色属性保持明确（rgb(...) 或 #rrggbb）。"
)

DEFAULT_MODE_PROMPTS = {
    "graphic": "当前为【彩色图形/导视图标】模式。请精简冗余抖动节点、清理孤立碎点、改善对称性与曲线流畅度，保持透明背景与原有 viewBox。",
    "calligraphy": "当前为【书法水墨】模式。请保留毛笔起笔、收笔、提按顿挫与飞白特征，仅清理噪点与锯齿毛刺，统一墨色为纯净深色，保持原有 viewBox。",
}

DANGEROUS_TAGS = {"script", "foreignobject", "iframe", "object", "embed", "audio", "video"}
GEOM_TAGS = {"path", "circle", "rect", "ellipse", "polygon", "polyline", "line"}
ALLOWED_SHAPES = {"triangle", "circle", "square", "diamond", "star"}
SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"

COLOR_MAP: List[Tuple[str, str]] = sorted(
    [
        ("emerald", "#10b981"), ("skyblue", "#38bdf8"), ("navy", "#1e3a8a"),
        ("black", "#111111"), ("white", "#ffffff"), ("red", "#dc2626"),
        ("green", "#16a34a"), ("blue", "#2563eb"), ("yellow", "#eab308"),
        ("gold", "#d4af37"), ("orange", "#f97316"), ("purple", "#9333ea"),
        ("pink", "#ec4899"), ("gray", "#6b7280"), ("grey", "#6b7280"),
        ("brown", "#92400e"), ("cyan", "#06b6d4"),
        ("翠绿", "#10b981"), ("深蓝", "#1e3a8a"), ("天蓝", "#38bdf8"),
        ("黑", "#111111"), ("白", "#ffffff"), ("红", "#dc2626"), ("绿", "#16a34a"),
        ("蓝", "#2563eb"), ("黄", "#eab308"), ("金", "#d4af37"), ("橙", "#f97316"),
        ("紫", "#9333ea"), ("粉", "#ec4899"), ("灰", "#6b7280"), ("棕", "#92400e"),
        ("青", "#06b6d4"),
    ],
    key=lambda kv: len(kv[0]),
    reverse=True,
)

ET.register_namespace("", SVG_NS)
ET.register_namespace("xlink", XLINK_NS)


def _norm_model_key(name: str) -> str:
    """将 gemma4:e4b 与 gemma4-e4b:latest 归一到同一特征键，便于双设备对齐。"""
    s = (name or "").strip().lower()
    if s.endswith(":latest"):
        s = s[:-7]
    return re.sub(r"[^a-z0-9]", "", s)


def _local_tag(tag: str) -> str:
    return tag.split("}", 1)[1].lower() if "}" in tag else tag.lower()


def _extract_attr(svg_text: str, attr_name: str) -> Optional[str]:
    m = re.search(rf'<svg\b[^>]*\b{re.escape(attr_name)}\s*=\s*["\']([^"\']+)["\']', svg_text, re.IGNORECASE)
    return m.group(1).strip() if m else None


def _strip_markdown_fences(text: str) -> str:
    s = (text or "").strip()
    s = re.sub(r"<think>[\s\S]*?</think>", "", s, flags=re.IGNORECASE).strip()
    fence = re.search(r"```(?:json|svg|xml|html)?\s*([\s\S]*?)```", s, re.IGNORECASE)
    if fence:
        s = fence.group(1).strip()
    else:
        s = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()


def _extract_json_block(text: str) -> Dict[str, Any]:
    cleaned = _strip_markdown_fences(text)
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{[\s\S]*\}", cleaned)
    if not m:
        raise ValueError("模型未返回合法的 JSON 对象")
    obj = json.loads(m.group(0))
    if not isinstance(obj, dict):
        raise ValueError("模型返回的 JSON 根节点不是对象")
    return obj


def _normalize_hex_color(val: Any, fallback: str = "#16a34a") -> str:
    if not isinstance(val, str):
        return fallback
    s = val.strip()
    if re.match(r"^#[0-9a-fA-F]{6}$", s):
        return s.lower()
    if re.match(r"^#[0-9a-fA-F]{3}$", s):
        return "#" + "".join(c * 2 for c in s[1:]).lower()
    low = s.lower()
    for k, hx in COLOR_MAP:
        if k in low:
            return hx
    return fallback


def _opt_bool(d: Dict[str, Any], k: str) -> Optional[bool]:
    v = d.get(k)
    return v if isinstance(v, bool) else None


def _opt_num(val: Any, lo: float, hi: float) -> Optional[float]:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return max(lo, min(hi, float(val)))
    return None


def _sanitize_intent(raw: Dict[str, Any]) -> Dict[str, Any]:
    pre_in = raw.get("preprocess") if isinstance(raw.get("preprocess"), dict) else {}
    trace_in = raw.get("trace") if isinstance(raw.get("trace"), dict) else {}
    ops_in = raw.get("vectorOps") if isinstance(raw.get("vectorOps"), list) else []

    preprocess = {
        "removeWhite": _opt_bool(pre_in, "removeWhite"),
        "denoise": _opt_bool(pre_in, "denoise"),
        "invert": _opt_bool(pre_in, "invert"),
        "edgeLineart": _opt_bool(pre_in, "edgeLineart"),
    }

    mode = trace_in.get("mode")
    if mode not in ("calligraphy", "graphic"):
        mode = None
    depth_num = _opt_num(trace_in.get("depth"), 0, 100)
    cc_num = _opt_num(trace_in.get("colorCount"), 2, 24)
    trace = {
        "mode": mode,
        "depth": int(round(depth_num)) if depth_num is not None else None,
        "colorCount": int(round(cc_num)) if cc_num is not None else None,
    }

    clean_ops: List[Dict[str, Any]] = []
    for item in ops_in[:10]:
        if not isinstance(item, dict):
            continue
        op = str(item.get("op") or "").strip()
        if op == "recolor":
            clean_ops.append({"op": "recolor", "color": _normalize_hex_color(item.get("color"), "#111111")})
        elif op == "toStroke":
            w_val = _opt_num(item.get("width"), 0.5, 24.0)
            clean_ops.append({
                "op": "toStroke",
                "color": _normalize_hex_color(item.get("color"), "#111111"),
                "width": round(w_val if w_val is not None else 2.0, 1),
                "dash": item.get("dash") if isinstance(item.get("dash"), bool) else False,
            })
        elif op == "addOutline":
            w_val = _opt_num(item.get("width"), 1.0, 32.0)
            clean_ops.append({
                "op": "addOutline",
                "color": _normalize_hex_color(item.get("color"), "#ffffff"),
                "width": round(w_val if w_val is not None else 4.0, 1),
            })
        elif op == "cutout":
            shape = str(item.get("shape") or "triangle").strip().lower()
            if shape not in ALLOWED_SHAPES:
                shape = "triangle"
            cnt_num = _opt_num(item.get("count"), 1, 200)
            size_val = _opt_num(item.get("size"), 4.0, 80.0)
            md_val = _opt_num(item.get("minDistance"), 4.0, 120.0)
            clean_ops.append({
                "op": "cutout",
                "shape": shape,
                "count": int(round(cnt_num)) if cnt_num is not None else 15,
                "size": round(size_val, 1) if size_val is not None else None,
                "minDistance": round(md_val, 1) if md_val is not None else None,
            })
        elif op == "cleanSmall":
            area_num = _opt_num(item.get("minArea"), 4, 2000)
            clean_ops.append({"op": "cleanSmall", "minArea": int(round(area_num)) if area_num is not None else 40})
        elif op == "invertColors":
            clean_ops.append({"op": "invertColors"})

    return {"preprocess": preprocess, "trace": trace, "vectorOps": clean_ops}


def _extract_svg_block(text: str) -> str:
    cleaned = _strip_markdown_fences(text)
    cleaned = re.sub(r"<\?xml[\s\S]*?\?>", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<!--[\s\S]*?-->", "", cleaned)
    m = re.search(r"<svg\b[\s\S]*?</svg>", cleaned, re.IGNORECASE)
    if not m:
        raise ValueError("模型返回内容中未检测到完整的 <svg>...</svg> 标签")
    return m.group(0).strip()


def _sanitize_and_validate_svg(raw_model_text: str, original_svg: str) -> Tuple[str, int]:
    svg_block = _extract_svg_block(raw_model_text)
    for tag in ("script", "foreignObject", "iframe", "object", "embed"):
        svg_block = re.sub(rf"<{tag}\b[^>]*>[\s\S]*?</{tag}>", "", svg_block, flags=re.IGNORECASE)
        svg_block = re.sub(rf"<{tag}\b[^>]*/?>", "", svg_block, flags=re.IGNORECASE)
    svg_block = re.sub(r"&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)", "&amp;", svg_block)

    svg_open = re.match(r"<svg\b([^>]*)>", svg_block, re.IGNORECASE)
    if svg_open and not re.search(r"\bxmlns\s*=", svg_open.group(1), re.IGNORECASE):
        svg_block = f'<svg xmlns="{SVG_NS}"{svg_open.group(1)}>{svg_block[svg_open.end():]}'

    try:
        root = ET.fromstring(svg_block)
    except ET.ParseError as exc:
        raise ValueError(f"模型返回的 SVG XML 格式不合法：{exc}") from exc

    if _local_tag(root.tag) != "svg":
        raise ValueError(f"模型返回根节点不是 <svg>（实际为 <{_local_tag(root.tag)}>）")

    def _clean_node(elem: ET.Element) -> None:
        if "}" not in elem.tag:
            elem.tag = f"{{{SVG_NS}}}{elem.tag}"
        for child in list(elem):
            if _local_tag(child.tag) in DANGEROUS_TAGS:
                elem.remove(child)
            else:
                _clean_node(child)
        for attr_key in list(elem.attrib.keys()):
            key_local = attr_key.split("}", 1)[-1].lower()
            val_low = (elem.attrib.get(attr_key) or "").strip().lower()
            if key_local.startswith("on"):
                del elem.attrib[attr_key]
            elif key_local in ("href", "src", "action", "formaction") and (
                val_low.startswith("javascript:")
                or val_low.startswith("vbscript:")
                or val_low.startswith("data:text/html")
            ):
                del elem.attrib[attr_key]
            elif key_local == "style" and ("javascript:" in val_low or "expression(" in val_low):
                del elem.attrib[attr_key]

    _clean_node(root)
    if "viewBox" not in root.attrib and "viewbox" not in {k.lower() for k in root.attrib}:
        orig_vb = _extract_attr(original_svg, "viewBox")
        if orig_vb:
            root.set("viewBox", orig_vb)

    geom_count = sum(1 for el in root.iter() if _local_tag(el.tag) in GEOM_TAGS)
    return ET.tostring(root, encoding="unicode"), geom_count


def _ollama_request_json(
    url: str,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    timeout: int = 10,
) -> Tuple[int, Dict[str, Any]]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with _LOCAL_OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, (json.loads(raw) if raw.strip() else {})


def _list_ollama_models(ollama_url: str, timeout: int = 4) -> List[str]:
    try:
        _, data = _ollama_request_json(f"{ollama_url}/api/tags", method="GET", timeout=timeout)
        return [str(m.get("name", "")).strip() for m in data.get("models", []) if isinstance(m, dict) and m.get("name")]
    except Exception:
        return []


def _list_loaded_models(ollama_url: str, timeout: int = 3) -> List[str]:
    try:
        _, data = _ollama_request_json(f"{ollama_url}/api/ps", method="GET", timeout=timeout)
        return [str(m.get("name", "")).strip() for m in data.get("models", []) if isinstance(m, dict) and m.get("name")]
    except Exception:
        return []


def _resolve_model(requested: str, ollama_url: str, default_model: str) -> str:
    """智能对齐模型名：优先复用显存已加载的同别名模型，避免无谓的 55s 冷启动切换。"""
    target = (requested or default_model).strip() or default_model
    target_key = _norm_model_key(target)
    installed = _list_ollama_models(ollama_url)
    loaded = _list_loaded_models(ollama_url)

    # 1. 显存里如果已有完全一致或同别名模型，直接复用
    for m in loaded:
        if m == target or (target_key and _norm_model_key(m) == target_key):
            return m

    # 2. 已安装列表中精确匹配
    if target in installed:
        return target

    # 3. 已安装列表中别名归一化匹配（gemma4:e4b <-> gemma4-e4b:latest）
    for m in installed:
        if target_key and _norm_model_key(m) == target_key:
            return m

    # 4. 兜底：若默认模型存在则返回默认模型，否则原样透传
    if default_model in installed:
        return default_model
    return target


@dataclass
class ProxyConfig:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    ollama_url: str = DEFAULT_OLLAMA_URL
    model: str = DEFAULT_MODEL
    timeout: int = DEFAULT_TIMEOUT
    intent_timeout: int = DEFAULT_INTENT_TIMEOUT
    num_ctx: int = DEFAULT_NUM_CTX
    intent_num_ctx: int = DEFAULT_INTENT_NUM_CTX
    intent_num_predict: int = DEFAULT_INTENT_NUM_PREDICT
    keep_alive: Union[int, str] = _parse_keep_alive(DEFAULT_KEEP_ALIVE)
    max_svg_chars: int = DEFAULT_MAX_SVG_CHARS


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


def make_handler(cfg: ProxyConfig):
    class SvgProxyHandler(BaseHTTPRequestHandler):
        server_version = f"VectorStudioSvgProxy/{PROXY_VERSION}"
        timeout = 30

        def _set_cors_headers(self) -> None:
            raw_origin = self.headers.get("Origin")
            origin = raw_origin.replace("\r", "").replace("\n", "").strip() if raw_origin else ""
            if origin and _is_origin_allowed(origin, ALLOWED_ORIGINS):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header(
                    "Access-Control-Allow-Headers",
                    "Content-Type, Accept, X-Requested-With, Access-Control-Request-Private-Network",
                )
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Access-Control-Max-Age", "600")
            elif not origin:
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

        def _send_json(self, status_code: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self._set_cors_headers()
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                print(f"[{time.strftime('%H:%M:%S')}] 客户端已断开连接，忽略响应写入", flush=True)

        def _read_json_body(self) -> Optional[Dict[str, Any]]:
            cl_header = self.headers.get("Content-Length")
            if cl_header is None:
                self._send_json(400, {"ok": False, "error": "缺少 Content-Length 请求头"})
                return None
            try:
                length = int(cl_header)
            except ValueError:
                self._send_json(400, {"ok": False, "error": "无效的 Content-Length 请求头"})
                return None
            if length <= 0:
                self._send_json(400, {"ok": False, "error": "请求体为空"})
                return None
            if length > MAX_BODY_BYTES:
                self._send_json(413, {"ok": False, "error": "请求体超过 2MB 上限"})
                return None
            try:
                raw = self.rfile.read(length).decode("utf-8")
                body = json.loads(raw)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": f"请求 JSON 解析失败：{exc}"})
                return None
            if not isinstance(body, dict):
                self._send_json(400, {"ok": False, "error": "请求 JSON 必须是对象"})
                return None
            return body

        def _send_ollama_error(self, exc: Exception, label: str, timeout_sec: int) -> None:
            if isinstance(exc, urllib.error.HTTPError):
                detail = str(exc.reason or "").strip()
                self._send_json(502, {"ok": False, "error": f"Ollama 返回错误（HTTP {exc.code}）：{detail[:260]}"})
            elif isinstance(exc, (socket.timeout, TimeoutError)):
                self._send_json(504, {"ok": False, "error": f"{label}超时（>{timeout_sec}s），请重试或先预热模型"})
            elif isinstance(exc, (http.client.RemoteDisconnected, ConnectionResetError)):
                self._send_json(503, {"ok": False, "error": "Ollama 连接异常断开（可能刚重启或加载中断），请稍候重试"})
            elif isinstance(exc, (urllib.error.URLError, ConnectionError)):
                self._send_json(503, {"ok": False, "error": f"无法连接本地 Ollama（{cfg.ollama_url}）：{exc}"})
            else:
                self._send_json(500, {"ok": False, "error": f"{label}异常：{exc}"})

        def log_message(self, fmt: str, *args: Any) -> None:
            print(f"[{time.strftime('%H:%M:%S')}] {self.address_string()} - {fmt % args}", flush=True)

        def do_OPTIONS(self) -> None:
            try:
                self.send_response(204)
                self._set_cors_headers()
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/api/health":
                self._handle_health()
                return
            if path == "/api/tags":
                models = _list_ollama_models(cfg.ollama_url)
                self._send_json(200, {"models": [{"name": n} for n in models]})
                return
            if path == "/api/ps":
                loaded = _list_loaded_models(cfg.ollama_url)
                self._send_json(200, {"models": [{"name": n} for n in loaded]})
                return
            if path == "/":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "service": f"墨矢工坊 · Ollama SVG 智能意图代理 v{PROXY_VERSION}",
                        "endpoints": ["/api/health", "/api/tags", "/api/ps", "/api/parse-intent", "/api/refine-svg"],
                        "default_model": cfg.model,
                        "ollama_url": cfg.ollama_url,
                    },
                )
                return
            self._send_json(404, {"ok": False, "error": f"未找到接口：{path}"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/api/parse-intent":
                self._handle_parse_intent()
                return
            if path == "/api/refine-svg":
                self._handle_refine_svg()
                return
            self._send_json(404, {"ok": False, "error": f"未找到接口：{path}"})

        def _handle_health(self) -> None:
            try:
                _, data = _ollama_request_json(f"{cfg.ollama_url}/api/tags", method="GET", timeout=5)
                models = [str(m.get("name", "")).strip() for m in data.get("models", []) if isinstance(m, dict) and m.get("name")]
                loaded = _list_loaded_models(cfg.ollama_url, timeout=3)
                resolved_default = _resolve_model(cfg.model, cfg.ollama_url, cfg.model)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "version": PROXY_VERSION,
                        "proxy": "running",
                        "ollama_reachable": True,
                        "ollama_url": cfg.ollama_url,
                        "default_model": resolved_default,
                        "model_available": resolved_default in models,
                        "installed_models": models,
                        "loaded_models": loaded,
                        "config": {
                            "intent_timeout": cfg.intent_timeout,
                            "intent_num_ctx": cfg.intent_num_ctx,
                            "intent_num_predict": cfg.intent_num_predict,
                            "num_ctx": cfg.num_ctx,
                            "keep_alive": cfg.keep_alive,
                        },
                        "message": f"代理 v{PROXY_VERSION} 已连通（默认：{resolved_default}，热驻留：{len(loaded)}）",
                    },
                )
            except Exception as exc:
                self._send_json(
                    503,
                    {
                        "ok": False,
                        "proxy": "running",
                        "ollama_reachable": False,
                        "error": f"无法连接 Ollama（{cfg.ollama_url}）：{exc}",
                    },
                )

        def _call_ollama_chat(
            self,
            model: str,
            messages: List[Dict[str, str]],
            timeout: int,
            num_ctx: int = 2048,
            num_predict: int = 384,
            force_json: bool = False,
        ) -> str:
            payload: Dict[str, Any] = {
                "model": model,
                "stream": False,
                "think": False,
                "keep_alive": cfg.keep_alive,
                "messages": messages,
                "options": {
                    "temperature": 0.1,
                    "repeat_penalty": 1.0,
                    "num_ctx": num_ctx,
                    "num_predict": num_predict,
                },
            }
            if force_json:
                payload["format"] = "json"

            chat_url = f"{cfg.ollama_url}/api/chat"
            try:
                _, resp_data = _ollama_request_json(chat_url, method="POST", payload=payload, timeout=timeout)
            except urllib.error.HTTPError as http_exc:
                err_text = http_exc.read().decode("utf-8", errors="replace")
                if http_exc.code == 400 and ("think" in err_text.lower() or "format" in err_text.lower()):
                    payload.pop("think", None)
                    payload.pop("format", None)
                    _, resp_data = _ollama_request_json(chat_url, method="POST", payload=payload, timeout=timeout)
                else:
                    raise urllib.error.HTTPError(
                        http_exc.url, http_exc.code, err_text or http_exc.reason, http_exc.headers, None
                    ) from http_exc

            content = ""
            if isinstance(resp_data.get("message"), dict):
                content = str(resp_data["message"].get("content") or "")
            if not content and "response" in resp_data:
                content = str(resp_data.get("response") or "")
            return content

        def _handle_parse_intent(self) -> None:
            t0 = time.monotonic()
            body = self._read_json_body()
            if body is None:
                return

            prompt = str(body.get("prompt") or "").strip()
            if not prompt:
                self._send_json(400, {"ok": False, "error": "请输入口语化修改指令"})
                return

            raw_model = str(body.get("model") or cfg.model).strip()
            model = _resolve_model(raw_model, cfg.ollama_url, cfg.model)
            current_state = body.get("currentState") if isinstance(body.get("currentState"), dict) else {}
            user_msg = (
                f"当前工具箱状态：{json.dumps(current_state, ensure_ascii=False)}\n"
                f"用户口语指令：{prompt}\n"
                "请只输出严格符合规则的 JSON 对象（未提及字段必须为 null）："
            )

            print(
                f"解析意图 | 请求={raw_model} -> 实际={model} | ctx={cfg.intent_num_ctx} | timeout={cfg.intent_timeout}s | 指令={prompt}",
                flush=True,
            )
            try:
                content = self._call_ollama_chat(
                    model=model,
                    messages=[
                        {"role": "system", "content": INTENT_SYSTEM_PROMPT},
                        {"role": "user", "content": user_msg},
                    ],
                    timeout=cfg.intent_timeout,
                    num_ctx=cfg.intent_num_ctx,
                    num_predict=cfg.intent_num_predict,
                    force_json=True,
                )
            except Exception as exc:
                self._send_ollama_error(exc, "意图解析", cfg.intent_timeout)
                return

            try:
                raw_json = _extract_json_block(content)
                intent = _sanitize_intent(raw_json)
            except Exception as exc:
                self._send_json(422, {"ok": False, "error": f"AI 返回的 JSON 无效：{exc}"})
                return

            elapsed_ms = int((time.monotonic() - t0) * 1000)
            print(f"意图完成 | 耗时={elapsed_ms / 1000:.2f}s | ops={len(intent['vectorOps'])}", flush=True)
            self._send_json(200, {"ok": True, "intent": intent, "model": model, "duration_ms": elapsed_ms})

        def _handle_refine_svg(self) -> None:
            t0 = time.monotonic()
            body = self._read_json_body()
            if body is None:
                return

            svg_in = str(body.get("svg") or "").strip()
            if not svg_in or "<svg" not in svg_in.lower():
                self._send_json(400, {"ok": False, "error": "缺少有效的 SVG 内容"})
                return
            if len(svg_in) > cfg.max_svg_chars:
                self._send_json(413, {"ok": False, "error": f"SVG 过长（>{cfg.max_svg_chars} 字符）"})
                return

            mode = str(body.get("mode") or "graphic").strip().lower()
            if mode not in DEFAULT_MODE_PROMPTS:
                mode = "graphic"
            raw_model = str(body.get("model") or cfg.model).strip()
            model = _resolve_model(raw_model, cfg.ollama_url, cfg.model)
            custom_prompt = str(body.get("prompt") or "").strip()
            task_prompt = custom_prompt if custom_prompt else DEFAULT_MODE_PROMPTS[mode]

            try:
                content = self._call_ollama_chat(
                    model=model,
                    messages=[
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": f"{task_prompt}\n\n{svg_in}"},
                    ],
                    timeout=cfg.timeout,
                    num_ctx=cfg.num_ctx,
                    num_predict=8192,
                    force_json=False,
                )
            except Exception as exc:
                self._send_ollama_error(exc, "SVG 精修", cfg.timeout)
                return

            try:
                refined_svg, path_count = _sanitize_and_validate_svg(content, svg_in)
            except ValueError as exc:
                self._send_json(422, {"ok": False, "error": f"AI 输出未通过 SVG 校验：{exc}"})
                return

            elapsed_ms = int((time.monotonic() - t0) * 1000)
            self._send_json(
                200,
                {
                    "ok": True,
                    "svg": refined_svg,
                    "model": model,
                    "mode": mode,
                    "path_count": path_count,
                    "duration_ms": elapsed_ms,
                },
            )

    return SvgProxyHandler


def parse_args() -> ProxyConfig:
    parser = argparse.ArgumentParser(description=f"墨矢工坊 · 本地 Ollama SVG 智能意图代理 v{PROXY_VERSION}")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--ollama-url", default=DEFAULT_OLLAMA_URL)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    parser.add_argument("--intent-timeout", type=int, default=DEFAULT_INTENT_TIMEOUT)
    parser.add_argument("--num-ctx", type=int, default=DEFAULT_NUM_CTX)
    parser.add_argument("--intent-num-ctx", type=int, default=DEFAULT_INTENT_NUM_CTX)
    parser.add_argument("--intent-num-predict", type=int, default=DEFAULT_INTENT_NUM_PREDICT)
    parser.add_argument("--keep-alive", default=DEFAULT_KEEP_ALIVE)
    parser.add_argument("--max-svg-chars", type=int, default=DEFAULT_MAX_SVG_CHARS)
    args = parser.parse_args()
    return ProxyConfig(
        host=args.host,
        port=args.port,
        ollama_url=args.ollama_url,
        model=args.model,
        timeout=args.timeout,
        intent_timeout=args.intent_timeout,
        num_ctx=args.num_ctx,
        intent_num_ctx=args.intent_num_ctx,
        intent_num_predict=args.intent_num_predict,
        keep_alive=_parse_keep_alive(args.keep_alive),
        max_svg_chars=args.max_svg_chars,
    )


def main() -> None:
    cfg = parse_args()
    handler = make_handler(cfg)
    try:
        server = ReusableThreadingHTTPServer((cfg.host, cfg.port), handler)
    except OSError as exc:
        if exc.errno in (errno.EADDRINUSE, 10048):
            print(f"[错误] 端口 {cfg.port} 已被占用，请先结束旧的 python.exe 进程。", file=sys.stderr)
        else:
            print(f"[错误] 无法绑定 {cfg.host}:{cfg.port} —— {exc}", file=sys.stderr)
        sys.exit(1)

    print("=" * 60)
    print(f"  墨矢工坊 · Ollama 智能意图代理 v{PROXY_VERSION} 已启动")
    print(f"  代理监听地址 : http://{cfg.host}:{cfg.port}")
    print(f"  Ollama 地址  : {cfg.ollama_url}（已强制直连）")
    print(f"  默认模型     : {cfg.model}（支持别名自动对齐与 /api/ps 热模型复用）")
    print(
        f"  意图参数     : ctx={cfg.intent_num_ctx} | predict={cfg.intent_num_predict} "
        f"| timeout={cfg.intent_timeout}s | keep_alive={cfg.keep_alive}"
    )
    print("  支持接口     : /api/health | /api/tags | /api/ps | /api/parse-intent | /api/refine-svg")
    print("=" * 60, flush=True)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭代理服务...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
