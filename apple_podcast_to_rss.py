#!/usr/bin/env python3
"""Convert an Apple Podcasts Lookup API response into a valid RSS 2.0 podcast feed.

Zero third-party dependencies (Python 3 standard library only).
Designed for Xiaoyuzhou podcasts whose feed.xyzfm.space RSS endpoint returns 403
due to CDN IP whitelisting, while Apple Podcasts Lookup JSON and episode audio URLs
remain directly accessible.
"""

from __future__ import annotations

import argparse
import datetime as dt
import email.utils
import html
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
DIRECT_CDN_RE = re.compile(
    r"^https?://dts-api\.xiaoyuzhoufm\.com/track/[^/]+/[^/]+/(media\.xyzcdn\.net/.+)$"
)
MIME_BY_EXT = {
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "mp3": "audio/mpeg",
    "ogg": "audio/ogg",
    "oga": "audio/ogg",
    "aac": "audio/aac",
    "wav": "audio/wav",
}


def strip_ctrl(text: Any) -> str:
    if text is None:
        return ""
    return XML_CTRL_RE.sub("", str(text))


def xml_esc(text: Any) -> str:
    return html.escape(strip_ctrl(text), quote=True)


def cdata_safe(text: str) -> str:
    cleaned = strip_ctrl(text).replace("]]>", "]]]]><![CDATA[>")
    return f"<![CDATA[{cleaned}]]>"


def format_rfc2822(iso_str: str | None) -> str:
    if not iso_str:
        return email.utils.format_datetime(dt.datetime.now(dt.timezone.utc))
    normalized = iso_str.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return email.utils.format_datetime(parsed.astimezone(dt.timezone.utc))
    except ValueError:
        return email.utils.format_datetime(dt.datetime.now(dt.timezone.utc))


def parse_sort_key(iso_str: str | None) -> float:
    if not iso_str:
        return 0.0
    normalized = iso_str.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return 0.0


def format_duration(millis: Any) -> str:
    try:
        total_sec = max(0, int(round(int(millis) / 1000)))
    except (TypeError, ValueError):
        return ""
    hours, rem = divmod(total_sec, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def infer_mime_type(ext: str | None, url: str) -> str:
    key = (ext or "").strip().lower().lstrip(".")
    if not key:
        path = urllib.parse.urlsplit(url).path
        if "." in path:
            key = path.rsplit(".", 1)[-1].lower()
    return MIME_BY_EXT.get(key, "audio/mpeg")


def maybe_rewrite_direct_cdn(url: str, direct_cdn: bool) -> str:
    if not direct_cdn:
        return url
    match = DIRECT_CDN_RE.match(url.strip())
    if match:
        return f"https://{match.group(1)}"
    return url


def is_explicit(rating: str | None) -> str:
    val = (rating or "").strip().lower()
    if val in ("explicit", "yes", "true"):
        return "yes"
    return "no"


def fetch_apple_lookup(podcast_id: str, country: str, limit: int, timeout: int = 30) -> dict[str, Any]:
    params = urllib.parse.urlencode(
        {
            "id": podcast_id,
            "country": country,
            "entity": "podcastEpisode",
            "limit": max(1, min(200, limit)),
        }
    )
    api_url = f"https://itunes.apple.com/lookup?{params}"
    req = urllib.request.Request(
        api_url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; ApplePodcastToRSS/1.0)",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict) or not data.get("results"):
        raise RuntimeError(f"Apple Lookup API returned no results for id={podcast_id}")
    return data


def load_cache(path: Path | None) -> dict[str, int]:
    if not path or not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): int(v) for k, v in raw.items() if str(v).isdigit()}
    except Exception:
        pass
    return {}


