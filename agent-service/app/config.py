from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=("../.env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    service_name: str = "yishixun-agent"
    service_version: str = "0.2.0"

    agent_host: str = "127.0.0.1"
    agent_port: int = 8790
    agent_data_dir: Path = Path("data")

    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen2.5:7b"
    agent_classroom_llm_timeout_s: float = 30.0
    # 教案 draft/revise 输出更长（max_tokens 1400），本地 7B 容易贴近 30s 超时，单独放宽
    agent_lesson_llm_timeout_s: float = 90.0
    agent_embedding_model: str = "bge-m3"
    agent_embedding_dim: int = 1024
    agent_embedding_batch_size: int = 16
    agent_embedding_timeout_s: float = 60.0

    qdrant_mode: str = "server"  # server（Docker/远程）| local（本地文件模式，无需容器）
    qdrant_url: str = "http://127.0.0.1:6333"
    qdrant_local_path: Path = Path("qdrant_local")
    qdrant_collection: str = "yishixun_chunks"

    node_knowledge_db_path: Path = Path("../data/knowledge.db")

    rag_top_k: int = 6
    rag_candidate_k: int = 20
    rag_rrf_k: int = 60
    rag_min_vector_score: float = 0.5
    rag_min_query_overlap: int = 2
    rag_mmr_lambda: float = 0.7
    rag_parent_size: int = 1200
    rag_child_size: int = 400
    rag_child_overlap_ratio: float = 0.15

    agent_memory_min_confidence: float = 0.55
    agent_memory_top_k: int = 5
    agent_memory_max_per_namespace: int = 200
    agent_summary_turn_interval: int = 4
    # 长期记忆向量召回：bge-m3（复用 agent_embedding_model）+ 关键词混合评分；
    # embedding 不可用时自动退回纯关键词，不影响课堂。
    agent_memory_vector_enabled: bool = True
    agent_memory_min_vector_score: float = 0.55
    agent_memory_vector_weight: float = 0.65
    # 用户侧记忆（豆包式）：主对话 / 教案 / 课堂 / 说课共用 user/default 命名空间
    agent_memory_user_top_k: int = 4
    # 主对话回答后是否后台调用本地模型自动提炼用户记忆（关闭后仅显式「记住…」与手动添加）
    agent_memory_auto_extract_enabled: bool = True

    node_mcp_url: str = "http://127.0.0.1:8787/mcp"
    agent_mcp_timeout_s: float = 15.0
    # 第三方 MCP：默认启用官方 Filesystem MCP（只读挂载本地教研资料目录）；
    # 可用 AGENT_MCP_SERVERS（JSON 数组）追加任意 stdio / Streamable HTTP MCP 服务器。
    agent_mcp_servers: str = ""
    agent_mcp_filesystem_enabled: bool = True
    agent_mcp_filesystem_dir: Path = Path("data/mcp-files")
    agent_mcp_filesystem_read_only: bool = True
    agent_mcp_node_command: str = "node"
    # 外部 MCP 资料接入课堂/教案 retrieve 节点（只读、按需读取、零 LLM 成本）
    agent_mcp_knowledge_enabled: bool = True
    agent_mcp_knowledge_server: str = "filesystem"
    agent_mcp_knowledge_max_files: int = 12
    agent_mcp_knowledge_cache_ttl_s: float = 30.0
    agent_mcp_knowledge_top_k: int = 3

    # A2A（Agent-to-Agent）最小演示：把备课 critic 包装为「教研评审 Agent」
    # （Agent Card + JSON-RPC message/send + Task 生命周期 + Artifact）。非产品主链路。
    agent_a2a_enabled: bool = True
    agent_a2a_public_url: str = ""
    agent_a2a_task_ttl_s: float = 3600.0

    # Langfuse 可观测性（traces / generations / prompt management / datasets）
    # 未配置 key 时所有观测为 no-op，不影响本地开发与测试。
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_base_url: str = "https://cloud.langfuse.com"
    langfuse_environment: str = "development"
    langfuse_timeout_s: float = 5.0
    langfuse_prompt_label: str = "production"
    langfuse_prompt_cache_ttl_ms: int = 60000
    langfuse_prompt_orchestrator: str = "yishixun-orchestrator-system"
    langfuse_prompt_student_actor: str = "yishixun-student-actor-system"
    langfuse_prompt_summary: str = "yishixun-summary-system"
    langfuse_prompt_lesson_draft: str = "yishixun-lesson-draft-system"
    langfuse_prompt_lesson_critic: str = "yishixun-lesson-critic-system"
    langfuse_prompt_lesson_revise: str = "yishixun-lesson-revise-system"

    @property
    def runtime_db_path(self) -> Path:
        return self.agent_data_dir / "agent_runtime.db"

    @property
    def rag_db_path(self) -> Path:
        # 索引元数据（chunks / parents / FTS5）与 checkpoint、长期记忆共用 agent_runtime.db
        return self.runtime_db_path

    @property
    def agent_memory_db_path(self) -> Path:
        return self.runtime_db_path

    @property
    def ollama_root(self) -> str:
        root = self.ollama_base_url.strip().rstrip("/")
        root = root.removesuffix("/v1")
        return root


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
