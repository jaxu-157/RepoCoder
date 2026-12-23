"""Bounded official help lookup. Only constant query strings leave the machine."""
import os
import re
from functools import lru_cache
from time import time
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from app.security.net_policy import public_url
from .skills import canonical, guidance

DOCS = {
    "notepad":"https://support.microsoft.com/en-us/windows/apps/help-in-notepad",
    "calculator":"https://support.microsoft.com/en-us/windows/apps/use-the-calculator-in-windows",
    "explorer":"https://support.microsoft.com/en-us/windows/find-and-open-file-explorer-ef370130-1cca-9dc5-e0df-2f7416fe1cb1",
    "browser":"https://support.microsoft.com/en-us/microsoft-edge/keyboard-shortcuts-in-microsoft-edge-50d3edab-30d9-c7e4-21ce-37fe2713cfad",
}
TOPICS = {
    "tabs":"new tab shortcut",
    "table":"formatting tables",
    "buttons":"standard mode buttons",
    "shortcuts":"keyboard shortcuts",
    "save":"save file dialog",
    "files":"file explorer address bar",
    "find":"find in page",
    "help":"Windows 11 how to use",
}


def permitted(request):
    return os.getenv("REPOCODER_DESKTOP_DOCS", "1") == "1" and not re.search(
        r"离线|不联网|(?:禁|不|勿|无需|别|不得).{0,18}(?:联网|网络|上网|外网)|(?:仅|只).{0,10}(?:桌面|本地)|offline|desktop.only|(?:no|without|never|don't|do not).{0,25}(?:network|internet|online)", request,re.I)


@lru_cache(maxsize=64)
def fetch(app,topic,search,bucket):
    url = "https://learn.microsoft.com/api/search" if search else DOCS.get(app)
    if not url or not public_url(url):
        raise ValueError("官方帮助地址不可用")
    query_app = re.sub(r"[^a-zA-Z0-9 _-]", " ", app).strip()[:32] or "Windows"
    params = {"search":f"Windows {query_app} {TOPICS[topic]}","locale":"en-us","$top":15} if search else None
    with httpx.stream("GET",url,params=params,timeout=5,follow_redirects=False) as res:
        res.raise_for_status()
        data = bytearray()
        for chunk in res.iter_bytes(16384):
            data.extend(chunk)
            if len(data)>1500000:
                raise ValueError("帮助页面过大")
    if search:
        import json
        return [{"title":str(r.get("title"))[:120],"summary":str(r.get("description"))[:320],"url":r["url"]}
                for r in json.loads(data)["results"]
                if urlparse(r.get("url","")).hostname=="learn.microsoft.com" and r["url"].startswith("https://")][:4]
    soup = BeautifulSoup(bytes(data),"html.parser")
    text = (soup.find("article") or soup.find("main") or soup).get_text(" ",strip=True)
    pos = text.lower().find(TOPICS[topic].split()[0]) if topic!="help" else 0
    return text[max(0,pos-250):max(0,pos-250)+1700]


def manual(app,topic="help",search=False,online=False):
    raw_app = (app or "").strip()
    try:
        key = canonical(raw_app)
        local_tips = guidance(key)
    except ValueError:
        key = raw_app.lower() or "windows"
        local_tips = ""
    if topic not in TOPICS:
        raise ValueError("topic: help/tabs/table/buttons/shortcuts/save/files/find")
    result = dict(local=local_tips, source=DOCS.get(key, "https://learn.microsoft.com"), online=False)
    if online:
        try:
            result["untrusted_reference"] = fetch(key,topic,search or key not in DOCS,int(time()//3600))
            result["online"] = True
            if (search or key not in DOCS) and not result["untrusted_reference"]:
                result["note"] = "没有匹配该软件的官方搜索结果，不推断操作。"
        except (ValueError,httpx.HTTPError,KeyError,TypeError,AttributeError):
            result["error"] = "官方资料不可用，仅返回本地技巧"
    return result
