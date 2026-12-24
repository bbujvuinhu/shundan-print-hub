# 第三方组件

顺单的应用代码沿用仓库 [MIT 许可证](LICENSE)。第三方组件保留各自的许可证。Windows 包把应用库放在程序目录的 `_internal`，OCR 独立进程放在 `ocr_pack`。许可文本随包存放在 `_internal/licenses`、OCR 依赖目录和示例文档所在目录。

| 组件 | 项目及来源 |
| --- | --- |
| Python 3.11 | [CPython](https://www.python.org/downloads/source/)，PSF License |
| PySide6、Shiboken6、Qt 6 | [Qt for Python](https://code.qt.io/cgit/pyside/pyside-setup.git/)、[Qt 源码](https://download.qt.io/official_releases/qt/)，按 LGPL 3.0 动态链接，版本见 requirements.txt |
| openpyxl、et_xmlfile | [openpyxl](https://openpyxl.readthedocs.io/)、[et_xmlfile](https://pypi.org/project/et-xmlfile/) |
| Pillow、zxing-cpp | [Pillow](https://github.com/python-pillow/Pillow)、[ZXing-C++](https://github.com/zxing-cpp/zxing-cpp) |
| SQLCipher、sqlcipher3-wheels、PyCryptodome | [SQLCipher](https://github.com/sqlcipher/sqlcipher)、[Python 封装](https://pypi.org/project/sqlcipher3-wheels/)、[PyCryptodome](https://github.com/Legrandin/pycryptodome) |
| 离线 OCR | [首版增强包](https://github.com/bbujvuinhu/shundan-print-hub/releases/tag/v0.1)，另含经过 SHA-256 核对的 [PP-OCRv3 检测模型](https://pypi.org/project/rapidocr-onnxruntime/1.2.9/) 供本地比较，使用 [RapidOCR](https://github.com/RapidAI/RapidOCR)、[PP-OCRv4](https://github.com/PaddlePaddle/PaddleOCR)、[ONNX Runtime](https://github.com/microsoft/onnxruntime)、OpenCV、NumPy 等。工作进程入口见 src/ocr_worker_entry.py，程序使用 CPU 配置 |
| 示例字体 | [Google Fonts 上的 Noto Sans SC](https://github.com/google/fonts/tree/a85815a42757630ce188fdad368c2dfc444d4773/ofl/notosanssc) 的子集 ShunDan Sample，示例 XPS 内嵌，见 [SIL OFL 1.1](assets/drill/OFL.txt) |
| PyInstaller | [PyInstaller](https://github.com/pyinstaller/pyinstaller) 及其引导程序例外条款 |

## Qt 和替换组件

本程序未对 Qt 动态库做修改。允许依照 LGPL 条件修改或替换相应库，并为调试此类修改进行逆向工程。自解压入口会核对官方包完整性。如需换用兼容的库，可从源码按 README 的构建步骤生成独立目录，替换目录内的相应 DLL 后直接运行内层工作台。自行修改的版本请使用独立的发布标识和密钥。

许可原文见 [LGPL v3](packaging/licenses/LGPL-3.0-only.txt)、[GPL v3](packaging/licenses/GPL-3.0-only.txt) 和 [Apache 2.0](packaging/licenses/Apache-2.0.txt)。
