"""
Web Research Agent using LangGraph + DuckDuckGo Search.

Searches the web for a given topic, synthesizes findings, and returns
a structured research report.

Usage:
    python agent.py
    python agent.py --query "最新量子计算进展"
"""

import argparse
import os
import re
import sys
import time
from typing import Annotated, TypedDict

# Fix Windows console encoding for emoji characters
if sys.platform == 'win32':
    sys.stdout.reconfigure(encoding='utf-8')

from dotenv import load_dotenv
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import END, StateGraph
from langgraph.graph.message import add_messages
from ddgs import DDGS
import asyncio

load_dotenv()


class ResearchState(TypedDict):
    messages: Annotated[list, add_messages]
    query: str
    search_results: list[dict]
    report: str


def _parse_search_string(raw_str: str) -> list[dict]:
    results = []
    pattern = r'snippet:\s*(.+?)\s*, title:\s*(.+?)\s*, link:\s*(https?://\S+)\s*'
    matches = re.findall(pattern, raw_str, re.DOTALL)

    for match in matches:
        content, title, url = match
        results.append({
            'content': content.strip(),
            'title': title.strip(),
            'url': url.strip()
        })
    return results

SEARCH_TIMEOUT = int(os.getenv("SEARCH_TIMEOUT", "15"))
SEARCH_BACKEND = os.getenv("SEARCH_BACKEND", "bing")
SEARCH_REGION = os.getenv("SEARCH_REGION", "cn-zh")

SEARCH_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)


def _element_text(el) -> str:
    return " ".join("".join(el.itertext()).split()) if el is not None else ""


def _search_customize(query: str, max_results: int = 8, url: str = "https://www.so.com/s") -> list[dict]:
    """自定义搜索引擎，返回 [{title, url, content}]。"""
    import httpx
    from lxml import etree

    resp = httpx.get(
        url,
        params={"q": query},
        headers={"User-Agent": SEARCH_UA, "Accept-Language": "zh-CN,zh;q=0.9"},
        timeout=SEARCH_TIMEOUT,
        follow_redirects=True,
        trust_env=False,  # 不走系统代理，避免代理返回 502
    )
    resp.raise_for_status()

    tree = etree.HTML(resp.text)
    results = []
    for li in tree.xpath("//li[contains(@class,'res-list')]"):
        links = li.xpath(".//h3[contains(@class,'res-title')]//a")
        if not links:
            continue
        title = _element_text(links[0])
        # data-mdurl 是真实目标地址，避免拿到 so.com/link 跳转链接
        url = links[0].get("data-mdurl") or links[0].get("href") or ""
        if not title or not url.startswith("http"):
            continue
        desc = li.xpath(".//p[contains(@class,'res-desc')]")
        results.append({
            "title": title,
            "url": url,
            "content": _element_text(desc[0] if desc else None),
        })
        if len(results) >= max_results:
            break
    return results


def search_web(state: ResearchState) -> ResearchState:
    print(f"开始搜索: {state['query']}")
    try:
        raw_results = _search_customize(state["query"])
        print(f"自定义搜索引擎搜索到 {len(raw_results)} 条结果")
        return {"search_results": raw_results}
    except Exception as e:
        print(f"自定义搜索引擎时出错: {e}")

    try:
        with DDGS(timeout=SEARCH_TIMEOUT) as ddgs:
            raw_results = ddgs.text(
                state["query"],
                region=SEARCH_REGION,
                max_results=8,
                backend=SEARCH_BACKEND,
            )
    except Exception as e:
        print(f"搜索时出错: {e}")
        return {"search_results": []}

    if isinstance(raw_results, dict):
        raw_results = raw_results.get("results", [])
    elif isinstance(raw_results, str):
        raw_results = _parse_search_string(raw_results)
    elif not isinstance(raw_results, list):
        raw_results = []

    # 统一成 title/url/content 三个字段，供后续报告生成使用
    results = [
        {
            "title": r.get("title", ""),
            "url": r.get("href") or r.get("url") or "",
            "content": r.get("body") or r.get("content") or "",
        }
        for r in raw_results
        if isinstance(r, dict)
    ]
    print(f"搜索到 {len(results)} 条结果")
    return {"search_results": results}


def synthesize_report(state: ResearchState) -> ResearchState:
    print(f"开始综合报告: {state['search_results']}")
    # return {"report": "", "messages": []}
    llm = ChatOpenAI(
        model="qwen3:8b",
        base_url="http://localhost:11434/v1",
        api_key="langchain_learn_arthur",
        temperature=0,
        timeout=300
    )

    try:
        results_text = "\n\n".join(
            f"Source: {r.get('url', 'N/A')}\nTitle: {r.get('title', 'N/A')}\nContent: {r.get('content', '')[:500]}"
            for r in state["search_results"]
        )
        messages = [
            SystemMessage(content="您是一位研究分析师。请将搜索结果综合成一份清晰、结构化的报告，包含：摘要、关键发现（要点）和来源。"),
            HumanMessage(content=f"研究查询: {state['query']}\n\n搜索结果:\n{results_text}"),
        ]
    except Exception as e:
        print(f"解析消息时出错: {e}")
        return {"report": "", "messages": []}

    try:
        response = llm.invoke(messages)
    except Exception as e:
        print(f"综合报告时出错: {e}")
        return {"report": "", "messages": []}
        
    return {"report": response.content, "messages": [response]}


def build_graph() -> StateGraph:
    graph = StateGraph(ResearchState)
    graph.add_node("search", search_web)
    graph.add_node("synthesize", synthesize_report)
    graph.set_entry_point("search")
    graph.add_edge("search", "synthesize")
    graph.add_edge("synthesize", END)
    return graph.compile()


async def main():
    parser = argparse.ArgumentParser(description="Web Research Agent")
    parser.add_argument("--query", default="2026年前言的AI Agent 项目", help="Research query")
    args = parser.parse_args()
    print(f"\n🔍 研究: {args.query}\n")
    
    agent = build_graph()
    result = agent.invoke({"query": args.query, "messages": [], "search_results": [], "report": ""})

    print("=" * 60)
    print("📄 研究报告")
    print("=" * 60)
    print(result["report"])


if __name__ == "__main__":
    asyncio.run(main())
