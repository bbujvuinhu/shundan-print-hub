# 贡献指南

## 1. 准备开发环境

使用 Windows x64、Python 3.11 x64 和 PowerShell。在独立副本的仓库根目录运行下面的命令。本地测试不需要云端密钥。不要在正式收单库中做开发测试。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\build_ocr_pack.ps1 -Python .\.venv\Scripts\python.exe
```

准备脚本从本仓库 v0.1 Release 读取指定的 OCR 组件，核对大小和 SHA-256，再为当前版本准备 `ocr_pack`。已有原始压缩包时可以传 `-OcrArchive` 及本地路径。目录已存在时请沿用或另建干净副本。

## 2. 运行测试和构建

```powershell
.\.venv\Scripts\python.exe -B tests\run_offline.py
.\build_exe.ps1 -Python .\.venv\Scripts\python.exe
```

测试按模块启动独立进程，使用临时数据和 Qt 离屏界面。网关测试只使用本机动态端口，设备与云端请求在测试中截获。`main.py` 是正式入口，不要把它作为隔离测试命令。

构建命令默认在 `release_pkg` 下新建输出目录，成品位于其中的 `dist`。构建同样支持 `-OcrArchive`，本机需可用的 .NET Framework 编译器。自建包不带官方发布签名。请参阅 [校验与发布说明](docs/release.md)。

## 3. 提交 Pull Request 规范

1. **新建独立分支**：从最新主分支拉出功能或修复分支，命名建议清晰简明，例如：
   - `feat/carrier-rule-xyz`
   - `fix/sku-sort-edge-case`
   - `docs/update-usage-guide`
2. **保持改动聚焦**：单个 PR 尽量只解决一个明确问题或实现一项完整功能，避免混入无关的格式改动。
3. **遵循 PR 模板**：发起 Pull Request 时，请按 `.github/pull_request_template.md` 填写改动说明、影响范围、测试结果及隐私自查清单。
4. **不要提交运行产物与临时文件**：严禁将 `inbox/`、`data/`、`logs/`、`spool/`、`exports/`、`dist/`、`release_pkg/`、`ocr_pack/`、`.venv/`、`config/ui_prefs.json`、`config/print_settings.json` 等运行期目录或个人配置纳入版本控制。

---

## 4. 绝对零隐私泄露要求（红线）

快递面单涉及个人敏感信息，本项目对代码仓库、测试用例、Issue 及 PR 实行**严格零 PII（个人身份信息）原则**：

- **严禁提交任何真实客户数据**：包括但不限于真实收件人/寄件人姓名、手机号、隐私虚拟号、详细地址、真实历史运单号、真实平台订单号或真实面单原件/截图；
- **测试夹具与截图必须 100% 合成匿名**：新增测试样本须使用明显虚构的占位数据（如 `13800138000`、`SF1000000000001`、虚构商品与地址），截图须确认已开启隐私遮罩且不含真实订单；
- **严禁泄露本机凭证与个人路径**：提交的代码、脚本与文档中不得硬编码个人本机用户名路径、API Token 或密钥。

---

## 5. 开源协议

通过向本仓库提交 Pull Request，即表示你同意你的贡献按照本项目的 [MIT License](LICENSE) 进行开源分发。
