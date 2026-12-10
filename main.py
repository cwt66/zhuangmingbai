# -*- coding: utf-8 -*-
"""装明白 · 在线审计 Demo（FastAPI 外壳，引擎零依赖）

本地运行：
    uvicorn main:app --host 0.0.0.0 --port 8000 --reload

设计边界：
- 本服务只做「判断」与「表达」，不做 OCR —— 照片/PDF 的解析由上游 MaaS Qwen-VL 完成，
  解析结果落成与 data/samples/*.csv 相同的结构，因此解析链路可替换、可对照。
- 不判断贵不贵，只判断漏没漏、重没重；低置信度结论不进核减金额。
"""
import csv
import html as html_mod
import io
import json
from contextvars import ContextVar
import hashlib
import secrets
import re
import logging
import mimetypes
import os
import sys
import tempfile
import zipfile
from functools import partial
from typing import Annotated, List

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles

BASE = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(BASE, "web")
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from src import pipeline  # noqa: E402
from src import perception  # noqa: E402
from src import inquiry as inquiry_mod  # noqa: E402
from src import batch_inquiry as batch_mod  # noqa: E402
from src import followup as followup_mod  # noqa: E402
from src import cache as cache_mod  # noqa: E402
from src import llm as llm_mod  # noqa: E402
from src import privacy  # noqa: E402
from src import store as store_mod  # noqa: E402
from src import vision_ocr  # noqa: E402
from src import xlsx as xlsx_mod  # noqa: E402
from src import money  # noqa: E402
from src import doc_gate  # noqa: E402
from src import report_pdf  # noqa: E402
from src import report_gate  # noqa: E402
from src import version_diff as diff_mod  # noqa: E402
from src import audit_record as AR  # noqa: E402
from src import ledger as ledger_mod  # noqa: E402
from src import merkle as merkle_mod  # noqa: E402
from src import bid_clearance as clearance_mod  # noqa: E402
import time as _time_mod  # noqa: E402
fmt_money = pipeline.fmt_money

app = FastAPI(title="装明白 · 神经符号确定性审计", version="0.6.3")
logger = logging.getLogger(__name__)
mimetypes.add_type("image/webp", ".webp")
app.mount("/assets", StaticFiles(directory=os.path.join(WEB_DIR, "assets")), name="assets")

_METRICS_START = _time_mod.time()
_METRICS = {"requests_total": 0, "errors_total": 0, "audit_runs": 0, "clearance_runs": 0, "latency_ms_sum": 0.0}


_owner = ContextVar("audit_owner", default="")
_comparison = ContextVar("comparison_id", default="")


@app.middleware("http")
async def workspace_session(request: Request, call_next):
    if request.url.path.startswith("/assets/"):
        return await call_next(request)
    token = request.cookies.get("zmb_session", "")
    fresh = not re.fullmatch(r"[0-9a-f]{64}", token)
    if fresh:
        token = secrets.token_hex(32)
    owner = _owner.set(hashlib.sha256(token.encode()).hexdigest())
    candidate = request.query_params.get("comparison", "")
    comparison = _comparison.set(candidate if re.fullmatch(r"[0-9a-f]{32}", candidate) else "")
    try:
        response = await call_next(request)
        if fresh:
            fwd_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
            is_https = request.url.scheme == "https" or fwd_proto == "https"
            response.set_cookie("zmb_session", token, httponly=True, samesite="lax",
                                secure=is_https)
        response.headers["Cache-Control"] = "private, no-store"
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response
    finally:
        _comparison.reset(comparison)
        _owner.reset(owner)


@app.middleware("http")
async def _metrics_middleware(request: Request, call_next):
    t0 = _time_mod.perf_counter()
    try:
        resp = await call_next(request)
        _METRICS["requests_total"] += 1
        if resp.status_code >= 500:
            _METRICS["errors_total"] += 1
        return resp
    except Exception:
        _METRICS["requests_total"] += 1
        _METRICS["errors_total"] += 1
        raise
    finally:
        _METRICS["latency_ms_sum"] += (_time_mod.perf_counter() - t0) * 1000.0

MAX_FILES = 4
MIN_FILES = 2
MAX_BYTES = 4 * 1024 * 1024
SAMPLES = [
    ("A 公司（规范型）", "company_a.csv"),
    ("B 公司（低价引流型）", "company_b.csv"),
    ("C 公司（高价项全型）", "company_c.csv"),
]

CSS = """
:root{--paper:#FAFAF8;--ink:#0A0A0A;--ink2:#56606C;--amber:#002FA7;--line:#E4E2DC;--red:#B33A2B}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);
 font-family:"Noto Sans SC","PingFang SC","Hiragino Sans GB","Microsoft YaHei",system-ui,sans-serif;
 -webkit-font-smoothing:antialiased}
a{color:var(--amber);text-decoration:none}
a:hover{text-decoration:underline}
.wrap{max-width:1080px;margin:0 auto;padding:56px 32px 96px}
.kicker{font-size:14px;letter-spacing:2px;color:var(--amber);font-weight:600}
h1{font-size:52px;line-height:1.15;margin:14px 0 10px;letter-spacing:-1px}
.lead{font-size:19px;color:var(--ink2);line-height:1.7;max-width:760px}
.rule{height:2px;background:var(--ink);margin:34px 0 0}
.grid{display:grid;grid-template-columns:1.35fr .95fr;gap:44px;margin-top:38px}
.card{background:#fff;border:1px solid #E4E2DC;border-radius:3px;padding:30px;border-top:2px solid var(--ink)}
.card h2{font-size:20px;margin:0 0 6px}
.card p{font-size:15px;color:var(--ink2);line-height:1.7;margin:0 0 18px}
.drop{border:1.5px dashed #C9C5BA;border-radius:3px;padding:26px;text-align:center;background:#fff}
.drop input{display:block;margin:0 auto;font-size:14px;color:var(--ink2)}
.btn{display:inline-block;border:0;cursor:pointer;background:var(--ink);color:#fff;
 font-size:17px;font-weight:600;padding:14px 30px;border-radius:3px;margin-top:20px;font-family:inherit}
.btn:hover{background:var(--amber)}
.btn.ghost{background:transparent;color:var(--ink);border:1.5px solid var(--ink);padding:12px 24px}
.meta{font-size:13px;color:#8A877F;margin-top:12px;line-height:1.7}
ol.steps{padding-left:20px;margin:0;color:var(--ink2);font-size:15px;line-height:2}
table.s{margin-top:22px;border-collapse:collapse;width:100%;font-size:14px}
table.s td{border-bottom:1px solid var(--line);padding:9px 0;color:var(--ink2)}
table.s td:first-child{color:var(--ink);font-weight:600}
.err{background:#fff;border-left:4px solid var(--red);padding:22px 26px;margin-top:30px}
.err h2{margin:0 0 8px;font-size:20px}
.nav{position:sticky;top:0;z-index:9;background:rgba(250,250,248,.95);border-bottom:1px solid var(--line);
 padding:12px 32px;font-size:14px;color:var(--ink2);backdrop-filter:blur(6px)}
.nav b{color:var(--ink)}
.nav a{margin-right:18px}
.nav .right{float:right}
.note{font-size:13px;color:#8A877F;line-height:1.7}
.plain{padding-left:18px;color:var(--ink2);font-size:15px;line-height:1.9}
.plain code,code{background:#F1EFE9;padding:1px 5px;border-radius:2px;font-size:13px}
label{display:inline-block;margin:10px 16px 0 0;font-size:14px;color:var(--ink2)}
select{font:inherit;font-size:14px;padding:7px 10px;border:1px solid #C9C5BA;background:#fff;border-radius:2px}
.banner{background:#0A0A0A;color:#fff;padding:14px 22px;margin:0;font-size:14px;line-height:1.7}
.banner b{color:#F0B429}
h2{font-size:22px;margin:30px 0 10px}
.ai-note{background:#fff;border:1px solid #E4E2DC;border-left:4px solid #002FA7;padding:22px 26px;margin:26px 0}
.ai-note h2{margin:0 0 8px;font-size:20px}
.ai-note .badge{display:inline-block;font-size:12px;color:#002FA7;border:1px solid #002FA7;
 border-radius:2px;padding:2px 8px;margin-left:8px;vertical-align:middle}
@media print{.no-print{display:none!important}body{background:#fff}}
textarea.csv{width:100%;min-height:420px;font:13px/1.5 "SF Mono",Consolas,monospace;
 border:1px solid #C9C5BA;padding:14px;background:#fff;border-radius:3px}
table.draft{width:100%;border-collapse:collapse;font-size:13px;margin-top:10px}
table.draft th,table.draft td{border-bottom:1px solid var(--line);padding:7px 6px;text-align:left;vertical-align:top}
table.draft th{background:#0A0A0A;color:#fff;font-weight:600}
table.draft tr.warn td{background:#FFF7E6}
.flag{display:inline-block;font-size:11px;color:#B33A2B;border:1px solid #B33A2B;
 border-radius:2px;padding:1px 5px;margin:1px 2px 1px 0}
"""


class EmptyRowsError(ValueError):
    """CSV 解析后没有行项（只有表头或空数据）"""


class WrongDocTypeError(ValueError):
    """上传的不是报价单（合同 / 无关文档 / 证据不足），按报价单审会误导用户。"""
    pass

PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>装明白 · 装修报价可计算审计</title><style>__CSS__</style></head><body>
<div class="wrap">
  <div class="kicker">华为 ICT 大赛创新赛 · 赛题1 · 在线 Demo</div>
  <h1>装明白 · 可计算审计</h1>
  <p class="lead">上传 2–4 家装修公司的报价单，输出一份可核对、可溯源、带证据强度的审计报告：
  谁漏了项、谁重复收了钱、谁口径混乱、补漏后真实成本是多少。
  <b>我们不判断贵不贵，只判断漏没漏、重没重。</b></p>
  <div class="rule"></div>

  <div class="grid">
    <div class="card">
      <h2>上传报价单</h2>
      <p>支持 CSV 和 XLSX。请将每家公司的完整报价明细放在一张工作表，保留项目名称、单位、数量、单价和合价。
      照片与 PDF 请走下方的感知校对入口。</p>
      <form action="/audit" method="post" enctype="multipart/form-data">
        <div class="drop">
          <input type="file" name="files" accept=".csv,.xlsx" multiple required>
        </div>
        <div class="meta" style="display:flex;gap:16px;flex-wrap:wrap;margin:10px 0 4px">
          <label>模板
            <select name="template_key">
              <option value="old_house">老房翻新（39 项）</option>
              <option value="new_house">新房毛坯（28 项）</option>
            </select>
          </label>
          <label>报价范围
            <select name="scope">
              <option value="full">全包（含主材，默认）</option>
              <option value="base">基础施工（主材另计）</option>
            </select>
          </label>
        </div>
        <div class="meta">范围选「基础施工」时，门槛石/踢脚线/木门/洁具/灯具等主材项不再判漏——
        你的单据只报基础工程，就不该按全包口径要求它。</div>
        <button class="btn" type="submit">开始审计</button>
        <button class="btn ghost" type="submit" formaction="/audit.xlsx">下载 Excel（可审计工作簿）</button>
        <div class="meta">选 2–4 份报价，单份不超过 4 MB。CSV 建议用 UTF-8 编码。</div>
      </form>
      <p style="margin-top:26px">没有单据？<a href="/demo">用三家样例跑一次</a>　·　<a href="/clearance">多单工程清标</a>　·　<a href="/real">真实单据实测</a>　·　<a href="/review">解析校对台</a>　·　<a href="/ledger">可信账本</a></p>
    </div>

    <div class="card">
      <h2>它到底判断什么</h2>
      <ol class="steps">
        <li>漏项：标准工序模板里必须有、这份报价里没有</li>
        <li>重复计价：本体归一后同一工序被收两次</li>
        <li>口径风险：按实结算 / 按根 / 按米 混着报</li>
        <li>算术与规格：合价对不上数量×单价、缺规格</li>
      </ol>
      <table class="s">
        <tr><td><a href="/samples/company_a.csv">下载样例 A</a></td><td>结构完整，无重复</td></tr>
        <tr><td><a href="/samples/company_b.csv">下载样例 B</a></td><td>漏 17 项，口径异常 7 处</td></tr>
        <tr><td><a href="/samples/company_c.csv">下载样例 C</a></td><td>重复 2 项，规格齐全</td></tr>
      </table>
      <div class="meta">样例为 80㎡ 老房翻新的合成单据（结构取自真实晒单，金额重制），仅用于链路验证。</div>
    </div>
  </div>
  __BODY__
