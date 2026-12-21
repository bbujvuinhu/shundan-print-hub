# 发布文件与更新校验

## 第一次下载

从 [v0.2 发布页](https://github.com/bbujvuinhu/shundan-print-hub/releases/tag/v0.2) 下载 `shundan-0.2-x64.exe`。若要手工核对，在下载目录用 PowerShell 运行以下命令，将输出与该版 `SHA256SUMS.txt` 的同名文件一行逐位比较。

```powershell
Get-FileHash -Algorithm SHA256 -LiteralPath .\shundan-0.2-x64.exe
```

同页校验值能帮助发现下载损坏。首装文件没有 Authenticode 签名，单靠同一来源的校验值无法确认发布者。请核对项目地址和版本，遇到校验不一致时停止运行。

## 后续更新

打开 **更多 → 检查更新**。程序读取此项目最新正式 Release 中的 `stable.json`，在本机用内置 Ed25519 公钥验证。通过签名校验后再比较版本，下载指定版本的 EXE 并核对长度和 SHA-256。中断的下载可以续传。完成确认后下次启动切换。正在打印时先等作业完成。

该入口仅用于获取版本和安装文件。检查更新无需 GitHub 密钥、云端模型密钥或面单数据。网络不可用时可以保留当前版本继续工作。

## 维护者

公开构建不需要签名私钥。独立发布者应使用自己的仓库、独立公钥和签名材料。`packaging/sign_release.py` 只在本机签发更新清单，签名材料要留在仓库和构建输出之外。不要在公开工作流、Issue 或日志里放置密钥、系统配置、订单、原件或用户目录。
