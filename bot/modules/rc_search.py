"""Rclone library search and management.

A global cached ``rclone lsjson`` index of
``RCLONE_REMOTE`` with size/type/date filters, pagination, ``rclone about``
storage info and sudo-confirmed deletion. Blocking rclone calls run in the
bot thread pool so the event loop never freezes.
"""

import asyncio
import json
import re
import subprocess
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from heapq import nlargest
from html import escape
from pathlib import Path, PurePosixPath
from time import monotonic
from urllib.parse import quote
from uuid import uuid4

from rapidfuzz import fuzz

from .. import LOGGER, sudo_users
from ..core.config_manager import BinConfig, Config
from ..helper.ext_utils.bot_utils import new_task, sync_to_async
from ..helper.ext_utils.status_utils import get_readable_file_size as format_size
from ..helper.telegram_helper.button_build import ButtonMaker
from ..helper.telegram_helper.filters import CustomFilters
from ..helper.telegram_helper.message_utils import (
    delete_message,
    edit_message,
    send_message,
)

RESULTS_PER_PAGE = 4
INDEX_TTL = 600  # Refresh every 10 minutes
SEARCH_CACHE_LIMIT = 50
LATEST_LIMIT = 500
DELETE_REQUEST_TTL = 3600
DELETE_TARGET_LIMIT = 20

# Store search results temporarily
search_cache = {}
# Store last 10 searches per user
search_history = {}
# Store pending deletions (key -> request)
pending_deletions = {}

# ---------------- Auto Index Refresh Cache ---------------- #
_INDEX_KEYS = ("Path", "Name", "Size", "ModTime", "IsDir")
_index = {"remote": "", "files": None, "loaded": 0, "attempt": -1, "failed": False}
_index_lock = asyncio.Lock()
_storage_cache = {"remote": "", "value": None, "time": 0}


# ---------------- Helper Functions ---------------- #
def _remote():
    remote = (Config.RCLONE_REMOTE or "").strip()
    # Without a colon rclone would list, and delete, local files.
    return remote if ":" in remote else ""


def remote_path(path, remote=None):
    """Full rclone path of an index entry; RCLONE_REMOTE may lack a final slash."""
    remote = remote or _remote()
    sep = "" if remote.endswith((":", "/")) else "/"
    return f"{remote}{sep}{path}"


def _base_path():
    return (Config.REMOTE_BASE_PATH or "").strip("/")


def serve_link(path, is_dir=False):
    """rclone serve URL of an index entry, or "" when serving is off."""
    if not Config.RCLONE_SERVE_URL:
        return ""
    name, _, root = _remote().partition(":")
    full = "/".join(p for p in (root.strip("/"), path) if p)
    base = _base_path()
    if base and full != base and not full.startswith(f"{base}/"):
        full = f"{base}/{full}"
    if Config.RCLONE_USE_REMOTE_PREFIX and name:
        full = f"{name}/{full}"
    return f"{Config.RCLONE_SERVE_URL.rstrip('/')}/{quote(full)}{'/' if is_dir else ''}"


def run_rclone_command(cmd, description="rclone command"):
    """Run rclone command with logging and error handling (blocking)."""
    LOGGER.info(f"Running: {' '.join(cmd)}")
    try:
        # stderr stays separate: rclone notices there would corrupt JSON output.
        result = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True)
    except Exception as e:
        LOGGER.error(f"{description} unexpected error: {e}")
        return None
    if result.returncode:
        LOGGER.error(
            f"{description} failed with code {result.returncode}: "
            f"{result.stderr.decode(errors='ignore')[-2000:]}"
        )
        return None
    LOGGER.info(f"{description} succeeded.")
    return result.stdout.decode(errors="replace")


def _load_index(remote):
    """List the whole remote (blocking). None on failure."""
    result = run_rclone_command(
        [
            BinConfig.RCLONE_NAME,
            "--config",
            "rclone.conf",
            "lsjson",
            remote,
            "--fast-list",
            "--recursive",
            "--no-mimetype",
        ],
        description="Refreshing global index",
    )
    if result is None:
        return None
    try:
        return json.loads(
            result, object_hook=lambda item: {k: item[k] for k in _INDEX_KEYS if k in item}
        )
    except ValueError as e:
        LOGGER.error(f"Failed to parse global index JSON: {e}")
        return None


