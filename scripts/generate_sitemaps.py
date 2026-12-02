#!/usr/bin/env python3
"""Generate static XML sitemaps and an SEO validation report for this website."""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SITE_URL = "https://www.searchmyticket.com"
SITEMAP_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"
IMAGE_NS = "http://www.google.com/schemas/sitemap-image/1.1"
VIDEO_NS = "http://www.google.com/schemas/sitemap-video/1.1"
NEWS_NS = "http://www.google.com/schemas/sitemap-news/0.9"
SUPPORTED_IMAGES = {".avif", ".gif", ".jpeg", ".jpg", ".png", ".svg", ".webp"}
SITEMAP_EXCLUDED_PAGES = {
    "airport-checkin-guide.html",
    "boarding-pass-guide.html",
    "cabin-luggage-rules.html",
    "travel-document-guide.html",
    "airport-security-guide.html",
    "connecting-flight-guide.html",
}

ET.register_namespace("", SITEMAP_NS)
ET.register_namespace("image", IMAGE_NS)
ET.register_namespace("video", VIDEO_NS)
ET.register_namespace("news", NEWS_NS)


class PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.description = ""
        self.canonical = ""
        self.robots = ""
        self.links: list[str] = []
        self.images: list[dict[str, str]] = []
        self.ids: set[str] = set()
        self.json_ld: list[str] = []
        self._in_title = False
        self._in_json_ld = False
        self._in_figcaption = False
        self._script_parts: list[str] = []
        self._figcaption_parts: list[str] = []
        self._figure_image: int | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key.lower(): value or "" for key, value in attrs}
        if values.get("id"):
            self.ids.add(values["id"])
        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            name = values.get("name", "").lower()
            if name == "description":
                self.description = values.get("content", "").strip()
            elif name == "robots":
                self.robots = values.get("content", "").lower()
        elif tag == "link" and "canonical" in values.get("rel", "").lower().split():
            self.canonical = values.get("href", "").strip()
        elif tag == "a":
            self.links.append(values.get("href", "").strip())
        elif tag == "figure":
            self._figure_image = None
        elif tag == "img":
            self.images.append(
                {
                    "src": values.get("src", "").strip(),
                    "alt": values.get("alt", "").strip(),
                    "width": values.get("width", "").strip(),
                    "height": values.get("height", "").strip(),
                    "caption": "",
                }
            )
            if self._figure_image is None:
                self._figure_image = len(self.images) - 1
        elif tag == "figcaption":
            self._in_figcaption = True
            self._figcaption_parts = []
        elif tag == "script" and values.get("type", "").lower() == "application/ld+json":
            self._in_json_ld = True
            self._script_parts = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        elif tag == "figcaption":
            self._in_figcaption = False
            if self._figure_image is not None:
                self.images[self._figure_image]["caption"] = " ".join(
                    "".join(self._figcaption_parts).split()
                )
        elif tag == "figure":
            self._figure_image = None
        elif tag == "script" and self._in_json_ld:
            self._in_json_ld = False
            self.json_ld.append("".join(self._script_parts))

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        if self._in_figcaption:
            self._figcaption_parts.append(data)
        if self._in_json_ld:
            self._script_parts.append(data)


