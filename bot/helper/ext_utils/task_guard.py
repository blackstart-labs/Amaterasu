"""Limits on what users without sudo can pass to yt-dlp, rclone, FFmpeg and the network.

These tools can run programs and read local files through their options, so a
member of an authorised group gets an allow-list; sudo users are not limited.
"""

from asyncio import get_running_loop
from configparser import Error as ConfigParserError, RawConfigParser
from ipaddress import ip_address
from html import escape
from re import DOTALL, compile as re_compile, fullmatch
from shlex import join, split
from urllib.parse import urlparse

from ... import sudo_users, user_data
from ...core.config_manager import Config
from .links_utils import is_url

_YTDLP_KEYS = frozenset(
    """
    age_limit allow_multiple_audio_streams allow_multiple_video_streams ap_mso
    ap_password ap_username concurrent_fragment_downloads continuedl
    download_ranges embedsubtitles format format_sort format_sort_force
    fragment_retries geo_bypass geo_bypass_country http_headers ignoreerrors
    keepvideo live_from_start match_filter matchtitle max_downloads max_filesize
    merge_output_format min_filesize nocheckcertificate noplaylist password
    playlist_items playlistend playlistreverse playliststart
    postprocessor_args postprocessors
    ratelimit rejecttitle retries skip_unavailable_fragments sleep_interval
    sleep_interval_requests socket_timeout subtitlesformat subtitleslangs
    throttledratelimit username videopassword wait_for_video writeautomaticsub
    writesubtitles writethumbnail
    """.split()
)
_YTDLP_POSTPROCESSORS = frozenset(
    """
    EmbedThumbnail FFmpegEmbedSubtitle FFmpegExtractAudio FFmpegMetadata
    FFmpegSplitChapters FFmpegSubtitlesConvertor FFmpegThumbnailsConvertor
    FFmpegVideoConvertor FFmpegVideoRemuxer ModifyChapters SponsorBlock
    """.split()
)
_RCLONE_FLAGS = frozenset(
    """
    --buffer-size --bwlimit --checkers --checksum --contimeout
    --drive-acknowledge-abuse --drive-chunk-size --drive-pacer-burst
    --drive-pacer-min-sleep --drive-server-side-across-configs
    --drive-shared-with-me --drive-starred-only --drive-stop-on-download-limit
    --drive-stop-on-upload-limit --drive-trashed-only --drive-upload-cutoff
    --dropbox-batch-mode --dropbox-chunk-size --exclude --fast-list
    --ignore-checksum --ignore-existing --ignore-size --include
    --low-level-retries --max-age --max-size --max-transfer --min-age
    --min-size --multi-thread-chunk-size --multi-thread-cutoff
    --multi-thread-streams --no-check-certificate --no-traverse
    --onedrive-chunk-size --order-by --retries --retries-sleep --s3-acl
    --s3-chunk-size --s3-upload-concurrency --s3-upload-cutoff --size-only
    --timeout --tpslimit --tpslimit-burst --transfers --update --user-agent
    """.split()
)
_RCLONE_TYPES = frozenset(
    """
    alias azureblob azurefiles b2 box chunker cloudinary combine compress crypt
    drive dropbox fichier filefabric filescom ftp gofile hasher hidrive http
    iclouddrive imagekit internetarchive jottacloud koofr linkbox mailru mega
    onedrive opendrive oracleobjectstorage pcloud pikpak pixeldrain premiumizeme
    protondrive putio qingstor quatrix s3 seafile sftp sharefile storj sugarsync
    swift teldrive terabox ulozto union uptobox webdav yandex zoho
    """.split()
) | {"google cloud storage", "google photos"}

