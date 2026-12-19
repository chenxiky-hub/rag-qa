# 企业内部 RAG 智能问答系统 · 技术方案

> 适用场景：千人以下企业内部知识库问答（方向 A · 内部知识助手）
> 文档状态：v0.8（3.5 Rerank 已落地：bge-reranker-v2-m3 本地精排+候选收口+界面直调，生产实测 prompt -92%；v0.7 /search 契约落地为令牌制——service JWT 分密钥 + act_as_*，请求体自填部门 403；v0.6 补前端四页排期；新增对外服务形态——RAG 作为中台上下文供应层）
> 日期：2026-12-16（v0.7：2026-12-19；v0.8：2026-12-19）

---

## 0. 一句话结论

自研轻量版，**MySQL 8 存元信息 + Milvus standalone 存向量**，前端 React 18 + Vite 7（**一个应用四页一个端口**），LLM 生成**复用企业 AI 平台网关**（不自建），**企业身份走钉钉登录**；既服务员工问答（`/chat`），也作为**企业 AI 中台的上下文供应层**（`/search` + MCP 工具，只供带引用的 chunk 不生成答案）；**每个组件都预设切换阈值**，触达阈值再换，不提前过度设计。版本化从第一天做，可观测与可评测从第一天做。双写一致性靠 outbox + 版本软切换治理——这是这套组合唯一需要额外付出的代价，也是必须做对的部分。

---

## 1. 场景基线（所有选型的依据）

| 维度 | 假设值 | 对选型的影响 |
|---|---|---|
| 用户规模 | 1000 人，200–300 日活 | Milvus standalone 足够，不需要 K8s 集群 |
| 问答量 | ~2400 次/天，峰值 1–3 QPS | 向量检索延迟目标 < 200ms，Milvus 轻松满足 |
| 文档量 | 几万份 → 50–100 万 chunk | 起步单机可容纳，且预留了千万级水平扩展路径 |
| 数据类型 | PDF/Word/Excel/PPT/扫描件 | 解析质量是第一风险点，需重点投入 |
| 合规要求 | 部门级权限隔离、引用溯源、操作审计 | 权限字段冗余进 Milvus 做检索阶段过滤，全链路留痕 |
| 团队 | 1–3 人维护，MySQL 技能栈为主 | 复用现有能力；Milvus 是有价值的通用技能沉淀；运维复杂度可控但非零 |

> 若真实数据偏离（向量 > 500 万、峰值 > 50 QPS），按第 6 节切换阈值重新评估。

---

## 2. 整体架构

**系统分层架构图**：

```mermaid
flowchart TB
  subgraph access["接入层"]
    DD["钉钉工作台 · 端内免登<br/>PC 浏览器 · OAuth2 扫码"]
    FE["React 18 + Vite 7<br/>会话页 / 知识库 / 评测"]
    DD --> FE
  end

  subgraph api["API 层 · FastAPI"]
    A["/auth 钉钉鉴权"]
    B["/chat 流式问答"]
    C["/upload 文档入库"]
    E["/eval 评测"]
  end
  FE --> A & B & C & E

  subgraph core["核心链路层"]
    Q["在线：混合召回 → RRF → Rerank → 带引用生成"]
    I["离线：解析 → 结构切片 → BGE-M3 向量化 → 双写"]
  end
  B --> Q
  C --> I

  subgraph model["模型层"]
    GW["企业 AI 平台网关<br/>LLM 生成 · OpenAI 兼容"]
    LOCAL["本地 BGE-M3 + Rerank<br/>Embedding / 重排"]
  end
  Q --> GW
  Q & I --> LOCAL

  subgraph data["数据层"]
    MY["MySQL 8<br/>元信息 / 版本 / outbox / trace / 用户-部门"]
    MI["Milvus standalone<br/>dense+sparse 向量 / scalar 权限过滤"]
  end
  I --> MY & MI
  Q --> MI
  A -. "userId → 部门 → scalar 过滤" .-> MI

  subgraph gov["治理与观测（贯穿全链路）"]
    G["版本 / 血缘 / 幂等 / outbox / 审计 / alias 切换"]
    O["全链路 trace / 五层归因 / 评测集 / bad case 回流"]
  end
```

**链路明细（文字版）**：

```
┌─ 离线索引链路（重活前移）────────────────────────────────┐
│  多格式解析 → 结构感知切片 → 元数据标注 → BGE-M3 向量化 → 双写入库 │
│  (PyMuPDF/docx/openpyxl + OCR)  (父子chunk)   MySQL元信息 + Milvus稠密/稀疏向量 │
│                                              (outbox 保证提交后必投递)       │
└──────────────────────────────────────────────────────────┘

┌─ 在线查询链路（最小充分证据）────────────────────────────┐
│  问题 → MySQL读current_version → Milvus混合召回(dense+sparse+权限) → RRF → Rerank Top5 → 带引用生成 │
└──────────────────────────────────────────────────────────┘

┌─ 治理层 ──────────────────────────────────────────────────┐
│  版本化 + 血缘lineage + 幂等upsert + outbox + 审计 + 缓存 + 限流 + alias原子切换 │
└──────────────────────────────────────────────────────────┘

┌─ 观测/评测层（贯穿两条链路）──────────────────────────────┐
│  全链路trace → 五层归因 → 评测集回归门禁 → bad case 回流闭环 │
└──────────────────────────────────────────────────────────┘
```

