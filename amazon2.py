import os
import re
import time
import json
import random
import smtplib
import requests
import threading
import traceback
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from bs4 import BeautifulSoup
import pandas as pd
import matplotlib.pyplot as plt
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from webdriver_manager.chrome import ChromeDriverManager
from apscheduler.schedulers.background import BackgroundScheduler

# ---------------- CONFIG ----------------
CONFIG = {
    "AMAZON_DOMAIN": "https://www.amazon.in",
    "CONCURRENCY": 8,
    "USER_AGENTS": [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 13_0) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Safari/605.1.15",
    ],
    "PROXIES": [],
    "SAVE_FOLDER": "scraper_output",
    "IMAGE_FOLDER": "scraper_output/images",
    "SELENIUM_HEADLESS": True,
}

os.makedirs(CONFIG["SAVE_FOLDER"], exist_ok=True)
os.makedirs(CONFIG["IMAGE_FOLDER"], exist_ok=True)

SELECTORS = {
    "product_title": "#productTitle",
    "price": "#priceblock_ourprice, #priceblock_dealprice, .a-price .a-offscreen",
    "rating": "i[data-hook='average-star-rating'] span, span[data-hook='rating-out-of-text'], span.a-icon-alt",
    "review_count": "#acrCustomerReviewText",
    "availability": "#availability, #availability .a-color-state, #availability .a-color-success",
    "seller": "#sellerProfileTriggerId, .tabular-buybox-text, .seller",
    "image": "#imgTagWrapperId img, .imgTagWrapper img, #landingImage",
    "breadcrumbs": "#wayfinding-breadcrumbs_container li a",
    "search_result_links": "a.a-link-normal.s-no-outline, h2 a.a-link-normal"
}

# ---------------- HELPERS ----------------
def now():
    return datetime.utcnow().isoformat() + "Z"

def safe_get_text(soup, selector):
    el = soup.select_one(selector)
    return el.get_text(strip=True) if el else None

def parse_price_text(txt):
    if not txt:
        return None
    txt = txt.replace('\xa0', '')
    cleaned = re.sub(r'[^\d,.\-]', '', txt)
    if ',' in cleaned and '.' in cleaned:
        cleaned = cleaned.replace(',', '')
    elif ',' in cleaned and '.' not in cleaned:
        cleaned = cleaned.replace(',', '.')
    try:
        return float(cleaned)
    except:
        return None

def parse_rating_text(txt):
    if not txt:
        return None
    m = re.search(r'(\d+(\.\d+)?)', txt)
    return float(m.group(1)) if m else None

def get_session():
    s = requests.Session()
    ua = random.choice(CONFIG["USER_AGENTS"])
    s.headers.update({"User-Agent": ua, "Accept-Language": "en-US,en;q=0.9"})
    if CONFIG["PROXIES"]:
        p = random.choice(CONFIG["PROXIES"])
        s.proxies.update({"http": p, "https": p})
    s.timeout = 15
    return s

# ---------------- SELENIUM ----------------
_selenium_driver = None
_selenium_lock = threading.Lock()

def get_selenium_driver():
    global _selenium_driver
    with _selenium_lock:
        if _selenium_driver is None:
            opts = Options()
            if CONFIG["SELENIUM_HEADLESS"]:
                opts.add_argument("--headless=new")
                opts.add_argument("--disable-gpu")
            opts.add_argument("--no-sandbox")
            opts.add_argument("--disable-dev-shm-usage")
            try:
                _selenium_driver = webdriver.Chrome(ChromeDriverManager().install(), options=opts)
            except Exception:
                _selenium_driver = webdriver.Chrome(options=opts)
        return _selenium_driver

def selenium_fetch(url):
    try:
        driver = get_selenium_driver()
        driver.get(url)
        time.sleep(2)
        return driver.page_source
    except Exception as e:
        print("selenium_fetch error:", e)
        return None

