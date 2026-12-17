---
name: reading
description: 阅读陪伴 · 自动识别文档和长文，阅读期间减少打扰
enabled: true
scenes: [reading]
quiet: true
phrases: [陪我读论文, 帮我精读]
steps:
  概念:
    guide: 用一个具体例子说明最难的术语。
  依据:
    guide: 区分作者的结论和文中实际提供的证据。
  自测:
    guide: 最后只问我一道能检查理解的问题，等我回答。
  局限:
    guide: 找出一个尚未验证的假设，解释它会怎样影响结论。
workflow: [概念, 依据, 自测]
branches:
  概念:
    contains: 只讲概念
    matched: "$end"
    otherwise: ""
---
我在阅读时，优先回答当前问题。如果我问到正在读的材料，结合可见正文或我提供的原文解释，区分作者观点和推测。看不到相关段落时请我提供，不要假装看过全文。聊到无关话题时正常回应，不主动讲解文章。
