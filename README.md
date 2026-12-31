# 创量快手批量建计划 - 极速模块化通用版 (`auto_cl_pro`)

全新重构的极速、高可维护通用版本，完整保留 `auto_cl` 与 `auto_cl2` 的全部防串剧硬校验与事务安全机制，并引入：

- **全链路性能提速**：单次主页面状态快照、零全树重排顶层定位、账户批量粘贴注入、弹窗并发竞争等待（`策略组确认框` / `复用配置` 秒点）、页面级筛选缓存（素材目录/上传时间/使用情况仅首次或刷新网页时设置一次）、预览区自适应等待（90s 超长上限兜底 + 就绪秒过）。
- **模块化工程架构**：彻底告别 `selectors.py` 标准库同名冲突，将状态机按步骤清晰拆分为 `dom_engine.py`、`reporters.py`、`steps/`。
- **实时进度与 ETA**：终端实时显示 `[进度 X/N | 成功 | 跳过 | 均耗时 | 预计剩余时间]`。
- **完整报表中心**：实时落盘 CSV 流水/失败名单 + TXT 可复用账户/多素材(>3)剧名清单 + 3 份美化 Excel 报表（`success_report_*.xlsx`、`failed_report_*.xlsx`、`extra_material_report_*.xlsx`）。

---

## 快速上手（Windows 双击一键运行）

1. 确保电脑已安装 Python 3.10~3.12（安装时勾选 `Add python.exe to PATH`）和 Google Chrome。
2. 双击 **`1_安装依赖.bat`**（自动探测本机 Python 并安装 `playwright`、`colorama`、`openpyxl`）。
3. 双击 **`2_启动调试Chrome.bat`**，在弹出的独立 Chrome 窗口中登录创量并停留在快手批量创建页 `https://cl.mobgi.com/promotion/ad/kuaishou/batch/`。
4. 编辑 **[settings.ini](file:///D:/auto_cl_pro/settings.ini)**（策略组、素材目录、上传时间、文案分类、短剧同步配置），并填入 **`accounts.txt`** 与 **`dramas.txt`**。
5. 双击 **`3_演练模式(不提交).bat`** 或 **`4_正式开跑(提交审核).bat`**。

---

## 常用 CLI 命令

```powershell
cd D:\auto_cl_pro

# 只读自检
python probe_dom.py

# 仅配对分组
python main.py --pair-only

# 指定自定义模板演练 / 正式开跑
python main.py --dry-run --settings .\settings.ini
python main.py --live --yes

# 断点续跑
python main.py --live --paired .\logs\paired_plan_20261231_173000.csv --start-group 6
```