</div></body></html>"""

ERR = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>输入有误</title>
<style>__CSS__</style></head><body><div class="wrap">
<div class="kicker">装明白 · 可计算审计</div><h1 style="font-size:40px">这次没跑成</h1>
<div class="err"><h2>__TITLE__</h2><p class="lead" style="font-size:16px">__DETAIL__</p></div>
<p style="margin-top:30px"><a href="__BACK__">返回当前步骤</a>　·　<a href="__DEMO__">用样例跑一次</a></p>
</div></body></html>"""

NAV = """<div class="nav"><b>装明白 · 可计算审计</b>
<a href="/" style="margin-left:18px">首页</a><a href="/upload">重新上传</a><a href="/demo">样例演示</a><a href="/clearance">多单清标</a><a href="/real">真实单据</a><a href="/perceive">图片识别</a><a href="/review">解析校对</a><a href="/inquiry">问询单</a><a href="/inquiry/demo">对照问询单</a><a href="/inquiry/batch">三家对照</a><a href="/followup">落实情况</a><a href="/diff">两版对比</a><a href="/history">审计历史</a><a href="/ledger">可信账本</a><a href="/metrics?fmt=json">监控指标</a>
<span class="right">浏览器 Ctrl/⌘+P 可另存为 PDF · <a href="/health">健康检查</a></span></div>"""


def _page(body: str = "") -> str:
    """基础页：把 __BODY__ 填上，避免各路由各自拼整页（曾导致 /perceive 渲染成首页）。"""
    hosted = PAGE.replace("__CSS__", CSS)
    if "<body>" in hosted:
        hosted = hosted.replace("<body>", "<body>" + NAV, 1)
    return hosted.replace("__BODY__", body)


def _sub_page(body: str) -> HTMLResponse:
    return HTMLResponse(_page(body))


WORKSPACE_STEPS = (
    ("upload", "/clearance", "上传报价", ""),
    ("compare", "/clearance/demo", "报价对比", "演示样例"),
    ("inquiry", "/followup/request", "生成问询单", ""),
    ("followup", "/followup", "新版复核", ""),
)


def _workspace_response(document, current, *, headers=None, status_code=200, links_for_step=None):
    links = []
    destinations = {}
    comparison = _comparison.get()
    if comparison:
        result_url = f"/clearance/result?comparison={comparison}"
        destinations.update(compare=result_url, inquiry=result_url + "#clearance-totals",
                            followup=result_url + "#clearance-totals")
        for action in ("/followup/request", "/followup", "/diff"):
            document = document.replace(f'action="{action}"', f'action="{action}?comparison={comparison}"')
    destinations.update(links_for_step or {})
    for step, href, label, detail in WORKSPACE_STEPS:
        active = ' aria-current="page"' if step == current else ""
        href = destinations.get(step, href)
        if step == "compare" and href != "/clearance/demo":
            detail = ""
        caption = f"<small>{detail}</small>" if detail else ""
        links.append(f'<a href="{href}"{active}>{label}{caption}</a>')
    diff_active = ' aria-current="page"' if current == "diff" else ""
    audit_active = ' aria-current="page"' if current == "audit" else ""
    chrome = f"""
      <a class="work-skip" href="#workspace-content">跳到主要内容</a>
      <header class="work-top no-print">
        <a href="/" class="work-brand"><span aria-hidden="true">装</span>装明白</a>
        <a href="/">返回首页 <span aria-hidden="true">↗</span></a>
      </header>
      <div class="work-shell">
        <aside class="work-rail no-print">
          <nav aria-label="报价核对流程">{"".join(links)}</nav>
          <nav class="work-extra" aria-label="其他工作台功能">
            <a href="/diff"{diff_active}>两版差额</a>
            <a href="/upload"{audit_active}>详细审计与导出</a>
          </nav>
        </aside>
        <div class="work-content" id="workspace-content" tabindex="-1">
    """
    css = '<script defer src="/assets/upload.js"></script><link rel="stylesheet" href="/assets/theme.css"><link rel="stylesheet" href="/assets/workspace.css">'
    document = document.replace("</head>", css + "</head>", 1)
    document = document.replace("<body>", '<body class="workspace">' + chrome, 1)
    document = document.replace("</body>", "</div></div></body>", 1)
    return HTMLResponse(document, headers=headers, status_code=status_code)


def _workspace_page(body, current, **options):
    head = PAGE.split("<body>", 1)[0].replace("__CSS__", CSS)
    return _workspace_response(f"{head}<body>{body}</body></html>", current, **options)


def _err(title: str, detail: str, code: int = 400, *, workspace=None, retry=None) -> HTMLResponse:
    back_path = retry or dict((step, path) for step, path, _, _ in WORKSPACE_STEPS).get(workspace, "/upload")
    demo_path = "/clearance/demo" if workspace else "/demo"
    document = (ERR.replace("__CSS__", CSS).replace("__BACK__", back_path).replace("__DEMO__", demo_path)
                .replace("__TITLE__", title).replace("__DETAIL__", detail))
    if workspace:
        return _workspace_response(document, workspace, status_code=code)
    return HTMLResponse(document, status_code=code)


def _load_rules():
    onto = pipeline.Ontology(os.path.join(pipeline.DATA, "ontology_v0.json"))
    with open(os.path.join(pipeline.DATA, "templates_v0.json"), encoding="utf-8") as f:
        templates = json.load(f)
    with open(os.path.join(pipeline.DATA, "rules_v0.json"), encoding="utf-8") as f:
        rules = json.load(f)
    # 漏项判定的第二路证据（复合行文本证据词）。缺文件时引擎仍可跑，只是回到纯概念对齐。
    cover = os.path.join(pipeline.DATA, "coverage_v0.json")
    coverage = None
    if os.path.exists(cover):
        with open(cover, encoding="utf-8") as f:
            coverage = json.load(f)
    return onto, templates, rules, coverage


def _gate_banner(quotes, res, onto, templates, rules, coverage, template_key, scope):
    """把交付门结论放在报告最上面——之前它只活在 CLI 与测试里。

    工作流梳理发现一个真断点：`report_gate` 在 main.py 里零引用，
    Web 的 12 条判定路由全都「算出结论就直接出报告」。
    也就是说评委在页面上点开的那份报告，从来没问过自己「能不能交出去」。

    这里不阻断 Web（演示环境仍需能看），但把三档判定明明白白写在最顶上：
    block 时直接写「此报告不应交付给业主」。**不阻断 ≠ 不告知**。
    """
    def replay(label):
        def _run():
            return pipeline.audit(quotes, onto, templates, rules, coverage,
                                  template_key=template_key, scope=scope)[label]
        return _run

    marks = {"pass": ("可交付", "#1B5E20", "#E8F5E9", "#2E7D32"),
             "needs_fix": ("需修正", "#7A4B00", "#FFF8E1", "#B26A00"),
             "block": ("禁止交付", "#8E1B1B", "#FFEBEE", "#C62828")}
    cards = []
    for q in quotes:
        r = res.get(q["label"]) or {}
        try:
            g = report_gate.check(q, r, replay=replay(q["label"]))
        except Exception as e:  # noqa: BLE001
            cards.append('<div style="padding:8px 12px;background:#FFF8E1;color:#7A4B00;'
                         'font-size:13px">交付门本次未运行（%s）；这不代表通过。</div>'
                         % html_mod.escape(type(e).__name__))
            continue
        word, fg, bg, bd = marks.get(g["verdict"], marks["needs_fix"])
        failed = [c for c in g["checks"] if not c["ok"] and c.get("level") not in (None, "skip")]
        detail = "、".join("%s %s" % (c["id"], c["name"]) for c in failed[:4]) or "7 项检查全部通过"
        warn = ("<b>此报告不应交付给业主</b>；" if g["verdict"] == "block" else "")
        cards.append(
            '<div style="margin:10px 24px 0;padding:9px 14px;border-left:4px solid %s;'
            'background:%s;color:%s;font-size:13px;line-height:1.6">'
            '<b>交付门 · %s</b>｜%s %s'
            '<span style="opacity:.75">（D1–D7；失败项：%s）</span></div>'
            % (bd, bg, fg, html_mod.escape(q["label"]), word, warn, html_mod.escape(detail)))
    return "".join(cards)


def _audit(paths, template_key="old_house", scope="full"):
    """paths: [(label, quote_path)] -> (html, res, quotes)"""
    onto, templates, rules, coverage = _load_rules()
    # 解析之前先守门：合同/无关文档连解析都不该开始。否则用户看到的是
    # 「没找到『项目名称』列」这种内部字段名，而不是「这不是报价单」。
    for lb, p in paths:
        if os.path.splitext(p)[1].lower() == ".xlsx":
            continue
        ok_f, info_f = doc_gate.gate_file(p, lb)
        if not ok_f:
            raise WrongDocTypeError(info_f["message"])
    quotes = []
    for lb, p in paths:
        if os.path.splitext(p)[1].lower() == ".xlsx":
            quotes.append(clearance_mod.load_structured_quote(p, lb, onto))
            continue
        q = pipeline.build_line_index(pipeline.load_quote(p, lb), onto)
        if not q["rows"]:
            raise EmptyRowsError("《%s》没有解析到任何行项，请检查表头是否为 "
                                 "项目名称/规格工艺/单位/数量/单价/合价。" % q["label"])
        # 上传守门：先确认这是报价单，再允许审计（对标 RenoPit 的 classify_document，
        # 但我们给命中词/列结构证据，且判定为合同或无关文档时直接拒绝）。
        # 用原始文件名做提示，别把临时文件路径暴露给用户
        ok, info = doc_gate.gate(q["rows"], q.get("label") or q.get("file") or "")
        if not ok:
            raise WrongDocTypeError(info["message"])
        q["doc_gate"] = info
        quotes.append(q)
    res = pipeline.audit(quotes, onto, templates, rules, coverage,
                         template_key=template_key, scope=scope)
    html = pipeline.build_html(quotes, res)
    if "<body>" in html:
        banner = _gate_banner(quotes, res, onto, templates, rules, coverage,
                              template_key, scope)
        html = html.replace("<body>", "<body>" + NAV + banner, 1)
    return html, res, quotes


