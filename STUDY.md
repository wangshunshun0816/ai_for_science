# 运行锁定说明文件
以 dba99d8 为基线，先应用证据关口补丁，再应用通用执行补丁。CLI 只使用本地录制回复，不读 API 密钥。仅在 Ubuntu WSL、UID/GID 1000、本地 ext4、bubblewrap、系统 Python 3、libseccomp.so.2 环境实测。项目使用 Python 3.12。

```bash
umask 077
uv sync --locked --no-build-isolation --no-editable
for topic in checklist wording; do
  dir=examples/$topic
  .venv/bin/python -I -m danus_ai.bootstrap "$dir/study.json" "$(cat "$dir/lock.sha256")"
done
```

实际研究必须使用独立可信渠道批准的摘要。示例摘要与示例同目录只作演示，不能证明外部授权。说明结构见 EXECUTION.md。首次运行在 ~/.danus-locked 按 id 固定原始说明摘要。原文和两份侧文件不变时重复调用可恢复；未知发送保持预扣并停止。同一 id 换模式或其他字节变更一律拒绝。单纯更换 id 是新任务。

scoring 可选 exact-json-first-failure（任一用例失败即整题计 1）和 exact-json-failure-share（失败用例比例，仍按题等权）。前者示例两臂均正确，后者使用故意错误的基线验证正例。预指定协议把 candidate_id 固定为 candidate，该名称指向随说明一起锁定的候选模板。两组提示仅用模板和公开题面。请勿在公开文本自行嵌入答案或私有测试。示例不用于正式任务、校准或推断效果。

宿主读取 private.json 和 replies.json，两者必须与锁定摘要对应，均不挂入沙箱。每个新进程只见解答和当前入参。默认无网络，最小只读运行环境，执行阶段系统调用白名单，CPU 1 秒、地址空间 96 MiB、墙钟 4 秒。支持单个 solve 函数的受限 Python 子集，禁止导入、文件、动态执行、任意属性和系统访问。判分仅比较 JSON，数字类型须一致。发生基础设施故障则中断。该隔离属于本地防御措施，未经敌对多租户审计。运行结果和报告仅供审阅。
