from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    SUPABASE_URL: str
    SUPABASE_ANON_KEY: str
    SUPABASE_SERVICE_ROLE_KEY: str
    SESSION_SECRET: str = "trustverify-super-secret-key"
    ADMIN_EMAIL: str = "admin@gmail.com"

    class Config:
        env_file = ".env"

settings = Settings()
