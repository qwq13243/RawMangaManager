
from core.database import db

# Constants
DEFAULT_rpm_TRANSLATION = 60
DEFAULT_TRANSLATION_MAX_RETRIES = 3
DEFAULT_PROMPT = "你是一个专业的漫画翻译助手。请将外语漫画文本翻译成流畅、自然的中文。保留原文的情感和语调。"
DEFAULT_TRANSLATE_JSON_PROMPT = """你是一个专业的漫画翻译助手。请将外语漫画文本翻译成流畅、自然的中文。
请以 JSON 格式输出，格式如下：
{
    "translated_text": "翻译后的中文文本"
}
"""
BAIDU_TRANSLATE_ENGINE_ID = 'baidu'
YOUDAO_TRANSLATE_ENGINE_ID = 'youdao'
CUSTOM_OPENAI_PROVIDER_ID = 'custom'

PROJECT_TO_BAIDU_TRANSLATE_LANG_MAP = {'zh': 'zh', 'en': 'en', 'ja': 'jp'}
PROJECT_TO_YOUDAO_TRANSLATE_LANG_MAP = {'zh': 'zh-CHS', 'en': 'en', 'ja': 'ja'}
DEFAULT_FILL_COLOR = (255, 255, 255)

# Provider Base URLs：由 core.trans 的服务商注册表派生（唯一真源，别在这里加硬编码）
from core.trans import registry as _provider_registry

PROVIDER_BASE_URLS = {spec.key: spec.default_base_url for spec in _provider_registry.all()
                      if spec.default_base_url}

# Rendering Constants
DEFAULT_FONT_RELATIVE_PATH = 'msyh.ttc' # Use Microsoft YaHei as default on Windows
DEFAULT_FONT_SIZE = 20
DEFAULT_TEXT_COLOR = (0, 0, 0)
DEFAULT_STROKE_ENABLED = True
DEFAULT_STROKE_COLOR = (255, 255, 255)
DEFAULT_STROKE_WIDTH = 3
DEFAULT_ROTATION_ANGLE = 0
DEFAULT_TEXT_DIRECTION = 'auto'

class SaberConfig:
    @property
    def model_provider(self):
        return db.get_setting('saber_model_provider', 'siliconflow')
    
    @property
    def api_key(self):
        return db.get_setting('saber_api_key', '')
    
    @property
    def base_url(self):
        # 地址决策统一走服务商注册表（不再各处硬编码 / 判断 custom）
        from core.trans import registry as provider_registry
        return provider_registry.base_url_for(self.model_provider,
                                              db.get_setting('saber_base_url', ''))
        
    @property
    def model_name(self):
        return db.get_setting('saber_model_name', 'Qwen/Qwen2.5-7B-Instruct')

    @property
    def use_lama(self):
        return db.get_setting('saber_use_lama', '1') == '1'

    # Detection Settings
    @property
    def detector_model(self):
        return db.get_setting('saber_detector_model', 'default') or 'default'

    @property
    def detect_size(self):
        return int(db.get_setting('saber_detect_size', '1536'))

    @property
    def detect_expand_global(self):
        return int(db.get_setting('saber_detect_expand_global', '0'))
    
    @property
    def detect_expand_top(self):
        return int(db.get_setting('saber_detect_expand_top', '0'))
        
    @property
    def detect_expand_bottom(self):
        return int(db.get_setting('saber_detect_expand_bottom', '0'))
        
    @property
    def detect_expand_left(self):
        return int(db.get_setting('saber_detect_expand_left', '0'))
        
    @property
    def detect_expand_right(self):
        return int(db.get_setting('saber_detect_expand_right', '0'))
        
    @property
    def mask_dilate_size(self):
        return int(db.get_setting('saber_mask_dilate_size', '10'))
        
    @property
    def mask_box_expand_ratio(self):
        return int(db.get_setting('saber_mask_box_expand_ratio', '20'))
        
    @property
    def rpm_limit(self):
        return int(db.get_setting('saber_rpm_limit', str(DEFAULT_rpm_TRANSLATION)))

    @property
    def low_rpm_mode(self):
        return db.get_setting('saber_low_rpm_mode', '0') == '1'

    @property
    def auto_glossary(self):
        return db.get_setting('saber_auto_glossary', '1') == '1'

    @property
    def glossary_api_enabled(self):
        return db.get_setting('saber_glossary_api_enabled', '0') == '1'

    @property
    def glossary_provider(self):
        return db.get_setting('saber_glossary_provider', 'custom') or 'custom'

    @property
    def glossary_api_key(self):
        return db.get_setting('saber_glossary_api_key', '')

    @property
    def glossary_base_url(self):
        from core.trans import registry as provider_registry
        return provider_registry.base_url_for(
            self.glossary_provider,
            db.get_setting('saber_glossary_base_url', ''),
        )

    @property
    def glossary_model_name(self):
        return db.get_setting('saber_glossary_model_name', '')

    @property
    def glossary_web_search(self):
        return db.get_setting('saber_glossary_web_search', '1') == '1'

    @property
    def glossary_proxy(self):
        return (db.get_setting('saber_glossary_proxy', '') or '').strip()

    @property
    def max_retries(self):
        return int(db.get_setting('saber_max_retries', str(DEFAULT_TRANSLATION_MAX_RETRIES)))
        
    @property
    def translation_mode(self):
        return db.get_setting('saber_translation_mode', 'page')

    # ---- 渲染相关（自动字号从主流程接回来了）----
    @property
    def render_auto_font(self):
        return db.get_setting('saber_render_auto_font', '1') == '1'

    @property
    def render_font_min(self):
        return int(db.get_setting('saber_render_font_min', '14'))

    @property
    def render_font_max(self):
        return int(db.get_setting('saber_render_font_max', '42'))

    # ---- 失败重试 ----
    @property
    def translate_item_retries(self):
        """批量翻译里"某几条失败"时的逐条重试轮数。"""
        return max(0, int(db.get_setting('saber_translate_item_retries', '2')))

    @property
    def translate_page_retries(self):
        """整页翻译失败（或该页有气泡失败）时的整页重试次数。"""
        return max(0, int(db.get_setting('saber_translate_page_retries', '2')))

config = SaberConfig()
