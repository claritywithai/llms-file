"""
submit_to_indexnow.py

Checks the sitemap.xml of claritywithai.org for URLs, compares against a
list of URLs already submitted (stored in indexnow-seen-urls.json in this
repo), and submits any new ones to the IndexNow API ONE BY ONE so Bing,
Yandex, and other participating search engines crawl them immediately.

Bulk POST submissions triggered HTTP 429 (rate limit) and failed every run,
so this version submits one URL per GET request with a pause between
requests, saves progress after each accepted URL, and stops cleanly on
429 (remaining URLs retry next run). Exit code 1 only on a key problem
(HTTP 403 or key-file mismatch).

The IndexNow key is fetched at runtime from the source-of-truth Worker
file (claritywithai/indexnow-worker) and is never printed or stored here.
Run inside GitHub Actions via the submit-to-indexnow.yml workflow.
"""

import json
import os
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET

import requests

SITEMAP_URL = os.environ.get("SITEMAP_URL", "https://www.claritywithai.org/sitemap.xml")
HOST = os.environ.get("HOST", "www.claritywithai.org")
SEEN_URLS_FILE = os.environ.get("SEEN_URLS_FILE", "indexnow-seen-urls.json")
WORKER_RAW_URL = "https://raw.githubusercontent.com/claritywithai/indexnow-worker/main/src/index.js"
INDEXNOW_ENDPOINT = "https://api.indexnow.org/indexnow"
PAUSE_SECONDS = 5
MAX_PER_RUN = 30  # seen record was never committed; avoid 429 bursts, rest next run

NAMESPACE = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}


def fetch_key() -> str:
    resp = requests.get(WORKER_RAW_URL, timeout=30)
    resp.raise_for_status()
    m = re.search(r'INDEXNOW_KEY\s*=\s*"([0-9a-f]{32})"', resp.text)
    if not m:
        raise RuntimeError("Could not find a 32-char key in the worker file.")
    return m.group(1)


def fetch_sitemap_urls(sitemap_url: str) -> list[str]:
    resp = requests.get(sitemap_url, timeout=30)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)

    urls = []
    sitemap_entries = root.findall("sm:sitemap/sm:loc", NAMESPACE)
    if sitemap_entries:
        for entry in sitemap_entries:
            sub_url = entry.text.strip()
            try:
                urls.extend(fetch_sitemap_urls(sub_url))
            except requests.RequestException as e:
                print(f"Warning: could not fetch sub-sitemap {sub_url}: {e}")
        return urls

    for entry in root.findall("sm:url/sm:loc", NAMESPACE):
        urls.append(entry.text.strip())
    return urls


def load_seen_urls(path: str) -> set[str]:
    if not os.path.exists(path):
        return set()
    with open(path, "r", encoding="utf-8") as f:
        try:
            return set(json.load(f))
        except json.JSONDecodeError:
            return set()


def save_seen_urls(path: str, urls: set[str]) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(sorted(urls), f, indent=2)


def main():
    try:
        key = fetch_key()
    except Exception as e:
        print(f"Error fetching IndexNow key: {e}")
        sys.exit(1)

    # Pre-flight: the key file on the site must serve the same key.
    try:
        key_resp = requests.get(f"https://{HOST}/{key}.txt", timeout=30)
        key_ok = key_resp.status_code == 200 and key_resp.text.strip() == key
    except requests.RequestException:
        key_ok = False
    print("Key file on site matches worker key:", key_ok)
    if not key_ok:
        print("Key file mismatch. Stopping before any submission.")
        sys.exit(1)

    print(f"Fetching sitemap: {SITEMAP_URL}")
    try:
        all_urls = set(fetch_sitemap_urls(SITEMAP_URL))
    except requests.RequestException as e:
        print(f"Error fetching sitemap: {e}")
        sys.exit(1)

    seen_urls = load_seen_urls(SEEN_URLS_FILE)
    new_urls = sorted(all_urls - seen_urls)

    if not new_urls:
        print("No new URLs found. Nothing to submit to IndexNow.")
        return

    total_new = len(new_urls)
    new_urls = new_urls[:MAX_PER_RUN]
    print(f"Found {total_new} new URL(s); submitting {len(new_urls)} this run, one by one...")

    accepted = 0
    for i, url in enumerate(new_urls, start=1):
        params = urllib.parse.urlencode({"url": url, "key": key})
        try:
            resp = requests.get(f"{INDEXNOW_ENDPOINT}?{params}", timeout=30)
            status = resp.status_code
        except requests.RequestException as e:
            status = f"ERROR {type(e).__name__}"
        print(f"[{i}/{len(new_urls)}] {status} {url}")

        if status in (200, 202):
            accepted += 1
            seen_urls.add(url)
            save_seen_urls(SEEN_URLS_FILE, seen_urls)
        elif status == 403:
            print("HTTP 403: key problem. Stopping.")
            sys.exit(1)
        elif status == 429:
            print("HTTP 429: rate limited. Progress saved; remaining URLs retry next run.")
            break
        else:
            print(f"Unexpected status {status}. Stopping; progress saved.")
            break

        if i < len(new_urls):
            time.sleep(PAUSE_SECONDS)

    print(f"Accepted: {accepted} of {len(new_urls)} new URL(s). Seen-urls record updated.")


if __name__ == "__main__":
    main()
