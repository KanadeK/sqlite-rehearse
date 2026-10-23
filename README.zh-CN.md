# sqlite-rehearse 中文说明

为本地 SQLite 数据库制作一致性快照，再在临时副本上执行恢复演练与业务断言。
需要 Python 3.11+，其 sqlite3 对应 SQLite 3.31+；无运行时第三方依赖。

```sh
git clone https://github.com/KanadeK/sqlite-rehearse.git
cd sqlite-rehearse
python -m venv .venv
```

Windows 无需激活即可运行完整演示：

```powershell
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\python.exe examples/demo.py
```

Linux/macOS 改用 `.venv/bin/python`。演示真实生成 WAL 数据库，保持写入连接
打开，制作快照并演练恢复；两份 JSON 报告均应 `ok=true`，每份有两个通过的
业务检查。演示的临时数据会自动清理，不接触用户数据库。

实际使用时，为你的数据库编写 TOML 断言：

```toml
[[checks]]
name = "必须恢复的记录数"
sql = "SELECT count(*) FROM events"
expect = 2
```

```sh
sqlite-rehearse snapshot app.sqlite3 backup-20261023 --checks checks.toml --format json
sqlite-rehearse drill backup-20261023 --checks checks.toml --format json
```

请先把表名和预期值改成应用真实约束。源库只读打开，通过在线备份 API 捕获
已提交 WAL 数据；不替换在线数据库。输出目录必须不存在，已有文件和目录会
被拒绝。快照包包含数据库与 SHA-256 清单；演练先核验实际复制字节，再检查
完整性、外键和只读标量查询。每个查询必须返回一行一列，支持 `expect_null=true`。

报告仅含位置、状态与固定错误码，不回显 SQL、标签或查询值。快照包自身仍
包含完整数据库数据，需妥善保管；本工具不加密、脱敏、调度或上传。
未指定 `--checks` 时，只证明结构检查通过，不能证明业务可用性或数据新鲜度。
建议为最近一次应恢复的数据批次增加断言。

`--timeout 30` 是尽力检查的截止时间，不是操作系统级强制超时；拒绝 SQL 写入、
ATTACH、PRAGMA 和扩展加载，但不把 SQLite 当作不可信输入的完整安全沙箱。
详细资源、文件系统、清单可信度和版本限制见英文 [README](README.md)。

退出码：0 通过，1 校验或数据库失败，2 配置、参数或文件系统故障。
测试：`python -m unittest discover -s tests -v`。卸载：
`python -m pip uninstall sqlite-rehearse`。卸载不会删除你主动创建的备份包。
确认不再需要后，再手动清理相应备份目录。许可证 MIT。
