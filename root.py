import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import re
import sys
import textwrap
import threading
import time
from urllib.parse import parse_qs, quote_plus, unquote, urlparse
import webbrowser
from bs4 import BeautifulSoup
import requests

URL = "https://html.duckduckgo.com/html/"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://html.duckduckgo.com/",
}
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")

BOLD = "\033[1m"
CYAN = "\033[1;36m"
DIM = "\033[2m"
GREEN = "\033[1;32m"
RESET = "\033[0m"
SPINNER_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]


def enable_windows_ansi() -> None:
    if os.name == "nt":
        os.system("")


class Spinner:
    def __init__(self, message: str = "Thinking...") -> None:
        self.message = message
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._enabled = sys.stdout.isatty()

    def _run(self) -> None:
        idx = 0
        while not self._stop_event.is_set():
            frame = SPINNER_FRAMES[idx % len(SPINNER_FRAMES)]
            print(f"\r{DIM}{frame} {self.message}{RESET}", end="", flush=True)
            idx += 1
            time.sleep(0.08)
        clear_len = len(self.message) + 4
        print(f"\r{' ' * clear_len}\r", end="", flush=True)

    def start(self) -> None:
        if not self._enabled:
            return
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if not self._enabled:
            return
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=0.5)


def clean_url(raw_href: str) -> str:
    if not raw_href:
        return ""
    if raw_href.startswith("//"):
        raw_href = "https:" + raw_href
    parsed = urlparse(raw_href)
    uddg = parse_qs(parsed.query).get("uddg")
    return unquote(uddg[0]) if uddg else raw_href


def is_image_or_lens_url(text: str) -> bool:
    cleaned = text.strip().strip('"').strip("'")
    if not cleaned.startswith(("http://", "https://")):
        return False
    parsed = urlparse(cleaned)
    path = parsed.path.lower()
    query_url = parse_qs(parsed.query).get("url", [""])[0].lower()
    return (
        path.endswith(IMAGE_EXTENSIONS)
        or query_url.endswith(IMAGE_EXTENSIONS)
        or "lens.google.com" in parsed.netloc.lower()
    )


def prepare_image_search(raw_input: str, open_lens: bool = False) -> tuple[str, str]:
    cleaned = raw_input.strip().strip('"').strip("'")
    parsed = urlparse(cleaned)

    if "lens.google.com" in parsed.netloc.lower():
        lens_url = cleaned
        embedded_url = parse_qs(parsed.query).get("url", [""])[0]
        target_for_name = unquote(embedded_url) if embedded_url else cleaned
    else:
        lens_url = f"https://lens.google.com/uploadbyurl?url={quote_plus(cleaned)}&hl=en"
        target_for_name = cleaned

    stem = os.path.splitext(os.path.basename(urlparse(target_for_name).path))[0]
    keywords = re.sub(r"[^a-zA-Z0-9]+", " ", stem).strip()
    fallback_query = keywords if len(keywords) >= 2 else target_for_name

    if open_lens:
        webbrowser.open(lens_url)

    return lens_url, fallback_query


def fetch_duckduckgo_results(query: str, limit: int = 6, region: str = "in-en") -> list[dict]:
    response = requests.get(
        URL,
        params={"q": query, "kl": region},
        headers=HEADERS,
        timeout=15,
    )
    response.raise_for_status()

    html = response.text
    lowered = html.lower()
    if "challenge-form" in lowered or "anomaly-modal" in lowered:
        raise RuntimeError("DuckDuckGo returned a bot/challenge page instead of results.")

    soup = BeautifulSoup(html, "html.parser")
    items = []
    for card in soup.select("#links .result"):
        title_el = card.select_one(".result__a")
        if not title_el:
            continue
        snippet_el = card.select_one(".result__snippet")
        items.append({
            "source_type": "web",
            "title": title_el.get_text(" ", strip=True),
            "url": clean_url(title_el.get("href", "")),
            "snippet": snippet_el.get_text(" ", strip=True) if snippet_el else "",
        })
        if len(items) >= limit:
            break
    return items


