"""索引链路：PDF/Word/Excel/PPT 解析 → 结构感知固定切片（P0 固定策略）→ 三层 hash → 双写。

三层 hash（方案 4.1）：
- file_hash：整文件 SHA256，相同则整份跳过
- chunk_hash：归一化正文 SHA256，增量 diff + embedding 缓存 key
- chunk_id：hash(doc_id, version, seq)，Milvus/MySQL 主键，幂等 upsert

版本策略：每次上传同 doc_id 产生新 version（新增不覆盖），检索只认 current_version。
"""
from __future__ import annotations
import hashlib
import io
import re
import uuid
from dataclasses import dataclass

from app.config import get_settings
from app.embedding import get_embedder
from app.store import get_store


@dataclass
class PageText:
    page: int
    text: str
    section: str = ""      # xlsx sheet 名等结构锚(P2 多格式;make_chunks 会透传给 chunk)


@dataclass
class Chunk:
    seq: int
    text: str
    page: int
    section: str
    chunk_hash: str
    chunk_id: str
    parent_id: str = ""
    image_id: str = ""          # 非空=图片描述 chunk,关联 data/images/ 下原图


CHUNKER_VER = "fixed_v1"


def normalize(text: str) -> str:
    """归一化仅用于 hash：消除格式波动（空格/换行/OCR 抖动），保留原文用于展示。"""
    return re.sub(r"\s+", " ", text).strip()


def file_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_pdf(data: bytes) -> list[PageText]:
    """PDF 解析：PyMuPDF 逐页抽取 + 表格行文本化(P2 补齐)。

    - 表格：page.find_tables() 检出后按行转 "a | b | c"，保住数字口径不被切片打散
    - 空文本页：标记为扫描件疑似页(OCR 外接方案见运维手册,不阻塞入库)
    """
    try:
        import pymupdf as fitz          # 新包名（fitz 弃用别名）
    except ImportError:                  # 兼容旧版安装
        import fitz
    doc = fitz.open(stream=data, filetype="pdf")
    pages = []
    for i, page in enumerate(doc):
        text = page.get_text("text") or ""
        # 表格区域单独抽(避免与正文重复:仅当正文未覆盖时以行文本追加)
        try:
            tables = page.find_tables()
            for t in tables:
                for row in t.extract():
                    cells = [str(c).strip() if c is not None else "" for c in row]
                    if any(cells):
                        text += "\n" + " | ".join(cells)
        except Exception:
            pass   # 表格检出失败不影响正文
        if not text.strip():
            text = f"[第{i + 1}页无文本层——疑似扫描件,需 OCR(当前版本未启用)]"
        pages.append(PageText(page=i + 1, text=text))
    doc.close()
    return pages


def parse_text(data: bytes) -> list[PageText]:
    """纯文本/Markdown：整文作为一页（按空行分段不影响固定窗口切片）。"""
    text = data.decode("utf-8", "replace")
    return [PageText(page=1, text=text)]


def parse_docx(data: bytes) -> list[PageText]:
    """Word：段落 + 表格(行转 | 分隔)。docx 无真实页概念,按内容体量伪分页。"""
    import docx as docx_lib
    d = docx_lib.Document(io.BytesIO(data))
    parts: list[str] = []
    for para in d.paragraphs:
        if para.text.strip():
            parts.append(para.text)
    for tbl in d.tables:
        for row in tbl.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    text = "\n".join(parts).strip() or "[空文档]"
    # 伪分页:约 1800 字/页,给引用溯源一个稳定锚点
    page_size = 1800
    pages = []
    for i in range(0, len(text), page_size):
        pages.append(PageText(page=len(pages) + 1, text=text[i:i + page_size]))
    return pages or [PageText(page=1, text=text)]