async def search_files(force=False):
    """Return the index of RCLONE_REMOTE, refreshing it after INDEX_TTL or when forced.

    None means it is unavailable (or, when forced, that the refresh failed).
    Callers wait on the event loop, so a slow remote never fills the thread pool.
    """
    requested = monotonic()
    async with _index_lock:
        remote = _remote()
        if not remote:
            return None
        if _index["remote"] != remote:
            _index.update(remote=remote, files=None, loaded=0, attempt=-1)
            get_folder_size.cache_clear()
        now = monotonic()
        stale = _index["files"] is None or now - _index["loaded"] >= INDEX_TTL
        # Callers that queued before the last run started share its result.
        if (force or stale) and _index["attempt"] <= requested:
            _index["attempt"] = now
            files = await sync_to_async(_load_index, remote)
            _index["failed"] = files is None
            if files is not None:
                _index.update(files=files, loaded=now)
                get_folder_size.cache_clear()
                LOGGER.info(f"Global index refreshed with {len(files)} entries.")
        if force and _index["failed"]:
            return None
        return _index["files"]


def note_upload(destination, size, is_dir):
    """Add a finished upload to the index so it is found before the next refresh."""
    files = _index["files"]
    prefix = remote_path("")
    if files is None or _index["remote"] != _remote() or not destination.startswith(prefix):
        return
    path = destination[len(prefix) :].strip("/")
    if not path or any(f["Path"] == path for f in files):
        return
    files.append(
        {
            "Path": path,
            "Name": path.rsplit("/", 1)[-1],
            "Size": -1 if is_dir else size,
            "ModTime": datetime.now(UTC).isoformat(),
            "IsDir": is_dir,
        }
    )


def parse_size(size_str):
    """Convert size string like '1GB', '500MB' to bytes."""
    size_str = size_str.upper().strip()
    units = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4}
    match = re.match(r"^([\d.]+)\s*(B|KB|MB|GB|TB)$", size_str)
    if not match:
        return None
    try:
        return int(float(match.group(1)) * units[match.group(2)])
    except (ValueError, OverflowError):
        return None


def normalize(text):
    """Normalize filenames and queries."""
    return re.sub(r"[._-]", " ", text).lower()


def highlight_match(text, query):
    """HTML-escape text and bold the words that match the query."""
    words = [re.escape(w) for w in normalize(query).split() if len(w) >= 2]
    if not words:
        return escape(text)
    pattern = re.compile("|".join(words), re.IGNORECASE)
    out, last = [], 0
    for m in pattern.finditer(text):
        out.append(escape(text[last : m.start()]))
        out.append(f"<b>{escape(m.group(0))}</b>")
        last = m.end()
    out.append(escape(text[last:]))
    return "".join(out)


def match_file(query, filename, threshold=85):
    """
    Strict matching:
    1. Substring match (full query in filename)
    2. OR every query word is in the filename, or closely resembles one of its words
    Prevents partial word false matches (e.g., "forza" won't match "formant").
    """
    query_norm = normalize(query)
    filename_norm = normalize(filename)
    if query_norm in filename_norm:
        return True
    names = filename_norm.split()
    return all(
        word in filename_norm or any(fuzz.ratio(word, n) >= threshold for n in names)
        for word in query_norm.split()
    )


def parse_date_filter(date_str):
    """Parse date string like '7d', '2w', '3m', '1y' and return an aware datetime."""
    match = re.match(r"^(\d+)(d|w|m|y)$", date_str.lower().strip())
    if not match:
        return None
    value = int(match.group(1))
    days = {"d": 1, "w": 7, "m": 30, "y": 365}[match.group(2)]  # m/y approximate
    # Aware so it compares with rclone's UTC ModTime instead of raising.
    try:
        return datetime.now(UTC) - timedelta(days=value * days)
    except OverflowError:
        return None


