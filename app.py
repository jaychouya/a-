
from __future__ import annotations

import html
import json
import os
import re
import threading
import time
import webbrowser
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import akshare as ak
import requests
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse

APP_TITLE = "A股新闻驱动交易台（傻瓜版）"
GOOGLE_NEWS_RSS = "https://news.google.com/rss/search"
CONFIG_PATH = Path(__file__).parent / "config.json"

DEFAULT_CONFIG = {
    "secret_token": "change-me",
    "tracked_topics": ["低空经济", "商业航天", "机器人", "算力", "创新药"],
    "news_refresh_seconds": 60,
    "trading_news_max_age_minutes": 120,
    "min_relevance_score": 75,
    "min_signal_score": 72,
    "trusted_sources": ["证券时报", "上海证券报", "中国证券报", "上证报", "中证报", "财联社", "新华社", "第一财经", "财新", "界面新闻", "澎湃新闻", "证券日报"],
}

PROXY_ENV_KEYS = [
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
]

THEME_STOCKS: Dict[str, List[Dict[str, Any]]] = {
    "低空经济": [
        {"code": "000099", "name": "中信海直", "weight": 94, "reason": "通航运营直接受益"},
        {"code": "002389", "name": "航天彩虹", "weight": 84, "reason": "无人机题材直接相关"},
        {"code": "300696", "name": "爱乐达", "weight": 78, "reason": "航空制造产业链"},
        {"code": "300719", "name": "安达维尔", "weight": 74, "reason": "航维修配套链条"},
    ],
    "商业航天": [
        {"code": "600118", "name": "中国卫星", "weight": 94, "reason": "卫星制造与应用"},
        {"code": "002465", "name": "海格通信", "weight": 84, "reason": "卫星通信终端"},
        {"code": "300045", "name": "华力创通", "weight": 80, "reason": "卫星导航与通信"},
        {"code": "600879", "name": "航天电子", "weight": 76, "reason": "航天电子控制系统"},
    ],
    "机器人": [
        {"code": "300024", "name": "机器人", "weight": 93, "reason": "主营即工业机器人"},
        {"code": "002747", "name": "埃斯顿", "weight": 89, "reason": "工业机器人与伺服"},
        {"code": "300124", "name": "汇川技术", "weight": 78, "reason": "自动化控制链"},
        {"code": "002896", "name": "中大力德", "weight": 76, "reason": "减速器方向"},
    ],
    "算力": [
        {"code": "000977", "name": "浪潮信息", "weight": 92, "reason": "服务器直接受益"},
        {"code": "300308", "name": "中际旭创", "weight": 88, "reason": "光模块核心环节"},
        {"code": "002281", "name": "光迅科技", "weight": 79, "reason": "光通信器件链"},
        {"code": "300502", "name": "新易盛", "weight": 77, "reason": "光模块景气共振"},
    ],
    "创新药": [
        {"code": "603259", "name": "药明康德", "weight": 90, "reason": "CXO景气直接相关"},
        {"code": "300347", "name": "泰格医药", "weight": 84, "reason": "临床CRO方向"},
        {"code": "300760", "name": "迈瑞医疗", "weight": 66, "reason": "器械板块扩散"},
        {"code": "688271", "name": "联影医疗", "weight": 62, "reason": "器械方向联动"},
    ],
}

POSITIVE_WORDS = ["订单", "中标", "突破", "落地", "扩产", "增长", "提速", "推进", "利好", "新高", "超预期"]
NEGATIVE_WORDS = ["下滑", "终止", "减持", "亏损", "诉讼", "处罚", "风险", "回落", "不及预期", "澄清", "拖欠"]

def load_config() -> Dict[str, Any]:
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
        return DEFAULT_CONFIG.copy()
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return DEFAULT_CONFIG.copy()

CONFIG = load_config()

STATE = {
    "generated_at": "",
    "trade_news": [],
    "reference_news": [],
    "decisions": [],
    "status": "初始化中",
}

_FUND_CACHE: Dict[str, Dict[str, Any]] = {}

def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def clean_text(text: Any) -> str:
    s = html.unescape(str(text or ""))
    s = re.sub(r"<[^>]+>", " ", s)
    s = s.replace("\u3000", " ")
    s = re.sub(r"\s+", " ", s)
    return s.strip()

def normalize_text(text: Any) -> str:
    return clean_text(text).lower()