def fetch_wikipedia_overview(query: str) -> dict | None:
    try:
        search_resp = requests.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "list": "search",
                "srsearch": query,
                "srlimit": 1,
                "format": "json",
            },
            headers={"User-Agent": HEADERS["User-Agent"]},
            timeout=8,
        )
        search_resp.raise_for_status()
        hits = search_resp.json().get("query", {}).get("search", [])
        if not hits:
            return None

        title = hits[0]["title"]
        slug = title.replace(" ", "_")
        summary_resp = requests.get(
            f"https://en.wikipedia.org/api/rest_v1/page/summary/{slug}",
            headers={"User-Agent": HEADERS["User-Agent"]},
            timeout=8,
        )
        summary_resp.raise_for_status()
        data = summary_resp.json()
        extract = data.get("extract", "").strip()
        page_url = data.get("content_urls", {}).get("desktop", {}).get("page", "")
        if not extract:
            return None

        return {
            "source_type": "wikipedia",
            "title": f"{title} (Wikipedia)",
            "url": page_url,
            "snippet": extract,
        }
    except Exception:
        return None


def extract_rich_article_text(url: str, max_chars: int = 1100) -> str:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=7)
        resp.raise_for_status()
        if "text/html" not in resp.headers.get("Content-Type", ""):
            return ""

        soup = BeautifulSoup(resp.text, "html.parser")
        container = soup.find("article") or soup.find("main") or soup
        for tag in container(["script", "style", "nav", "footer", "header", "aside", "form", "noscript"]):
            tag.decompose()

        blocks = []
        total = 0
        for el in container.find_all(["h2", "h3", "p"]):
            text = re.sub(r"\s+", " ", el.get_text(" ", strip=True))
            if el.name in {"h2", "h3"}:
                if 4 <= len(text) <= 100 and not any(
                    bad in text.lower() for bad in ("related", "comments", "share", "cookie", "newsletter")
                ):
                    blocks.append(f"[{text}]")
                continue

            if len(text) < 65:
                continue
            if any(
                noise in text.lower()
                for noise in ("cookie policy", "subscribe now", "sign up for", "privacy policy", "all rights reserved")
            ):
                continue

            blocks.append(text)
            total += len(text)
            if total >= max_chars:
                break

        merged = " ".join(blocks)
        if len(merged) > max_chars:
            merged = merged[:max_chars].rsplit(" ", 1)[0] + "..."
        return merged
    except Exception:
        return ""


def collect_multi_source_results(query: str, limit: int = 6, region: str = "in-en") -> list[dict]:
    ddg_results = fetch_duckduckgo_results(query, limit=limit, region=region)
    wiki_item = fetch_wikipedia_overview(query)

    combined: list[dict] = []
    seen_urls: set[str] = set()

    if wiki_item and wiki_item.get("url"):
        combined.append(wiki_item)
        seen_urls.add(wiki_item["url"])

    for item in ddg_results:
        u = item.get("url", "")
        if u and u in seen_urls:
            continue
        if u:
            seen_urls.add(u)
        combined.append(item)

    deep_targets = [
        (idx, item["url"])
        for idx, item in enumerate(combined[: min(5, len(combined))])
        if item.get("source_type") != "wikipedia" and item.get("url")
    ]

    if deep_targets:
        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = {pool.submit(extract_rich_article_text, url, 1100): idx for idx, url in deep_targets}
            for future in as_completed(futures):
                idx = futures[future]
                rich_text = future.result()
                if len(rich_text) > len(combined[idx]["snippet"]):
                    combined[idx]["snippet"] = rich_text

    return combined[:limit]


def stream_text(text: str, delay: float = 0.002, animate: bool = True) -> None:
    if not animate:
        print(text)
        return
    try:
        for ch in text:
            print(ch, end="", flush=True)
            time.sleep(0.0005 if ch.isspace() else delay)
        print()
    except KeyboardInterrupt:
        print(f"\n{DIM}[Skipped animation]{RESET}")


