# -*- coding: utf-8 -*-
"""上传链路判据：/followup 的两版上传，每个拒绝分支都要给出**正确的理由**。

为什么要单独一个脚本：`src/followup.py --self-test` 测的是判定逻辑，测不到
FastAPI 的上传处理。而「返回 400」不等于「正确拒绝」——如果所有错误都被
`except Exception` 兜成 500，或者守门被删掉，状态码看起来仍然是 4xx/5xx，
但用户拿不到能行动的信息。

不装 httpx / TestClient：那会往证据的 `resolvedDependencies` 里加东西。
直接构造 `starlette.datastructures.UploadFile` 调异步处理函数，零新增依赖。
"""
import argparse
import asyncio
import csv
import io
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "src"))


def _up(name, data):
    from starlette.datastructures import UploadFile
    return UploadFile(io.BytesIO(data), filename=name)


def _h2(body):
    m = re.search(r"<h2>(.*?)</h2>", body, re.S)
    return m.group(1).strip() if m else ""


def _body(resp):
    return resp.body.decode("utf-8")


def _book(data):
    from src.xlsx import write_xlsx

    rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
    output = io.BytesIO()
    write_xlsx(output, [("说明", [["样例说明"]], [20]),
                        ("报价明细", rows, [15] * len(rows[0]))])
    return output.getvalue()