def _xlsx_response(paths, template_key, scope, name="zhuangmingbai_audit.xlsx"):
    _, res, quotes = _audit(paths, template_key=template_key, scope=scope)
    fd, tmp = tempfile.mkstemp(suffix=".xlsx")
    os.close(fd)
    try:
        from datetime import datetime
        xlsx_mod.export_audit(tmp, quotes, res, meta={
            "time": datetime.now().astimezone().isoformat(timespec="seconds"),
            "fingerprint": _fingerprint(res),
        })
        data = open(tmp, "rb").read()
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return Response(content=data,
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="%s"' % name})


def _pdf_response(paths, template_key, scope, source, name="zhuangmingbai_report.pdf"):
    """服务端生成可分享 PDF；reportlab 缺失时明确报错，不静默降级。"""
    if not report_pdf.available():
        return _err("PDF 导出不可用", "需要安装 reportlab（pip install reportlab）；"
                    "也可使用报告页的「打印 / 另存 PDF」。", 503)
    _, res, quotes = _audit(paths, template_key=template_key, scope=scope)
    fd, tmp = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    try:
        report_pdf.export_pdf(tmp, quotes, res, source=source,
                              fingerprint=_fingerprint(res))
        data = open(tmp, "rb").read()
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return Response(content=data, media_type="application/pdf",
                    headers={"Content-Disposition": 'attachment; filename="%s"' % name})


def _bundle_response(csv_path, label, name, template_key="old_house", scope="full"):
    """生成离线可复算审计包（只读附带已有账本快照与 Merkle 证明，不写仓库文件）。"""
    fd, tmp = tempfile.mkstemp(suffix=".zmb.zip")
    os.close(fd)
    try:
        AR.package_bundle(
            csv_path, label, tmp,
            template=template_key, scope=scope,
            write_ledger=False, attach_readonly_ledger=True,
        )
        with open(tmp, "rb") as f:
            data = f.read()
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return Response(content=data, media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="%s"' % name})


def _ledger_status(include_entries=False):
    lp = os.path.join(pipeline.DATA, "ledger.jsonl")
    ap = os.path.join(pipeline.DATA, "ledger_anchor.json")
    if not os.path.isfile(lp):
        return {"entries": 0, "chain_ok": False, "anchor_ok": False, "merkle_root": None}
    entries = ledger_mod.load(lp)
    chain_ok, chain_errs = ledger_mod.verify(entries)
    anchor = None
    if os.path.isfile(ap):
        with open(ap, encoding="utf-8") as f:
            anchor = json.load(f)
    anchor_ok, anchor_errs = ledger_mod.check_anchor(entries, anchor)
    root = merkle_mod.root_hex([e["hash"] for e in entries]) if entries else None
    merkle_ok = bool(anchor and root and anchor.get("merkle_root") == root)
    out = {
        "entries": len(entries),
        "chain_ok": chain_ok,
        "anchor_ok": anchor_ok,
        "merkle_ok": merkle_ok,
        "merkle_root": root,
        "head": entries[-1]["hash"] if entries else None,
        "git_commit": (anchor or {}).get("git_commit"),
        "errors": (chain_errs + anchor_errs)[:5],
    }
    if include_entries:
        out["items"] = entries
        out["anchor"] = anchor
    return out


def _label_from_name(name: str) -> str:
    stem = os.path.splitext(os.path.basename(name or ""))[0].strip()
    return stem[:24] or "未命名报价"


# ---------------------------------------------------------------- 云原生落地
def _client_ip(request):
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return xff or (request.client.host if request.client else "unknown")


def _rate_ok(request, bucket="audit"):
    """按 IP 限流。默认 60 次/分钟，可用 RATE_LIMIT 调整；返回 (ok, remaining)。"""
    if os.environ.get("RATE_LIMIT", "1") == "0":
        return True, 999
    try:
        limit = int(os.environ.get("RATE_LIMIT", "60"))
    except ValueError:
        limit = 60
    ok, remain, _ = cache_mod.get_cache().rate_limit(bucket + ":" + _client_ip(request),
                                                     limit=limit, window=60)
    return ok, remain


def _fingerprint(res):
    try:
        return pipeline._report_fingerprint(res)  # noqa: SLF001（报告指纹是引擎公开契约）
    except Exception:  # noqa: BLE001
        return ""


def _quality(quotes, res):
    """报告自带的质量门：对齐率 / 算术 / 模板 / 对账 / 指纹。"""
    rows = sum(len(q.get("rows") or []) for q in quotes)
    aligned = sum(1 for q in quotes for r in (q.get("rows") or []) if r.get("cid"))
    arith_rows = 0
    arith_bad = 0
    for q in quotes:
        for r in (q.get("rows") or []):
            difference = pipeline.line_arithmetic_difference(r)
            if difference is not None:
                arith_rows += 1
                if abs(difference) > 1:
                    arith_bad += 1
    recon = []
    recon_exact = []
    for q in quotes:
        rec = q.get("recon") or {}
        if rec.get("grand"):
            recon.append({"label": q["label"], "grand": rec["grand"]["amount"],
                          "diff": rec.get("diff"), "ok": rec.get("ok")})
            detail = money.sum2([r["amount"] for r in (q.get("rows") or [])])
            fees = money.sum2([f["amount"] for f in (rec.get("fees") or [])])
            discounts = money.sum2([row["amount"] for row in rec.get("discounts", [])])
            diff = money.diff2(rec["grand"]["amount"], detail + fees + discounts)
            recon_exact.append({"label": q["label"], "diff": str(diff),
                                "ok": diff == money.d("0")})
    rate = round(aligned / rows, 3) if rows else 0.0
    ok = bool(rows) and rate >= 0.6 and arith_bad == 0 and all(item["ok"] for item in recon)
    return {
        "rows": rows, "aligned": aligned, "align_rate": rate,
        "arith_rows": arith_rows, "arith_bad": arith_bad,
        "missing": sum(len((res.get(q["label"]) or {}).get("missing") or []) for q in quotes),
        "duplicates": sum(len((res.get(q["label"]) or {}).get("duplicates") or []) for q in quotes),
        "risks": sum(len((res.get(q["label"]) or {}).get("risks") or []) for q in quotes),
        "recon": recon, "recon_exact": recon_exact,
        "gate": "pass" if ok else "review",
        "fingerprint": _fingerprint(res),
    }


def _quality_html(q):
    if not q:
        return ""
    ok = q.get("gate") == "pass"
    badge = "可复核" if ok else "需复核"
    color = "#0A7C42" if ok else "#B33A2B"
    recon = ""
    if q.get("recon"):
        d = q["recon"][0]
        recon = " ｜ 对账 %s，差 %s" % (fmt_money(d.get("grand")), fmt_money(d.get("diff")))
    exact = ""
    if q.get("recon_exact"):
        parts = []
        for x in q["recon_exact"][:3]:
            parts.append("%s %s" % (html_mod.escape(str(x.get("label") or "")), "对平" if x.get("ok") else "差 " + str(x.get("diff"))))
        exact = " ｜ 分位对账 " + "；".join(parts)
    return ('<div class="qgate" style="max-width:1040px;margin:22px auto;padding:14px 20px;'
            'border:1px solid #E4E2DC;border-left:4px solid %s;background:#fff;font-size:13px;'
            'color:#56606C;line-height:1.8">'
            '<b style="color:%s">质量门 · %s</b> ｜ 对齐 <b>%d/%d</b>（%.1f%%）'
            ' ｜ 算术 <b>%d</b> 行，%s'
            ' ｜ 漏项 <b>%d</b> ・ 重复 <b>%d</b> ・ 风险 <b>%d</b>%s%s'
            ' ｜ 指纹 <code>%s</code></div>') % (
        color, color, badge, q["aligned"], q["rows"], q["align_rate"] * 100,
        q["arith_rows"], ("0 不符" if q["arith_bad"] == 0 else "<b style='color:#B33A2B'>%d 不符</b>" % q["arith_bad"]),
        q["missing"], q["duplicates"], q["risks"], recon, exact, q["fingerprint"])


def _persist(quotes, res, source="upload", docs=None):
    """把摘要写进 RDS/SQLite。失败不阻断报告——演示不能因为库挂了而白屏。"""
    try:
        payload = {"owner": _owner.get(), "quality": _quality(quotes, res), "documents": [
            {"label": q["label"], "total": q.get("total"),
             "missing": [{"cid": m.get("cid"), "name": m.get("name") or m.get("concept"),
                          "amount": m.get("ref_amount"), "tier": m.get("tier")}
                         for m in (res.get(q["label"]) or {}).get("missing", [])],
             "duplicates": [{"cid": d.get("cid"), "name": d.get("name") or d.get("concept"),
                             "amount": d.get("amount"), "tier": d.get("tier")}
                            for d in (res.get(q["label"]) or {}).get("duplicates", [])],
             }
            for q in quotes]}
        record = {
            "source": source,
            "template_key": (res.get(quotes[0]["label"]) or {}).get("template_key"),
            "scope": (res.get(quotes[0]["label"]) or {}).get("scope"),
            "doc_count": len(quotes),
            "docs": docs or [q["label"] for q in quotes],
            "total": sum(float(q.get("total") or 0) for q in quotes),
            "missing_cost": sum(float((res.get(q["label"]) or {}).get("missing_cost") or 0)
                                for q in quotes),
            "duplicate_cut": sum(float((res.get(q["label"]) or {}).get("duplicate_cut") or 0)
                                 for q in quotes),
            "effective": sum(float((res.get(q["label"]) or {}).get("effective") or 0)
                             for q in quotes),
            "fingerprint": _fingerprint(res),
            "payload": payload,
        }
        return store_mod.get_store().save_audit(record)
    except Exception:  # noqa: BLE001
        return None


def _decorate(html, quotes, res, audit_id=None, source="upload",
              xlsx_url=None, pdf_url=None, bundle_url=None):
    """在报告尾部加「解读」（MaaS 或模板）与审计编号。"""
    qgate = _quality_html(_quality(quotes, res))
    try:
        facts = llm_mod.build_facts(quotes, res)
        ai = llm_mod.get_client().explain(facts, cache=cache_mod.get_cache())
        section = qgate + llm_mod.render_html(ai)
    except Exception as e:  # noqa: BLE001
        section = ('<div class="ai-note"><h2>解读</h2><p class="note">解读生成失败：%s</p></div>'
                   % e)
    aid = audit_id or "未入库"
    fb = ""
    if audit_id:
        fb = ('<div class="wrap no-print" style="padding-top:0"><div class="card">'
              '<h2>这份报告有用吗？</h2>'
              '<p class="note">真实用户的反馈会进入试点记录；不会展示给报价方。'
              '请勿填写姓名/电话。</p>'
              '<form method="post" action="/feedback">'
              '<input type="hidden" name="audit_id" value="%s">'
              '<label>你是 <select name="role">'
              '<option value="owner">业主</option><option value="family">业主家属</option>'
              '<option value="reviewer">监理/从业者</option><option value="other">其他</option>'
              '</select></label>'
              '<label><input type="radio" name="useful" value="1" checked> 有用</label>'
              '<label><input type="radio" name="useful" value="0"> 没用</label>'
              '<div><textarea name="note" rows="2" style="width:100%%;margin-top:8px" '
              'placeholder="哪一条最有用？哪一条看不懂？"></textarea></div>'
              '<button class="btn" type="submit">提交反馈</button>'
              '</form></div></div>') % aid
    xl = ('' if not xlsx_url else
          '<a class="btn ghost no-print" href="%s" style="margin-top:10px">下载 Excel</a> '
          % html_mod.escape(xlsx_url))
    xl += ('' if not pdf_url else
           '<a class="btn ghost no-print" href="%s" style="margin-top:10px">下载 PDF</a> '
           % html_mod.escape(pdf_url))
    xl += ('' if not bundle_url else
           '<a class="btn ghost no-print" href="%s" style="margin-top:10px">下载离线审计包 (.zmb.zip)</a> '
           % html_mod.escape(bundle_url))
    footer = ('<div class="wrap" style="padding-top:0"><p class="note">审计编号 %s ｜ 来源 %s ｜ '
              '<a href="/history">历史记录</a> ｜ 数据仅用于本次核对，不用于训练</p>'
              '%s<button class="btn no-print" onclick="window.print()" style="margin-top:10px">'
              '打印 / 另存 PDF</button></div>' % (aid, source, xl))
    if "</body>" in html:
        html = html.replace("</body>", section + fb + footer + "</body>", 1)
    return html


def _rows_csv_text(rows):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=perception.COLUMNS)
    w.writeheader()
    for r in rows:
        w.writerow({**{k: r.get(k) for k in perception.COLUMNS}, "单价": r.get("price_range", r.get("单价"))})
    return buf.getvalue()


def _vision_draft_page(rows, report, csv_text, filename, template_key, scope):
    tr = []
    for r in rows:
        flags = r.get("_flags") or []
        cls = ' class="warn"' if flags else ""
        tr.append("<tr%s><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                  "<td>%s</td><td>%s</td></tr>" % (
                      cls, html_mod.escape(str(r.get("序号") or "")),
                      html_mod.escape(str(r.get("项目名称") or "")),
                      html_mod.escape(str(r.get("单位") or "")),
                      html_mod.escape(str(r.get("数量") if r.get("数量") is not None else "")),
                      html_mod.escape(str(r.get("单价") if r.get("单价") is not None else "")),
                      html_mod.escape(str(r.get("合价") if r.get("合价") is not None else "")),
                      "".join('<span class="flag">%s</span>' % html_mod.escape(f) for f in flags)))
    body = """
<h1>识别草稿：先校对，再审计</h1>
<p class="lead">本地 OCR 只负责「看见」。以下 <b>%d</b> 行里，critic 通过 <b>%d</b> 行、
需核对 <b>%d</b> 行（%.0f%%）。<b>直接拿草稿去判漏项会误报</b>，所以这里停下来，
请你改完下面的 CSV 再点审计。</p>
<div class="card" style="margin:22px 0">
  <h2>这一次识别看到了什么</h2>
  <table class="draft"><tr><th>序号</th><th>项目</th><th>单位</th><th>数量</th>
  <th>单价</th><th>合价</th><th>critic</th></tr>%s</table>
</div>
<form method="post" action="/vision/audit">
  <input type="hidden" name="template_key" value="%s">
  <input type="hidden" name="scope" value="%s">
  <input type="hidden" name="filename" value="%s">
  <label style="display:block;margin:18px 0 8px">识别 CSV（可直接改；改完再审计）</label>
  <textarea class="csv" name="csv_text">%s</textarea>
  <button class="btn" type="submit">我核对完了，开始审计</button>
  <p class="note">建议至少确认：项目名称有没有错字、单位/数量/单价/合价是否对得上。
  量价不符的行会在报告里变成算术风险，不会静默通过。</p>
</form>
""" % (report.get("rows") or 0, report.get("accepted") or 0, report.get("review") or 0,
       (report.get("review_ratio") or 0) * 100, "".join(tr),
       html_mod.escape(template_key), html_mod.escape(scope), html_mod.escape(filename),
       html_mod.escape(csv_text))
    return _sub_page(body)


