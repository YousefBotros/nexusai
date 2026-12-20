from fastapi import APIRouter

from nexusai.api.v1 import auth, documents, users

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(documents.router)
