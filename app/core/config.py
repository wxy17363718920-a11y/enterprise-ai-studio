from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    LLM_BASE_URL: str = "https://api.deepseek.com/v1"
    LLM_API_KEY: str = ""
    LLM_MODEL_NAME: str = "deepseek-chat"

    BACKUP_LLM_BASE_URL: str = "https://api.siliconflow.cn/v1"
    BACKUP_LLM_API_KEY: str = ""
    BACKUP_LLM_MODEL_NAME: str = "deepseek-ai/DeepSeek-V3"

    IMAGE_BASE_URL: str = "https://api.siliconflow.cn/v1"
    IMAGE_API_KEY: str = ""
    IMAGE_MODEL_NAME: str = "Kwai-Kolors/Kolors"
    IMAGE_FALLBACK_MODEL: str = "black-forest-labs/FLUX.1-schnell"

    JWT_SECRET_KEY: str = "change-me-in-env"
    JWT_ALGORITHM: str = "HS256"
    STUDIO_USER: str = "admin"
    STUDIO_PASSWORD: str = "studio2026"

    # 爱发电开发者配置
    IFDIAN_USER_ID: str = ""
    IFDIAN_TOKEN: str = ""
    IFDIAN_WEBHOOK_SECRET: str = "change-this-secret"
    IFDIAN_CREATOR_URL: str = "https://ifdian.net"
    IFDIAN_QUERY_ORDER_URL: str = "https://ifdian.net/api/open/query-order"

    # 计费规则
    NEW_USER_FREE_CREDITS: int = 20
    GENERATE_COST_CREDITS: int = 5

    DB_PATH: str = "studio.db"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