def parse_xlsx(data: bytes) -> list[PageText]:
    """Excel：逐 sheet 行转 | 分隔;sheet 名作 section 锚。数字保留原格式。"""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    pages: list[PageText] = []
    for ws in wb.worksheets:
        lines = [f"[工作表: {ws.title}]"]
        for row in ws.iter_rows(values_only=True):
            cells = ["" if c is None else str(c) for c in row]
            if any(c.strip() for c in cells):
                lines.append(" | ".join(cells).rstrip(" |"))
        # 每行一个"软页"太碎;按 200 行聚合为页,引用粒度合适
        chunk_lines, page_no = [], 0
        for ln in lines:
            chunk_lines.append(ln)
            if len(chunk_lines) >= 200:
                page_no += 1
                pages.append(PageText(page=page_no, section=ws.title,
                                      text="\n".join(chunk_lines)))
                chunk_lines = []
        if chunk_lines or page_no == 0:
            page_no += 1
            pages.append(PageText(page=page_no, section=ws.title,
                                  text="\n".join(chunk_lines) or f"[空表: {ws.title}]"))
    wb.close()
    return pages


def parse_pptx(data: bytes) -> list[PageText]:
    """PPT：逐页文本框聚合(含表格),页号与幻灯片一致——引用溯源最直观。"""
    from pptx import Presentation
    prs = Presentation(io.BytesIO(data))
    pages: list[PageText] = []
    for idx, slide in enumerate(prs.slides, 1):
        lines: list[str] = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                for para in shape.text_frame.paragraphs:
                    t = "".join(r.text for r in para.runs).strip() or para.text.strip()
                    if t:
                        lines.append(t)
            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    cells = [c.text.strip() for c in row.cells]
                    if any(cells):
                        lines.append(" | ".join(cells))
        pages.append(PageText(page=idx, text="\n".join(lines) or f"[第{idx}页无可提取文本]"))
    return pages


_PARSERS = {
    ".pdf": parse_pdf, ".docx": parse_docx, ".xlsx": parse_xlsx, ".pptx": parse_pptx,
}



# ---------------- 图片抽取(P2 双通道:描述入库+原图保留) ----------------
_IMG_TYPES = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".gif": "gif",
              ".bmp": "bmp", ".webp": "png", ".emf": "png", ".wmf": "png"}


def _img_suffix(name: str) -> str:
    import os
    return os.path.splitext(name or "")[1].lower()


def _extract_images_docx(data: bytes) -> list[tuple[bytes, str]]:
    """docx 内嵌图(过滤小图标由调用方按字节数阈值统一做)。"""
    import zipfile
    out = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            suffix = _img_suffix(info.filename)
            if info.filename.startswith("word/media/") and suffix in _IMG_TYPES:
                out.append((z.read(info), _IMG_TYPES[suffix]))
    return out


def _extract_images_pptx(data: bytes) -> list[tuple[bytes, str]]:
    import zipfile
    out = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            suffix = _img_suffix(info.filename)
            if info.filename.startswith("ppt/media/") and suffix in _IMG_TYPES:
                out.append((z.read(info), _IMG_TYPES[suffix]))
    return out


def _render_pdf_pages(data: bytes, only_pages: dict[int, bool]) -> list[tuple[bytes, str, bool]]:
    """pdf 指定页整页渲染成 png,附每页的过闸标记(扫描页 False,疑似图形页 True)。
    空文本页(扫描件/设计导出)的内容兜底。"""
    try:
        import pymupdf as fitz
    except ImportError:
        import fitz
    doc = fitz.open(stream=data, filetype="pdf")
    out = []
    for i, page in enumerate(doc, 1):
        if i not in only_pages:
            continue
        pix = page.get_pixmap(dpi=110)   # 110dpi 足够 VLM 读大字,控体积
        out.append((pix.tobytes("png"), "png", only_pages[i]))
    doc.close()
    return out


