#!/usr/bin/env python3
"""shell_bot — a minimal Telegram bot for running shell commands on the VPS.

Lets a single whitelisted Telegram user run arbitrary shell commands on the host
from their phone (e.g. ``git clone`` into ``~/projects`` without opening SSH).

Security model (see project notes before weakening any of this):
  * Only the numeric Telegram user id in ``ALLOWED_USER_ID`` is served. Every
    other sender is silently ignored and logged as REJECTED.
  * ``BLOCKLIST`` hard-refuses a short list of catastrophic commands even for
    the allowed user.
  * ``shell=True`` is intentional — full shell semantics (cd, pipes, git) are
    the whole point. This is why the whitelist + blocklist matter.

Configuration is entirely via environment variables — nothing secret lives in
this file:

    BOT_TOKEN        token from @BotFather
    ALLOWED_USER_ID  the allowed user's numeric Telegram id (from @userinfobot)
"""

import logging
import logging.handlers
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    ReplyKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
_ALLOWED_USER_ID_RAW = os.environ.get("ALLOWED_USER_ID", "").strip()

# Directory the quick-command keyboard's git/docker buttons `cd` into before
# running (see QUICK_COMMANDS below) — the repo checkout, which isn't
# necessarily WORKING_DIR's default (home). Optional: buttons run from
# whatever the current working directory is if unset.
REPO_DIR = os.environ.get("REPO_DIR", "").strip()

# HTTPS URL of the env-manager Mini App (see env-manager/). Optional: the
# quick-command keyboard just omits that button if unset.
ENV_MINIAPP_URL = os.environ.get("ENV_MINIAPP_URL", "").strip()

# When on (default), a non-whitelisted user's attempt to use the bot is not just
# logged REJECTED but also DM'd to the owner. Throttled per sender so a flooder
# can't spam. Set SECURITY_ALERTS=0 to disable.
SECURITY_ALERTS = os.environ.get("SECURITY_ALERTS", "1").strip().lower() not in (
    "0",
    "false",
    "no",
    "",
)
ALERT_COOLDOWN_SECONDS = 300  # per-sender minimum gap between owner alerts

COMMAND_TIMEOUT_SECONDS = 60
MAX_OUTPUT_CHARS = 3500  # keep the reply under Telegram's 4096-char message cap

# Where audit logs land — next to this script, regardless of cwd. Rotated in
# place so the audit trail never grows unbounded: keep LOG_BACKUP_COUNT old
# files of up to LOG_MAX_BYTES each (shell_bot.log, shell_bot.log.1, …). Self
# contained, so it works identically under systemd or pm2 — no external
# logrotate/timer needed.
LOG_PATH = Path(__file__).resolve().parent / "shell_bot.log"
LOG_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB per file
LOG_BACKUP_COUNT = 5             # ~10 MiB of history retained

# Catastrophic commands refused even for the allowed user. These are matched as
# regexes against the raw command text (whitespace-normalised). This is a
# best-effort backstop, NOT a sandbox — the allowed user is trusted, this just
# guards against fat-fingering something irreversible.
BLOCKLIST = [
    r"\brm\s+(-[a-z]*\s+)*-[a-z]*r[a-z]*f[a-z]*\s+(-[a-z]*\s+)*/\s*($|\S)",  # rm -rf /
    r"\brm\s+(-[a-z]*\s+)*-[a-z]*f[a-z]*r[a-z]*\s+(-[a-z]*\s+)*/\s*($|\S)",  # rm -fr /
    r"\bmkfs\b",                       # formatting a filesystem
    r"\bdd\b[^|]*\bif=",               # dd if=... (raw disk writes)
    r">\s*/dev/[sh]d[a-z]",            # redirecting into a raw disk device
    r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:",  # classic fork bomb
    r"\bshutdown\b",
    r"\breboot\b",
    r"\bhalt\b",
    r"\bpoweroff\b",
    r"\bmkswap\b",
    r"\bwipefs\b",
    r"\bfdisk\b",
    r"\bchown\s+-R\s+\S+\s+/\s*($|\S)",  # recursive chown of /
    r"\bchmod\s+-R\s+\S+\s+/\s*($|\S)",  # recursive chmod of /
]
_BLOCKLIST_RE = [re.compile(pattern, re.IGNORECASE) for pattern in BLOCKLIST]

