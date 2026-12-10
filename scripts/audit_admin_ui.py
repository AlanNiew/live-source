"""管理后台按钮交互巡检（Playwright 无头浏览器）。

用途：发布前自检「每个按钮点下去都有反应」——防止出现按钮点了没反应、
弹窗关不掉、接口 404 却静默这类难查的前端故障。

判据：点击后 1.5 秒内出现以下任一即算「有反应」
  1) 发出 /api/admin/* 请求
  2) 新增 Toast
  3) 弹出/关闭弹窗
  4) 展开/收起折叠面板
  5) 页面跳转
另外全程收集 pageerror / console.error，有报错同样算失败。

用法（先启动服务，浏览器依赖：pip install playwright && playwright install chromium）：
    python scripts/audit_admin_ui.py
    BASE=http://127.0.0.1:5002 ADMIN_PASSWORD=xxx python scripts/audit_admin_ui.py
"""

from __future__ import annotations

import os
import sys

BASE = os.environ.get("BASE", "http://127.0.0.1:5002").rstrip("/")
PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

# (页面路径, 按钮描述, 选择器, 第几个)
CASES = [
    ("/admin/sources", "导入默认源（确认→导入）", "IMPORT_FLOW", 0),
    ("/admin/sources", "立即刷新", "#refreshBtn", 0),
    ("/admin/sources", "新增源（展开表单）", "button[data-bs-target='#addCard']", 0),
    ("/admin/sources", "行-编辑（弹窗）", "button[data-act='edit']", 0),
    ("/admin/sources", "行-删除（弹确认框）", "button[data-act='del']", 0),
    ("/admin/sources", "启用开关", "input.form-check-input[data-id]", 0),
    ("/admin/channels", "行-编辑（弹窗）", "button[data-act='edit']", 0),
    ("/admin/monitor", "刷新", "#reloadBtn", 0),
    ("/admin/logs", "查询", "button[type=submit]", 0),
    ("/admin/settings", "重载", "#reloadBtn", 0),
    ("/admin/settings", "保存", "button[type=submit]", 0),
    ("/admin/music", "重新登录", "#reloginBtn", 0),
    ("/admin/music", "测试会员歌曲", "#testBtn", 0),
    ("/admin/music", "保存账号（空值应报错）", "#saveAccountBtn", 0),
]


def main() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("缺少 playwright：pip install playwright && playwright install chromium")
        return 2

    failures = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.set_default_timeout(8000)
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append("pageerror: " + str(e)))
        page.on(
            "console",
            # 浏览器对 4xx 响应也会打 console.error（Failed to load resource），
            # 那是业务错误提示（如「MUSIC_U 不能为空」），不是前端缺陷，过滤掉
            lambda m: errors.append(f"console.error: {m.text}")
            if m.type == "error" and "Failed to load resource" not in m.text
            else None,
        )
        # 统计接口请求次数，用于判断点击是否真的触发了后端调用
        page.add_init_script(
            "window.__reqs = [];"
            "const _f = window.fetch;"
            "window.fetch = function(...a){ window.__reqs.push(String(a[0])); return _f.apply(this, a); };"
        )

        if not PASSWORD:
            print("缺少 ADMIN_PASSWORD 环境变量（后台登录密码）")
            return 2
        page.goto(BASE + "/admin/login")
        page.fill("#password", PASSWORD)
        with page.expect_navigation():
            page.click("button[type=submit]")
        if "/admin/login" in page.url:
            print("登录失败：请确认 ADMIN_PASSWORD")
            return 2

        def snapshot() -> dict:
            return page.evaluate(
                """() => ({
                    reqs: window.__reqs.length,
                    toasts: [...document.querySelectorAll('.toast-body')].map(e => e.textContent),
                    modals: [...document.querySelectorAll('.modal.show')].map(e => e.id),
                    collapses: [...document.querySelectorAll('.collapse.show')].map(e => e.id),
                })"""
            )

        def run_case(path: str, label: str, selector: str, index: int) -> None:
            page.goto(BASE + path, wait_until="domcontentloaded")
            page.wait_for_timeout(1600)  # 等首屏接口返回
            page.evaluate("window.__reqs = []")
            errors.clear()
            before = snapshot()
            try:
                if selector == "IMPORT_FLOW":
                    # 数据库已全部导入时按钮是隐藏的，强制显示以便验证交互链路
                    page.eval_on_selector("#importBtn", "e => e.hidden = false")
                    page.click("#importBtn")
                    page.wait_for_timeout(600)
                    page.click("#confirmOkBtn")
                    page.wait_for_timeout(2000)
                    after = snapshot()
                else:
                    els = page.query_selector_all(selector)
                    if index >= len(els):
                        print(f"  SKIP  {label:<22} 页面无此元素（数据为空属正常）")
                        return
                    els[index].click()
                    page.wait_for_timeout(1500)
                    after = snapshot()
                    if selector.startswith("button[data-act='del']"):
                        # 删除类按钮只验证确认框能打开，然后取消，避免误删
                        page.click("#confirmModal .btn-outline-secondary")
                        page.wait_for_timeout(500)
            except Exception as exc:  # 点击失败本身就是缺陷
                failures.append((path, label, "点击失败: " + str(exc).splitlines()[0]))
                print(f"  FAIL  {label:<22} 点击失败")
                return

            reacted = []
            if after["reqs"] > before["reqs"]:
                reacted.append("请求")
            if len(after["toasts"]) > len(before["toasts"]):
                reacted.append("Toast: " + " | ".join(after["toasts"]))
            if after["modals"] != before["modals"]:
                reacted.append("弹窗: " + (",".join(after["modals"]) or "已关闭"))
            if after["collapses"] != before["collapses"]:
                reacted.append("折叠面板")
            if page.url != BASE + path:
                reacted.append("跳转: " + page.url)

            ok = bool(reacted) and not errors
            print(
                f"  {'OK  ' if ok else 'FAIL'}  {label:<22} "
                + ("; ".join(reacted) or "无任何反应")
            )
            for err in errors[:3]:
                print("        " + err[:160])
            if not ok:
                failures.append((path, label, "; ".join(reacted) or "无任何反应"))

        print(f"巡检目标：{BASE}")
        current = None
        for path, label, selector, index in CASES:
            if path != current:
                print(f"\n{path}")
                current = path
            run_case(path, label, selector, index)
        browser.close()

    print()
    if failures:
        print(f"发现 {len(failures)} 个交互问题：")
        for path, label, why in failures:
            print(f"  - {path} / {label}：{why}")
        return 1
    print("全部按钮均有响应，且无 JS 报错。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
