# 意图路由评测语料与实测证据（自 .tmp/ 迁入）

> 迁移原因：`.tmp/` 在 `.gitignore` 里——评测语料和结果放临时目录等于没沉淀（E-94 类教训）。
> 本目录是三层意图路由评测的**唯一权威副本**，随代码一起版本化。

## 内容

- `corpus.py`：62 句标注语料（CORE 50 + EDGE 12）。**标注口径见文件头 docstring，必须如实转述**：
  标签由 AI 依据 `CATEGORY_TOOLS` 的工具选择差异标注，非人工标注员；EDGE 是标注时存在犹豫的边界句，单独统计。
  语料目的不是评准确率绝对值，而是测三层叠加后判定的结构与分布。
- `result-real-l2.json`：真实 L2（deepseek）62 句实测——单层 72.6%、订单号被 conf 0.9 误判，是「增设规则层」决策的直接依据。
- `result-*.json`：各层/叠加/模拟结果（简历口径 66.1% → 91.9%、云端兜底 1.6% 的出处）。
- `*.py`：评测与叠加模拟脚本（保持可跑）。

## 复现

```bash
# 以仓库根为工作目录，跑真实 L2 评测（需要模型 key）
python ai_butler/evaluation/datasets/router_eval/real_l2.py
```

其余脚本见各文件 docstring。`.tmp/router-eval/` 视为草稿区，后续以本目录为准。
