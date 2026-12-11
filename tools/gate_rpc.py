"""抓 Google 验证页的 batchexecute RPC，判断 QR→SMS 降级是否还活着。"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import yaml  # noqa: E402

import tools.gate_lab as G  # noqa: E402


def main() -> int:
    cfg = yaml.safe_load(Path("config.yaml").read_text(encoding="utf-8"))
    link = G.fetch_gate_link(cfg)
    print("link:", link)
    if not link:
        return 1

    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    browser = pw.chromium.launch(headless=True)
    ctx = browser.new_context(
        user_agent=G.UAS["ipad"]["ua"],
        viewport=G.UAS["ipad"]["viewport"],
        is_mobile=True, has_touch=True, locale="en-US",
    )
    recs = []
    page = ctx.new_page()

    def on_resp(resp):
        if "batchexecute" not in resp.url:
            return
        m = re.search(r"rpcids=([^&]+)", resp.url)
        rec = {"rpc": m.group(1) if m else "?", "status": resp.status, "body": ""}
        try:
            rec["body"] = resp.text()[:240]
        except Exception:
            rec["body"] = "<unreadable>"
        recs.append(rec)

    page.on("response", on_resp)
    page.goto(link, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2500)
    page.evaluate(
        """() => { const x=[...document.querySelectorAll('button')]
            .find(n => (n.innerText||'').trim() === 'Continue'); if (x) x.click(); }"""
    )
    page.wait_for_timeout(9000)

    print("\n=== batchexecute ===")
    if not recs:
        print("  （没抓到）")
    for r in recs:
        print(f"  {r['rpc']:<8} HTTP {r['status']}  {r['body'][:160]!r}")

    print("\nfinal url:", page.url[:130])
    body = (page.inner_text("body") or "").replace("\n", " ")
    print("body:", body[:300])
    ctx.close()
    browser.close()
    pw.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
