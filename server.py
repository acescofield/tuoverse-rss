#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
沱书·文存 (tuoverse.com) RSS 桥

用法:
  python3 server.py --host 0.0.0.0 --port 7100

路由:
  /                      使用说明与订阅链接生成器
  /rss/<book_id>         单书章节更新订阅 (book_id 为 8 位编号, 也可粘贴整本书的网址)
  /rss/<id>?content=N    条目附带章节正文, N 为起始页码 (1=从第一章开始)
  /rss/<id>?limit=50     条目数量 (1-100, 默认 20; 全文源默认 100)
  /latest                全站最近更新书籍订阅
"""
import argparse
import email.utils
import html
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

BASE = "https://tuoverse.com"
UA_MOBILE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
             "Mobile/15E148 Safari/604.1")
UA_GOOGLEBOT = "Googlebot/2.1 (+http://www.google.com/bot.html)"

ROOT = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(ROOT, "cache")
META_DIR = os.path.join(CACHE_DIR, "meta")
CH_DIR = os.path.join(CACHE_DIR, "ch")
for d in (META_DIR, CH_DIR):
    os.makedirs(d, exist_ok=True)

META_TTL = 1800          # 书籍元数据缓存 30 分钟
SITEMAP_TTL = 1800       # sitemap 缓存 30 分钟
FETCH_TIMEOUT = 20
POLITENESS = 0.25        # 章节抓取间隔(秒)
TZ_CN = timezone(timedelta(hours=8))

_fetch_lock = threading.Lock()
_last_fetch = 0.0


def polite_sleep():
    global _last_fetch
    with _fetch_lock:
        wait = POLITENESS - (time.time() - _last_fetch)
        if wait > 0:
            time.sleep(wait)
        _last_fetch = time.time()


def fetch(url, binary=False):
    """用 curl 抓取页面(TLS 指纹与真实浏览器一致, 可过 Cloudflare),
    先用移动版 UA, 被拦则换 Googlebot UA 重试。"""
    last_err = None
    for ua in (UA_MOBILE, UA_GOOGLEBOT):
        try:
            polite_sleep()
            p = subprocess.run(
                ["curl", "-s", "-L", "-A", ua, "--compressed",
                 "--max-time", str(FETCH_TIMEOUT), "-w", "\n%{http_code}", url],
                capture_output=True, timeout=FETCH_TIMEOUT + 10)
            raw = p.stdout
            body, _, code = raw.rpartition(b"\n")
            code = code.strip()
            if p.returncode != 0:
                last_err = f"curl exit {p.returncode}"
                continue
            if code in (b"403", b"503", b"429"):
                last_err = f"HTTP {code.decode()}"
                continue
            if not code.startswith(b"2"):
                last_err = f"HTTP {code.decode()}"
                continue
            return body if binary else body.decode("utf-8", "ignore")
        except Exception as e:
            last_err = e
            continue
    raise RuntimeError(f"fetch failed: {url} -> {last_err}")


# ---------------------------------------------------------------- 解析

BOOK_ID_RE = re.compile(r"[0-9a-fA-F]{8}")


def extract_book_id(raw):
    m = BOOK_ID_RE.search(raw or "")
    return m.group(0).lower() if m else None


def parse_book_page(page_html, book_id):
    """从书籍详情页解析元数据。"""
    title = None
    m = re.search(r'"name"\s*:\s*"([^"]+)"', page_html)
    if m:
        title = m.group(1)
    if not title:
        m = re.search(r"<title>《([^》]+)》", page_html)
        if m:
            title = m.group(1)
    author = None
    m = re.search(r'"author"\s*:\s*"([^"]+)"', page_html)
    if m:
        author = m.group(1)
    status = None
    m = re.search(r'"status"\s*:\s*"([^"]+)"', page_html)
    if m:
        status = m.group(1)
    chapter_count = 0
    m = re.search(r'"chapter_count"\s*:\s*(\d+)', page_html)
    if m:
        chapter_count = int(m.group(1))
    date_published = None
    m = re.search(r'"datePublished"\s*:\s*"([^"]+)"', page_html)
    if m:
        date_published = m.group(1)
    date_modified = None
    m = re.search(r'"dateModified"\s*:\s*"([^"]+)"', page_html)
    if m:
        date_modified = m.group(1)
    intro = None
    m = re.search(r'<p class="detail-summary__hook">(.*?)</p>', page_html, re.S)
    if m:
        intro = re.sub(r"<[^>]+>", "", m.group(1)).strip()
    if not title or not chapter_count:
        raise ValueError("无法从页面解析书籍信息")
    return {
        "id": book_id,
        "title": title,
        "author": author or "",
        "status": status or "",
        "chapter_count": chapter_count,
        "date_published": date_published,
        "date_modified": date_modified or date_published,
        "intro": intro or "",
    }


def get_book_meta(book_id):
    path = os.path.join(META_DIR, f"{book_id}.json")
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if time.time() - data.get("fetched_at", 0) < META_TTL:
                return data
        except Exception:
            pass
    page = fetch(f"{BASE}/novel/{book_id}/")
    meta = parse_book_page(page, book_id)
    meta["fetched_at"] = time.time()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    return meta


def parse_chapter_content(ch_html):
    """提取章节正文段落(已转 HTML 段落)。"""
    paras = re.findall(r'<p class="novel-paragraph">(.*?)</p>', ch_html, re.S)
    if not paras:
        m = re.search(r'"articleBody"\s*:\s*"((?:[^"\\]|\\.)*)"', ch_html, re.S)
        if m:
            body = json.loads(f'"{m.group(1)}"')
            paras = [line.strip() for line in body.split("\n") if line.strip()]
    out = []
    for p in paras:
        txt = re.sub(r"<[^>]+>", "", p).strip()
        if txt:
            out.append(f"<p>{html.escape(txt)}</p>")
    return "\n".join(out)


def get_chapter_content(book_id, num):
    """章节正文永久缓存 (已发布章节内容不会变)。"""
    path = os.path.join(CH_DIR, f"{book_id}-{num}.json")
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)["html"]
        except Exception:
            pass
    ch_html = fetch(f"{BASE}/novel/{book_id}/chapter-{num}.html")
    content = parse_chapter_content(ch_html)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"html": content}, f, ensure_ascii=False)
    return content


def get_latest_sitemap():
    path = os.path.join(CACHE_DIR, "latest_sitemap.json")
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if time.time() - data.get("fetched_at", 0) < SITEMAP_TTL:
                return data["items"]
        except Exception:
            pass
    xml = fetch(f"{BASE}/sitemap-novel-latest.xml")
    items = []
    for m in re.finditer(r"<loc>https://tuoverse\.com/novel/([0-9a-f]{8})/</loc>\s*<lastmod>([^<]+)</lastmod>", xml):
        items.append({"id": m.group(1), "lastmod": m.group(2)})
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"fetched_at": time.time(), "items": items}, f)
    return items


# ---------------------------------------------------------------- RSS 生成

def parse_date(s):
    """把 2026-12-14 解析为带时区的 datetime, 失败返回 None。"""
    try:
        return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=TZ_CN)
    except Exception:
        return None


def rfc822(dt):
    return email.utils.format_datetime(dt)


def esc(s):
    return escape(str(s), {'"': "&quot;"})


def build_book_rss(book_id, limit=20, content_from=0):
    meta = get_book_meta(book_id)
    total = meta["chapter_count"]
    if content_from:
        # 全文源: 从第 content_from 页开始取到最新, 默认最多 100 条
        start = max(1, min(int(content_from), total))
        cap = max(1, min(int(limit) or 100, 100))
        pages = list(range(total, start - 1, -1))[:cap]  # 最新在前
    else:
        limit = max(1, min(int(limit), 100, total))
        pages = list(range(total, max(0, total - limit), -1))  # 最新在前

    upd = parse_date(meta.get("date_modified")) or datetime.now(TZ_CN)
    book_url = f"{BASE}/novel/{book_id}/"
    feed_title = f"《{meta['title']}》最新章节 - 沱书·文存"
    desc_parts = [f"作者:{meta['author']}" if meta["author"] else "",
                  f"状态:{meta['status']}" if meta["status"] else "",
                  f"共{total}页"]
    feed_desc = " · ".join(p for p in desc_parts if p)
    if meta.get("intro"):
        feed_desc += " —— " + meta["intro"]

    items_xml = []
    for n in pages:
        link = f"{BASE}/novel/{book_id}/chapter-{n}.html"
        title = f"《{meta['title']}》第{n}页"
        body = ""
        if content_from:
            try:
                body = get_chapter_content(book_id, n)
            except Exception:
                body = ""
        if body:
            description = body
        else:
            description = html.escape(meta["intro"] or f"《{meta['title']}》第{n}页已更新")
        content_tag = (f'<content:encoded><![CDATA[{body}]]></content:encoded>'
                       if body else "")
        items_xml.append(
            "<item>"
            f"<title>{esc(title)}</title>"
            f"<link>{link}</link>"
            f"<guid isPermaLink=\"true\">{link}</guid>"
            f"<pubDate>{rfc822(upd)}</pubDate>"
            f"<description>{description}</description>"
            f"{content_tag}"
            "</item>"
        )

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/" '
        'xmlns:atom="http://www.w3.org/2005/Atom">\n'
        "<channel>\n"
        f"<title>{esc(feed_title)}</title>\n"
        f"<link>{book_url}</link>\n"
        f"<atom:link href=\"http://__HOST__/rss/{book_id}\" rel=\"self\" type=\"application/rss+xml\"/>\n"
        f"<description>{esc(feed_desc)}</description>\n"
        "<language>zh-CN</language>\n"
        f"<lastBuildDate>{rfc822(upd)}</lastBuildDate>\n"
        "<ttl>60</ttl>\n"
        + "\n".join(items_xml) +
        "\n</channel>\n</rss>\n"
    )
    return xml


def build_latest_rss(limit=20):
    items_src = get_latest_sitemap()[:max(1, min(int(limit), 50))]
    now = datetime.now(TZ_CN)
    items_xml = []
    for it in items_src:
        book_id = it["id"]
        try:
            meta = get_book_meta(book_id)
        except Exception:
            continue
        link = f"{BASE}/novel/{book_id}/"
        date = parse_date(it.get("lastmod")) or now
        title = f"《{meta['title']}》{meta['author']} - {meta['status'] or '更新'}"
        desc = (f"《{meta['title']}》{('(' + meta['author'] + ')') if meta['author'] else ''}"
                f" · {meta['status'] or ''} · 共{meta['chapter_count']}页 · "
                f"{it.get('lastmod', '')}更新")
        items_xml.append(
            "<item>"
            f"<title>{esc(title)}</title>"
            f"<link>{link}</link>"
            f"<guid isPermaLink=\"true\">{link}#update-{it.get('lastmod','')}</guid>"
            f"<pubDate>{rfc822(date)}</pubDate>"
            f"<description>{esc(desc + (' —— ' + meta['intro'] if meta.get('intro') else ''))}</description>"
            "</item>"
        )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">\n'
        "<channel>\n"
        "<title>沱书·文存 - 全站最近更新</title>\n"
        f"<link>{BASE}/</link>\n"
        "<atom:link href=\"http://__HOST__/latest\" rel=\"self\" type=\"application/rss+xml\"/>\n"
        "<description>tuoverse.com 最近更新的书籍</description>\n"
        "<language>zh-CN</language>\n"
        f"<lastBuildDate>{rfc822(now)}</lastBuildDate>\n"
        "<ttl>60</ttl>\n"
        + "\n".join(items_xml) +
        "\n</channel>\n</rss>\n"
    )
    return xml


# ---------------------------------------------------------------- 首页

def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


HOME_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>沱书·文存 RSS 订阅桥</title>
<style>
  :root { --ink:#1c1a17; --paper:#f7f4ee; --accent:#8c3b2e; --line:#e3ddd1; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--paper); color:var(--ink);
         font-family:"Songti SC","STSong",SimSun,"Noto Serif CJK SC",serif; }
  .wrap { max-width:760px; margin:0 auto; padding:48px 20px 80px; }
  h1 { font-size:26px; margin:0 0 6px; }
  .sub { color:#6f6a5f; font-size:14px; margin-bottom:28px; }
  h2 { font-size:17px; margin:34px 0 10px; border-left:3px solid var(--accent); padding-left:10px; }
  input, button { font-family:inherit; font-size:15px; padding:10px 12px; border-radius:6px; }
  input { width:100%; border:1px solid var(--line); background:#fff; margin-bottom:10px; }
  button { border:none; background:var(--accent); color:#fff; cursor:pointer; }
  .result { display:none; background:#fff; border:1px solid var(--line); border-radius:8px;
            padding:16px; margin-top:14px; font-size:14px; }
  .result code { display:block; background:var(--paper); padding:8px 10px; border-radius:5px;
                 margin:6px 0 12px; word-break:break-all; font-size:13px; }
  .muted { color:#8a8478; font-size:13px; line-height:1.7; }
  ol li { margin:6px 0; line-height:1.8; }
  code.inline { display:inline; padding:2px 6px; margin:0; }
</style>
</head>
<body>
<div class="wrap">
  <h1>沱书·文存 RSS 订阅桥</h1>
  <p class="sub">tuoverse.com 没有官方 RSS，本站把书籍更新转换成标准 RSS 2.0，供 FreshRSS 等阅读器订阅。</p>

  <h2>生成订阅地址</h2>
  <input id="q" placeholder="粘贴书籍网址，如 https://tuoverse.com/novel/ffee0c5b/ ，或直接输入 8 位编号">
  <button onclick="gen()">生成订阅地址</button>
  <div class="result" id="r">
    <div>书籍编号：<b id="bid"></b></div>
    <div style="margin-top:10px">标准源（章节标题 + 简介）：</div>
    <code id="u1"></code>
    <div>全文源·从头开始（条目含章节正文）：</div>
    <code id="u2"></code>
    <div style="margin-top:8px">全文源起始页码（如 5 = 从第 5 页开始订阅）：</div>
    <input id="start" type="number" min="1" placeholder="5" style="width:120px;margin-bottom:0">
  </div>

  <h2>在 FreshRSS 中添加</h2>
  <ol class="muted">
    <li>本机 FreshRSS：订阅地址用 <code class="inline" id="h-local"></code></li>
    <li>Docker 部署的 FreshRSS：用 <code class="inline" id="h-docker"></code></li>
    <li>局域网其他设备：用 <code class="inline" id="h-lan"></code>（本机 IP 为 <b>__LAN_IP__</b>）</li>
  </ol>

  <h2>全站更新源</h2>
  <p class="muted">订阅最近更新的书籍：<code class="inline" id="h-latest"></code></p>

  <h2>路由说明</h2>
  <ul class="muted">
    <li><code class="inline">/rss/编号</code> — 单书章节更新；编号是书页网址里 <code class="inline">/novel/xxxxxxxx/</code> 的 8 位字符</li>
    <li><code class="inline">/rss/编号?content=N</code> — 条目附带章节全文（正文永久本地缓存），<b>N 为起始页码</b>：content=1 从第一章开始，content=5 从第 5 页开始，一直取到最新（默认最多 100 条）</li>
    <li><code class="inline">/rss/编号?limit=50</code> — 条目数量上限（1-100）；标准源默认 20，全文源默认 100</li>
    <li><code class="inline">/latest</code> — 全站最近更新书籍</li>
  </ul>
  <p class="muted">提示：沱书按「页」发布内容，没有分章标题，因此条目名为「第 N 页」。书籍元数据缓存 30 分钟，FreshRSS 抓取间隔建议 1 小时以上。</p>
</div>
<script>
function gen() {
  var v = document.getElementById('q').value.trim();
  var m = v.match(/[0-9a-fA-F]{8}/);
  if (!m) { alert('未找到 8 位书籍编号，请检查输入'); return; }
  var id = m[0].toLowerCase();
  var base = location.origin;
  var start = parseInt(document.getElementById('start').value, 10);
  var from = (start >= 1) ? start : 1;
  document.getElementById('bid').textContent = id;
  document.getElementById('u1').textContent = base + '/rss/' + id;
  document.getElementById('u2').textContent = base + '/rss/' + id + '?content=' + from;
  document.getElementById('r').style.display = 'block';
}
document.getElementById('h-local').textContent = location.origin + '/rss/编号';
document.getElementById('h-docker').textContent = 'http://host.docker.internal:7100/rss/编号';
document.getElementById('h-lan').textContent = 'http://__LAN_IP__:7100/rss/编号';
document.getElementById('h-latest').textContent = location.origin + '/latest';
</script>
</body>
</html>
"""