**设计原则**：MySQL 是唯一真相源，Milvus 是可从 MySQL 重建的派生索引；索引时把理解成本高的事做完，查询时只做最小充分检索；每一次问答都可回放、可度量、可归因。

---

## 3. 选型决策矩阵（核心）

### 3.1 总体路线：自研轻量版 vs 直接部署 RAGFlow

| | 选自研轻量版 ✅ | 选 RAGFlow |
|---|---|---|
| **为什么** | ① 代码自主，可对接内部系统、权限体系；② 可沉淀为可讲清的技术资产；③ 架构分层可 1:1 借鉴 RAGFlow，不吃亏；④ 观测/评测可按需自建，不被黑盒绑架 | ① 1–2 周开箱上线；② 解析/切片/溯源/工作流全都有；③ 社区活跃（95k star） |
| **为什么不选** | 需自己踩坑，1–2 个月才能稳定 | ① 重（4C/16G/50G 起步 + 5 中间件）；② 1.0 刚从 Python 重写为 Go，迭代激进；③ 定制受限于其抽象；④ 黑盒调参，团队学不到东西 |
| **切换条件** | — | 出现任一：① 团队只有 1 人且要求 2 周内上线；② 需要其复杂 Agent 工作流/多数据源连接器，自研 ROI 太低；③ 评测证明自研检索质量明显落后且无力调优 |

**结论**：选自研，但把 RAGFlow 当架构教科书。它的三个设计必须抄：模板化切片 + 可视化人工干预、多路召回 + 融合重排 + 引用溯源、幂等/版本/血缘/审计治理范式。

---

### 3.2 向量存储：Milvus vs pgvector（主选型）

| | Milvus standalone ✅ | pgvector |
|---|---|---|
| **为什么** | ① 百万到千万级向量可水平扩展，无需分库分表；② dense + sparse 混合召回库内完成（BGE-M3 的 sparse 输出 / 较新版本的内置 BM25 全文检索），**不再需要额外引入 Elasticsearch**；③ 双 collection + alias 原子切换，全量重建不中断服务；④ 分区 + scalar field 过滤，部门级权限在检索阶段生效；⑤ 团队普遍要掌握的生产级向量库，招聘/交接/能力沉淀都有价值 | ① 一个 PostgreSQL 同时搞定向量 + 全文 + 元数据 + 事务，**无双写一致性问题**；② 运维极简，一个容器；③ 千人规模性能完全够 |
| **为什么不选** | ① 多组件（Milvus + etcd + 对象存储），运维比单库重；② 双写一致性要自己治理（outbox + 版本软切换）；③ 千人规模用不满其分布式能力 | ① 单机上限约千万级向量，超大规模需分库分表；② 向量与元信息强耦合，独立扩缩容困难；③ 技能通用性与扩展性弱于 Milvus |
| **切换阈值** | — | 触达任一条即评估退回：① 向量长期 < 100 万且不再增长，组件成本不划算；② 团队确实无力维护 Milvus（etcd/对象存储故障无法排查）；③ 业务要求元信息与向量在同一事务内强一致，不愿承担任何同步延迟 |
| **迁移路径** | — | MySQL 元信息保持不变 → 双写 pgvector → 读切验证 → 停写 Milvus；或用脚本从 MySQL 的 chunk 原文批量重 embed 灌入 pgvector |

> **关键判断**：v0.2 曾推荐 pgvector，理由是"单库消掉双写一致性"。用户拍板翻转——团队技能栈以 MySQL 为主、Milvus 是更通用的 AI 基础设施能力，且需为未来千万级向量预留扩展路径。双写一致性不再是"不可接受"，而是"用四板斧治理的可控成本"（见 4.5）。

---

### 3.3 关系库：MySQL 8.0 vs PostgreSQL（主选型）

| | MySQL 8.0 ✅ | PostgreSQL |
|---|---|---|
| **为什么** | ① 团队普遍熟悉，DBA/运维/招聘成本最低；② 本方案中它**只承担元信息、事务、outbox、trace**，不承担全文检索——PG 的 tsvector 优势在这里用不上；③ JSON 字段存 trace/灵活元数据足够；④ 与企业现有基础设施兼容 | ① pgvector 可做库内向量检索；② tsvector 全文检索强；③ 复杂 JSON/高级 SQL 能力强 |
| **为什么不选** | 全文检索能力弱——但本方案不需要它做检索，检索全在 Milvus | ① 引入一套团队不熟的数据库技能栈；② 其向量/全文优势已被 Milvus 覆盖，等于重复建设 |
| **切换条件** | — | ① 未来要在关系库内直接做向量检索（退回 pgvector 路线）；② 复杂 JSON 查询或高级 SQL 成为瓶颈；③ 公司基建只提供 PostgreSQL |

> v0.2 里"不选 MySQL 因其全文检索弱"的理由，在向量检索下放 Milvus 后**不再成立**——这是选型翻转的核心逻辑。

---

### 3.4 Embedding 模型：BGE-M3 本地 vs 云端 API

