# 贡献指南

## 1. 准备开发环境

使用 Windows x64、Python 3.14 x64 和 PowerShell。3.14 仅用于解包 zstd，主程序和 OCR 固定为独立的 CPython 3.11.18 环境。在独立副本的仓库根目录运行下面的命令。本地测试不需要云端密钥。不要在正式收单库中做开发测试。

```powershell
$env:TEMP = $env:TMP = (New-Item -ItemType Directory -Force .\tmp).FullName
py -3.14 -IB packaging\bootstrap_runtime.py .venv --cache ..\runtime-cache
if ($LASTEXITCODE -ne 0) { throw "运行时准备失败" }
.\build_ocr_pack.ps1 -Python .\.venv\main\Scripts\python.exe
```

引导脚本核对发行包 SHA-256，按 `requirements.txt` 和 `packaging/ocr.lock` 下载并安装锁定的 Windows wheels。已有完整缓存时加 `--offline` 在新目录重建。请使用空目录，避免旧 SQLCipher 包与新包写入同一模块路径。

两个构建入口默认使用主环境旁的 `ocr/Scripts/python.exe` 从源码冻结 CPU 工作进程，另设位置可用 `SHUNDAN_OCR_PYTHON`。仅有完全匹配 `packaging/prepare_ocr.py` 中大小及摘要的本地预构建件时才传 `-OcrArchive`。旧版 OCR 压缩包不再适用。打包会核查两个目录中的原生文件和字体限制钩子。

## 2. 运行测试和构建

构建主程序还需要经核验的 Qt6Gui.dll。直接使用本版程序无需另装。正式包使用 Qt 6.12.1 源码和官方 CVE-2026-124650 补丁重编图形库，见 [组件说明](THIRD_PARTY.md)。主环境仍按锁文件安装未改动的 PySide6。打包时先核对 PySide6 发行包中的原始文件，再只换新生成目录中的这一份，封包前重新核对。

