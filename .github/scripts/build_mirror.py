#!/usr/bin/env python3
"""
Builds mirror.json for Lumo Store (https://github.com/adityasaini404/lumo-store-apps).

- Validates GH_PAT before using it (falls back cleanly to GITHUB_TOKEN or anonymous if expired/revoked)
- Sums total downloads across ALL non-draft releases (not just latest) for GitHub & Codeberg repos
- Resolves GitHub stars, latest APK size, downloadUrl & ABI variants
- Supports GitLab releases + Direct APK HTTP HEAD sizes cleanly
- Never overwrites cached mirror entries with {} when individual fetches fail
- Outputs per-app & combined catalog download totals into stdout and GITHUB_STEP_SUMMARY
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


INSTALLABLE_EXTS = (".apk", ".apks", ".xapk", ".apkm")


def is_installable(filename: str) -> bool:
    lower = (filename or "").strip().lower()
    return lower.endswith(INSTALLABLE_EXTS)


def detect_arch(filename: str) -> str:
    n = (filename or "").lower()
    if "arm64" in n or "aarch64" in n:
        return "arm64-v8a"
    if "armeabi-v7a" in n or "armv7" in n or "armeabi" in n:
        return "armeabi-v7a"
    if "x86_64" in n or "x64" in n:
        return "x86_64"
    if "x86" in n:
        return "x86"
    return "universal"


def format_size(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "—"
    mb = num_bytes / (1024 * 1024)
    return f"{mb:.1f} MB" if mb >= 1.0 else f"{num_bytes // 1024} KB"


def http_json(url: str, headers: dict[str, str] | None = None, timeout: int = 15) -> Any:
    req_headers = {"User-Agent": "LumoMirror/2.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def probe_content_length(url: str, timeout: int = 10) -> int:
    if not url or not url.startswith(("http://", "https://")):
        return 0
    for method in ("HEAD", "GET"):
        try:
            headers = {"User-Agent": "LumoMirror/2.0"}
            if method == "GET":
                headers["Range"] = "bytes=0-0"
            req = urllib.request.Request(url, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                cr = resp.headers.get("Content-Range", "")
                if "/" in cr:
                    total = cr.rsplit("/", 1)[-1].strip()
                    if total.isdigit():
                        return int(total)
                cl = resp.headers.get("Content-Length", "").strip()
                if cl.isdigit() and (method == "HEAD" or int(cl) > 1):
                    return int(cl)
        except Exception:
            continue
    return 0


def pick_valid_github_token() -> str:
    candidates = [
        ("GH_PAT", os.environ.get("GH_PAT", "").strip()),
        ("GITHUB_TOKEN", os.environ.get("GITHUB_TOKEN", "").strip()),
        ("GH_TOKEN", os.environ.get("GH_TOKEN", "").strip()),
    ]
    seen: set[str] = set()
    for name, tok in candidates:
        if not tok or tok in seen:
            continue
        seen.add(tok)
        try:
            req = urllib.request.Request(
                "https://api.github.com/rate_limit",
                headers={
                    "User-Agent": "LumoMirror/2.0",
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {tok}",
                },
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                if 200 <= resp.status < 300:
                    data = json.load(resp)
                    rem = data.get("resources", {}).get("core", {}).get("remaining", 0)
                    print(f"[auth] Using valid {name} (remaining={rem})")
                    return tok
        except Exception as e:
            print(f"[auth] Ignoring {name} ({e})")
    print("[auth] Running unauthenticated GitHub requests (no valid token found)")
    return ""


def normalize_github_repo(raw: str) -> str:
    s = (raw or "").strip()
    for prefix in ("https://github.com/", "http://github.com/", "https://www.github.com/", "http://www.github.com/"):
        if s.lower().startswith(prefix):
            s = s[len(prefix):]
    for marker in ("/blob/", "/tree/", "/releases/", "/raw/"):
        if marker in s:
            s = s.split(marker, 1)[0]
    if s.endswith(".git"):
        s = s[:-4]
    return s.strip("/")


def fetch_github_mirror(repo: str, token: str) -> dict[str, Any] | None:
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    stars = 0
    try:
        repo_meta = http_json(f"https://api.github.com/repos/{repo}", headers=headers)
        if isinstance(repo_meta, dict):
            stars = int(repo_meta.get("stargazers_count", 0) or 0)
    except Exception as e:
        print(f"[github] repo meta warn for {repo}: {e}")

    releases: list[dict[str, Any]] = []
    try:
        rel_list = http_json(f"https://api.github.com/repos/{repo}/releases?per_page=30", headers=headers)
        if isinstance(rel_list, list):
            releases = [r for r in rel_list if not r.get("draft")]
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print(f"[github] no releases endpoint results for {repo}")
            return None
        raise

    if not releases:
        try:
            latest = http_json(f"https://api.github.com/repos/{repo}/releases/latest", headers=headers)
            if isinstance(latest, dict) and not latest.get("draft"):
                releases = [latest]
        except Exception:
            pass

    if not releases:
        return None

    total_downloads = 0
    release_count = 0
    chosen_release: dict[str, Any] | None = None
    chosen_assets: list[dict[str, Any]] = []

    # First compute lifetime total APK downloads across all releases
    for rel in releases:
        assets = rel.get("assets") or []
        apk_assets = [a for a in assets if is_installable(a.get("name", ""))]
        if apk_assets:
            release_count += 1
            total_downloads += sum(int(a.get("download_count", 0) or 0) for a in apk_assets)
            if chosen_release is None and not rel.get("prerelease"):
                chosen_release = rel
                chosen_assets = apk_assets

    # If only prereleases have APKs, pick the newest prerelease with APKs
    if chosen_release is None:
        for rel in releases:
            apk_assets = [a for a in (rel.get("assets") or []) if is_installable(a.get("name", ""))]
            if apk_assets:
                chosen_release = rel
                chosen_assets = apk_assets
                break

    if chosen_release is None or not chosen_assets:
        return None

    variants = [
        {
            "filename": a["name"],
            "arch": detect_arch(a["name"]),
            "size": int(a.get("size", 0) or 0),
            "downloadUrl": a["browser_download_url"],
            "downloadCount": int(a.get("download_count", 0) or 0),
        }
        for a in chosen_assets
    ]
    main = next((v for v in variants if v["arch"] == "arm64-v8a"), None) \
        or next((v for v in variants if v["arch"] == "universal"), None) \
        or variants[0]

    latest_dl = sum(v["downloadCount"] for v in variants)
    return {
        "version": chosen_release.get("tag_name", "") or "",
        "releaseNotes": chosen_release.get("body", "") or "",
        "size": main["size"],
        "downloadUrl": main["downloadUrl"],
        "downloadCount": total_downloads,
        "latestDownloadCount": latest_dl,
        "releaseCount": release_count,
        "updatedAt": chosen_release.get("published_at", "") or "",
        "stars": stars,
        "variants": variants,
    }


def fetch_codeberg_mirror(repo: str) -> dict[str, Any] | None:
    parts = [p for p in repo.strip("/").split("/") if p]
    if len(parts) < 2:
        return None
    owner, name = parts[0], parts[1]
    stars = 0
    try:
        info = http_json(f"https://codeberg.org/api/v1/repos/{owner}/{name}")
        if isinstance(info, dict):
            stars = int(info.get("stars_count", 0) or 0)
    except Exception:
        pass

    rels = http_json(f"https://codeberg.org/api/v1/repos/{owner}/{name}/releases?limit=20")
    if not isinstance(rels, list) or not rels:
        return None

    total_downloads = 0
    release_count = 0
    chosen_rel: dict[str, Any] | None = None
    chosen_assets: list[dict[str, Any]] = []
    for rel in rels:
        if rel.get("draft"):
            continue
        apk_assets = [a for a in (rel.get("assets") or []) if is_installable(a.get("name", ""))]
        if apk_assets:
            release_count += 1
            total_downloads += sum(int(a.get("download_count", 0) or 0) for a in apk_assets)
            if chosen_rel is None:
                chosen_rel = rel
                chosen_assets = apk_assets

    if chosen_rel is None or not chosen_assets:
        return None

    variants = [
        {
            "filename": a["name"],
            "arch": detect_arch(a["name"]),
            "size": int(a.get("size", 0) or 0),
            "downloadUrl": a["browser_download_url"],
            "downloadCount": int(a.get("download_count", 0) or 0),
        }
        for a in chosen_assets
    ]
    main = next((v for v in variants if v["arch"] == "arm64-v8a"), None) or variants[0]
    if main["size"] <= 0:
        main["size"] = probe_content_length(main["downloadUrl"])
    return {
        "version": chosen_rel.get("tag_name", "") or "",
        "releaseNotes": chosen_rel.get("body", "") or "",
        "size": main["size"],
        "downloadUrl": main["downloadUrl"],
        "downloadCount": total_downloads,
        "latestDownloadCount": sum(v["downloadCount"] for v in variants),
        "releaseCount": release_count,
        "updatedAt": chosen_rel.get("published_at", "") or "",
        "stars": stars,
        "variants": variants,
    }


def fetch_gitlab_mirror(app: dict[str, Any]) -> dict[str, Any] | None:
    repo = (app.get("gitlabRepo") or "").strip("/")
    if "/" not in repo:
        return None
    raw_host = (app.get("gitlabDomain") or "https://gitlab.com").strip()
    if not raw_host.startswith(("http://", "https://")):
        raw_host = f"https://{raw_host}"
    host = raw_host.rstrip("/")
    encoded = urllib.parse.quote(repo, safe="")
    rels = http_json(f"{host}/api/v4/projects/{encoded}/releases?per_page=10")
    if not isinstance(rels, list) or not rels:
        return None

    kw = (app.get("releaseKeyword") or "").strip().lower()
    if kw == "apk":
        kw = ""

    for rel in rels:
        links = (rel.get("assets") or {}).get("links") or []
        candidates = []
        for lk in links:
            dl = (lk.get("direct_asset_url") or lk.get("url") or "").strip()
            name = (lk.get("name") or dl.rsplit("/", 1)[-1]).strip()
            if not (is_installable(name) or is_installable(dl)):
                continue
            hay = f"{name} {dl}".lower()
            if kw and kw not in hay:
                continue
            candidates.append((name, dl))
        if not candidates:
            continue
        variants = []
        for name, dl in candidates[:6]:
            sz = probe_content_length(dl)
            variants.append({
                "filename": name,
                "arch": detect_arch(name),
                "size": sz,
                "downloadUrl": dl,
                "downloadCount": 0,
            })
        main = next((v for v in variants if v["arch"] == "arm64-v8a"), None) or variants[0]
        return {
            "version": rel.get("tag_name", "") or "",
            "releaseNotes": rel.get("description", "") or "",
            "size": main["size"],
            "downloadUrl": main["downloadUrl"],
            "downloadCount": 0,
            "latestDownloadCount": 0,
            "releaseCount": len(rels),
            "updatedAt": rel.get("released_at", "") or "",
            "stars": 0,
            "variants": variants,
        }
    return None


def main() -> int:
    only_keys: set[str] = set()
    args = sys.argv[1:]
    if "--only-keys" in args:
        idx = args.index("--only-keys")
        if idx + 1 < len(args):
            only_keys = {k.strip().lower() for k in args[idx + 1].split(",") if k.strip()}

    apps_path = Path("apps.json")
    mirror_path = Path("mirror.json")
    if not apps_path.exists():
        print("apps.json not found", file=sys.stderr)
        return 1

    apps = json.loads(apps_path.read_text(encoding="utf-8"))
    prev: dict[str, Any] = {}
    if mirror_path.exists():
        try:
            loaded = json.loads(mirror_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                prev = loaded
        except Exception:
            prev = {}

    token = pick_valid_github_token()
    out: dict[str, Any] = dict(prev) if only_keys else {}
    summary_rows: list[tuple[str, str, str, int, int, str]] = []
    grand_total_downloads = 0
    failed_count = 0

    for app in apps:
        app_name = (app.get("name") or app.get("id") or "App").strip()
        app_id = (app.get("id") or "").strip()
        gh_repo = normalize_github_repo(app.get("githubRepo") or "")
        gl_repo = (app.get("gitlabRepo") or "").strip("/")
        cb_repo = (app.get("codebergRepo") or "").strip("/")
        direct_dl = (app.get("downloadUrl") or "").strip()

        key = ""
        source_label = "Direct"
        if "/" in gh_repo:
            key = gh_repo
            source_label = "GitHub"
        elif "/" in cb_repo:
            key = f"cb:{cb_repo.lower()}"
            source_label = "Codeberg"
        elif "/" in gl_repo:
            key = f"gl:{gl_repo.lower()}#{app_id}" if app_id else f"gl:{gl_repo.lower()}"
            source_label = "GitLab"
        elif direct_dl.startswith(("http://", "https://")) and app_id:
            key = app_id

        if not key:
            continue

        if only_keys and key.lower() not in only_keys and app_id.lower() not in only_keys:
            continue

        entry: dict[str, Any] | None = None
        try:
            if source_label == "GitHub":
                entry = fetch_github_mirror(gh_repo, token)
            elif source_label == "Codeberg":
                entry = fetch_codeberg_mirror(cb_repo)
            elif source_label == "GitLab":
                entry = fetch_gitlab_mirror(app)
            else:
                sz = probe_content_length(direct_dl)
                if sz > 0 or app.get("version"):
                    entry = {
                        "version": app.get("version", "") or "",
                        "releaseNotes": "",
                        "size": sz,
                        "downloadUrl": direct_dl,
                        "downloadCount": 0,
                        "latestDownloadCount": 0,
                        "releaseCount": 1,
                        "updatedAt": "",
                        "stars": 0,
                        "variants": [],
                    }
        except Exception as exc:
            failed_count += 1
            print(f"[warn] {app_name} ({key or app_id}) failed: {exc}")
            if key in prev:
                entry = prev[key]
                print(f"[keep] Preserved previous mirror entry for {key}")

        if not key:
            continue

        if entry is None:
            if key in prev:
                entry = prev[key]
                print(f"[keep] Retained cached entry for {key}")
            else:
                print(f"[skip] {app_name} ({key}): no installable APK found")
                continue

        out[key] = entry
        dl_total = int(entry.get("downloadCount", 0) or 0)
        grand_total_downloads += dl_total
        sz_str = format_size(int(entry.get("size", 0) or 0))
        stars_val = int(entry.get("stars", 0) or 0)
        ver_str = entry.get("version", "—") or "—"
        summary_rows.append((app_name, ver_str, sz_str, dl_total, stars_val, source_label))
        print(f"[ok] {source_label:<8} {app_name:<22} {ver_str:<10} size={sz_str:<9} total_dl={dl_total:,} stars={stars_val}")

    # Safety guard: never wipe valid non-empty mirror.json if everything failed cleanly
    if not out and prev:
        print("[error] Fetched 0 entries; preserving existing mirror.json instead of wiping it.", file=sys.stderr)
        return 1

    grand_total_downloads = sum(int((v or {}).get("downloadCount", 0) or 0) for v in out.values())
    mirror_path.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n=== Catalog Mirror Complete: {len(out)}/{len(apps)} mirrored | Grand Total Downloads: {grand_total_downloads:,} ===")

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if step_summary:
        lines = [
            "## Lumo Store Mirror Summary",
            f"- **Apps Mirrored**: `{len(out)}` / `{len(apps)}` (`{failed_count}` warnings)",
            f"- **Combined Total Downloads**: **{grand_total_downloads:,}**",
            "",
            "| App | Source | Version | APK Size | Total Downloads | Stars |",
            "|---|---|---|---|---|---|",
        ]
        for app_name, ver_str, sz_str, dl_total, stars_val, src in sorted(summary_rows, key=lambda r: r[3], reverse=True):
            lines.append(f"| {app_name} | {src} | `{ver_str}` | {sz_str} | **{dl_total:,}** | {stars_val} |")
        with open(step_summary, "a", encoding="utf-8") as sf:
            sf.write("\n".join(lines) + "\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