| | BGE-M3 本地 ✅ | 云端 API |
|---|---|---|
| **为什么** | ① dense + sparse 一次出，正好喂给 Milvus 做混合召回；② 中文效果好；③ 无调用成本，数据不出内网；④ 可缓存向量 | 效果可能略好、免运维 |
| **为什么不选** | 需 GPU 或 CPU 推理资源（CPU 慢） | ① 数据出内网（合规风险）；② 按量计费，百万 chunk 成本可观；③ 依赖外网稳定性 |
| **切换条件** | — | 评测显示中文检索效果明显不足；或本地无 GPU 且 CPU 索引速度无法接受；或合规允许外传且追求免运维 |

---

### 3.5 Rerank：bge-reranker-v2-m3 本地 vs API ✅（已拍板，P1 已落地）

> **落地状态（2026-12-19）**：已接通生产——bge-reranker-v2-m3 本地交叉编码器，
> 候选收口（RERANK_CANDIDATES=8，CPU 延迟治理）→ Top5 → token 预算截断；
> 生产实测 prompt tokens -92%、引用精准收敛；Admin 界面直调开关/候选/预算，
> 即时生效+切换自动预热。调优表见运维手册 7.1。CPU 8 候选约 12s/问，
> 高频场景升 GPU（RERANK_DEVICE=cuda）或换 API 精排（backend 已抽象可扩展）。

| | 本地 ✅ | API |
|---|---|---|
| **为什么** | Top50→Top5 精度提升明显，本地 CPU/GPU 可跑，延迟可控 | 免运维 |
| **切换条件** | — | 本地延迟 > 500ms 影响体验；或 QPS 高到本地算力成为瓶颈 |

---

### 3.6 LLM 网关：复用企业 AI 平台网关 ✅（已拍板）

> v0.3 曾选自建 LiteLLM；v0.4 翻转——企业已有 AI 平台，网关能力（多厂商接入 / Key 管理 / 成本计量 / 限流熔断）已是现成基础设施，重复建设 = 两套 Key + 两套计量 + 两套限流。

- **为什么**：多厂商模型接入、API Key 管理、token 成本计量、限流熔断都是平台已实现的能力；RAG 项目只做网关的**调用方**，通过 OpenAI 兼容端点接入，零适配成本；成本计量天然按平台既有维度归集，无需重复造轮子
- **不选自建 LiteLLM**：重复建设，且会分裂 Key 管理与成本账本；平台已经是组织的模型出口，再建一个是治理倒退
- **不选直连某厂商**：供应商锁定 + 绕过平台配额与审计，是明确禁止项
- **复用要打通的三个接口点**（这是复用真正的落地工作，见 3.6.1）
- **切换条件**：仅当企业平台网关**不提供 OpenAI 兼容端点**时，加一层薄适配（不是自建网关）；或平台网关长期不可用且无 SLA 承诺，才评估直连

#### 3.6.1 复用平台的三个接口点

| 接口 | 怎么打通 | 不打通的后果 |
|---|---|---|
| **调用** | RAG 侧用标准 OpenAI SDK，`base_url` 指向平台网关端点；模型名用平台注册的模型 ID | 每换一次模型就要改代码 |
| **计量** | 调用时透传 `session_id` / `trace_id` / 业务标签作为 metadata，平台账单按此维度归集 | 成本混在平台总账里，算不出单次问答成本，无法做 P99 成本分析 |
| **trace 关联** | RAG 自己的 `qa_trace` 与平台网关调用日志用**同一个 trace_id** 串联 | 答错时定位不到"平台网关这一跳"的耗时与限流，归因链断在 L5 |

> **关键认知**：复用网关不是"零成本"——真正的工作在**成本归因**和 **trace 打通**。平台买了单，但要能回答"这一次问答花了多少钱、哪一跳慢了"。这正是可观测性章节里"全链路 trace"要覆盖的范围。

> **Embedding / Rerank 不走网关**：BGE-M3 / Rerank 本地常驻，不经过平台网关。理由：调用极高频（每次问答数十次）、零调用费、数据不出内网、不占平台网关配额。网关只管 LLM 生成。

---

### 3.7 文档解析：PyMuPDF + python-docx + openpyxl ✅

| | 自研解析栈 | unstructured / Apache Tika / 商业方案 |
|---|---|---|
| **为什么** | 轻量可控、无重型依赖、可按企业文档特点定制（表格转 Markdown、页眉页脚清洗） | 开箱支持格式多 |
| **为什么不选** | 需自己处理扫描件 OCR（接 PaddleOCR） | ① unstructured 依赖重、启动慢；② 商业方案有成本和锁定 |
| **切换条件** | — | 文档格式极其多样且自研解析覆盖率 < 80%；或扫描件占比高且 OCR 准确率不达标 |

---

### 3.8 编排：手写 Pipeline vs LangChain

| | 手写 Pipeline ✅ | LangChain |
|---|---|---|
| **为什么** | 链路固定（索引 + 查询两条），手写更透明、可控、无版本升级破坏风险 | 组件丰富、社区大 |
| **为什么不选** | 复杂 Agent 编排需自己实现 | 抽象层多、版本变动频繁、调试困难；固定链路用不上其灵活性 |
| **切换条件** | — | 需要复杂多 Agent 编排、工具调用链、动态路由时 |

---

### 3.9 前端：React 18 + Vite 7 ✅（已拍板）

