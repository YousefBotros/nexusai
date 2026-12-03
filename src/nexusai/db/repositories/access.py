from nexusai.db.models.access import DocumentAcl
from nexusai.db.repositories.base import TenantRepository


class DocumentAclRepository(TenantRepository[DocumentAcl]):
    model = DocumentAcl