@contextmanager
def without_proxies():
    backup = {k: os.environ.get(k) for k in PROXY_ENV_KEYS if k in os.environ}
    try:
        for k in PROXY_ENV_KEYS:
            os.environ.pop(k, None)
        yield
    finally:
        for k in PROXY_ENV_KEYS:
            os.environ.pop(k, None)
        for k, v in backup.items():
            os.environ[k] = v

def parse_date(text: str) -> Optional[datetime]:
    if not text:
        return None
    text = text.strip()
    fmts = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%a, %d %b %Y %H:%M:%S %Z",
        "%a, %d %b %Y %H:%M:%S %z",
    ]
    for fmt in fmts:
        try:
            dt = datetime.strptime(text, fmt)
            if dt.tzinfo is not None:
                dt = dt.astimezone().replace(tzinfo=None)
            return dt
        except Exception:
            pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except Exception:
        return None

def age_minutes(ts: str) -> Optional[int]:
    dt = parse_date(ts)
    if not dt:
        return None
    return max(0, int((datetime.now() - dt).total_seconds() // 60))

def age_label(ts: str) -> str:
    mins = age_minutes(ts)
    if mins is None:
        return "时间未知"
    if mins <= 10:
        return "10分钟内"
    if mins <= 60:
        return f"{mins}分钟前"
    if mins <= 1440:
        return f"{mins // 60}小时前"
    return f"{mins // 1440}天前"

def source_tier(source: str) -> Tuple[str, int]:
    src = clean_text(source)
    trusted = CONFIG.get("trusted_sources", [])
    if any(x in src for x in trusted):
        return "高可信", 18
    if src:
        return "一般", 6
    return "未知", 0

def detect_themes(text: str) -> List[str]:
    out = []
    text_n = normalize_text(text)
    alias_map = {
        "无人机": "低空经济",
        "通航": "低空经济",
        "eVTOL": "低空经济",
        "卫星": "商业航天",
        "火箭": "商业航天",
        "机器人": "机器人",
        "伺服": "机器人",
        "减速器": "机器人",
        "服务器": "算力",
        "光模块": "算力",
        "液冷": "算力",
        "创新药": "创新药",
        "CXO": "创新药",
        "CRO": "创新药",
    }
    for theme in THEME_STOCKS:
        if theme in text:
            out.append(theme)
    for k, theme in alias_map.items():
        if k.lower() in text_n and theme not in out:
            out.append(theme)
    return out

def to_related_stocks(text: str) -> List[Dict[str, Any]]:
    themes = detect_themes(text)
    bucket: Dict[str, Dict[str, Any]] = {}
    for theme in themes:
        for item in THEME_STOCKS.get(theme, []):
            old = bucket.get(item["code"])
            if old is None or item["weight"] > old["relevance_score"]:
                bucket[item["code"]] = {
                    "code": item["code"],
                    "name": item["name"],
                    "relevance_score": item["weight"],
                    "relevance_level": "高相关" if item["weight"] >= 85 else "中相关" if item["weight"] >= 70 else "低相关",
                    "reason": f"{theme}：{item['reason']}",
                }
    return sorted(bucket.values(), key=lambda x: x["relevance_score"], reverse=True)

def text_sentiment(text: str) -> int:
    score = 0
    for w in POSITIVE_WORDS:
        if w in text:
            score += 6
    for w in NEGATIVE_WORDS:
        if w in text:
            score -= 8
    return max(-25, min(25, score))

def quote_symbol(code: str) -> str:
    if code.startswith(("6", "9", "5")):
        return f"sh{code}"
    if code.startswith(("8", "4")):
        return f"bj{code}"
    return f"sz{code}"

def fetch_prices(codes: List[str]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    if not codes:
        return result
    chunks = [codes[i:i+30] for i in range(0, len(codes), 30)]
    for chunk in chunks:
        syms = ",".join(quote_symbol(x) for x in chunk)
        url = f"https://qt.gtimg.cn/q={syms}"
        try:
            with without_proxies():
                resp = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
            resp.raise_for_status()
            for line in resp.text.split(";"):
                line = line.strip()
                if not line or "=" not in line:
                    continue
                _, right = line.split("=", 1)
                payload = right.strip().strip('"')
                parts = payload.split("~")
                if len(parts) < 5:
                    continue
                code = parts[2].strip()
                price = float(parts[3]) if parts[3] else 0.0
                prev = float(parts[4]) if parts[4] else 0.0
                change_pct = ((price - prev) / prev * 100) if prev else 0.0
                result[code] = {"latest_price": round(price, 2), "change_pct": round(change_pct, 2), "quote_note": "实时"}
        except Exception:
            pass
    for code in codes:
        if code in result:
            continue
        try:
            end_date = datetime.now().strftime("%Y%m%d")
            start_date = (datetime.now() - timedelta(days=7)).strftime("%Y%m%d")
            df = ak.stock_zh_a_hist(symbol=code, period="daily", start_date=start_date, end_date=end_date, adjust="qfq")
            if not df.empty:
                close = float(df["收盘"].iloc[-1])
                prev = float(df["收盘"].iloc[-2]) if len(df) >= 2 else close
                change_pct = ((close - prev) / prev * 100) if prev else 0.0
                result[code] = {"latest_price": round(close, 2), "change_pct": round(change_pct, 2), "quote_note": "最近收盘价"}
        except Exception:
            pass
    return result

def get_fundamental(code: str) -> Dict[str, Any]:
    cached = _FUND_CACHE.get(code)
    if cached and (time.time() - cached["_ts"] < 21600):
        return cached
    res = {
        "industry": "未分类",
        "roe": None,
        "revenue_growth": None,
        "profit_growth": None,
        "gross_margin": None,
        "debt_ratio": None,
        "cashflow_ratio": None,
        "fundamental_score": 50,
        "fundamental_verdict": "可观察",
        "fundamental_reasons": [],
        "fundamental_risks": [],
        "_ts": time.time(),
    }
    try:
        info = ak.stock_individual_info_em(symbol=code)
        for _, row in info.iterrows():
            if str(row["item"]) == "行业":
                res["industry"] = clean_text(row["value"])
    except Exception:
        pass
    try:
        fin = ak.stock_financial_analysis_indicator(symbol=code, start_year=str(datetime.now().year - 2))
        if not fin.empty:
            last = fin.iloc[-1].to_dict()
            res["roe"] = float(last["净资产收益率(%)"]) if last.get("净资产收益率(%)") not in (None, "") else None
            res["revenue_growth"] = float(last["主营业务收入增长率(%)"]) if last.get("主营业务收入增长率(%)") not in (None, "") else None
            res["profit_growth"] = float(last["净利润增长率(%)"]) if last.get("净利润增长率(%)") not in (None, "") else None
            res["gross_margin"] = float(last["销售毛利率(%)"]) if last.get("销售毛利率(%)") not in (None, "") else None
            res["debt_ratio"] = float(last["资产负债率(%)"]) if last.get("资产负债率(%)") not in (None, "") else None
            res["cashflow_ratio"] = float(last["经营现金净流量对负债比率(%)"]) if last.get("经营现金净流量对负债比率(%)") not in (None, "") else None
    except Exception:
        pass

    score = 50
    reasons = []
    risks = []

    roe = res["roe"]
    rg = res["revenue_growth"]
    pg = res["profit_growth"]
    gm = res["gross_margin"]
    dr = res["debt_ratio"]
    cf = res["cashflow_ratio"]

    if roe is not None:
        if roe >= 15:
            score += 12; reasons.append(f"ROE 较高（{roe:.1f}%）")
        elif roe < 8:
            score -= 10; risks.append(f"ROE 偏弱（{roe:.1f}%）")
    if rg is not None:
        if rg >= 15:
            score += 10; reasons.append(f"营收增长较好（{rg:.1f}%）")
        elif rg < 0:
            score -= 10; risks.append(f"营收增长为负（{rg:.1f}%）")
    if pg is not None:
        if pg >= 15:
            score += 10; reasons.append(f"净利增长较好（{pg:.1f}%）")
        elif pg < 0:
            score -= 10; risks.append(f"净利增长为负（{pg:.1f}%）")
    if gm is not None:
        if gm >= 30:
            score += 8; reasons.append(f"毛利率较高（{gm:.1f}%）")
        elif gm < 10:
            score -= 6; risks.append(f"毛利率偏低（{gm:.1f}%）")
    if dr is not None:
        if dr >= 70:
            score -= 8; risks.append(f"资产负债率偏高（{dr:.1f}%）")
        elif dr <= 45:
            score += 4; reasons.append(f"资产负债率相对健康（{dr:.1f}%）")
    if cf is not None:
        if cf > 0:
            score += 5; reasons.append(f"经营现金流覆盖较好（{cf:.1f}%）")
        else:
            score -= 6; risks.append("经营现金流对负债支撑偏弱")

    score = max(0, min(100, score))
    verdict = "适合重点跟踪" if score >= 75 else "可观察" if score >= 55 else "暂不适合买入"
    res["fundamental_score"] = score
    res["fundamental_verdict"] = verdict
    res["fundamental_reasons"] = reasons
    res["fundamental_risks"] = risks
    res["_ts"] = time.time()
    _FUND_CACHE[code] = res
    return res

def build_decisions(trade_news: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    bucket: Dict[str, Dict[str, Any]] = {}
    for item in trade_news:
        for stk in item["related_stocks"]:
            cur = bucket.get(stk["code"])
            if cur is None:
                cur = {"code": stk["code"], "name": stk["name"], "news_count": 0, "relevance_score": stk["relevance_score"], "reasons": [], "risks": []}
                bucket[stk["code"]] = cur
            cur["news_count"] += 1
            cur["relevance_score"] = max(cur["relevance_score"], stk["relevance_score"])
            if item["sentiment_score"] > 0 and "新闻情绪偏正面" not in cur["reasons"]:
                cur["reasons"].append("新闻情绪偏正面")
            if item["sentiment_score"] < 0 and "新闻文本包含风险词" not in cur["risks"]:
                cur["risks"].append("新闻文本包含风险词")

    prices = fetch_prices(list(bucket.keys()))
    decisions = []
    for code, item in bucket.items():
        fund = get_fundamental(code)
        price = prices.get(code, {})
        news_score = min(100, int(item["relevance_score"] + min(item["news_count"] * 3, 12)))
        final_score = int(news_score * 0.55 + fund["fundamental_score"] * 0.45)
        should_buy = final_score >= int(CONFIG.get("min_signal_score", 72)) and fund["fundamental_score"] >= 60
        verdict = "可以买入候选" if should_buy else "继续观察" if final_score >= 55 else "暂不买入"
        reasons = (item["reasons"] + fund["fundamental_reasons"])[:6]
        risks = (item["risks"] + fund["fundamental_risks"])[:6]
        if news_score < 80:
            risks.append("新闻强度还不够高")
        decisions.append({
            "code": code,
            "name": item["name"],
            "latest_price": price.get("latest_price"),
            "change_pct": price.get("change_pct"),
            "quote_note": price.get("quote_note", "未获取"),
            "news_score": news_score,
            "fundamental_score": fund["fundamental_score"],
            "final_score": final_score,
            "verdict": verdict,
            "should_buy": should_buy,
            "industry": fund["industry"],
            "news_count": item["news_count"],
            "roe": fund["roe"],
            "revenue_growth": fund["revenue_growth"],
            "profit_growth": fund["profit_growth"],
            "gross_margin": fund["gross_margin"],
            "debt_ratio": fund["debt_ratio"],
            "cashflow_ratio": fund["cashflow_ratio"],
            "fundamental_verdict": fund["fundamental_verdict"],
            "reasons": reasons,
            "risks": risks,
        })
    decisions.sort(key=lambda x: x["final_score"], reverse=True)
    return decisions

def fetch_public_news_once() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], str]:
    trade_news = []
    reference_news = []
    seen = set()
    age_limit = int(CONFIG.get("trading_news_max_age_minutes", 120))
    min_relevance = int(CONFIG.get("min_relevance_score", 75))
    topics = CONFIG.get("tracked_topics", [])

    for topic in topics[:6]:
        try:
            url = f"{GOOGLE_NEWS_RSS}?q={quote(topic)}&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
            with without_proxies():
                resp = requests.get(url, timeout=12, headers={"User-Agent": "Mozilla/5.0"})
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
            channel = root.find("channel")
            if channel is None:
                continue
            for idx, node in enumerate(channel.findall("item")[:10], start=1):
                title = clean_text(node.findtext("title") or "")
                summary = clean_text(node.findtext("description") or "")
                source = clean_text(node.findtext("source") or "Google News")
                published_at = clean_text(node.findtext("pubDate") or now_str())
                url_link = clean_text(node.findtext("link") or "")
                key = normalize_text(title)
                if not key or key in seen:
                    continue
                seen.add(key)
                full_text = f"{title} {summary}"
                related = to_related_stocks(full_text)
                tier_name, _ = source_tier(source)
                age_m = age_minutes(published_at)
                sentiment = text_sentiment(full_text)
                tradable = bool(
                    related
                    and max(x["relevance_score"] for x in related) >= min_relevance
                    and age_m is not None
                    and age_m <= age_limit
                    and tier_name == "高可信"
                )
                record = {
                    "id": f"{topic}-{idx}-{int(time.time())}",
                    "title": title,
                    "summary": summary,
                    "source": source,
                    "published_at": published_at,
                    "age_label": age_label(published_at),
                    "source_tier": tier_name,
                    "url": url_link,
                    "themes": detect_themes(full_text),
                    "related_stocks": related[:4],
                    "sentiment_score": sentiment,
                    "sentiment_label": "偏多" if sentiment > 0 else "偏空" if sentiment < 0 else "中性",
                    "tradable": tradable,
                    "reject_reason": None if tradable else ("来源可信度不足" if tier_name != "高可信" else "新闻太旧" if (age_m is None or age_m > age_limit) else "股票相关度不足"),
                }
                if tradable:
                    trade_news.append(record)
                else:
                    reference_news.append(record)
        except Exception:
            continue

    trade_news.sort(key=lambda x: parse_date(x["published_at"]) or datetime.min, reverse=True)
    reference_news.sort(key=lambda x: parse_date(x["published_at"]) or datetime.min, reverse=True)
    return trade_news[:30], reference_news[:30], "公开源轮询完成"

def refresh_loop():
    while True:
        try:
            trade_news, reference_news, status = fetch_public_news_once()
            STATE["trade_news"] = trade_news
            STATE["reference_news"] = reference_news
            STATE["decisions"] = build_decisions(trade_news)
            STATE["generated_at"] = now_str()
            STATE["status"] = status
        except Exception as exc:
            STATE["generated_at"] = now_str()
            STATE["status"] = f"刷新失败: {exc}"
        time.sleep(int(CONFIG.get("news_refresh_seconds", 60)))

def ingest_news(item: Dict[str, Any]) -> Dict[str, Any]:
    full_text = f"{item.get('title','')} {item.get('summary','')}"
    related = to_related_stocks(full_text)
    source = clean_text(item.get("source", "实时推送"))
    published_at = clean_text(item.get("published_at", now_str()))
    tier_name, _ = source_tier(source)
    age_m = age_minutes(published_at)
    tradable = bool(
        related
        and max(x["relevance_score"] for x in related) >= int(CONFIG.get("min_relevance_score", 75))
        and age_m is not None
        and age_m <= int(CONFIG.get("trading_news_max_age_minutes", 120))
        and tier_name == "高可信"
    )
    sentiment = text_sentiment(full_text)
    record = {
        "id": f"manual-{int(time.time()*1000)}",
        "title": clean_text(item.get("title", "")),
        "summary": clean_text(item.get("summary", "")),
        "source": source,
        "published_at": published_at,
        "age_label": age_label(published_at),
        "source_tier": tier_name,
        "url": clean_text(item.get("url", "")),
        "themes": detect_themes(full_text),
        "related_stocks": related[:4],
        "sentiment_score": sentiment,
        "sentiment_label": "偏多" if sentiment > 0 else "偏空" if sentiment < 0 else "中性",
        "tradable": tradable,
        "reject_reason": None if tradable else "未通过交易质量门槛",
    }
    if tradable:
        STATE["trade_news"].insert(0, record)
        STATE["trade_news"] = STATE["trade_news"][:30]
    else:
        STATE["reference_news"].insert(0, record)
        STATE["reference_news"] = STATE["reference_news"][:30]
    STATE["decisions"] = build_decisions(STATE["trade_news"])
    STATE["generated_at"] = now_str()
    return record

app = FastAPI(title=APP_TITLE)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"])

@app.on_event("startup")
def startup_event():
    threading.Thread(target=refresh_loop, daemon=True).start()
    def open_browser():
        time.sleep(2)
        try:
            webbrowser.open("http://127.0.0.1:8000")
        except Exception:
            pass
    threading.Thread(target=open_browser, daemon=True).start()

@app.get("/api/state")
def get_state():
    return {
        "generated_at": STATE["generated_at"] or now_str(),
        "status": STATE["status"],
        "config": {
            "tracked_topics": CONFIG.get("tracked_topics", []),
            "news_refresh_seconds": CONFIG.get("news_refresh_seconds"),
            "trading_news_max_age_minutes": CONFIG.get("trading_news_max_age_minutes"),
            "min_signal_score": CONFIG.get("min_signal_score"),
        },
        "trade_news": STATE["trade_news"],
        "reference_news": STATE["reference_news"],
        "decisions": STATE["decisions"],
    }

@app.post("/api/refresh")
def manual_refresh():
    trade_news, reference_news, status = fetch_public_news_once()
    STATE["trade_news"] = trade_news
    STATE["reference_news"] = reference_news
    STATE["decisions"] = build_decisions(trade_news)
    STATE["generated_at"] = now_str()
    STATE["status"] = status
    return {"ok": True, "generated_at": STATE["generated_at"]}

@app.post("/api/ingest/news")
def api_ingest_news(payload: Dict[str, Any], x_signal_token: Optional[str] = Header(default=None)):
    if x_signal_token != CONFIG.get("secret_token"):
        raise HTTPException(status_code=401, detail="token 无效")
    record = ingest_news(payload)
    return {"ok": True, "record": record}

INDEX_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>A股新闻驱动交易台（傻瓜版）</title>
<style>
:root{--text:#0f172a;--muted:#64748b;--line:#e2e8f0;--blue:#2563eb}
*{box-sizing:border-box} body{margin:0;background:linear-gradient(180deg,#f8fbff 0%,#eef4ff 45%,#f8fafc 100%);font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;color:var(--text)}
.wrap{max-width:1240px;margin:0 auto;padding:14px}.hero,.card{background:rgba(255,255,255,.94);border:1px solid rgba(255,255,255,.75);border-radius:24px;box-shadow:0 12px 40px rgba(15,23,42,.08)}.hero{padding:18px}.card{padding:16px}
h1{margin:6px 0 8px;font-size:30px} h2{margin:0;font-size:22px}.muted{color:var(--muted)} .small{font-size:12px;color:var(--muted)}
.badge{display:inline-flex;align-items:center;gap:6px;border-radius:999px;padding:8px 12px;font-size:12px}.dark{background:#0f172a;color:#fff}.ok{background:#ecfdf5;color:#047857}.soft{background:#f1f5f9;color:#475569}.warn{background:#fffbeb;color:#b45309}.red{background:#fff1f2;color:#b91c1c}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-top:16px}.stat{background:#f8fafc;border:1px solid var(--line);border-radius:18px;padding:14px}.stat .num{font-size:30px;font-weight:800;margin-top:6px}
.grid{display:grid;grid-template-columns:1.1fr .9fr;gap:16px;margin-top:16px}.stack{display:flex;flex-direction:column;gap:12px}
.news-card,.decision-card{border:1px solid var(--line);background:#fff;border-radius:18px;padding:14px}.meta{display:flex;flex-wrap:wrap;gap:8px;color:var(--muted);font-size:12px}.tag{display:inline-flex;align-items:center;padding:6px 10px;border-radius:999px;background:#f8fafc;border:1px solid var(--line);font-size:12px}
.toolbar{display:flex;gap:10px;flex-wrap:wrap;margin-top:12px} button{border:none;border-radius:14px;padding:11px 14px;font-size:14px;font-weight:700;cursor:pointer;background:#2563eb;color:#fff}.secondary{background:#eef2ff;color:#1f2937}
.kv{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;background:#f8fafc;border-radius:16px;padding:12px;margin-top:10px}.pill-hi{background:#dcfce7;color:#166534}.pill-mid{background:#fef3c7;color:#92400e}.pill-low{background:#e2e8f0;color:#475569}
@media (max-width:960px){.grid{grid-template-columns:1fr}.stats{grid-template-columns:repeat(2,1fr)}.kv{grid-template-columns:repeat(2,1fr)}}@media (max-width:640px){.stats,.kv{grid-template-columns:1fr}}
</style>
</head>
<body>
<div class="wrap">
  <div class="hero">
    <div class="badge dark">A股新闻交易台 / 双击即用</div>
    <h1>A股新闻驱动交易台（傻瓜版）</h1>
    <div class="muted">下载、解压、双击就能打开。只有“来源可信 + 时间够新 + 能映射股票 + 相关度够高”的新闻，才进入交易候选。每只股票都会给出基本面买入结论。</div>
    <div class="toolbar">
      <button onclick="manualRefresh()">立即抓取新闻</button>
      <button class="secondary" onclick="refreshData()">只刷新页面</button>
    </div>
    <div id="topBadges" class="toolbar"></div>
  </div>

  <div class="stats">
    <div class="stat"><div class="small">交易候选新闻</div><div id="statTradeNews" class="num">-</div></div>
    <div class="stat"><div class="small">参考新闻</div><div id="statRefNews" class="num">-</div></div>
    <div class="stat"><div class="small">买入判断股票</div><div id="statDecisions" class="num">-</div></div>
    <div class="stat"><div class="small">可买入候选</div><div id="statBuy" class="num">-</div></div>
  </div>

  <div class="grid">
    <div class="stack">
      <div class="card">
        <h2>交易候选新闻</h2>
        <div class="small" style="margin-top:6px;">通过质量门槛：来源可信、发布时间足够新、可映射股票、相关度足够高。</div>
        <div id="tradeNewsList" class="stack" style="margin-top:12px;"></div>
      </div>
      <div class="card">
        <h2>参考新闻（不参与交易）</h2>
        <div class="small" style="margin-top:6px;">这些新闻会展示出来，但不会进入买入判断，避免把弱相关旧闻当成交易信号。</div>
        <div id="refNewsList" class="stack" style="margin-top:12px;"></div>
      </div>
    </div>

    <div class="stack">
      <div class="card">
        <h2>股票是否值得买</h2>
        <div class="small" style="margin-top:6px;">新闻强度和基本面分开看，再给出最终买入结论。</div>
        <div id="decisionList" class="stack" style="margin-top:12px;"></div>
      </div>
    </div>
  </div>
</div>

<script>
function esc(s){return String(s??"").replaceAll("&","&amp;").replaceAll("<","&lt;").replaceAll(">","&gt;").replaceAll('"',"&quot;").replaceAll("'","&#39;")}
function fmtPct(v){if(v===null||v===undefined||Number.isNaN(Number(v))) return "-"; return Number(v).toFixed(1)+"%";}
function fmtDelta(v){if(v===null||v===undefined||Number.isNaN(Number(v))) return "-"; const n=Number(v); return `${n>=0?"+":""}${n.toFixed(2)}%`;}
function verdictClass(buy, score){ if (buy) return "tag pill-hi"; if (score >= 55) return "tag pill-mid"; return "tag pill-low"; }

async function refreshData(){
  const res = await fetch('/api/state',{cache:'no-store'});
  const data = await res.json();
  document.getElementById('statTradeNews').textContent = data.trade_news.length;
  document.getElementById('statRefNews').textContent = data.reference_news.length;
  document.getElementById('statDecisions').textContent = data.decisions.length;
  document.getElementById('statBuy').textContent = data.decisions.filter(x=>x.should_buy).length;
  document.getElementById('topBadges').innerHTML = `
    <div class="badge ok">更新时间：${esc(data.generated_at)}</div>
    <div class="badge soft">跟踪主题：${esc((data.config.tracked_topics||[]).join("、"))}</div>
    <div class="badge soft">交易新闻最大时效：${esc(data.config.trading_news_max_age_minutes)} 分钟</div>
    <div class="badge ${String(data.status).includes('失败')?'warn':'soft'}">${esc(data.status)}</div>
  `;

  const tradeHtml = data.trade_news.map(item => `
    <div class="news-card">
      <div class="meta">
        <span>${esc(item.source)}</span><span>•</span><span>${esc(item.published_at)}</span>
        <span class="tag">${esc(item.age_label)}</span>
        <span class="tag">${esc(item.source_tier)}</span>
        <span class="tag">${esc(item.sentiment_label)}</span>
      </div>
      <div style="font-size:18px;font-weight:800;margin-top:8px;">${esc(item.title)}</div>
      <div class="muted" style="margin-top:8px;line-height:1.7;">${esc(item.summary)}</div>
      <div class="kv">
        ${(item.related_stocks||[]).map(stk=>`<div><div class="small">${esc(stk.code)} ${esc(stk.name)}</div><div style="font-weight:800;margin-top:4px;">${esc(stk.relevance_score)}</div><div class="small">${esc(stk.reason)}</div></div>`).join('')}
      </div>
    </div>
  `).join('');
  document.getElementById('tradeNewsList').innerHTML = tradeHtml || '<div class="news-card muted">暂时没有通过质量门槛的交易候选新闻。</div>';

  const refHtml = data.reference_news.slice(0,15).map(item => `
    <div class="news-card">
      <div class="meta">
        <span>${esc(item.source)}</span><span>•</span><span>${esc(item.published_at)}</span>
        <span class="tag">${esc(item.age_label)}</span>
        <span class="tag">${esc(item.source_tier)}</span>
      </div>
      <div style="font-size:16px;font-weight:800;margin-top:8px;">${esc(item.title)}</div>
      <div class="muted" style="margin-top:8px;line-height:1.7;">${esc(item.summary)}</div>
      <div class="badge red" style="margin-top:10px;">未进入交易候选：${esc(item.reject_reason || "未通过质量门槛")}</div>
    </div>
  `).join('');
  document.getElementById('refNewsList').innerHTML = refHtml || '<div class="news-card muted">暂无参考新闻。</div>';

  const decisionHtml = data.decisions.map(d => `
    <div class="decision-card">
      <div style="display:flex;justify-content:space-between;gap:10px;align-items:flex-start;">
        <div>
          <div style="font-size:18px;font-weight:800;">${esc(d.code)} ${esc(d.name)}</div>
          <div class="small" style="margin-top:4px;">${esc(d.industry || "未分类")} · ${esc(d.quote_note || "价格来源未知")}</div>
        </div>
        <div style="text-align:right;">
          <div style="font-size:30px;font-weight:900;">${esc(d.final_score)}</div>
          <div class="${verdictClass(d.should_buy, d.final_score)}">${esc(d.verdict)}</div>
        </div>
      </div>

      <div class="kv">
        <div><div class="small">最新价</div><div style="font-weight:800;margin-top:4px;">${d.latest_price==null?'-':esc(d.latest_price)}</div></div>
        <div><div class="small">涨跌幅</div><div style="font-weight:800;margin-top:4px;">${fmtDelta(d.change_pct)}</div></div>
        <div><div class="small">新闻分</div><div style="font-weight:800;margin-top:4px;">${esc(d.news_score)}</div></div>
        <div><div class="small">基本面分</div><div style="font-weight:800;margin-top:4px;">${esc(d.fundamental_score)}</div></div>
      </div>

      <div class="kv" style="margin-top:12px;">
        <div><div class="small">ROE</div><div style="font-weight:800;margin-top:4px;">${fmtPct(d.roe)}</div></div>
        <div><div class="small">营收增长</div><div style="font-weight:800;margin-top:4px;">${fmtPct(d.revenue_growth)}</div></div>
        <div><div class="small">净利增长</div><div style="font-weight:800;margin-top:4px;">${fmtPct(d.profit_growth)}</div></div>
        <div><div class="small">毛利率</div><div style="font-weight:800;margin-top:4px;">${fmtPct(d.gross_margin)}</div></div>
      </div>

      <div style="margin-top:12px;font-size:14px;font-weight:700;">基本面结论：${esc(d.fundamental_verdict)}</div>
      <div class="small" style="margin-top:8px;">支持理由</div>
      <div style="margin-top:6px;line-height:1.8;">${(d.reasons||[]).map(x=>'• '+esc(x)).join('<br>') || '-'}</div>
      <div class="small" style="margin-top:10px;">风险提示</div>
      <div style="margin-top:6px;line-height:1.8;">${(d.risks||[]).map(x=>'• '+esc(x)).join('<br>') || '-'}</div>
    </div>
  `).join('');
  document.getElementById('decisionList').innerHTML = decisionHtml || '<div class="decision-card muted">暂无可以买入判断的股票。</div>';
}

async function manualRefresh(){
  await fetch('/api/refresh',{method:'POST'});
  await refreshData();
}

refreshData();
setInterval(refreshData, 3000);
</script>
</body>
</html>
"""

app = FastAPI(title=APP_TITLE)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"])

@app.on_event("startup")
def startup_event():
    threading.Thread(target=refresh_loop, daemon=True).start()
    def open_browser():
        time.sleep(2)
        try:
            webbrowser.open("http://127.0.0.1:8000")
        except Exception:
            pass
    threading.Thread(target=open_browser, daemon=True).start()

@app.get("/api/state")
def get_state():
    return {
        "generated_at": STATE["generated_at"] or now_str(),
        "status": STATE["status"],
        "config": {
            "tracked_topics": CONFIG.get("tracked_topics", []),
            "news_refresh_seconds": CONFIG.get("news_refresh_seconds"),
            "trading_news_max_age_minutes": CONFIG.get("trading_news_max_age_minutes"),
            "min_signal_score": CONFIG.get("min_signal_score"),
        },
        "trade_news": STATE["trade_news"],
        "reference_news": STATE["reference_news"],
        "decisions": STATE["decisions"],
    }

@app.post("/api/refresh")
def manual_refresh():
    trade_news, reference_news, status = fetch_public_news_once()
    STATE["trade_news"] = trade_news
    STATE["reference_news"] = reference_news
    STATE["decisions"] = build_decisions(trade_news)
    STATE["generated_at"] = now_str()
    STATE["status"] = status
    return {"ok": True, "generated_at": STATE["generated_at"]}

@app.post("/api/ingest/news")
def api_ingest_news(payload: Dict[str, Any], x_signal_token: Optional[str] = Header(default=None)):
    if x_signal_token != CONFIG.get("secret_token"):
        raise HTTPException(status_code=401, detail="token 无效")
    record = ingest_news(payload)
    return {"ok": True, "record": record}

@app.get("/", response_class=HTMLResponse)
def index():
    return INDEX_HTML
