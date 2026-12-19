# -*- coding: utf-8 -*-
"""异步图片入库验证:上传立即返回 → 文字立即可检索 → 图片 chunk 延迟到位。"""
import glob
import io
import json
import os
import time
import urllib.request

os.environ["NO_PROXY"] = "127.0.0.1,localhost,::1"
BASE = "http://127.0.0.1:8001"
ok = 0


def check(name, cond, detail=""):
    global ok
    print(("OK  " if cond else "FAIL"), name, ("" if cond else f" <- {detail}"))
    if cond:
        ok += 1


# 找之前那份真实 PDF(工作区根/上传过的不在仓库,用演示文档兜底)
PDF = None
for cand in glob.glob("*.pdf") + glob.glob("**/*.pdf", recursive=True):
    if "node_modules" not in cand and "bge-" not in cand:
        st = os.path.getsize(cand)
        if st > 100_000:
            PDF = cand
            break


def _png_bytes(img):
    b = io.BytesIO()
    img.save(b, format="PNG")
    return b.getvalue()


if not PDF:
    # 用 docx 兜底(也走异步图片链路)
    import docx as docx_lib
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (900, 500), "white")
    d = ImageDraw.Draw(img)
    d.rectangle([50, 180, 280, 320], outline="black", width=4)
    d.text((90, 240), "Async-Gateway", fill="black")
    d.rectangle([600, 180, 850, 320], outline="black", width=4)
    d.text((640, 240), "Async-DB", fill="black")
    d.line([280, 250, 600, 250], fill="black", width=4)
    d.text((380, 215), "async-call", fill="black")
    dd = docx_lib.Document()
    dd.add_heading("异步验证文档", 0)
    dd.add_paragraph("ASYNC-IMG-TEST 验证文档:包含一张异步架构图。")
    dd.add_picture(io.BytesIO(_png_bytes(img)))
    fbuf = io.BytesIO()
    dd.save(fbuf)
    open("_async_test.docx", "wb").write(fbuf.getvalue())
    PDF = "_async_test.docx"
print("测试文件:", PDF, os.path.getsize(PDF) // 1024, "KB")


def _png_bytes(img):
    b = io.BytesIO()
    img.save(b, format="PNG")
    return b.getvalue()


def api(method, path, body=None, token=None, raw=False, ctype=None):
    req = urllib.request.Request(BASE + path, method=method)
    if ctype:
        req.add_header("Content-Type", ctype)
    elif not raw:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    data = body if raw else (json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(req, data, timeout=300) as r:
        return r.status, (r.read() if raw else json.loads(r.read()))


_, tok = api("POST", "/auth/dev/login", {"user_id": "async_user", "dept": ["dept_tech"]})
T = tok["access_token"]

# 上传计时
fdata = open(PDF, "rb").read()
boundary = "----asynctest"
mp = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"dept\"\r\n\r\n"
      f'["dept_tech"]\r\n'
      f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
      f"filename=\"{os.path.basename(PDF)}\"\r\nContent-Type: application/octet-stream"
      f"\r\n\r\n").encode() + fdata + f"\r\n--{boundary}--\r\n".encode()
t0 = time.time()
code, raw = api("POST", "/upload", mp, T, raw=True,
                ctype=f"multipart/form-data; boundary={boundary}")
dt = time.time() - t0
r = json.loads(raw)
check(f"1 上传快速返回({dt:.1f}s)", code == 200 and dt < 60, f"code={code} {str(r)[:120]}")
check("2 响应含 images_pending", r.get("images_pending") is True, str(r)[:200])
doc_id = r.get("doc_id", "")
print("     doc_id:", doc_id)

# 文字立即可检索
time.sleep(2)
code, ans = api("POST", "/chat", {"query": "ASYNC-IMG-TEST 验证文档"}, T)
hit = [c for c in ans.get("citations", []) if c.get("doc_id") == doc_id]
check("3 文字部分立即可检索", code == 200 and len(hit) > 0, f"hits={len(hit)}")

# 等后台补齐图片 chunk
print("等待后台图片描述(最多 60s)...")
img_ok = False
for i in range(12):
    time.sleep(5)
    code, ans = api("POST", "/chat", {"query": "ASYNC-IMG-TEST async-call 架构"}, T)
    hits = [c for c in ans.get("citations", []) if c.get("doc_id") == doc_id and c.get("image_id")]
    if hits:
        print(f"  +{5*(i+1)}s 图片描述到位:", hits[0]["text"][:70], "...")
        img_ok = True
        break
check("4 图片 chunk 后台补齐可检索", img_ok)

os.remove(PDF) if PDF.startswith("_async") else None
print(f"\n===== 异步图片入库验证 {ok}/4 =====")
