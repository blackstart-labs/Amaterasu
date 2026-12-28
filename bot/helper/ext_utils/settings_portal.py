from json import dumps, loads

from ... import user_data
from .db_handler import database
from .session_crypt import SessionCrypt


class PortalError(Exception):
    pass


# Every setting a file may carry, by stored type. An import is user input: a
# name outside this table (maxtask, SUDO, ...) or a wrong type is refused.
PORTABLE = {
    bool: (
        "AS_DOCUMENT AUTORENAME_ENABLED AUTO_FILETOLINK AUTO_THUMBNAIL BOT_PM "
        "DUMP_MODE EQUAL_SPLITS GOFILE_AUTO_CREATE_FOLDER MEDIA_GROUP MEDIA_SPLIT "
        "ONLY_LEECH_DUMP PRIVATE_OUTPUT SEEDR_DELETE_FOLDER SMART_AUTORENAME "
        "STOP_DUPLICATE USER_AUTO_LEECH USER_TOKENS USE_DEFAULT_COOKIE drive_cat_mode"
    ),
    int: "AUTO_LEECH_MAX_LINKS STOP_DUPLICATE_MIN_SIZE YT_CATEGORY_ID",
    list: (
        "AUTO_LEECH_EXT BLACKLISTED_KEYWORDS CLONE_EXCLUDED_EXTENSIONS "
        "EXCLUDED_EXTENSIONS YT_TAGS"
    ),
    dict: (
        "AUDIO_METADATA CLONE_DUMP_CHATS CLONE_FILTERS DRIVE_CAT FFMPEG_CMDS "
        "LEECH_DUMP METADATA SUBTITLE_METADATA UPLOAD_PATHS VIDEO_METADATA "
        "YT_DLP_OPTIONS"
    ),
    str: (
        "AUTORENAME_TEMPLATE BUZZHEAVIER_FOLDER_ID BUZZHEAVIER_TOKEN "
        "CLONE_CONTENT_TYPE DEFAULT_UPLOAD DEVUPLOADS_FOLDER DEVUPLOADS_KEY "
        "GDRIVE_ID GOFILE_FOLDER_ID GOFILE_TOKEN INDEX_URL LDUMP LEECH_CAPTION "
        "LEECH_DUMP_CHAT LEECH_FONT LEECH_PREFIX LEECH_SUFFIX MEGA_EMAIL "
        "MEGA_PASSWORD METADATA_CMDS NAME_SWAP NOTIFICATIONS PIXELDRAIN_KEY "
        "RCLONE_FLAGS RCLONE_PATH SEEDR_EMAIL SEEDR_PASSWORD THUMBNAIL_LAYOUT "
        "UPHOSTER_SERVICE VIKINGFILE_FOLDER VIKINGFILE_HASH YT_DESP "
        "YT_PRIVACY_STATUS"
    ),
}
KINDS = {name: kind for kind, names in PORTABLE.items() for name in names.split()}


def _portable(name, value):
    kind = KINDS.get(name)
    if kind is None or type(value) is not kind:
        return False
    return kind is not list or all(isinstance(item, str) for item in value)


class SettingsPortal:
    VERSION = 1
    KIND = "amaterasu-user-settings"
    # Exports made before the rename must still import.
    KINDS_READ = (KIND, "wzmlx-user-settings")
    MAX_BYTES = 512 * 1024
    FILE_BACKED = frozenset(
        (
            "THUMBNAIL",
            "RCLONE_CONFIG",
            "TOKEN_PICKLE",
            "USER_COOKIE_FILE",
            "TERABOX_COOKIE",
        )
    )
    PRIVILEGED = frozenset(
        ("AUTH", "SUDO", "BLACKLIST", "is_auth", "is_sudo", "maxtask", "bmax_tasks")
    )
    TRANSIENT = frozenset(
        ("VERIFY_TOKEN", "VERIFY_TIME", "token", "time", "thread_ids", "_id")
    )
    # A sealed session is login state; every bot asks for it once.
    LOGIN = frozenset(("USER_SESSION",))
    BLOCKED = FILE_BACKED | PRIVILEGED | TRANSIENT | LOGIN

    @staticmethod
    def _wipe(key):
        if key:
            key[:] = bytes(len(key))

    @classmethod
    def snapshot(cls, user_id):
        mine = user_data.get(user_id) or {}
        return {
            name: value
            for name, value in mine.items()
            if value != "" and _portable(name, value)
        }

    @classmethod
    async def export(cls, user_id, passphrase):
        body = cls.snapshot(user_id)
        if not body:
            raise PortalError("Nothing is set yet, so there is nothing to export")
        record, key = await SessionCrypt.seal(
            passphrase,
            SessionCrypt.AAD_EXPORT,
            dumps(body, separators=(",", ":"), default=str),
        )
        cls._wipe(key)
        record["kind"] = cls.KIND
        record["count"] = len(body)
        return dumps(record, indent=1).encode(), len(body)

    @classmethod
    def _envelope(cls, raw):
        if len(raw) > cls.MAX_BYTES:
            raise PortalError("That file is too big to be a settings export")
        try:
            record = loads(raw)
        except Exception:
            raise PortalError("That file is not a settings export") from None
        if not isinstance(record, dict) or record.get("kind") not in cls.KINDS_READ:
            raise PortalError("That file is not a settings export")
        version = record.get("v")
        if not isinstance(version, int):
            raise PortalError("That file is not a settings export")
        if version > cls.VERSION:
            raise PortalError("That export was made by a newer bot, update first")
        return record

    @classmethod
    async def restore(cls, user_id, raw, passphrase):
        record = cls._envelope(raw)
        plain, key = await SessionCrypt.unseal(
            passphrase, SessionCrypt.AAD_EXPORT, record
        )
        cls._wipe(key)
        try:
            body = loads(plain)
        except Exception:
            raise PortalError("The export is unreadable") from None
        if not isinstance(body, dict):
            raise PortalError("The export is unreadable")
        taken = {name: value for name, value in body.items() if _portable(name, value)}
        refused = sorted(set(body) - set(taken))
        if not taken:
            raise PortalError("The export holds nothing that can be restored")
        user_data.setdefault(user_id, {}).update(taken)
        await database.update_user_data(user_id)
        return len(taken), refused
