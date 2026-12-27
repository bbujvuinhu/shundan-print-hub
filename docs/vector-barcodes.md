# 收单时怎样核对运单号

收单仍照常操作。工作台先显示能从原件确定的单号，后台按现有识别设置补读商品。点蓝色单号可以看原页。纸张、打印机设置、出纸顺序和原件内容均沿用原设置。

| 看到的情形 | 程序怎样处理 | 操作建议 |
| --- | --- | --- |
| 一张面单上横竖印了同一个号 | 同一页只登记一次 | 看单号和快递是否与原件一致 |
| 有单号，商品显示等待详单 | 可以与其他单一起按原件打印。商品保持待补 | 等同号详单，按实际商品核实数量 |
| 同页有两个不同有效运单号，或印字与条码不一致 | 排单台隔离同页异号，正常单继续。详单归属冲突保留原有保护 | 有需要时可点原件查原因。通用的仅打面单选项不能代替核号 |
| 只有商品条码、订单号、辅助码或二维码 | 这类信息不能单独确定运单号 | 看完整运单，必要时人工核正 |
| 已收的原件缺号 | 保留旧记录和原件，送打前重新检查证据 | 选中原页补识别。已打单不要靠重打修账 |

## 程序使用的证据

- 原生 XPS 在单页内按绘制顺序、变换和裁剪范围查找横向或纵向的矩形条码。对同一组黑条作不同尺度的局部解码。只有两个以上尺度的有效 Code 128 结果一致时才可供号。多尺度是核对同一处印刷，重复绘制也只算一处。
- 位图使用实际显示的部分。直接识别后再查横竖方向上可能有窄条码的区域，按邻近条纹估计码内空隙，并排格子分别检查。只做局部补白和放大，不生成新的数据条。直接嵌入的图片与通过资源字典引用的图片共用裁剪逻辑。
- 核对完整的运单文字、码制与字段名。SKU、订单、取件和退货码单独排除。仅当顺丰的母子号标注齐全、唯一条码与子单一致时，母单才作为引用处理。第二个不同有效条码始终需要核对。
- 关闭 OCR 时仍可读取原生文字和支持的条码。启用 OCR 时，已取得的清晰运单字段可以追加冲突提示，不凭后台读数改掉已有号码。原件没有商品时，不从单号估算数量。
- 文档助手在本地核对 PDF、图片和 XPS。队列只需单号时，清楚的条码可以省去额外整页读字。打印指令按 TSPL、ZPL、CPCL 和 EPL 各自的码制与行位置核对，保留原始字节。

## 适用范围

不能保证污损、截断、极度缩小、任意倾斜、复杂遮罩、未知指令或非标准编码都可识别。图片位置缺失、字体仅有字形索引、未支持的条码类型等情况仍可能需要原有本地识别或人工核对。快收的初始结果只包含已取得的证据。后台若发现新冲突，会提示后续核对，已经出纸的页面仍需按实际出纸核实。

## 维护与复验

应用识别逻辑在 `src/label_decision.py`、`src/waybill_numbers.py`。矢量、可见图像和窄码分别见 `src/vector_barcodes.py`、`src/xps_images.py`、`src/barcode_strips.py`。使用项目原有 Windows 测试环境，按仓库的隔离运行要求执行以下测试。

```powershell
python -m pytest -q tests/test_vector_barcodes.py tests/test_label_decisions.py tests/test_number_guard038.py tests/test_number_resume038.py
```

复验样张由测试代码本地生成。没有新增在线服务、模型或依赖。有关版式和码制的依据可查阅 [GS1-128 条码结构](https://ref.gs1.org/standards/genspecs/11.0.0/#page=225)、 [顺丰国内电子面单规范](https://open.sf-express.com/InternalWaybillGuide)、[OpenXPS 画刷的 Viewbox 与 Viewport](https://www.ecma-international.org/wp-content/uploads/ECMA-388_1st_edition_june_2009.pdf#page=142)、[Zebra CPCL](https://www.zebra.com/content/dam/support-dam/en/documentation/unrestricted/guide/software/cpcl-pm-en.pdf#page=59) 和 [EPL 指令表](https://www.zebra.com/content/dam/support-dam/en/documentation/unrestricted/guide/software/epl2-pm-en.pdf#page=53)。
