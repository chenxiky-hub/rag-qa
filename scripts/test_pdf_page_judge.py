# -*- coding: utf-8 -*-
"""PDF 架构图页判定规则单测(修复表格页/文字页被误判为架构图)。

覆盖:纯文字页/表格页/真架构图页/扫描空页/带装饰线的文字页/图文混合页。
判定函数: app.ingest._pdf_pages_needing_render -> {页号: 是否过判型闸}
"""
import os
import sys
import tempfile

os.environ.update(
    STORAGE_BACKEND="memory", EMBED_BACKEND="hash", LLM_BACKEND="mock",
    AUTH_MODE="dev", JWT_SECRET="imgjudge-test-jwt-replace-me",
    SERVICE_SHARED_SECRET="imgjudge-test-svc-replace-me")
os.environ["SQLITE_PATH"] = os.path.join(
    tempfile.mkdtemp(prefix="rag_imgjudge_"), "t.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pymupdf as fitz                              # noqa: E402
from app.ingest import _pdf_pages_needing_render    # noqa: E402

ok = 0
def check(name, cond, detail=""):
    global ok
    print(("OK  " if cond else "FAIL"), name, ("" if cond else f" <- {detail}"))
    if cond:
        ok += 1


def build_pdf(pages_builder):
    doc = fitz.open()
    pages_builder(doc)
    data = doc.tobytes()
    doc.close()
    d = fitz.open(stream=data, filetype="pdf")
    gates = _pdf_pages_needing_render(d)
    d.close()
    return gates


# ---------- 样本页构造 ----------
def page_plain_text(doc):
    p = doc.new_page(width=595, height=842)
    p.insert_text((72, 100), "Plain prose page. " * 8, fontsize=11)
    p.insert_text((72, 150), "Second paragraph, no vector graphics at all.", fontsize=11)


def page_table(doc):
    """5x3 表格:网格线(全宽横线+竖线) + 单元格文字。误判重灾区。"""
    p = doc.new_page(width=595, height=842)
    x0, y0, cw, rh = 72, 90, 150, 30
    for i in range(4):
        x = x0 + i * cw
        p.draw_line((x, y0), (x, y0 + 5 * rh))
    for j in range(6):
        y = y0 + j * rh
        p.draw_line((x0, y), (x0 + 3 * cw, y))
    for i in range(3):
        for j in range(5):
            p.insert_text((x0 + i * cw + 6, y0 + j * rh + 20),
                          f"cell {i},{j} data", fontsize=9)
    p.insert_text((72, 60), "Table 3-1: storage engine comparison", fontsize=11)


def page_table_with_pageframe(doc):
    """表格页 + 4 条页面级大矩形(页框/底纹)——页框不得计为内容路径。"""
    p = doc.new_page(width=595, height=842)
    p.draw_rect(fitz.Rect(20, 20, 575, 822))          # 页框(覆盖>90%页面)
    p.draw_rect(fitz.Rect(15, 15, 580, 827))
    x0, y0, cw, rh = 72, 90, 150, 30
    for i in range(4):
        x = x0 + i * cw
        p.draw_line((x, y0), (x, y0 + 5 * rh))
    for j in range(6):
        y = y0 + j * rh
        p.draw_line((x0, y), (x0 + 3 * cw, y))
    for i in range(3):
        for j in range(5):
            p.insert_text((x0 + i * cw + 6, y0 + j * rh + 20),
                          f"cell {i},{j} data", fontsize=9)
    p.insert_text((72, 60), "Table 3-1 with page frame", fontsize=11)


def page_diagram(doc):
    """真架构图:小节点框 + 连接线 + 标签。"""
    p = doc.new_page(width=595, height=842)
    boxes = [(80, 120, 200, 170, "Client"), (380, 120, 500, 170, "Gateway"),
             (230, 300, 360, 350, "Milvus"), (80, 480, 220, 530, "MySQL")]
    for x1, y1, x2, y2, label in boxes:
        p.draw_rect(fitz.Rect(x1, y1, x2, y2))
        p.insert_text((x1 + 12, (y1 + y2) / 2 + 4), label, fontsize=10)
    p.draw_line((200, 145), (380, 145))
    p.draw_line((300, 170), (300, 300))
    p.draw_line((300, 350), (150, 480))
    p.insert_text((72, 80), "System architecture overview", fontsize=12)


def page_text_with_decor_lines(doc):
    """纯文字 + 全宽装饰横线(标题下划线/页眉分隔线)——不得误判。"""
    p = doc.new_page(width=595, height=842)
    p.insert_text((72, 80), "Section title", fontsize=14)
    p.draw_line((72, 92), (523, 92))                  # 全宽横线
    p.insert_text((72, 130), "Body paragraph one with plenty of prose content.", fontsize=11)
    p.draw_line((72, 400), (523, 400))                # 又一条全宽横线
    p.insert_text((72, 430), "Body paragraph two continues the narrative text.", fontsize=11)


def page_mixed_diagram_table(doc):
    """架构图(2 节点+2 连线) + 小表格(2x2)混合页——应渲染且过闸。"""
    p = doc.new_page(width=595, height=842)
    p.draw_rect(fitz.Rect(80, 120, 200, 170))         # 节点1
    p.draw_rect(fitz.Rect(380, 120, 500, 170))        # 节点2
    p.draw_line((200, 145), (380, 145))               # 连接线(非全宽)
    p.draw_line((300, 170), (300, 300))               # 连接线(非全高)
    x0, y0, cw, rh = 72, 500, 150, 30
    for i in range(3):
        x = x0 + i * cw
        p.draw_line((x, y0), (x, y0 + 2 * rh))
    for j in range(3):
        y = y0 + j * rh
        p.draw_line((x0, y), (x0 + 2 * cw, y))
    p.insert_text((80, 145), "A", fontsize=10)
    p.insert_text((400, 145), "B", fontsize=10)
    p.insert_text((72, 480), "Annex table", fontsize=10)


def page_scanned(doc):
    doc.new_page(width=595, height=842)               # 无文字层


# ---------- 用例 ----------
print("== PDF 架构图页判定规则 ==")

gates = build_pdf(page_plain_text)
check("纯文字页不渲染", gates == {}, f"got {gates}")

gates = build_pdf(page_table)
check("表格页不渲染(旧规则 10 条路径会误判)", gates == {}, f"got {gates}")

gates = build_pdf(page_table_with_pageframe)
check("表格页+页框不渲染(页框不计内容路径)", gates == {}, f"got {gates}")

gates = build_pdf(page_diagram)
check("真架构图页渲染且过闸", gates == {1: True}, f"got {gates}")

gates = build_pdf(page_text_with_decor_lines)
check("带全宽装饰线的文字页不渲染", gates == {}, f"got {gates}")

gates = build_pdf(page_mixed_diagram_table)
check("图文混合页渲染且过闸(内容路径>=3)", gates == {1: True}, f"got {gates}")

gates = build_pdf(page_scanned)
check("扫描空页渲染不过闸", gates == {1: False}, f"got {gates}")

gates = build_pdf(lambda d: (page_plain_text(d), page_table(d),
                             page_diagram(d), page_scanned(d)))
check("多页混合判定", gates == {3: True, 4: False}, f"got {gates}")

print(f"\n{ok}/8 用例通过")
sys.exit(0 if ok == 8 else 1)
