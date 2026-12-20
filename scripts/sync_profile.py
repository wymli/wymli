#!/usr/bin/env python3
"""
Date: 2026-12-18
Editor: wymli
Model: gemini-4-neon @xhigh
Agent: antigravity

Description: Generate transparent-canvas Light/Dark SVG assets (Overview, Recent Posts strips, Recent Stars strips) and sync README.md from profile.json, RSS, and GitHub APIs.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
import html
import json
import math
import os
from pathlib import Path
import re
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET

DEFAULT_CONFIG_PATH = Path("profile.json")
DEFAULT_README_PATH = Path("README.md")
DEFAULT_ASSETS_DIR = Path("assets")

BLOG_START_MARKER = "<!-- BLOG-POST-LIST:START -->"
BLOG_END_MARKER = "<!-- BLOG-POST-LIST:END -->"
STARS_START_MARKER = "<!-- RECENT-STARS:START -->"
STARS_END_MARKER = "<!-- RECENT-STARS:END -->"

LANGUAGE_COLORS: dict[str, str] = {
    "C": "#8B949E",
    "C++": "#F34B7D",
    "CSS": "#563D7C",
    "Dockerfile": "#384D54",
    "Go": "#00ADD8",
    "HTML": "#E34C26",
    "Java": "#B07219",
    "JavaScript": "#F1E05A",
    "Kotlin": "#A97BFF",
    "Lua": "#000080",
    "Python": "#3572A5",
    "Ruby": "#701516",
    "Rust": "#DEA584",
    "Shell": "#89E051",
    "Swift": "#F05138",
    "TypeScript": "#3178C6",
    "Vue": "#41B883",
    "Zig": "#EC915C",
}

DARK_COLOR_OVERRIDES: dict[str, str] = {
    "#555555": "#94A3B8",
    "#000080": "#60A5FA",
}

LANGUAGES_GRAPHQL_QUERY = """
query($login: String!) {
  user(login: $login) {
    repositories(first: 100, ownerAffiliations: OWNER, isFork: false, privacy: PUBLIC) {
      nodes {
        name
        languages(first: 10, orderBy: {field: SIZE, direction: DESC}) {
          edges {
            size
            node { name color }
          }
        }
      }
    }
  }
}
"""


@dataclass(frozen=True)
class FocusItem:
    index: str
    title: str
    items: str


@dataclass(frozen=True)
class ProfileConfig:
    username: str
    feed_url: str
    max_posts: int
    max_stars: int
    max_languages: int
    excluded_lang_repos: frozenset[str]
    excluded_star_repos: frozenset[str]
    focus: tuple[FocusItem, ...]


@dataclass(frozen=True)
class Post:
    published_at: datetime
    title: str
    url: str


@dataclass(frozen=True)
class StarredRepo:
    starred_at: datetime
    full_name: str
    url: str
    description: str
    language: str
    stargazers_count: int


@dataclass(frozen=True)
class LanguageStat:
    name: str
    percentage: float
    color: str


@dataclass(frozen=True)
class SurfaceTheme:
    border: str
    accent_primary: str
    accent_secondary: str
    post_bar: str
    star_bar: str
    badge_fill: str
    badge_fill_opacity: str
    badge_border: str
    badge_text: str
    heading: str
    title: str
    body: str
    muted: str
    divider: str
    dot_color: str
    glow: bool


THEMES: dict[str, SurfaceTheme] = {
    "dark": SurfaceTheme(
        border="#30363D",
        accent_primary="#22D3EE",
        accent_secondary="#E879F9",
        post_bar="#C084FC",
        star_bar="#22D3EE",
        badge_fill="#22D3EE",
        badge_fill_opacity="0.10",
        badge_border="#22D3EE",
        badge_text="#38E8FF",
        heading="#E879F9",
        title="#E6EDF3",
        body="#9CA3AF",
        muted="#7D8590",
        divider="#30363D",
        dot_color="#6E55A3",
        glow=True,
    ),
    "light": SurfaceTheme(
        border="#D0D7DE",
        accent_primary="#1F6E5C",
        accent_secondary="#1F6E5C",
        post_bar="#1F6E5C",
        star_bar="#1F6E5C",
        badge_fill="#1F6E5C",
        badge_fill_opacity="0.08",
        badge_border="#1F6E5C",
        badge_text="#1F6E5C",
        heading="#1F6E5C",
        title="#1F2328",
        body="#57606A",
        muted="#8C959F",
        divider="#D8DEE4",
        dot_color="#94A3B8",
        glow=False,
    ),
}


def load_profile_config(path: Path) -> ProfileConfig:
    raw = json.loads(path.read_text(encoding="utf-8"))
    focus_items = tuple(
        FocusItem(
            index=str(entry["index"]).strip(),
            title=str(entry["title"]).strip(),
            items=str(entry["items"]).strip(),
        )
        for entry in raw["focus"]
    )
    return ProfileConfig(
        username=str(raw["username"]).strip(),
        feed_url=str(raw["feed_url"]).strip(),
        max_posts=int(raw["max_posts"]),
        max_stars=int(raw["max_stars"]),
        max_languages=int(raw["max_languages"]),
        excluded_lang_repos=frozenset(raw.get("excluded_lang_repos", [])),
        excluded_star_repos=frozenset(raw.get("excluded_star_repos", [])),
        focus=focus_items,
    )


def request_bytes(
    url: str,
    headers: dict[str, str],
    data: bytes | None = None,
    timeout_seconds: int = 15,
) -> bytes:
    request = urllib.request.Request(
        url,
        data=data,
        headers=headers,
        method="POST" if data is not None else "GET",
    )
    with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
        return response.read()


def github_auth_headers(accept: str) -> dict[str, str]:
    headers = {
        "Accept": accept,
        "User-Agent": "wymli-profile-sync/1.0",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_feed_xml(feed_url: str) -> bytes:
    return request_bytes(feed_url, {"User-Agent": "wymli-profile-sync/1.0"})


def fetch_starred_json(username: str, per_page: int = 30) -> bytes:
    url = f"https://api.github.com/users/{username}/starred?per_page={per_page}"
    return request_bytes(url, github_auth_headers("application/vnd.github.star+json"))


def fetch_public_languages(
    username: str,
    max_languages: int,
    excluded_repos: frozenset[str],
) -> list[LanguageStat]:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "GITHUB_TOKEN is required to aggregate public repository languages via GitHub GraphQL API"
        )

    payload = json.dumps({"query": LANGUAGES_GRAPHQL_QUERY, "variables": {"login": username}}).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "User-Agent": "wymli-profile-sync/1.0",
    }
    resp = json.loads(request_bytes("https://api.github.com/graphql", headers, data=payload).decode("utf-8"))
    if resp.get("errors"):
        raise RuntimeError(f"GitHub GraphQL error: {resp['errors']}")

    nodes = resp["data"]["user"]["repositories"]["nodes"]
    return aggregate_languages(nodes, max_languages, excluded_repos)


def aggregate_languages(
    repo_nodes: list[dict],
    max_languages: int,
    excluded_repos: frozenset[str],
) -> list[LanguageStat]:
    totals: dict[str, int] = {}
    colors: dict[str, str] = {}

    for node in repo_nodes:
        if not node or node.get("name") in excluded_repos:
            continue
        edges = (node.get("languages") or {}).get("edges") or []
        for edge in edges:
            size = int(edge.get("size") or 0)
            lang_node = edge.get("node") or {}
            name = (lang_node.get("name") or "").strip()
            if not name or size <= 0:
                continue
            totals[name] = totals.get(name, 0) + size
            if lang_node.get("color"):
                colors[name] = lang_node["color"]

    top_pairs = sorted(totals.items(), key=lambda pair: pair[1], reverse=True)[:max_languages]
    total_bytes = sum(size for _, size in top_pairs)
    if total_bytes <= 0:
        raise ValueError("No public repository language data available")

    return [
        LanguageStat(
            name=name,
            percentage=size * 100.0 / total_bytes,
            color=colors.get(name) or LANGUAGE_COLORS.get(name, "#8B949E"),
        )
        for name, size in top_pairs
    ]


def parse_rss_posts(feed_xml: bytes, max_posts: int) -> list[Post]:
    root = ET.fromstring(feed_xml)
    posts: list[Post] = []

    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        url = (item.findtext("link") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        if not title or not url or not pub_date:
            continue

        posts.append(
            Post(
                published_at=parsedate_to_datetime(pub_date),
                title=title,
                url=url,
            )
        )

    posts.sort(key=lambda post: post.published_at, reverse=True)
    return posts[:max_posts]


def parse_starred_repos(
    raw_json: bytes,
    max_stars: int,
    excluded_repos: frozenset[str],
) -> list[StarredRepo]:
    items = json.loads(raw_json.decode("utf-8"))
    if not isinstance(items, list):
        raise ValueError("Unexpected GitHub starred API response format")

    repos: list[StarredRepo] = []
    for item in items:
        repo = item.get("repo") or {}
        full_name = (repo.get("full_name") or "").strip()
        url = (repo.get("html_url") or "").strip()
        starred_at = (item.get("starred_at") or "").strip()
        if not full_name or not url or not starred_at:
            continue
        if full_name in excluded_repos:
            continue

        repos.append(
            StarredRepo(
                starred_at=datetime.fromisoformat(starred_at.replace("Z", "+00:00")),
                full_name=full_name,
                url=url,
                description=" ".join((repo.get("description") or "").split()),
                language=(repo.get("language") or "").strip(),
                stargazers_count=int(repo.get("stargazers_count") or 0),
            )
        )
        if len(repos) >= max_stars:
            break

    return repos


def format_star_count(count: int) -> str:
    if count >= 1000:
        return f"{count / 1000:.1f}k"
    return str(count)


def truncate_display_text(text: str, max_units: int) -> str:
    if not text:
        return "—"

    units = 0
    chars: list[str] = []
    for ch in text:
        width = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if units + width > max_units:
            clipped = "".join(chars)
            if ch.isascii() and ch.isalnum() and " " in clipped[-16:]:
                clipped = clipped.rsplit(" ", 1)[0]
            return clipped.rstrip(" ,.;:-/+，。；：") + "…"
        chars.append(ch)
        units += width

    return text


def resolve_lang_color(raw_color: str, theme_name: str) -> str:
    if theme_name == "dark":
        return DARK_COLOR_OVERRIDES.get(raw_color.lower(), raw_color)
    return raw_color


def build_donut_arcs(
    languages: list[LanguageStat],
    cx: float,
    cy: float,
    radius: float,
    theme_name: str,
) -> str:
    circumference = 2.0 * math.pi * radius
    gap = 2.4 if len(languages) > 1 else 0.0
    offset = 0.0
    segments: list[str] = []

    for lang in languages:
        arc_len = circumference * (lang.percentage / 100.0)
        visible = max(arc_len - gap, 1.5)
        color = resolve_lang_color(lang.color, theme_name)
        segments.append(
            f'    <circle cx="{cx:.1f}" cy="{cy:.1f}" r="{radius:.1f}" fill="none" '
            f'stroke="{color}" stroke-width="12" stroke-dasharray="{visible:.2f} {circumference:.2f}" '
            f'stroke-dashoffset="{-offset:.2f}" transform="rotate(-90 {cx:.1f} {cy:.1f})" />'
        )
        offset += arc_len

    return "\n".join(segments)


def render_overview_svg(
    focus_items: tuple[FocusItem, ...],
    languages: list[LanguageStat],
    theme_name: str,
) -> str:
    theme = THEMES[theme_name]
    glow_attr = ' filter="url(#glow)"' if theme.glow else ""
    soft_glow = ' filter="url(#soft)"' if theme.glow else ""

    defs_extra = ""
    if theme.glow:
        defs_extra += (
            '    <filter id="glow" x="-35%" y="-35%" width="170%" height="170%">\n'
            '      <feGaussianBlur stdDeviation="2.4" result="blur" />\n'
            '      <feMerge><feMergeNode in="blur" /><feMergeNode in="SourceGraphic" /></feMerge>\n'
            "    </filter>\n"
            '    <filter id="soft" x="-35%" y="-35%" width="170%" height="170%">\n'
            '      <feGaussianBlur stdDeviation="1.4" result="blur" />\n'
            '      <feMerge><feMergeNode in="blur" /><feMergeNode in="SourceGraphic" /></feMerge>\n'
            "    </filter>\n"
            '    <radialGradient id="donut-glow" cx="89%" cy="56%" r="22%">\n'
            f'      <stop offset="0%" stop-color="{theme.accent_primary}" stop-opacity="0.14" />\n'
            f'      <stop offset="100%" stop-color="{theme.accent_primary}" stop-opacity="0" />\n'
            "    </radialGradient>\n"
        )

    ambient_layer = '    <rect width="880" height="272" fill="url(#donut-glow)" />\n' if theme.glow else ""

    focus_blocks: list[str] = []
    start_y = 66
    row_step = 52
    for idx, entry in enumerate(focus_items):
        y = start_y + idx * row_step
        focus_blocks.append(
            f"  <g>\n"
            f'    <rect x="24" y="{y - 12}" width="24" height="17" rx="4" '
            f'fill="{theme.badge_fill}" fill-opacity="{theme.badge_fill_opacity}" '
            f'stroke="{theme.badge_border}" stroke-opacity="0.45" stroke-width="0.9" />\n'
            f'    <text x="36" y="{y}" text-anchor="middle" font-family="\'SF Mono\', ui-monospace, Menlo, Consolas, monospace" '
            f'font-size="10" font-weight="600" fill="{theme.badge_text}">{html.escape(entry.index)}</text>\n'
            f'    <text x="58" y="{y}" font-family="-apple-system, BlinkMacSystemFont, \'Segoe UI\', sans-serif" '
            f'font-size="13.5" font-weight="700" fill="{theme.title}">{html.escape(entry.title)}</text>\n'
            f'    <text x="58" y="{y + 19}" font-family="-apple-system, BlinkMacSystemFont, \'Segoe UI\', sans-serif" '
            f'font-size="12.5" fill="{theme.body}">{html.escape(entry.items)}</text>\n'
            f"  </g>"
        )

    legend_blocks: list[str] = []
    leg_start_y = 78
    leg_step = 30
    for idx, lang in enumerate(languages):
        y = leg_start_y + idx * leg_step
        color = resolve_lang_color(lang.color, theme_name)
        legend_blocks.append(
            f'  <circle cx="576" cy="{y - 3.5}" r="3.6" fill="{color}"{soft_glow} />\n'
            f'  <text x="588" y="{y}" font-family="\'SF Mono\', ui-monospace, Menlo, Consolas, monospace" '
            f'font-size="11" font-weight="500" fill="{theme.title}">{html.escape(lang.name)}</text>\n'
            f'  <text x="716" y="{y}" text-anchor="end" font-family="\'SF Mono\', ui-monospace, Menlo, Consolas, monospace" '
            f'font-size="10.5" fill="{theme.muted}">{lang.percentage:.1f}%</text>'
        )

    donut_arcs = build_donut_arcs(languages, cx=794.0, cy=152.0, radius=49.0, theme_name=theme_name)
    top_lang = languages[0]

    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 272" role="img" '
        'aria-label="Overview: Engineering focus areas and top public repository languages">\n'
        "  <defs>\n"
        f"{defs_extra}"
        '    <pattern id="dots" width="22" height="22" patternUnits="userSpaceOnUse">\n'
        f'      <circle cx="1.5" cy="1.5" r="0.85" fill="{theme.dot_color}" opacity="0.22" />\n'
        "    </pattern>\n"
        '    <linearGradient id="top-beam" gradientUnits="userSpaceOnUse" x1="24" y1="1" x2="480" y2="1">\n'
        f'      <stop offset="0%" stop-color="{theme.accent_secondary}" stop-opacity="0" />\n'
        f'      <stop offset="32%" stop-color="{theme.accent_secondary}" stop-opacity="0.72" />\n'
        f'      <stop offset="70%" stop-color="{theme.accent_primary}" stop-opacity="0.82" />\n'
        f'      <stop offset="100%" stop-color="{theme.accent_primary}" stop-opacity="0" />\n'
        "    </linearGradient>\n"
        '    <linearGradient id="vdiv" gradientUnits="userSpaceOnUse" x1="550" y1="16" x2="550" y2="256">\n'
        f'      <stop offset="0%" stop-color="{theme.divider}" stop-opacity="0.2" />\n'
        f'      <stop offset="18%" stop-color="{theme.divider}" stop-opacity="0.95" />\n'
        f'      <stop offset="82%" stop-color="{theme.divider}" stop-opacity="0.95" />\n'
        f'      <stop offset="100%" stop-color="{theme.divider}" stop-opacity="0.2" />\n'
        "    </linearGradient>\n"
        '    <clipPath id="clip"><rect x="1" y="1" width="878" height="270" rx="9.5" /></clipPath>\n'
        "  </defs>\n"
        f'  <rect x="0.5" y="0.5" width="879" height="271" rx="10" fill="none" stroke="{theme.border}" stroke-width="1" />\n'
        '  <g clip-path="url(#clip)">\n'
        f"{ambient_layer}"
        '    <rect width="880" height="272" fill="url(#dots)" />\n'
        f'    <rect x="24" y="0.5" width="456" height="1.6" fill="url(#top-beam)"{soft_glow} />\n'
        "  </g>\n"
        f'  <text x="24" y="29" font-family="\'SF Mono\', ui-monospace, Menlo, Consolas, monospace" '
        f'font-size="10.5" font-weight="600" letter-spacing="1.6" fill="{theme.heading}"{soft_glow}>FOCUS</text>\n'
        f'  <text x="572" y="29" font-family="\'SF Mono\', ui-monospace, Menlo, Consolas, monospace" '
        f'font-size="10.5" font-weight="600" letter-spacing="1.6" fill="{theme.heading}"{soft_glow}>LANGUAGES</text>\n'
        f'  <text x="856" y="29" text-anchor="end" font-family="\'SF Mono\', ui-monospace, Menlo, Consolas, monospace" '
        f'font-size="9.5" font-weight="600" letter-spacing="1.1" fill="{theme.muted}">TOP {len(languages)} · PUBLIC</text>\n'
        f'  <rect x="24" y="39" width="504" height="0.8" fill="{theme.divider}" opacity="0.85" />\n'
        f'  <rect x="572" y="39" width="284" height="0.8" fill="{theme.divider}" opacity="0.85" />\n'
        '  <rect x="549.5" y="16" width="1" height="240" fill="url(#vdiv)" />\n'
        + "\n".join(focus_blocks)
        + "\n"
        + "\n".join(legend_blocks)
        + "\n"
        f'  <circle cx="794" cy="152" r="49" fill="none" stroke="{theme.divider}" stroke-width="12" opacity="0.3" />\n'
        f'  <g{glow_attr if theme.glow else ""}>\n'
        f"{donut_arcs}\n"
        "  </g>\n"
        f'  <text x="794" y="149" text-anchor="middle" font-family="\'SF Mono\', ui-monospace, Menlo, Consolas, monospace" '
        f'font-size="15" font-weight="700" fill="{theme.title}">{top_lang.percentage:.0f}%</text>\n'
        f'  <text x="794" y="166" text-anchor="middle" font-family="\'SF Mono\', ui-monospace, Menlo, Consolas, monospace" '
        f'font-size="9.5" font-weight="600" letter-spacing="0.8" fill="{theme.muted}">{html.escape(top_lang.name.upper())}</text>\n'
        "</svg>\n"
    )


def render_post_strip_svg(post: Post, theme_name: str) -> str:
    theme = THEMES[theme_name]
    date_label = post.published_at.strftime("%Y-%m-%d")
    title_label = html.escape(truncate_display_text(post.title, max_units=78))
    soft_glow = ' filter="url(#soft)"' if theme.glow else ""
    line_color = "#21262D" if theme_name == "dark" else "#EAECEF"
    date_color = "#C084FC" if theme_name == "dark" else "#57606A"

    defs = (
        '  <defs>\n'
        '    <filter id="soft" x="-40%" y="-40%" width="180%" height="180%">\n'
        '      <feGaussianBlur stdDeviation="1.4" result="blur" />\n'
        '      <feMerge><feMergeNode in="blur" /><feMergeNode in="SourceGraphic" /></feMerge>\n'
        "    </filter>\n"
        '    <linearGradient id="rule" gradientUnits="userSpaceOnUse" x1="0" y1="35" x2="880" y2="35">\n'
        f'      <stop offset="0%" stop-color="{theme.post_bar}" stop-opacity="0.35" />\n'
        f'      <stop offset="16%" stop-color="{line_color}" stop-opacity="0.95" />\n'
        f'      <stop offset="100%" stop-color="{line_color}" stop-opacity="0.7" />\n'
        "    </linearGradient>\n"
        "  </defs>\n"
        if theme.glow
        else (
            '  <defs>\n'
            '    <linearGradient id="rule" gradientUnits="userSpaceOnUse" x1="0" y1="35" x2="880" y2="35">\n'
            f'      <stop offset="0%" stop-color="{line_color}" stop-opacity="0.9" />\n'
            f'      <stop offset="100%" stop-color="{line_color}" stop-opacity="0.5" />\n'
            "    </linearGradient>\n"
            "  </defs>\n"
        )
    )

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 36" role="img" '
        f'aria-label="{date_label} — {html.escape(post.title)}">\n'
        f"{defs}"
        f'  <circle cx="8" cy="18" r="2.1" fill="{theme.post_bar}" opacity="0.85"{soft_glow} />\n'
        f'  <text x="22" y="21.5" font-family="\'SF Mono\', ui-monospace, Menlo, Consolas, monospace" '
        f'font-size="11" font-weight="500" fill="{date_color}">{date_label}</text>\n'
        f'  <text x="116" y="22" font-family="-apple-system, BlinkMacSystemFont, \'Segoe UI\', sans-serif" '
        f'font-size="13.5" font-weight="500" fill="{theme.title}">{title_label}</text>\n'
        f'  <text x="872" y="21.5" text-anchor="end" font-family="\'SF Mono\', ui-monospace, Menlo, Consolas, monospace" '
        f'font-size="11" fill="{theme.muted}">↗</text>\n'
        '  <rect x="0" y="35" width="880" height="0.85" fill="url(#rule)" />\n'
        "</svg>\n"
    )


def render_star_strip_svg(repo: StarredRepo, theme_name: str) -> str:
    theme = THEMES[theme_name]
    short_date = repo.starred_at.strftime("%m-%d")
    owner, _, name = repo.full_name.partition("/")
    clipped_full = truncate_display_text(repo.full_name, max_units=29)
    if "/" in clipped_full and name:
        disp_owner, _, disp_repo = clipped_full.partition("/")
        repo_tspans = (
            f'<tspan fill="{theme.muted}" font-weight="400">{html.escape(disp_owner)}/</tspan>'
            f'<tspan fill="{theme.title}" font-weight="600">{html.escape(disp_repo)}</tspan>'
        )
    else:
        repo_tspans = f'<tspan fill="{theme.title}" font-weight="600">{html.escape(clipped_full)}</tspan>'

    desc_label = html.escape(truncate_display_text(repo.description, max_units=52))
    star_label = format_star_count(repo.stargazers_count)
    lang_color = LANGUAGE_COLORS.get(repo.language, theme.accent_primary)
    soft_glow = ' filter="url(#soft)"' if theme.glow else ""
    line_color = "#21262D" if theme_name == "dark" else "#EAECEF"
    date_color = "#C084FC" if theme_name == "dark" else "#57606A"

    defs = (
        '  <defs>\n'
        '    <filter id="soft" x="-40%" y="-40%" width="180%" height="180%">\n'
        '      <feGaussianBlur stdDeviation="1.4" result="blur" />\n'
        '      <feMerge><feMergeNode in="blur" /><feMergeNode in="SourceGraphic" /></feMerge>\n'
        "    </filter>\n"
        '    <linearGradient id="rule" gradientUnits="userSpaceOnUse" x1="0" y1="35" x2="880" y2="35">\n'
        f'      <stop offset="0%" stop-color="{theme.star_bar}" stop-opacity="0.38" />\n'
        f'      <stop offset="16%" stop-color="{line_color}" stop-opacity="0.95" />\n'
        f'      <stop offset="100%" stop-color="{line_color}" stop-opacity="0.7" />\n'
        "    </linearGradient>\n"
        "  </defs>\n"
        if theme.glow
        else (
            '  <defs>\n'
            '    <linearGradient id="rule" gradientUnits="userSpaceOnUse" x1="0" y1="35" x2="880" y2="35">\n'
            f'      <stop offset="0%" stop-color="{line_color}" stop-opacity="0.9" />\n'
            f'      <stop offset="100%" stop-color="{line_color}" stop-opacity="0.5" />\n'
            "    </linearGradient>\n"
            "  </defs>\n"
        )
    )
    lang_block = (
        f'  <circle cx="722" cy="18" r="2.8" fill="{lang_color}" />\n'
        f'  <text x="731" y="21.5" font-family="\'SF Mono\', ui-monospace, Menlo, Consolas, monospace" '
        f'font-size="10.5" fill="{theme.muted}">{html.escape(repo.language)}</text>\n'
        if repo.language
        else ""
    )

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 36" role="img" '
        f'aria-label="{html.escape(repo.full_name)} ({star_label} stars)">\n'
        f"{defs}"
        f'  <circle cx="8" cy="18" r="2.1" fill="{theme.star_bar}" opacity="0.85"{soft_glow} />\n'
        f'  <text x="22" y="21.5" font-family="\'SF Mono\', ui-monospace, Menlo, Consolas, monospace" '
        f'font-size="11" font-weight="500" fill="{date_color}">{short_date}</text>\n'
        f'  <text x="76" y="21.5" font-family="\'SF Mono\', ui-monospace, Menlo, Consolas, monospace" '
        f'font-size="12">{repo_tspans}</text>\n'
        f'  <text x="328" y="21.5" font-family="-apple-system, BlinkMacSystemFont, \'Segoe UI\', sans-serif" '
        f'font-size="12.5" fill="{theme.body}">{desc_label}</text>\n'
        f"{lang_block}"
        f'  <text x="872" y="21.5" text-anchor="end" font-family="\'SF Mono\', ui-monospace, Menlo, Consolas, monospace" '
        f'font-size="10.5" font-weight="500">\n'
        f'    <tspan fill="{theme.accent_primary}"{soft_glow}>★ </tspan>'
        f'<tspan fill="{theme.body}">{star_label}</tspan>'
        f'<tspan fill="{theme.muted}">  ↗</tspan>\n'
        "  </text>\n"
        '  <rect x="0" y="35" width="880" height="0.85" fill="url(#rule)" />\n'
        "</svg>\n"
    )


def write_text_if_changed(path: Path, content: str) -> bool:
    if path.exists() and path.read_text(encoding="utf-8") == content:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return True


def sync_numbered_svgs(
    items: list,
    target_dir: Path,
    prefix: str,
    renderer,
) -> bool:
    changed = False
    expected_files: set[str] = set()

    for index, item in enumerate(items, start=1):
        for theme_name in ("dark", "light"):
            filename = f"{prefix}-{index}-{theme_name}.svg"
            expected_files.add(filename)
            if write_text_if_changed(target_dir / filename, renderer(item, theme_name)):
                changed = True

    if target_dir.exists():
        for existing in target_dir.glob(f"{prefix}-*.svg"):
            if existing.name not in expected_files:
                existing.unlink()
                changed = True

    return changed


def format_strips_html(
    entries: list[tuple[str, str]],
    rel_dir: str,
    prefix: str,
) -> str:
    blocks: list[str] = []
    for index, (url, alt_text) in enumerate(entries, start=1):
        safe_url = html.escape(url, quote=True)
        safe_alt = html.escape(alt_text, quote=True)
        blocks.append(
            f'  <a href="{safe_url}">\n'
            "    <picture>\n"
            f'      <source media="(prefers-color-scheme: dark)" srcset="{rel_dir}/{prefix}-{index}-dark.svg">\n'
            f'      <source media="(prefers-color-scheme: light)" srcset="{rel_dir}/{prefix}-{index}-light.svg">\n'
            f'      <img alt="{safe_alt}" src="{rel_dir}/{prefix}-{index}-light.svg" width="100%">\n'
            "    </picture>\n"
            "  </a>"
        )
    return "<p>\n" + "<br>\n".join(blocks) + "\n</p>"


def replace_marked_section(content: str, start_marker: str, end_marker: str, rendered: str) -> str:
    pattern = re.compile(
        rf"({re.escape(start_marker)}\n)(.*?)({re.escape(end_marker)})",
        re.DOTALL,
    )
    if not pattern.search(content):
        raise ValueError(f"Markers {start_marker} / {end_marker} not found in README")

    return pattern.sub(
        lambda match: f"{match.group(1)}{rendered}\n{match.group(3)}",
        content,
        count=1,
    )


def sync_profile(config_path: Path, readme_path: Path, assets_dir: Path) -> bool:
    config = load_profile_config(config_path)

    posts = parse_rss_posts(fetch_feed_xml(config.feed_url), config.max_posts)
    if not posts:
        raise ValueError(f"No valid RSS posts found at {config.feed_url}")

    stars = parse_starred_repos(
        fetch_starred_json(config.username),
        config.max_stars,
        config.excluded_star_repos,
    )
    if not stars:
        raise ValueError(f"No starred repositories found for {config.username}")

    languages = fetch_public_languages(
        config.username,
        config.max_languages,
        config.excluded_lang_repos,
    )

    changed = False
    for theme_name in ("dark", "light"):
        overview_svg = render_overview_svg(config.focus, languages, theme_name)
        if write_text_if_changed(assets_dir / f"overview-{theme_name}.svg", overview_svg):
            changed = True

    if sync_numbered_svgs(posts, assets_dir / "posts", "post", render_post_strip_svg):
        changed = True
    if sync_numbered_svgs(stars, assets_dir / "stars", "star", render_star_strip_svg):
        changed = True

    post_entries = [(p.url, f"{p.published_at.strftime('%Y-%m-%d')} — {p.title}") for p in posts]
    star_entries = [(s.url, f"{s.full_name} — {s.description or 'Starred repository'}") for s in stars]

    original = readme_path.read_text(encoding="utf-8")
    updated = replace_marked_section(
        original,
        BLOG_START_MARKER,
        BLOG_END_MARKER,
        format_strips_html(post_entries, "./assets/posts", "post"),
    )
    updated = replace_marked_section(
        updated,
        STARS_START_MARKER,
        STARS_END_MARKER,
        format_strips_html(star_entries, "./assets/stars", "star"),
    )
    if updated != original:
        readme_path.write_text(updated, encoding="utf-8")
        changed = True

    return changed


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate transparent profile SVGs and sync README.md")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--readme", type=Path, default=DEFAULT_README_PATH)
    parser.add_argument("--assets-dir", type=Path, default=DEFAULT_ASSETS_DIR)
    args = parser.parse_args()

    changed = sync_profile(args.config, args.readme, args.assets_dir)
    print("Profile updated." if changed else "Profile already up to date.")


if __name__ == "__main__":
    main()
