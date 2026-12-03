"""P1 配置收口：Settings 与旧 os.getenv 实现的等价语义对照。

只验证 infrastructure/settings.py 与 infrastructure/configs.py 的公开结构，
不触碰任何模型 / SSE / 图片行为。全部用例离线、不读真实 .env。
"""

import os
import unittest

from pydantic import ValidationError

from infrastructure.settings import Settings

# configs 第一批直接管理的全部环境变量名；用例前后统一清理，
# 避免本机 .env / 系统环境污染对照结果。
_MANAGED_ENV_KEYS = (
    "CHAT_API_KEY", "CHAT_BASE_URL", "CHAT_MODE_NAME",
    "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODE_NAME",
    "MIMO_API_KEY", "MIMO_BASE_URL", "MIMO_MODE_NAME",
    "QWEN_API_KEY", "DASHSCOPE_API_KEY", "QWEN_BASE_URL", "QWEN_MODE_NAME",
    "KB_CORPUS_DIR", "KB_DIR", "KB_COLLECTION", "KB_EMBEDDING",
    "KB_CHUNK_SIZE", "KB_CHUNK_OVERLAP", "KB_PREVIEW_DIR", "KB_ENABLE_RERANK",
)


class SettingsEquivalenceTest(unittest.TestCase):
    def setUp(self):
        for key in _MANAGED_ENV_KEYS:
            os.environ.pop(key, None)

    def tearDown(self):
        for key in _MANAGED_ENV_KEYS:
            os.environ.pop(key, None)

    def _settings(self, **env) -> Settings:
        for key, value in env.items():
            os.environ[key] = value
        return Settings(_env_file=None)

    def test_defaults_match_legacy_getenv(self):
        """无任何环境变量时，默认值与旧 os.getenv 口径完全一致。"""
        s = self._settings()
        self.assertIsNone(s.chat_api_key)
        self.assertIsNone(s.chat_base_url)
        self.assertIsNone(s.chat_mode_name)
        self.assertIsNone(s.deepseek_api_key)
        self.assertEqual(s.deepseek_base_url, "https://api.deepseek.com")
        self.assertIsNone(s.deepseek_mode_name)
        self.assertIsNone(s.mimo_api_key)
        self.assertEqual(s.mimo_base_url, "http://127.0.0.1:3050/v1")
        self.assertEqual(s.mimo_mode_name, "xiaomi/mimo-v2.6-flash")
        self.assertIsNone(s.qwen_api_key)
        self.assertIsNone(s.dashscope_api_key)
        self.assertEqual(s.qwen_base_url, "https://dashscope.aliyuncs.com/compatible-mode/v1")
        self.assertEqual(s.qwen_mode_name, "qwen3-vl-235b-a22b-instruct")
        self.assertEqual(s.kb_corpus_dir, "kb")
        self.assertEqual(s.kb_dir, "kb/chroma")
        self.assertEqual(s.kb_collection, "dietary_kb")
        self.assertEqual(s.kb_embedding, "bge")
        self.assertEqual(s.kb_chunk_size, 1200)
        self.assertEqual(s.kb_chunk_overlap, 120)
        self.assertEqual(s.kb_preview_dir, "resources/cleaned_preview")
        self.assertEqual(s.kb_enable_rerank, "1")
        self.assertTrue(s.kb_rerank_enabled)

    def test_env_override_keeps_legacy_spellings(self):
        """环境变量覆盖生效；CHAT_MODE_NAME 等既有拼写保留，不改名。"""
        s = self._settings(
            CHAT_MODE_NAME="gpt-x",
            DEEPSEEK_BASE_URL="https://mirror.example.com",
            KB_CHUNK_SIZE="800",
            KB_CHUNK_OVERLAP="64",
            KB_DIR="/tmp/kb-alt",
        )
        self.assertEqual(s.chat_mode_name, "gpt-x")
        self.assertEqual(s.deepseek_base_url, "https://mirror.example.com")
        self.assertEqual(s.kb_chunk_size, 800)
        self.assertEqual(s.kb_chunk_overlap, 64)
        self.assertEqual(s.kb_dir, "/tmp/kb-alt")

    def test_empty_env_falls_back_to_default_for_or_fields(self):
        """旧实现 `os.getenv(NAME) or 默认`：空串等同未配置。"""
        s = self._settings(DEEPSEEK_BASE_URL="", MIMO_MODE_NAME="", QWEN_BASE_URL="")
        self.assertEqual(s.deepseek_base_url, "https://api.deepseek.com")
        self.assertEqual(s.mimo_mode_name, "xiaomi/mimo-v2.6-flash")
        self.assertEqual(s.qwen_base_url, "https://dashscope.aliyuncs.com/compatible-mode/v1")

    def test_empty_env_kept_for_plain_getenv_fields(self):
        """旧实现 `os.getenv(NAME, 默认)`：KB 字段设为空串时不回落默认。"""
        s = self._settings(KB_CORPUS_DIR="", KB_PREVIEW_DIR="")
        self.assertEqual(s.kb_corpus_dir, "")
        self.assertEqual(s.kb_preview_dir, "")

    def test_enable_rerank_only_string_one_is_true(self):
        """KB_ENABLE_RERANK 旧语义：仅 "1" 为真；true/yes/on 一律为假，不静默放宽。"""
        self.assertTrue(self._settings(KB_ENABLE_RERANK="1").kb_rerank_enabled)
        self.assertFalse(self._settings(KB_ENABLE_RERANK="true").kb_rerank_enabled)
        self.assertFalse(self._settings(KB_ENABLE_RERANK="yes").kb_rerank_enabled)
        self.assertFalse(self._settings(KB_ENABLE_RERANK="on").kb_rerank_enabled)
        self.assertFalse(self._settings(KB_ENABLE_RERANK="").kb_rerank_enabled)
        self.assertFalse(self._settings(KB_ENABLE_RERANK="0").kb_rerank_enabled)

    def test_invalid_chunk_size_raises_clear_error(self):
        """KB_CHUNK_SIZE 非法值给出清晰错误；默认值不因校验而改变。"""
        with self.assertRaises(ValidationError):
            self._settings(KB_CHUNK_SIZE="abc")

    def test_missing_optional_keys_do_not_fail_fast(self):
        """可选 Key 全部缺失时 Settings 构造成功，核心进程可启动。"""
        s = self._settings()
        self.assertIsNone(s.chat_api_key)
        self.assertIsNone(s.deepseek_api_key)
        self.assertIsNone(s.mimo_api_key)
        self.assertIsNone(s.qwen_api_key)

    def test_dotenv_and_system_env_priority(self):
        """优先级固定为：系统环境变量 > .env > 代码默认值（文档 §6.2）。"""
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "CHAT_MODE_NAME=from-dotenv\n"
                "DEEPSEEK_BASE_URL=https://dotenv.example.com\n"
                "KB_CHUNK_SIZE=900\n",
                encoding="utf-8",
            )
            # 1) .env 覆盖代码默认值
            s = Settings(_env_file=env_file)
            self.assertEqual(s.chat_mode_name, "from-dotenv")
            self.assertEqual(s.deepseek_base_url, "https://dotenv.example.com")
            self.assertEqual(s.kb_chunk_size, 900)
            # 2) .env 未提供的字段落回代码默认值
            self.assertEqual(s.kb_collection, "dietary_kb")
            self.assertEqual(s.kb_chunk_overlap, 120)
            # 3) 系统环境变量优先于 .env
            os.environ["CHAT_MODE_NAME"] = "from-system-env"
            s2 = Settings(_env_file=env_file)
            self.assertEqual(s2.chat_mode_name, "from-system-env")
            self.assertEqual(s2.deepseek_base_url, "https://dotenv.example.com")