_FFMPEG_FLAGS = frozenset(
    """
    -accurate_seek -an -autorotate -autoscale -bitexact -copy_unknown -copyinkf
    -copyts -dn -fix_sub_duration -hide_banner -ignore_unknown -n
    -noaccurate_seek -noautorotate -noautoscale -nostats -nostdin -re -shortest
    -sn -start_at_zero -stats -vn -y
    """.split()
)
_FFMPEG_FILTER_OPTIONS = frozenset("-af -filter -filter_complex -lavfi -vf".split())
_FFMPEG_CODEC_PARAMS = frozenset(
    "-aom-params -svtav1-params -x264-params -x264opts -x265-params".split()
)
_FFMPEG_VALUE_OPTIONS = frozenset(
    """
    -ab -ac -acodec -aframes -analyzeduration -application -aq-mode
    -aq-strength -ar -aspect -async -atag -auto-alt-ref -avoid_negative_ts -b
    -b_ref_mode -bf -brand -bsf -bufsize -c -ch_layout -channel_layout -codec
    -color_primaries -color_range -color_trc -colorspace -compression_level
    -cpu-used -cq -crf -cues_to_front -cutoff -deadline -default_mode
    -disposition -err_detect -f -fflags -field_order -filter_threads -flags
    -fps_mode -frame_duration -frames -g -global_quality -hwaccel
    -hwaccel_output_format -id3v2_version -itsoffset -keyint_min
    -lag-in-frames -level -look_ahead -loop -map -map_chapters -map_metadata
    -max_interleave_delta -max_muxing_queue_size -maxrate -metadata -minrate
    -movflags -multipass -pix_fmt -preset -probesize -profile -q -qdiff -qmax
    -qmin -qp -qscale -quality -r -rc -rc-lookahead -refs -row-mt -s
    -sample_fmt -sc_threshold -scodec -spatial-aq -spatial_aq -speed -ss -sseof
    -start_number -stream_loop -strict -sws_flags -t -tag -temporal-aq
    -temporal_aq -threads -tier -tile-columns -tile-rows -timecode -to -top
    -tune -vb -vbr -vcodec -vframes -video_track_timescale -vsync -vtag
    -write_id3v1
    """.split()
)
_FFMPEG_FORMATS = frozenset(
    """
    aac ac3 adts aiff ass avi eac3 flac flv gif ipod matroska mka mkv mov mp3
    mp4 mpegts ogg opus srt vob wav webm webp webvtt
    """.split()
)
_FFMPEG_FILTERS = frozenset(
    """
    acompressor acrossfade acrusher adeclick adeclip adelay aecho aeval afade
    afftdn aformat agate alimiter allpass amerge amix anequalizer anlmdn anull
    apad aphaser apulsator aresample areverse aselect asetnsamples asetpts
    asetrate asettb asplit atadenoise atempo atrim bandpass bandreject bass
    bilateral bm3d boxblur bwdif cas channelmap channelsplit chorus chromahold
    chromakey chromanr chromashift colorbalance colorchannelmixer colorcontrast
    colorcorrect colorize colorkey colorlevels colorspace colortemperature
    compand compensationdelay concat crop cropdetect crossfeed crystalizer
    curves dctdnoiz deband deblock decimate deesser deflicker dejudder delogo
    dialoguenhance drawbox drawgrid drawtext dynaudnorm earwax edgedetect
    elbg eq equalizer exposure extrastereo fade fftdnoiz fieldorder fillborders
    firequalizer flanger format fps framerate gblur grayworld haas hflip
    highpass highshelf histeq hqdn3d hue hwdownload hwupload idet il kerndeint
    lagfun limiter loop loudnorm lowpass lowshelf lut lutrgb lutyuv mcompand
    minterpolate monochrome mpdecimate negate nlmeans noformat noise normalize
    null overlay owdenoise pad palettegen paletteuse pan perspective pixelize
    pp7 pseudocolor pullup removegrain reverse rgbashift rotate rubberband
    scale scale_cuda scale_vaapi select selectivecolor separatefields setdar
    setfield setparams setpts setrange setsar settb sharpen_npp shear
    sidechaincompress silencedetect silenceremove smartblur speechnorm split
    spp stereotools stereowiden superequalizer surround swapuv tblend telecine
    thumbnail tile tiltshelf tinterlace tmedian tmix tonemap transpose treble
    tremolo trim unsharp uspp v360 vaguedenoiser vflip vibrance vibrato
    vignette virtualbass volume volumedetect weave xfade yadif zoompan zscale
    """.split()
)
_FILTER_STEP = re_compile(r"(?:\\.|'[^']*'|[^\\',;])*")
_FILTER_LABELS = re_compile(r"(?:\s*\[[\w:. -]+\])*\s*")
# Options inside a filter or codec string that open a file; "/key=" loads one too.
_FFMPEG_FILE_KEYS = re_compile(
    r"file\w*\s*=|\b(?:plot|stats|csv|recon|clbin|analysis[\w-]*)\s*="
    r"|(?:^|[=:,;\]])\s*/"
)