# Per-process working directory. There is no per-user session state — this bot
# only ever serves one user, so a module-level cwd is sufficient and matches the
# "no conversation history" design.
WORKING_DIR = str(Path.home())


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.handlers.RotatingFileHandler(
            LOG_PATH,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        ),
        logging.StreamHandler(sys.stdout),
    ],
)
# Quiet down the very chatty http client used by python-telegram-bot.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("shell_bot")


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _load_allowed_user_id() -> int:
    """Parse ALLOWED_USER_ID at startup, failing loudly if it is missing/bad."""
    if not _ALLOWED_USER_ID_RAW:
        raise SystemExit("ALLOWED_USER_ID environment variable is required.")
    try:
        return int(_ALLOWED_USER_ID_RAW)
    except ValueError:
        raise SystemExit(
            f"ALLOWED_USER_ID must be a numeric Telegram id, got: "
            f"{_ALLOWED_USER_ID_RAW!r}"
        )


ALLOWED_USER_ID = _load_allowed_user_id() if _ALLOWED_USER_ID_RAW else None


def is_allowed(update: Update) -> bool:
    """True only for the single whitelisted user id."""
    user = update.effective_user
    return user is not None and user.id == ALLOWED_USER_ID


def _describe_sender(update: Update) -> str:
    user = update.effective_user
    if user is None:
        return "unknown sender"
    return f"id={user.id} username={user.username!r}"


# Per-sender timestamp of the last owner alert, to throttle notifications.
_last_alert_at: dict[int, float] = {}


async def alert_unauthorized(update, context, action: str) -> None:
    """Best-effort, throttled DM to the owner about a rejected access attempt.

    Never raises — a failure here must not affect request handling.
    """
    if not SECURITY_ALERTS or ALLOWED_USER_ID is None:
        return
    user = update.effective_user
    uid = user.id if user is not None else 0
    now = time.time()
    if now - _last_alert_at.get(uid, 0.0) < ALERT_COOLDOWN_SECONDS:
        return
    _last_alert_at[uid] = now

    message = (
        "⚠️ Unauthorized attempt on shell_bot\n"
        f"from {_describe_sender(update)}\n"
        f"action: {action}"
    )
    text = (update.message.text if update.message else "") or ""
    if text:
        message += f"\ntext: {text[:200]}"
    try:
        await context.bot.send_message(ALLOWED_USER_ID, message)
    except Exception:  # pragma: no cover - best-effort notification
        logger.warning("Failed to send unauthorized-attempt alert", exc_info=True)


def is_blocked(command: str) -> bool:
    """True if the command matches any catastrophic pattern in BLOCKLIST."""
    normalized = " ".join(command.split())
    return any(pattern.search(normalized) for pattern in _BLOCKLIST_RE)