def print_search_box(region: str, limit: int, title: str = "root_ai_search") -> None:
    is_tty = sys.stdout.isatty()
    line1 = f" {title}  •  region: {region}  •  limit: {limit} (multi-source + deep) "
    line2 = " Ask anything or paste image/Lens URL  |  'exit' or Ctrl+C to quit "
    width = max(len(line1), len(line2))

    top = f"╭{'─' * width}╮"
    mid1 = f"│{line1.ljust(width)}│"
    sep = f"├{'─' * width}┤"
    mid2 = f"│{line2.ljust(width)}│"
    bot = f"╰{'─' * width}╯"

    if not is_tty:
        print(f"\n{top}\n{mid1}\n{sep}\n{mid2}\n{bot}")
        return

    print(f"\n{CYAN}{top}{RESET}")
    print(f"{CYAN}│{RESET}{BOLD}{line1.ljust(width)}{RESET}{CYAN}│{RESET}")
    print(f"{DIM}{sep}{RESET}")
    print(f"{DIM}│{line2.ljust(width)}│{RESET}")
    print(f"{CYAN}{bot}{RESET}")


def run_query(
    user_input: str,
    limit: int,
    region: str,
    typewriter: bool,
    open_lens: bool = False,
) -> int:
    lens_url = ""
    query_str = user_input
    if is_image_or_lens_url(user_input):
        lens_url, query_str = prepare_image_search(user_input, open_lens=open_lens)

    spinner = Spinner(f"Researching \"{query_str}\" across multiple sources...")
    spinner.start()

    try:
        results = collect_multi_source_results(query_str, limit=limit, region=region)
    except Exception as exc:
        spinner.stop()
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        spinner.stop()

    if not results:
        print("No results found.", file=sys.stderr)
        return 1

    is_tty = sys.stdout.isatty()
    heading = f"## {query_str.strip().capitalize()}"
    print(f"\n{BOLD}{CYAN}{heading}{RESET}" if is_tty else f"\n{heading}")
    print("-" * min(len(heading) + 4, 60))

    seen = set()
    paragraphs = []
    for r in results:
        text = r["snippet"].strip()
        if not text:
            continue
        key = text[:80].lower()
        if key in seen:
            continue
        seen.add(key)
        paragraphs.append(textwrap.fill(text, width=88))

    full_body = "\n\n".join(paragraphs) or "No detailed information available for this query."

    print()
    stream_text(full_body, delay=0.002, animate=is_tty and typewriter)

    links = [r for r in results[:limit] if r["url"]]
    if links or lens_url:
        links_header = "Sources:"
        print(f"\n{BOLD}{links_header}{RESET}" if is_tty else f"\n{links_header}")
        if lens_url:
            lens_line = f"  0. Google Lens — {lens_url}"
            print(f"{CYAN}{lens_line}{RESET}" if is_tty else lens_line)
        for idx, item in enumerate(links, start=1):
            label = item["title"] or "Source"
            line = f"  {idx}. {label} — {item['url']}"
            print(f"{DIM}{line}{RESET}" if is_tty else line)
            if is_tty:
                time.sleep(0.05)

    if is_tty:
        print(f"\n{DIM}Done.{RESET}")
    return 0


def main() -> int:
    enable_windows_ansi()

    parser = argparse.ArgumentParser(description="Multi-source DuckDuckGo + Wikipedia CLI assistant.")
    parser.add_argument("query", nargs="*", help="Optional search terms or image/Lens URL")
    parser.add_argument("-n", "--limit", type=int, default=6, help="Number of sources/snippets (default: 6)")
    parser.add_argument("--region", default="in-en", help="Region code (default: in-en)")
    parser.add_argument(
        "--open-lens",
        action="store_true",
        help="Open generated Google Lens URL in default browser",
    )
    parser.add_argument(
        "--typewriter",
        action="store_true",
        default=True,
        help="Animate the middle response body character by character",
    )
    args = parser.parse_args()
    safe_limit = max(1, min(args.limit, 15))

    if args.query:
        return run_query(
            " ".join(args.query),
            limit=safe_limit,
            region=args.region,
            typewriter=args.typewriter,
            open_lens=args.open_lens,
        )

    print_search_box(args.region, safe_limit)
    while True:
        try:
            user_input = input(f"\n{GREEN}❯ {RESET}").strip()
        except (KeyboardInterrupt, EOFError):
            print(f"\n{DIM}Bye.{RESET}")
            return 0

        if not user_input:
            continue
        if user_input.lower() in {"exit", "quit", "q"}:
            print(f"{DIM}Bye.{RESET}")
            return 0

        run_query(
            user_input,
            limit=safe_limit,
            region=args.region,
            typewriter=args.typewriter,
            open_lens=args.open_lens,
        )


if __name__ == "__main__":
    sys.exit(main())
