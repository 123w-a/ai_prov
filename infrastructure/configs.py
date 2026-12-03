from dotenv import load_dotenv  # 读取环境变量

load_dotenv()  # 加载环境变量；infrastructure.paths 等模块可能在 configs 之前导入，
# 依赖 .env 先进入 os.environ，这个副作用必须保留。

from infrastructure.settings import Settings  # noqa: E402

# Settings 在导入时构造一次：环境变量名、默认值与旧 os.getenv 实现逐一对照，
# 等价语义由 tests/infrastructure/test_settings_equivalence.py 固定。
_settings = Settings()

MODEL_CONFIGS = {  # 模型配置
    "gpt": {
        "api_key": _settings.chat_api_key,
        "base_url": _settings.chat_base_url,
        "model_name": _settings.chat_mode_name,
    },
    "deepseek": {
        "api_key": _settings.deepseek_api_key,
        # 缺省时必须落到官方端点：ChatOpenAI 对 None 会静默回退 api.openai.com，
        # 导致 deepseek key 打错门（40s-167s 假慢/黑洞的真凶）。
        "base_url": _settings.deepseek_base_url,
        "model_name": _settings.deepseek_mode_name,
    },
    # 2026-10-08 用户指令「切成mimo」：走本机 commandcode-proxy（与 DSH 同一网关），
    # key 从 DSH 凭据库搬入 .env 的 MIMO_API_KEY（值不在源码/日志中出现）。
    "mimo": {
        "api_key": _settings.mimo_api_key,
        "base_url": _settings.mimo_base_url,
        "model_name": _settings.mimo_mode_name,
    },
}

VISION_CONFIGS = {
    "qwen": {
        # 视觉链路固定在国产模型上；复用已有 DashScope Key，避免中转站波动。
        "api_key": _settings.qwen_api_key or _settings.dashscope_api_key,
        "base_url": _settings.qwen_base_url,
        "model_name": _settings.qwen_mode_name,
    },
}

# RAG 知识库配置（rag/ingest.py 与 rag/retriever.py 均从 configs.KB_CONFIG 读取，
# 未定义时它们各自使用默认值；这里按 配置key.md 统一收口）
KB_CONFIG = {
    "corpus_dir": _settings.kb_corpus_dir,
    "kb_dir": _settings.kb_dir,
    "collection_name": _settings.kb_collection,
    "embedding_backend": _settings.kb_embedding,
    "chunk_size": _settings.kb_chunk_size,
    "chunk_overlap": _settings.kb_chunk_overlap,
    "preview_dir": _settings.kb_preview_dir,
    "enable_rerank": _settings.kb_rerank_enabled,
}
