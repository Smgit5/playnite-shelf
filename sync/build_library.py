#!/usr/bin/env python3
"""Build a web-ready game library from a Playnite JSON export.

Reads a Playnite export, normalizes every game to the schema used by
web/mock-library.json, converts local cover/background art to WebP, and
writes <out-dir>/library.json.

Usage:
    python sync/build_library.py
    python sync/build_library.py --input library.json --media-root "C:/Playnite" --out-dir web/dist-local
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

try:
    from PIL import Image
except ImportError:  # pragma: no cover - friendly message instead of a traceback
    sys.exit("Pillow is required. Install it with: pip install -r sync/requirements.txt")

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_INPUT = SCRIPT_DIR.parent / "web" / "mock-library.json"
DEFAULT_OUT_DIR = SCRIPT_DIR.parent / "web" / "dist-local"

COVER_MAX_WIDTH = 360
COVER_QUALITY = 80
BACKGROUND_MAX_WIDTH = 1280
BACKGROUND_QUALITY = 75

IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def slugify(value: str) -> str:
    """Turn a name into a safe file name, e.g. 'Hollow Knight' -> 'hollow-knight'."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = text.encode("ascii", "ignore").decode("ascii").lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text or "game"


def text_of(value) -> str:
    """Read a string from a plain value or a Playnite object like {'Name': '...'}."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("Name", "name", "Value", "value"):
            if key in value:
                return text_of(value[key])
    if isinstance(value, (list, tuple)):
        return ", ".join(filter(None, (text_of(item) for item in value)))
    return str(value).strip()


def first_value(game: dict, *keys):
    """Return the first present, non-empty value for any of the given keys."""
    for key in keys:
        if key in game and game[key] not in (None, "", [], {}):
            return game[key]
    return None


def to_number(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).replace(",", ".").strip())
    except (TypeError, ValueError):
        return None


def release_year(game: dict) -> int | None:
    year = to_number(first_value(game, "releaseYear", "ReleaseYear"))
    if year and 1000 <= year <= 3000:
        return int(year)

    raw = first_value(game, "ReleaseDate", "releaseDate", "Released")
    if raw:
        match = re.search(r"(1[89]\d{2}|20\d{2}|21\d{2})", str(raw))
        if match:
            return int(match.group(1))
    return None


def genres_of(game: dict) -> list[str]:
    raw = first_value(game, "genres", "Genres", "Tags", "tags")
    if raw is None:
        return []
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, dict):
        raw = [raw]
    if isinstance(raw, (list, tuple)):
        result = []
        for item in raw:
            name = text_of(item)
            if name and name not in result:
                result.append(name)
        return result
    return []


def playtime_hours(game: dict) -> float:
    # Already in hours (mock schema).
    hours = to_number(first_value(game, "playtimeHours", "PlaytimeHours"))
    if hours is not None:
        return round(max(hours, 0.0), 1)

    # Playnite exports playtime in seconds.
    seconds = to_number(first_value(game, "Playtime", "playtime", "PlaytimeSeconds", "playtimeSeconds"))
    if seconds is not None:
        return round(max(seconds, 0.0) / 3600.0, 1)
    return 0.0


def image_path_of(game: dict, *keys) -> str:
    raw = first_value(game, *keys)
    if isinstance(raw, dict):
        raw = first_value(raw, "Path", "path", "File", "file")
    return str(raw).strip() if raw else ""


# ---------------------------------------------------------------------------
# Image lookup and conversion
# ---------------------------------------------------------------------------

def find_source_image(raw_path: str, media_root: Path | None) -> Path | None:
    """Find an image file on disk, trying the path as-is and under media-root."""
    if not raw_path or raw_path.lower().startswith(("http://", "https://", "data:")):
        return None

    normalized = raw_path.replace("\\", "/").lstrip("/")
    candidates: list[Path] = []

    direct = Path(raw_path)
    if direct.is_absolute():
        candidates.append(direct)
    else:
        candidates.append(Path.cwd() / normalized)

    if media_root is not None:
        candidates.append(media_root / normalized)
        candidates.append(media_root / Path(normalized).name)
        # Playnite stores files under <library>/library/files/...
        if normalized.lower().startswith("library/"):
            candidates.append(media_root / normalized[len("library/"):])
        else:
            candidates.append(media_root / "library" / normalized)

    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def resolve_playnite_media(media_root: Path | None, playnite_id: str | None) -> tuple[Path | None, Path | None]:
    """Fallback lookup in <media-root>/files/<playniteId> or <media-root>/<playniteId>."""
    if media_root is None or not playnite_id:
        return None, None

    candidates = [
        media_root / "files" / playnite_id,
        media_root / playnite_id,
    ]
    media_dir = next((p for p in candidates if p.is_dir()), None)
    if not media_dir:
        return None, None

    files = sorted(
        (p for p in media_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS),
        key=lambda p: p.name.lower(),
    )
    if not files:
        return None, None

    cover = next((p for p in files if p.stem.lower().startswith("cover")), None)
    background = next(
        (p for p in files if p.stem.lower().startswith(("background", "hero"))),
        None,
    )

    if cover is None or background is None:
        sized: list[tuple[Path, int, int]] = []
        for p in files:
            try:
                with Image.open(p) as im:
                    w, h = im.size
                sized.append((p, w, h))
            except OSError:
                continue

        if cover is None and sized:
            portrait = [item for item in sized if item[2] > item[1]]
            cover = portrait[0][0] if portrait else sized[0][0]

        if background is None and len(sized) > 1:
            landscape = [item for item in sized if item[1] > item[2] and item[0] != cover]
            if landscape:
                background = max(landscape, key=lambda item: item[1])[0]

    return cover, background


def convert_image(source: Path, target: Path, max_width: int, quality: int) -> bool:
    """Resize (never upscale) and save as WebP. Returns True if a file was written."""
    try:
        if target.is_file() and target.stat().st_mtime >= source.stat().st_mtime:
            return False  # already up to date
    except OSError:
        pass

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(source) as image:
            image.load()
            if image.mode not in ("RGB", "RGBA"):
                image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
            if image.width > max_width:
                height = max(1, round(image.height * max_width / image.width))
                image = image.resize((max_width, height), Image.LANCZOS)
            image.save(target, "WEBP", quality=quality, method=6)
        return True
    except Exception as error:  # noqa: BLE001 - one bad image must not stop the build
        print(f"  ! could not convert {source.name}: {error}", file=sys.stderr)
        return False


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------

def normalize_game(game: dict, used_ids: set[str]) -> dict:
    name = text_of(first_value(game, "name", "Name")) or "Unknown game"

    base_id = slugify(name)
    game_id = base_id
    counter = 2
    while game_id in used_ids:
        game_id = f"{base_id}-{counter}"
        counter += 1
    used_ids.add(game_id)

    platform = text_of(first_value(game, "platform", "Platform", "platforms", "Platforms")) or "Unknown"
    source = text_of(first_value(game, "source", "Source", "sourceName", "SourceName")) or "Unknown"
    hours = playtime_hours(game)

    status = text_of(first_value(game, "completionStatus", "CompletionStatus"))
    if not status:
        status = "Played" if hours > 0 else "Not Played"

    return {
        "id": game_id,
        "name": name,
        "platform": platform,
        "source": source,
        "playtimeHours": hours,
        "completionStatus": status,
        "releaseYear": release_year(game),
        "genres": genres_of(game),
        "coverUrl": text_of(first_value(game, "coverUrl", "CoverImage", "coverImage")),
        "backgroundUrl": text_of(first_value(game, "backgroundUrl", "BackgroundImage", "backgroundImage")),
    }


def load_games(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8-sig") as handle:
        data = json.load(handle)

    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("games", "Games", "Items", "items"):
            if isinstance(data.get(key), list):
                return [item for item in data[key] if isinstance(item, dict)]
    raise ValueError(f"No games list found in {path}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build a web-ready library from a Playnite JSON export.")
    parser.add_argument("--input", type=Path, default=None,
                        help="Playnite exported JSON file (default: web/mock-library.json)")
    parser.add_argument("--media-root", type=Path, default=None,
                        help="Folder that holds Playnite cover/background image files")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR,
                        help="Output folder (default: web/dist-local)")
    return parser.parse_args()


def resolve(path: Path | None, fallback: Path) -> Path:
    """Resolve a user path; relative paths are taken from the current folder."""
    if path is None:
        return fallback
    return path.expanduser().resolve()


def main() -> int:
    args = parse_args()

    input_path = resolve(args.input, DEFAULT_INPUT)
    if not input_path.is_file():
        if args.input is not None:
            print(f"Input not found: {input_path}")
        print(f"Falling back to {DEFAULT_INPUT}")
        input_path = DEFAULT_INPUT
    if not input_path.is_file():
        print(f"Error: no input file at {input_path}", file=sys.stderr)
        return 1

    out_dir = resolve(args.out_dir, DEFAULT_OUT_DIR)
    media_root = args.media_root.expanduser().resolve() if args.media_root else None
    if media_root is not None and not media_root.is_dir():
        print(f"Warning: media root not found: {media_root}", file=sys.stderr)
        media_root = None

    print(f"Input:      {input_path}")
    print(f"Media root: {media_root if media_root else '(none)'}")
    print(f"Output:     {out_dir}")

    try:
        raw_games = load_games(input_path)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"Error: could not read games: {error}", file=sys.stderr)
        return 1

    covers_dir = out_dir / "covers"
    backgrounds_dir = out_dir / "backgrounds"
    covers_dir.mkdir(parents=True, exist_ok=True)
    backgrounds_dir.mkdir(parents=True, exist_ok=True)

    used_ids: set[str] = set()
    games: list[dict] = []
    covers_converted = 0
    backgrounds_converted = 0

    for raw in raw_games:
        game = normalize_game(raw, used_ids)
        playnite_id = text_of(first_value(raw, "playniteId", "PlayniteId", "Id", "id"))
        fallback_cover, fallback_bg = resolve_playnite_media(media_root, playnite_id)

        cover_source = (
            find_source_image(image_path_of(raw, "CoverImage", "coverImage", "coverUrl"), media_root)
            or fallback_cover
        )
        if cover_source is not None:
            target = covers_dir / f"{game['id']}.webp"
            if convert_image(cover_source, target, COVER_MAX_WIDTH, COVER_QUALITY):
                covers_converted += 1
            if target.is_file():
                game["coverUrl"] = f"./covers/{game['id']}.webp"

        background_source = (
            find_source_image(
                image_path_of(raw, "BackgroundImage", "backgroundImage", "backgroundUrl"), media_root
            )
            or fallback_bg
        )
        if background_source is not None:
            target = backgrounds_dir / f"{game['id']}.webp"
            if convert_image(background_source, target, BACKGROUND_MAX_WIDTH, BACKGROUND_QUALITY):
                backgrounds_converted += 1
            if target.is_file():
                game["backgroundUrl"] = f"./backgrounds/{game['id']}.webp"

        games.append(game)

    library = {
        "updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "games": games,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "library.json").open("w", encoding="utf-8") as handle:
        json.dump(library, handle, indent=2, ensure_ascii=False)
        handle.write("\n")

    total_bytes = 0
    for folder in (covers_dir, backgrounds_dir):
        for webp in folder.glob("*.webp"):
            try:
                total_bytes += webp.stat().st_size
            except OSError:
                pass

    print()
    print("Done.")
    print(f"  Games processed:      {len(games)}")
    print(f"  Covers converted:     {covers_converted}")
    print(f"  Backgrounds converted: {backgrounds_converted}")
    print(f"  WebP size:            {total_bytes / (1024 * 1024):.2f} MB")
    print(f"  Library:              {out_dir / 'library.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())