def run_shell(command: str) -> str:
    """Run a command with shell semantics and return combined stdout+stderr."""
    global WORKING_DIR
    try:
        completed = subprocess.run(
            command,
            shell=True,
            cwd=WORKING_DIR,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return f"⏱️ Command timed out after {COMMAND_TIMEOUT_SECONDS}s."
    except Exception as exc:  # pragma: no cover - defensive
        return f"⚠️ Failed to run command: {exc}"

    output = completed.stdout or ""
    if completed.stderr:
        output += ("\n" if output else "") + completed.stderr
    if not output.strip():
        output = f"(no output, exit code {completed.returncode})"
    return output


def format_reply(output: str) -> str:
    """Truncate to Telegram's limits and wrap in a code block."""
    if len(output) > MAX_OUTPUT_CHARS:
        output = output[:MAX_OUTPUT_CHARS] + "\n… (truncated)"
    # Guard against breaking out of the code fence with a stray ``` in output.
    safe = output.replace("```", "``​`")
    return f"```\n{safe}\n```"


# --------------------------------------------------------------------------- #
# Handlers
# --------------------------------------------------------------------------- #

def _repo_command(command: str) -> str:
    """Prefix a command with `cd $REPO_DIR &&` if REPO_DIR is configured."""
    return f"cd {REPO_DIR} && {command}" if REPO_DIR else command


_quick_command_buttons = [
    _repo_command("git pull"),
    # The container has no docker access (by design — see rebuild-watcher.sh).
    # This just drops a marker file; a host-side systemd timer running
    # outside the container does the actual git pull + rebuild.
    _repo_command("touch .rebuild-requested"),
    # -A so dotfiles (.env, .git, …) show up; plain `ls` hides them.
    "ls -A",
    "/pwd",
    "/cd",  # no arg -> defaults to home, per the cd() handler below
    "/bans",  # fail2ban sshd status (reads a host-written snapshot)
    "/ufw",   # ufw firewall status + recent blocks (host-written snapshot)
    "/docker",  # list containers by project + start/stop/restart buttons
    "/cleanup",  # disk report + safe docker prune (host-written snapshot)
    "/start",
]
if ENV_MINIAPP_URL:
    # A plain-text button reading "/env" — NOT KeyboardButton(web_app=...),
    # which doesn't reliably populate Telegram.WebApp.initData (confirmed
    # broken on both mobile and desktop). Tapping this just sends "/env" as
    # an ordinary message, which triggers env_command()'s inline button —
    # the launch mechanism that's actually confirmed working.
    _quick_command_buttons.append("/env")

# Two buttons per row (last row gets the odd one out if the count is odd).
_quick_command_rows = [
    _quick_command_buttons[i : i + 2] for i in range(0, len(_quick_command_buttons), 2)
]

QUICK_COMMANDS = ReplyKeyboardMarkup(_quick_command_rows, resize_keyboard=True)

HELP_TEXT = (
    "shell_bot — run shell commands on the VPS.\n\n"
    "Send any message and it runs as a shell command in the current working "
    "directory. Output (stdout+stderr) comes back in a code block, truncated "
    f"to ~{MAX_OUTPUT_CHARS} chars; commands time out after "
    f"{COMMAND_TIMEOUT_SECONDS}s.\n\n"
    "Commands:\n"
    "/start — show status and current directory\n"
    "/help — show this help\n"
    "/pwd — print the current working directory\n"
    "/cd <path> — change directory (no arg → home)\n"
    "/bans — fail2ban sshd status (banned SSH brute-forcers)\n"
    "/ufw — firewall status + recently blocked connections\n"
    "/docker — list containers by project; start/stop/restart buttons\n"
    "/cleanup — disk report + safe Docker prune (cache, dangling images)\n"
    + (
        "/env — open the .env file manager (Mini App); also available from "
        "the ☰ menu button next to the text box\n"
        if ENV_MINIAPP_URL
        else ""
    )
    + "\n"
    "The keyboard below has quick buttons for common commands (git pull, "
    "rebuild, ls, pwd, cd, start" + (", env" if ENV_MINIAPP_URL else "") + ").\n\n"
    "Catastrophic commands (rm -rf /, fork bombs, mkfs, dd if=, …) are refused."
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        logger.warning("REJECTED /start from %s", _describe_sender(update))
        await alert_unauthorized(update, context, "/start")
        return
    await update.message.reply_text(
        "shell_bot ready.\n"
        f"cwd: {WORKING_DIR}\n\n"
        f"{HELP_TEXT}",
        reply_markup=QUICK_COMMANDS,
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        logger.warning("REJECTED /help from %s", _describe_sender(update))
        await alert_unauthorized(update, context, "/help")
        return
    await update.message.reply_text(HELP_TEXT, reply_markup=QUICK_COMMANDS)


async def pwd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        logger.warning("REJECTED /pwd from %s", _describe_sender(update))
        await alert_unauthorized(update, context, "/pwd")
        return
    await update.message.reply_text(f"cwd: {WORKING_DIR}")


# fail2ban / ufw run on the host, not in this container, so the bot can't call
# their CLIs directly. Host-side crons write their status to these files in the
# bind-mounted projects dir (see README); /bans and /ufw just read the snapshot.
BANS_SNAPSHOT = Path.home() / ".fail2ban-status.txt"
UFW_SNAPSHOT = Path.home() / ".ufw-status.txt"


async def _reply_snapshot(update, snapshot: Path, label: str) -> None:
    """Send the contents of a host-written status file, with a freshness header,
    or a hint to install the refresher if it doesn't exist yet."""
    if not snapshot.is_file():
        await update.message.reply_text(
            f"No {label} snapshot yet. Install the host cron that writes "
            f"{snapshot.name} into the projects dir (see README)."
        )
        return
    try:
        content = snapshot.read_text(encoding="utf-8").strip() or "(empty)"
        age = int(time.time() - snapshot.stat().st_mtime)
        header = f"{label} — snapshot {age}s old\n"
    except OSError as exc:
        content, header = f"(failed to read snapshot: {exc})", ""
    await update.message.reply_text(
        format_reply(header + content), parse_mode=ParseMode.MARKDOWN
    )


async def bans(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        logger.warning("REJECTED /bans from %s", _describe_sender(update))
        await alert_unauthorized(update, context, "/bans")
        return
    await _reply_snapshot(update, BANS_SNAPSHOT, "fail2ban sshd")


async def ufw(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        logger.warning("REJECTED /ufw from %s", _describe_sender(update))
        await alert_unauthorized(update, context, "/ufw")
        return
    await _reply_snapshot(update, UFW_SNAPSHOT, "ufw firewall")


# The container has no docker access (by design — see rebuild-watcher.sh). A
# host-side docker-watcher writes the container list here and executes the
# start/stop/restart requests that /docker's inline buttons queue to
# DOCKER_REQUEST. The bot only ever *reads* the list and *requests* a bounded
# action; it never runs docker itself.
DOCKER_SNAPSHOT = Path.home() / ".docker-status.txt"
DOCKER_REQUEST = Path.home() / ".docker-request"
DOCKER_VERBS = ("start", "stop", "restart")


def _read_docker_containers():
    """Parse the host-written snapshot into (rows, age_seconds), where rows is a
    list of (project, name, state). Returns (None, None) if it doesn't exist."""
    if not DOCKER_SNAPSHOT.is_file():
        return None, None
    age = int(time.time() - DOCKER_SNAPSHOT.stat().st_mtime)
    rows = []
    for line in DOCKER_SNAPSHOT.read_text(encoding="utf-8").splitlines():
        parts = line.split("|")
        if len(parts) >= 3 and parts[1]:
            rows.append((parts[0] or "(no project)", parts[1], parts[2]))
    rows.sort(key=lambda r: (r[0], r[1]))
    return rows, age


def _docker_group(rows):
    """Group rows into an ordered {project: [(name, state), ...]}."""
    order, groups = [], {}
    for project, name, state in rows:
        if project not in groups:
            groups[project] = []
            order.append(project)
        groups[project].append((name, state))
    return order, groups


def _cb_ok(*buttons):
    """Keep only buttons whose callback_data fits Telegram's 64-byte cap."""
    return [b for b in buttons if len(b.callback_data.encode()) <= 64]


def _docker_projects_view(rows, age):
    order, groups = _docker_group(rows)
    lines = [
        f"🐳 Docker — {len(order)} projects, {len(rows)} containers "
        f"(snapshot {age}s old)",
        "",
        "Tap a project:",
    ]
    keyboard = []
    for project in order:
        items = groups[project]
        up = sum(1 for _, state in items if state == "running")
        keyboard.append(
            _cb_ok(
                InlineKeyboardButton(
                    f"{project}  ·  {up}/{len(items)} up",
                    callback_data=f"dk:p:{project}",
                )
            )
        )
    keyboard = [row for row in keyboard if row]
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


def _docker_project_view(rows, project):
    _, groups = _docker_group(rows)
    if project not in groups:
        return None, None
    lines = [f"📁 {project}", "", "Tap a container:"]
    keyboard = []
    for name, state in sorted(groups[project]):
        icon = "🟢" if state == "running" else "⚪"
        # Full-width button per container → the whole name is always visible.
        row = _cb_ok(
            InlineKeyboardButton(f"{icon} {name} ({state})", callback_data=f"dk:c:{name}")
        )
        if row:
            keyboard.append(row)
    keyboard.append([InlineKeyboardButton("⬅ Projects", callback_data="dk:home")])
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


def _docker_container_view(rows, name, note=""):
    match = next(((p, s) for p, n, s in rows if n == name), None)
    if match is None:
        return None, None
    project, state = match
    lines = [f"📦 {name}", f"project: {project}", f"state: {state}"]
    if note:
        lines += ["", note]
    if state == "running":
        actions = _cb_ok(
            InlineKeyboardButton("🛑 Stop", callback_data=f"dk:do:stop:{name}"),
            InlineKeyboardButton("🔄 Restart", callback_data=f"dk:do:restart:{name}"),
        )
    else:
        actions = _cb_ok(
            InlineKeyboardButton("▶️ Start", callback_data=f"dk:do:start:{name}")
        )
    keyboard = [actions] if actions else []
    keyboard.append([InlineKeyboardButton(f"⬅ {project}", callback_data=f"dk:p:{project}")])
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


async def _docker_edit(query, text, keyboard) -> None:
    """Edit the message in place, ignoring Telegram's 'not modified' complaint."""
    try:
        await query.edit_message_text(text, reply_markup=keyboard)
    except Exception as exc:  # noqa: BLE001 - best-effort navigation
        if "not modified" not in str(exc).lower():
            logger.warning("docker view edit failed: %s", exc)


async def docker_ps(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        logger.warning("REJECTED /docker from %s", _describe_sender(update))
        await alert_unauthorized(update, context, "/docker")
        return
    rows, age = _read_docker_containers()
    if rows is None:
        await update.message.reply_text(
            "No docker snapshot yet. Install the host docker-watcher "
            "(see README → “docker controls”)."
        )
        return
    if not rows:
        await update.message.reply_text("No containers found.")
        return
    text, keyboard = _docker_projects_view(rows, age)
    await update.message.reply_text(text, reply_markup=keyboard)


async def docker_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_allowed(update):
        logger.warning("REJECTED docker action from %s", _describe_sender(update))
        await alert_unauthorized(update, context, "docker button")
        if query is not None:
            await query.answer("Not authorized", show_alert=True)
        return

    rows, age = _read_docker_containers()
    if rows is None:
        await query.answer("Snapshot gone — send /docker again", show_alert=True)
        return

    data = query.data or ""
    verb = data.split(":", 1)[1] if ":" in data else ""

    # --- navigation ---
    if verb == "home":
        await query.answer()
        await _docker_edit(query, *_docker_projects_view(rows, age))
        return
    if verb.startswith("p:"):
        project = data.split(":", 2)[2]
        text, keyboard = _docker_project_view(rows, project)
        await query.answer()
        if text is None:
            await _docker_edit(query, *_docker_projects_view(rows, age))
        else:
            await _docker_edit(query, text, keyboard)
        return
    if verb.startswith("c:"):
        name = data.split(":", 2)[2]
        text, keyboard = _docker_container_view(rows, name)
        await query.answer()
        if text is None:
            await _docker_edit(query, *_docker_projects_view(rows, age))
        else:
            await _docker_edit(query, text, keyboard)
        return

    # --- action: queue a bounded start/stop/restart request ---
    if verb.startswith("do:"):
        try:
            _, _, action, name = data.split(":", 3)
        except ValueError:
            await query.answer("Bad request")
            return
        if action not in DOCKER_VERBS:
            await query.answer("Unknown action")
            return
        # Only queue actions for containers we actually listed (defense in depth —
        # the host docker-watcher re-validates the name and verb before running).
        if name not in {n for _, n, _ in rows}:
            await query.answer("Unknown container — refresh /docker", show_alert=True)
            return
        try:
            with DOCKER_REQUEST.open("a", encoding="utf-8") as fh:
                fh.write(f"{action} {name}\n")
        except OSError as exc:
            await query.answer(f"Failed to queue: {exc}", show_alert=True)
            return
        logger.info(
            "docker %s %s requested by %s", action, name, _describe_sender(update)
        )
        await query.answer(f"⏳ {action} {name} queued")
        text, keyboard = _docker_container_view(
            rows, name, note=f"⏳ {action} queued — result will follow shortly."
        )
        if text is not None:
            await _docker_edit(query, text, keyboard)
        return

    await query.answer("Unknown action")


# Disk cleanup. Same host↔container split: the container can't prune docker or
# touch the host, so a host-side cleanup-watcher refreshes .cleanup-status.txt
# (the disk report /cleanup shows) and runs the safe actions /cleanup queues to
# CLEANUP_REQUEST. Only a fixed allowlist of space-reclaiming actions is ever
# run — never volume pruning, never image -a — so no real data can be lost.
CLEANUP_SNAPSHOT = Path.home() / ".cleanup-status.txt"
CLEANUP_REQUEST = Path.home() / ".cleanup-request"
# id -> (short label, human description of what the host will run)
CLEANUP_ACTIONS = {
    "docker-safe": ("Docker: all safe", "build cache + dangling images + stopped containers"),
    "builder": ("Docker build cache", "docker builder prune -f"),
    "images": ("Docker dangling images", "docker image prune -f"),
    "containers": ("Stopped containers", "docker container prune -f"),
}


def _cleanup_home_view():
    keyboard = [
        [InlineKeyboardButton("🧹 Docker: all safe", callback_data="cl:ask:docker-safe")],
        [
            InlineKeyboardButton("🗑 Build cache", callback_data="cl:ask:builder"),
            InlineKeyboardButton("🖼 Dangling images", callback_data="cl:ask:images"),
        ],
        [InlineKeyboardButton("📦 Stopped containers", callback_data="cl:ask:containers")],
        [InlineKeyboardButton("🔄 Refresh", callback_data="cl:home")],
    ]
    if CLEANUP_SNAPSHOT.is_file():
        try:
            content = CLEANUP_SNAPSHOT.read_text(encoding="utf-8").strip() or "(empty)"
            age = int(time.time() - CLEANUP_SNAPSHOT.stat().st_mtime)
            text = f"🧼 Cleanup — snapshot {age}s old\n\n{content}"
        except OSError as exc:
            text = f"🧼 Cleanup\n\n(failed to read snapshot: {exc})"
    else:
        text = (
            "🧼 Cleanup\n\nNo snapshot yet — install the host cleanup-watcher "
            "(see README → “cleanup button”). The actions below only take effect "
            "once it's running."
        )
    return text, InlineKeyboardMarkup(keyboard)


def _cleanup_confirm_view(action_id):
    if action_id not in CLEANUP_ACTIONS:
        return None, None
    label, desc = CLEANUP_ACTIONS[action_id]
    text = (
        f"⚠️ Confirm: {label}\n\n"
        f"Runs on the host: {desc}\n\n"
        "Safe — frees cache / unused data only. Never touches volumes, so no "
        "database or app data is removed."
    )
    keyboard = [
        [InlineKeyboardButton("✅ Run it", callback_data=f"cl:do:{action_id}")],
        [InlineKeyboardButton("⬅ Back", callback_data="cl:home")],
    ]
    return text, InlineKeyboardMarkup(keyboard)


async def cleanup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        logger.warning("REJECTED /cleanup from %s", _describe_sender(update))
        await alert_unauthorized(update, context, "/cleanup")
        return
    text, keyboard = _cleanup_home_view()
    await update.message.reply_text(text, reply_markup=keyboard)


async def cleanup_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_allowed(update):
        logger.warning("REJECTED cleanup action from %s", _describe_sender(update))
        await alert_unauthorized(update, context, "cleanup button")
        if query is not None:
            await query.answer("Not authorized", show_alert=True)
        return

    data = query.data or ""
    rest = data.split(":", 1)[1] if ":" in data else ""

    if rest == "home":
        await query.answer()
        await _docker_edit(query, *_cleanup_home_view())
        return
    if rest.startswith("ask:"):
        action_id = data.split(":", 2)[2]
        text, keyboard = _cleanup_confirm_view(action_id)
        await query.answer()
        if text is None:
            await _docker_edit(query, *_cleanup_home_view())
        else:
            await _docker_edit(query, text, keyboard)
        return
    if rest.startswith("do:"):
        action_id = data.split(":", 2)[2]
        if action_id not in CLEANUP_ACTIONS:
            await query.answer("Unknown action")
            return
        try:
            with CLEANUP_REQUEST.open("a", encoding="utf-8") as fh:
                fh.write(f"{action_id}\n")
        except OSError as exc:
            await query.answer(f"Failed to queue: {exc}", show_alert=True)
            return
        logger.info(
            "cleanup %s requested by %s", action_id, _describe_sender(update)
        )
        await query.answer(f"⏳ {CLEANUP_ACTIONS[action_id][0]} queued")
        text, keyboard = _cleanup_home_view()
        note = f"⏳ {CLEANUP_ACTIONS[action_id][0]} queued — result will follow shortly.\n\n"
        await _docker_edit(query, note + text, keyboard)
        return

    await query.answer("Unknown action")


async def cd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global WORKING_DIR
    if not is_allowed(update):
        logger.warning("REJECTED /cd from %s", _describe_sender(update))
        await alert_unauthorized(update, context, "/cd")
        return

    target = " ".join(context.args).strip() if context.args else ""
    if not target:
        target = str(Path.home())

    expanded = Path(os.path.expanduser(os.path.expandvars(target)))
    if not expanded.is_absolute():
        expanded = Path(WORKING_DIR) / expanded

    resolved = expanded.resolve()
    if not resolved.is_dir():
        logger.info("CD FAILED (not a dir): %s", resolved)
        await update.message.reply_text(f"Not a directory: {resolved}")
        return

    WORKING_DIR = str(resolved)
    logger.info("CD -> %s", WORKING_DIR)
    await update.message.reply_text(f"cwd: {WORKING_DIR}")


async def env_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        logger.warning("REJECTED /env from %s", _describe_sender(update))
        await alert_unauthorized(update, context, "/env")
        return

    if not ENV_MINIAPP_URL:
        await update.message.reply_text(
            "The .env file manager isn't configured on this bot "
            "(ENV_MINIAPP_URL is unset)."
        )
        return

    # An inline button, not a persistent-keyboard one: KeyboardButton.web_app
    # doesn't reliably populate Telegram.WebApp.initData across all clients
    # (confirmed broken on both mobile and desktop), while inline web_app
    # buttons are Telegram's standard, well-tested Mini App launch pattern.
    button = InlineKeyboardButton(
        "🔐 Manage .env files", web_app=WebAppInfo(url=ENV_MINIAPP_URL)
    )
    await update.message.reply_text(
        "Open the .env file manager:", reply_markup=InlineKeyboardMarkup([[button]])
    )


async def handle_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        text = update.message.text if update.message else ""
        logger.warning(
            "REJECTED command from %s: %r", _describe_sender(update), text
        )
        await alert_unauthorized(update, context, "command")
        return

    command = (update.message.text or "").strip()
    if not command:
        return

    if is_blocked(command):
        logger.warning("BLOCKED command from allowed user: %r", command)
        await update.message.reply_text(
            "🚫 Refused: this command matches the catastrophic-command blocklist."
        )
        return

    logger.info("RUN (cwd=%s): %r", WORKING_DIR, command)
    output = run_shell(command)
    logger.info("DONE: %r -> %d chars", command, len(output))
    await update.message.reply_text(
        format_reply(output), parse_mode=ParseMode.MARKDOWN
    )


# --------------------------------------------------------------------------- #
# Entrypoint
# --------------------------------------------------------------------------- #

async def _post_init(application: Application) -> None:
    """Point the chat's menu button (next to the text input) straight at the
    .env manager Mini App, one tap away — no /env or keyboard button needed."""
    if not ENV_MINIAPP_URL:
        return
    await application.bot.set_chat_menu_button(
        menu_button=MenuButtonWebApp(
            text="Manage .env", web_app=WebAppInfo(url=ENV_MINIAPP_URL)
        )
    )


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN environment variable is required.")

    logger.info(
        "Starting shell_bot (allowed user %s, cwd %s, log %s)",
        ALLOWED_USER_ID,
        WORKING_DIR,
        LOG_PATH,
    )

    application = Application.builder().token(BOT_TOKEN).post_init(_post_init).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("pwd", pwd))
    application.add_handler(CommandHandler("bans", bans))
    application.add_handler(CommandHandler("ufw", ufw))
    application.add_handler(CommandHandler("docker", docker_ps))
    application.add_handler(CallbackQueryHandler(docker_action, pattern=r"^dk:"))
    application.add_handler(CommandHandler("cleanup", cleanup_cmd))
    application.add_handler(CallbackQueryHandler(cleanup_action, pattern=r"^cl:"))
    application.add_handler(CommandHandler("cd", cd))
    application.add_handler(CommandHandler("env", env_command))
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_command)
    )

    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