# ---------------- PARSER ----------------
def parse_product_page(html, url):
    soup = BeautifulSoup(html, "lxml")
    title = safe_get_text(soup, SELECTORS["product_title"])
    price_txt = safe_get_text(soup, SELECTORS["price"])
    price = parse_price_text(price_txt)
    rating_txt = safe_get_text(soup, SELECTORS["rating"])
    rating = parse_rating_text(rating_txt)
    review_count = safe_get_text(soup, SELECTORS["review_count"])
    availability = safe_get_text(soup, SELECTORS["availability"])
    seller = safe_get_text(soup, SELECTORS["seller"])
    img_el = soup.select_one(SELECTORS["image"])
    image_url = None
    if img_el:
        image_url = img_el.get("src") or img_el.get("data-src") or img_el.get("data-old-hires")
        if not image_url:
            data_img = img_el.get("data-a-dynamic-image")
            if data_img:
                try:
                    j = json.loads(data_img)
                    if isinstance(j, dict):
                        image_url = next(iter(j.keys()))
                except:
                    pass
    breadcrumbs = [a.get_text(strip=True) for a in soup.select(SELECTORS["breadcrumbs"])] or None
    asin = extract_asin_from_url(url)
    return {
        "scrape_time": now(),
        "url": url,
        "asin": asin,
        "title": title,
        "price": price,
        "price_text": price_txt,
        "rating": rating,
        "rating_text": rating_txt,
        "review_count": review_count,
        "availability": availability,
        "seller": seller,
        "image": image_url,
        "category": " > ".join(breadcrumbs) if breadcrumbs else None
    }

def extract_asin_from_url(url):
    m = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})", url)
    if m:
        return m.group(1)
    m2 = re.search(r"asin=([A-Z0-9]{10})", url)
    return m2.group(1) if m2 else None

# ---------------- SEARCH ----------------
def build_search_url(keyword, page=1):
    base = CONFIG["AMAZON_DOMAIN"].rstrip("/")
    return f"{base}/s?k={requests.utils.quote(keyword)}&page={page}"

def extract_product_links_from_search(html):
    soup = BeautifulSoup(html, "lxml")
    links = set()
    for a in soup.select(SELECTORS["search_result_links"]):
        href = a.get("href")
        if not href:
            continue
        if href.startswith("/"):
            href = CONFIG["AMAZON_DOMAIN"].rstrip("/") + href
        if "/dp/" in href or "/gp/product/" in href:
            links.add(href.split("&")[0].split("?")[0])
    return list(links)

def search_and_collect_links(keyword, max_pages=3):
    collected = []
    for page in range(1, max_pages + 1):
        url = build_search_url(keyword, page)
        print(f"[search] page {page} -> {url}")
        try:
            session = get_session()
            r = session.get(url, timeout=15)
            html = r.text
            if "captcha" in html.lower():
                html = selenium_fetch(url) or html
            links = extract_product_links_from_search(html)
            for l in links:
                if l not in collected:
                    collected.append(l)
            time.sleep(random.uniform(1.0, 2.5))
        except Exception as e:
            print("search error:", e)
            continue
    return collected

# ---------------- SCRAPING ----------------
def fetch_product(url):
    try:
        session = get_session()
        r = session.get(url, timeout=15)
        html = r.text
        if "captcha" in html.lower() or len(html) < 200:
            html = selenium_fetch(url)
            if not html:
                return None
        return parse_product_page(html, url)
    except Exception as e:
        print(f"[fetch] exception {url}: {e}")
        return None

# ---------------- FILTER ----------------
def filter_products(products, min_price=None, max_price=None, min_rating=None, only_available=False):
    out = []
    for p in products:
        if not p:
            continue
        price, rating = p.get("price"), p.get("rating")
        availability = p.get("availability") or ""
        if min_price and (price is None or price < min_price): continue
        if max_price and (price is None or price > max_price): continue
        if min_rating and (rating is None or rating < min_rating): continue
        if only_available and ("out of stock" in availability.lower() or "currently unavailable" in availability.lower()):
            continue
        out.append(p)
    return out

# ---------------- SAVE ----------------
def save_results(products, base_name="results"):
    df = pd.DataFrame(products)
    tasks = []

    def save_csv():
        path = os.path.join(CONFIG["SAVE_FOLDER"], f"{base_name}.csv")
        df.to_csv(path, index=False)
        print(f"[save] CSV saved {path}")

    def save_json():
        path = os.path.join(CONFIG["SAVE_FOLDER"], f"{base_name}.json")
        df.to_json(path, orient="records", indent=2)
        print(f"[save] JSON saved {path}")

    def save_xlsx():
        path = os.path.join(CONFIG["SAVE_FOLDER"], f"{base_name}.xlsx")
        df.to_excel(path, index=False)
        print(f"[save] XLSX saved {path}")

    with ThreadPoolExecutor(max_workers=3) as ex:
        for fn in [save_csv, save_json, save_xlsx]:
            tasks.append(ex.submit(fn))
        for t in as_completed(tasks):
            _ = t.result()