@app.post("/vision/audit", response_class=HTMLResponse)
async def vision_audit(request: Request, csv_text: str = Form(default=""),
                       template_key: str = Form(default="old_house"),
                       scope: str = Form(default="full"),
                       filename: str = Form(default="vision_draft")):
    ok, _ = _rate_ok(request, "vision")
    if not ok:
        return _err("请求过于频繁", "每个来源每分钟最多 60 次审计。", 429)
    if not (csv_text or "").strip():
        return _err("没有 CSV", "校对后的 CSV 是空的。", 400)
    tmp = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8-sig")
    try:
        tmp.write(csv_text)
        tmp.close()
        html, res, quotes = _audit([(_label_from_name(filename), tmp.name)],
                                   template_key=template_key, scope=scope)
        aid = _persist(quotes, res, source="vision_reviewed", docs=[filename])
        html = _decorate(html, quotes, res, aid, "本地 OCR + 人工校对")
    except WrongDocTypeError as e:
        return _err("文档类型不符", str(e), 400)
    except money.QuoteNumberError as e:
        return _err("量价需要核对", html_mod.escape(str(e)), 400)
    except pipeline.HeaderMismatchError as e:
        return _err("表头不符", "%s 请确认为带「项目名称/数量/单价/合价」列的报价表。" % e, 400)
    except EmptyRowsError as e:
        return _err("没有解析到行项", str(e), 400)
    except Exception as e:  # noqa: BLE001
        return _err("审计失败", str(e), 500)
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
    return HTMLResponse(html)


@app.post("/feedback", response_class=HTMLResponse)
async def feedback(request: Request, audit_id: str = Form(default=""),
                   role: str = Form(default="owner"), useful: str = Form(default="1"),
                   note: str = Form(default="")):
    ok, _ = _rate_ok(request, "feedback")
    if not ok:
        return _err("请求过于频繁", "请稍后再试。", 429)
    if not audit_id:
        return _err("缺少审计编号", "反馈必须关联一次审计。", 400)
    if not _owned_audit(audit_id):
        return _err("没有这条记录", "请从当前浏览器的审计历史打开报告。", 404)
    store_mod.get_store().save_feedback(audit_id, role=role, useful=(useful == "1"), note=note)
    return _sub_page("""
<h1>谢谢，反馈已记录</h1>
<p class="lead">这条反馈会进入试点记录，用来改报告，不用来训练模型。</p>
<p><a href="/report/%s">回到这次审计</a>　·　<a href="/history">看历史</a></p>
""" % html_mod.escape(audit_id))


@app.get("/", response_class=HTMLResponse)
def index():
    return FileResponse(os.path.join(WEB_DIR, "landing", "index.html"), media_type="text/html")


@app.get("/upload", response_class=HTMLResponse)
def audit_upload_page():
    return _workspace_response(PAGE.replace("__CSS__", CSS).replace("__BODY__", ""), "audit")


@app.get("/health")
def health():
    store = store_mod.get_store()
    cch = cache_mod.get_cache()
    ok = store.health().get("status") == "ok"
    return JSONResponse({
        "status": "ok" if ok else "degraded",
        "service": "zhuangmingbai-audit",
        "version": app.version,
        "db": store.health(),
        "cache": cch.health(),
        "llm": {"enabled": llm_mod.get_client().available(),
                "model": llm_mod.get_client().model if llm_mod.get_client().available() else None},
        "vision": (lambda a: {"available": a[0], "detail": a[1]})(vision_ocr.available()),
        "ledger": _ledger_status(include_entries=False),
        "time": __import__("datetime").datetime.now().astimezone().isoformat(timespec="seconds"),
    })


@app.get("/samples/{name}")
def sample(name: str):
    safe = os.path.basename(name)
    path = os.path.join(pipeline.DATA, "samples", safe)
    if not safe.endswith(".csv") or not os.path.isfile(path):
        return PlainTextResponse("not found", status_code=404)
    with open(path, encoding="utf-8-sig") as f:
        return PlainTextResponse(f.read(), media_type="text/csv; charset=utf-8")


@app.get("/demo", response_class=HTMLResponse)
def demo():
    paths = [(lb, os.path.join(pipeline.DATA, "samples", fn)) for lb, fn in SAMPLES]
    try:
        html, res, quotes = _audit(paths)
        aid = _persist(quotes, res, source="demo")
        html = _decorate(html, quotes, res, aid, "合成样例", xlsx_url="/demo.xlsx",
                         pdf_url="/demo.pdf", bundle_url="/demo.bundle.zip")
    except WrongDocTypeError as e:
        return _err("文档类型不符", str(e), 400)
    except money.QuoteNumberError as e:
        return _err("量价需要核对", html_mod.escape(str(e)), 400)
    except pipeline.HeaderMismatchError as e:
        return _err("表头不符", "%s 请确认为带「项目名称/数量/单价/合价」列的报价表。" % e, 400)
    except EmptyRowsError as e:
        return _err("样例数据异常", str(e), 400)
    except Exception as e:  # noqa: BLE001
        return _err("样例跑失败", str(e), 500)
    return HTMLResponse(html)


@app.get("/real", response_class=HTMLResponse)
def real():
    """一份真实业主报价单（127 行，54,936 元，来源见 data/real/README）。"""
    path = os.path.join(pipeline.DATA, "real", "sh_zhuoguan_halfpack.csv")
    if not os.path.isfile(path):
        return _err("真实单据缺失", "仓库内未找到 data/real/sh_zhuoguan_halfpack.csv。", 404)
    try:
        html, res, quotes = _audit([("上海卓观 · 两房半包（真实单据）", path)])
        aid = _persist(quotes, res, source="real")
        html = _decorate(html, quotes, res, aid, "真实单据", xlsx_url="/real.xlsx",
                         pdf_url="/real.pdf", bundle_url="/real.bundle.zip")
    except Exception as e:  # noqa: BLE001
        return _err("真实单据跑失败", str(e), 500)
    return HTMLResponse(html)




@app.get("/demo.xlsx")
def demo_xlsx():
    paths = [(lb, os.path.join(pipeline.DATA, "samples", fn)) for lb, fn in SAMPLES]
    return _xlsx_response(paths, "old_house", "full", "zhuangmingbai_demo.xlsx")


@app.get("/real.xlsx")
def real_xlsx():
    path = os.path.join(pipeline.DATA, "real", "sh_zhuoguan_halfpack.csv")
    if not os.path.isfile(path):
        return _err("真实单据缺失", "仓库内未找到真实单据。", 404)
    return _xlsx_response([("上海卓观 · 两房半包（真实单据）", path)],
                          "old_house", "full", "zhuangmingbai_real.xlsx")


@app.get("/demo.pdf")
def demo_pdf():
    paths = [(lb, os.path.join(pipeline.DATA, "samples", fn)) for lb, fn in SAMPLES]
    return _pdf_response(paths, "old_house", "full", "合成样例", "zhuangmingbai_demo.pdf")


@app.get("/real.pdf")
def real_pdf():
    path = os.path.join(pipeline.DATA, "real", "sh_zhuoguan_halfpack.csv")
    if not os.path.isfile(path):
        return _err("真实单据缺失", "仓库内未找到真实单据。", 404)
    return _pdf_response([("上海卓观 · 两房半包（真实单据）", path)],
                         "old_house", "full", "真实单据", "zhuangmingbai_real.pdf")


@app.get("/demo.bundle.zip")
def demo_bundle():
    """导出 B 公司样例的可离线复算审计包（含 input / standards / src / verify.py）。"""
    path = os.path.join(pipeline.DATA, "samples", "company_b.csv")
    if not os.path.isfile(path):
        return _err("样例缺失", "未找到 company_b.csv。", 404)
    return _bundle_response(path, "B 公司（低价引流型）", "zhuangmingbai_demo_b.zmb.zip")


@app.get("/real.bundle.zip")
def real_bundle():
    """导出真实单据的可离线复算审计包（附哈希链账本快照与 RFC 6962 Merkle 包含证明）。"""
    path = os.path.join(pipeline.DATA, "real", "sh_zhuoguan_halfpack.csv")
    if not os.path.isfile(path):
        return _err("真实单据缺失", "仓库内未找到真实单据。", 404)
    return _bundle_response(path, "sh_zhuoguan_halfpack", "sh_zhuoguan_audit.zmb.zip")


@app.get("/api/ledger")
def api_ledger():
    return JSONResponse(_ledger_status(include_entries=True))


@app.get("/ledger", response_class=HTMLResponse)
def ledger_page():
    """可信账本与 Merkle 包含证明：把不可篡改证据直接展示给评委。"""
    st = _ledger_status(include_entries=True)
    ok_all = bool(st.get("chain_ok") and st.get("anchor_ok") and st.get("merkle_ok"))
    badge_color = "#0A7C42" if ok_all else "#B33A2B"
    badge_text = "链内自洽 · 锚点一致 · Merkle 根一致" if ok_all else "账本校验异常"
    rows = []
    for e in st.get("items") or []:
        pl = e.get("payload") or {}
        rows.append(
            "<tr><td>#%d</td><td>%s</td><td><code>%s</code></td>"
            "<td><code>%s…</code></td><td><code>%s…</code></td></tr>" % (
                int(e.get("seq") or 0),
                html_mod.escape(str(pl.get("label") or "")),
                html_mod.escape(str(pl.get("result_digest") or "")),
                html_mod.escape(str(e.get("prev") or "")[:12]),
                html_mod.escape(str(e.get("hash") or "")[:16]),
            )
        )
    body = """
<h1>可信审计账本（哈希链 + Merkle 包含证明）</h1>
<p class="lead">每份真实单据审计记录串成不可改的哈希链（<code>prev</code> 指向前一条），并用 RFC 6962 Merkle 树生成 32 字节公开根锚点；
下载审计包后本地运行 <code>python3 verify.py</code> 即可完成三层离线复算。</p>
<div class="qgate" style="border:1px solid #E4E2DC;border-left:4px solid %s;padding:12px 16px;margin:14px 0;font-size:13px;color:#56606C">
  <b style="color:%s">%s</b> ｜ 记录 <b>%d</b> 条 ｜ 锚点链头 <code>%s</code> ｜ Merkle Root <code>%s</code>
</div>
<table class="s">
  <tr><th>序号</th><th>单据</th><th>判定指纹</th><th>前驱 prev</th><th>条目哈希</th></tr>
  %s
</table>
<p style="margin-top:20px">
  <a class="btn" href="/real.bundle.zip">下载真实单据审计包（含 Merkle 证明）</a>
  <a class="btn ghost" href="/demo.bundle.zip">下载样例审计包</a>
</p>
<p class="note">离线复算：解压审计包后执行 <code>python3 verify.py</code>；链级与包级 12 招防篡改攻击自测命令：<code>python3 eval/ledger_chain.py --json</code>。</p>
""" % (
        badge_color, badge_color, badge_text,
        int(st.get("entries") or 0),
        html_mod.escape(str(st.get("head") or "")[:16] + "…"),
        html_mod.escape(str(st.get("merkle_root") or "")[:24] + "…"),
        "".join(rows) or "<tr><td colspan=5>暂无账本记录</td></tr>",
    )
    return _sub_page(body)


@app.post("/audit.xlsx")
async def audit_xlsx(request: Request, files: List[UploadFile] = File(default=None),
                     template_key: str = Form(default="old_house"),
                     scope: str = Form(default="full")):
    ok, _ = _rate_ok(request, "xlsx")
    if not ok:
        return _err("请求过于频繁", "每个来源每分钟最多 60 次导出。", 429)
    try:
        return await _read_audit_uploads(files, template_key, scope, _xlsx_response)
    except QuoteUploadError as e:
        return _quote_upload_error(e)
    except Exception:
        logger.exception("Audit workbook export failed")
        return _err("导出失败", "暂时无法生成工作簿，请重新上传报价单。", 500)


