# RAG Knowledge QA · 企业内部知识问答系统

> 生产级 RAG 全链路：MySQL 8 + Milvus 双写 / BGE-M3 语义向量 / 双路召回 + RRF 融合 /
> OpenAI 兼容网关接入 / 部门级权限隔离 / 全链路 trace 五层归因 / 版本软切换与一致性对账。

配套文档：[技术方案](docs/RAG系统技术方案.md) · [部署与运维手册](docs/部署与运维手册.md) · [部署快速开始](docs/部署快速开始.md)

## 架构一览

```
                      ┌──────────────────────────────────────────┐
  React 前端           │  FastAPI 应用层                            │
  /chat /knowledge     │  鉴权(JWT/钉钉) · 限流 · 熔断降级 · trace    │
  /eval  /admin        └──────┬───────────────┬───────────────────┘
                             │               │
                    ┌────────▼───────┐  ┌────▼─────────┐
                    │ MySQL 8（真相源）│  │ Milvus（派生索引）│  ← 可从 MySQL 全量重建
                    │ doc/chunk/     │  │ dense 向量 +    │
                    │ outbox/trace   │  │ 版本+权限过滤    │
                    └────────────────┘  └──────────────┘
                    双写一致性：outbox + 幂等 upsert + alias 原子切换

  检索链路：query → BGE-M3 语义向量 ─┐
                                   ├→ RRF 融合 → Rerank(P1) → 带引用生成
           BM25 关键词（bigram+IDF）─┘   （LLM 走 OpenAI 兼容网关）
```

## 核心特性

- **双路召回**：BGE-M3 语义（同义改写命中）+ BM25 关键词（精确形词），RRF 融合免调参
- **Rerank 精排**：bge-reranker-v2-m3 交叉编码器（候选收口控 CPU 延迟）+ 上下文真截断（token 预算）；生产实测 prompt tokens -92%（8152→617）、引用从 20 条收敛到 2-3 条精准命中；**Admin 界面直改开关/候选数/预算，即时生效，切换自动预热**
- **权限隔离**：部门交集 + 文档级 ACL 两维度，在召回候选池阶段过滤（非生成后过滤）
- **中台服务身份**：`/auth/service/login` 换短时效 service JWT（与主 JWT 分密钥签发），`act_as_*` 声明终端用户权限；请求体自填部门默认 403（on-behalf-of，防越权）
- **版本治理**：文档更新逻辑新增版本，`current_version` 指针软切换，alias 蓝绿原子切换，旧向量 GC 已上线（`scripts/gc_vectors.py`，cron 每日对账后自愈）
- **可观测**：每问一条 trace，五层归因证据（embed/召回双路/融合/截断/生成），P50/P99 聚合
- **可评测**：评测集构建器 + Wilson 置信区间三态门禁（PASS/UNDETERMINED/FAIL）
- **反馈闭环**：点踩 → bad case 池 → 评测集 → 定向优化 → 回归验证
- **知识编译**：单文档规则版 Wiki 编译（标题/数值/要点抽取 → 导览 chunk 可检索）
- **线程安全存储**：MySQL 连接锁 + 断线重连（真实并发故障修复过）

## 快速开始（3 分钟，零外部依赖）

```bash
git clone <repo-url> && cd rag-qa-project
pip install -r requirements.txt

# 降级模式：SQLite + hash 向量 + mock 生成（不需要 Docker/Key）
python scripts/init_db.py
python -m uvicorn app.main:app --port 8000

cd web && npm install && npm run dev   # http://localhost:5173
```

零依赖备选（装不上包时）：`python server_stdlib.py --port 8000`（标准库等价服务 + 单文件前端）。

## 接入真实组件（改 `.env`，不改代码）

```bash
cp .env.example .env
```

| 变量 | 作用 |
|---|---|
| `STORAGE_BACKEND=mysql_milvus` | 切 MySQL + Milvus（`docker compose up -d milvus milvus-etcd`） |
| `EMBED_BACKEND=local` | 切 BGE-M3 本地模型（需下载，见部署快速开始） |
| `LLM_BACKEND=platform` | 切 OpenAI 兼容网关（`PLATFORM_BASE_URL` + `PLATFORM_API_KEY`） |
| `AUTH_MODE=dingtalk` | 切钉钉登录（端内免登 + 端外 OAuth2） |

> ⚠️ 切 `EMBED_BACKEND=local` 时 `EMBED_DIM` 必须 1024 且换 `MILVUS_COLLECTION` 名（向量空间不可混用）。

## 自测与验证

```bash
python scripts/selftest_e2e.py          # 核心不变量 7 项
python scripts/test_p0_security.py      # P0 安全：越权/伪造令牌/服务身份/归档 23 用例
python scripts/test_rerank_wiring.py    # Rerank/截断接线：off 回退/截断记录/服务令牌 7 用例
python scripts/test_store_hardening.py --mysql-only   # 存储加固：池并发/聚合/归档/failed态 9 用例(需MySQL)
python scripts/test_platform.py         # LLM 网关联调（4 步：Key→模型→调用→端到端）
python scripts/consistency_check.py     # MySQL↔Milvus 对账（漏投递/幽灵证据/长pending）
python scripts/compile_wiki.py --all    # 知识编译
python eval/build_qa_set.py --from-docs # 从已入库文档生成分层 QA 草稿
python eval/gate.py --qa-set <你的QA集>  # 评测回归门禁（Wilson CI 三态）
python scripts/push_guard.py            # 推送前安全检查（防凭证泄漏）
```

## 目录结构

```
app/            # 后端
  retrieval.py  #   BM25（中文 bigram+IDF）+ RRF 融合
  store.py      #   MemoryStore / MySQLMilvusStore（线程安全+断线重连）
  compiler.py   #   知识编译（规则版 wiki，双写一致）
  production.py #   限流/熔断/降级/JSON结构化日志/请求ID
      ingest.py     #   PDF/Word/Excel/PPT/TXT 解析→切片→三层hash→双写→版本软切换
  governance.py #   五层归因 trace + 成本计量
  generate.py   #   OpenAI 兼容网关 client + 带引用生成
  auth.py       #   JWT + 钉钉双入口
web/            # React 18 + Vite 7 四页前端（chat/knowledge/eval/admin）
scripts/        # init_db / deploy / backup / consistency_check / rebuild_milvus /
                # selftest_e2e / test_platform / push_guard / cron_jobs
eval/           # build_qa_set（QA构建器）/ gate（Wilson CI 门禁）
docs/           # 技术方案 / 部署与运维手册 / 部署快速开始
```

## 已验证状态

- 全链路生产栈真实运行：MySQL 8 + Milvus + BGE-M3 + OpenAI 兼容网关 + 双路召回
- 17 组回归自测 + 23 组 P0 安全用例全过（权限隔离零泄露 / 越权声明 403 / 双向伪造令牌拒绝 / 双写一致性 / 并发安全）
- 生产机制实战验证过：alias 蓝绿切换、版本软切换、断线重连；MySQL 重建 Milvus 的 dept 过滤契约已与检索对齐（完整演练：`rebuild_milvus.py --check`）
- 旧向量 GC 已实现并接入每日 cron（`scripts/gc_vectors.py`：一致性对账发现 → 按 chunk_id 精确清理三类 orphan——旧版本/幽灵文档/幽灵行，占比>50% 护栏拒绝并提示走全量重建）；`rebuild_milvus.py` 全量重建保留为灾备手段

## License

Apache-2.0
