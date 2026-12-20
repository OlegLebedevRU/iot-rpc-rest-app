import logging

from core.config import settings
from create_api_app import create_app
from fastapi.middleware.cors import CORSMiddleware

logging.basicConfig(
    level=settings.logging.log_level_value,
    format=settings.logging.log_format,
)
main_app = create_app()
origins = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
]
main_app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