- **为什么**：一步到位做生产级交互——会话列表、引用溯源侧栏、文档/切片管理、权限后台；布局信息架构参考 RAGFlow（主导航 + 二级侧栏 + 主工作区 + 引用侧栏），但**不抄它的 100+ 依赖**（XYFlow/Monaco/Lexical 等一律不要）
- **技术栈**：React 18 + Vite 7 + 轻量 UI 库（shadcn/ui 按需或 Ant Design）+ 单状态管理
- **为什么不选 Streamlit**：一旦要切片可视化编辑、权限后台、多租户管理，Streamlit 立刻不够用，二次重写成本高于一步到位
- **切换条件**：无（若团队完全没有前端资源，可临时用 Streamlit 做 P0 验证，P1 起迁 React）

**一个前端应用，四个页面，一个端口**。知识库不需要单独起服务/开端口——四个页面是同一个 React 应用的不同路由，共用一个 FastAPI 后端、一个对外端口。分开部署只会增加鉴权、CORS、部署复杂度，无收益。

| 页面路由 | 使用者 | 用途 | 排期 |
|---|---|---|---|
| `/chat` | 全员员工 | 提问、看引用溯源、点踩纠错 | **P0** |
| `/knowledge` | 知识管理员 | 上传文档、看切片结果、手动干预切分、重索引、版本回滚 | **P1**（上传 + 切片可视化必须先做，否则 P2 多格式/权限没有操作界面） |
| `/eval` | 运维 / 管理员 | 评测集得分、五层归因看板、bad case 列表 | P1–P2 |
| `/admin` | 管理员 | 用户/部门同步状态、文档级权限配置 | **P2**（多部门权限上线时同步给管理界面） |

> **排期提醒**：之前 P0 只写了"React 会话页骨架"（即 `/chat`），`/knowledge`、`/eval`、`/admin` 三页没有明确排期。若"知识库要给人用"是硬需求（管理员能自助上传、看切片、改权限），这三页必须排进去，否则上线后每次加文档都要研发介入，运营不起来。上表已给出优先级。

---

### 3.10 队列/缓存：数据库 outbox + 内存队列 ✅ vs Kafka

| | outbox + 内存队列 | Kafka / Redis Streams |
|---|---|---|
| **为什么** | 千人规模下消息量小，outbox 表 + 后台 worker 轮询足够，且 outbox 正是双写一致性的关键抓手 | 高吞吐、削峰、可靠投递、多消费者 |
| **为什么不选** | 多 worker 分布式消费需自己协调 | ① 又多一个中间件；② 当前规模用不上其吞吐能力 |
| **切换条件** | — | 索引任务积压严重、需要多 worker 分布式消费、或需要严格削峰时 |

---

### 3.11 企业身份对接：钉钉登录 ✅（已拍板）

> 用户已明确：企业身份用钉钉登录，不自建账号体系、不接 LDAP。

**两种入口，一次登录换身份**：

| 入口 | 场景 | 官方流程（钉钉开放平台） |
|---|---|---|
| **端内免登** | 钉钉工作台 H5 打开应用 | 前端 `dd.requestAuthCode({corpId, clientId})` 拿免登 code → 后端用 Client ID/Secret 换应用 AccessToken → 调「通过免登码获取用户信息」接口拿 `userId` / `unionId` |
| **端外扫码** | PC 浏览器直接访问 | 跳转 `login.dingtalk.com/oauth2/auth`（`scope=openid` 或 `openid corpid`，`response_type=code`）→ 回调拿 code → 换 token → 拿 `userId` + 组织 id |

**登录后的权限链路（关键，决定 RAG 数据隔离是否成立）**：

```
钉钉 userId/unionId → 查本地 user 表（部门 dept / 角色 role / 可访问文档 acl）
                   → 签发系统 JWT（带 dept + acl，避免每请求都调钉钉）
                   → /chat 请求解析 JWT → 部门/acl 作为 Milvus scalar field 过滤条件
                   → 只在权限内的 chunk 参与召回（生成后过滤 = 泄露，禁止）
```

**部门数据来源**：登录时从钉钉通讯录同步 `userId → department 列表` 落 MySQL `user` / `user_dept` 表；定时任务增量同步组织变更（入职/调岗/离职）。**不要每次问答都实时调钉钉通讯录**——延迟高且会被限流。

**为什么不自建账号 / 不选 LDAP**：
- 企业已在钉钉办公，员工天然有钉钉身份，零额外注册与密码管理
- 端内免登体验最好（工作台点开即进），手机号/密码方案在移动端体验差
- 自建账号意味着自己承担密码策略、找回、审计，与"内部工具轻量"原则冲突

**切换条件**：仅当企业弃用钉钉改用其他 IM（企微/飞书）时，替换 3.11 这一层；核心 RAG 链路与权限模型不变（JWT 里的 dept/acl 是通用的）。

> **诚实提示**：钉钉端内免登必须在钉钉客户端内运行，端外浏览器不可用——所以端外必须保留 OAuth2 扫码这条入口，两条缺一不可。

---

### 3.12 对外服务形态：RAG → 企业 AI 中台（双消费方 + MCP 工具）✅（方向已定）

> **这是双向关系，不是单向依赖**：企业 AI 中台给 RAG 提供 LLM 网关（3.6 已拍板），RAG 反过来给中台提供**带引用的知识检索能力**。这正是 RAGFlow 1.0"编排与上下文供应解耦"的思路——中台负责 Agent 编排，RAG 负责供应知识，**不用部署 RAGFlow，自己的 RAG 就是这个上下文供应层**。

**两类消费方，同一套核心，不同返回物**：

