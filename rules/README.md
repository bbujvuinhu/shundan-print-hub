# 排序规则编写说明（`rules\` 目录）

程序启动时会自动扫描 `rules\` 目录下的所有 `*.json` 和 `*.py` 文件并加入界面「排序规则」下拉框。
修改任意规则文件后，在界面点击 **「重新排序」**（会实时重载 `rules\` 目录并立即重新排序），无需重启程序。

---

## 一、JSON 声明式规则（`rules\*.json`）

### 完整 Schema

```json
{
  "name": "下拉框里显示的规则名称",
  "description": "可选：规则用途说明",
  "levels": [
    {
      "field": "字段名",
      "descending": false,
      "regex": "可选：从字段中提取子串的正则表达式（优先取第 1 个捕获组）",
      "regex_group": 1,
      "mapping": {
        "键或前缀": "映射后的目标值"
      },
      "mapping_mode": "auto",
      "mapping_default": "",
      "order": ["排第1的值", "排第2的值", "排第3的值"],
      "empty_last": true
    }
  ]
}
```

### 支持的字段名（`field`）

| 字段名 | 含义 |
|---|---|
| `orig_order` | 收单原始顺序 |
| `carrier` | 快递公司（如 中通、圆通、顺丰） |
| `tracking_no` | 运单号 |
| `three_seg_code` | 三段码/大头笔 |
| `province` | 省份 |
| `city` | 城市 |
| `recipient` | 收件人 |
| `address` | 详细地址 |
| `product_info` | 商品信息（导入 ERP 后也会自动补全空项） |
| `sku` | ERP 合并进来的 SKU / 商家编码 |
| `erp_qty` | ERP 合并进来的数量 |
| `erp_remark` | ERP 合并进来的备注 |
| `print_time` | 面单打印时间 |

### 单级处理管线顺序

每一级按顺序执行：**取字段值 → `regex` 正则提取 → `mapping` 映射表转换 → `order` 自定义顺序（未列入的值排在后面按自然序排）→ 升/降序**。

- `mapping_mode` 可选值：
  - `"auto"`（默认）：先精确匹配，再按最长前缀匹配，再包含匹配
  - `"exact"`：仅精确匹配（大小写不敏感）
  - `"prefix"`：最长前缀匹配（适合三段码前缀→片区、SKU前缀→商品类别）
  - `"contains"`：关键词包含匹配
- `empty_last`：默认为 `true`，空值始终排在末尾。

---

## 二、Python 插件规则（`rules\*.py`）

对于复杂业务排序逻辑，可以在 `rules\` 下新增任意 `.py` 文件（文件名不以 `_` 开头），导出以下两个符号即可：

```python
name = "我的自定义插件规则"
description = "可选说明"

def sort_key(record) -> tuple:
    # record 为 WaybillRecord 实例，可访问 carrier / tracking_no / three_seg_code /
    # province / city / product_info / sku / erp_qty / erp_remark / orig_order 等属性
    return (
        0 if record.carrier == "顺丰" else 1,
        record.province or "zzz",
        record.orig_order,
    )
```

> 安全说明：单个插件语法错误或运行报错时，程序仅在状态栏/提示中报错，不会崩溃，也不影响其他规则使用。
