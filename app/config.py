from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str
    supabase_jwt_secret: str

    # Frontend origin allowed by CORS. Must be an explicit origin (not "*")
    # because CORS with allow_credentials=True forbids the wildcard.
    frontend_origin: str = "http://localhost:5173"

    # Auth cookie attributes. cookie_secure=True requires HTTPS; keep False in
    # local dev. cookie_samesite is "strict" by default to defend against CSRF.
    cookie_secure: bool = False
    cookie_samesite: str = "strict"

    # Google OAuth Web client ID — set to enable "Sign in with Google".
    # Empty string disables the endpoint (and the button on the frontend).
    google_client_id: str = ""

    # Optional recovery email. No relay configured means no outgoing mail.
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_from: str = ""
    smtp_user: str = ""
    smtp_password: str = ""

    model_config = {"env_file": ".env"}


settings = Settings()
