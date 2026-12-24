#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
墨矢工坊 (Vector Studio) · 本地 Ollama SVG 语义精修代理服务

特性：
- 仅使用 Python 3 标准库（零第三方依赖）
- 默认监听 http://127.0.0.1:8787
- 完整支持 CORS 与 Chromium Private Network Access (PNA) 预检
  （兼容 GitHub Pages HTTPS 页面、localhost 以及 file:// 的 Origin: null）
- 默认连接 http://127.0.0.1:11434，默认模型 gemma4:e4b
- 针对 RTX 2060 Super 8G / GTX 1660 Ti 6G 优化上下文与超时参数
- 输出前自动剔除 Markdown 围栏/注释、规范命名空间、执行安全清洗并校验 XML 有效性
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

# 确保 Windows 控制台 UTF-8 输出不乱码
for _stream in (sys.stdout, sys.stderr):
    try:
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

DEFAULT_HOST = os.environ.get("SVG_PROXY_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("SVG_PROXY_PORT", os.environ.get("PORT", "8787")))
DEFAULT_OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
DEFAULT_MODEL = os.environ.get("MODEL", os.environ.get("OLLAMA_MODEL", "gemma4:e4b")).strip()
DEFAULT_TIMEOUT = int(os.environ.get("REQUEST_TIMEOUT", "180"))
DEFAULT_NUM_CTX = int(os.environ.get("OLLAMA_NUM_CTX", "12288"))
DEFAULT_MAX_SVG_CHARS = int(os.environ.get("MAX_SVG_CHARS", "60000"))
MAX_BODY_BYTES = 2 * 1024 * 1024  # 2 MB 请求体上限

SYSTEM_PROMPT = (
    "你是专业的 SVG 矢量图形精修工程师。"
    "你的任务是优化用户提供的描摹 SVG 代码，改善路径语义结构、几何平滑度与噪点清理。"
    "严格遵守以下规则：\n"
    "1. 只输出完整、合法的纯 SVG 代码，必须以 <svg 开头、以 </svg> 结尾。\n"
    "2. 严禁输出任何 Markdown 代码块围栏（如 ```svg）、注释、前后解释或多余文字。\n"
    "3. 保留原始 viewBox、宽高比例、透明背景（不要添加整张画布的纯白背景矩形）。\n"
    "4. 严禁包含 <script>、<foreignObject>、<iframe>、<object>、<embed> 或任何 on* 事件属性。\n"
    "5. 尽量使用标准的 <path> 及基础几何图元，颜色属性保持明确（rgb(...) 或 #rrggbb），"
    "以便后续直接导出为 Illustrator (.ai) 和透明底 PNG。"
)

DEFAULT_MODE_PROMPTS = {
    "graphic": (
        "当前为【彩色图形/导视图标】模式。请在不改变主体语义与原有配色的前提下，"
        "精简冗余抖动节点、清理极小孤立碎点路径、改善对称性与曲线流畅度，"
        "保持透明背景与原有 viewBox。"
    ),
    "calligraphy": (
        "当前为【书法水墨】模式。请保留毛笔起笔、收笔、提按顿挫与飞白特征，"
        "仅清理多余孤立微粒噪点与明显锯齿毛刺，统一墨色为纯净深色（如 rgb(0,0,0)），"
        "严禁添加背景底色，保持原有 viewBox。"
    ),
}

DANGEROUS_TAGS = {"script", "foreignobject", "iframe", "object", "embed", "audio", "video"}
GEOM_TAGS = {"path", "circle", "rect", "ellipse", "polygon", "polyline", "line"}
SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"

# 注册空前缀作为 SVG 默认命名空间，避免 ElementTree 输出破坏预览的 ns0: 前缀
ET.register_namespace("", SVG_NS)
ET.register_namespace("xlink", XLINK_NS)


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1].lower()
    return tag.lower()


