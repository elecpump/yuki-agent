---
name: glossary
description: 查询离线术语表，或运行两步示例比较 VAD 与 OCR
phrases: [查离线术语]
tools: [mcp.glossary.lookup]
steps:
  语音:
    tool: mcp.glossary.lookup
    args: {term: VAD}
  视觉:
    tool: mcp.glossary.lookup
    args: {term: OCR}
  缺少资料:
    guide: 说明本地术语表暂不可用，询问是否需要按一般知识解释。
workflow: [语音, 视觉, 缺少资料]
branches:
  语音: {matched: 视觉, otherwise: 缺少资料}
  视觉: {matched: "$end", otherwise: 缺少资料}
---
使用离线术语表核对缩写。若用户使用 /glossary，比较工作流实际返回的术语。若没有查到，说明缺失信息。不要假称查过资料。