| 消费方 | 接口形态 | 返回什么 | 谁来生成答案 |
|---|---|---|---|
| 员工前端 | `/chat` | 完整答案 + 引用 + 溯源 | RAG 侧 LLM（经平台网关） |
| 中台 Agent | `/search` HTTP 接口 + **MCP 工具** `knowledge_search` | 候选 chunk + 引用元数据，**不生成答案** | 中台 Agent 自己 |

**为什么给 Agent 的是"知识工具"而不是"问答服务"**：Agent 自带推理能力，它要的是证据材料，不是另一个模型总结好的答案。让 RAG 再生成一次答案，等于两个模型叠加——答案失真、成本翻倍、责任边界模糊。所以 `/search` 只返回 Top-N chunk + 引用，由 Agent 自己组织语言。

**`/search` 接口定义（供中台/Agent 调用）**：

```
POST /auth/service/login                       # P0 落地：先换 5 分钟短时效服务令牌
Headers: X-Service-Secret: <SERVICE_SHARED_SECRET>
Body: { "actor": "ai-platform", "act_as_dept": ["D01","D07"], "act_as_acl": ["doc:xxx"] }

POST /search
Headers: Authorization: Bearer <service_jwt>   # scope=service，act_as_* 即终端用户权限
Body:
{
  "query": "报销标准是什么",
  "top_k": 10,
  "trace_id": "tr-8f3a..."      # 与中台 Agent trace 同一个 ID
}
Return:
{
  "chunks": [
    { "chunk_id": "...", "text": "...", "score": 0.83,
      "source": { "doc_id":"...", "page":12, "section":"...", "version":"v3" } }
  ],
  "trace_id": "tr-8f3a..."
}
# 只返回候选 chunk + 引用元数据，不调用 LLM 生成答案
# P0 安全约束（已实现）：请求体不得携带 dept/acl——权限只认令牌，带了一律 403
```

**三个必须守住的接口契约**：

1. **权限透传（安全边界）**：中台调用必须带终端用户的 `dept/acl`，RAG 在召回阶段过滤，**不能因为"是中台调的"就放开**。更严格地说：`dept/acl` 必须由中台用终端用户令牌（on-behalf-of）签发，不能让 Agent 自己填参数——否则任何 Agent 都能伪造部门绕过隔离。这是数据隔离的硬边界。
2. **trace 关联**：中台 Agent trace 与 RAG `qa_trace` 用**同一个 `trace_id`** 串起来。否则 Agent 答错时，定位不到是"RAG 没召回"还是"Agent 用错了材料"——五层归因会断在中台这一跳。
3. **工具只供上下文**：`/search` 返回 chunk + 引用，不替 Agent 生成结论（理由见上）。

**MCP 工具封装（排期 P3，不阻塞 P0–P2 内部助手主线）**：把 `/search` 注册成中台的一个 `knowledge_search` 工具，遵循中台已有的 MCP 工具治理范式。工具描述里写清楚"返回候选证据，需自行归纳并标注引用"。

> **诚实提醒**：做成 MCP 工具后**调用量会上涨**——每个 Agent 每一步检索都调，不再受限于人工问答频次。限流和成本归因（3.6 的三个接口点）必须从"锦上添花"升级为"必须做"；`/search` 的 QPS 上限要单独设，避免一个跑飞的 Agent 打满 Milvus。

**切换条件**：无（服务形态是定位，不是可替换组件）。仅当中台没有 MCP/HTTP 调用能力时，退化为只服务员工前端。

---

## 4. 存储与更新设计（双写一致性的核心）

### 4.1 三层 hash

| 层级 | 字段 | 作用 |
|---|---|---|
| 文件级 | `file_hash` = SHA256(原始二进制) | 相同则整份跳过，零成本 |
| 切片级 | `chunk_hash` = SHA256(归一化文本) | 相同则复用旧向量，只重 embed 变化的 chunk |
| 模型级 | `embed_model_ver` + `chunker_ver` | 变了则全量重建，无法增量 |

> 归一化：去多余空白、统一换行，保留原文用于展示引用和 Milvus 重建。否则格式微调会让所有 chunk hash 变化，退化成全量重建。

### 4.2 更新策略：逻辑版本化 + 物理 chunk upsert + 检索认当前版

- **文件层**：同 `doc_id` 在 MySQL 新增 version 记录（`status=building`），旧版继续服务
- **chunk 层**：`chunk_id = hash(doc_id, version, seq)` 作 MySQL 主键 + Milvus 主键，upsert 天然幂等
- **向量层**：Milvus 写新 version 的向量，`version` / `dept` / `acl` 作为 scalar field 随向量一起写；旧版向量保留一个 GC 周期后异步删除
- **切换**：新版索引全量建好后，MySQL 事务原子更新 `current_version`；查询时先从 MySQL 读指针，作为 Milvus expression 的过滤条件（`version = current_version`），瞬间生效，切错一条 UPDATE 回滚

### 4.3 向量重建的两种场景

**增量更新（99% 日常）**：逐 chunk 比对 `chunk_hash`，未变复用旧向量，只 embed 变化部分。100 页文档改 3 段，只 embed 3 段。

