# -*- coding: utf-8 -*-
"""比较、导出和落实核对的上传判据，逐项核对报告或拒绝理由。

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
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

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


def _export_has_fingerprint(body, fingerprint):
    with zipfile.ZipFile(io.BytesIO(body)) as book:
        return fingerprint.encode() in book.read("xl/worksheets/sheet6.xml")


def _book(data, *, second_detail=False):
    from src.xlsx import write_xlsx

    rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
    output = io.BytesIO()
    widths = [15] * len(rows[0])
    sheets = [("说明", [["样例说明"]] * (len(rows) + 1), [20]), ("报价明细", rows, widths)]
    if second_detail:
        sheets.append(("另一份明细", rows, widths))
    write_xlsx(output, sheets)
    return output.getvalue()


def _matches_original_amounts(main, quote_dir):
    onto, _, _, _ = main._load_rules()
    fixtures = ("feitai_budget.csv", "guijiao_124_basic.csv", "huaxibeian_newhouse.csv",
                "sh_zhuoguan_halfpack.csv", "szxinxin_clinic_pdf.csv")
    fields = ("name", "qty", "price", "amount")

    def data_rows(quote, field):
        return [tuple(row[key] for key in fields) for row in quote[field] if row["name"]]

    with TemporaryDirectory(prefix="zmb_upload_parity_") as temp:
        path = Path(temp) / "quote.xlsx"
        for fixture in fixtures:
            source = quote_dir / fixture
            path.write_bytes(_book(source.read_bytes()))
            original = main.pipeline.load_quote(source, source.stem)
            imported = main.clearance_mod.load_structured_quote(path, source.stem, onto)
            if any(data_rows(original, field) != data_rows(imported, field) for field in ("rows", "summary_rows")):
                return False
            if original["total"] != imported["total"] or original["recon"] != imported["recon"]:
                return False
    return True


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

    async def audit_uploads():
        from starlette.requests import Request

        request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1)})
        samples = os.path.join(main.pipeline.DATA, "samples")
        with open(os.path.join(samples, "company_a.csv"), "rb") as f:
            first = f.read()
        with open(os.path.join(samples, "company_b.csv"), "rb") as f:
            second = f.read()
        mixed = [("甲.csv", first), ("乙.xlsx", _book(second))]

        async def send(handler, files):
            return await handler(request, files=[_up(name, data) for name, data in files],
                                 template_key="old_house", scope="full")

        baseline = await send(main.api_audit, [("甲.csv", first), ("乙.csv", second)])
        api = await send(main.api_audit, mixed)
        data = json.loads(api.body)
        digest = data.get("fingerprint")
        expect("混合报价在 JSON 中复现纯 CSV 的审计指纹和分单据结论",
               api.status_code == baseline.status_code == 200 and bool(digest)
               and data["fingerprint"] == json.loads(baseline.body)["fingerprint"]
               and data["documents"] == json.loads(baseline.body)["documents"])
        report = await send(main.audit, mixed)
        expect("首页审计报告显示两家报价和相同指纹",
               report.status_code == 200 and all(value in _body(report) for value in ("甲", "乙", digest or "缺少指纹")))
        sheet = await send(main.audit_xlsx, mixed)
        expect("可审计工作簿包含与在线报告一致的指纹",
               sheet.status_code == 200 and bool(digest) and _export_has_fingerprint(sheet.body, digest))

        # 通过真实入口检查换格式前后的货币符号、负数及含糊金额。
        def change_amount(value):
            lines = list(csv.reader(io.StringIO(second.decode("utf-8-sig"))))
            lines[1][lines[0].index("合价")] = value
            buf = io.StringIO()
            csv.writer(buf).writerows(lines)
            return buf.getvalue().encode("utf-8-sig")

        for raw, canonical in (("￥1,408.00", "1408"), ("(300.00)", "-300")):
            expected = await send(main.api_audit, [("甲.csv", first), ("乙.csv", change_amount(canonical))])
            for ext in ("csv", "xlsx"):
                changed = change_amount(raw)
                response = await send(main.api_audit, [("甲.csv", first), ("乙." + ext, _book(changed) if ext == "xlsx" else changed)])
                expect(f"{ext} 金额 {raw} 与 {canonical} 的逐单结论一致",
                       expected.status_code == response.status_code == 200
                       and json.loads(expected.body)["documents"] == json.loads(response.body)["documents"])
        for raw in ("800–1200", "待定", "NaN", "1e999", "12,34"):
            changed = change_amount(raw)
            for ext in ("csv", "xlsx"):
                response = await send(main.api_audit, [("甲.csv", first), ("乙." + ext, _book(changed) if ext == "xlsx" else changed)])
                expect(f"{ext} 合价 {raw} 提示回原表核对",
                       response.status_code == 400 and "合价" in _body(response) and "行" in _body(response))

        ambiguous = [("甲.csv", first), ("乙.xlsx", _book(second, second_detail=True))]
        for handler in (main.audit, main.audit_xlsx, main.api_audit):
            response = await send(handler, ambiguous)
            expect(f"{handler.__name__} 明示多张明细并停止审计",
                   response.status_code == 400 and "多张报价明细表" in _body(response)
                   and "另一份明细" in _body(response))
        duplicate = await send(main.api_audit, [("甲.csv", first), ("甲.xlsx", _book(second))])
        expect("同名报价报告提示改名", duplicate.status_code == 400 and "报价名称重复" in _body(duplicate))
        over_limit = await send(main.api_audit, [(f"公司{i}.csv", first) for i in range(5)])
        expect("JSON 审计执行与表单相同的四份上限", over_limit.status_code == 400 and "2–4" in _body(over_limit))

    with patch.object(main, "_persist", return_value=None), \
            patch.object(main, "_rate_ok", return_value=(True, 60)), \
            patch.object(main.cache_mod, "get_cache", return_value=main.cache_mod.Cache(url="")), \
            patch.object(main.llm_mod, "get_client", return_value=main.llm_mod.LLMClient(api_key="", enabled=False)):
        asyncio.run(audit_uploads())

    expect("五份真实报价另存为 XLSX 后量价明细、汇总和对账一致",
           _matches_original_amounts(main, Path(main.pipeline.DATA) / "real"))

    with TemporaryDirectory() as directory:
        store = main.store_mod.Store(url="sqlite:///" + str(Path(directory) / "audit.db"))
        own = store.save_audit({"payload": {"owner": "first"}})
        other = store.save_audit({"payload": {"owner": "second"}})
        legacy = store.save_audit({})
        token = main._owner.set("first")
        try:
            with patch.object(main.store_mod, "get_store", return_value=store):
                records = json.loads(main.api_audits().body)["items"]
                expect("历史列表仅显示当前会话的报告", [item["id"] for item in records] == [own])
                expect("详情隔离其他会话和无归属的历史记录",
                       main.api_audit_detail(own).status_code == 200 and
                       all(main.api_audit_detail(key).status_code == 404 for key in (other, legacy)))
        finally:
            main._owner.reset(token)

    with TemporaryDirectory() as directory:
        path = Path(directory) / "discount.csv"
        path.write_text("项目名称,单位,数量,单价,合价\n"
                        "防水,㎡,2,500,1000\n"
                        "工程管理费优惠,项,1,(300),(300)\n"
                        "合计,,,,700\n", encoding="utf-8")
        quote = main.pipeline.load_quote(path, "优惠报价")
        recon = quote["recon"]
        quality = main._quality([quote], {})
        expect("管理费优惠仅进一次减项，分位对账与印刷合计一致",
               recon["fee_sum"] == 0 and recon["discount_sum"] == -300 and recon["diff"] == 0
               and quality["recon_exact"][0]["ok"])
        quote["rows"][0]["amount"] = 0
        quality = main._quality([quote], {})
        expect("零合价的非零量价行进入报告算术复核",
               quality["arith_rows"] == 1 and quality["arith_bad"] == 1 and quality["gate"] == "review")

    failed = [x for x in results if x["status"] != "pass"]
    return {"self_test": "PASS" if not failed else "FAIL",
            "checks": len(results), "passed": len(results) - len(failed),
            "results": results, "violations": [x["name"] for x in failed]}


def main(argv=None):
    ap = argparse.ArgumentParser(description="报价单上传链路自测")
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
