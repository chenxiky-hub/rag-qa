"""MCP server：把 /search 包成 knowledge_search 工具，供 Agent 生态（Claude 等）调用。

设计（方案 3.12 的临门一脚）：
- 一核两门：HTTP /search 给传统集成方，MCP 给 Agent 宿主；两者共用同一套
  服务身份认证（SERVICE_SHARED_SECRET 换短令牌）与权限过滤，零业务逻辑重复。
- 协议：JSON-RPC 2.0 over stdio（MCP 规范子集：initialize / tools/list /
  tools/call）。零第三方依赖（纯标准库），避免为协议层引入供应链面。
- 安全：与 HTTP 侧同红线——工具入参只接受 query/top_k/dept_hint(actor 声明)，
  权限以服务端过滤为准；trace_id 由工具生成并回传，Agent 侧可对账。
- 传输：stdio（Claude Desktop 等本地宿主标配）。HTTP SSE 传输待接入方出现再加，
  不预做。

用法：
  python -m scripts.mcp_server            # 前台跑（stdio）
  python -m scripts.mcp_server --selftest # 自检：协议握手+真检索一次，退出码即结果
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request

# ---- 配置装载：与主服务同源（.env）----
# uvicorn 启动时由 dotenv 注入环境变量；MCP server 由宿主（如 Claude Desktop）
# 独立拉起，环境变量未必带——显式装载项目 .env，缺 .env 时保持纯环境变量模式。
try:
    from dotenv import load_dotenv
    _env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if os.path.exists(_env_path):
        load_dotenv(_env_path)
except ImportError:
    pass

# ---- 配置（环境变量，与 app/config.py 同名同义）----
API_BASE = os.environ.get("RAG_API_BASE", "http://127.0.0.1:8000")
SERVICE_SECRET = os.environ.get("SERVICE_SHARED_SECRET", "")
PROTOCOL_VERSION = "2024-11-05"

TOOL = {
    "name": "knowledge_search",
    "description": (
        "在企业知识库中检索与查询语义最相关的文档片段（chunk）。"
        "返回带引用元数据的结果列表（来源文档/页码/相关度分数）。"
        "适合回答公司制度、技术文档、业务资料类问题前的证据收集；"
        "对寒暄闲聊类输入没有意义。权限：结果按服务身份声明的部门范围过滤。"),
    "inputSchema": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "检索查询词（建议自包含，避免代词）"},
            "top_k": {"type": "integer", "minimum": 1, "maximum": 20,
                      "description": "返回条数，默认 5"},
            "dept": {"type": "array", "items": {"type": "string"},
                     "description": "终端用户所属部门（on-behalf-of 权限范围声明，"
                                    "检索结果只含这些部门可见的文档；必须如实声明，空数组拒绝检索）"},
        },
        "required": ["query", "dept"],
    },
}

_err_cache = {"secret_warned": False}


def _log(msg: str) -> None:
    """诊断日志走 stderr（stdout 是协议通道，绝不能混）。"""
    print(f"[mcp] {msg}", file=sys.stderr, flush=True)


def _http(method: str, path: str, body: dict | None = None,
          headers: dict | None = None, timeout: float = 30) -> tuple[int, dict | list | str]:
    req = urllib.request.Request(
        API_BASE + path,
        json.dumps(body).encode() if body is not None else None,
        {"Content-Type": "application/json", **(headers or {})}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "ignore")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8", "ignore") or "{}")
        except Exception:
            return e.code, {}


def _service_token(dept: list[str], expires_minutes: int = 5) -> str:
    """服务密钥换短令牌（与 HTTP 第三方同一认证通道；令牌短时效，泄露窗口小）。

    dept 作为 act_as_dept 声明进令牌——on-behalf-of：调用方核实终端用户身份后
    如实声明，检索按该范围过滤；不声明则 /search 按安全红线直接 403。
    """
    if not SERVICE_SECRET:
        raise RuntimeError("SERVICE_SHARED_SECRET 未配置——MCP 与 HTTP 服务身份共用此密钥")
    code, data = _http("POST", "/auth/service/login", {
        "actor": "mcp-server", "act_as_dept": dept, "expires_minutes": expires_minutes},
        {"X-Service-Secret": SERVICE_SECRET})
    if code != 200 or not data.get("access_token"):
        raise RuntimeError(f"服务登录失败 HTTP {code}: {str(data)[:200]}")
    return data["access_token"]


def _search(query: str, top_k: int, dept: list[str]) -> dict:
    tok = _service_token(dept)
    code, data = _http("POST", "/search", {"query": query, "top_k": top_k},
                       {"Authorization": f"Bearer {tok}"}, timeout=60)
    if code != 200:
        raise RuntimeError(f"/search HTTP {code}: {str(data)[:300]}")
    chunks = data.get("chunks") or []
    return {
        "content": [{
            "type": "text",
            "text": json.dumps({
                "trace_id": data.get("trace_id", ""),
                "total": len(chunks),
                "results": [{
                    "rank": i, "chunk_id": c.get("chunk_id"), "doc_id": c.get("doc_id"),
                    "source_doc": c.get("source_doc"), "page": c.get("page"),
                    "section": c.get("section", ""), "score": c.get("score"),
                    "text": c.get("text", ""),
                } for i, c in enumerate(chunks, 1)],
            }, ensure_ascii=False, indent=1),
        }],
        "isError": False,
    }


def _rpc_error(code: int, message: str, id_: object) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def handle(req: dict) -> dict | None:
    """处理一条 JSON-RPC 请求，返回响应（notification 返回 None）。"""
    id_ = req.get("id")
    method = req.get("method", "")

    if method == "initialize":
        return {"jsonrpc": "2.0", "id": id_, "result": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "rag-knowledge-mcp", "version": "1.0.0"}}}

    if method == "notifications/initialized":     # notification：无 id、不回包
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": id_, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": id_, "result": {"tools": [TOOL]}}

    if method == "tools/call":
        params = req.get("params") or {}
        if (params.get("name") or "") != TOOL["name"]:
            return _rpc_error(-32602, f"未知工具: {params.get('name')}", id_)
        args = params.get("arguments") or {}
        query = str(args.get("query") or "").strip()
        if not query:
            return _rpc_error(-32602, "参数 query 不能为空", id_)
        dept = args.get("dept") or []
        if not isinstance(dept, list) or not dept or not all(isinstance(x, str) and x for x in dept):
            # 与 HTTP 侧安全红线同源：服务身份不带终端用户权限范围(act_as_*)，拒绝检索
            return {"jsonrpc": "2.0", "id": id_, "result": {
                "content": [{"type": "text", "text":
                    "缺少 dept 参数：本工具按 on-behalf-of 模式工作，请在 arguments.dept "
                    "如实声明终端用户所属部门（检索结果只含该范围可见文档）。"}],
                "isError": True}}
        top_k = args.get("top_k", 5)
        try:
            top_k = max(1, min(int(top_k), 20))
        except (TypeError, ValueError):
            top_k = 5
        t0 = time.perf_counter()
        try:
            result = _search(query, top_k, dept)
            _log(f"tools/call knowledge_search q={query[:40]!r} "
                 f"{time.perf_counter() - t0:.2f}s")
            return {"jsonrpc": "2.0", "id": id_, "result": result}
        except Exception as e:
            # 工具级错误：按 MCP 约定回 isError 结果而不是协议错误，宿主可把
            # 失败当工具输出处理（重试/换措辞），会话不断
            _log(f"tools/call failed: {e}")
            return {"jsonrpc": "2.0", "id": id_, "result": {
                "content": [{"type": "text", "text": f"检索失败: {e}"}],
                "isError": True}}

    return _rpc_error(-32601, f"未知方法: {method}", id_)


def serve() -> None:
    """stdio 主循环：每行一个 JSON-RPC 请求。EOF/退出通知即止。"""
    _log(f"ready api={API_BASE} secret={'set' if SERVICE_SECRET else 'MISSING'}")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as e:
            print(json.dumps(_rpc_error(-32700, f"parse error: {e}", None)), flush=True)
            continue
        resp = handle(req)
        if resp is not None:
            print(json.dumps(resp, ensure_ascii=False), flush=True)
        if req.get("method") == "exit" or req.get("params", {}).get("reason") == "exit":
            break
    _log("bye")


def selftest() -> int:
    """自检：stdio 协议握手 + 真检索一次。退出码 0=全过。"""
    import subprocess
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    payload = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "knowledge_search", "arguments": {
                "query": "差旅住宿报销标准", "top_k": 3,
                "dept": ["dept_tech"]}}}),
    ]) + "\n"
    p = subprocess.run([sys.executable, os.path.abspath(__file__)], input=payload.encode(),
                       capture_output=True, timeout=120, env=env)
    lines = [json.loads(x) for x in p.stdout.decode("utf-8", "ignore").splitlines() if x.strip()]
    resp = {r.get("id"): r for r in lines}
    ok = 0
    print(("OK   " if "serverInfo" in resp.get(1, {}).get("result", {}) else "FAIL ")
          + "1 initialize 握手")
    ok += "serverInfo" in resp.get(1, {}).get("result", {})
    tools = resp.get(2, {}).get("result", {}).get("tools", [])
    print(("OK   " if tools and tools[0]["name"] == "knowledge_search" else "FAIL ")
          + "2 tools/list 返回 knowledge_search")
    ok += bool(tools) and tools[0]["name"] == "knowledge_search"
    call = resp.get(3, {})
    body = ((call.get("result", {}).get("content") or [{}])[0].get("text") or "")
    data = json.loads(body) if body else {}
    good = call.get("result", {}).get("isError") is False and data.get("total", 0) > 0 \
        and bool(data.get("trace_id"))
    print(("OK   " if good else "FAIL ") + f"3 tools/call 真检索 total={data.get('total')} "
          f"trace={data.get('trace_id', '')[:20]}")
    ok += good
    print(f"\n===== MCP 自检 {ok}/3 =====")
    return 0 if ok == 3 else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    serve()