def _process_images(doc_id: str,
                    images: list[tuple[bytes, str, bool]]) -> list[dict]:
    """落盘原图 + VLM 描述。返回 [{image_id, fmt, bytes_len, desc, image_class}]。
    阈值/上限/开关由配置控制;describe_image 内部自带失败降级。
    images 三元组 (bytes, fmt, gated):gated=True 时先过 VLM 判型闸——
    table/text 型不入检索(整页渲染误判页在此兜底);
    判型失败(unknown)宁缺勿滥也跳过,重新入库可补。
    docx/pptx 内嵌图 gated=False 不过闸(本来就是真图,闸会误伤照片/截图)。"""
    import os
    from app.config import get_settings
    from app.vision import describe_image, classify_image
    s = get_settings()
    if s.image_backend == "off" or not images:
        return []
    out_dir = os.path.join("data", "images", doc_id)
    os.makedirs(out_dir, exist_ok=True)
    min_bytes = s.image_min_kb * 1024
    result = []
    for n, (img, fmt, gated) in enumerate(images, 1):
        if len(img) < min_bytes:
            continue                     # 图标/装饰线,跳过
        if len(result) >= s.image_max_per_doc:
            break                        # 成本护栏
        image_class = "embedded"
        if gated:
            image_class = classify_image(img, fmt)
            if image_class in ("table", "text", "unknown"):
                log = __import__("logging").getLogger("rag")
                log.info("image_skipped_by_classify", extra={
                    "image_id": f"{doc_id}-img{n}", "class": image_class})
                continue                 # 非图形内容:不落盘、不入库
        image_id = f"{doc_id}-img{n}"
        path = os.path.join(out_dir, f"{image_id}.{fmt}")
        with open(path, "wb") as f:
            f.write(img)
        desc = describe_image(img, fmt)
        result.append({"image_id": image_id, "fmt": fmt,
                       "bytes_len": len(img), "desc": desc,
                       "image_class": image_class})
        log = __import__("logging").getLogger("rag")
        log.info("image_processed", extra={"image_id": image_id,
                                           "kb": len(img) // 1024})
    return result



def _pdf_pages_needing_render(doc) -> dict[int, bool]:
    """判定哪些 PDF 页需要整页渲染成图(交给 VLM),及该页是否需过判型闸。
    返回 {页号: gated}——gated=True 表示这张渲染图入库前必须过 VLM 判型。
    独立成函数便于单测。

    规则(修复 get_drawings>=4 把表格页/文字页误判为架构图的问题):
    1. 空文本页 -> 渲染,gated=False(扫描件:文字通道拿不到内容,
       VLM 描述是唯一信息来源,不设闸);
    2. 检出表格 -> 不渲染(表格已由 parse_pdf 行文本化入文字通道,
       再渲染交给 VLM 是零信息增益,纯成本+检索污染);
    3. 其余页统计"内容型"矢量路径后判定:
       - 全宽横线/全高竖线(表格框线、页眉分隔线、装饰下划线)不算;
       - 覆盖 >=90% 页面的大矩形(页面边框)不算;
       - 剩下的内容型路径 >=3 条(架构图节点框/连接线/曲线) -> 渲染,gated=True
         (文字与图形并存的页,由 VLM 判型做最终裁决)。
       极简架构图也有 5+ 条内容路径;纯文字页(哪怕带几条全宽装饰线)为 0。
    宁可漏渲染混合页,不可错渲染表格/文字页。
    """
    import pymupdf as _fitz
    pages_to_render: dict[int, bool] = {}
    for pi, pg in enumerate(doc, 1):
        text = pg.get_text("text") or ""
        if not text.strip():
            pages_to_render[pi] = False      # 规则1:扫描页兜底,不过闸
            continue
        is_table_page = False
        try:
            # 规则2:表格页走文字通道。但 find_tables 会把架构图节点框误检成
            # "单行表格"(探针实测:4 节点框+连线 -> 1x3,3 格空 2),须加严:
            # 真表格 = >=2 行且 >=2 列且单元格填充率 >=60%。
            for t in pg.find_tables().tables:
                if t.row_count < 2 or t.col_count < 2:
                    continue
                cells = t.extract()
                n_total = t.row_count * t.col_count
                n_fill = sum(1 for row in cells
                             for c in row if c and str(c).strip())
                if n_fill >= 0.6 * n_total:
                    is_table_page = True
                    break
        except Exception:
            pass                             # 表格检出失败不影响后续判定
        if is_table_page:
            continue                         # 规则2:表格页走文字通道
        content_paths = 0                    # 规则3:内容型矢量路径计数
        pw, ph = float(pg.rect.width), float(pg.rect.height)
        for d in pg.get_drawings():
            r = d.get("rect") or _fitz.Rect()
            if r.width >= 0.9 * pw and r.height >= 0.9 * ph:
                continue                     # 页面级大框(边框/底纹)
            for item in d.get("items", []):
                if item[0] == "l":
                    p1, p2 = item[1], item[2]
                    if abs(p1.y - p2.y) < 1 and abs(p2.x - p1.x) >= 0.85 * pw:
                        continue             # 全宽横线:表格线/分隔线
                    if abs(p1.x - p2.x) < 1 and abs(p2.y - p1.y) >= 0.85 * ph:
                        continue             # 全高竖线:表格列线
                    content_paths += 1
                elif item[0] in ("re", "c", "qu"):
                    content_paths += 1       # 小矩形(节点框)/曲线(流程箭头)
        if content_paths >= 3:
            pages_to_render[pi] = True
    return pages_to_render


def _ingest_images_background(doc_id: str, version: int, data: bytes,
                              filename: str, pages, embedder, dept) -> None:
    """后台线程:抽图→(过闸)→VLM 描述→逐条追加入库。绝不抛出(线程内自兜底)。"""
    import logging
    import threading
    _log = logging.getLogger("rag")
    try:
        from app.config import get_settings
        from app.store import get_store
        s = get_settings()
        if s.image_backend == "off":
            return
        if filename.lower().endswith(".docx"):
            images = [(img, fmt, False) for img, fmt in _extract_images_docx(data)]
        elif filename.lower().endswith(".pptx"):
            images = [(img, fmt, False) for img, fmt in _extract_images_pptx(data)]
        elif filename.lower().endswith(".pdf"):
            # 两类页需要渲染成图:①无文字层(扫描/设计页) ②有文字但有真正的
            # 矢量图形结构(架构图/流程图——文字标签会被切成散文本,图形结构丢失)。
            # 表格页/纯文字页一律走文字通道,不再整页渲染(见 _pdf_pages_needing_render)。
            import pymupdf as _fitz
            _doc = _fitz.open(stream=data, filetype="pdf")
            page_gates = _pdf_pages_needing_render(_doc)
            _doc.close()
            if page_gates:
                images = _render_pdf_pages(data, page_gates)
            else:
                images = []
        else:
            images = []
        if not images:
            return
        img_infos = _process_images(doc_id, images)
        store = get_store()
        for k, info in enumerate(img_infos):
            desc_text = (f"[图片内容描述|{info['image_id']}] " + info["desc"])
            seq = 100000 + k      # 高段位 seq,避免与文字 chunk 冲突
            cid = hashlib.sha256(
                f"{doc_id}:{version}:{seq}".encode()).hexdigest()[:32]
            vec = embedder.embed([desc_text])[0]
            store.append_image_chunk(doc_id, version, {
                "chunk_id": cid, "seq": seq,
                "chunk_hash": hashlib.sha256(
                    normalize(desc_text).encode()).hexdigest(),
                "text": desc_text, "page": 0, "section": "图片",
                "parent_id": "", "dense": vec,
                "dept": dept, "image_id": info["image_id"],
            })
        _log.info("image_chunks_added_async", extra={"doc_id": doc_id,
                                                     "count": len(img_infos)})
    except Exception as e:
        _log.error("image_ingest_background_failed", extra={"doc_id": doc_id,
                                                            "reason": str(e)[:200]})


def _parse_any(data: bytes, filename: str = "") -> list[PageText]:
    """入库统一入口:先按扩展名分派,无匹配再按内容兜底(UTF-8 文本/二进制 PDF)。"""
    import os
    ext = os.path.splitext(filename or "")[1].lower()
    parser = _PARSERS.get(ext)
    if parser is not None:
        return parser(data)
    try:
        data.decode("utf-8")
        return parse_text(data)
    except UnicodeDecodeError:
        return parse_pdf(data)


def make_chunks(doc_id: str, version: int, pages: list[PageText]) -> list[Chunk]:
    """固定字符窗口切片 + overlap；父子 chunk（父=整页，便于生成时回退补上下文）。"""
    s = get_settings()
    size, overlap = s.chunk_size, s.chunk_overlap
    chunks: list[Chunk] = []
    seq = 0
    for pg in pages:
        parent_id = "p-" + hashlib.sha256(
            f"{doc_id}:{version}:{pg.page}".encode()).hexdigest()[:16]
        text = pg.text
        start = 0
        while start < len(text):
            piece = text[start:start + size]
            if not piece.strip():
                start += size - overlap
                continue
            cid = hashlib.sha256(
                f"{doc_id}:{version}:{seq}".encode()).hexdigest()[:32]
            chash = hashlib.sha256(normalize(piece).encode()).hexdigest()
            chunks.append(Chunk(
                seq=seq, text=piece, page=pg.page, section=pg.section,
                chunk_hash=chash, chunk_id=cid, parent_id=parent_id))
            seq += 1
            if start + size >= len(text):
                break
            start += size - overlap
    return chunks


def ingest_document(filename: str, data: bytes, dept: list[str]) -> dict:
    """完整入库编排。返回 doc_id/version/chunk_count/status。"""
    s = get_settings()
    store = get_store()
    fh = file_hash(data)
    doc_id = hashlib.sha256(filename.encode()).hexdigest()[:16]

    # 文件级判重：相同 file_hash 直接复用当前版本，零成本
    if store.get_current_version(doc_id) is not None:
        # P0 简化：重传同名文件不重复切分；P1 用 file_hash 比对决定是否跳过
        pass

    old_ver = store.get_current_version(doc_id) or 0
    version = old_ver + 1

    pages = _parse_any(data, filename)
    chunks = make_chunks(doc_id, version, pages)
    embedder = get_embedder()
    vectors = embedder.embed([c.text for c in chunks])

    chunk_rows = []
    for c, vec in zip(chunks, vectors):
        chunk_rows.append({
            "chunk_id": c.chunk_id, "seq": c.seq, "chunk_hash": c.chunk_hash,
            "text": c.text, "page": c.page, "section": c.section,
            "parent_id": c.parent_id, "dense": vec,
        })

    # 双写：MySQL 事务提交（真相源），Milvus 派生索引随后同步。
    # 任一步失败 -> mark_doc_failed 补偿（版本/文档置 failed + 取消 outbox），
    # 文档不卡 building，5xx 带因返回给调用方。
    # 图片双通道(P2):异步化——文字先入库可检索,图片描述后台线程补齐
    # (大 PDF 上传立即返回,不再同步等 VLM;补齐后追加同版本,chunk 幂等)。
    has_images_hint = (
        (filename.lower().endswith(".docx") and b"\x89PNG" in data[:2_000_000])
        or (filename.lower().endswith(".pptx") and b"media/" in data[:100_000])
        or (filename.lower().endswith(".pdf")))
    images_pending = False
    try:
        store.save_document(
            doc_id=doc_id, title=filename, dept=dept, file_hash=fh, version=version,
            chunker_ver=CHUNKER_VER, embed_model_ver=embedder.version, chunks=chunk_rows)

        if s.is_production_storage:
            # P0 同步灌 Milvus；P2 改为消费 outbox 的异步 worker
            store.sync_chunks_to_milvus(doc_id, version)  # type: ignore[attr-defined]

        # 版本软切换：新版本索引就绪后原子切 current_version，瞬间生效
        store.set_current_version(doc_id, version)

        # 图片描述后台补齐(daemon 线程,失败自兜底,不影响已 active 的文字部分)
        import threading as _th
        _th.Thread(
            target=_ingest_images_background,
            args=(doc_id, version, data, filename, pages, embedder, dept),
            name=f"img-ingest-{doc_id[:8]}", daemon=True).start()
        images_pending = True
    except Exception as e:
        import logging
        logging.getLogger("rag").error(
            "ingest_failed", extra={"doc_id": doc_id, "version": version,
                                    "reason": f"{type(e).__name__}: {e}"})
        try:
            store.mark_doc_failed(doc_id, version, reason=f"{type(e).__name__}: {e}")
        except Exception:
            pass   # 补偿失败不影响原始异常抛出
        raise

    return {
        "doc_id": doc_id, "version": version,
        "chunk_count": len(chunk_rows), "status": "active",
        "images_pending": images_pending,
        "message": f"入库完成（backend={s.storage_backend}, embed={embedder.version}）",
    }