def parse_search_args(args):
    """
    Parse search arguments and extract filters.
    Returns: (query, file_type, min_size, max_size, date_filter)
    Raises ValueError for a filter value that cannot be understood.

    Examples:
        movie --type mkv --min 1GB --max 10GB
        document --date 7d
    """


    def parsed(parser, flag, value):
        if (result := parser(value)) is None:
            raise ValueError(f"Invalid value for {flag}: {value}")
        return result

    # Telegram apps autocorrect "--" to a dash.
    args = [re.sub(r"^[—–](?=(type|min|max|date)$)", "--", arg) for arg in args]
    query_parts = []
    file_type = min_size = max_size = date_filter = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--type" and i + 1 < len(args):
            file_type = args[i + 1].lower().lstrip(".")
            i += 2
        elif arg == "--min" and i + 1 < len(args):
            min_size = parsed(parse_size, arg, args[i + 1])
            i += 2
        elif arg == "--max" and i + 1 < len(args):
            max_size = parsed(parse_size, arg, args[i + 1])
            i += 2
        elif arg == "--date" and i + 1 < len(args):
            date_filter = parsed(parse_date_filter, arg, args[i + 1])
            i += 2
        else:
            query_parts.append(arg)
            i += 1
    return " ".join(query_parts), file_type, min_size, max_size, date_filter


def _mod_time(f):
    try:
        mod_time = datetime.fromisoformat(f.get("ModTime", "").replace("Z", "+00:00"))
    except Exception:
        return None
    return mod_time if mod_time.tzinfo else mod_time.replace(tzinfo=UTC)


def apply_filters(
    files, query, file_type=None, min_size=None, max_size=None, date_filter=None
):
    """Apply all filters to file list."""
    matched_files = []
    for f in files:
        is_dir = f.get("IsDir", False)
        if query and not match_file(query, f["Name"]):
            continue
        # Folders have no size, so without a query they would drown the size matches.
        if is_dir and not query and (min_size is not None or max_size is not None):
            continue
        if file_type:
            # When a type filter is used, ignore directories
            if is_dir:
                continue
            if Path(f["Name"]).suffix.lower().lstrip(".") != file_type:
                continue
        if not is_dir:
            file_size = f.get("Size", 0)
            if min_size is not None and file_size < min_size:
                continue
            if max_size is not None and file_size > max_size:
                continue
        if date_filter:
            mod_time = _mod_time(f)
            if mod_time and mod_time < date_filter:
                continue
        matched_files.append(f)
    return matched_files


def is_valid_query(query):
    """Validate the search query."""
    query = query.strip()
    if not query or not any(c.isalnum() for c in query):
        return False
    return query not in ["*", "?", ".", ".."]


@lru_cache(maxsize=500)
def get_folder_size(path):
    """
    Returns (bytes, file_count) for a folder.
    Calculated from the cached index first, falls back to `rclone size` (blocking).
    """
    total_bytes = file_count = 0
    prefix = f"{path}/"
    for item in _index["files"] or ():
        if item["Path"].startswith(prefix) and not item.get("IsDir", False):
            total_bytes += max(item.get("Size", 0), 0)
            file_count += 1
    if file_count:
        return total_bytes, file_count

    try:
        result = run_rclone_command(
            [
                BinConfig.RCLONE_NAME,
                "--config",
                "rclone.conf",
                "size",
                remote_path(path),
                "--json",
            ],
            description=f"Getting folder size for {path}",
        )
        if result:
            data = json.loads(result)
            return data.get("bytes", 0), data.get("count", 0)
    except Exception as e:
        LOGGER.error(f"Error parsing folder size for {path}: {e}")
    return 0, 0