def _extract_attr(svg_text: str, attr_name: str) -> Optional[str]:
    m = re.search(
        rf'<svg\b[^>]*\b{re.escape(attr_name)}\s*=\s*["\']([^"\']+)["\']',
        svg_text,
        re.IGNORECASE,
    )
    return m.group(1).strip() if m else None


def _strip_markdown_fences(text: str) -> str:
    s = (text or "").strip()
    # 移除 <think>...</think> 推理标签（如模型偶发输出）
    s = re.sub(r"<think>[\s\S]*?</think>", "", s, flags=re.IGNORECASE).strip()
    # 提取 fenced code block 内容
    fence = re.search(r"```(?:svg|xml|html)?\s*([\s\S]*?)```", s, re.IGNORECASE)
    if fence:
        s = fence.group(1).strip()
    else:
        s = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()


def _extract_svg_block(text: str) -> str:
    cleaned = _strip_markdown_fences(text)
    # 剔除 XML 声明与 HTML/XML 注释，防止注释中出现干扰字符或 </svg>
    cleaned = re.sub(r"<\?xml[\s\S]*?\?>", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<!--[\s\S]*?-->", "", cleaned)
    m = re.search(r"<svg\b[\s\S]*?</svg>", cleaned, re.IGNORECASE)
    if not m:
        raise ValueError("模型返回内容中未检测到完整的 <svg>...</svg> 标签")
    return m.group(0).strip()


def _sanitize_and_validate_svg(raw_model_text: str, original_svg: str) -> Tuple[str, int]:
    """剥离围栏/注释、安全清洗危险标签与事件属性、补齐 SVG 命名空间并校验 XML 有效性。"""
    svg_block = _extract_svg_block(raw_model_text)

    # 预清洗明显危险的标签块，避免解析异常
    for tag in ("script", "foreignObject", "iframe", "object", "embed"):
        svg_block = re.sub(
            rf"<{tag}\b[^>]*>[\s\S]*?</{tag}>",
            "",
            svg_block,
            flags=re.IGNORECASE,
        )
        svg_block = re.sub(rf"<{tag}\b[^>]*/?>", "", svg_block, flags=re.IGNORECASE)

    # 预转义常见裸 & 字符（保留合法 XML 实体）
    svg_block = re.sub(r"&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)", "&amp;", svg_block)

    # 如果模型漏写了 xmlns="http://www.w3.org/2000/svg"，在解析前直接补上，
    # 这样所有子元素 (<g>, <path> 等) 都会正确继承 SVG 默认命名空间，不会产生 xmlns="" 或 ns0:
    svg_open = re.match(r"<svg\b([^>]*)>", svg_block, re.IGNORECASE)
    if svg_open and not re.search(r'\bxmlns\s*=', svg_open.group(1), re.IGNORECASE):
        svg_block = f'<svg xmlns="{SVG_NS}"{svg_open.group(1)}>{svg_block[svg_open.end():]}'

    try:
        root = ET.fromstring(svg_block)
    except ET.ParseError as exc:
        raise ValueError(f"模型返回的 SVG XML 格式不合法：{exc}") from exc

    if _local_tag(root.tag) != "svg":
        raise ValueError(f"模型返回根节点不是 <svg>（实际为 <{_local_tag(root.tag)}>）")

    # 递归移除危险节点/属性，同时将漏命名空间的节点统一归入 SVG_NS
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
            val = (elem.attrib.get(attr_key) or "").strip()
            val_low = val.lower()

            # 剔除所有 on* 事件属性
            if key_local.startswith("on"):
                del elem.attrib[attr_key]
                continue
            # 剔除 javascript: / vbscript: / data:text/html 链接
            if key_local in ("href", "src", "action", "formaction"):
                if (
                    val_low.startswith("javascript:")
                    or val_low.startswith("vbscript:")
                    or val_low.startswith("data:text/html")
                ):
                    del elem.attrib[attr_key]
                    continue
            # 清理 style 中可能出现的 expression / javascript:
            if key_local == "style" and ("javascript:" in val_low or "expression(" in val_low):
                del elem.attrib[attr_key]

    _clean_node(root)

    # 若模型丢失了原始 viewBox，则从原 SVG 补回
    if "viewBox" not in root.attrib and "viewbox" not in {k.lower() for k in root.attrib}:
        orig_vb = _extract_attr(original_svg, "viewBox")
        if orig_vb:
            root.set("viewBox", orig_vb)

    # 统计保留的矢量图元数量
    geom_count = sum(1 for el in root.iter() if _local_tag(el.tag) in GEOM_TAGS)

    serialized = ET.tostring(root, encoding="unicode")
    return serialized, geom_count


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
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, (json.loads(raw) if raw.strip() else {})


def _list_ollama_models(ollama_url: str, timeout: int = 4) -> List[str]:
    try:
        _, data = _ollama_request_json(f"{ollama_url}/api/tags", method="GET", timeout=timeout)
        return [
            str(m.get("name", "")).strip()
            for m in data.get("models", [])
            if isinstance(m, dict) and m.get("name")
        ]
    except Exception:
        return []


def _match_model_installed(target_model: str, installed: List[str]) -> bool:
    if not target_model:
        return False
    t = target_model.strip().lower()
    t_base = t.split(":", 1)[0]
    for name in installed:
        n = name.strip().lower()
        if n == t:
            return True
        if ":" not in t and n == f"{t_base}:latest":
            return True
    return False


class ProxyConfig:
    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        ollama_url: str = DEFAULT_OLLAMA_URL,
        model: str = DEFAULT_MODEL,
        timeout: int = DEFAULT_TIMEOUT,
        num_ctx: int = DEFAULT_NUM_CTX,
        max_svg_chars: int = DEFAULT_MAX_SVG_CHARS,
    ) -> None:
        self.host = host
        self.port = port
        self.ollama_url = ollama_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.num_ctx = num_ctx
        self.max_svg_chars = max_svg_chars


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def make_handler(cfg: ProxyConfig):
    class SvgProxyHandler(BaseHTTPRequestHandler):
        server_version = "VectorStudioSvgProxy/1.1"

        def _set_cors_headers(self) -> None:
            raw_origin = self.headers.get("Origin")
            origin = raw_origin.replace("\r", "").replace("\n", "").strip() if raw_origin else ""
            # 回显明确 Origin（包含 GitHub Pages HTTPS、localhost 及 file:// 的 "null"），
            # 且不下发 Access-Control-Allow-Credentials，确保符合 Chromium PNA 规范
            if origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            else:
                self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Content-Type, Accept, X-Requested-With, Access-Control-Request-Private-Network",
            )
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Access-Control-Max-Age", "600")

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
                # 前端主动取消/超时断开连接时静默忽略，避免刷屏 traceback
                print(f"[{time.strftime('%H:%M:%S')}] 客户端已断开连接，忽略响应写入", flush=True)

        def log_message(self, fmt: str, *args: Any) -> None:
            ts = time.strftime("%H:%M:%S")
            print(f"[{ts}] {self.address_string()} - {fmt % args}", flush=True)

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
            if path == "/":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "service": "墨矢工坊 · Ollama SVG 精修本地代理",
                        "endpoints": ["/api/health", "/api/refine-svg"],
                        "default_model": cfg.model,
                        "ollama_url": cfg.ollama_url,
                        "max_svg_chars": cfg.max_svg_chars,
                    },
                )
                return
            self._send_json(404, {"ok": False, "error": f"未找到接口：{path}"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/api/refine-svg":
                self._handle_refine_svg()
                return
            self._send_json(404, {"ok": False, "error": f"未找到接口：{path}"})

        def _handle_health(self) -> None:
            tags_url = f"{cfg.ollama_url}/api/tags"
            try:
                _, data = _ollama_request_json(tags_url, method="GET", timeout=5)
                models = [
                    str(m.get("name", "")).strip()
                    for m in data.get("models", [])
                    if isinstance(m, dict) and m.get("name")
                ]
                model_ready = _match_model_installed(cfg.model, models)
                if model_ready:
                    msg = f"代理与 Ollama 已连通，默认模型 {cfg.model} 可用"
                elif models:
                    preview = "、".join(models[:6])
                    msg = (
                        f"Ollama 已连通，但未检测到默认模型 {cfg.model}。"
                        f"当前已安装：{preview}。如需使用默认模型，请执行：ollama pull {cfg.model}"
                    )
                else:
                    msg = f"Ollama 已连通，但本机尚未拉取任何模型，请执行：ollama pull {cfg.model}"
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "proxy": "running",
                        "ollama_reachable": True,
                        "ollama_url": cfg.ollama_url,
                        "default_model": cfg.model,
                        "model_available": model_ready,
                        "installed_models": models,
                        "max_svg_chars": cfg.max_svg_chars,
                        "message": msg,
                    },
                )
            except (urllib.error.URLError, ConnectionError, TimeoutError, socket.timeout) as exc:
                self._send_json(
                    503,
                    {
                        "ok": False,
                        "proxy": "running",
                        "ollama_reachable": False,
                        "ollama_url": cfg.ollama_url,
                        "default_model": cfg.model,
                        "model_available": False,
                        "installed_models": [],
                        "max_svg_chars": cfg.max_svg_chars,
                        "error": f"代理已运行，但无法连接 Ollama（{cfg.ollama_url}）：请确认 Ollama 已启动。({exc})",
                    },
                )
            except Exception as exc:
                self._send_json(
                    500,
                    {
                        "ok": False,
                        "proxy": "running",
                        "ollama_reachable": False,
                        "error": f"健康检查异常：{exc}",
                    },
                )

        def _handle_refine_svg(self) -> None:
            t0 = time.monotonic()
            cl_header = self.headers.get("Content-Length")
            if cl_header is None:
                te = (self.headers.get("Transfer-Encoding") or "").lower()
                if "chunked" in te:
                    self._send_json(411, {"ok": False, "error": "暂不支持 chunked 传输，请携带 Content-Length 请求头"})
                    return
                self._send_json(400, {"ok": False, "error": "缺少 Content-Length 请求头"})
                return

            try:
                length = int(cl_header)
            except ValueError:
                self._send_json(400, {"ok": False, "error": "无效的 Content-Length 请求头"})
                return

            if length <= 0:
                self._send_json(400, {"ok": False, "error": "请求体为空"})
                return
            if length > MAX_BODY_BYTES:
                self._send_json(
                    413,
                    {"ok": False, "error": "请求体超过 2MB 上限，请缩小框选范围或调高平滑度后重试"},
                )
                return

            try:
                raw_bytes = self.rfile.read(length)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

            try:
                raw_body = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                self._send_json(400, {"ok": False, "error": "请求体编码错误：必须为合法的 UTF-8"})
                return

            try:
                body = json.loads(raw_body)
            except json.JSONDecodeError as exc:
                self._send_json(400, {"ok": False, "error": f"请求体不是有效的 JSON：{exc.msg}"})
                return

            if not isinstance(body, dict):
                self._send_json(400, {"ok": False, "error": "请求 JSON 必须是对象"})
                return

            svg_in = str(body.get("svg") or "").strip()
            if not svg_in or "<svg" not in svg_in.lower():
                self._send_json(400, {"ok": False, "error": "缺少有效的 SVG 内容"})
                return

            if len(svg_in) > cfg.max_svg_chars:
                self._send_json(
                    413,
                    {
                        "ok": False,
                        "error": (
                            f"当前 SVG 过长（{len(svg_in)} 字符，上限 {cfg.max_svg_chars} 字符）。"
                            "为兼容 6G/8G 显存并防止超时，请先使用「框选局部」、"
                            "调高「平滑与纠偏力度」或减少「色彩分层数量」后再精修。"
                        ),
                    },
                )
                return

            mode = str(body.get("mode") or "graphic").strip().lower()
            if mode not in DEFAULT_MODE_PROMPTS:
                mode = "graphic"

            model = str(body.get("model") or cfg.model).strip() or cfg.model
            custom_prompt = str(body.get("prompt") or "").strip()
            task_prompt = custom_prompt if custom_prompt else DEFAULT_MODE_PROMPTS[mode]

            user_message = (
                f"{task_prompt}\n\n"
                "请直接返回精修后的完整 <svg>...</svg> 代码，不要附带任何解释或 Markdown 围栏：\n"
                f"{svg_in}"
            )

            chat_url = f"{cfg.ollama_url}/api/chat"
            payload: Dict[str, Any] = {
                "model": model,
                "stream": False,
                "think": False,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_message},
                ],
                "options": {
                    "temperature": 0.15,
                    "repeat_penalty": 1.0,
                    "num_ctx": cfg.num_ctx,
                    "num_predict": 8192,
                },
            }

            print(
                f"开始精修 | 模型={model} | 模式={mode} | 输入={len(svg_in)} 字符 | num_ctx={cfg.num_ctx}",
                flush=True,
            )

            try:
                try:
                    _, resp_data = _ollama_request_json(
                        chat_url, method="POST", payload=payload, timeout=cfg.timeout
                    )
                except urllib.error.HTTPError as http_exc:
                    err_text = http_exc.read().decode("utf-8", errors="replace")
                    # 若当前 Ollama 版本不支持 think 参数，自动降级重试一次
                    if http_exc.code == 400 and "think" in err_text.lower():
                        payload.pop("think", None)
                        _, resp_data = _ollama_request_json(
                            chat_url, method="POST", payload=payload, timeout=cfg.timeout
                        )
                    else:
                        raise urllib.error.HTTPError(
                            http_exc.url,
                            http_exc.code,
                            err_text or http_exc.reason,
                            http_exc.headers,
                            None,
                        ) from http_exc
            except urllib.error.HTTPError as exc:
                detail = str(exc.reason or "").strip()
                detail_low = detail.lower()
                if exc.code == 404 or "not found" in detail_low or "pull" in detail_low:
                    installed = _list_ollama_models(cfg.ollama_url)
                    extra = (
                        f"（本机已安装：{'、'.join(installed[:6])}）"
                        if installed
                        else ""
                    )
                    msg = f"未找到模型「{model}」{extra}，请先在终端执行：ollama pull {model}"
                    self._send_json(404, {"ok": False, "error": msg, "installed_models": installed})
                else:
                    self._send_json(
                        502,
                        {"ok": False, "error": f"Ollama 返回错误（HTTP {exc.code}）：{detail[:300]}"},
                    )
                return
            except (socket.timeout, TimeoutError):
                self._send_json(
                    504,
                    {
                        "ok": False,
                        "error": (
                            f"请求 Ollama 超时（>{cfg.timeout} 秒）。"
                            "若是刚切换模型或冷启动加载显存，可稍候重试；"
                            "否则建议在左侧框选更小局部、调高「平滑与纠偏力度」减少路径节点，"
                            "或在启动脚本传入 --num-ctx 8192 --timeout 240。"
                        ),
                    },
                )
                return
            except (urllib.error.URLError, ConnectionError) as exc:
                self._send_json(
                    503,
                    {
                        "ok": False,
                        "error": (
                            f"无法连接到本地 Ollama（{cfg.ollama_url}）。"
                            "请确认 Ollama 客户端已启动且端口未被占用。"
                        ),
                        "detail": str(exc),
                    },
                )
                return
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": f"调用 Ollama 时发生异常：{exc}"})
                return

            content = ""
            if isinstance(resp_data.get("message"), dict):
                content = str(resp_data["message"].get("content") or "")
            if not content and "response" in resp_data:
                content = str(resp_data.get("response") or "")

            if not content.strip():
                self._send_json(502, {"ok": False, "error": "Ollama 返回内容为空，请重试或更换精修指令"})
                return

            try:
                refined_svg, path_count = _sanitize_and_validate_svg(content, svg_in)
            except ValueError as exc:
                self._send_json(
                    422,
                    {
                        "ok": False,
                        "error": f"AI 输出未通过 SVG 校验：{exc}（可重试或简化精修指令）",
                    },
                )
                return

            elapsed_ms = int((time.monotonic() - t0) * 1000)
            print(
                f"精修完成 | 耗时={elapsed_ms/1000:.1f}s | 输出={len(refined_svg)} 字符 | 图元={path_count}",
                flush=True,
            )

            self._send_json(
                200,
                {
                    "ok": True,
                    "svg": refined_svg,
                    "model": model,
                    "mode": mode,
                    "path_count": path_count,
                    "original_chars": len(svg_in),
                    "refined_chars": len(refined_svg),
                    "duration_ms": elapsed_ms,
                },
            )

    return SvgProxyHandler


