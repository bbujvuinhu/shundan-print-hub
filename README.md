<div align="center">

# 顺单聚合打印台（ShunDan Print Hub）

**本地静默接单 · 同款聚合排序 · 核验防重出纸 · 零隐私泄露的 Windows 电商打单聚合工作台**

[![Version](https://img.shields.io/badge/Version-v0.1-2563EB.svg)](https://github.com/bbujvuinhu/shundan-print-hub/releases/tag/v0.1)
[![License: MIT](https://img.shields.io/badge/License-MIT-10B981.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011%20(x64)-0EA5E9.svg)](#下载路径与源码获取v01)
[![PRs Welcome](https://img.shields.io/badge/PRs-Welcome-F59E0B.svg)](CONTRIBUTING.md)

<br/>

<img src="docs/illustrations/hero_banner.jpg" alt="顺单聚合打印台主视觉图" width="880" />

</div>

---

## 项目用途

**顺单聚合打印台** 面向电商打单与仓库打包人员，定位为一台运行在本机的「面单中转与聚合排序工作台」：

- 在**不改动系统默认打印机**的前提下，将各平台打单软件发出的面单先集中拦截到本地队列；
- 自动识别快递、运单号、三段码与一单多款商品明细，按**同款商品邻近聚合**排好序，并拦截重复单、缺单号等异常单；
- 核对无误后再统一发给实体热敏打印机按屏序出纸，同时生成与出纸顺序完全对齐的配货/发货 Excel。

彻底解决电商原生打单**出纸顺序混乱、一单多款易漏拣、重复打单浪费热敏纸**的日常痛点。

---

## 重要功能

<div align="center">
  <img src="docs/illustrations/workflow.jpg" alt="静默接单、聚合排序、防重核验与有序出纸流程" width="820" />
</div>

### 1. 静默本地接单与离线保单
- 在任意打单软件中选择虚拟打印机 **「聚合单打印助手」** 即可无感落单，全程仅监听本机回环通道，不上传云端。
- 支持**系统托盘常驻与离线保单**：即使主窗口未打开，系统打印队列也会安全留存任务，下次启动主程序后自动补收，不丢单、不直通误出纸。

### 2. 多平台面单识别与零减速离线 OCR 增强
- 自动提取主流快递公司、运单号、三段码、安全省/市以及「一单多款」结构化商品明细与订单备注，同时支持手动拖入 `.xps / .oxps / .raw / .prn / .tspl / .zpl` 文件或导入 ERP 表格补齐 SKU。
- **可选独立 OCR 增强包即插即用**：遇到纯图片/混合排版面单时，自动按需触发本地离线快识别；常规矢量面单继续走毫秒级直读快通道，**零减速、零额外开销**。
- **内置隐私脱敏保护**：界面展示、台账记录、Excel 导出与 OCR 识别均遵循最小必要原则，默认屏蔽收件人明文姓名、手机号与详细门牌，仅保留用于分拣的省/市信息。

<div align="center">
  <img src="docs/illustrations/ocr_privacy.jpg" alt="离线局部识别与隐私屏蔽示意图" width="760" />
</div>

### 3. 同款 SKU 邻近聚合排序与灵活编排
- 内置 **「同款 SKU 邻近优先」** 默认规则：自动将同款商品排在一起，按先短后长、自然数字与件数递增有序排列，大幅降低仓库往返找货成本。
- 支持一键开关 **按快递分组**、鼠标直接 **拖拽调整行序**、表头三态全选与 **Shift 两点区间快选**、表头右键快速隐藏列与自由拖列（实时记忆列宽与顺序），并支持 `rules/` 自定义排序规则。

<div align="center">
  <img src="docs/illustrations/ui_workbench.png" alt="面单工作台实拍（匿名演示数据）" width="860" />
</div>

### 4. 核验防重与错打恢复
- 打印前自动执行**实体打印机状态预检**（脱机/缺纸/卡纸/错误状态提前拦截），并对重复运单号、缺单号、未确认快递默认取消勾选与高亮提醒。
- 支持 XPS 原生与 GDI 兼容热敏出纸通道，以及打印完成后的核验归档闭环。
- 遇到卡纸、断纸或选错打印机时，内置 **「错打处理」** 双方案：可一键选择 **「这次打印不算」** 无损回退到待打印状态，或在选定打印机后输入 **「确认」** 安全重新打印。

### 5. 发货簿台账、自定义导出与操作日志
- 每次打印归档自动按打印时间生成独立 **「发货簿」** 节点，支持跨全部发货簿全局查单，以及勾选多个时间节点一键合并导出为同一张 Excel。
- 支持在设置页自定义最多 **2 套快捷导出规则**（每套名称不超过 5 个字，如「揽收信息」「发货信息」），自由勾选导出字段，所有运单号强制文本格式保存不丢前导零、不转科学计数法。
- 完整记录关键操作日志与批次对账流水，支持按天清理历史数据；**数据保存目录支持自由切换**，可将运行队列、数据库与导出文件整体迁离 C 盘。

<div align="center">
  <img src="docs/illustrations/ui_ledger.png" alt="发货簿与多批次合并导出实拍（匿名演示数据）" width="860" />
</div>

---

## 下载路径与源码获取（v0.1）

所有官方 `v0.1` 发行资产均发布在 GitHub Releases 页面：

- **Release 发布页**：[`https://github.com/bbujvuinhu/shundan-print-hub/releases/tag/v0.1`](https://github.com/bbujvuinhu/shundan-print-hub/releases/tag/v0.1)

| 资产名称 | 说明 | 适用人群 |
|---|---|---|
| [`ShunDan-Print-Hub-v0.1-Windows-x64.zip`](https://github.com/bbujvuinhu/shundan-print-hub/releases/download/v0.1/ShunDan-Print-Hub-v0.1-Windows-x64.zip) | Windows 64 位绿色主程序包（解压即用，内置默认规则模板） | 日常打单 / 仓库打包用户（推荐） |
| [`ShunDan-Print-Hub-OCR-Pack-v0.1-Windows-x64.zip`](https://github.com/bbujvuinhu/shundan-print-hub/releases/download/v0.1/ShunDan-Print-Hub-OCR-Pack-v0.1-Windows-x64.zip) | 可选独立离线 OCR 高速增强包（解压 `ocr_pack` 放在主程序同目录即插即用） | 需要识别图片型/混合型面单的用户 |
| [`ShunDan-Print-Hub-v0.1-Source.zip`](https://github.com/bbujvuinhu/shundan-print-hub/releases/download/v0.1/ShunDan-Print-Hub-v0.1-Source.zip) | 完整开源代码包（也可直接通过 GitHub Clone 或自动源码归档获取） | 开发者 / 二次定制与贡献者 |
| [`SHA256SUMS-v0.1.txt`](https://github.com/bbujvuinhu/shundan-print-hub/releases/download/v0.1/SHA256SUMS-v0.1.txt) | 以上发行包的 SHA-256 完整性校验清单 | 全部用户 |

### 3 步快速开始

#### 方式 A：直接下载 Windows 绿色包运行（推荐）
1. 前往 [v0.1 Release 页面](https://github.com/bbujvuinhu/shundan-print-hub/releases/tag/v0.1) 下载 [`ShunDan-Print-Hub-v0.1-Windows-x64.zip`](https://github.com/bbujvuinhu/shundan-print-hub/releases/download/v0.1/ShunDan-Print-Hub-v0.1-Windows-x64.zip) 并解压到数据盘任意目录（例如 `D:\ShunDan\`）。
2. 如需强化纯图片面单识别，另行下载 [`ShunDan-Print-Hub-OCR-Pack-v0.1-Windows-x64.zip`](https://github.com/bbujvuinhu/shundan-print-hub/releases/download/v0.1/ShunDan-Print-Hub-OCR-Pack-v0.1-Windows-x64.zip)，将其中的 `ocr_pack` 文件夹解压至 `顺单聚合打印台.exe` 同级目录即可自动生效。
3. 双击运行 `顺单聚合打印台.exe`，在「设备与设置」中完成一次虚拟打印机部署，之后在打单软件中选择 **「聚合单打印助手」** 即可开始聚合排单与出纸。

#### 方式 B：从源码运行（开发者）
```powershell
# 1. 克隆仓库并创建 Python 3.11+ 虚拟环境
git clone https://github.com/bbujvuinhu/shundan-print-hub.git
cd shundan-print-hub
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt

# 2. 启动桌面主程序
.\.venv\Scripts\python.exe main.py

# 3. 运行自动化测试套件
.\.venv\Scripts\python.exe -m pytest tests/ -v
```

---

## 简明技术说明

| 层面 | 采用技术 |
|---|---|
| 桌面界面 | Python 3 + PySide6（Qt6 Model/View 高性能表格架构） |
| 接单通道 | Windows 本地虚拟打印队列 + 本机 RAW TCP 字节流接收 |
| 解析与条码 | XPS 矢量文本直读 + `zxing-cpp` 条码解码 |
| 可选 OCR 增强 | 独立常驻 RapidOCR 离线子进程 + Windows 原生 OCR 兜底 |
| 数据与打印 | SQLite 本地台账 + Win32 Spooler / GDI 热敏打印适配 |

---

## 参与贡献（欢迎 Pull Request）

非常欢迎大家提交 Issue 反馈问题、提出功能建议，或直接发起 Pull Request 共同完善本项目！

1. **Fork** 本仓库到个人账号下；
2. 从主分支创建特性或修复分支（如 `git checkout -b feat/your-feature`）；
3. 完成修改并在本地运行测试确认全部通过（`.\.venv\Scripts\python.exe -m pytest tests/ -v`）；
4. 提交清晰的 Commit 信息并向本仓库发起 **Pull Request**。

提交前请务必阅读完整的贡献与隐私脱敏规范：[CONTRIBUTING.md](CONTRIBUTING.md)。

---

## 开源与合规使用声明

> **【重要声明 · 请务必阅读】**
>
> 1. 本项目采用 **[MIT 开源协议](LICENSE)** 免费开源，仅供技术学习，以及个人或企业**合法合规**的电商打单、仓储拣货与物流提效使用。
> 2. **严禁将本项目用于任何违法违规用途**，包括但不限于：
>    - 非法采集、窃取、存储、买卖、传播或泄露快递面单中的收件人姓名、联系电话、家庭住址等个人隐私信息；
>    - 伪造、变造或恶意篡改快递运单信息；
>    - 虚假发货、刷单炒信、物流欺诈等扰乱市场秩序的行为；
>    - 恶意干扰、破坏第三方平台或计算机信息系统，或其他违反国家法律法规的行为。
> 3. 本项目内置隐私脱敏与本地隔离机制，使用者须严格遵守所在国家/地区的法律法规、个人信息保护规范及各电商/物流平台规则；**因违规或非法使用本项目所产生的一切法律责任与后果，均由使用者自行承担**，项目作者及贡献者不承担任何连带责任。
