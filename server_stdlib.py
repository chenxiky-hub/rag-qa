"""零依赖 HTTP 服务：无 FastAPI 环境下启动等价的 RAG 问答服务。

用途：本机 pip/npm 网络不通时，仍能把 P0 服务真正跑起来验证。
复用 app 下全部核心模块（config/schemas/embedding/store/ingest/governance/generate/auth），
路由与 app/api/routes.py 一一对应，返回结构一致。

启动：
    python server_stdlib.py --port 8000

PDF 解析依赖 PyMuPDF；若环境缺 fitz，上传 .txt/.md 走纯文本入库（同样经过
切片→hash→embedding→双写→版本软切换的完整链路），PDF 会返回明确提示。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
# 确保 SQLite 默认目录存在，否则首次启动会 OperationalError
_data_dir = os.path.join(ROOT, "data")
os.makedirs(_data_dir, exist_ok=True)

from app.auth import decode_jwt, dev_user, sign_jwt                 # noqa: E402
from app.config import get_settings                                # noqa: E402
from app.embedding import get_embedder                             # noqa: E402
from app.generate import generate_answer                           # noqa: E402
from app.governance import Tracer                                  # noqa: E402
from app.ingest import CHUNKER_VER, PageText, make_chunks          # noqa: E402
from app.schemas import UserContext                                # noqa: E402
from app.store import get_store                                    # noqa: E402

WEB_FILE = os.path.join(ROOT, "web", "standalone.html")


def _ingest_text_document(filename: str, text: str, dept: list[str]) -> dict:
    """纯文本入库：与 ingest_document 同构，只把 PDF 解析换成直接注入 PageText。"""
    s = get_settings()
    store = get_store()
    doc_id = hashlib.sha256(filename.encode()).hexdigest()[:16]
    version = (store.get_current_version(doc_id) or 0) + 1
    pages = [PageText(page=1, text=text)]
    chunks = make_chunks(doc_id, version, pages)
    embedder = get_embedder()
    vectors = embedder.embed([c.text for c in chunks])
    rows = [{
        "chunk_id": c.chunk_id, "seq": c.seq, "chunk_hash": c.chunk_hash,
        "text": c.text, "page": c.page, "section": c.section,
        "parent_id": c.parent_id, "dense": vec,
    } for c, vec in zip(chunks, vectors)]
    store.save_document(
        doc_id=doc_id, title=filename, dept=dept,
        file_hash=hashlib.sha256(text.encode()).hexdigest(), version=version,
        chunker_ver=CHUNKER_VER, embed_model_ver=embedder.version, chunks=rows)
    if s.is_production_storage:
        store.sync_chunks_to_milvus(doc_id, version)  # type: ignore[attr-defined]
    store.set_current_version(doc_id, version)
    return {"doc_id": doc_id, "version": version, "chunk_count": len(rows),
            "status": "active",
            "message": f"入库完成（backend={s.storage_backend}, embed={embedder.version}）"}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # ---------- 基础工具 ----------
    def _send(self, code: int, payload, ctype: str = "application/json"):
        if isinstance(payload, (dict, list)):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        elif isinstance(payload, str):
            body = payload.encode("utf-8")
        else:
            body = payload
        self.send_response(code)
        self.send_header("Content-Type", f"{ctype}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type,Authorization")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json_body(self) -> dict:
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except Exception:
            return {}

    def _multipart(self) -> tuple[str, bytes]:
        """极简 multipart 解析：只取第一个文件字段（filename + bytes）。"""
        ctype = self.headers.get("Content-Type", "")
        if "boundary=" not in ctype:
            return "", b""
        boundary = ctype.split("boundary=", 1)[1].strip().strip('"').encode()
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        marker = b"--" + boundary
        for part in body.split(marker):
            if b"Content-Disposition:" not in part:
                continue
            head, _, rest = part.partition(b"\r\n\r\n")
            if b'filename="' not in head:
                continue
            name = head.split(b'filename="', 1)[1].split(b'"', 1)[0].decode("utf-8", "replace")
            return name, rest.rstrip(b"\r\n")
        return "", b""

    def _user(self) -> UserContext:
        auth = self.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        if not token:
            token = parse_qs(urlparse(self.path).query).get("token", [""])[0]
        if not token:
            if get_settings().auth_mode == "dev":
                return dev_user()
            raise PermissionError("缺少 token")
        return decode_jwt(token)

    def _route(self, method: str):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)

        # ---------- GET ----------
        if method == "GET" and path == "/health":
            s = get_settings()
            return 200, {"status": "ok", "version": "0.6-P0-stdlib",
                         "backends": {"storage": s.storage_backend, "embed": s.embed_backend,
                                      "llm": s.llm_backend, "auth": s.auth_mode},
                         "embed_dim": get_embedder().dim}

        if method == "GET" and path == "/":
            if os.path.exists(WEB_FILE):
                with open(WEB_FILE, "r", encoding="utf-8") as f:
                    return 200, f.read()
            return 200, "<h3>web/index.html 不存在</h3>"

        if method == "GET" and path == "/docs":
            self._user()
            return 200, get_store().list_docs()

        if method == "GET" and path.startswith("/trace/"):
            self._user()
            trace_id = path[len("/trace/"):]
            rec = get_store().get_trace(trace_id)
            if not rec:
                return 404, {"detail": "trace 不存在"}
            return 200, json.loads(rec.model_dump_json())

        if method == "GET" and path == "/auth/dingtalk/url":
            s = get_settings()
            if s.auth_mode != "dingtalk":
                return 403, {"detail": "当前非钉钉模式"}
            from urllib.parse import urlencode
            params = urlencode({"client_id": s.dingtalk_client_id,
                                "redirect_uri": s.dingtalk_redirect_uri,
                                "response_type": "code", "scope": "openid", "state": "rag-qa"})
            return 200, {"url": f"https://login.dingtalk.com/oauth2/auth?{params}"}

        # ---------- POST ----------
        if method == "POST" and path == "/auth/dev/login":
            s = get_settings()
            if s.auth_mode != "dev":
                return 403, {"detail": "当前非 dev 模式"}
            body = self._json_body()
            user = dev_user(body.get("user_id"), body.get("dept"))
            return 200, {"access_token": sign_jwt(user), "user": json.loads(user.model_dump_json())}

        if method == "POST" and path == "/upload":
            user = self._user()
            if user.role not in ("admin", "knowledge_admin"):
                return 403, {"detail": "仅知识管理员可上传文档"}
            filename, data = self._multipart()
            dept_raw = query.get("dept", ["[]"])[0]
            try:
                dept = json.loads(dept_raw)
                if not isinstance(dept, list):
                    dept = [dept]
            except Exception:
                dept = [dept_raw] if dept_raw else user.dept
            lower = filename.lower()
            if lower.endswith((".txt", ".md", ".text")):
                text = data.decode("utf-8", "replace")
                return 200, _ingest_text_document(filename, text, dept)
            if lower.endswith(".pdf"):
                try:
                    from app.ingest import ingest_document
                    return 200, ingest_document(filename, data, dept)
                except ImportError:
                    return 400, {"detail": "缺 PyMuPDF，无法解析 PDF；请上传 .txt/.md 纯文本"}
            return 400, {"detail": "P0 仅支持 PDF / TXT / MD"}

        if method == "POST" and path == "/chat":
            user = self._user()
            body = self._json_body()
            query_text = body.get("query", "")
            store = get_store()
            tracer = Tracer(query_text, user, body.get("trace_id"))
            vec = get_embedder().embed([query_text])[0]
            tracer.mark("embed", dim=len(vec), model=get_embedder().version)
            s = get_settings()
            hits = store.search(vec, s.top_k, user, tracer.trace_id)
            tracer.mark("recall_dense", top_k=s.top_k,
                        chunk_ids=[h.chunk_id for h in hits], scores=[h.score for h in hits])
            tracer.mark("rerank", skipped=True, reason="P0 单路 dense，P1 接混合召回+Rerank")
            tracer.mark("truncate", chunk_ids=[h.chunk_id for h in hits],
                        token_budget=s.context_token_budget)
            answer, citations, cost = generate_answer(query_text, hits, tracer.trace_id)
            tracer.mark("generate", citations=[c.chunk_id for c in citations], model=cost.model)
            tracer.answer = answer
            tracer.cost = cost
            tracer.finish(store)
            return 200, {"answer": answer,
                         "citations": [json.loads(c.model_dump_json()) for c in citations],
                         "trace_id": tracer.trace_id,
                         "cost": json.loads(cost.model_dump_json()),
                         "latency_ms": tracer.latency}

        if method == "POST" and path == "/search":
            user = self._user()
            body = self._json_body()
            if body.get("dept"):
                user = UserContext(user_id=user.user_id, dept=body["dept"],
                                   acl=body.get("acl", []), role=user.role)
            store = get_store()
            vec = get_embedder().embed([body.get("query", "")])[0]
            trace_id = body.get("trace_id") or "search-" + user.user_id
            hits = store.search(vec, body.get("top_k", 10), user, trace_id)
            return 200, {"chunks": [json.loads(h.model_dump_json()) for h in hits],
                         "trace_id": trace_id}

        return 404, {"detail": f"未知接口 {method} {path}"}

    def _handle(self, method: str):
        try:
            code, payload = self._route(method)
            ctype = "text/html" if (method == "GET" and urlparse(self.path).path == "/") \
                else "application/json"
            self._send(code, payload, ctype)
        except PermissionError as e:
            self._send(401, {"detail": str(e)})
        except Exception as e:
            self._send(500, {"detail": f"{type(e).__name__}: {e}"})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_OPTIONS(self):
        self._send(204, b"")

    def log_message(self, fmt, *args):
        print(f"  {self.command} {self.path} -> {args[1] if len(args) > 1 else ''}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    s = get_settings()
    print(f"RAG P0 服务启动：http://{args.host}:{args.port}")
    print(f"模式：storage={s.storage_backend} embed={s.embed_backend} "
          f"llm={s.llm_backend} auth={s.auth_mode}")
    print(f"Web 页面：http://{args.host}:{args.port}/")
    print("Ctrl+C 停止\n")
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