**全量重建（仅三种情况）**：换 embedding 模型 / 改维度 / 切片策略大改。用双 collection + alias 原子切换：
- 新 collection `rag_chunk_{model}_v{n}` 后台灌数据，旧 collection 继续服务
- 灌完校验数量/抽样检索通过，把 alias `rag_chunk` 从旧指到新（一瞬间）
- 观察无异常再删旧 collection

不在原 collection 上边删边写——Milvus 的删除是标记删除 + 后台 compaction，边删边写会制造大量空洞。

### 4.4 两套存储的最小结构

**MySQL 8.0**（真相源）：
```
doc(doc_id, current_version, status, title, dept, created_at)
doc_version(doc_id, version, file_hash, chunker_ver, embed_model_ver, status)
chunk(chunk_id PK, doc_id, version, seq, chunk_hash, text, page, section, dept)
outbox(event_id, payload, status, retry_count, created_at)
qa_trace(trace_id PK, user_id, dept, query, ts, stages JSON, answer, feedback, latency_breakdown)
```

**Milvus collection** `rag_chunk_{model}_v{n}`（可从 MySQL 重建）：
```
chunk_id        VARCHAR, PRIMARY KEY
doc_id          VARCHAR
version         INT64        -- 过滤 current_version
dept / acl      VARCHAR      -- 权限过滤（MySQL 冗余副本，以 MySQL 为准）
dense           FLOAT_VECTOR(1024)
sparse          SPARSE_FLOAT_VECTOR   -- BGE-M3 sparse（或改用内置 BM25 全文检索）
page / section  VARCHAR
```
alias `rag_chunk` → 当前 collection，应用只认 alias，不认具体集合名。

### 4.5 双写一致性：生产级七条硬约束

1. **单一真相源**：MySQL 事务提交才算生效；Milvus 是可重建派生索引，chunk 原文存 MySQL，重建时从 MySQL 重 embed 灌入
2. **状态机 + outbox**：`uploaded → chunking → embedding → indexing → active → archived` 每步落库；outbox 保证"DB 提交后必发消息"，杜绝双写丢事件
3. **幂等**：worker 凭 `chunk_id` upsert；消息重投只延长 lease，不重置已完成进度
4. **可见性**：`status=active` + `version=current_version` 双条件才进检索，构建中的版本绝不半路泄漏
5. **回滚**：`current_version` 是可改指针，切错一条 UPDATE 回滚，比删向量重建快几个数量级
6. **冗余字段可重建**：Milvus 里的 `dept`/`acl`/`version` 以 MySQL 为准，重建任务全量覆盖，不允许手工单边修改
7. **审计与缓存**：chunk 带来源/页码/章节/版本/hash，回答存引用快照；embedding 缓存 key 必须拼 `model_ver + chunker_ver`，否则换模型后命中旧向量

> 双写延迟窗口靠 outbox + 版本指针收敛到秒级。**关键认知**：一致性不是"有没有延迟"，而是"延迟期间会不会读到脏数据"——版本软切换保证了不会。

---

## 5. 可观测性与可评测性（核心）

> 这两件事是整个方案的胜负手。没有它们，前面所有选型都只是"看起来合理"，无法证明有效，出了问题也无法定位。RAG 系统的迭代本质是"度量 → 归因 → 改动 → 再度量"的循环。

### 5.1 两个问题的分工

| | 可观测性 Observability | 可评测性 Evaluability |
|---|---|---|
| 回答的问题 | **这一次**为什么答错？ | **整体**质量如何？这次改动是进步还是退步？ |
| 粒度 | 单次请求的个案诊断 | 批量样本的统计度量 |
| 触发 | 用户点踩 / 线上 bad case / 投诉 | 发版前回归 / 定期质检 / 方案对比 |
| 产出 | 定位到具体环节（召回/重排/截断/模型） | 一个可比较的分数（Recall、Faithfulness…） |
| 缺了会怎样 | 只会救火，永远不会根治 | 凭感觉调参，改完不知道变好还是变坏 |

**闭环关系**：线上观测发现 bad case → 沉淀进评测集 → 评测驱动定向改动 → 改动上线 → 观测验证效果。两者缺一，循环就断了。

### 5.2 可观测性：全链路 trace 埋点

**核心动作**：每次问答生成 `trace_id`，贯穿所有阶段，每阶段记录输入、输出、耗时、关键中间量。答错时能完整回放。

```
qa_trace(
  trace_id PK, user_id, dept, query, ts,
  rewrite(stage),            # query 改写前后
  recall_bm25(stage),        # Milvus sparse / BM25 的 top50 chunk_id + score
  recall_vec(stage),         # Milvus dense 的 top50 chunk_id + score
  fuse(stage),               # RRF 融合后排序
  rerank(stage),             # rerank 前后排名 + score
  truncate(stage),           # 送入 LLM 的 chunk_id + 上下文 token 数
  prompt(stage),             # 完整 prompt（脱敏）
  generate(stage),           # 模型输出 + prompt/completion token + 耗时
  cite(stage),               # 引用快照 chunk_id 列表
  answer, feedback, latency_breakdown
)
```

- **全量留存，不采样**：千人次/天完全可承受，bad case 不可预测，采样必然漏掉关键证据
- **脱敏**：query/answer/prompt 存脱敏后文本，满足企业合规
- **耗时分解**：每个阶段单独计时，P99 慢在哪一层一眼可见（尤其能区分是 MySQL 读指针慢还是 Milvus 检索慢）
- **存储**：MySQL 的 JSON 字段即可，与元信息同库