# ---------------- IMAGES ----------------
def download_image(product, folder=CONFIG["IMAGE_FOLDER"]):
    img = product.get("image")
    if not img:
        return None
    asin = product.get("asin") or re.sub(r'[^a-zA-Z0-9]', '_', product.get("title", "unknown"))[:30]
    ext = os.path.splitext(img.split("?")[0])[1]
    if not ext or len(ext) > 5:
        ext = ".jpg"
    filename = os.path.join(folder, f"{asin}{ext}")
    try:
        r = requests.get(img, timeout=15)
        if r.status_code == 200:
            with open(filename, "wb") as f:
                f.write(r.content)
            return filename
    except:
        pass
    return None

def download_images(products, folder=CONFIG["IMAGE_FOLDER"]):
    os.makedirs(folder, exist_ok=True)
    with ThreadPoolExecutor(max_workers=CONFIG["CONCURRENCY"]) as ex:
        futures = {ex.submit(download_image, p, folder): p for p in products if p and p.get("image")}
        for f in as_completed(futures):
            res = f.result()
            if res:
                print(f"[img] saved {res}")

# ---------------- VISUALIZATION ----------------
def visualize_results(products, keyword):
    if not products:
        return
    df = pd.DataFrame(products)

    if "price" in df and df["price"].notna().any():
        plt.figure(figsize=(8,5))
        df["price"].dropna().hist(bins=20, edgecolor="black")
        plt.title(f"Price Distribution for '{keyword}'")
        plt.xlabel("Price")
        plt.ylabel("Count")
        plt.tight_layout()
        plt.savefig(os.path.join(CONFIG["SAVE_FOLDER"], f"{keyword}_price_distribution.png"))
        plt.show()

    if "rating" in df and df["rating"].notna().any():
        plt.figure(figsize=(6,5))
        df["rating"].dropna().hist(bins=10, edgecolor="black")
        plt.title(f"Rating Distribution for '{keyword}'")
        plt.xlabel("Rating")
        plt.ylabel("Count")
        plt.tight_layout()
        plt.savefig(os.path.join(CONFIG["SAVE_FOLDER"], f"{keyword}_rating_distribution.png"))
        plt.show()

    if "price" in df and "rating" in df and df["price"].notna().any() and df["rating"].notna().any():
        plt.figure(figsize=(7,5))
        plt.scatter(df["price"], df["rating"], alpha=0.6)
        plt.title(f"Price vs Rating for '{keyword}'")
        plt.xlabel("Price")
        plt.ylabel("Rating")
        plt.tight_layout()
        plt.savefig(os.path.join(CONFIG["SAVE_FOLDER"], f"{keyword}_price_vs_rating.png"))
        plt.show()

# ---------------- FLOW ----------------
def search_filter_scrape(keyword, pages=2, filters=None):
    filters = filters or {}
    links = search_and_collect_links(keyword, max_pages=pages)
    products = []

    with ThreadPoolExecutor(max_workers=CONFIG["CONCURRENCY"]) as ex:
        future_to_url = {ex.submit(fetch_product, url): url for url in links}
        for future in as_completed(future_to_url):
            p = future.result()
            if p:
                products.append(p)

    filtered = filter_products(products,
                               min_price=filters.get("min_price"),
                               max_price=filters.get("max_price"),
                               min_rating=filters.get("min_rating"),
                               only_available=filters.get("only_available", False))

    base_name = f"search_{keyword.replace(' ', '_')}"
    save_results(filtered, base_name=base_name)
    download_images(filtered)
    visualize_results(filtered, keyword.replace(" ", "_"))

    return filtered

# ---------------- CLI ----------------
if __name__ == "__main__":
    print("Amazon Scraper - START")
    keyword = input("Enter product keyword: ").strip()
    if not keyword:
        print("No keyword provided. Exiting.")
        exit()

    try:
        pages_to_scrape = int(input("Pages to scrape (default 2): ") or 2)
    except ValueError:
        pages_to_scrape = 2

    try:
        min_price = float(input("Minimum price (blank for none): ") or 0) or None
    except ValueError:
        min_price = None

    try:
        max_price = float(input("Maximum price (blank for none): ") or 0) or None
    except ValueError:
        max_price = None

    try:
        min_rating = float(input("Minimum rating (1-5, blank for none): ") or 0) or None
    except ValueError:
        min_rating = None

    only_available_in = input("Only available products? (y/n): ").strip().lower()
    only_available = only_available_in in ["y", "yes"]

    filters = {
        "min_price": min_price,
        "max_price": max_price,
        "min_rating": min_rating,
        "only_available": only_available
    }

    results = search_filter_scrape(keyword, pages=pages_to_scrape, filters=filters)

    print(f"\n{len(results)} products scraped and saved.")
    for i, p in enumerate(results[:10], start=1):
        print(f"{i}. {p.get('title')} - ₹{p.get('price')} - Rating:{p.get('rating')} - {p.get('url')}")
