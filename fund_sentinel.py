#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
纪律账本 v2.2 · 云端脱敏巡检与 QQ 邮箱分级推送哨兵 (fund_sentinel.py)
核心防漏能力：
  1. 结构化抓取「申购状态 + 日累计申购限额」并与单次定投门槛硬比对（如 1 元 < 10 元持续亮黄/红灯，永不次日误复绿）。
  2. 持久化记录限购起始日（limit_tracker.json），自动累计连续限购天数，直连宪法 B2 条 90 天红线。
  3. 补全公募委婉公告词（调整申购 / 限制规则 / 暂停定期定额等），并调用 pypdf 自动摘录 PDF 中目标代码条款贴进 QQ 邮件。
  4. 防静默故障：每月 1 号发「月度平安信」+ 抓取异常自动自报邮件。
"""

import io
import json
import os
import re
import smtplib
import ssl
import urllib.request
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.text import MIMEText

try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None

TZ_CN = timezone(timedelta(hours=8))
NOW = datetime.now(TZ_CN)
TODAY_STR = NOW.strftime("%Y-%m-%d")

WATCHLIST_PATH = "watchlist.json"
STATUS_PATH = "status.json"
SEEN_PATH = "seen_notices.json"
LIMIT_TRACKER_PATH = "limit_tracker.json"

REPORT_KEYWORDS = ["季度报告", "中期报告", "年度报告", "半年报", "年报", "季报"]
WARN_KEYWORDS = [
    "调整申购", "限制规则", "申购限额", "暂停大额", "限制大额", "暂停定期定额",
    "限购", "暂停申购", "大额申购", "恢复申购", "分红", "基金经理变更", "指数编制"
]
ALERT_KEYWORDS = [
    "违约", "评级下调", "大额赎回", "巨额赎回", "暂停赎回",
    "偏离度", "负偏离", "清盘", "资产净值低于", "流动性风险"
]


def http_get_bytes(url, timeout=18):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
            "Referer": "https://fundf10.eastmoney.com/"
        }
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def http_get_text(url, timeout=18):
    return http_get_bytes(url, timeout=timeout).decode("utf-8", errors="ignore")


def parse_cn_amount(text):
    """将 '1元' / '10.00元' / '1万元' / '100万元' 解析为数值（元）；不限则返回 None。"""
    if not text:
        return None
    clean = re.sub(r"[\s,，]", "", text)
    if any(k in clean for k in ["无限额", "不限", "---", "--"]):
        return None
    m = re.search(r"([\d.]+)\s*(亿元|亿|万元|万|元)?", clean)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2) or "元"
    if "亿" in unit:
        return val * 100000000
    if "万" in unit:
        return val * 10000
    return val


def fetch_purchase_status(code):
    """第 1 层：直接读取公开页面结构化的「申购状态」与「日累计申购限额」。"""
    url = f"https://fundf10.eastmoney.com/jjfl_{code}.html"
    html = http_get_text(url)
    plain = re.sub(r"<[^>]+>", " ", html)
    plain = re.sub(r"\s+", " ", plain)

    status = "open"
    raw_status = "开放申购"
    m_st = re.search(r"申购状态\s*[:：]?\s*(暂停申购|限制大额申购|开放申购|封闭期|场内交易)", plain)
    if m_st:
        raw_status = m_st.group(1)
        if "暂停" in raw_status or "封闭" in raw_status:
            status = "suspended"
        elif "限制" in raw_status:
            status = "limited"

    daily_limit = None
    raw_limit = "不限"
    m_lim = re.search(r"日累计申购限额\s*[:：]?\s*([\d.,]+\s*[万亿元]+|无限额|不限|-+)", plain)
    if m_lim:
        raw_limit = m_lim.group(1).strip()
        daily_limit = parse_cn_amount(raw_limit)
        if daily_limit is not None and status == "open":
            status = "limited"

    return {
        "purchaseStatus": status,
        "rawStatus": raw_status,
        "dailyLimit": daily_limit,
        "rawLimit": raw_limit
    }


def extract_pdf_snippet(pdf_url, code):
    """第 2 层兜底：从公告 PDF 中精准提取包含目标基金代码的上下 2 行条款。"""
    if not PdfReader or not pdf_url or not pdf_url.lower().endswith(".pdf"):
        return ""
    try:
        pdf_bytes = http_get_bytes(pdf_url, timeout=20)
        reader = PdfReader(io.BytesIO(pdf_bytes))
        lines = []
        for page in reader.pages[:6]:
            txt = page.extract_text() or ""
            lines.extend([ln.strip() for ln in txt.splitlines() if ln.strip()])
        hits = []
        for idx, ln in enumerate(lines):
            if code in ln:
                ctx = " | ".join(lines[max(0, idx - 1):min(len(lines), idx + 3)])
                hits.append(ctx)
                if len(hits) >= 2:
                    break
        return "；".join(hits)[:260]
    except Exception:
        return ""


def fetch_fund_notices(code, official_url):
    url = f"https://api.fund.eastmoney.com/f10/JJGG?fundcode={code}&pageIndex=1&pageSize=8&type=0"
    raw = http_get_text(url)
    data = json.loads(raw)
    items = data.get("Data") or []
    results = []
    for it in items:
        title = (it.get("TITLE") or "").strip()
        pub_date = (it.get("PUBLISHDATE") or "")[:10]
        art_id = it.get("ID") or ""
        attach_url = (it.get("ATTACHURL") or "").strip()
        if attach_url and not attach_url.startswith("http"):
            attach_url = "https://pdf.dfcfw.com/pdf/" + attach_url.lstrip("/")
        results.append({
            "id": f"{code}_{art_id or pub_date}_{title[:12]}",
            "date": pub_date or TODAY_STR,
            "fundCode": code,
            "title": title,
            "pdfUrl": attach_url,
            "url": official_url or f"https://fundf10.eastmoney.com/jjgg_{code}.html"
        })
    return results


def fetch_latest_daily_change(code):
    url = f"https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}&pageIndex=1&pageSize=2"
    raw = http_get_text(url)
    data = json.loads(raw)
    rows = (data.get("Data") or {}).get("LSJZList") or []
    if not rows:
        return None, None
    latest = rows[0]
    pct_str = str(latest.get("JZZZL") or "").strip()
    nav_date = str(latest.get("FSRQ") or "").strip()
    try:
        return nav_date, float(pct_str)
    except ValueError:
        return nav_date, None


def classify_notice(title, custom_keywords):
    for kw in ALERT_KEYWORDS:
        if kw in title:
            return "alert", "警戒线触发"
    for kw in REPORT_KEYWORDS:
        if kw in title:
            return "report", "定期报告"
    for kw in WARN_KEYWORDS + (custom_keywords or []):
        if kw in title:
            return "watch", "动态关注"
    return "safe", "常规公告"


def days_since(date_str):
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=TZ_CN)
        return max(1, (NOW.date() - dt.date()).days)
    except Exception:
        return 1


def send_qq_email(subject, html_body):
    sender = os.environ.get("QQ_EMAIL", "").strip()
    auth_code = os.environ.get("QQ_AUTH_CODE", "").strip()
    receiver = os.environ.get("RECEIVER_EMAIL", sender).strip()
    if not sender or not auth_code:
        print("未配置 QQ_EMAIL / QQ_AUTH_CODE，跳过发信")
        return False

    msg = MIMEText(html_body, "html", "utf-8")
    msg["From"] = Header(f"纪律账本哨兵 <{sender}>", "utf-8")
    msg["To"] = Header(receiver, "utf-8")
    msg["Subject"] = Header(subject, "utf-8")

    context = ssl.create_default_context()
    with smtplib.SMTP_SSL("smtp.qq.com", 465, context=context, timeout=20) as server:
        server.login(sender, auth_code)
        server.sendmail(sender, [receiver], msg.as_string())
    print("QQ 邮件发送成功:", subject)
    return True


def build_email_html(title, intro, blocks):
    rows = "".join(
        f"""<div style="border:1px solid #E7E5E0;border-radius:12px;padding:14px;margin-bottom:12px;background:#FFFFFF;">
          <div style="font-size:13px;font-weight:700;color:#18181B;">{b['head']}</div>
          <div style="font-size:12px;color:#52525B;margin-top:6px;line-height:1.6;">{b['body']}</div>
          {f'<div style="margin-top:8px;"><a href="{b["url"]}" style="color:#1F6E66;font-size:12px;text-decoration:none;font-weight:600;">前往基金公司官网核查 ↗</a></div>' if b.get('url') else ''}
        </div>"""
        for b in blocks
    )
    return f"""
    <div style="background:#F6F5F0;padding:24px 16px;font-family:-apple-system,PingFang SC,Microsoft YaHei,sans-serif;color:#18181B;">
      <div style="max-width:560px;margin:0 auto;">
        <div style="font-size:11px;color:#1F6E66;font-weight:600;letter-spacing:1px;">纪律账本 v2.2 · 静默哨兵</div>
        <h2 style="margin:6px 0 8px;font-size:18px;color:#18181B;">{title}</h2>
        <p style="font-size:13px;color:#52525B;margin:0 0 18px;line-height:1.6;">{intro}</p>
        {rows}
        <div style="font-size:11px;color:#A1A1AA;margin-top:20px;border-top:1px solid #E7E5E0;padding-top:12px;">
          巡检时间：{NOW.strftime('%Y-%m-%d %H:%M')} (北京时间) · 本邮件不含任何总资产金额。
        </div>
      </div>
    </div>
    """


def main():
    if not os.path.exists(WATCHLIST_PATH):
        raise FileNotFoundError("缺少 watchlist.json，请从纪律账本 App 一键导出")

    with open(WATCHLIST_PATH, "r", encoding="utf-8") as f:
        watchlist = json.load(f)

    seen_ids = set()
    if os.path.exists(SEEN_PATH):
        with open(SEEN_PATH, "r", encoding="utf-8") as f:
            seen_ids = set(json.load(f))

    limit_tracker = {}
    if os.path.exists(LIMIT_TRACKER_PATH):
        with open(LIMIT_TRACKER_PATH, "r", encoding="utf-8") as f:
            limit_tracker = json.load(f)

    fund_status = {}
    latest_notices = []
    new_alerts, new_reports, new_watches, errors = [], [], [], []

    for fund in watchlist.get("funds", []):
        code = fund["code"]
        name = fund["name"]
        single_dca = float(fund.get("dca_single_amount") or 0)
        official_url = fund.get("official_url") or f"https://fundf10.eastmoney.com/jjgg_{code}.html"
        max_drop = fund.get("max_daily_drop_pct")
        custom_kws = fund.get("keywords") or []

        level = "safe"
        headline = "安全绿灯 · 申购正常且无异常公告"
        daily_drop = None
        nav_date = TODAY_STR
        p_status = "open"
        d_limit = None
        limit_since = limit_tracker.get(code)
        blocked_days = 0

        try:
            ps = fetch_purchase_status(code)
            p_status = ps["purchaseStatus"]
            d_limit = ps["dailyLimit"]
            is_blocked = (p_status == "suspended") or (
                d_limit is not None and single_dca > 0 and d_limit < single_dca
            )
            if is_blocked:
                if not limit_since:
                    limit_since = TODAY_STR
                    limit_tracker[code] = limit_since
                    new_watches.append({
                        "head": f"[🟡 定投受阻] {code} {name}（{ps['rawStatus']} / 限额 {ps['rawLimit']}）",
                        "body": f"当前申购限额低于单次定投额 <b>¥{single_dca:g}</b>，已启动宪法 B2 90 天连续限购计时器。",
                        "url": official_url
                    })
                blocked_days = days_since(limit_since)
                if blocked_days >= 90:
                    level = "alert"
                    headline = f"连续限购已达 {blocked_days} 天（触发 B2 90天红线 · {ps['rawStatus']} {ps['rawLimit']}）"
                    if blocked_days == 90:
                        new_alerts.append({
                            "head": f"[🔴 宪法 B2 红线] {code} {name} 已连续限购 90 天",
                            "body": f"自 {limit_since} 起持续受阻（当前：{ps['rawStatus']} / {ps['rawLimit']}），请按宪法 B2 条评估替代方案。",
                            "url": official_url
                        })
                else:
                    level = "watch"
                    headline = f"{ps['rawStatus']}（限额 {ps['rawLimit']} < 单次定投 ¥{single_dca:g} · 连续 {blocked_days}/90 天）"
            else:
                if limit_since:
                    del limit_tracker[code]
                    new_watches.append({
                        "head": f"[🟢 恢复定投通道] {code} {name}",
                        "body": f"申购通道已恢复（当前：{ps['rawStatus']} / 限额 {ps['rawLimit']}），自 {limit_since} 起的限购观察已解除。",
                        "url": official_url
                    })
                    limit_since = None
                elif d_limit is not None:
                    headline = f"安全绿灯 · 当前限额 {ps['rawLimit']}（不影响 ¥{single_dca:g} 定投）"
        except Exception as e:
            errors.append(f"{code} 申购限额页抓取异常: {e}")

        if max_drop is not None:
            try:
                nav_date, pct = fetch_latest_daily_change(code)
                daily_drop = pct
                if pct is not None and pct <= -abs(float(max_drop)):
                    level = "alert"
                    headline = f"单日净值变动 {pct}%（超 -{max_drop}% 警戒阈值，请核查违约/降级公告）"
                    new_alerts.append({
                        "head": f"[🔴 波动红线] {code} {name}（{nav_date}）",
                        "body": f"单日变动 <b>{pct}%</b>，超过宪法设定阈值 -{max_drop}%。请按宪法 5.2 节矩阵核查。",
                        "url": official_url
                    })
            except Exception as e:
                errors.append(f"{code} 净值接口异常: {e}")

        try:
            notices = fetch_fund_notices(code, official_url)
            for n in notices:
                n_level, cat = classify_notice(n["title"], custom_kws)
                latest_notices.append({
                    "id": n["id"], "date": n["date"], "fundCode": code, "fundName": name,
                    "category": cat, "title": n["title"],
                    "level": "alert" if n_level == "alert" else ("watch" if n_level in ("watch", "report") else "safe"),
                    "url": official_url, "read": False, "manual": False
                })
                if n["id"] not in seen_ids:
                    seen_ids.add(n["id"])
                    pdf_excerpt = ""
                    if n_level in ("alert", "watch"):
                        pdf_excerpt = extract_pdf_snippet(n.get("pdfUrl"), code)
                    body_html = n["title"] + (f"<br/><span style='color:#1F6E66;'><b>PDF 原文摘录：</b>{pdf_excerpt}</span>" if pdf_excerpt else "")

                    if n_level == "alert":
                        level = "alert"
                        headline = f"触发警戒词：{n['title'][:28]}"
                        new_alerts.append({"head": f"[🔴 警戒线公告] {code} {name}（{n['date']}）", "body": body_html, "url": official_url})
                    elif n_level == "report":
                        if level == "safe":
                            level = "watch"
                            headline = f"新定期报告发布：{n['date']}"
                        new_reports.append({"head": f"[🟢 新报告发布] {code} {name}（{n['date']}）", "body": body_html, "url": official_url})
                    elif n_level == "watch":
                        if level == "safe":
                            level = "watch"
                            headline = f"重点动态：{n['title'][:28]}"
                        new_watches.append({"head": f"[🟡 重点动态] {code} {name}（{n['date']}）", "body": body_html, "url": official_url})
        except Exception as e:
            errors.append(f"{code} 公告接口异常: {e}")
            if level == "safe":
                level = "watch"
                headline = "本次公告抓取失败，待下次重试"

        fund_status[code] = {
            "level": level,
            "purchaseStatus": p_status,
            "dailyLimit": d_limit,
            "limitSince": limit_since,
            "blockedDays": blocked_days,
            "verifiedSource": "live",
            "headline": headline,
            "lastCheck": nav_date or TODAY_STR,
            "dailyDropPct": daily_drop,
            "metricsNote": f"云端自动巡检于 {NOW.strftime('%m-%d %H:%M')}"
        }

    latest_notices.sort(key=lambda x: x["date"], reverse=True)
    with open(STATUS_PATH, "w", encoding="utf-8") as f:
        json.dump({"updated_at": NOW.isoformat(), "errors_count": len(errors), "fundStatus": fund_status, "notices": latest_notices[:30]}, f, ensure_ascii=False, indent=2)
    with open(SEEN_PATH, "w", encoding="utf-8") as f:
        json.dump(sorted(list(seen_ids))[-500:], f, ensure_ascii=False, indent=2)
    with open(LIMIT_TRACKER_PATH, "w", encoding="utf-8") as f:
        json.dump(limit_tracker, f, ensure_ascii=False, indent=2)

    if new_alerts:
        send_qq_email(f"[🔴 警戒线触发] 纪律账本发现 {len(new_alerts)} 项红线预警 ({TODAY_STR})", build_email_html("警戒线触发提醒", "云端哨兵检测到风险信号，请按宪法矩阵核查：", new_alerts + new_reports))
    elif new_reports or new_watches:
        items = new_reports + new_watches
        tag = "新季报/年报" if new_reports else "限购/分红动态"
        send_qq_email(f"[🟢 {tag}] 持仓基金发布 {len(items)} 条重点公告 ({TODAY_STR})", build_email_html(f"持仓基金{tag}摘要", "无需打开基金 App，以下是今日官方有效信息与 PDF 关键条款：", items))

    if errors:
        send_qq_email(f"[⚠️ 哨兵接口异常] 请检查数据源 ({TODAY_STR})", build_email_html("云端哨兵异常自报", "部分公开接口返回异常：", [{"head": "报错明细", "body": "<br/>".join(errors)}]))

    if NOW.day == 1:
        summary = [{"head": f"{f['code']} {f['name']}", "body": f"状态：{fund_status.get(f['code'], {}).get('headline', '正常')}", "url": f.get("official_url")} for f in watchlist.get("funds", [])]
        send_qq_email(f"[🛡️ 月度平安信] 哨兵运行正常 · 上月 6 桶记账提醒 ({TODAY_STR})", build_email_html("月度平安信 · 一切太平", "收到这封信代表哨兵全程存活。", summary))


if __name__ == "__main__":
    main()
