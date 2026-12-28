"""Input limits shared with the restricted decoder, without importing gateway state."""

DOCS = frozenset({".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".csv", ".txt"})
MAX_DOCUMENT_BYTES = 100 << 20
MAX_FILE_BYTES = 10 << 20

# The worker returns only these fixed descriptions for PPTX complexity errors.
# The gateway can log the matching key without recording untrusted diagnostics.
PPTX_MAX_PARTS = 4096
PPTX_ERRORS = {
    "pptx_entries": f"PPTX 结构复杂，内部文件超过 {PPTX_MAX_PARTS} 个。请拆分幻灯片或导出 PDF。",
    "pptx_directory": "PPTX 目录结构复杂，索引过大或使用 ZIP64。请另存为普通 PPTX 或导出 PDF。",
    "pptx_total": "PPTX 结构复杂，解压总量或辅助文件总量超限。请删除多余素材、备注或拆分后重发。",
    "pptx_ratio": "PPTX 结构复杂，内部文件压缩比过高。请另存为 PDF 后重发。",
    "pptx_member": "PPTX 结构复杂，单个非媒体组件超过 10 MiB。请移除大型嵌入对象或导出 PDF。",
    "pptx_xml_bytes": "PPTX 结构复杂，单个页面或索引的 XML 超过 6 MiB。请简化页面或导出 PDF。",
    "pptx_xml_shape": "PPTX 结构复杂，页面或索引的嵌套过深或元素过多。请简化页面或导出 PDF。",
    "pptx_text_budget": "PPTX 结构复杂，预览所需 XML 累计超过 32 MiB。请按页拆分或导出 PDF。",
    "pptx_no_text": "PPTX 结构复杂，前 32 页未提取到可读文字。请导出 PDF 或发送关键页截图。",
}
