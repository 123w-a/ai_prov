"""运行配置的类型化模型（P1 配置小步收口）。

只覆盖 ``infrastructure/configs.py`` 直接管理的字段（MODEL_CONFIGS / VISION_CONFIGS /
KB_CONFIG）；其他模块的 ``os.getenv`` 按配置归属分批处理，不在本文件一次性收仓。

等价语义约束（与旧 ``os.getenv`` 实现逐一对照，
见 ``tests/infrastructure/test_settings_equivalence.py``）：

- 可选 Key（对话模型 / 视觉 / DashScope）缺失**不得** fail-fast：字段一律可选，默认 None。
- 带默认值的 URL / 模型名沿用旧 ``os.getenv(...) or "默认"`` 口径：环境变量为空串时回落默认。
- ``KB_ENABLE_RERANK`` 刻意保持字符串 + 仅 ``"1"`` 为真的旧语义，不改为 Pydantic bool：
  bool 会静默接受 true/yes/on 等输入，属于未决策的行为变更，不做。
- ``KB_CHUNK_SIZE`` 等非法值抛 ValidationError（比旧 ``int()`` 的 ValueError 更清晰），
  默认值不因校验而改变。
"""

from __future__ import annotations

from pydantic import ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ── 对话模型（gpt / deepseek / mimo 三档）────────────────────────────
    chat_api_key: str | None = None
    chat_base_url: str | None = None
    chat_mode_name: str | None = None

    deepseek_api_key: str | None = None
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_mode_name: str | None = None

    mimo_api_key: str | None = None
    mimo_base_url: str = "http://127.0.0.1:3050/v1"
    mimo_mode_name: str = "xiaomi/mimo-v2.6-flash"

    # ── 视觉模型（qwen；QWEN_API_KEY 缺省时复用 DashScope Key）───────────
    qwen_api_key: str | None = None
    dashscope_api_key: str | None = None
    qwen_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    qwen_mode_name: str = "qwen3-vl-235b-a22b-instruct"

    # ── RAG 知识库（rag/ingest.py 与 rag/retriever.py 消费 KB_CONFIG）────
    kb_corpus_dir: str = "kb"
    kb_dir: str = "kb/chroma"
    kb_collection: str = "dietary_kb"
    kb_embedding: str = "bge"
    kb_chunk_size: int = 1200
    kb_chunk_overlap: int = 120
    kb_preview_dir: str = "resources/cleaned_preview"
    # 刻意保持字符串：旧实现 ``os.getenv("KB_ENABLE_RERANK", "1") == "1"``，
    # 仅 "1" 为真；true/yes/on 等输入一律为假（等价语义，见模块 docstring）。
    kb_enable_rerank: str = "1"

    @field_validator(
        "deepseek_base_url",
        "mimo_base_url",
        "mimo_mode_name",
        "qwen_base_url",
        "qwen_mode_name",
        mode="before",
    )
    @classmethod
    def _empty_falls_back_to_default(cls, value, info: ValidationInfo):
        """旧实现是 ``os.getenv(NAME) or 默认``：环境变量为空串等同于未配置。"""
        if isinstance(value, str) and not value.strip():
            return cls.model_fields[info.field_name].default
        return value

    @property
    def kb_rerank_enabled(self) -> bool:
        return self.kb_enable_rerank == "1"