"""全局配置：环境变量驱动，支持四档降级模式。

设计意图：P0 骨架默认零外部依赖可跑通；接真实组件只需改 .env，不改代码。
"""
from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # ---- 四档模式切换 ----
    storage_backend: str = "memory"      # memory | mysql_milvus
    embed_backend: str = "hash"          # hash | local
    llm_backend: str = "mock"            # mock | platform
    auth_mode: str = "dev"               # dev | dingtalk

    # ---- 应用 ----
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    log_level: str = "INFO"

    # ---- 切片 ----
    chunk_size: int = 500
    chunk_overlap: int = 80
    top_k: int = 20
    context_token_budget: int = 2000

    # ---- Rerank 精排(P1,方案 3.5)----
    rerank_backend: str = "off"          # off | local；默认 off(零依赖快速开始)，生产/联调在 .env 设 RERANK_BACKEND=local(已实测:prompt -92%)
    rerank_model_path: str = "models/bge-reranker-v2-m3"
    rerank_device: str = "cpu"           # cpu | cuda
    rerank_top_n: int = 5                # 精排后送入上下文的条数上限
    rerank_candidates: int = 8           # 喂给精排器的候选上限(CPU 每+1 约+1.5s,质量损益集中在前几位)

    # ---- 多轮查询改写(会话追问→自包含查询)----
    rewrite_enabled: bool = True         # 有会话历史时才触发;单轮主路径零开销零延迟
    rewrite_max_turns: int = 3           # 改写器读会话最近 N 轮(3 轮=6 条消息),防 prompt 膨胀

    # ---- 图片理解(P2:架构图/流程图双通道)----
    image_backend: str = "vlm-api"       # off | vlm-api(走平台网关视觉模型)
    image_vlm_model: str = "glm"         # 网关注册的视觉模型 ID
    image_min_kb: int = 2                # 小于此 KB 视为图标/装饰(PIL 线条架构图约 4KB,勿设高)
    image_max_per_doc: int = 20          # 单文档最多描述图片数(成本护栏)

    # ---- memory 存储 ----
    sqlite_path: str = "./data/rag_demo.db"
    embed_dim: int = 256                 # hash 模式维度；local BGE-M3 必须 1024

    # ---- MySQL + Milvus ----
    mysql_host: str = "127.0.0.1"
    mysql_port: int = 3306
    mysql_user: str = "rag"
    mysql_password: str = ""
    mysql_db: str = "rag_qa"
    mysql_pool_size: int = 4           # 连接池大小;峰值 1-3 QPS 单机 4 足够,多 worker 部署时可调大
    milvus_uri: str = "http://127.0.0.1:19530"
    milvus_collection: str = "rag_chunk_hash_v1"
    milvus_alias: str = "rag_chunk"

    # ---- local embedding ----
    model_path: str = "BAAI/bge-m3"
    model_device: str = "cpu"

    # ---- platform LLM 网关 ----
    platform_base_url: str = ""
    platform_api_key: str = ""
    platform_model: str = "deepseek-chat"
    platform_pass_metadata: bool = True
    platform_timeout: float = 60.0

    # ---- 钉钉 ----
    dingtalk_corp_id: str = ""
    dingtalk_client_id: str = ""
    dingtalk_client_secret: str = ""
    dingtalk_redirect_uri: str = "http://localhost:8000/auth/callback"
    jwt_secret: str = "dev-only-secret-change-in-production"
    jwt_expire_hours: int = 8

    # ---- dev 假用户 ----
    dev_user_id: str = "dev_user_001"
    dev_dept: str = "dept_tech"
    dev_role: str = "admin"
    # 钉钉模式下的演示通道开关：true 时登录页保留「演示账号」入口（固定演示身份，
    # 每次使用落审计日志）。生产默认 false——后门可见、留痕、可随时焊死。
    allow_demo_login: bool = False

    # ---- 中台服务身份（方案 3.12 on-behalf-of）----
    # 与企业 AI 中台共享的密钥（HS256 对称签名：中台用同一密钥签 service JWT）。
    # 为空则 /search 只接受员工 JWT；生产接入中台时必须设置。
    service_shared_secret: str = ""
    # 兼容开关：true 时 /search 允许请求体声明 dept/acl（旧契约）。
    # 默认 False——请求体传 dept 属于越权声明（P0 安全修复）。生产必须保持 False。
    allow_search_dept_passthrough: bool = False

    # ---- 生产化：限流 / 降级 / CORS / 上传 / trace 保留 ----
    rate_limit_qps: int = 20
    search_rate_limit_qps: int = 30
    breaker_threshold: int = 5
    breaker_cooldown: float = 30.0
    cors_origins: str = "http://localhost:5173"   # 逗号分隔；生产必须企业域名白名单
    max_upload_mb: int = 50
    trace_retention_days: int = 90
    strict_production: bool = False                # true 时启动即校验生产配置

    @property
    def is_production_storage(self) -> bool:
        return self.storage_backend == "mysql_milvus"

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    def validate_production(self) -> list[str]:
        """返回不合规项列表；启动时若为生产模式则拒绝带病上线。"""
        issues: list[str] = []
        if self.jwt_secret == "dev-only-secret-change-in-production":
            issues.append("JWT_SECRET 仍是开发默认值，必须改为强随机值")
        if self.is_production_storage and not self.mysql_password:
            issues.append("MYSQL_PASSWORD 未设置")
        if self.llm_backend == "platform" and not (self.platform_base_url and self.platform_api_key):
            issues.append("LLM_BACKEND=platform 但 PLATFORM_BASE_URL / PLATFORM_API_KEY 未配置")
        if self.auth_mode == "dingtalk" and not (
            self.dingtalk_corp_id and self.dingtalk_client_id and self.dingtalk_client_secret
        ):
            issues.append("AUTH_MODE=dingtalk 但钉钉凭证不完整")
        if "*" in self.cors_origin_list:
            issues.append("CORS_ORIGINS 含通配符 '*'，生产必须收敛到企业域名白名单")
        if self.allow_search_dept_passthrough:
            issues.append("ALLOW_SEARCH_DEPT_PASSTHROUGH=true 属安全降级配置，"
                          "/search 允许调用方自填部门，生产环境必须关闭")
        if not self.service_shared_secret:
            issues.append("SERVICE_SHARED_SECRET 未设置：/search 的中台服务身份"
                          "（on-behalf-of）不可用，只有员工 JWT 可调用")
        return issues


@lru_cache
def get_settings() -> Settings:
    return Settings()