- 可从已验证的本版展开目录中取 `_internal/PySide6/Qt6Gui.dll`，设环境变量 `SHUNDAN_QT_GUI` 指向该文件，也可直接运行 `packaging/build.py` 并传 `--qt-gui`。只读使用。正式构建要求 SHA-256 为 `89bc0c52f9f37313cd86ea2c30caa4f11e0117f238af3c94ba5e4ff0f008fca3`。
- 自行构建时使用 [Qt 源码](https://download.qt.io/official_releases/qt/6.12/6.12.1/submodules/qtbase-everywhere-src-6.12.1.tar.xz) 和 [官方补丁](https://download.qt.io/official_releases/qt/6.12/CVE-2026-124650-qtbase-6.12.diff)。两者 SHA-256 分别为 `cd837bb9fd631e20439a04eaa0c2f252f19ad92fdf5adf10229d0fbc2fab2d53` 和 `812f1e21def071abf5289fb6a117c055bafcbece00c1b7a16426d5a32cae1e40`。把补丁放在源码目录的上一级，在源码根目录用 `git apply --include="src/gui/*" ../CVE-2026-124650-qtbase-6.12.diff` 应用补丁。编译器用 MSVC 2022 x64、工具集 14.44、Windows SDK 10.0.26100、CMake 3.31.6 和 Ninja 1.12.1。使用 Vulkan-Headers v1.2.203 的 include 目录，运行下列命令。
- 编译环境和时间可能改变 DLL 字节。自行重建时先核对来源、导出、依赖、字体和预览，再用独立版本标识和新摘要更新 `packaging/runtime_check.py` 的主程序清单。不要修改 Python 环境中的发行件。

在 x64 Native Tools 命令行，令 QT_SRC 为解开的源码、VK_HEADERS 为头文件所在的 include 目录，另选空目录构建。

```cmd
cmake -S "%QT_SRC%" -B gui -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_C_COMPILER=cl -DCMAKE_CXX_COMPILER=cl -DBUILD_SHARED_LIBS=ON -DQT_BUILD_TESTS=OFF -DQT_BUILD_EXAMPLES=OFF -DQT_BUILD_BENCHMARKS=OFF -DQT_BUILD_TOOLS_BY_DEFAULT=OFF -DINPUT_freetype=qt -DINPUT_harfbuzz=qt -DINPUT_opengl=dynamic -DVulkan_INCLUDE_DIR="%VK_HEADERS%" -DFEATURE_vulkan=ON -DINPUT_zlib=qt -DINPUT_libjpeg=qt -DINPUT_libpng=qt -DINPUT_pcre=qt -DCMAKE_FIND_USE_PACKAGE_REGISTRY=OFF -DCMAKE_EXPORT_NO_PACKAGE_REGISTRY=ON -DFETCHCONTENT_FULLY_DISCONNECTED=ON -DCMAKE_EXPORT_COMPILE_COMMANDS=ON
cmake --build gui --target Gui --parallel 3
```

还需要一份轻量检测模型，可从校验过的 v0.3.7 完整版解包目录 `ocr_pack` 读取，或使用 `rapidocr-onnxruntime 1.2.9` 发行包内的 `ch_PP-OCRv3_det_infer.onnx`。只提取模型数据。大小为 2,432,880 字节，SHA-256 为 `3439588c030faea393a54515f51e983d8e155b19a2e8aba7891934c1cf0de526`。构建脚本会校验这两个值。先将模型文件放进上一步准备的 `ocr_pack`。下面的命令同时指定构建使用的模型，模型和运行时均不提交。

```powershell
$env:SHUNDAN_OFFLINE_DETECTOR = (Resolve-Path -LiteralPath '.\ocr_pack\ch_PP-OCRv3_det_infer.onnx').Path
if ((Get-FileHash -Algorithm SHA256 -LiteralPath $env:SHUNDAN_OFFLINE_DETECTOR).Hash -ne '3439588c030faea393a54515f51e983d8e155b19a2e8aba7891934c1cf0de526') { throw "轻量模型校验失败" }
.\.venv\main\Scripts\python.exe -B -X utf8 packaging\check_components.py .\ocr_pack
.\.venv\main\Scripts\python.exe -B tests\run_offline.py
.\build_exe.ps1 -Python .\.venv\main\Scripts\python.exe
```

加密兼容回归使用 `.\.venv\main\Scripts\python.exe -IB packaging\check_upgrade.py <旧版EXE> <旧版wheel>`。只接受原版 v0.3.7 x64 和 [sqlcipher3-wheels 0.5.7](https://pypi.org/project/sqlcipher3-wheels/0.5.7/#files) 的 cp311-win_amd64 轮子，校验两件及内含扩展后，在临时目录创建合成库。无需安装旧包或访问用户库。

测试按模块启动独立进程，使用临时数据和 Qt 离屏界面。网关测试只使用本机动态端口，设备与云端请求在测试中截获。`main.py` 是正式入口，不要把它作为隔离测试命令。

只复核工作台勾选、发货簿、合单、三行读取、加密误导入防护和 GitHub 更新时，可以在上述环境中运行下面的命令。测试会生成合成 XPS、一次性测试签名和模拟 HTTP 响应，不连接发布服务。

```powershell
.\.venv\main\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/test_daily037.py tests/test_book036.py tests/test_paired_pages.py tests/test_public_updates.py
```

完整回归中的 `test_live_restart` 需要两个独立进程。默认未指定重开目录时会跳过该用例。需要复测时，在仓库同级的 `qa` 目录下使用新的临时目录，两个进程共用该目录。请在隔离副本执行。

```powershell
$qa = Join-Path (Split-Path -Parent (Get-Location).Path) 'qa'
New-Item -ItemType Directory -Force -Path $qa | Out-Null
$env:TEST_REOPEN = Join-Path $qa ("live-reopen-" + [guid]::NewGuid().ToString("N"))
try {
    foreach ($pass in 1, 2) {
        .\.venv\main\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/test_matrix.py::test_live_restart
        if ($LASTEXITCODE -ne 0) { throw "重开测试失败" }
    }
} finally {
    Remove-Item Env:TEST_REOPEN
}
```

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