def self_test():
    try:
        import main
    except ModuleNotFoundError as e:
        # 离线包/裸 Python 环境没装 fastapi：上传链路无从构造，明确 SKIP 而不是报错。
        if e.name == "fastapi":
            return {"self_test": "SKIP", "checks": 0, "passed": 0,
                    "results": [], "violations": [],
                    "reason": "fastapi 未安装（Web 层可选依赖）"}
        raise

    before = open(os.path.join(main.pipeline.DATA, "real", "feitai_budget.csv"), "rb").read()
    after = open(os.path.join(main.pipeline.DATA, "samples", "feitai_change_demo.csv"), "rb").read()
    big = b"x" * (4 * 1024 * 1024 + 1)
    cases = [
        ("正常两版", [("原版.csv", before), ("新版.csv", after)], "old_house", 200, "结果页"),
        ("新房模板", [("a.csv", before), ("b.csv", after)], "new_house", 200, "结果页"),
        ("只传一份", [("a.csv", before)], "old_house", 400, "需要两份报价"),
        ("非法模板", [("a.csv", before), ("b.csv", after)], "bad", 400, "模板不合法"),
        ("空文件", [("a.csv", b""), ("b.csv", after)], "old_house", 400, "空文件"),
        ("超 4MB", [("a.csv", big), ("b.csv", after)], "old_house", 400, "文件过大"),
        ("非报价文档", [("a.pdf", b"not a quote at all"), ("b.csv", after)],
         "old_house", 400, "文档类型不符"),
    ]

    async def run():
        out = []
        for tag, files, tk, want_code, want_title in cases:
            ups = [_up(n, d) for n, d in files]
            r = await main.followup_upload(files=ups, template_key=tk)
            out.append((tag, r, want_code, want_title))
        out.append(("错误的核对编号", await main.followup_upload(
            files=[_up("旧.csv", before), _up("新.csv", after)], reference="deadbeefdeadbeef"),
            400, "原版核对编号不符"))
        out.append(("无效报价范围", await main.followup_upload(
            files=[_up("旧.csv", before), _up("新.csv", after)], scope="bad"), 400, "报价范围不合法"))
        out.append(("损坏的 Excel", await main.followup_upload(
            files=[_up("旧.csv", before), _up("新.xlsx", b"broken")]), 400, "报价单无法解析"))
        return out

    results = []
    for tag, r, want_code, want_title in asyncio.run(run()):
        body = _body(r)
        title = _h2(body)
        if want_title == "结果页":
            ok = (r.status_code == 200 and "落实率" in body
                  and "闭水试验" in body and 'action="/followup"' in body)
            detail = "status=%s 落实率=%s 表单=%s" % (
                r.status_code, "落实率" in body, 'action="/followup"' in body)
        else:
            ok = r.status_code == want_code and title == want_title
            detail = "status=%s h2=%s（期望 %s / %s）" % (
                r.status_code, title, want_code, want_title)
        results.append({"name": tag, "status": "pass" if ok else "fail", "detail": detail})

    # 演示页必须也带上传入口，否则用户看完演示不知道去哪传自己的两版
    g = main.followup_page()
    ok = g.status_code == 200 and 'action="/followup"' in _body(g)
    results.append({"name": "演示页含上传入口",
                    "status": "pass" if ok else "fail",
                    "detail": "status=%s" % g.status_code})

    def expect(name, ok):
        results.append({"name": name, "status": "pass" if ok else "fail", "detail": ""})

    async def workflow():
        prepared = await main.followup_request_submit(files=[_up("原版.xlsx", _book(before))], scope="base")
        link = re.search(r"/followup\?template_key=old_house&amp;scope=base&amp;reference=([0-9a-f]{16})",
                         _body(prepared))
        expect("原版 Excel 可生成带范围和编号的问询单", prepared.status_code == 200 and bool(link))
        reference = link[1] if link else "invalid"
        reply = await main.followup_upload(
            files=[_up("原版另存.csv", before), _up("新版.xlsx", _book(after))],
            scope="base", reference=reference)
        expect("CSV 原版和 XLSX 新版可用同一编号核对",
               reply.status_code == 200 and "落实率" in _body(reply) and reference in _body(reply))
        again = await main.followup_upload(
            files=[_up("原版.csv", before), _up("新版.csv", after)], scope="full", reference=reference)
        expect("相同原版换核对范围须重建问询单", again.status_code == 400 and "编号不符" in _body(again))
        expect("上传结果响应不缓存", all(r.headers.get("Cache-Control") == "no-store" for r in (prepared, reply)))
        view = main.followup_page(scope="base", reference=reference)
        expect("待核对页预填编号并只展示当前上传表单",
               reference in _body(view) and "模拟新版" not in _body(view))

        data = os.path.join(main.pipeline.DATA, "samples")
        files = [os.path.join(data, name) for name in ("company_a.csv", "company_b.csv")]
        clearance = main.clearance_mod.clearance_from_paths(files, scope="base")
        company_ref = clearance["quotes"]["company_b"]["quote_reference"]
        rank_page = main._render_clearance_html(clearance, scope="base")
        expect("清标报告为各报价方保留核对编号",
               company_ref != clearance["quotes"]["company_a"]["quote_reference"]
               and f"scope=base&amp;reference={company_ref}" in rank_page)
        with open(files[0], "rb") as f:
            wrong_bid = await main.followup_request_submit(
                files=[_up("甲.csv", f.read())], reference=company_ref, scope="base")
        with open(files[1], "rb") as f:
            right_bid = await main.followup_request_submit(
                files=[_up("乙.csv", f.read())], reference=company_ref, scope="base")
        expect("选择乙方后误传甲方报价时停止生成问询单",
               wrong_bid.status_code == 400 and "原版核对编号不符" in _body(wrong_bid))
        expect("清标选中的原版可生成绑定编号的问询单",
               right_bid.status_code == 200 and company_ref in _body(right_bid))

    asyncio.run(workflow())

    failed = [x for x in results if x["status"] != "pass"]
    return {"self_test": "PASS" if not failed else "FAIL",
            "checks": len(results), "passed": len(results) - len(failed),
            "results": results, "violations": [x["name"] for x in failed]}


def main(argv=None):
    ap = argparse.ArgumentParser(description="落实核对上传链路自测")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if not a.self_test:
        ap.error("目前只支持 --self-test")
    out = self_test()
    if a.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        for r in out["results"]:
            print("  %s %s%s" % ("✓" if r["status"] == "pass" else "✗", r["name"],
                                 ("  ← " + r["detail"]) if r["status"] != "pass" else ""))
        print("%s 上传链路断言 %d/%d" % (out["self_test"], out["passed"], out["checks"]))
    return 0 if out["self_test"] in ("PASS", "SKIP") else 1


if __name__ == "__main__":
    sys.exit(main())