def parse_args() -> ProxyConfig:
    parser = argparse.ArgumentParser(description="墨矢工坊 · 本地 Ollama SVG 语义精修代理")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"监听地址（默认 {DEFAULT_HOST}）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"监听端口（默认 {DEFAULT_PORT}）")
    parser.add_argument(
        "--ollama-url",
        default=DEFAULT_OLLAMA_URL,
        help=f"Ollama 服务地址（默认 {DEFAULT_OLLAMA_URL}）",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"默认模型名称（默认 {DEFAULT_MODEL}）")
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT,
        help=f"单次推理超时秒数（默认 {DEFAULT_TIMEOUT}）",
    )
    parser.add_argument(
        "--num-ctx",
        type=int,
        default=DEFAULT_NUM_CTX,
        help=f"Ollama 上下文长度（默认 {DEFAULT_NUM_CTX}）",
    )
    parser.add_argument(
        "--max-svg-chars",
        type=int,
        default=DEFAULT_MAX_SVG_CHARS,
        help=f"输入 SVG 最大字符数（默认 {DEFAULT_MAX_SVG_CHARS}）",
    )
    args = parser.parse_args()
    return ProxyConfig(
        host=args.host,
        port=args.port,
        ollama_url=args.ollama_url,
        model=args.model,
        timeout=args.timeout,
        num_ctx=args.num_ctx,
        max_svg_chars=args.max_svg_chars,
    )