class ConfigsPublicStructureTest(unittest.TestCase):
    """configs 公开结构名与调用方式保持不变（第一批只迁移直接管理字段）。"""

    def test_model_configs_keys(self):
        from infrastructure.configs import MODEL_CONFIGS

        self.assertEqual(set(MODEL_CONFIGS), {"gpt", "deepseek", "mimo"})
        for cfg in MODEL_CONFIGS.values():
            self.assertEqual(set(cfg), {"api_key", "base_url", "model_name"})

    def test_vision_configs_keys(self):
        from infrastructure.configs import VISION_CONFIGS

        self.assertEqual(set(VISION_CONFIGS), {"qwen"})

    def test_kb_config_keys_and_types(self):
        from infrastructure.configs import KB_CONFIG

        self.assertEqual(
            set(KB_CONFIG),
            {
                "corpus_dir", "kb_dir", "collection_name", "embedding_backend",
                "chunk_size", "chunk_overlap", "preview_dir", "enable_rerank",
            },
        )
        self.assertIsInstance(KB_CONFIG["chunk_size"], int)
        self.assertIsInstance(KB_CONFIG["chunk_overlap"], int)
        self.assertIsInstance(KB_CONFIG["enable_rerank"], bool)


if __name__ == "__main__":
    unittest.main()