# 使用 ChatGPT 套餐分析商品

这项功能适用于个人自托管部署。默认沿用已有的 OpenAI 兼容 API。切到 ChatGPT 后，仅商品判断和明确批准的补分析使用套餐。任务生成、提示词生成和原 API 测试仍使用原 API 配置。套餐不可用时，不切到其他模型。关键词任务不受影响。

## 授权与启用

1. 后端和前端需要一起更新。容器需包含两条 CLI 和 requirements-runtime.txt 中的依赖。保持数据卷持久化。请先关闭「跳过 AI 分析」。不要把令牌填在 API Key 栏。
2. 在有浏览器的设备进入相同版本的仓库根目录。若分析服务也运行在该设备，请使用服务对应的系统用户和 Python 环境执行 `python3 -m scripts.chatgpt_login`。若服务在 NAS，执行 `python3 -m scripts.chatgpt_login --nas`。后者使用本机已验证的 SSH 别名 `nas` 和容器 `ai-goofish-monitor-app`，本机仅需 Python 标准库。授权在本机浏览器内完成。不要分享回调地址、授权码或令牌。
3. 在授权页检查 AI Goofish Monitor、账号和工作区，确认允许使用套餐。只完成身份登录无法进行分析。NAS 模式经 SSH 调用同一版本容器内的授权程序。本机仅临时接收回调，NAS 完成 PKCE 换码、签名校验、凭据保存和后续续期。未授权、取消或超时均不能启用。
4. 在管理页的设置中刷新授权状态，加载账号可用模型，选择支持图片的模型并运行测试。测试发送合成单色图片并校验 JSON，计一次请求。测试通过后保存。更换模型和重新登录都需要重新测试并保存，自动续期无需重测。保存后从下一轮新任务生效。建议等正在运行的任务结束再切换。
5. 先试跑一个任务，检查商品详情、模型结构化判断、结果记录和去重。新商品满足条件会触发正常通知。授权及模型连通测试不发送真实商品。管理套餐限额可访问 [ChatGPT 用量设置](https://chatgpt.com/settings/usage)。

## 数据与用量

- 输入包括任务筛选要求、商品资料、价格参考和卖家资料。启用图片分析时，最多附加前三张图片，单图长边不超过 1024 像素。请确认允许向 OpenAI 提供这些资料。响应必须收到成功完成事件，随后按商品判断字段做本地校验。
- 令牌默认在服务工作目录下的 `data/chatgpt-auth/`，目录权限 0700、文件权限 0600。可通过进程环境 `CHATGPT_AUTH_DIR` 指向同一用户独占的持久目录，启动应用与 CLI 时应一致。保护宿主机卷和备份，不要上传凭据。页面不会展示凭据。
- 配置和请求计数保存在应用数据库同目录的 `chatgpt-plan.json`。不修改原有 .env 或表结构。默认上限每天 50 次，可设 1 到 1000 次，按北京时间零点重置。每个测试、分析或重做在发起前预扣一次本地次数，失败也计入。拒绝后刷新凭据的单次重试共用原预扣。此计数不等同于 OpenAI 计费或套餐余额。
- 进程共用单个请求锁。套餐额度受限后暂停一小时再检查，暂时性服务故障或网络错误分别暂停五分钟、两分钟。授权缺失、绑定变化、保护期内或达到日上限时，新一轮任务会在打开网站前停止，不累计网站失败。AI 故障告警全局最多每六小时一次。
- 切回 API 后可断开 ChatGPT。撤销未获确认时，即使本地已清除仍须在 ChatGPT 设置中检查连接状态。切回前请确认 API 服务可用。切换不会重置用量计数。

## 失败补偿

分析失败的已保存商品标为待分析，继续按链接去重。成功与失败都不会因数据库重复插入而重复通知。新任务在网站访问成功且本轮没有新增分析故障时，最多补两条符合当前任务、提示词、模型和授权的待分析商品。自动补偿只适用于 ChatGPT 模式，每条自动失败三次后需要人工处理。任务配置、提示词或授权变化会阻止自动处理旧记录。

在容器的 /app 或使用相同数据的服务根目录中运行以下命令。数字仅为示例。

```sh
python -m scripts.retry_pending_analysis --task-id 12 --limit 2
python -m scripts.retry_pending_analysis --task-id 12 --ids 100-110 --legacy
```

两条命令默认只预览。老版本的 AI 错误没有保存当时任务版本，必须逐次指定 ID 范围并核对当前任务条件。仅当输出中 ready 为 true 且确认要发送选中的商品时，原命令追加 `--apply <本次输出的revision>`。每次最多 50 条。选择变化或模型不可用会停止。手动补分析不发送通知，保留原 AI 判断。重新预览确认剩余数量。

## 实现参考

- [注册与授权](https://developers.openai.com/siwc/token-sharing-open-source/sign-in)
- [账号和续期](https://developers.openai.com/siwc/token-sharing-open-source/profiles-and-sessions)
- [模型和流式推理](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference)
- [错误与恢复](https://developers.openai.com/siwc/token-sharing-open-source/errors-and-recovery)