### 5.3 五层归因漏斗（答错后逐层排除）

| 层 | 判定问题 | trace 证据 | 失败归因 | 修复方向 |
|---|---|---|---|---|
| L1 召回 | 标准 chunk 在召回集里吗？ | 召回 top50 的 chunk_id | 否 → 切片/embedding 问题 | 改切片粒度、query 改写、换 embedding |
| L2 重排 | rerank 后它还在前列吗？ | rerank 前后排名与分数 | 否 → rerank 模型问题 | 换 rerank 模型、调 topK 候选数 |
| L3 截断 | 它进了最终 Top5 吗？ | 实际送入 LLM 的 chunk_id | 否 → 截断问题 | 调 K、扩上下文预算、加压缩 |
| L4 上下文 | prompt 里它位置好吗？ | prompt 全文 + chunk 位置 | 否 → lost in the middle | 关键信息前置、重排上下文顺序 |
| L5 生成 | 证据齐了仍然答错？ | prompt + 输出 + 引用快照 | 是 → 模型/prompt 问题 | 改 prompt 指令、换模型、强化拒答 |

> 五层都通过仍答错 → 检查评测集标注是否有误，或问题本身超出知识库范围（应正确拒答）。

### 5.4 可评测性：评测集与指标体系

**评测集设计**（P0 就建，50–100 条起步）：

| 维度 | 要求 |
|---|---|
| 覆盖分层 | 单跳事实、多跳推理、表格数据、否定/排除、无答案拒答，每类 ≥ 10 条 |
| 标注内容 | 每条含 query + gold chunk_id + 标准答案要点 |
| 来源 | 真实高频问题优先 + 人工构造边界 case；bad case 自动回流 |
| 隔离 | 测试集与 prompt/文档调优过程隔离，防止过拟合 |

**分层指标**：

| 层 | 指标 | 测量方式 |
|---|---|---|
| 检索 | Recall@5 / Recall@20、MRR、NDCG@5 | 有 gold chunk 即可自动算，无需 LLM |
| 生成 | Faithfulness（引用是否支撑答案）、Answer Relevancy | ragas 自动评测 + 人工抽检 |
| 系统 | 拒答正确率、幻觉率、延迟 P50/P99、单次成本 | 评测集 + 生产 trace 聚合 |

**回归门禁**：每次改切片策略 / 换模型 / 调 prompt，自动跑一遍评测集，**指标不退步才允许发版**（CI 化）。

| 指标 | 目标 | 测量方式 |
|---|---|---|
| 检索命中率 Recall@5 | ≥ 85% | 自建 50–100 条 QA 评测集 |
| 引用正确率 | ≥ 90% | 人工抽检回答引用的 chunk 是否支持结论 |
| 幻觉率 | ≤ 5% | 评测集中"知识库无答案"的问题应正确拒答 |
| 检索延迟 P99 | < 300ms | trace 埋点聚合 |
| 端到端回答延迟 | < 3s | trace 埋点聚合 |

### 5.5 观测/评测工具选型

| 方案 | 结论 |
|---|---|
| **Langfuse（开源自部署）** ✅ 推荐 | 一个组件覆盖 trace 可视化、prompt 管理、评测集与人工标注；Docker 自部署，数据不出内网 |
| 自建 trace 表 + ragas | 也可行，零新组件，但归因看板/标注界面要自己写 |
| 纯 OpenTelemetry / Jaeger | **不选**：对 RAG 语义（chunk、引用、gold）无感知，调试价值低 |
| 切换阈值 | trace 量 > 10 万/天、需要多团队共享标注与看板时升级专业平台 |

---

## 6. 切换触发条件总表（速查）

| 当前选型 | 切换到 | 触发条件 |
|---|---|---|
| 自研轻量版 | RAGFlow | 团队 1 人 + 2 周上线硬期限；或需要复杂 Agent 工作流且自研 ROI 低 |
| Milvus standalone | Milvus Cluster (K8s) | 单 collection > 1 亿向量；峰值 QPS 数百以上；standalone 单机资源打满 |
| Milvus | pgvector（退回单库） | 向量长期 < 100 万且不增长；团队无力维护 etcd/对象存储；要求元信息与向量强事务同提交 |
| MySQL 8.0 | PostgreSQL | 要在关系库内直接做向量检索；复杂 JSON/高级 SQL 成瓶颈；公司基建只提供 PG |
| BGE-M3 本地 | 云端 Embedding API | 中文效果不达标；无 GPU 且 CPU 太慢；合规允许外传 |
| 本地 Rerank | API Rerank | 本地延迟 > 500ms；QPS 打满算力 |
| 复用企业平台网关 | 薄适配层 / 直连 | 平台无 OpenAI 兼容端点（加适配层，非自建网关）；平台长期无 SLA 且不可用（评估直连） |
| 钉钉登录 | 企微 / 飞书登录 | 企业弃用钉钉改用其他 IM；替换 3.11 身份层即可，RAG 链路与 JWT 里的 dept/acl 权限模型不变 |
| 双消费方（员工 `/chat` + 中台 `/search`） | 只服务员工前端 | 中台无 MCP/HTTP 调用能力时，退化为仅内部问答 |
| 手写 Pipeline | LangChain | 需要复杂多 Agent 编排 |
| React 18 + Vite 7 | —（已拍板） | 无切换阈值；仅当完全无前端资源时可临时 Streamlit 验证 P0 |
| 自建 trace/评测 | Langfuse 专业平台 | trace > 10 万/天；需要多团队共享标注看板 |
| outbox 内存队列 | Kafka / Redis Streams | 任务积压、多 worker 分布式消费、严格削峰 |