@app.get("/inquiry", response_class=HTMLResponse)
def inquiry_page():
    """把真实单据的审计结论渲染成「可以直接发给报价方」的逐条问询。

    为什么要单独一屏：审计报告是给业主看的结论，问询单是给业主**拿去用**的动作。
    绝大多数人拿到结论后不知道第一句该说什么，这一屏就是那第一句。
    """
    path = os.path.join(pipeline.DATA, "real", "sh_zhuoguan_halfpack.csv")
    if not os.path.isfile(path):
        return _err("真实单据缺失", "仓库内未找到 data/real/sh_zhuoguan_halfpack.csv。", 404)
    try:
        onto, templates, rules, coverage = _load_rules()
        q = pipeline.build_line_index(pipeline.load_quote(path, "上海卓观 · 两房半包（真实单据）"), onto)
        res = pipeline.audit([q], onto, templates, rules, coverage,
                             template_key="old_house")[q["label"]]
        html = inquiry_mod.to_html(inquiry_mod.build(q, res))
    except Exception as e:  # noqa: BLE001
        return _err("问询单生成失败", str(e), 500)
    return _workspace_response(html, "inquiry")


@app.get("/inquiry/demo", response_class=HTMLResponse)
def inquiry_demo():
    """三份样例的对照版问询单：把「贵司按根、别家按米」写进问句里。

    单份单据的问询单（/inquiry）只能问事实——「跨单口径」要对照才存在，
    所以这一屏跑一次三份样例的审计，再给 B 公司出问询单。
    样例里正好是 B 按「根」、A/C 按「米」，业主拿这句话去问，对方只能给折算关系。
    """
    paths = [(lb, os.path.join(pipeline.DATA, "samples", fn)) for lb, fn in SAMPLES]
    try:
        onto, templates, rules, coverage = _load_rules()
        quotes = [pipeline.build_line_index(pipeline.load_quote(p, lb), onto)
                  for lb, p in paths]
        full = pipeline.audit(quotes, onto, templates, rules, coverage,
                              template_key="old_house")
        target = quotes[1]  # B 公司（低价引流型）
        html = inquiry_mod.to_html(inquiry_mod.build(
            target, full[target["label"]], cross_unit=full.get("_cross_unit")))
    except Exception as e:  # noqa: BLE001
        return _err("样例问询单生成失败", str(e), 500)
    return _workspace_response(html, "inquiry")


@app.get("/inquiry/batch", response_class=HTMLResponse)
def inquiry_batch():
    """三家对照：同一批报价里，谁缺了什么、谁重复、谁口径不同。

    单看三份问询单会得出一个假象——每家都「有问题」，看不出问题是不是同一处。
    并成一张表才看得见：三家都缺的，多半是行业常规；只有一家写的，才是差异。
    """
    paths = [(lb, os.path.join(pipeline.DATA, "samples", fn)) for lb, fn in SAMPLES]
    try:
        onto, templates, rules, coverage = _load_rules()
        quotes = [pipeline.build_line_index(pipeline.load_quote(p, lb), onto)
                  for lb, p in paths]
        res = pipeline.audit(quotes, onto, templates, rules, coverage,
                             template_key="old_house")
        data = batch_mod.compare(quotes, res)
    except Exception as e:  # noqa: BLE001
        return _err("三家对照生成失败", str(e), 500)
    return _workspace_response(batch_mod.to_html(data), "inquiry")


def _followup_form(template_key, scope, *, original_only=False, reference=""):
    action = "/followup/request" if original_only else "/followup"
    revised = "" if original_only else (
        '<label>新版报价单<input type="file" name="files" accept=".csv,.xlsx" required></label>')
    escaped_ref = html_mod.escape(reference, quote=True)
    if original_only:
        reference_field = f'<input type="hidden" name="reference" value="{escaped_ref}">' if reference else ""
    else:
        reference_field = (
            '<label>原版核对编号（可选）<input type="text" name="reference" maxlength="16" '
            f'value="{escaped_ref}" placeholder="16 位编号"></label>')
    button = "生成原版问询单" if original_only else "核对新版"
    old = "老房翻新" if template_key == "old_house" else "新房毛坯"
    other_old = "new_house" if template_key == "old_house" else "old_house"
    other_old_label = "新房毛坯" if template_key == "old_house" else "老房翻新"
    templates = ((template_key, old), (other_old, other_old_label))
    ranges = (("full", "全包 / 含主材"), ("base", "基础施工 / 不含主材"))

    def options(pairs, selected):
        return "".join(f'<option value="{key}"{" selected" if key == selected else ""}>{label}</option>'
                       for key, label in pairs)

    return f"""
    <form class="followup-form no-print" action="{action}" method="post" enctype="multipart/form-data">
      <label>原版报价单<input type="file" name="files" accept=".csv,.xlsx" required></label>
      {revised}
      <label>户型模板<select name="template_key">{options(templates, template_key)}</select></label>
      <label>报价范围<select name="scope">{options(ranges, scope)}</select></label>
      {reference_field}
      <button type="submit">{button}</button>
    </form>
    """


class QuoteUploadError(ValueError):
    def __init__(self, title, detail):
        super().__init__(detail)
        self.title = title


def _quote_upload_context(template_key, scope):
    if template_key not in ("old_house", "new_house"):
        raise QuoteUploadError("模板不合法", "请选择老房翻新或新房毛坯。")
    if scope not in ("full", "base"):
        raise QuoteUploadError("报价范围不合法", "请选择全包或基础施工。")


def _quote_upload_error(error, current="audit", retry=None):
    return _err(error.title, html_mod.escape(str(error)), workspace=current, retry=retry)


def _verify_quote_reference(actual, supplied):
    supplied = supplied.strip().lower()
    if supplied and supplied != actual:
        raise QuoteUploadError("原版核对编号不符", "请核对原版报价单、户型模板和报价范围。")


def _audit_followup_inputs(paths, labels, template_key, scope):
    onto, templates, rules, coverage = _load_rules()
    out = []
    for path, label in zip(paths, labels, strict=True):
        quote = clearance_mod.load_structured_quote(path, label, onto)
        report = pipeline.audit([quote], onto, templates, rules, coverage, template_key=template_key, scope=scope)
        out.append((quote, report[label]))
    return out


async def _read_followup_inputs(files, count, template_key, scope):
    _quote_upload_context(template_key, scope)
    reader = partial(_audit_followup_inputs, template_key=template_key, scope=scope)
    return await _read_quote_uploads(files, count, reader)


async def _read_audit_uploads(files, template_key, scope, reader):
    _quote_upload_context(template_key, scope)

    def read(paths, labels):
        if len(set(labels)) != len(labels):
            raise QuoteUploadError("报价名称重复", "请使用开头不同的文件名区分各份报价单。")
        return reader(list(zip(labels, paths, strict=True)), template_key, scope)

    return await _read_quote_uploads(files, MIN_FILES, read, max_count=MAX_FILES)


async def _read_quote_uploads(files, count, reader, *, max_count=None):
    uploaded_count = len(files or ())
    if max_count is not None:
        if not count <= uploaded_count <= max_count:
            raise QuoteUploadError(f"需要 {count}–{max_count} 份报价", "请选择各家公司的 CSV 或 XLSX 报价单。")
    elif uploaded_count != count:
        if count == 2:
            raise QuoteUploadError("需要两份报价", "请分别上传原版和报价方回复的新版。")
        raise QuoteUploadError("需要一份原版报价", "请选择要向该报价方问询的原版。")
    with tempfile.TemporaryDirectory(prefix="zmb_upload_") as tmp:
        paths, labels = [], []
        for i, uploaded in enumerate(files, start=1):
            label = _label_from_name(uploaded.filename or f"第{i}份报价")
            raw = await uploaded.read(MAX_BYTES + 1)
            if not raw.strip():
                raise QuoteUploadError("空文件", f"《{label}》是空文件。")
            if len(raw) > MAX_BYTES:
                raise QuoteUploadError("文件过大", f"《{label}》超过 4MB。")
            ext = os.path.splitext(uploaded.filename or "")[1].lower()
            if ext not in (".csv", ".xlsx"):
                raise QuoteUploadError("文档类型不符", "请选择 CSV 或 XLSX 报价单。")
            path = os.path.join(tmp, f"v{i}{ext}")
            with open(path, "wb") as f:
                f.write(raw)
            paths.append(path)
            labels.append(label)
        try:
            return await run_in_threadpool(reader, paths, labels)
        except QuoteUploadError:
            raise
        except (clearance_mod.InvalidQuoteDocument, WrongDocTypeError) as e:
            raise QuoteUploadError("文档类型不符", str(e)) from e
        except pipeline.HeaderMismatchError as e:
            raise QuoteUploadError("表头不符", str(e)) from e
        except EmptyRowsError as e:
            raise QuoteUploadError("没有解析到行项", str(e)) from e
        except ValueError as e:
            raise QuoteUploadError("报价单无法解析", str(e)) from e


def _followup_link(path, template_key, scope, reference=""):
    from urllib.parse import urlencode
    params = {"template_key": template_key if template_key in ("old_house", "new_house") else "old_house",
              "scope": scope if scope in ("base", "full") else "full"}
    if reference:
        params["reference"] = reference
    if _comparison.get():
        params["comparison"] = _comparison.get()
    return path + "?" + html_mod.escape(urlencode(params))


def _workflow_links(template_key, scope, reference):
    return {step: _followup_link(path, template_key, scope, reference)
            for step, path in (("inquiry", "/followup/request"), ("followup", "/followup"))}


@app.get("/followup/request", response_class=HTMLResponse)
def followup_request_page(template_key: str = "old_house", scope: str = "full", reference: str = ""):
    try:
        _quote_upload_context(template_key, scope)
    except QuoteUploadError as e:
        return _quote_upload_error(e, "inquiry", _followup_link("/followup/request", template_key, scope, reference))
    form = _followup_form(template_key, scope, original_only=True, reference=reference)
    selected = (f'<p>已选清标记录 <code>{html_mod.escape(reference)}</code>。请重新上传该报价方的原版。</p>'
                if reference else "")
    return _workspace_page(f"""
      <main class="wrap"><h1>生成报价问询单</h1>
      <p class="lead">选择一家报价方的原版。保留问询单上的核对编号，收到回复后用它校验原版与核对范围。</p>
      {selected}{form}
      <p><a href="{_followup_link('/followup', template_key, scope, reference)}">已有新版？直接复核</a></p>
      </main>""", "inquiry", links_for_step=_workflow_links(template_key, scope, reference))


@app.post("/followup/request", response_class=HTMLResponse)
async def followup_request_submit(files: List[UploadFile] = File(default=None),
                                  template_key: Annotated[str, Form()] = "old_house",
                                  scope: Annotated[str, Form()] = "full",
                                  reference: Annotated[str, Form()] = ""):
    try:
        [(quote, report)] = await _read_followup_inputs(files, 1, template_key, scope)
        inquiry = inquiry_mod.build(quote, report)
        _verify_quote_reference(inquiry["meta"]["quote_reference"], reference)
    except QuoteUploadError as e:
        return _quote_upload_error(e, "inquiry", _followup_link("/followup/request", template_key, scope, reference))
    reference = inquiry["meta"]["quote_reference"]
    url = _followup_link("/followup", template_key, scope, reference)
    actions = f'<p class="no-print">可用浏览器打印功能保存问询单。收到回复后，<a href="{url}">上传同一家新版</a>。</p>'
    return _workspace_response(inquiry_mod.to_html(inquiry, top_html=actions), "inquiry",
                               links_for_step=_workflow_links(template_key, scope, reference),
                               headers={"Cache-Control": "no-store"})