def parse_date(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip()
    try:
        parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed_date = date.fromisoformat(normalized)
        except ValueError:
            return None
        parsed = datetime.combine(parsed_date, datetime.min.time(), timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def absolute_url(value: str, base: str) -> str | None:
    resolved = urllib.parse.urljoin(base, value)
    parsed = urllib.parse.urlparse(resolved)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return urllib.parse.urlunparse(parsed._replace(fragment=""))


def is_site_url(value: str) -> bool:
    parsed = urllib.parse.urlparse(value)
    return parsed.scheme == "https" and parsed.hostname == "www.searchmyticket.com"


def local_file_for_url(value: str) -> Path | None:
    parsed = urllib.parse.urlparse(value)
    if not is_site_url(value) or parsed.query:
        return None
    relative = urllib.parse.unquote(parsed.path).lstrip("/")
    if not relative or parsed.path.endswith("/"):
        relative = str(Path(relative) / "index.html")
    candidate = (ROOT / relative).resolve()
    if ROOT.resolve() not in candidate.parents and candidate != ROOT.resolve():
        return None
    if candidate.is_dir():
        candidate = candidate / "index.html"
    elif not candidate.exists() and not candidate.suffix:
        html_candidate = candidate.with_suffix(".html")
        if html_candidate.is_file():
            candidate = html_candidate
    return candidate if candidate.is_file() else None


def page_url(path: Path) -> str:
    relative = path.relative_to(ROOT).as_posix()
    if relative == "index.html":
        return SITE_URL + "/"
    if relative.endswith("/index.html"):
        return SITE_URL + "/" + relative[: -len("index.html")]
    return SITE_URL + "/" + relative


def page_canonical(path: Path, parser: PageParser) -> str:
    if not parser.canonical:
        return page_url(path)
    return urllib.parse.urljoin(page_url(path), parser.canonical)


def flatten_json_ld(value: object) -> list[dict[str, object]]:
    if isinstance(value, list):
        return [item for child in value for item in flatten_json_ld(child)]
    if isinstance(value, dict):
        graph = value.get("@graph")
        if isinstance(graph, list):
            return [value] + [item for child in graph for item in flatten_json_ld(child)]
        return [value]
    return []


def has_type(value: dict[str, object], expected: str) -> bool:
    types = value.get("@type", [])
    if isinstance(types, str):
        types = [types]
    return isinstance(types, list) and expected in types


def positive_dimension(value: str) -> bool:
    return value.isdigit() and int(value) > 0


def check_remote(url: str) -> tuple[bool, str]:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "searchmyticket-sitemap-validator/1.0"},
        method="HEAD",
    )
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            return 200 <= response.status < 400, f"HTTP {response.status}"
    except urllib.error.HTTPError as error:
        if error.code not in {403, 405, 501}:
            return False, f"HTTP {error.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        return False, f"request failed: {error}"

    get_request = urllib.request.Request(
        url,
        headers={"User-Agent": "searchmyticket-sitemap-validator/1.0"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(get_request, timeout=12) as response:
            return 200 <= response.status < 400, f"HTTP {response.status} (GET fallback)"
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as error:
        status = f"HTTP {error.code}" if isinstance(error, urllib.error.HTTPError) else str(error)
        return False, f"request failed: {status}"


def xml_bytes(root: ET.Element) -> bytes:
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def add_text(parent: ET.Element, tag: str, text: str) -> ET.Element:
    child = ET.SubElement(parent, tag)
    child.text = text
    return child


def run() -> int:
    argument_parser = argparse.ArgumentParser(description=__doc__)
    argument_parser.add_argument(
        "--check-remote",
        action="store_true",
        help="check public page and external-link HTTP responses before writing sitemaps",
    )
    args = argument_parser.parse_args()

    for folder in (ROOT / "images", ROOT / "videos", ROOT / "news"):
        folder.mkdir(parents=True, exist_ok=True)

    issues: list[str] = []
    warnings: list[str] = []
    page_data: list[dict[str, object]] = []
    external_urls: set[str] = set()
    remote_invalid_urls: set[str] = set()
    internal_link_count = 0
    now = datetime.now(timezone.utc)
    news_cutoff = now - timedelta(hours=48)

    html_files = sorted(
        path
        for path in ROOT.rglob("*.html")
        if not any(part.startswith(".") or part in {"node_modules", ".vercel"} for part in path.relative_to(ROOT).parts)
    )
    if not html_files:
        issues.append("No HTML pages found.")

    for path in html_files:
        relative_path = path.relative_to(ROOT).as_posix()
        if path.name in SITEMAP_EXCLUDED_PAGES and path.parent == ROOT:
            continue
        parser = PageParser()
        try:
            parser.feed(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError) as error:
            issues.append(f"{relative_path}: unable to read HTML: {error}")
            continue

        canonical = page_canonical(path, parser)
        canonical_file = local_file_for_url(canonical)
        if not is_site_url(canonical) or canonical_file is None:
            issues.append(f"{relative_path}: canonical URL is invalid or does not map to a local page: {canonical}")
            continue
        if canonical != page_url(path):
            issues.append(
                f"{relative_path}: canonical is not self-referencing; expected {page_url(path)} but found {canonical}"
            )
            continue
        if not parser.canonical:
            warnings.append(f"{relative_path}: missing self-referencing canonical; derived {canonical} for sitemap.")
        if not parser.title.strip():
            warnings.append(f"{relative_path}: missing page title.")
        if not parser.description:
            warnings.append(f"{relative_path}: missing meta description.")

        noindex = "noindex" in re.split(r"[\s,]+", parser.robots)
        data: dict[str, object] = {
            "path": path,
            "relative": relative_path,
            "parser": parser,
            "url": canonical,
            "json_ld": [],
            "images": [],
            "videos": [],
            "news": [],
            "included": not noindex,
        }
        for raw in parser.json_ld:
            try:
                data["json_ld"].extend(flatten_json_ld(json.loads(raw)))
            except json.JSONDecodeError as error:
                issues.append(f"{relative_path}: invalid JSON-LD: {error}")
        for schema in data["json_ld"]:
            if has_type(schema, "VideoObject"):
                for key in ("thumbnailUrl", "contentUrl", "embedUrl"):
                    raw_urls = schema.get(key, [])
                    raw_urls = raw_urls if isinstance(raw_urls, list) else [raw_urls]
                    for raw_url in raw_urls:
                        if raw_url:
                            resolved = absolute_url(str(raw_url), canonical)
                            if resolved and not is_site_url(resolved):
                                external_urls.add(resolved)

        if noindex:
            warnings.append(f"{relative_path}: excluded from sitemaps because robots metadata contains noindex.")
        elif data["included"]:
            page_data.append(data)

        source_base = page_url(path)
        for image in parser.images:
            image_url = absolute_url(image["src"], source_base)
            if not image_url:
                issues.append(f"{relative_path}: image source is missing or invalid: {image['src']}")
                continue
            image_parsed = urllib.parse.urlparse(image_url)
            image_path = local_file_for_url(image_url) if is_site_url(image_url) else None
            image_suffix = (
                image_path.suffix.lower()
                if image_path
                else Path(urllib.parse.unquote(image_parsed.path)).suffix.lower()
            )
            if is_site_url(image_url) and image_path is None:
                issues.append(f"{relative_path}: image is not a published local file: {image['src']}")
                continue
            if not is_site_url(image_url) and image_parsed.scheme != "https":
                issues.append(f"{relative_path}: external image URL must use HTTPS: {image['src']}")
                continue
            if not is_site_url(image_url):
                external_urls.add(image_url)
            if image_suffix not in SUPPORTED_IMAGES:
                warnings.append(f"{relative_path}: unsupported image format in sitemap: {image['src']}")
                continue
            if not image["alt"]:
                warnings.append(f"{relative_path}: image is missing alt text: {image['src']}")
                continue
            if not positive_dimension(image["width"]) or not positive_dimension(image["height"]):
                warnings.append(f"{relative_path}: image needs positive width and height attributes: {image['src']}")
                continue
            if not data["included"]:
                continue
            data["images"].append((image_url, image["alt"], image["caption"]))

        for href in parser.links:
            if not href or href.startswith("#"):
                if href.startswith("#"):
                    internal_link_count += 1
                    if href[1:] not in parser.ids:
                        issues.append(f"{relative_path}: broken fragment link {href}")
                continue
            parsed_href = urllib.parse.urlparse(href)
            if parsed_href.scheme in {"mailto", "tel", "javascript"}:
                continue
            absolute_href = urllib.parse.urljoin(source_base, href)
            parsed_absolute = urllib.parse.urlparse(absolute_href)
            if parsed_absolute.scheme not in {"http", "https"} or not parsed_absolute.netloc:
                issues.append(f"{relative_path}: invalid link URL {href}")
                continue
            if parsed_absolute.hostname == "www.searchmyticket.com":
                internal_link_count += 1
                if parsed_absolute.path in {"/resources", "/resources/feed.xml", "/discovery-sitemap.xml"}:
                    # Served by the production Cloudflare Worker, not a local HTML file.
                    warnings.append(f"{relative_path}: Worker route requires live verification: {href}")
                    continue
                target_file = local_file_for_url(absolute_href)
                if target_file is None:
                    issues.append(f"{relative_path}: broken internal link {href}")
                elif parsed_absolute.fragment:
                    try:
                        target_parser = PageParser()
                        target_parser.feed(target_file.read_text(encoding="utf-8"))
                        if urllib.parse.unquote(parsed_absolute.fragment) not in target_parser.ids:
                            issues.append(f"{relative_path}: broken internal fragment link {href}")
                    except (OSError, UnicodeError) as error:
                        issues.append(f"{relative_path}: cannot validate internal link {href}: {error}")
            elif parsed_absolute.hostname != "www.searchmyticket.com":
                external_urls.add(absolute_href)

    canonical_urls = [str(data["url"]) for data in page_data]
    if len(canonical_urls) != len(set(canonical_urls)):
        issues.append("Multiple HTML pages resolve to the same canonical URL.")

    if args.check_remote:
        for data in page_data:
            url = str(data["url"])
            valid, detail = check_remote(url)
            if not valid:
                data["included"] = False
                issues.append(f"{data['relative']}: public page failed HTTP validation ({detail}): {url}")
        for url in sorted(external_urls):
            valid, detail = check_remote(url)
            if not valid:
                remote_invalid_urls.add(url)
                warnings.append(f"External link could not be verified ({detail}): {url}")

    sitemap_pages = [data for data in page_data if data["included"]]
    standard_map = ET.Element(f"{{{SITEMAP_NS}}}urlset")
    image_map = ET.Element(f"{{{SITEMAP_NS}}}urlset")
    video_map = ET.Element(f"{{{SITEMAP_NS}}}urlset")
    news_map = ET.Element(f"{{{SITEMAP_NS}}}urlset")
    video_count = 0
    news_count = 0
    image_count = 0

    for data in sitemap_pages:
        canonical = str(data["url"])
        standard_entry = ET.SubElement(standard_map, f"{{{SITEMAP_NS}}}url")
        add_text(standard_entry, f"{{{SITEMAP_NS}}}loc", canonical)

        image_assets = data["images"]
        if args.check_remote:
            image_assets = [asset for asset in image_assets if asset[0] not in remote_invalid_urls]
        if image_assets:
            image_entry = ET.SubElement(image_map, f"{{{SITEMAP_NS}}}url")
            add_text(image_entry, f"{{{SITEMAP_NS}}}loc", canonical)
            for image_url, alt, caption in image_assets:
                image_node = ET.SubElement(image_entry, f"{{{IMAGE_NS}}}image")
                add_text(image_node, f"{{{IMAGE_NS}}}loc", image_url)
                add_text(image_node, f"{{{IMAGE_NS}}}caption", caption or alt)
                image_count += 1

        for schema in data["json_ld"]:
            if has_type(schema, "VideoObject"):
                name = str(schema.get("name", "")).strip()
                description = str(schema.get("description", "")).strip()
                thumbnail_value = schema.get("thumbnailUrl")
                thumbnail = thumbnail_value[0] if isinstance(thumbnail_value, list) and thumbnail_value else thumbnail_value
                thumbnail_url = absolute_url(str(thumbnail), canonical) if thumbnail else None
                upload_date = parse_date(schema.get("uploadDate"))
                video_resource = schema.get("contentUrl") or schema.get("embedUrl")
                resource_url = absolute_url(str(video_resource), canonical) if video_resource else None
                if not all((name, description, thumbnail_url, upload_date, resource_url)):
                    warnings.append(
                        f"{data['relative']}: VideoObject omitted from video sitemap; valid name, description, "
                        "thumbnailUrl, uploadDate and contentUrl/embedUrl are required."
                    )
                    continue
                thumbnail_is_site_asset = not is_site_url(thumbnail_url) or (
                    local_file_for_url(thumbnail_url) is not None
                    and Path(urllib.parse.urlparse(thumbnail_url).path).suffix.lower() in SUPPORTED_IMAGES
                )
                if urllib.parse.urlparse(thumbnail_url).scheme != "https" or not thumbnail_is_site_asset:
                    warnings.append(f"{data['relative']}: VideoObject omitted; thumbnail URL is invalid.")
                    continue
                if args.check_remote and (
                    thumbnail_url in remote_invalid_urls or resource_url in remote_invalid_urls
                ):
                    warnings.append(f"{data['relative']}: VideoObject omitted; a remote media URL is unreachable.")
                    continue
                if urllib.parse.urlparse(resource_url).scheme != "https":
                    warnings.append(f"{data['relative']}: VideoObject omitted; video URL must use HTTPS.")
                    continue
                if is_site_url(resource_url) and schema.get("contentUrl") and not local_file_for_url(resource_url):
                    warnings.append(f"{data['relative']}: VideoObject omitted; local contentUrl is not a published file.")
                    continue
                if is_site_url(resource_url) and schema.get("embedUrl") and not local_file_for_url(resource_url):
                    warnings.append(f"{data['relative']}: VideoObject omitted; local embedUrl is not a published page.")
                    continue
                video_entry = ET.SubElement(video_map, f"{{{SITEMAP_NS}}}url")
                add_text(video_entry, f"{{{SITEMAP_NS}}}loc", canonical)
                video_node = ET.SubElement(video_entry, f"{{{VIDEO_NS}}}video")
                add_text(video_node, f"{{{VIDEO_NS}}}thumbnail_loc", thumbnail_url)
                add_text(video_node, f"{{{VIDEO_NS}}}title", name)
                add_text(video_node, f"{{{VIDEO_NS}}}description", description)
                video_tag = "content_loc" if schema.get("contentUrl") else "player_loc"
                add_text(video_node, f"{{{VIDEO_NS}}}{video_tag}", resource_url)
                add_text(video_node, f"{{{VIDEO_NS}}}publication_date", upload_date.isoformat())
                video_count += 1

            if has_type(schema, "NewsArticle"):
                title = str(schema.get("headline") or schema.get("name") or "").strip()
                published = parse_date(schema.get("datePublished"))
                modified = parse_date(schema.get("dateModified"))
                author = schema.get("author")
                publisher = schema.get("publisher")
                authors = author if isinstance(author, list) else [author]
                author_exists = bool(authors) and all(
                    isinstance(item, dict) and bool(str(item.get("name", "")).strip())
                    for item in authors
                )
                publisher_url = (
                    absolute_url(str(publisher.get("url", "")), canonical)
                    if isinstance(publisher, dict) and publisher.get("url")
                    else None
                )
                publisher_exists = (
                    isinstance(publisher, dict)
                    and bool(str(publisher.get("name", "")).strip())
                    and bool(publisher_url)
                )
                if not all((title, published, modified, author_exists, publisher_exists)):
                    warnings.append(
                        f"{data['relative']}: NewsArticle omitted from news sitemap; headline, valid "
                        "datePublished/dateModified, named author and named publisher are required."
                    )
                    continue
                if published > now or published < news_cutoff:
                    continue
                news_entry = ET.SubElement(news_map, f"{{{SITEMAP_NS}}}url")
                add_text(news_entry, f"{{{SITEMAP_NS}}}loc", canonical)
                news_node = ET.SubElement(news_entry, f"{{{NEWS_NS}}}news")
                publication = ET.SubElement(news_node, f"{{{NEWS_NS}}}publication")
                add_text(publication, f"{{{NEWS_NS}}}name", str(publisher["name"]).strip())
                language = str(schema.get("inLanguage", "en")).strip() or "en"
                add_text(publication, f"{{{NEWS_NS}}}language", language)
                add_text(news_node, f"{{{NEWS_NS}}}publication_date", published.isoformat())
                add_text(news_node, f"{{{NEWS_NS}}}title", title)
                news_count += 1

    outputs = {
        "sitemap.xml": xml_bytes(standard_map),
        "image-sitemap.xml": xml_bytes(image_map),
        "video-sitemap.xml": xml_bytes(video_map),
        "news-sitemap.xml": xml_bytes(news_map),
    }
    for name, contents in outputs.items():
        (ROOT / name).write_bytes(contents)

    index_root = ET.Element(f"{{{SITEMAP_NS}}}sitemapindex")
    for name in [*outputs, "discovery-sitemap.xml"]:
        if name in ("video-sitemap.xml", "news-sitemap.xml") and len(ET.fromstring(outputs[name])) == 0:
            continue
        sitemap_node = ET.SubElement(index_root, f"{{{SITEMAP_NS}}}sitemap")
        add_text(sitemap_node, f"{{{SITEMAP_NS}}}loc", f"{SITE_URL}/{name}")

    (ROOT / "sitemap-index.xml").write_bytes(xml_bytes(index_root))

    report_lines = [
        "# SEO Validation Report",
        "",
        f"Generated: {now.isoformat()}",
        "",
        "## Sitemap totals",
        "",
        f"- Published HTML URLs: {len(sitemap_pages)}",
        f"- Experiment pages excluded from generated sitemaps: {len(SITEMAP_EXCLUDED_PAGES)}",
        f"- Local image entries: {image_count}",
        f"- Valid VideoObject entries: {video_count}",
        f"- Eligible NewsArticle entries published in the last 48 hours: {news_count}",
        f"- Distinct external URLs discovered in HTML: {len(external_urls)}",
        f"- Internal links checked: {internal_link_count}",
        f"- Remote HTTP checks: {'enabled' if args.check_remote else 'not run (use --check-remote)'}",
        "",
        "## Issues",
        "",
    ]
    report_lines.extend(f"- ERROR: {item}" for item in issues) if issues else report_lines.append("- None.")
    report_lines.extend(["", "## Warnings", ""])
    report_lines.extend(f"- {item}" for item in warnings) if warnings else report_lines.append("- None.")
    report_lines.append("")
    (ROOT / "seo-validation-report.md").write_text("\n".join(report_lines), encoding="utf-8")

    print(
        f"Generated 5 sitemaps: {len(sitemap_pages)} pages, {image_count} images, "
        f"{video_count} videos, {news_count} recent news articles."
    )
    print(f"Checked {internal_link_count} internal links; {len(issues)} error(s), {len(warnings)} warning(s).")
    print("Report: seo-validation-report.md")
    return 1 if issues else 0


if __name__ == "__main__":
    sys.exit(run())