def is_sudo_user(user_id):
    return bool(
        user_id == Config.OWNER_ID
        or user_id in sudo_users
        or user_data.get(user_id, {}).get("SUDO")
    )


def safe_ytdlp_options(options):
    """Return the allowed options and the sorted names of the refused ones."""
    safe = {key: value for key, value in options.items() if key in _YTDLP_KEYS}
    if "postprocessors" in safe:
        steps = safe["postprocessors"]
        steps = steps if isinstance(steps, (list, tuple)) else [steps]
        if not all(
            isinstance(step, dict) and step.get("key") in _YTDLP_POSTPROCESSORS
            for step in steps
        ):
            del safe["postprocessors"]
    if "postprocessor_args" in safe:
        try:
            check_ffmpeg_commands([join(args) for args in safe["postprocessor_args"].values()])
        except (AttributeError, TypeError, ValueError):
            del safe["postprocessor_args"]
    return safe, sorted(str(key) for key in options if key not in safe)


def refused_rclone_flags(flags):
    """Names of the flags in a ``key:value|key`` string that need sudo."""
    refused = []
    for flag in filter(None, map(str.strip, flags.split("|"))):
        key, _, value = flag.partition(":")
        # The value is a separate argument, so "-" would start another flag.
        if key.split("=", 1)[0].strip() not in _RCLONE_FLAGS or value.strip().startswith("-"):
            refused.append(key.strip())
    return refused


def check_rclone_flags(flags):
    if refused := refused_rclone_flags(flags):
        raise ValueError(
            f"These rclone flags can't be used: <code>{escape(', '.join(refused))}</code>\n"
            "Remove them, or ask the bot owner to set them for everyone."
        )


def check_user_setting(option, value):
    """Report a refused option when it is saved, not when a task starts."""
    if option == "RCLONE_FLAGS":
        check_rclone_flags(value)
    elif option == "FFMPEG_CMDS":
        for commands in value.values():
            check_ffmpeg_commands(commands)
    elif option == "YT_DLP_OPTIONS":
        _, refused = safe_ytdlp_options(value)
        if refused:
            raise ValueError(
                f"These yt-dlp options can't be used: <code>{escape(', '.join(refused))}</code>\n"
                "Remove them and send the rest again."
            )


def _ffmpeg_value_allowed(option, value):
    if option == "-f":
        return value in _FFMPEG_FORMATS
    if option not in _FFMPEG_FILTER_OPTIONS | _FFMPEG_CODEC_PARAMS:
        return True
    # FFmpeg drops quotes and backslashes, so they must not hide a key.
    if _FFMPEG_FILE_KEYS.search(value.replace("\\", "").replace("'", "")):
        return False
    if option in _FFMPEG_CODEC_PARAMS:
        return True
    start = 0
    while True:
        step = _FILTER_STEP.match(value, start)
        text = step[0][_FILTER_LABELS.match(step[0]).end():]
        name = fullmatch(r"(\w+)(?:@\w+)?\s*(?:[=\[].*)?", text, flags=DOTALL)
        if not name or name[1] not in _FFMPEG_FILTERS:
            return False
        if step.end() == len(value):
            return True
        if value[step.end()] not in ",;":
            return False
        start = step.end() + 1


