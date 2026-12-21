from fastapi import APIRouter, Depends

from nexusai.api.rate_limit import enforce_rate_limit
from nexusai.api.v1 import (
    agent,
    answers,
    audit,
    auth,
    conversations,
    departments,
    documents,
    failed_tasks,
    reimbursements,
    security_events,
    usage,
    users,
)

api_router = APIRouter(dependencies=[Depends(enforce_rate_limit)])
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(departments.router)
api_router.include_router(documents.router)
api_router.include_router(answers.router)
api_router.include_router(conversations.router)
api_router.include_router(agent.runs_router)
api_router.include_router(agent.approvals_router)
api_router.include_router(reimbursements.router)
api_router.include_router(audit.router)
api_router.include_router(security_events.router)
api_router.include_router(usage.router)
api_router.include_router(failed_tasks.router)
