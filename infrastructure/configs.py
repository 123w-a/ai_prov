import os#操控文件
from dotenv import load_dotenv#读取环境变量

load_dotenv()#加载环境变量

MODEL_CONFIGS = {#模型配置
    "gpt": {
        "api_key": os.getenv("CHAT_API_KEY"),
        "base_url": os.getenv("CHAT_BASE_URL"),
        "model_name": os.getenv("CHAT_MODE_NAME"),
    },
    "deepseek": {
        "api_key": os.getenv("DEEPSEEK_API_KEY"),
        # 缺省时必须落到官方端点：ChatOpenAI 对 None 会静默回退 api.openai.com，
        # 导致 deepseek key 打错门（40s-167s 假慢/黑洞的真凶）。
        "base_url": os.getenv("DEEPSEEK_BASE_URL") or "https://api.deepseek.com",
        "model_name": os.getenv("DEEPSEEK_MODE_NAME"),
    },
    # 2026-10-08 用户指令「切成mimo」：走本机 commandcode-proxy（与 DSH 同一网关），
    # key 从 DSH 凭据库搬入 .env 的 MIMO_API_KEY（值不在源码/日志中出现）。
    "mimo": {
        "api_key": os.getenv("MIMO_API_KEY"),
        "base_url": os.getenv("MIMO_BASE_URL") or "http://127.0.0.1:3050/v1",
        "model_name": os.getenv("MIMO_MODE_NAME") or "xiaomi/mimo-v2.6-flash",
    },
}

VISION_CONFIGS = {
    "qwen": {
        # 视觉链路固定在国产模型上；复用已有 DashScope Key，避免中转站波动。
        "api_key": os.getenv("QWEN_API_KEY") or os.getenv("DASHSCOPE_API_KEY"),
        "base_url": os.getenv("QWEN_BASE_URL")
        or "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model_name": os.getenv("QWEN_MODE_NAME")
        or "qwen3-vl-235b-a22b-instruct",
    },
}

# RAG 知识库配置（rag/ingest.py 与 rag/retriever.py 均从 configs.KB_CONFIG 读取，
# 未定义时它们各自使用默认值；这里按 配置key.md 统一收口）
KB_CONFIG = {
    "corpus_dir": os.getenv("KB_CORPUS_DIR", "kb"),
    "kb_dir": os.getenv("KB_DIR", "kb/chroma"),
    "collection_name": os.getenv("KB_COLLECTION", "dietary_kb"),
    "embedding_backend": os.getenv("KB_EMBEDDING", "bge"),
    "chunk_size": int(os.getenv("KB_CHUNK_SIZE", "1200")),
    "chunk_overlap": int(os.getenv("KB_CHUNK_OVERLAP", "120")),
    "preview_dir": os.getenv("KB_PREVIEW_DIR", "resources/cleaned_preview"),
    "enable_rerank": os.getenv("KB_ENABLE_RERANK", "1") == "1",
}
# ============================ AI 生图配置（2026-12-02 收口） ============================
# 原先散在 services/image_gen.py 模块级，现统一搬到 configs；下游以同名常量导入，
# 引用点与测试 patch（函数级）均不受影响。含义见 services/image_gen.py 原注释。
DASHSCOPE_API_KEY = os.getenv("DASHSCOPE_API_KEY", "")   # 通义万相 / 阿里云百炼 API Key（留空则功能降级）
WANX_MODEL = os.getenv("WANX_MODEL", "wanx2.1-t2i-turbo")  # 默认 turbo：稳定、快速；需要更精致再显式切 plus
WANX_SIZE = os.getenv("WANX_SIZE", "1024*1024")            # 生成分辨率
WANX_TIMEOUT_S = int(os.getenv("WANX_TIMEOUT_S", "20"))    # 单次生图超时；改用 plus 时可显式调大
IMAGE_QUALITY_ENABLED = os.getenv("IMAGE_QUALITY_ENABLED", "1").strip().lower() not in {
    "0", "false", "no", "off",
}
IMAGE_QUALITY_TIMEOUT_S = int(os.getenv("IMAGE_QUALITY_TIMEOUT_S", "8"))
IMAGE_GENERATION_BUDGET_S = int(os.getenv("IMAGE_GENERATION_BUDGET_S", "45"))
# 纠错重生成至少要留出一次完整尝试的时间窗；不足时直接采用首图，
# 避免同步再等一轮生图把整轮补图预算顶穿（实测一次完整纠错约再多花 20s）。
IMAGE_STRICT_RETRY_MIN_S = int(os.getenv("IMAGE_STRICT_RETRY_MIN_S", "12"))
# 缓存容量上限：条目只增不减会让缓存文件无限膨胀（FIFO 淘汰，见 image_gen 注释）。
CACHE_MAX_ENTRIES = int(os.getenv("CHEF_DISH_IMAGE_CACHE_MAX", "400"))

# ============================ OSS 配置（2026-12-02 收口） ============================
OSS_ENDPOINT = os.getenv("OSS_ENDPOINT")
OSS_BUCKET = os.getenv("OSS_BUCKET")
OSS_ACCESS_KEY = os.getenv("OSS_ACCESS_KEY")
OSS_SECRET_KEY = os.getenv("OSS_SECRET_KEY")
OSS_BASE_URL = os.getenv("OSS_BASE_URL")
# 上传前压图（WebP）：OSS 计费大头是外网流出流量，压图直接降费提速。
WEBP_QUALITY = int(os.getenv("OSS_IMAGE_WEBP_QUALITY", "90"))
WEBP_MIN_GAIN = float(os.getenv("OSS_IMAGE_WEBP_MIN_GAIN", "0.08"))
WEBP_METHOD = int(os.getenv("OSS_IMAGE_WEBP_METHOD", "4"))
