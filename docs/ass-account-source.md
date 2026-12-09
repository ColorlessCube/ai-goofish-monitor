# ASS Cookie 来源

任务选择 **ASS Cookie**（`account_strategy: "ass"`）时，只从 ASS 读取一个显式绑定的闲鱼账号的 Cookie。不读取页面、浏览器环境、存储或请求头，不轮换账号，不回退本地登录态。原本地账号策略不变；升级不会自动改写任务、策略或结果。

## 部署设置

参见 `.env.example`。生产配置应放在持久文件 `.env.ass`，不要依靠镜像覆盖文件临时指定来源。

```dotenv
ASS_ORIGIN=https://ass.example.com:18443
ASS_READ_KEY_FILE=/run/secrets/ass-read-key
ASS_TENANT_ID=11111111-1111-4111-8111-111111111111
ASS_SECRET_ID=22222222-2222-4222-8222-222222222222
ASS_SECRET_NAME=cookie.goofish.new
ASS_SITE_ID=goofish
ASS_ACCOUNT_ID=new
ASS_SESSION_PROFILE=cookie
ASS_UNSPECIFIED_SAMESITE=reject
```

- 使用专用只读 Key，只授权这一条 Cookie 记录，保留 metadata/value 的读取权限。不要把 Key 放入环境变量、URL、前端、任务参数或日志；使用受保护的只读单文件挂载，权限 0400 或 0600。
- 绑定名称、记录 UUID、租户、账号和闲鱼来源。授权范围变化、条目被删除重建、读取版本不一致均应停止；不自动扩大权限。
- 生产只接受 Cookie 格式。升级时先部署支持新配置值的镜像，再持久化新的配置值；旧拼写只作为升级期的配置别名，不会开启另一种来源。回滚到更早的镜像时应同时还原对应配置。
- 默认不改变 SameSite 语义。只有在明确同意时才将未指定的 SameSite 归一为 Lax。

## 使用和验收

每次浏览器尝试前按固定顺序核对授权、读取记录版本并验证 Cookie。过期项不会复活；不接受未来时间或失效记录。快照观察时间用于诊断，能否登录仍由闲鱼判定。网络、授权、配置和网站登录失败应分开处理，不自动反复重试或解除网站保护暂停。

发布后先核对健康与固定 Cookie 来源，再等常规任务验证搜索；能读取 Cookie 不代表网站操作已成功。既往全浏览器会话的实施与交付备查见 [历史记录](records/ass-account-source-20261019.md)，不作为当前部署指导。
