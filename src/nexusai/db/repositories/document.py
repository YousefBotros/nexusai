from nexusai.db.models.document import Document, DocumentSupersession, DocumentVersion
from nexusai.db.repositories.base import TenantRepository


class DocumentRepository(TenantRepository[Document]):
    model = Document


class DocumentVersionRepository(TenantRepository[DocumentVersion]):
    model = DocumentVersion


class DocumentSupersessionRepository(TenantRepository[DocumentSupersession]):
    model = DocumentSupersession
