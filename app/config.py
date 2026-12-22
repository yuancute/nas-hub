from __future__ import annotations

from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 基础运行配置
    tz: str = "Asia/Shanghai"
    log_level: str = "INFO"
    port: int = 8000
    data_dir: str = "./data"

    # 飞书应用配置
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_allowed_open_ids: str = ""
    feishu_default_media_chat_id: str = ""

    # 影视底盘服务配置
    qas_base_url: str = "http://quark-auto-save:5005"
    qas_username: str = "admin"
    qas_password: str = "admin123"
    qas_api_token: str = ""
    qas_quark_root_prefix: str = "/NAS"
    pansou_base_url: str = "http://pansou:8888"
    qbittorrent_url: str = "http://qbittorrent:8080"
    qbittorrent_username: str = ""
    qbittorrent_password: str = ""
    qbittorrent_save_root: str = "/video"
    xunlei_url: str = "http://xunlei:2345"
    xunlei_webui_hint: str = "http://192.168.31.24:2345"
    media_categories: str = "电视剧,动漫,电影,综艺,儿童"

    # 影视上新推荐配置（默认总览只展示重点关注的 3 类，每类 8 条；其余 5 类通过底部 Tab 切换）
    media_trending_enabled: bool = True
    media_trending_cron: str = "30 19 * * *"
    media_trending_categories: str = "cn_tv,cn_anime,jp_anime"
    media_trending_limit_per_category: int = 8
    media_trending_digest_per_category: int = 8
    media_trending_recent_days: int = 30
    media_trending_min_rating: float = 6.0
    media_trending_dedup_days: int = 7

    # 可选轻量 AI 兜底配置（A 路线）
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_use_proxy: bool = False
    http_proxy: str = ""

    @property
    def data_path(self) -> Path:
        path = Path(self.data_dir)
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def db_path(self) -> Path:
        return self.data_path / "nas_hub.db"

    @property
    def allowed_open_id_set(self) -> set[str]:
        return {
            item.strip()
            for item in self.feishu_allowed_open_ids.split(",")
            if item.strip()
        }

    @property
    def category_list(self) -> list[str]:
        items = [c.strip() for c in self.media_categories.split(",") if c.strip()]
        return items or ["电视剧", "动漫", "电影", "综艺", "儿童"]

    @property
    def trending_category_list(self) -> list[str]:
        items = [
            c.strip().lower()
            for c in self.media_trending_categories.split(",")
            if c.strip()
        ]
        return items or [
            "cn_tv",
            "cn_anime",
            "jp_anime",
        ]

    @property
    def feishu_configured(self) -> bool:
        return bool(self.feishu_app_id.strip() and self.feishu_app_secret.strip())

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_base_url.strip() and self.llm_api_key.strip())