@app.get("/followup", response_class=HTMLResponse)
def followup_page(template_key: str = "old_house", scope: str = "full", reference: str = ""):
    try:
        _quote_upload_context(template_key, scope)
    except QuoteUploadError as e:
        return _quote_upload_error(e, "followup", _followup_link("/followup", template_key, scope, reference))
    form = _followup_form(template_key, scope, reference=reference)
    if reference:
        return _workspace_page(f"""
          <main class="wrap"><h1>核对新版报价</h1>
          <p class="lead">上传同一家报价方的两版，系统将按原版问询逐条复核。</p>{form}</main>
        """, "followup", links_for_step=_workflow_links(template_key, scope, reference))

    before = os.path.join(pipeline.DATA, "real", "feitai_budget.csv")
    after = os.path.join(pipeline.DATA, "samples", "feitai_change_demo.csv")
    for path in (before, after):
        if not os.path.isfile(path):
            return _err("演示数据缺失", html_mod.escape(os.path.basename(path)), 404)
    (q1, r1), (q2, r2) = _audit_followup_inputs(
        [before, after], ["翡翠台 · 原版", "翡翠台 · 模拟新版"], "old_house", "full")
    result = followup_mod.check(inquiry_mod.build(q1, r1), q2, r2, before_res=r1)
    guide = '<p class="no-print">以下结果使用真实脱敏原版和人工构造的模拟新版。</p>'
    return _workspace_response(followup_mod.to_html(result, top_html=guide + form), "followup")


@app.post("/followup", response_class=HTMLResponse)
async def followup_upload(files: List[UploadFile] = File(default=None),
                          template_key: Annotated[str, Form()] = "old_house",
                          scope: Annotated[str, Form()] = "full",
                          reference: Annotated[str, Form()] = ""):
    try:
        (q1, r1), (q2, r2) = await _read_followup_inputs(files, 2, template_key, scope)
        inquiry = inquiry_mod.build(q1, r1)
        reference = reference.strip().lower()
        _verify_quote_reference(inquiry["meta"]["quote_reference"], reference)
    except QuoteUploadError as e:
        return _quote_upload_error(e, "followup", _followup_link("/followup", template_key, scope, reference))
    result = followup_mod.check(inquiry, q2, r2, before_res=r1)
    form = _followup_form(template_key, scope, reference=reference)
    return _workspace_response(followup_mod.to_html(result, top_html=form), "followup",
                               links_for_step=_workflow_links(template_key, scope, reference),
                               headers={"Cache-Control": "no-store"})


DIFF_FORM = """<form class="followup-form no-print" method="post" action="/diff" enctype="multipart/form-data">
<p class="form-note">上传同一项目、同一报价方的原版和新版（CSV / XLSX）。</p>
<label>原版报价单<input type="file" name="files" accept=".csv,.xlsx" required></label>
<label>新版报价单<input type="file" name="files" accept=".csv,.xlsx" required></label>
<button type="submit">对比差额</button>
</form>"""


def _compare_diff_inputs(paths, labels):
    onto, _, _, _ = _load_rules()
    q1, q2 = [clearance_mod.load_structured_quote(path, label, onto)
              for path, label in zip(paths, labels, strict=True)]
    q1["file"], q2["file"] = f"原版 · {labels[0]}", f"新版 · {labels[1]}"
    return diff_mod.diff(q1, q2)


@app.get("/diff", response_class=HTMLResponse)
def diff_page():
    """两版对比：默认演示「真实单据 → 模拟变更」，也可上传两份自己比。

    为什么单独一屏：审计回答「这一份有没有问题」，业主在签约现场问的是
    「你上次报 15 万，这次怎么 17 万，多在哪」。两个问题必须分开答。
    """
    try:
        onto, _, _, _ = _load_rules()
        q1 = pipeline.build_line_index(
            pipeline.load_quote(os.path.join(pipeline.DATA, "real", "feitai_budget.csv"), "原报价"), onto)
        q2 = pipeline.build_line_index(
            pipeline.load_quote(os.path.join(pipeline.DATA, "samples", "feitai_change_demo.csv"), "变更后"), onto)
        d = diff_mod.diff(q1, q2)
    except Exception as e:  # noqa: BLE001
        return _err("对比演示生成失败", str(e), 500)
    banner = ("演示：第 2 份是第一份真实单据（翡翠台 123 行）上构造的 5 处模拟变更——"
              "补 2 项漏项、1 项涨价、1 项增量、删 1 项重复计价。不是真实结算单。")
    return _workspace_response(diff_mod.to_html(d, banner=banner, top_html=DIFF_FORM), "diff")


@app.post("/diff", response_class=HTMLResponse)
async def diff_upload(files: List[UploadFile] = File(default=None)):
    try:
        result = await _read_quote_uploads(files, 2, _compare_diff_inputs)
    except QuoteUploadError as e:
        return _quote_upload_error(e, "diff")
    return _workspace_response(diff_mod.to_html(result, top_html=DIFF_FORM), "diff",
                               headers={"Cache-Control": "no-store"})


@app.get("/perceive", response_class=HTMLResponse)
def perceive_page():
    """图片识别入口：一张单据照片 → 结构化行项 → 审计报告。"""
    has_key = bool(os.environ.get("MAAS_API_KEY"))
    has_ak = bool(os.environ.get("HW_ACCESS_KEY") and os.environ.get("HW_SECRET_KEY"))
    prov = os.environ.get("PERCEPTION_PROVIDER", "auto")
    has_vision, vision_info = vision_ocr.available()
    status = []
    status.append('<li>provider：<b>%s</b>（auto 时按 Key 选择；可设 <code>PERCEPTION_PROVIDER</code> 强制）</li>' % prov)
    status.append('<li>MaaS API Key：%s</li>' % ("已配置" if has_key else
                  '未配置 — <code>export MAAS_API_KEY=...</code>'))
    status.append('<li>华为云 AK/SK（表格识别用）：%s</li>' % ("已配置" if has_ak else
                  '未配置 — 需同时设置 <code>HW_ACCESS_KEY</code> / <code>HW_SECRET_KEY</code>'))
    status.append('<li>本地 OCR（macOS Vision）：%s</li>' % (
        "可用 — 图片不出本机，识别结果会过 critic" if has_vision else
        "不可用 — %s" % vision_info))
    html = _page("""
<h1>图片识别 → 审计</h1>
<p class="lead">上传一张报价单照片。识别只负责「看见」，判断仍走规则——两层分开，才能分开定位错误。</p>
<form method="post" action="/perceive" enctype="multipart/form-data" class="card">
  <input type="file" name="file"
         accept=".csv,.tsv,.xlsx,.xlsm,.pdf,image/jpeg,image/png" required>
  <p class="note" style="margin:6px 0 0">优先用装企给的 PDF / Excel（不需要 OCR，也不会认错字）；
  手机照片可走本地 macOS Vision（图片不出本机）或云端视觉模型。识别结果会先过 critic：
  缺字段、量价不符、低置信的行会标为「需核对」，不会被当成确定结论。</p>
  <label>模板
    <select name="template_key">
      <option value="new_house">新房毛坯（28 项）</option>
      <option value="old_house">老房翻新（39 项）</option>
    </select>
  </label>
  <label>报价范围
    <select name="scope">
      <option value="full">全包（含主材）</option>
      <option value="base">基础施工（主材另计）</option>
    </select>
  </label>
  <button class="btn" type="submit">识别并审计</button>
</form>
<h2>感知层状态</h2>
<ul class="plain">""" + "".join(status) + """</ul>
<p class="note">识别失败会<strong>明确报错</strong>，不会拿空结果往下走——空表被判成「没有漏项」是最危险的失败方式。</p>
""")
    return HTMLResponse(html)


@app.post("/perceive", response_class=HTMLResponse)
async def perceive_run(request: Request, file: UploadFile = File(default=None),
                       template_key: str = Form(default="new_house"),
                       scope: str = Form(default="full")):
    ok, _ = _rate_ok(request, "perceive")
    if not ok:
        return _err("请求过于频繁", "每个来源每分钟最多 60 次识别。请稍后再试。", 429)
    if file is None or not (file.filename or "").strip():
        return _err("没有收到文件", "请选择一张 JPG/PNG 报价单照片。", 400)
    raw = await file.read()
    if not raw:
        return _err("文件为空", "上传的图片没有内容。", 400)
    if len(raw) > 10 * 1024 * 1024:
        return _err("图片过大", "请压缩到 10MB 以内（华为云 OCR 单张上限）。", 400)

    ext = os.path.splitext(file.filename)[1].lower()
    # 结构化文件不需要任何云服务；只有图片才要视觉模型
    structured = ext in (".csv", ".tsv", ".xlsx", ".xlsm", ".pdf")
    if structured:
        provider = "file"
    else:
        provider = os.environ.get("PERCEPTION_PROVIDER", "").strip()
        if not provider or provider == "auto":
            if os.environ.get("MAAS_API_KEY"):
                provider = "maas"
            elif os.environ.get("HW_ACCESS_KEY") and os.environ.get("HW_SECRET_KEY"):
                provider = "ocr_table"
            elif vision_ocr.available()[0]:
                provider = "vision"
            else:
                provider = "maas"

    todo = tempfile.NamedTemporaryFile(suffix=ext or ".jpg", delete=False)
    try:
        todo.write(raw)
        todo.close()
        try:
            rows, meta, report = perception.perceive(todo.name, provider=provider)
        except perception.QuoteCellError as e:
            return _err("量价需要核对", html_mod.escape(str(e)), 400)
        except perception.PerceptionError as e:
            if structured:
                return _err("表格未进入审计", html_mod.escape(str(e)), 400)
            hint = (
                "<br><br>照片识别需要开通服务，二选一：<br>"
                "① 华为云控制台开通「文字识别 OCR → 表格识别」（2 分钟，无需新 Key）<br>"
                "② ModelArts Studio 领免费额度并创建 API Key（<code>MAAS_API_KEY</code>）<br>"
                "如果手上有装企发的 PDF/Excel，直接上传那个更快也更准。")
            return _err("感知层未能完成识别", "%s%s<br><br>"
                        "失败不等于「这张单据没问题」——因此不输出任何审计结论。"
                        % (html_mod.escape(str(e)), hint), 503)
        if not rows:
            return _err("没有识别出行项", "识别成功但行项为空，请检查图片是否清晰、是否是报价表。", 400)
        if meta.get("provider") == "vision" and (report.get("review_ratio") or 0) > 0.35:
            return _vision_draft_page(rows, report, _rows_csv_text(rows),
                                      file.filename or "vision", template_key, scope)

        csv_path = todo.name + ".csv"
        perception.write_csv(rows, csv_path)
        html, res, quotes = _audit([(_label_from_name(file.filename), csv_path)],
                                  template_key=template_key, scope=scope)
        # 横幅口径必须与审计主体一致：用 load_quote 分层后的「工序明细合计」，
        # 不能用识别层的全行求和——否则汇总行（费用总合计/总价）会被再加一遍。
        q0 = quotes[0]
        rec = q0.get("recon") or {}
        n_sum = len(q0.get("summary_rows") or [])
    except WrongDocTypeError as e:
        # /perceive 是单文件入口，守门失败必须明确报 400 并说明「为什么这不是报价单」，
        # 不能让它冒泡成 500（2026-11-05 实测发现的真实缺陷）。
        return _err("文档类型不符", str(e), 400)
    except money.QuoteNumberError as e:
        return _err("量价需要核对", html_mod.escape(str(e)), 400)
    except pipeline.HeaderMismatchError as e:
        return _err("表头不符", "%s 请确认为带「项目名称/数量/单价/合价」列的报价表。" % e, 400)
    except EmptyRowsError as e:
        return _err("没有解析到行项", str(e), 400)
    finally:
        for f_ in (todo.name, todo.name + ".csv"):
            try:
                os.unlink(f_)
            except OSError:
                pass

    banner = ('<div class="banner">识别：<b>%s</b> ｜ 工序行 <b>%d</b>%s ｜ '
              '算术自校验 <b>%d</b> 行%s ｜ 明细合计 <b>%s</b>%s%s</div>') % (
        meta.get("provider"), len(q0.get("rows") or []),
        ("（另有 %d 行汇总/取费，已单独对账）" % n_sum) if n_sum else "",
        report.get("arith_checked") or 0,
        "全部通过" if not report.get("arith_bad") else
        "，<b style='color:#B33A2B'>%d 行不符（须回原图核对）</b>" % len(report["arith_bad"]),
        fmt_money(q0.get("total")),
        ("；印刷合计 %s，差 %s" % (fmt_money(rec["grand"]["amount"]), fmt_money(rec["diff"])))
        if rec.get("grand") else "",
        "<br><b style='color:#B33A2B'>注意：本次用的是固定样例（mock），不是对这张图的识别结果。</b>"
        if meta.get("fixture") else "")
    if meta.get("provider") == "vision":
        banner += ('<br><b>本地 OCR（macOS Vision）</b>：%d 个文本框 → %d 行；'
                   'critic 通过 %d 行，需核对 %d 行（%.0f%%）；量价不符 %d 行。'
                   '<br><b style="color:#F0B429">这是识别草稿：中文可能有错字，'
                   '审计结论请以校对后的 CSV 为准。</b>') % (
            report.get("boxes") or 0, report.get("rows") or 0,
            report.get("accepted") or 0, report.get("review") or 0,
            (report.get("review_ratio") or 0) * 100,
            len(report.get("arith_bad") or []))
    if "<body>" in html:
        html = html.replace("<body>", "<body>" + banner, 1)
    aid = _persist(quotes, res, source=("vision" if meta.get("provider") == "vision" else "perceive"),
                   docs=[file.filename or "photo"])
    html = _decorate(html, quotes, res, aid, "图片/文件识别")
    return HTMLResponse(html)


