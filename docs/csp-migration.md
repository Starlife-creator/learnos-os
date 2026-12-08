# CSP 收紧迁移清单（R2 深化 · 第一步已落地）

## 背景

正式 CSP 头（handler.py `end_headers`）中 `script-src` 已收紧为
`'self'`（无内联 `<script>`），但 `script-src-attr` 仍为
`'unsafe-inline'`：全站约 256 处内联事件属性（`onclick=` 等，多在
JS 模板字符串与三个 HTML 页中）依赖它放行。内联事件属性是存储型
XSS 的主要放大面（round-1 的 XSS 修复靠转义兜底，收紧 CSP 是纵深
防御的最后一层）。

## 已落地（本轮）

- 目标态 `script-src-attr 'none'` 以
  `Content-Security-Policy-Report-Only` 头并行下发：浏览器只报告
  不拦截，先积累真实违规面，再逐批迁移。

## 内联事件属性清单（2026-12-08 实测）

| 文件 | 处数 |
|---|---:|
| static/index.html | 118 |
| static/app-problems.js | 31 |
| static/concept_map.html | 31 |
| static/learn.html | 11 |
| static/app-rag.js | 10 |
| static/app-review.js | 8 |
| static/app-bank.js | 7 |
| static/app-dashboard.js | 7 |
| static/app-learn.js | 7 |
| static/app-settings.js | 7 |
| static/app-cards.js | 6 |
| static/app-exam.js | 5 |
| static/app-oral.js | 5 |
| static/app-core.js | 2 |
| static/concept_map.js | 1 |
| **合计** | **≈256** |

## 迁移方式（每批统一模式）

把 `onclick="fnName(arg)"` 改为 `data-action="fn-name" data-id="…"`，
在对应页面装一个委托监听：

```js
document.addEventListener('click', (e) => {
  const el = e.target.closest('[data-action]');
  if (!el) return;
  ACTIONS[el.dataset.action]?.(el.dataset, el);
});
```

参数只走 `data-*`（天然字符串、天然转义安全），禁止再拼 JS 代码串。

## 分批计划（每批独立验证后再进下一批）

1. 小文件批：concept_map（32）、app-core（2）、app-oral（5）、app-exam（5）。
2. 中文件批：app-bank / app-dashboard / app-learn / app-settings /
   app-cards / app-rag / app-review（各 6–10 处）。
3. 大文件批：app-problems.js（31）、learn.html（11）。
4. 最后批：index.html（118，含大量动态模板，单独一批并全量点测）。
5. 收尾：把 `script-src-attr 'none'` 并入正式 CSP 头、撤下
   Report-Only 头、加响应头断言测试。

## 完成判据

- `grep -o 'on(click|change|keydown|input|submit|load)=' static/` 为 0；
- Report-Only 观察期（≥1 周日常使用）无功能性违规报告；
- 全量测试绿 + 主要页面人工点测通过。