def save_cache(path: Path | None, cache: dict[str, int]) -> None:
    if not path:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cache, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def probe_content_length(url: str, timeout: int = 15) -> int:
    req = urllib.request.Request(
        url,
        method="HEAD",
        headers={"User-Agent": "PodcastAddict/v5"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            header = resp.headers.get("Content-Length", "0")
            if header and header.strip().isdigit():
                return int(header.strip())
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError):
        pass
    return 0


def build_rss_xml(
    data: dict[str, Any],
    *,
    direct_cdn: bool = False,
    probe_length: bool = False,
    cache_path: Path | None = None,
    description_override: str | None = None,
    self_url: str | None = None,
    language: str = "zh-cn",
) -> tuple[str, int]:
    results = data.get("results", [])
    show = next((r for r in results if r.get("wrapperType") == "track" or r.get("kind") == "podcast"), results[0])
    episodes = [
        r for r in results if r.get("wrapperType") == "podcastEpisode" or r.get("kind") == "podcast-episode"
    ]
    episodes.sort(key=lambda ep: parse_sort_key(ep.get("releaseDate")), reverse=True)

    title = strip_ctrl(show.get("collectionName") or show.get("trackName") or "Podcast")
    author = strip_ctrl(show.get("artistName") or "")
    link = strip_ctrl(show.get("collectionViewUrl") or "")
    artwork = strip_ctrl(show.get("artworkUrl600") or show.get("artworkUrl100") or "")
    category = strip_ctrl(show.get("primaryGenreName") or "")
    show_explicit = is_explicit(show.get("contentAdvisoryRating"))

    if description_override and description_override.strip():
        show_desc = strip_ctrl(description_override.strip())
    else:
        show_desc = f"{title} — {author} (Apple Podcasts Mirror RSS)" if author else f"{title} (Apple Podcasts Mirror RSS)"

    latest_date = episodes[0].get("releaseDate") if episodes else show.get("releaseDate")
    last_build_date = format_rfc2822(latest_date)

    cache = load_cache(cache_path) if probe_length else {}
    cache_dirty = False

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0"',
        '  xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"',
        '  xmlns:content="http://purl.org/rss/1.0/modules/content/"',
        '  xmlns:atom="http://www.w3.org/2005/Atom">',
        "  <channel>",
        f"    <title>{xml_esc(title)}</title>",
        f"    <link>{xml_esc(link)}</link>",
        f"    <description>{xml_esc(show_desc)}</description>",
        f"    <language>{xml_esc(language)}</language>",
        f"    <lastBuildDate>{xml_esc(last_build_date)}</lastBuildDate>",
        "    <generator>apple_podcast_to_rss.py</generator>",
    ]
    if self_url:
        lines.append(
            f'    <atom:link href="{xml_esc(self_url)}" rel="self" type="application/rss+xml" />'
        )
    if author:
        lines.append(f"    <itunes:author>{xml_esc(author)}</itunes:author>")
    lines.append(f"    <itunes:summary>{xml_esc(show_desc)}</itunes:summary>")
    lines.append(f"    <itunes:explicit>{show_explicit}</itunes:explicit>")
    if category:
        lines.append(f'    <itunes:category text="{xml_esc(category)}" />')
    if artwork:
        lines.append(f'    <itunes:image href="{xml_esc(artwork)}" />')
        lines.extend(
            [
                "    <image>",
                f"      <url>{xml_esc(artwork)}</url>",
                f"      <title>{xml_esc(title)}</title>",
                f"      <link>{xml_esc(link)}</link>",
                "    </image>",
            ]
        )

    item_count = 0
    for ep in episodes:
        raw_url = strip_ctrl(ep.get("episodeUrl") or "").strip()
        if not raw_url:
            continue
        enclosure_url = maybe_rewrite_direct_cdn(raw_url, direct_cdn)
        mime_type = infer_mime_type(ep.get("episodeFileExtension"), enclosure_url)
        guid = strip_ctrl(ep.get("episodeGuid") or ep.get("trackId") or enclosure_url)
        ep_title = strip_ctrl(ep.get("trackName") or "Untitled Episode")
        ep_link = strip_ctrl(ep.get("trackViewUrl") or link)
        ep_desc = strip_ctrl(ep.get("description") or ep.get("shortDescription") or "")
        ep_html = html.escape(ep_desc, quote=False).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br/>")
        pub_date = format_rfc2822(ep.get("releaseDate"))
        duration = format_duration(ep.get("trackTimeMillis"))
        ep_artwork = strip_ctrl(ep.get("artworkUrl600") or artwork)
        ep_explicit = is_explicit(ep.get("contentAdvisoryRating"))

        length = 0
        if probe_length:
            if guid in cache and cache[guid] > 0:
                length = cache[guid]
            else:
                length = probe_content_length(enclosure_url)
                if length > 0:
                    cache[guid] = length
                    cache_dirty = True

        lines.extend(
            [
                "    <item>",
                f"      <title>{xml_esc(ep_title)}</title>",
                f"      <link>{xml_esc(ep_link)}</link>",
                f'      <guid isPermaLink="false">{xml_esc(guid)}</guid>',
                f"      <pubDate>{xml_esc(pub_date)}</pubDate>",
                f"      <description>{xml_esc(ep_desc)}</description>",
                f"      <content:encoded>{cdata_safe(ep_html)}</content:encoded>",
                f'      <enclosure url="{xml_esc(enclosure_url)}" length="{length}" type="{xml_esc(mime_type)}" />',
            ]
        )
        if duration:
            lines.append(f"      <itunes:duration>{duration}</itunes:duration>")
        if author:
            lines.append(f"      <itunes:author>{xml_esc(author)}</itunes:author>")
        if ep_artwork:
            lines.append(f'      <itunes:image href="{xml_esc(ep_artwork)}" />')
        lines.append(f"      <itunes:explicit>{ep_explicit}</itunes:explicit>")
        lines.append("    </item>")
        item_count += 1

    lines.extend(["  </channel>", "</rss>", ""])

    if probe_length and cache_dirty:
        save_cache(cache_path, cache)

    return "\n".join(lines), item_count


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate a valid RSS 2.0 podcast feed from Apple Podcasts Lookup API JSON."
    )
    parser.add_argument("--id", default="1805433608", help="Apple Podcasts ID (default: 1805433608)")
    parser.add_argument("--output", default="zaijianchashe.xml", help="Output RSS XML file path")
    parser.add_argument("--limit", type=int, default=200, help="Max episodes to fetch (1-200, default: 200)")
    parser.add_argument("--country", default="us", help="iTunes storefront country code (default: us)")
    parser.add_argument(
        "--direct-cdn",
        action="store_true",
        help="Rewrite dts-api.xiaoyuzhoufm.com redirect URLs to direct https://media.xyzcdn.net/...",
    )
    parser.add_argument(
        "--probe-length",
        action="store_true",
        help="Send HTTP HEAD requests to populate enclosure Content-Length (slower; off by default)",
    )
    parser.add_argument(
        "--cache-file",
        default=None,
        help="Optional JSON file path to cache probed enclosure lengths by episode GUID",
    )
    parser.add_argument(
        "--description",
        default=None,
        help="Optional custom podcast channel description",
    )
    parser.add_argument(
        "--self-url",
        default=None,
        help="Optional canonical URL written to <atom:link rel=\"self\" .../>",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    data = fetch_apple_lookup(args.id, args.country, args.limit)
    cache_path = Path(args.cache_file) if args.cache_file else None
    xml_text, count = build_rss_xml(
        data,
        direct_cdn=args.direct_cdn,
        probe_length=args.probe_length,
        cache_path=cache_path,
        description_override=args.description,
        self_url=args.self_url,
    )
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(xml_text, encoding="utf-8")
    print(f"OK: wrote {count} episodes to {out_path} ({len(xml_text.encode('utf-8'))} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
