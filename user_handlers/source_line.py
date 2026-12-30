"""Source links under an answer. No ML or database imports: kb_auto, kb_search and their tests
use this without pulling in msg_ai, which needs fastembed."""
import re
from typing import Dict, List


def normalize_source_line(answer: str, messages: List[Dict]) -> str:
    """Replace model-generated author mentions with a verified message link."""
    body_lines = [
        line for line in (answer or "").splitlines()
        if not re.match(r"^\s*(?:Джерело|Источник)\s*:", line, re.IGNORECASE)
    ]
    body = "\n".join(body_lines).rstrip()
    sources = []
    seen_links = set()
    # Messages the answer actually quotes come first.
    cited = [m for m in messages if m.get("link") and m["link"] in body]
    for message in cited + [m for m in messages if m not in cited]:
        link = message.get("link")
        if not link or link in seen_links:
            continue
        seen_links.add(link)
        sources.append(message)
        if len(sources) >= 5:
            break
    if not sources:
        return body

    source_lines = []
    for source in sources:
        date = str(source.get("date") or "")[:10]
        label = f"{date} — {source['link']}" if date else source["link"]
        source_lines.append(f"• {label}")
    suffix = "Джерела з чату:\n" + "\n".join(source_lines)
    return f"{body}\n\n{suffix}" if body else suffix