# ---------------------------------------------------------------- HTTP 服务

class Handler(BaseHTTPRequestHandler):
    server_version = "TuoverseRSS/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def _send(self, body, ctype="text/html; charset=utf-8", status=200):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        try:
            self.route()
        except BrokenPipeError:
            pass
        except Exception as e:
            try:
                self._send(f"error: {html.escape(str(e))}",
                           "text/plain; charset=utf-8", 502)
            except Exception:
                pass

    def route(self):
        path = self.path.split("?")[0].rstrip("/") or "/"
        query = {}
        if "?" in self.path:
            for kv in self.path.split("?")[1].split("&"):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    query[k] = urllib.parse.unquote(v)

        if path == "/":
            page = (HOME_PAGE
                    .replace("__LAN_IP__", local_ip()))
            self._send(page)
            return

        if path == "/latest":
            limit = int(query.get("limit", "20") or 20)
            rss = build_latest_rss(limit).replace("__HOST__", self.headers.get("Host", "localhost:7100"))
            self._send(rss, "application/rss+xml; charset=utf-8")
            return

        if path.startswith("/rss"):
            raw = path[len("/rss"):].strip("/") or query.get("url", "")
            book_id = extract_book_id(raw)
            if not book_id:
                self._send("未找到有效的书籍编号（应为网址 /novel/xxxxxxxx/ 中的 8 位字符）",
                           "text/plain; charset=utf-8", 404)
                return
            limit = int(query.get("limit", "20") or 20)
            content_raw = query.get("content", "")
            m = re.match(r"^\d+$", content_raw)
            if m:
                content_from = max(1, int(m.group(0)))
            elif content_raw in ("true", "yes"):
                content_from = 1
            else:
                content_from = 0
            if content_from and "limit" not in query:
                limit = 100
            rss = build_book_rss(book_id, limit, content_from)
            rss = rss.replace("__HOST__", self.headers.get("Host", "localhost:7100"))
            self._send(rss, "application/rss+xml; charset=utf-8")
            return

        self._send("not found", "text/plain; charset=utf-8", 404)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=7100)
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"沱书 RSS 桥已启动: http://{args.host}:{args.port}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
