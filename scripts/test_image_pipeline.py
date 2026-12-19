# -*- coding: utf-8 -*-
"""图片双通道端到端验证(生产:MySQL+Milvus+真 VLM glm)。"""
import io
import json
import os
import time
import urllib.request
import urllib.error

os.environ["NO_PROXY"] = "127.0.0.1,localhost,::1"
BASE = "http://127.0.0.1:8001"
ok = 0


def api(method, path, body=None, token=None, raw=False):
    req = urllib.request.Request(BASE + path, method=method)
    if not raw:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    data = body if raw else (json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(req, data, timeout=300) as r:
        return r.status, (r.read() if raw else json.loads(r.read()))


def check(name, cond, detail=""):
    global ok
    print(("OK  " if cond else "FAIL"), name, ("" if cond else f" <- {detail}"))
    if cond:
        ok += 1


# 1. 画架构图(13KB 线条图——超过 5KB 阈值,模拟真实架构图)
from PIL import Image, ImageDraw
img = Image.new("RGB", (1200, 800), "white")
d = ImageDraw.Draw(img)
d.rectangle([40, 350, 300, 470], outline="black", width=4)
d.text((90, 400), "Web React", fill="black")
d.rectangle([480, 350, 740, 470], outline="black", width=4)
d.text((500, 400), "FastAPI", fill="black")
d.rectangle([920, 350, 1160, 470], outline="black", width=4)
d.text((960, 400), "MySQL 8", fill="black")
d.line([300, 410, 480, 410], fill="black", width=4)
d.line([740, 410, 920, 410], fill="black", width=4)
d.text((330, 380), "HTTP/JSON", fill="black")
d.text((780, 380), "SQL", fill="black")
d.rectangle([480, 560, 740, 660], outline="black", width=3)
d.text((520, 600), "Milvus", fill="black")
d.line([610, 470, 610, 560], fill="black", width=3)
d.text((40, 30), "System Architecture - IMG-ARCH-TEST", fill="black")
buf = io.BytesIO()
img.save(buf, format="PNG")
png = buf.getvalue()
print(f"测试架构图: {len(png)//1024}KB")

# 2. 装进 docx
import docx as docx_lib
dd = docx_lib.Document()
dd.add_heading("报销系统架构说明", 0)
dd.add_paragraph("系统采用 IMG-ARCH-TEST 分层架构,Web 层经网关写入数据库与向量库。")
dd.add_picture(io.BytesIO(png))
fbuf = io.BytesIO()
dd.save(fbuf)

# 3. 登录 + 入库
_, tok = api("POST", "/auth/dev/login", {"user_id": "img_user", "dept": ["dept_tech"]})
T = tok["access_token"]
boundary = "----imgtest123"


def upload_docx(fbuf, name):
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"dept\"\r\n\r\n"
            f'["dept_tech"]\r\n'
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"{name}\"\r\n"
            f"Content-Type: application/vnd.openxmlformats-officedocument."
            f"wordprocessingml.document\r\n\r\n").encode() + fbuf.getvalue() + \
        f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(BASE + "/upload", method="POST", data=body)
    req.add_header("Authorization", "Bearer " + T)
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    with urllib.request.urlopen(req, timeout=300) as r:
        return r.status, json.loads(r.read())


code, r = upload_docx(fbuf, "架构说明.docx")
check("1 docx(带架构图)入库", code == 200 and r.get("status") == "active", str(r)[:150])
doc_id = r.get("doc_id", "")
print("     doc_id:", doc_id)

# 4. 图片描述可检索
time.sleep(1)
code, ans = api("POST", "/chat", {"query": "IMG-ARCH-TEST 系统架构"}, T)
cites = ans.get("citations", [])
img_cites = [c for c in cites if c.get("image_id")]
check("2 图片描述 chunk 可检索", len(img_cites) > 0, f"cites={len(cites)} img={len(img_cites)}")
if img_cites:
    print("     VLM 描述:", img_cites[0]["text"][:110], "...")
    # 5. 原图回看
    c0 = img_cites[0]
    try:
        code2, img_bytes = api("GET",
            f"/images/{c0['doc_id']}/{c0['image_id']}.png?token={T}", raw=True)
        check("3 GET /images 回原图(PNG magic)",
              code2 == 200 and img_bytes[:4] == b"\x89PNG",
              f"code={code2} {len(img_bytes)}B")
    except urllib.error.HTTPError as e:
        check("3 GET /images 回原图", False, f"code={e.code}")
    try:
        resp = urllib.request.urlopen(
            BASE + f"/images/{c0['doc_id']}/{c0['image_id']}.png", timeout=10)
        # dev 模式 current_user 无 token 时返回默认用户(预期行为,生产 dingtalk 模式会 401);
        # 这里验证的是端点可达且返回图片流
        check("4 无 token 访问(dev 模式放行,生产模式会 401)",
              resp.status == 200 and resp.read()[:4] == b"\x89PNG",
              f"code={resp.status}")
    except urllib.error.HTTPError as e:
        # dingtalk 模式下 401 才是对的
        check("4 无 token 访问被拒(生产语义)", e.code in (401, 403), f"code={e.code}")

# 6. off 回退
api("POST", "/admin/config", {"image_backend": "off"}, T)
dd2 = docx_lib.Document()
dd2.add_heading("第二份测试文档", 0)
dd2.add_picture(io.BytesIO(png))
fbuf2 = io.BytesIO()
dd2.save(fbuf2)
body2 = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"dept\"\r\n\r\n"
         f'["dept_tech"]\r\n'
         f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
         f"filename=\"架构说明2.docx\"\r\n"
         f"Content-Type: application/vnd.openxmlformats-officedocument.wordprocessingml.document"
         f"\r\n\r\n").encode() + fbuf2.getvalue() + f"\r\n--{boundary}--\r\n".encode()
code, r2 = upload_docx(fbuf2, "架构说明2.docx")
check("5 off 模式入库仍成功", code == 200 and r2.get("status") == "active", str(r2)[:120])
api("POST", "/admin/config", {"image_backend": "vlm-api"}, T)
print("已恢复 IMAGE_BACKEND=vlm-api")

print(f"\n===== 图片双通道验证 {ok}/5 =====")
