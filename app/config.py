import os
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    SUPABASE_URL: str = os.getenv("SUPABASE_URL") or os.getenv("NEXT_PUBLIC_SUPABASE_URL", "")
    SUPABASE_ANON_KEY: str = os.getenv("SUPABASE_ANON_KEY") or os.getenv("NEXT_PUBLIC_SUPABASE_ANON_KEY", "")
    SUPABASE_SERVICE_ROLE_KEY: str = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
    SESSION_SECRET: str = os.getenv("SESSION_SECRET", "openproof-super-secret-key")
    ADMIN_EMAIL: str = os.getenv("ADMIN_EMAIL", "admin@gmail.com")

    SITE_URL: str = os.getenv("SITE_URL", "https://openproof.site")
    EMAIL_SIGNUP_ENABLED: bool = os.getenv("EMAIL_SIGNUP_ENABLED", "false").lower() == "true"

    BREVO_API_KEY: str = os.getenv("BREVO_API_KEY", "")
    BREVO_SENDER_EMAIL: str = os.getenv("BREVO_SENDER_EMAIL", "noreply@openproof.site")
    BREVO_SENDER_NAME: str = os.getenv("BREVO_SENDER_NAME", "OpenProof")
    BREVO_DAILY_LIMIT: int = 290

    GOOGLE_CLIENT_ID: str = os.getenv("GOOGLE_CLIENT_ID", "")
    GOOGLE_CLIENT_SECRET: str = os.getenv("GOOGLE_CLIENT_SECRET", "")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
