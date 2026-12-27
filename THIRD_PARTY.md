# 第三方组件

顺单的应用代码沿用仓库 [MIT 许可证](LICENSE)。第三方组件保留各自的许可证。Windows 包把应用库放在程序目录的 `_internal`，OCR 独立进程放在 `ocr_pack`。许可文本随包存放在 `_internal/licenses`、OCR 依赖目录和示例文档所在目录。

| 组件 | 项目及来源 |
| --- | --- |
| Python 3.11.18 | [CPython](https://www.python.org/downloads/release/python-31118/)，PSF License。[Astral Windows x64 发行件](https://github.com/astral-sh/python-build-standalone/releases/tag/20261215)，含 [OpenSSL 3.5.10](https://openssl-library.org/source/license/) 和 [SQLite 3.55.0](https://sqlite.org/copyright.html) |
| XML | [conda-forge CPython](https://anaconda.org/conda-forge/python) 同版动态链接的 pyexpat、_elementtree 和 [libexpat 2.11.0](https://anaconda.org/conda-forge/libexpat)，PSF 与 MIT。引导脚本列出三个源包及摘要 |
| PySide6、Shiboken6、Qt 6 | [Qt for Python](https://code.qt.io/cgit/pyside/pyside-setup.git/)、[Qt 源码](https://download.qt.io/official_releases/qt/)，按 LGPL 3.0 动态链接，版本见 requirements.txt |
| openpyxl、et_xmlfile | [openpyxl](https://openpyxl.readthedocs.io/)、[et_xmlfile](https://pypi.org/project/et-xmlfile/) |
| Pillow、zxing-cpp | [Pillow](https://github.com/python-pillow/Pillow)、[ZXing-C++](https://github.com/zxing-cpp/zxing-cpp) |
| SQLCipher 4.22.0、sqlcipher3 0.7.0、PyCryptodome | [SQLCipher](https://github.com/sqlcipher/sqlcipher)、[Python 封装](https://pypi.org/project/sqlcipher3/0.7.0/)、[PyCryptodome](https://github.com/Legrandin/pycryptodome) |
| 离线 OCR | 按 packaging/ocr.lock 从 [RapidOCR 1.4.4](https://pypi.org/project/rapidocr-onnxruntime/1.4.4/) 等配套发行件构建，另含经过 SHA-256 核对的 [PP-OCRv3 检测模型](https://pypi.org/project/rapidocr-onnxruntime/1.2.9/) 供本地比较，使用 [RapidOCR](https://github.com/RapidAI/RapidOCR)、[PP-OCRv4](https://github.com/PaddlePaddle/PaddleOCR)、[ONNX Runtime](https://github.com/microsoft/onnxruntime)、OpenCV、NumPy 等。工作进程入口见 src/ocr_worker_entry.py，程序使用 CPU 配置 |
| 示例字体 | [Google Fonts 上的 Noto Sans SC](https://github.com/google/fonts/tree/a85815a42757630ce188fdad368c2dfc444d4773/ofl/notosanssc) 的子集 ShunDan Sample，示例 XPS 内嵌，见 [SIL OFL 1.1](assets/drill/OFL.txt) |
| PyInstaller | [PyInstaller](https://github.com/pyinstaller/pyinstaller) 及其引导程序例外条款 |

## Qt 和替换组件

桌面端动态链接 Qt 6.12.1。2026 年 12 月 26 日从 [Qt 6.12.1 原始 qtbase 源码](https://download.qt.io/official_releases/qt/6.12/6.12.1/submodules/qtbase-everywhere-src-6.12.1.tar.xz) 构建 Qt6Gui.dll，应用了 [Qt 字体公告](https://www.qt.io/blog/security-advisory-cve-2026-124650-qt) 对应的 [官方 6.12 补丁](https://download.qt.io/official_releases/qt/6.12/CVE-2026-124650-qtbase-6.12.diff) 中 src/gui 下的五份源码文件的修改。本地构建的 Qt6Gui.dll 没有厂商数字签名，SHA-256 为 89bc0c52f9f37313cd86ea2c30caa4f11e0117f238af3c94ba5e4ff0f008fca3。其余 Qt 动态库沿用锁定发行件。应用另限制注册外部字体，排除 QML 和 Quick。系统字体仍需由设备管理方维护。

源码和构建方法见 [构建说明](CONTRIBUTING.md)。编译使用 [Khronos Vulkan-Headers v1.2.203](https://github.com/KhronosGroup/Vulkan-Headers/tree/v1.2.203)，未附带 Vulkan 驱动。Qt 库和第三方组件分别遵循各自的许可证。

允许依照 LGPL 条件修改或替换相应库，并为调试此类修改进行逆向工程。自解压入口会核对官方包完整性。如需换用兼容的库，可从源码按 README 的构建步骤生成独立目录，替换目录内的相应 DLL 后直接运行内层工作台。自行修改的版本请使用独立的发布标识和密钥。

许可原文见 [LGPL v3](packaging/licenses/LGPL-3.0-only.txt)、[GPL v3](packaging/licenses/GPL-3.0-only.txt) 和 [Apache 2.0](packaging/licenses/Apache-2.0.txt)。
