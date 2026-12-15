# 贡献指南（Contributing Guide）

感谢你关注并愿意参与 **顺单聚合打印台（ShunDan Print Hub）** 的开发与完善！无论是修复 Bug、优化面单识别与排序体验、补充测试用例，还是完善文档，都非常欢迎通过 Issue 或 Pull Request 参与贡献。

---

## 1. 开发环境准备

- **操作系统**：Windows 10 / Windows 11 (x64)
- **Python 版本**：推荐 Python 3.11 或 3.12（x64）

```powershell
# 克隆自己 Fork 后的仓库
git clone https://github.com/<你的用户名>/shundan-print-hub.git
cd shundan-print-hub

# 创建隔离虚拟环境并安装依赖
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
```

---

## 2. 运行本地测试

提交任何改动前，请确保在项目根目录运行全套自动化测试并全部通过：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/ -v
```

如果改动涉及排序、面单解析、隐私脱敏、打印台账或界面交互，请同步补充或更新对应的单元测试。

---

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
