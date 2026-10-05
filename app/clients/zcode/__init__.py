"""ZCode（zcode.z.ai / Z.AI / BigModel）协议实现。

按职责拆分，与 ``app/clients/qoder/`` 同构：

- ``constants``   —— 上游 URL / 头 / 判定关键字的唯一收口
- ``fingerprint`` —— 每账号成套桌面设备档案（一号一台，billing 与 chat 同源）
- ``device``      —— 平台探测与持久化 device_mid（无账号路径用）
- ``identity``    —— 身份头与追踪头构造
- ``oauth``       —— CLI server-mediated 登录 + access_token → JWT 业务交换
- ``billing``     —— 额度查询（billing/balance）+ 活动套餐领取（preview/claim）
- ``claim``       —— 领取语义与业务码翻译
"""