@app.post("/audit", response_class=HTMLResponse)
async def audit(request: Request, files: List[UploadFile] = File(default=None),
                template_key: str = Form(default="old_house"),
                scope: str = Form(default="full")):
    ok, _ = _rate_ok(request)
    if not ok:
        return _err("请求过于频繁", "每个来源每分钟最多 60 次审计。请稍后再试。", 429)

    def render(paths, template_key, scope):
        html, res, quotes = _audit(paths, template_key=template_key, scope=scope)
        aid = _persist(quotes, res, source="upload",
                       docs=[f.filename or "quote_%d" % (i + 1) for i, f in enumerate(files)])
        return HTMLResponse(_decorate(html, quotes, res, aid, "上传单据"))

    try:
        return await _read_audit_uploads(files, template_key, scope, render)
    except QuoteUploadError as e:
        return _quote_upload_error(e)
    except Exception:
        logger.exception("Audit report generation failed")
        return _err("审计失败", "暂时无法生成报告，请重新上传报价单。", 500)


@app.get("/review", response_class=HTMLResponse)
def review():
    """解析校对台：低置信度单元格标黄、可直接改、导出 CSV。

    真实链路由 MaaS Qwen-VL 返回字段级置信度；此处用样例数据展示同一套校对交互。
    """
    onto, _, _, _ = _load_rules()
    paths = [(lb, os.path.join(pipeline.DATA, "samples", fn)) for lb, fn in SAMPLES]
    quotes = [pipeline.build_line_index(pipeline.load_quote(p, lb), onto) for lb, p in paths]
    data = pipeline.build_review_data(quotes, onto)
    tpl_path = os.path.join(BASE, "web", "review.html")
    with open(tpl_path, encoding="utf-8") as f:
        html = f.read()
    inline = "<script>window.REVIEW_DATA = %s;</script>" % json.dumps(data, ensure_ascii=False)
    html = html.replace('<script src="../out/review_data.js"></script>', inline)
    if "<body>" in html:
        html = html.replace("<body>", "<body>" + NAV, 1)
    return HTMLResponse(html)


@app.get("/api/demo")
def api_demo():
    """给答辩/联调用的 JSON 版本（不含 HTML）。"""
    paths = [(lb, os.path.join(pipeline.DATA, "samples", fn)) for lb, fn in SAMPLES]
    _, res, quotes = _audit(paths)
    out = {}
    for q in quotes:
        r = res[q["label"]]
        out[q["label"]] = {
            "total": q["total"],
            "missing": len(r["missing"]),
            "missing_cost": r["missing_cost"],
            "duplicates": len(r["duplicates"]),
            "duplicate_cut": r["duplicate_cut"],
            "effective": r["effective"],
            "risks": len(r["risks"]),
            "exposure": [x["low"] for x in r["exposure"]] + [x["high"] for x in r["exposure"]],
        }
    return out


def _owned_audit(audit_id):
    record = store_mod.get_store().get_audit(audit_id)
    payload = record.get("payload") if record else None
    if not isinstance(payload, dict) or not _owner.get() or payload.pop("owner", None) != _owner.get():
        return None
    return record


@app.get("/api/audits")
def api_audits(limit: int = 50):
    return JSONResponse({"items": store_mod.get_store().list_audits(max(1, min(limit, 200)), owner=_owner.get())})


@app.get("/api/audits/{audit_id}")
def api_audit_detail(audit_id: str):
    rec = _owned_audit(audit_id)
    if not rec:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(rec)


@app.get("/history", response_class=HTMLResponse)
def history():
    """审计历史：证明 RDS 真的在存业务数据，而不是只开了一台库。"""
    rows = store_mod.get_store().list_audits(100, owner=_owner.get())
    tr = []
    for r in rows:
        tr.append(
            "<tr><td><a href=\"/report/%s\">%s</a></td><td>%s</td><td>%s</td>"
            "<td>%d</td><td>%s</td><td>%s</td><td><code>%s</code></td></tr>" % (
                html_mod.escape(r.get("id") or ""), html_mod.escape(r.get("id") or ""),
                html_mod.escape(str(r.get("created_at") or "")),
                html_mod.escape(str(r.get("source") or "")),
                int(r.get("doc_count") or 0),
                fmt_money(r.get("total")), fmt_money(r.get("effective")),
                html_mod.escape(str(r.get("fingerprint") or ""))))
    body = """
<h1>审计历史</h1>
<p class="lead">这里展示本次浏览器会话保存的报告。<a href="/clearance/demo">查看公共演示样例</a></p>
<table class="s"><tr><th>编号</th><th>时间</th><th>来源</th><th>单据数</th>
<th>总价</th><th>真实成本</th><th>指纹</th></tr>%s</table>
<p class="note">只存摘要与结构化判定，不存原始单据文件。数据库状态见 <a href="/health">/health</a>。</p>
""" % ("".join(tr) or "<tr><td colspan=7>还没有记录，先跑一次 <a href=\"/demo\">样例</a>。</td></tr>")
    return _sub_page(body)


@app.get("/report/{audit_id}", response_class=HTMLResponse)
def report(audit_id: str):
    rec = _owned_audit(audit_id)
    if not rec:
        return _err("没有这条记录", "审计编号不存在，或数据库已重置。", 404)
    docs = rec.get("docs") or []
    payload = rec.get("payload") or {}
    fbs = store_mod.get_store().feedback_for(audit_id)
    qual = (payload or {}).get("quality") or {}
    rows = []
    for d in payload.get("documents") or []:
        ms = d.get("missing") or []
        rows.append("<tr><td>%s</td><td>%s</td><td>%d</td><td>%s</td></tr>" % (
            html_mod.escape(str(d.get("label"))), fmt_money(d.get("total")), len(ms),
            "、".join(html_mod.escape(str(m.get("name"))) for m in ms[:6])))
    body = """
<h1>审计记录 %s</h1>
<p class="lead">%s ｜ 来源 %s ｜ 模板 %s / 范围 %s ｜ 判定指纹 <code>%s</code></p>
<div class="qgate" style="border:1px solid #E4E2DC;border-left:4px solid #0A7A42;padding:12px 16px;margin:14px 0;font-size:13px;color:#56606C">
质量门：对齐 <b>%s/%s</b>（%s）｜ 算术 <b>%s</b> 行，<b>%s</b> 不符 ｜ 指纹 <code>%s</code>
</div>
<table class="s"><tr><th>单据</th><th>报价总价</th><th>漏项数</th><th>主要漏项</th></tr>
%s</table>
<h2>用户反馈（%d）</h2>
%s
<p class="note">完整可交互报告请重新跑一次；历史记录只保留摘要，避免把原始单据长期留在数据库里。</p>
""" % (html_mod.escape(audit_id), html_mod.escape(str(rec.get("created_at"))),
       html_mod.escape(str(rec.get("source"))), html_mod.escape(str(rec.get("template_key"))),
       html_mod.escape(str(rec.get("scope"))), html_mod.escape(str(rec.get("fingerprint"))),
       qual.get("aligned", "—"), qual.get("rows", "—"),
       ("%.1f%%" % (qual.get("align_rate", 0) * 100)) if qual else "—",
       qual.get("arith_rows", "—"), qual.get("arith_bad", "—"),
       html_mod.escape(str(qual.get("fingerprint", rec.get("fingerprint") or ""))),
       "".join(rows) or "<tr><td colspan=4>无单据明细</td></tr>",
       len(fbs),
       "".join("<p class=\"note\">%s ｜ %s ｜ %s</p>" % (
           html_mod.escape(str(f.get("created_at") or "")),
           html_mod.escape(str(f.get("role") or "")),
           html_mod.escape(str(f.get("note") or ""))) for f in fbs) or "<p class=\"note\">暂无</p>")
    return _sub_page(body)


@app.post("/api/audit")
async def api_audit(request: Request, files: List[UploadFile] = File(default=None),
                    template_key: str = Form(default="old_house"),
                    scope: str = Form(default="full")):
    """程序化接口：返回 JSON 摘要（供联调、批量评测、以及答辩现场 curl 复现）。"""
    ok, _ = _rate_ok(request, "api")
    if not ok:
        return JSONResponse({"error": "rate limited"}, status_code=429)

    def summarize(paths, template_key, scope):
        _, res, quotes = _audit(paths, template_key=template_key, scope=scope)
        aid = _persist(quotes, res, source="api")
        facts = llm_mod.build_facts(quotes, res)
        return JSONResponse({
            "audit_id": aid,
            "fingerprint": _fingerprint(res),
            "documents": facts["documents"],
            "ai": llm_mod.get_client().explain(facts, cache=cache_mod.get_cache()),
        })

    try:
        return await _read_audit_uploads(files, template_key, scope, summarize)
    except QuoteUploadError as e:
        return JSONResponse({"error": str(e), "title": e.title}, status_code=400)
    except Exception:
        logger.exception("Audit API failed")
        return JSONResponse({"error": "暂时无法生成报告，请重新上传报价单。"}, status_code=500)


@app.get("/metrics")
def metrics(fmt: str = "prom"):
    """可观测性端点：默认 Prometheus 文本格式，?fmt=json 返回 JSON 摘要。"""
    uptime = round(_time_mod.time() - _METRICS_START, 2)
    req_n = _METRICS["requests_total"]
    avg_ms = round(_METRICS["latency_ms_sum"] / req_n, 2) if req_n else 0.0
    store_ok = 1 if store_mod.get_store().health().get("status") == "ok" else 0
    cache_ok = 1 if cache_mod.get_cache().health().get("status") == "ok" else 0
    llm_ok = 1 if llm_mod.get_client().available() else 0
    if fmt == "json":
        return JSONResponse({
            "service": "zhuangmingbai-audit",
            "version": app.version,
            "uptime_seconds": uptime,
            "requests_total": req_n,
            "errors_total": _METRICS["errors_total"],
            "clearance_runs": _METRICS["clearance_runs"],
            "avg_latency_ms": avg_ms,
            "dependencies": {"db_ok": bool(store_ok), "cache_ok": bool(cache_ok), "llm_enabled": bool(llm_ok)},
        })
    lines = [
        "# HELP zmb_uptime_seconds Service uptime in seconds",
        "# TYPE zmb_uptime_seconds gauge",
        f"zmb_uptime_seconds {uptime}",
        "# HELP zmb_http_requests_total Total HTTP requests handled",
        "# TYPE zmb_http_requests_total counter",
        f"zmb_http_requests_total {req_n}",
        "# HELP zmb_http_errors_total Total HTTP 5xx errors",
        "# TYPE zmb_http_errors_total counter",
        f"zmb_http_errors_total {_METRICS['errors_total']}",
        "# HELP zmb_http_latency_avg_ms Average HTTP request latency in ms",
        "# TYPE zmb_http_latency_avg_ms gauge",
        f"zmb_http_latency_avg_ms {avg_ms}",
        "# HELP zmb_clearance_runs_total Total multi-bid clearance runs",
        "# TYPE zmb_clearance_runs_total counter",
        f"zmb_clearance_runs_total {_METRICS['clearance_runs']}",
        "# HELP zmb_dependency_up Dependency health (1=up, 0=degraded)",
        "# TYPE zmb_dependency_up gauge",
        f'zmb_dependency_up{{component="db"}} {store_ok}',
        f'zmb_dependency_up{{component="cache"}} {cache_ok}',
        f'zmb_dependency_up{{component="llm"}} {llm_ok}',
    ]
    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4; charset=utf-8")