def check_ffmpeg_commands(commands):
    """Raise ValueError if a command can touch anything but the task's files.

    It reads arguments in the same order as FFmpeg: every input and output must
    be an ``mltb`` name, which the bot replaces with a path in the task folder.
    """
    if isinstance(commands, str) or not all(isinstance(c, str) for c in commands):
        raise ValueError(
            "FFmpeg commands must be a list, for example: "
            '["-i mltb.mkv -c copy mltb.mp4"]'
        )
    for command in commands:
        try:
            parts = [part.strip() for part in split(command) if part.strip()]
        except ValueError as error:
            raise ValueError(
                f"This FFmpeg command has a missing quote: {escape(command)}"
            ) from error
        if "-del" in parts:
            parts.remove("-del")
        refused = None
        tokens = iter(parts)
        for token in tokens:
            option = token.split(":", 1)[0]
            if token in _FFMPEG_FLAGS or fullmatch(r"mltb[^/\\]*", token):
                continue
            value = next(tokens, "")
            if token == "-i":
                allowed = fullmatch(r"mltb[^/\\]*", value)
            elif option in _FFMPEG_VALUE_OPTIONS | _FFMPEG_FILTER_OPTIONS | _FFMPEG_CODEC_PARAMS:
                # The bot rewrites the word after the first "-i" and every "mltb" word.
                allowed = (
                    value != "-i"
                    and not value.startswith("mltb")
                    and _ffmpeg_value_allowed(option, value)
                )
            else:
                refused = token
                break
            if not allowed:
                refused = f"{token} {value}"
                break
        if refused:
            raise ValueError(
                f"This part of your FFmpeg command can't be used: <code>{escape(refused)}</code>\n\n"
                "Write mltb for your file, for example: "
                "<code>-i mltb.mkv -c copy mltb.mp4</code>\n"
                "If you need this option, ask the bot owner to add it as a preset."
            )


def check_rclone_config(text):
    """Raise ValueError if a user's rclone.conf can reach the server itself."""
    config = RawConfigParser(default_section="\0")
    try:
        config.read_string(text)
    except ConfigParserError as error:
        raise ValueError(
            "This is not a valid rclone.conf. Make one with <code>rclone config</code> "
            "and upload it again."
        ) from error
    for name in config.sections():
        options = config[name]
        if options.get("type") not in _RCLONE_TYPES:
            raise ValueError(
                f"The remote <b>{escape(name)}</b> in your rclone.conf can't be used here. "
                "Only cloud storage remotes work. Remove it and upload the file again."
            )
        for key, value in options.items():
            if (
                not fullmatch(r"\w+", key)
                or "\n" in value
                or key == "ssh"
                or key.endswith(("command", "_file", "_path"))
                and value
            ):
                raise ValueError(
                    f"The remote <b>{escape(name)}</b> in your rclone.conf uses "
                    f"<code>{escape(key)}</code>, which doesn't work here. "
                    "Remove that line and upload the file again."
                )
        # Wrapper remotes (crypt, union...) may only point at remotes in this file.
        targets = [options.get("remote", "")] if options.get("remote") else []
        targets += options.get("upstreams", "").split()
        for target in targets:
            if target.split("=", 1)[-1].partition(":")[0] not in config.sections() or ":" not in target:
                raise ValueError(
                    f"The remote <b>{escape(name)}</b> in your rclone.conf points to "
                    f"<code>{escape(target)}</code>, which is not a remote in the same file. "
                    "Add that remote and upload the file again."
                )


async def check_rclone_config_file(path):
    from aiofiles import open as aiopen

    try:
        async with aiopen(path, encoding="utf-8") as file:
            text = await file.read()
    except UnicodeDecodeError as error:
        raise ValueError(
            "This is not a valid rclone.conf. Make one with <code>rclone config</code> "
            "and upload it again."
        ) from error
    check_rclone_config(text)


async def ensure_public_url(url):
    """Raise ValueError if a link points at this server or its private network.

    shortcut: redirects and DNS that changes later are not followed; use a
    firewall rule if the private network holds sensitive services.
    """
    if not isinstance(url, str) or not ("://" in url or is_url(url)):
        return
    try:
        host = urlparse(url if "://" in url else f"http://{url}").hostname
        found = await get_running_loop().getaddrinfo(host, None) if host else []
    except (OSError, ValueError):
        return  # the downloader reports bad or unknown hosts itself
    for *_, address in found:
        ip = ip_address(address[0].split("%", 1)[0])
        if not (getattr(ip, "ipv4_mapped", None) or ip).is_global:
            raise ValueError(
                "This link points to a private network, so the bot can't open it. "
                "Please send a public link."
            )
