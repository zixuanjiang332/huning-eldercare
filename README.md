# 护宁智伴 · 养老护理 Agent

这是供一位使用者在本机试用的课程版。老人或陪护者可以查询数字生活资料、查看依据、朗读回复、恢复历史对话。适合讨论一般操作方法，不代办、不支付、不提供诊断或处方。

## 在源码根目录启动

Windows、Python 3.12（SQLite 含 FTS5）。保留 app、data、docs 等相对路径。从项目根目录运行以下 PowerShell 命令，无需激活虚拟环境。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --index-url https://pypi.org/simple .
.\.venv\Scripts\python.exe run.py
```

浏览器打开 [本机陪伴页](http://127.0.0.1:8898/companion)。勾选「生活资料问答」，输入「屏幕上的字像蚂蚁一样，能调大些吗？」，点「查本地资料」，展开「看不清页面先找长辈模式」。这一步可离线执行，无需密钥。

如需生成回答，首次将 .env.example 复制到 .env，用本机编辑器只填写 HUNING_LLM_API_KEY，重启服务。也可传入 --env-file 指向本机配置文件。接口限定为 https://api.deepseek.com 和 deepseek-flash。进程中的同名模型配置优先。再勾选「生活资料问答」并点「发送」，可以展开「查看参考资料」。未配置时页面会提示稍后重试，仍可查本地资料。使用 Ctrl+C 停止。端口冲突时加 --port 8899 并调整网址。

- 默认数据库在 .runtime/course.db。可用 --db 指向新的空库。只使用合成问题，演示完毕停止程序后清理专用数据库与同目录的备份。删除对话不会清空长期记忆。
- 仅绑定 127.0.0.1。本机同源页面能访问当前单人数据。请勿映射公网、共用账户或存放真实健康档案。不得将 .env、真实会话、访问令牌和数据库上传。
- run.py 关闭普通对话云生成与自动记忆抽取。只有主动选择资料问答并发送时才使用 DeepSeek。一般对话的本地逻辑、记忆与护理接口保留在源码及单元测试中。课堂入口不执行外部写操作。
- 数字生活资料取自 data/companion_knowledge.json 的四张公开卡片，来源链接及复核日见原文件。查询会排除停用和过期卡片，当前四张卡的复核日均为 2027-02-07，过期后应先核对来源。

## 关键实现

app/companion.py 在输入校验后先脱敏，安全分支直接在本地回复。其余数字问题由 SQLite FTS5 检索最多 3 条资料。app/digital_help.py 只向模型提交问题、卡号、标题、正文和限制，不传会话历史，不提供工具。app/digital_help_config.py 保存别名、系统提示与生成参数。结果必须通过类型、引用集合、状态和内容检查。失败时保存提示，完成的同一轮请求重放可复用结果。

## 复现评测

以下命令假设已在上述虚拟环境中安装项目。第一项与第二项不需要云端。浏览器测试还需要已安装的 Microsoft Edge。云端脚本仅使用预置合成数据，会产生调用费用。每次指定全新的输出目录，避免覆盖历史记录。

```powershell
.\.venv\Scripts\python.exe -m pip install ".[dev]" playwright==1.62.0
.\.venv\Scripts\python.exe -m evaluation.unit
.\.venv\Scripts\python.exe -m security.privacy
.\.venv\Scripts\python.exe -m evaluation.benchmark --out tmp/newrun --stability
.\.venv\Scripts\python.exe -m security.checks --out tmp/checks
.\.venv\Scripts\python.exe -m evaluation.compare
```

- 20 题首测包含 16 次云端调用。--stability 为 D03、D13、D15 各追加两次。安全检查另外使用 5 次云端调用，异常响应和超时使用本地替身。响应时间、缓存与措辞会变化。
- [用例](evaluation/cases.json) 包含前置条件、可执行规则与开放题判据。trace.json 中 review 留给人工复核，空值表示未评分。汇总以首测 20 题为分母，计时包含已执行的失败、拒绝和离线请求，排除未执行与追加测量。中断时未完成项保留 not_run。
- [逐项对照](evidence/comparison.csv) 可用 evaluation.compare 重算。脚本也可依次传入不同结果目录。复现实验应在对应提交运行 benchmark，使用相同 cases.json 与知识库。每次使用临时数据库和新会话，逐版配置、用量和摘要分别见 configuration.json 与 summary.json。
- 费用按实测 Token 和[官方计价页](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)在测量日的价格估算。非高峰每百万缓存命中输入、未命中输入、输出分别为 0.02、1、4 元。按实际运行时段选用，非账单。

|阶段|程序提交|首次通过|平均毫秒|完整记录|
|---|---|---:|---:|---|
|集成基线|ef21f18|17/20|658.97|[基线](evidence/baseline)|
|扩展口语检索|8f5e98d|20/20|505.23|[第一轮](evidence/round1)|
|补充支付条件|adc797a|19/20|496.94|[第二轮](evidence/round2)|
|防护后复测|905c73d|20/20|564.82|[回归](evidence/protected)|

D04 第二轮只说“不建议”，未达到明确禁止的规则。防护版加强提示后通过。D09、D14 即使通过，首句仍可能偏肯定。对条件和事实需要人工核对。

[修复前的本地邮箱检查](evidence/security/before.json) 和 [防护后的 18 项记录](evidence/security/current/cases.json) 保留了风险编号、预期、读回与判定。S03 的[请求样本](evidence/security/current/prompt.json)只含公开资料与合成问题。S16 模拟前端经过 31 秒，S17 真的在临时库删除并读回。页面确认不代替接口鉴权。模拟用例中的号码和示例凭证只作格式测试。
