# -*- coding: utf-8 -*-
"""多格式解析端到端验证:生成真实 docx/xlsx/pptx → 入库 → 检索命中。"""
import os
import sys
import tempfile
import json
import urllib.request

os.environ.update(
    STORAGE_BACKEND="memory", EMBED_BACKEND="hash", LLM_BACKEND="mock",
    AUTH_MODE="dev", JWT_SECRET="multifmt-test-jwt-replace-me",
    SERVICE_SHARED_SECRET="multifmt-test-svc-replace-me",
    RATE_LIMIT_QPS="500", SEARCH_RATE_LIMIT_QPS="500")
os.environ["SQLITE_PATH"] = os.path.join(tempfile.mkdtemp(prefix="rag_fmt_"), "fmt.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import io                                       # noqa: E402
from fastapi.testclient import TestClient       # noqa: E402
from app.main import app                        # noqa: E402

ok = 0
def check(name, cond, detail=""):
    global ok
    print(("OK  " if cond else "FAIL"), name, ("" if cond else f" <- {detail}"))
    if cond:
        ok += 1


# ---------- 生成真实样本 ----------
def make_docx():
    import docx as docx_lib
    d = docx_lib.Document()
    d.add_heading("差旅费用报销细则", 0)
    d.add_paragraph("员工出差住宿报销标准:一线城市每晚上限 500 元,二线城市 400 元,超支自理。")
    d.add_paragraph("报销单据须在出差结束后 30 天内提交财务部审核。")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text = "城市等级"
    t.cell(0, 1).text = "住宿上限"
    t.cell(1, 0).text = "一线城市"
    t.cell(1, 1).text = "500元"
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue(), "DOCX-HOTEL-500"


def make_xlsx():
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "年假标准"
    ws.append(["工龄区间", "年假天数"])
    ws.append(["不满10年", "5天"])
    ws.append(["满10年", "10天"])
    ws2 = wb.create_sheet("高温补贴")
    ws2.append(["月份", "金额"])
    ws2.append(["6-9月", "每月300元"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), "XLSX-ANNUAL-5DAYS", "高温补贴"


def make_pptx():
    from pptx import Presentation
    from pptx.util import Inches
    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[1])
    s1.shapes.title.text = "信息安全守则"
    s1.placeholders[1].text = "PPT-SEC-CLEAR-DESK:离开工位必须锁屏,涉密文件不得外发"
    s2 = prs.slides.add_slide(prs.slide_layouts[1])
    s2.shapes.title.text = "会议室预约"
    s2.placeholders[1].text = "预约系统入口在 OA 首页,单次最长 2 小时"
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue(), "PPT-SEC-CLEAR-DESK"


c = TestClient(app)
with c as client:
    r = client.post("/auth/dev/login", json={"user_id": "fmt_user", "dept": ["dept_tech"]})
    T = r.json()["access_token"]

    # --- docx ---
    docx_bytes, docx_key = make_docx()
    r = client.post("/upload", data={"dept": '["dept_tech"]'},
                    files={"file": ("差旅细则.docx", docx_bytes,
                                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
                    headers={"Authorization": "Bearer " + T})
    check("1 docx 入库 active", r.status_code == 200 and r.json().get("status") == "active",
          r.text[:150])
    r = client.post("/chat", json={"query": docx_key},
                    headers={"Authorization": "Bearer " + T})
    cites = r.json().get("citations", [])
    check("2 docx 检索命中(含表格内容)", any(docx_key.split("-")[0] in c["text"] or "500" in c["text"]
                                        for c in cites), f"n={len(cites)}")

    # --- xlsx ---
    xlsx_bytes, xlsx_key, sheet2 = make_xlsx()
    r = client.post("/upload", data={"dept": '["dept_tech"]'},
                    files={"file": ("假期标准.xlsx", xlsx_bytes,
                                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                    headers={"Authorization": "Bearer " + T})
    check("3 xlsx 入库 active", r.status_code == 200 and r.json().get("status") == "active",
          r.text[:150])
    r = client.post("/chat", json={"query": xlsx_key},
                    headers={"Authorization": "Bearer " + T})
    texts = " ".join(c_["text"] for c_ in r.json().get("citations", []))
    check("4 xlsx 双 sheet 内容可检索", "年假标准" in texts and sheet2 in texts, texts[:150])

    # --- pptx ---
    pptx_bytes, pptx_key = make_pptx()
    r = client.post("/upload", data={"dept": '["dept_tech"]'},
                    files={"file": ("安全守则.pptx", pptx_bytes,
                                    "application/vnd.openxmlformats-officedocument.presentationml.presentation")},
                    headers={"Authorization": "Bearer " + T})
    check("5 pptx 入库 active", r.status_code == 200 and r.json().get("status") == "active",
          r.text[:150])
    r = client.post("/chat", json={"query": pptx_key},
                    headers={"Authorization": "Bearer " + T})
    texts = " ".join(c_["text"] for c_ in r.json().get("citations", []))
    check("6 pptx 两页内容可检索", "锁屏" in texts and "会议室预约" in texts, texts[:150])

    # --- 不支持的格式仍拒绝 ---
    r = client.post("/upload", data={"dept": '["dept_tech"]'},
                    files={"file": ("virus.exe", b"MZ...", "application/octet-stream")},
                    headers={"Authorization": "Bearer " + T})
    check("7 exe 仍被拒绝(400)", r.status_code == 400, f"code={r.status_code}")

print(f"\n===== 多格式解析端到端验证 {ok}/7 =====")
sys.exit(0 if ok == 7 else 1)
