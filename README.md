# ToxManuscript · 未毒先知

面向实验室微信公众号编辑团队的投稿管理系统。采用 Django 5.2，支持本机 SQLite 预览和 PostgreSQL 多人协作。

## 主要功能

- **收件与分拣**　通过 IMAP 增量收件，按 Word 附件逐篇登记，支持多邮箱作者、栏目识别和人工分拣。
- **稿件与发表**　预览正文、管理返修版本、认领下载和登记发表。系统内的发表标记只用于编务记录，公众号推送由编辑在微信平台完成。
- **发布日历**　跨周移动、替换、人工排期保护、临时栏目、停发、影响预览和撤销。
- **撤稿管理**　临时撤稿默认冷却 24 小时。独立后台进程检查到期稿件，正式撤稿可手动恢复。
- **供稿协作**　征稿周期、交稿矩阵、库存预警、催稿、公告、操作审计与四级角色权限。

## 本机预览

在 Python 3.12 环境中使用 PowerShell 7。将第一行改为本机项目环境的解释器完整路径。

```powershell
$PythonPath = 'C:\path\to\env\python.exe'
& $PythonPath -m pip install -r requirements.txt
& $PythonPath manage.py migrate
& $PythonPath manage.py seed_preview
& $PythonPath manage.py runserver 127.0.0.1:8000
```

打开 [本机工作台](http://127.0.0.1:8000/)。演示账号为 `preview-editor`、`preview-chief`、`preview-operator` 和 `preview-admin`，依次对应编辑、主编、普通管理员和最高管理员。演示密码见 [样例数据初始化命令](editorial/management/commands/seed_preview.py)。演示模式仅供本机使用，使用虚构数据，发件保存在本地。

需要自动维护排期和冷却恢复时，另开两个终端，分别使用相同解释器运行 `manage.py desk_worker` 和 `manage.py recover_withdrawals`。使用 `manage.py test` 运行回归测试，独立事务并发测试需要 PostgreSQL。

## 生产部署注意事项

[Compose 配置](deploy/compose.yaml) 包含 Web、PostgreSQL、收件任务、撤稿恢复任务和 Caddy。部署前单独准备根目录的 .env，设置 WEIDU_BIND_IP、WEIDU_HOSTS、WEIDU_CSRF_ORIGINS、WEIDU_SECRET 和 WEIDU_DB_PASSWORD。使用随机生成的独立密钥和数据库密码。请勿在生产环境启用演示模式或导入演示账号。

部署时先创建持久化目录并配置写入权限，执行数据库迁移和 `manage.py bootstrap_production --username <管理员名称>`。Caddy 默认使用内部 CA，访问设备需要信任对应根证书。部署脚本中的 /srv 和 /mnt/backup 是示例挂载路径，启用备份和磁盘统计前须按实际环境修改。

## 数据保护

仓库只包含程序、模板、静态资源、数据库迁移、测试和通用部署配置。环境文件、真实投稿、数据库、证书、备份、作者档案和邮件授权码应独立保管。
