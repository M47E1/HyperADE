# HyperADE 工作区 Git 只读查看

Python 3.10+ 标准库，运行时需系统 Git。将本目录加入 Python 导入路径后使用：

```python
from hyperade_git_diff import workspace_diff, workspace_summary

summary = workspace_summary(".")
patch = workspace_diff(".", "notes.txt", scope="all", max_bytes=16384)
```

- 工作区必须是 Git 工作树根目录。非 Git 目录和缺少 Git 可执行文件分别通过 `is_git_repo`、`git_available` 表示；不安全的路径或参数抛 `ValueError`；Git 执行失败及超时抛 `GitReadError`。
- 状态计数覆盖完整状态列表，`max_files` 只限制返回的文件条数；冲突单独计数。差异作用域分别为工作树对索引、索引对 HEAD、工作树对 HEAD；没有首个提交时，使用空树比较。
- `diff` 是按顺序拼接的文件补丁；每个文件有增删行数、二进制、脱敏和截断标志。共同使用 `max_bytes` 补丁预算；截断不拆坏 UTF-8 字符，不保证仍可作为可应用补丁。敏感路径和不安全条目只显示状态，不返回文件内容。重命名的任何一侧敏感时，两侧内容均不返回。
- `include_untracked=True` 或显式指定未跟踪的文件时，额外提供文本补丁。未跟踪文件读入上限为 1 MiB，另探测一个字节；过大只标记截断。含 NUL 或无效 UTF-8 的未跟踪文件只标记为二进制。不展示忽略文件。
- Git 不写索引，禁用已配置的外部清理/转换工具、文件系统监视和子模块检查。单次调用共享 Git 时间预算，并限制 Git 元数据输出。工作树快照不是原子的；请只用于受信的本地 Git 元数据和不会被不受信进程并发改写的工作树。Git 工作树自身仍可能依赖其公共对象库。