---

## 7. 实施路线

| 阶段 | 周期 | 内容 | 验收 |
|---|---|---|---|
| P0 | 1 周 | Docker Compose 起 MySQL 8 + Milvus standalone；PDF 单格式 + 固定切片 + dense 召回 + **经平台网关**带引用回答；**trace 埋点（与平台 trace_id 打通）+ 50 条 QA 集 + 基线指标**；`/chat` 会话页骨架；**钉钉 OAuth2 登录 + userId→部门 JWT** | 端到端跑通，双写入库成功，单问可回放归因，单次成本可查，钉钉登录可用 |
| P1 | 1 周 | 结构切片 + dense/sparse 混合召回 + Rerank + 权限过滤（scalar field）+ 版本化 + alias 预案；**五层归因看板 + 评测回归门禁**；`/knowledge` 上传 + 切片可视化（必须做，否则 P2 无操作界面） | 命中率/引用正确率达标，发版有门禁；管理员可自助上传并查看切片 |
| P2 | 1 周 | 多格式 + OCR + outbox 一致性压测 + **Milvus 故障重建演练** + 审计 + 评测自动化 + bad case 回流；`/admin` 权限配置界面（多部门权限上线时同步） | 指标可复现；模拟 Milvus 数据丢失可从 MySQL 完整重建；管理员可配权限 |
| P3 | 可选 | **`/search` 封装成 MCP 工具供中台 Agent 调用（含权限透传 + trace 关联 + 独立 QPS 限制）**；单文档 Wiki 编译 / Agentic 多轮检索 / Milvus Cluster | 由 P2 数据决定；MCP 工具以中台实际接入排期为准，不阻塞 P0–P2 |

---

## 8. 风险与克制

| 风险 | 应对 |
|---|---|
| **双写一致性窗口** | outbox + 版本指针软切换；P2 专门做一致性压测与故障演练 |
| Milvus 组件运维（etcd/对象存储） | standalone 起步，监控 + 备份 SOP；团队先熟悉再谈 Cluster |
| 解析质量占 60% 工作量 | P1 就投入结构切片，表格单独转 Markdown |
| 过度设计（一上来做知识编译/Agentic） | 先用 P2 数据证明基础版不够，再上 |
| 权限过滤泄露 | 钉钉 userId→部门→JWT，dept/acl 冗余进 Milvus 在检索阶段过滤，不能生成后过滤 |
| 钉钉通讯录被限流 / 延迟 | 登录时同步部门落 MySQL，问答只读本地 user 表与 JWT，不实时调钉钉；定时任务增量同步组织变更 |
| 版本机制后补代价极高 | 第一天就给 chunk 打 version + lineage 字段 |
| 只做功能不做观测/评测 | trace 埋点与评测集与 P0 同步上线；没有度量就不能发版 |
| MCP 化后 Agent 调用量上涨打满 Milvus | `/search` 单独设 QPS 上限；`dept/acl` 由中台 on-behalf-of 令牌签发，Agent 不得自填 |

---

## 9. 决策状态

**已拍板**
1. **方向**：A · 内部知识助手（不做对外客服）
2. **存储**：MySQL 8 存元信息 + Milvus standalone 存向量（v0.3 翻转；团队技能栈 + 扩展预留优先于最少组件）
3. **前端**：React 18 + Vite 7，参考 RAGFlow 布局信息架构，不抄重型依赖
4. **可观测/可评测**：列为核心，从 P0 同步建设
5. **关系库**：MySQL 8（不承担全文检索，检索全在 Milvus）
6. **模型来源**：复用企业 AI 平台网关（OpenAI 兼容端点接入），不自建 LiteLLM；Embedding/Rerank 本地常驻（v0.4 拍板）
7. **企业身份**：钉钉登录（端内免登 + 端外 OAuth2 扫码），userId 映射部门写入 JWT，权限在召回阶段过滤（v0.5 拍板）
8. **前端形态**：一个 React 应用四页（`/chat` P0 / `/knowledge` P1 / `/eval` P1–P2 / `/admin` P2），一个端口，不单独起服务（v0.6 拍板）
9. **对外服务**：RAG 作为中台的上下文供应层——员工走 `/chat`，中台 Agent 走 `/search` + MCP 工具；只供带引用的 chunk 不生成答案，权限透传 + trace 关联（v0.6 拍板）

**待拍板**
10. **起步范围**：P0 直接搭骨架 vs 先定评测集和目录规范

---

## 附：RAGFlow 参考价值来源

- GitHub: https://github.com/infiniflow/ragflow （95k star, Apache-2.0, Go, 1.0 发布于 2026-11-06）
- 1.0 架构博客: https://ragflow.io/blog/announcing-ragflow-1.0-beyond-rag-toward-an-agent-native-database
- 0.27 Agentic Retrieval: https://ragflow.io/blog/ragflow-0.27-knowledge-compilation-and-agentic-retrieval

> 注：官方宣称的 token 节省数据（命中时 90%+、FRAMES 上 30–40%）为官方自测，未经独立验证，仅作方向性参考。
