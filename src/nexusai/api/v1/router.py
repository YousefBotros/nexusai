from fastapi import APIRouter

from nexusai.api.v1 import agent, answers, auth, conversations, documents, users

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(documents.router)
api_router.include_router(answers.router)
api_router.include_router(conversations.router)
api_router.include_router(agent.runs_router)
api_router.include_router(agent.approvals_router)