def page_bounds(total_results, page):
    """Return (start, end, total_pages) for a 0-based page."""
    total_pages = max(1, (total_results + RESULTS_PER_PAGE - 1) // RESULTS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start = page * RESULTS_PER_PAGE
    return start, min(start + RESULTS_PER_PAGE, total_results), total_pages


def create_result_text(matched_files, page, query, filters_applied, highlight=True):
    """Create text for a specific page of results (may call rclone, blocking)."""
    total_results = len(matched_files)
    start_idx, end_idx, total_pages = page_bounds(total_results, page)

    reply = (
        "<b>✦ RCLONE SEARCH</b>\n"
        f"<b>Query</b> : <code>{escape(query)}</code>\n"
    )
    if filters_applied:
        reply += f"<b>Filters</b> : {escape(', '.join(filters_applied))}\n"
    reply += (
        f"<b>Total</b> : {total_results} | "
        f"<b>Page</b> : {start_idx // RESULTS_PER_PAGE + 1}/{total_pages}\n\n"
    )

    for i in range(start_idx, end_idx):
        f = matched_files[i]
        name = highlight_match(f["Name"], query if highlight else "")
        if f.get("IsDir", False):
            bytes_size, file_count = get_folder_size(f["Path"])
            size = f"{file_count} files | {format_size(bytes_size)}"
        else:
            size = format_size(f.get("Size", -1))
        icon = "📁" if f.get("IsDir", False) else "📄"
        reply += f"<b>{i + 1}.</b> {icon} {name}\n<b>Size</b> : {size}\n"
        if public_link := serve_link(f["Path"], f.get("IsDir", False)):
            reply += f'<a href="{escape(public_link)}">🔗 Open Link</a>\n'
        reply += "\n"
    return reply, total_pages


def get_rclone_storage():
    """Returns (used, free, total) in bytes using `rclone about` (blocking, cached)."""
    remote = _remote()
    if (
        _storage_cache["value"]
        and _storage_cache["remote"] == remote
        and monotonic() - _storage_cache["time"] < INDEX_TTL
    ):
        return _storage_cache["value"]
    try:
        result = run_rclone_command(
            [
                BinConfig.RCLONE_NAME,
                "--config",
                "rclone.conf",
                "about",
                remote,
                "--json",
            ],
            description="Getting rclone storage",
        )
        if not result:
            return None
        data = json.loads(result)
        # Some backends leave fields out; -1 is shown as "Unknown".
        value = tuple(data.get(key, -1) for key in ("used", "free", "total"))
        _storage_cache.update(remote=remote, value=value, time=monotonic())
        return value
    except Exception as e:
        LOGGER.error(f"rclone storage error: {e}")
        return None


def create_pagination_buttons(page, total_pages, user_id, cache_key):
    buttons = ButtonMaker()
    if page > 0:
        buttons.data_button("Previous", f"rcpage {user_id} {page - 1} {cache_key}")
    if page < total_pages - 1:
        buttons.data_button("Next", f"rcpage {user_id} {page + 1} {cache_key}")
    buttons.data_button("Close", f"rcpage {user_id} close {cache_key}", "footer")
    return buttons.build_menu(2)


def _cache_results(key, entry):
    search_cache.pop(key, None)
    search_cache[key] = entry
    while len(search_cache) > SEARCH_CACHE_LIMIT:
        search_cache.pop(next(iter(search_cache)))


async def _remote_missing(message, status_msg=None):
    if _remote():
        return False
    text = (
        "<b>✦ RCLONE LIBRARY</b>\n"
        "<i>RCLONE_REMOTE is not configured. Set it in bot settings first "
        "(remote: or remote:path/).</i>"
    )
    if status_msg:
        await edit_message(status_msg, text)
    else:
        await send_message(message, text)
    return True


async def run_rclone_search(status_msg, args, user_id, cmd_message=None):
    """Search the cached index and render the first page into ``status_msg``."""
    if await _remote_missing(None, status_msg):
        return
    usage = "Usage: <code>/list &lt;query&gt; [--type mkv] [--min 1GB] [--max 10GB] [--date 7d]</code>"

    try:
        query, file_type, min_size, max_size, date_filter = parse_search_args(args)
    except ValueError as e:
        await edit_message(
            status_msg, f"<b>✦ INVALID COMMAND</b>\n{usage}\n\n<i>{escape(str(e))}</i>"
        )
        return

    if query and not is_valid_query(query):
        await edit_message(
            status_msg,
            "<b>✦ INVALID COMMAND</b>\n"
            f"{usage}\n\n"
            "<i>Please provide a valid search query with alphanumeric characters.</i>",
        )
        return
    if not any((query, file_type, min_size, max_size, date_filter)):
        await edit_message(
            status_msg,
            "<b>✦ INVALID COMMAND</b>\n"
            f"{usage}\n\n"
            "<i>Please provide at least a search query or filter.</i>",
        )
        return

    filters_applied = []
    if file_type:
        filters_applied.append(f"Type: {file_type}")
    if min_size:
        filters_applied.append(f"Min: {format_size(min_size)}")
    if max_size:
        filters_applied.append(f"Max: {format_size(max_size)}")
    if date_filter:
        filters_applied.append(f"Modified after: {date_filter.strftime('%Y-%m-%d')}")

    search_text = f"<b>Searching for</b> : <code>{escape(query or 'all files')}</code>"
    if filters_applied:
        search_text += f"\n<b>Filters</b> : {escape(', '.join(filters_applied))}"
    await edit_message(status_msg, search_text + " ...")

    files = await search_files()
    if files is None:
        await edit_message(status_msg, "<b>✦ CANNOT FETCH REMOTE INDEX</b>")
        return
    matched_files = await sync_to_async(
        apply_filters, files, query, file_type, min_size, max_size, date_filter
    )
    if not matched_files:
        await edit_message(
            status_msg,
            "<b>✦ NO RESULTS FOUND</b>\n"
            f"<i>Query</i> : <code>{escape(query or 'your search')}</code>\n\n"
            "<i>Try adjusting your filters or search query.</i>",
        )
        return

    if query:
        old = search_history.get(user_id, [])
        search_history[user_id] = ([query] + [q for q in old if q != query])[:10]

    cache_key = uuid4().hex[:8]
    _cache_results(
        cache_key,
        {
            "files": matched_files,
            "query": query or "all files",
            "filters": filters_applied,
            "cmd": cmd_message,
            "highlight": True,
        },
    )
    reply, total_pages = await sync_to_async(
        create_result_text, matched_files, 0, query or "all files", filters_applied
    )
    await edit_message(
        status_msg,
        reply,
        create_pagination_buttons(0, total_pages, user_id, cache_key),
    )


@new_task
async def rcrefreshindex_command(_, message):
    if await _remote_missing(message):
        return
    status = await send_message(message, "<i>Forcing global index refresh...</i>")
    files = await search_files(force=True)
    if files is None:
        await edit_message(status, "<b>✦ INDEX REFRESH FAILED</b>")
        return
    await edit_message(
        status,
        "<b>✦ INDEX REFRESHED</b>\n"
        f"<b>Total files indexed</b> : <code>{len(files)}</code>",
    )


@new_task
async def recent_searches(_, message):
    history = search_history.get(message.from_user.id, [])
    if not history:
        await send_message(
            message,
            "<b>✦ NO RECENT SEARCHES</b>\n"
            "<i>Start searching using</i> <code>/list &lt;keyword&gt;</code>.",
        )
        return
    formatted = "\n".join(
        f"<b>{i + 1}.</b> <code>{escape(q)}</code>" for i, q in enumerate(history)
    )
    await send_message(
        message,
        f"<b>✦ RECENT SEARCHES</b>\n<i>Last {len(history)}</i>\n\n{formatted}",
    )


@new_task
async def latest_uploads(_, message):
    """Show latest uploaded/modified files with pagination."""
    if await _remote_missing(message):
        return
    user_id = message.from_user.id
    fetching_msg = await send_message(message, "<i>Fetching latest uploads...</i>")

    files = await search_files()
    if files is None:
        await edit_message(fetching_msg, "<b>✦ UNABLE TO FETCH FILES FROM REMOTE</b>")
        return

    oldest = datetime.min.replace(tzinfo=UTC)
    file_list = await sync_to_async(
        lambda: nlargest(
            LATEST_LIMIT,
            (f for f in files if not f.get("IsDir", False)),
            key=lambda f: _mod_time(f) or oldest,
        )
    )
    if not file_list:
        await edit_message(fetching_msg, "<b>✦ NO FILES FOUND IN REMOTE</b>")
        return

    cache_key = uuid4().hex[:8]
    _cache_results(
        cache_key,
        {
            "files": file_list,
            "query": "Latest Uploads",
            "filters": [],
            "cmd": message,
            "highlight": False,
        },
    )
    reply, total_pages = await sync_to_async(
        create_result_text, file_list, 0, "Latest Uploads", [], False
    )
    await edit_message(
        fetching_msg,
        reply,
        create_pagination_buttons(0, total_pages, user_id, cache_key),
    )


@new_task
async def rclstorage_command(_, message):
    if await _remote_missing(message):
        return
    status_msg = await send_message(message, "<i>Fetching rclone storage info...</i>")
    storage = await sync_to_async(get_rclone_storage)
    if not storage:
        await edit_message(
            status_msg,
            "<b>✦ UNABLE TO FETCH STORAGE INFORMATION</b>\n"
            "<i>This remote may not support</i> <code>rclone about</code>.",
        )
        return

    used, free, total = storage
    usage = ""
    if total > 0 and used >= 0:
        percent = used / total * 100
        bar_len = 12
        filled = min(bar_len, int(bar_len * percent / 100))
        bar = "█" * filled + "░" * (bar_len - filled)
        usage = f"\n\n<b>Usage</b> : <code>{bar}</code> <b>{percent:.2f}%</b>"
    await edit_message(
        status_msg,
        "<b>✦ RCLONE STORAGE</b>\n"
        f"<b>Used</b> : {format_size(used)}\n"
        f"<b>Free</b> : {format_size(free)}\n"
        f"<b>Total</b> : {format_size(total)}{usage}",
    )


def find_delete_targets(files, target):
    """Entries whose name or path is ``target``, else those whose name contains it.

    Entries inside a matched folder are left out: purging the folder removes them.
    """
    wanted, partial = target.strip("/").lower(), normalize(target.strip("/"))
    found = [f for f in files if wanted in (f["Path"].lower(), f["Name"].lower())] or [
        f for f in files if partial in normalize(f["Name"])
    ]
    folders = {f["Path"] for f in found if f.get("IsDir")}
    targets = {
        f["Path"]: f
        for f in found
        if not any(str(p) in folders for p in PurePosixPath(f["Path"]).parents)
    }
    return list(targets.values())


@new_task
async def rcldelete_command(_, message):
    if await _remote_missing(message):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await send_message(
            message,
            "<b>✦ RCLONE DELETE</b>\n"
            "Usage: <code>/rcldelete &lt;name&gt;</code>\n"
            "Example: <code>/rcldelete foldername</code>",
        )
        return
    target_query = parts[1].strip()
    if not is_valid_query(target_query):
        await send_message(message, "<b>✦ INVALID NAME</b>")
        return
    remote = _remote()
    searching_msg = await send_message(
        message, f"<i>Searching for</i> <code>{escape(target_query)}</code> ..."
    )

    files = await search_files()
    if files is None or remote != _remote():
        await edit_message(searching_msg, "<b>✦ CANNOT FETCH REMOTE INDEX</b>")
        return

    matched = await sync_to_async(find_delete_targets, files, target_query)
    if not matched:
        await edit_message(
            searching_msg,
            "<b>✦ NO RESULTS FOUND</b>\n"
            f"<i>No files/folders match</i> <code>{escape(target_query)}</code>.",
        )
        return

    listing = "\n".join(
        f"{'📁' if f.get('IsDir') else '📄'} <code>{escape(f['Path'])}</code>"
        for f in matched[: DELETE_TARGET_LIMIT + 1]
    )
    # The approver must see everything that would be deleted.
    if len(matched) > DELETE_TARGET_LIMIT or len(listing) > 3000:
        await edit_message(
            searching_msg,
            "<b>✦ TOO MANY MATCHES</b>\n"
            f"<i>{len(matched)} files/folders match</i> <code>{escape(target_query)}</code>. "
            "<i>Send the full name or path instead.</i>",
        )
        return

    folders = sum(1 for f in matched if f.get("IsDir", False))
    user = message.from_user
    requester = f"@{user.username}" if user.username else str(user.id)
    approvers = {Config.OWNER_ID, *sudo_users} - {0}
    mentions = " ".join(f'<a href="tg://user?id={uid}">{uid}</a>' for uid in approvers)

    now = monotonic()
    for old in [k for k, r in pending_deletions.items() if r["expires"] < now]:
        del pending_deletions[old]
    key = uuid4().hex[:16]
    pending_deletions[key] = {
        "expires": now + DELETE_REQUEST_TTL,
        "remote": remote,
        "requester_id": user.id,
        "requester": requester,
        "matches": matched,
        "cmd": message,
    }
    buttons = ButtonMaker()
    buttons.data_button("✓ CONFIRM", f"rcdel confirm {key}")
    buttons.data_button("Cancel", f"rcdel cancel {key}")
    await edit_message(
        searching_msg,
        "<b>✦ RCLONE DELETE REQUEST</b>\n"
        f"<b>Requested by</b> : {escape(requester)}\n"
        f"<b>Target</b> : <code>{escape(target_query)}</code>\n"
        f"<b>Folders</b> : {folders} | <b>Files</b> : {len(matched) - folders} | "
        f"<b>Total</b> : {len(matched)}\n\n"
        f"{listing}\n\n"
        "<i>Owner or sudo users, please confirm deletion below.</i>\n"
        f"{mentions}",
        buttons.build_menu(2),
    )


def _delete_matches(remote, matches):
    """Purge folders and delete single files (blocking). Return (deleted, failed)."""
    deleted = []
    for f in matches:
        path = f["Path"].strip("/")
        if not path:
            continue
        # deletefile, unlike delete, can never empty a folder of the same name.
        action = "purge" if f.get("IsDir") else "deletefile"
        if (
            run_rclone_command(
                [
                    BinConfig.RCLONE_NAME,
                    "--config",
                    "rclone.conf",
                    action,
                    remote_path(path, remote),
                ],
                description=f"Rclone {action}",
            )
            is not None
        ):
            deleted.append(f)
    return deleted, len(matches) - len(deleted)


def _forget_deleted(paths):
    """Drop deleted entries, and everything below them, from the index."""
    if _index["files"] is not None:
        below = tuple(f"{path}/" for path in paths)
        _index["files"] = [
            f
            for f in _index["files"]
            if f["Path"] not in paths and not f["Path"].startswith(below)
        ]
    get_folder_size.cache_clear()
    _storage_cache["value"] = None


@new_task
async def rcl_delete_callback(_, query):
    _, action, key = query.data.split(maxsplit=2)
    request = pending_deletions.get(key)
    if request is None or request["expires"] < monotonic():
        pending_deletions.pop(key, None)
        await query.answer("This delete request has expired.", show_alert=True)
        return
    is_sudo = await CustomFilters.sudo("", query)

    if action == "cancel":
        if not is_sudo and query.from_user.id != request["requester_id"]:
            await query.answer("Not Yours!", show_alert=True)
            return
        pending_deletions.pop(key, None)
        await query.answer("Canceled")
        await edit_message(query.message, "<b>✦ DELETION CANCELED</b>")
        return

    # Only owner/sudo users can confirm deletion
    if not is_sudo:
        await query.answer("Only owner or sudo users can confirm deletion.", show_alert=True)
        return
    pending_deletions.pop(key, None)
    await query.answer()
    await edit_message(query.message, "<i>Deleting... Please wait...</i>")
    await delete_message(request["cmd"])
    deleted, failed = await sync_to_async(
        _delete_matches, request["remote"], request["matches"]
    )
    # Under the lock, so a refresh that listed them before the delete is corrected.
    async with _index_lock:
        if _index["remote"] == request["remote"]:
            _forget_deleted({f["Path"] for f in deleted})
        if failed:
            _index["loaded"] = -INDEX_TTL
    folders = sum(1 for f in deleted if f.get("IsDir"))
    await edit_message(
        query.message,
        f"<b>✦ DELETION {'COMPLETED' if deleted else 'FAILED'}</b>\n"
        f"<b>Deleted folders</b> : {folders}\n"
        f"<b>Deleted files</b> : {len(deleted) - folders}\n"
        f"<b>Failed</b> : {failed}\n\n"
        f"<i>Requested by {escape(request['requester'])}</i>",
    )


@new_task
async def rcl_pagination_callback(_, query):
    data = query.data.split()
    if len(data) < 4:
        await query.answer("Invalid pagination request", show_alert=True)
        return
    user_id, action, cache_key = int(data[1]), data[2], data[3]
    if query.from_user.id != user_id:
        await query.answer("This is not your search!", show_alert=True)
        return

    if action == "close":
        await query.answer("Closed")
        entry = search_cache.pop(cache_key, None)
        await delete_message(query.message, entry and entry.get("cmd"))
        return

    entry = search_cache.get(cache_key)
    if entry is None:
        await query.answer("Search expired. Please search again.", show_alert=True)
        return
    page = int(action)
    # Answer first: sizing a folder can outlive the callback.
    await query.answer(f"Page {page + 1}/{page_bounds(len(entry['files']), page)[2]}")
    reply, total_pages = await sync_to_async(
        create_result_text,
        entry["files"],
        page,
        entry["query"],
        entry["filters"],
        entry["highlight"],
    )
    await edit_message(
        query.message,
        reply,
        create_pagination_buttons(page, total_pages, user_id, cache_key),
    )