def main() -> None:
    cfg = parse_args()
    handler = make_handler(cfg)
    try:
        server = ReusableThreadingHTTPServer((cfg.host, cfg.port), handler)
    except OSError as exc:
        in_use = exc.errno in (errno.EADDRINUSE, 10048)
        if in_use:
            print(
                f"[错误] 端口 {cfg.port} 已被占用（可能已有一个代理窗口在运行）。"
                f"\n提示：关闭旧窗口，或使用 --port {cfg.port + 1} 切换端口。",
                file=sys.stderr,
            )
        else:
            print(f"[错误] 无法绑定监听地址 {cfg.host}:{cfg.port} —— {exc}", file=sys.stderr)
        sys.exit(1)

    print("=" * 56)
    print("  墨矢工坊 · Ollama SVG 语义精修本地代理已启动")
    print(f"  代理监听地址 : http://{cfg.host}:{cfg.port}")
    print(f"  Ollama 地址  : {cfg.ollama_url}")
    print(f"  默认模型     : {cfg.model}")
    print(f"  上下文 / 超时: num_ctx={cfg.num_ctx} | timeout={cfg.timeout}s")
    print(f"  SVG 长度上限 : {cfg.max_svg_chars} 字符")
    print("  按 Ctrl+C 停止服务")
    print("=" * 56, flush=True)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭代理服务...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
