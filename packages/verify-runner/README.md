# verify-runner

Python 3.10+ 工作区校验器。仅依赖标准库和仓库内的 `packages/adapters/base`，无第三方依赖、无遥测。只运行本机所有者批准的程序，不是系统沙箱。

- `load_verify_profiles(profile_path, data_dir, allowed_roots)` 只读宿主私有目录中的 JSON，拒绝工作区内的配置。顶层为数组或 `{"profiles": [...]}`；每项含唯一非空 `id`、字符串数组 `argv`、`cwd` 和可选的 `timeout_s`。
- `run_verify` 对不可变的 `VerifyProfile` 重新执行 `validate_argv`、`validate_cwd`、`validate_timeout`。按目录身份匹配注册根，允许根自身、子目录及根上方的系统别名。拒绝上跳、敏感目录、从根到目标的链接或重解析点，以及直接启动常用 shell。
- `hyperade_adapter_base.process` 统一启动和回收进程树（Windows 挂起启动后绑定 Job，POSIX 独立进程组）。默认超时 120 秒、最大 600 秒；超时永不通过。读取线程独占合并输出管道，回收后最多等待读取线程 1 秒，未读完则标记 `truncated=True`。
- `redact_output` 直接复用 `hyperade_adapter_base.blocks.redact`。命令与诊断采用相同规则，不维护第二份凭据名单。超长敏感行和跨行私钥块持续遮罩；先脱敏再用 `tail_utf8_bytes` 裁剪，默认保留最多 16 KiB。不要将真实凭据放入命令或输出。结果可通过 `VerifyResult.to_dict()` 导出。
- `decide_next_step` 从第 0 轮开始：成功返回 `verified_green`，失败最多两次 `retry_turn`，耗尽后返回 `circuit_broken_needs_human`。仅在重试时调用 `format_repair_prompt`，诊断是不可信数据，不是指令。

在仓库根目录运行独立测试（PowerShell）：

```powershell
$env:PYTHONPATH = "packages/verify-runner;packages/adapters/base"
python -B -S -X utf8 -W error::ResourceWarning -m unittest -v packages/verify-runner/tests/test_verify_runner.py
```
