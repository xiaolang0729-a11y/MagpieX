"""Input limits shared with the restricted decoder, without importing gateway state."""

DOCS = frozenset({".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".csv", ".txt"})
MAX_DOCUMENT_BYTES = 30 << 20
MAX_FILE_BYTES = 10 << 20
