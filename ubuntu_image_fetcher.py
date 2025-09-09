#!/usr/bin/env python3
"""
Ubuntu Image Fetcher
A simple tool that downloads an image from a given URL
and saves it into the Fetched_Images folder.
"""

import os
import re
import json
import hashlib
import tempfile
import shutil
import time
from datetime import datetime
from urllib.parse import urlparse, unquote
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# CONFIGURE
FETCH_DIR = "Fetched_Images"
HASH_STORE = os.path.join(FETCH_DIR, "hashes.json")
MAX_BYTES = 50 * 1024 * 1024  # 50 MB max per file (safety)
CHUNK_SIZE = 8192
USER_AGENT = "UbuntuImageFetcher/1.0 (+https://example.org/)"

# Allowed image content-type prefix
ALLOWED_PREFIX = "image/"

# Retry config for network glitches
RETRY_STRATEGY = Retry(
    total=3,
    status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=("HEAD", "GET"),
    backoff_factor=0.5,
)


def ensure_dirs():
    os.makedirs(FETCH_DIR, exist_ok=True)
    if not os.path.exists(HASH_STORE):
        with open(HASH_STORE, "w", encoding="utf-8") as f:
            json.dump({}, f)


def load_hashes():
    try:
        with open(HASH_STORE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_hashes(h):
    with open(HASH_STORE, "w", encoding="utf-8") as f:
        json.dump(h, f, indent=2)


def sanitize_filename(name, max_length=200):
    # Remove illegal characters and collapse whitespace
    name = unquote(name)
    name = re.sub(r'[/\\:*?"<>|]', "_", name)
    name = re.sub(r'\s+', "_", name).strip("_")
    return name[:max_length] or "downloaded_image"


def get_ext_from_ct(content_type):
    if not content_type:
        return ""
    ct = content_type.split(";")[0].strip().lower()
    mapping = {
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/png": ".png",
        "image/gif": ".gif",
        "image/webp": ".webp",
        "image/svg+xml": ".svg",
        "image/bmp": ".bmp",
        "image/tiff": ".tiff",
        "image/x-icon": ".ico",
    }
    return mapping.get(ct, "")


def filename_from_cd(cd):
    # Parse Content-Disposition header filename if present
    if not cd:
        return None
    m = re.search(r'filename\*?=(?:UTF-8\'\')?["\']?([^"\';]+)', cd)
    if m:
        return m.group(1)
    return None


def choose_filename(url, response):
    # 1. Try Content-Disposition header
    cd = response.headers.get("content-disposition")
    name = filename_from_cd(cd)
    if name:
        name = sanitize_filename(name)
        return name

    # 2. Use path from URL
    parsed = urlparse(url)
    base = os.path.basename(parsed.path)
    base = sanitize_filename(base)
    if base:
        return base

    # 3. Fallback: generate timestamped name using content-type
    ext = get_ext_from_ct(response.headers.get("content-type")) or ".jpg"
    ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    return f"image_{ts}{ext}"


def add_suffix_if_exists(filepath):
    if not os.path.exists(filepath):
        return filepath
    base, ext = os.path.splitext(filepath)
    i = 1
    while True:
        new = f"{base}_{i}{ext}"
        if not os.path.exists(new):
            return new
        i += 1


def polite_session():
    s = requests.Session()
    adapter = HTTPAdapter(max_retries=RETRY_STRATEGY)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update({"User-Agent": USER_AGENT, "Accept": "image/*,*/*;q=0.8"})
    return s


def fetch_image(url, session, hashes):
    url = url.strip()
    if not url:
        return

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        print(f"✗ Skipping (invalid scheme): {url}")
        return

    print(f"\n→ Fetching: {url}")

    # Try HEAD to check content-type and length first
    try:
        head = session.head(url, allow_redirects=True, timeout=10)
        # some servers do not respond to HEAD properly; we'll still proceed to GET if status ok
    except requests.RequestException:
        head = None

    # Check header hints
    content_type = head.headers.get("content-type") if head else None
    content_len = None
    if head:
        try:
            content_len = int(head.headers.get("content-length")) if head.headers.get("content-length") else None
        except (TypeError, ValueError):
            content_len = None

    if content_type and not content_type.startswith(ALLOWED_PREFIX):
        print(f"✗ Skipping (non-image Content-Type: {content_type})")
        return

    if content_len and content_len > MAX_BYTES:
        print(f"✗ Skipping (Content-Length {content_len} bytes exceeds {MAX_BYTES} bytes limit)")
        return

    # Now stream GET
    try:
        with session.get(url, stream=True, timeout=20) as r:
            r.raise_for_status()
            # More accurate content-type from GET response
            content_type = r.headers.get("content-type", content_type)
            if content_type and not content_type.startswith(ALLOWED_PREFIX):
                print(f"✗ Server responded with non-image Content-Type: {content_type}. Skipping.")
                return

            # Decide filename
            filename = choose_filename(url, r)
            final_path = os.path.join(FETCH_DIR, filename)
            final_path = add_suffix_if_exists(final_path)

            # Temp file for streaming
            tmp = tempfile.NamedTemporaryFile(delete=False)
            tmp_name = tmp.name

            sha = hashlib.sha256()
            total = 0
            try:
                for chunk in r.iter_content(chunk_size=CHUNK_SIZE):
                    if not chunk:
                        continue
                    tmp.write(chunk)
                    sha.update(chunk)
                    total += len(chunk)
                    if total > MAX_BYTES:
                        tmp.close()
                        os.remove(tmp_name)
                        print(f"✗ Aborted (download exceeded {MAX_BYTES} bytes limit).")
                        return
                tmp.close()
            except Exception as e:
                tmp.close()
                if os.path.exists(tmp_name):
                    os.remove(tmp_name)
                print(f"✗ Error while downloading: {e}")
                return

            digest = sha.hexdigest()
            if digest in hashes:
                # Duplicate: already downloaded earlier
                existing = hashes[digest]
                print(f"✓ Duplicate detected. Image already fetched as: {existing}")
                # remove temp
                os.remove(tmp_name)
                return
            else:
                # Move temp to final path
                shutil.move(tmp_name, final_path)
                hashes[digest] = os.path.basename(final_path)
                save_hashes(hashes)
                print(f"✓ Successfully fetched: {os.path.basename(final_path)}")
                print(f"✓ Image saved to {final_path}")
                return
    except requests.RequestException as e:
        print(f"✗ Connection error: {e}")
        return
    except Exception as e:
        print(f"✗ An unexpected error occurred: {e}")
        return


def parse_input_to_urls(user_input):
    user_input = user_input.strip()
    if not user_input:
        return []
    if user_input.lower().startswith("file:"):
        path = user_input[5:].strip()
        if not os.path.exists(path):
            print(f"✗ URL file not found: {path}")
            return []
        with open(path, "r", encoding="utf-8") as f:
            lines = [line.strip() for line in f if line.strip()]
            return lines
    # Comma or whitespace separated multiple URLs
    # Accept both comma and newline and space separated
    parts = re.split(r'[,\n]+', user_input)
    urls = []
    for p in parts:
        p = p.strip()
        if p:
            urls.append(p)
    return urls


def main():
    print("Welcome to the Ubuntu Image Fetcher")
    print("A tool for mindfully collecting images from the web")
    print("You can paste one or multiple URLs separated by commas.")
    print("Or type: file:/path/to/urls.txt  (one URL per line)\n")

    ensure_dirs()
    hashes = load_hashes()
    session = polite_session()

    user_input = input("Please enter the image URL(s) or 'file:<path>': ").strip()
    urls = parse_input_to_urls(user_input)
    if not urls:
        print("No URLs provided. Exiting.")
        return

    for url in urls:
        try:
            fetch_image(url, session, hashes)
        except Exception as e:
            print(f"✗ Error processing {url}: {e}")

    print("\nConnection strengthened. Community enriched.")


if __name__ == "__main__":
    main()