def _clearance_table(headers, rows, empty):
    head = "".join(f'<th scope="col">{html_mod.escape(h)}</th>' for h in headers)
    if not rows:
        return f'<p class="note">{html_mod.escape(empty)}</p>'
    return f'<div class="clr-table" tabindex="0"><table class="draft"><thead><tr>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'


def _render_clearance_html(data, source_label="合成三单样例", *, template_key="old_house", scope="full"):
    def cell(value):
        return html_mod.escape(str(value))

    def row(*values, action=None):
        contents = "".join(f"<td>{cell(value)}</td>" for value in values)
        if action:
            contents += f'<td class="no-print">{action}</td>'
        return f"<tr>{contents}</tr>"

    ranks, checks, adjustments = [], [], []
    exposure = {"low": "低", "medium": "中", "high": "高"}
    for r in data["ranking_by_true_cost"]:
        stats = data["quotes"][r["quote"]]
        url = _followup_link("/followup/request", template_key, scope, stats.get("quote_reference", ""))
        ranks.append(row(
            r["quote"], f'{r["nominal_total"]:,.2f}', f'{r["true_cost_est"]:,.2f}',
            f'+{r["missing_est"]:,.2f}', f'−{r["duplicate_deduct"]:,.2f}',
            f'{r["quality_score"]:.1f} / 100',
            f'{exposure[r["open_exposure_level"]]} · {stats["open_clause_ratio"]:.1%}',
            action=f'<a href="{url}" aria-label="生成 {cell(r["quote"])} 的问询单">生成问询单</a>',
        ))
        for a in stats["cost_adjustments"]:
            refs = "、".join(f'{ref["quote"]} {ref["amount"]:,.2f} 元' for ref in a["references"])
            adjustments.append(row(r["quote"], a["item"], f'{a["delta"]:+,.2f}', a["basis"],
                                   "、".join(map(str, a["rows"])) or refs or "查对应工序参照价"))
        for a in stats["unit_dim_alerts"]:
            checks.append(row(r["quote"], a["row"], a["item"], f'{a["actual_unit"]} → {a["expected_unit"]}',
                              "确认实际计价单位与工程量，请报价方修订该行。"))
        for a in stats["zero_price_alerts"]:
            checks.append(row(r["quote"], a["row"], a["item"], f'单价 {a["unit_price"]:,.2f} 元',
                              "确认是否已包含在总价、确属赠送，或将另行收费。"))
        for a in stats["open_clause_rows"]:
            terms = " / ".join(dict.fromkeys(text for text in (a["spec"], a["note"]) if text))
            checks.append(row(r["quote"], a["row"], a["item"], terms or "、".join(a["keywords"]),
                              "请报价方写明包含范围、计量方法与结算上限。"))
        for a in stats["split_clusters"]:
            checks.append(row(r["quote"], "、".join(map(str, a["rows"])), a["item"], "同工序分多行报价",
                              "确认各行的施工范围和计价基数，核对收费是否重叠。"))

    alerts = []
    for a in data["unbalanced_alerts"]:
        sources = "".join(
            f'<li>{cell(e["quote"])} · 序号 {cell(e["row"])} · {cell(e["item"])} · '
            f'{cell(e["unit_price"])} 元/{cell(e["unit"])}'
            f'{" · " + cell(e["spec"]) if e["spec"] else ""}'
            f'{" · " + cell(e["note"]) if e["note"] else ""}</li>'
            for e in a["comparison_rows"]
        )
        alerts.append(f"""
        <details><summary>{cell(a["quote"])} · 序号 {cell(a["row"])} · {cell(a["item"])}
          <strong>{a["deviation_pct"]:+.1f}%</strong></summary>
          <p>{cell(a["basis"])}。请报价方说明差价对应的施工内容。</p>
          <ul>{sources}</ul>
        </details>""")

    held_rows = [
        row(e["quote"], e["row"], e["item"], e["unit"] or "未填", e["spec"] or "未填",
            e["note"] or "未填", e["reason"])
        for group in data["comparison_holds"] for e in group["rows"]
    ]
    held_table = _clearance_table(("报价方", "序号", "明细", "单位", "规格工艺", "备注", "暂缓原因"),
                                  held_rows, "当前没有需要暂缓比价的同工序明细。")
    ranking_table = _clearance_table(
        ("报价方", "原报价 ¥", "调整后估算 ¥", "补项估算 ¥", "剔重估算 ¥", "可核对分", "开口项金额占比", "问询"),
        ranks, "没有可排序的报价。")
    adjustment_table = _clearance_table(
        ("报价方", "工序", "估算增减 ¥", "计算依据", "序号或参照报价"),
        adjustments, "没有计入金额的补项或剔重估算。")
    review_table = _clearance_table(("报价方", "序号", "明细", "原表依据", "建议问询"),
                                    checks, "没有触发零负价、计量单位、开口条款或拆项问询。")
    reversal = ('<p class="clr-flag">原报价最低的一家，补漏剔重后已被更低的估算价反超。</p>'
                if data["low_price_reversal"] else "")
    alert_html = "".join(alerts) or '<p class="note">当前可比行没有达到 ±40% 的单价偏离阈值。</p>'
    return f"""
    <main class="wrap clr">
      <header class="work-page-head">
        <p class="work-context">{cell(source_label)} · {data['quote_count']} 份报价单</p>
        <h1>装修报价对比</h1>
        <p class="lead">先看调整后的估算，再回到原表逐项确认。</p>
        <div class="work-actions no-print">
          <a class="work-button" href="#clearance-questions">看问询事项</a>
          <a class="work-button secondary" href="/clearance">上传新报价</a>
        </div>
      </header>
      <section class="work-panel rank-panel" aria-labelledby="clearance-totals">
        <h2 id="clearance-totals">报价调整明细</h2>
        {reversal}
        {ranking_table}
        <p class="note">调整后估算 = 原报价 + 高置信度补项估算 − 高置信度剔重估算。开口项按已列账面额统计，结算上限由报价方确认。</p>
        <details><summary>核对补项与剔重依据 · {len(adjustments)} 项</summary>{adjustment_table}</details>
      </section>
      <section class="work-panel question-panel" aria-labelledby="clearance-questions">
        <h2 id="clearance-questions">问询清单</h2>
        <p class="note">序号取自报价单的序号列，未填写时使用解析明细顺序。</p>
        {review_table}
      </section>
      <section class="work-panel" aria-labelledby="clearance-unit-prices">
        <h2 id="clearance-unit-prices">同口径单价偏离 · {data['unbalanced_count']} 项</h2>
        <p class="note">至少两家同时满足工序、单位和文本口径条件才比较。每家只取一条明细。显示的偏离基于本次报价，价格差异需结合材料与施工范围确认。</p>
        {alert_html}
        <details><summary>暂缓比价的明细 · {len(held_rows)} 行</summary>{held_table}</details>
      </section>
      <p class="note">清标指纹 <code>{cell(data['clearance_fingerprint'])}</code> · {cell(data['boundary'])}</p>
    </main>
    """


@app.get("/clearance", response_class=HTMLResponse)
def clearance_upload_page():
    """多单工程清标上传页：支持用户上传 2~4 份 CSV/XLSX 现场跑 C1-C7 清标。"""
    body = """
    <main class="wrap">
    <header class="work-page-head">
      <h1>上传装修报价</h1>
      <p class="lead">选择同一个装修项目的 2–4 份报价单，核对漏项、重复计费和需要问清的费用。</p>
    </header>
    <form class="work-panel quote-upload" action="/clearance" method="post" enctype="multipart/form-data">
      <div class="quote-file">
        <label for="clearance-files">报价单文件</label>
        <p id="clearance-files-hint">CSV 或 XLSX，每份不超过 4 MB。请用不同文件名区分报价方。</p>
        <input id="clearance-files" name="files" type="file" multiple required accept=".csv,.xlsx"
               aria-describedby="clearance-files-hint">
      </div>
      <div class="quote-settings">
        <label>户型模板
          <select name="template_key">
            <option value="old_house">老房翻新（39 项）</option>
            <option value="new_house">新房毛坯（28 项）</option>
          </select>
        </label>
        <label>报价范围
          <select name="scope">
            <option value="full">全包 / 含主材</option>
            <option value="base">基础施工 / 不含主材</option>
          </select>
        </label>
      </div>
      <div class="work-actions">
        <button class="work-button" type="submit">开始多单清标</button>
        <a class="work-button secondary" href="/clearance/demo">查看合成三单样例 <span aria-hidden="true">↗</span></a>
      </div>
    </form>
    </main>
    """
    return _workspace_page(body, "upload")


async def _run_uploaded_clearance(files, template_key="old_house", scope="full"):
    if not files or not MIN_FILES <= len(files) <= MAX_FILES:
        raise ValueError("多单清标请上传 2–4 份报价单文件")
    with tempfile.TemporaryDirectory(prefix="zmb_clr_") as tmp:
        saved, labels = [], []
        for i, f in enumerate(files, start=1):
            raw = await f.read(MAX_BYTES + 1)
            if not raw.strip() or len(raw) > MAX_BYTES:
                raise ValueError("文件为空或超过 4MB 限制: %s" % (f.filename or f"quote_{i}"))
            ext = os.path.splitext(f.filename or "")[1].lower()
            if ext not in (".csv", ".xlsx"):
                raise ValueError("清标支持 CSV 和 XLSX 文件")
            labels.append(_label_from_name(f.filename))
            dst = os.path.join(tmp, f"{i}{ext}")
            with open(dst, "wb") as w:
                w.write(raw)
            saved.append(dst)
        data = await run_in_threadpool(clearance_mod.clearance_from_paths, saved,
                                       template_key=template_key, scope=scope, labels=labels)
        _METRICS["clearance_runs"] += 1
        return data


@app.post("/clearance", response_class=HTMLResponse)
async def clearance_upload_submit(request: Request, files: List[UploadFile] = File(default=None),
                                  template_key: str = Form(default="old_house"),
                                  scope: str = Form(default="full")):
    ok, _ = _rate_ok(request, "clearance")
    if not ok:
        return _err("请求过于频繁", "请稍后再试", 429, workspace="upload")
    try:
        data = await _run_uploaded_clearance(files, template_key=template_key, scope=scope)
    except ValueError as e:
        return _err("清标输入不通过", html_mod.escape(str(e)), workspace="upload")
    comparison = secrets.token_hex(16)
    _comparison.set(comparison)
    document = _render_clearance_html(data, source_label="用户上传", template_key=template_key, scope=scope)
    cache_mod.get_cache().set_json(f"comparison:{_owner.get()}:{comparison}", document, ttl=1800)
    return _workspace_page(document, "compare")


@app.get("/clearance/result", response_class=HTMLResponse)
def clearance_result():
    document = cache_mod.get_cache().get_json(f"comparison:{_owner.get()}:{_comparison.get()}")
    if not document:
        return _err("无法打开这次对比", "请在上传时使用的浏览器内查看，或重新上传报价。结果保留 30 分钟。",
                    404, workspace="upload")
    return _workspace_page(document, "compare")


@app.post("/api/clearance")
async def api_clearance_upload(request: Request, files: List[UploadFile] = File(default=None),
                               template_key: str = Form(default="old_house"),
                               scope: str = Form(default="full")):
    """程序化多单工程清标接口（上传 2-4 份 CSV/XLSX，返回 C1-C7 清标 JSON）。"""
    ok, _ = _rate_ok(request, "api")
    if not ok:
        return JSONResponse({"error": "rate limited"}, status_code=429)
    try:
        data = await _run_uploaded_clearance(files, template_key=template_key, scope=scope)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.get("/api/clearance/demo")
def api_clearance_demo():
    """多单工程清标对照 JSON（基于内置三单样例，零依赖确定性输出）。"""
    _METRICS["clearance_runs"] += 1
    paths = [os.path.join(pipeline.DATA, "samples", fn) for _, fn in SAMPLES]
    return JSONResponse(clearance_mod.clearance_from_paths(paths))


@app.get("/clearance/demo", response_class=HTMLResponse)
def clearance_demo():
    """多单工程清标可视化页面（不平衡报价 / 零单价红线 / 拆项聚集度 / 可核对质量分 / C7 量纲错写）。"""
    _METRICS["clearance_runs"] += 1
    paths = [os.path.join(pipeline.DATA, "samples", fn) for _, fn in SAMPLES]
    data = clearance_mod.clearance_from_paths(paths)
    return _workspace_page(_render_clearance_html(data), "compare")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
