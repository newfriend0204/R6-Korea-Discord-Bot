import asyncio
import sys
import io
import os
import re
import json
import time
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Optional

import aiohttp
import discord
from discord import app_commands
from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))
import scrim_flow as flow


OWNER_ID = flow.required_id("OWNER_ID")
CONFIG_PATH = "config.json"

# 유저별 공유 쿨타임
# key: (guild_id, user_id)
# value: cooldown_end_timestamp
cooldowns: dict[tuple[int, int], int] = {}

# 쿨타임 중 반복 호출 카운트
# key: (guild_id, user_id)
# value: count during the current cooldown
cooldown_attempts: dict[tuple[int, int], int] = {}

SHARED_COOLDOWN_NOTE = "모든 알림은 유저별로 하나의 쿨타임을 공유합니다."
KST = timezone(timedelta(hours=9), "KST")
MAX_SCRIM_PLAYERS = 10
SCRIM_DEFAULT_ALERT_ROLE_ID = flow.required_id("SCRIM_DEFAULT_ALERT_ROLE_ID")
SCRIM_DEFAULT_RULES_CHANNEL_ID = flow.required_id("SCRIM_DEFAULT_RULES_CHANNEL_ID")
SCRIM_START_TIME_OPTIONS: list[tuple[str, str]] = [
    ("14:00", "오후 2시"),
    ("14:30", "오후 2시 30분"),
    ("15:00", "오후 3시"),
    ("15:30", "오후 3시 30분"),
    ("16:00", "오후 4시"),
    ("16:30", "오후 4시 30분"),
    ("17:00", "오후 5시"),
    ("17:30", "오후 5시 30분"),
    ("18:00", "오후 6시"),
    ("18:30", "오후 6시 30분"),
    ("19:00", "오후 7시"),
    ("19:30", "오후 7시 30분"),
    ("20:00", "오후 8시"),
    ("20:30", "오후 8시 30분"),
    ("21:00", "오후 9시"),
    ("21:30", "오후 9시 30분"),
    ("22:00", "오후 10시"),
    ("22:30", "오후 10시 30분"),
    ("23:00", "오후 11시"),
    ("23:30", "오후 11시 30분"),
    ("00:00", "오전 12시"),
    ("00:30", "오전 12시 30분"),
    ("01:00", "오전 1시"),
]

def channel_type_values(*names: str) -> list[discord.ChannelType]:
    values: list[discord.ChannelType] = []
    for name in names:
        value = getattr(discord.ChannelType, name, None)
        if value is not None:
            values.append(value)
    return values


TEXT_CHANNEL_SELECT_TYPES = channel_type_values("text", "news", "announcement")
CATEGORY_CHANNEL_SELECT_TYPES = channel_type_values("category")
RULES_CHANNEL_SELECT_TYPES = channel_type_values("text", "news", "announcement", "forum", "media")
VOICE_CHANNEL_SELECT_TYPES = channel_type_values("voice")


def selected_channel_id(channel: object) -> Optional[int]:
    value = getattr(channel, "id", None)
    if value is None:
        return None
    return int(value)


def selected_channel_type(channel: object) -> Optional[discord.ChannelType]:
    return getattr(channel, "type", None)


def resolve_selected_channel(guild: discord.Guild, channel: object) -> object:
    channel_id = selected_channel_id(channel)
    if channel_id is None:
        return channel
    return guild.get_channel(channel_id) or channel


def is_text_sendable_channel(guild: discord.Guild, channel: object) -> bool:
    resolved = resolve_selected_channel(guild, channel)
    channel_type = selected_channel_type(resolved) or selected_channel_type(channel)
    allowed_types = channel_type_values("text", "news", "announcement")
    if channel_type in allowed_types:
        return True
    return isinstance(resolved, discord.TextChannel)


def is_category_channel(guild: discord.Guild, channel: object) -> bool:
    resolved = resolve_selected_channel(guild, channel)
    channel_type = selected_channel_type(resolved) or selected_channel_type(channel)
    if channel_type in channel_type_values("category"):
        return True
    return isinstance(resolved, discord.CategoryChannel)


def selected_channel_mention(channel: object) -> str:
    channel_id = selected_channel_id(channel)
    mention = getattr(channel, "mention", None)
    if mention:
        return str(mention)
    if channel_id is None:
        return "선택한 채널"
    return f"<#{channel_id}>"


scrim_tasks_restored = False

# 통화방 생성 중복 방지
# key: (guild_id, user_id)
voice_room_creation_in_progress: set[tuple[int, int]] = set()
voice_rooms_restored = False

# 부스터 전용 역할 / 환영 메시지 / 입장 설문 / 공개 패널 상태 복구
booster_state_restored = False
welcome_state_restored = False
onboarding_survey_state_restored = False
public_panels_restored = False

# 신규 유저 환영 메시지 72시간 추적 태스크
# key: (guild_id, user_id)
welcome_expiry_tasks: dict[tuple[int, int], asyncio.Task] = {}

# 신규 유저 입장 설문 72시간 열람 만료 태스크
# key: (guild_id, user_id)
onboarding_survey_expiry_tasks: dict[tuple[int, int], asyncio.Task] = {}

# 부스트 시작 로그 중복 방지 타임스탬프
# key: (guild_id, user_id)
recent_boost_start_log_ts: dict[tuple[int, int], int] = {}

ONBOARDING_SURVEY_RETENTION_SECONDS = 3 * 24 * 60 * 60
ONBOARDING_SURVEY_SOURCES: list[tuple[str, str]] = [
    ("disboard", "Disboard"),
    ("discord_discovery", "디코 서버 찾기 기능"),
    ("promo_post", "홍보글"),
    ("friend", "지인 추천"),
    ("other", "기타"),
]
ONBOARDING_SURVEY_PLAY_PERIODS: list[tuple[str, str]] = [
    ("under_1m", "1달 내"),
    ("1m_to_1y", "1달~1년"),
    ("1y_to_3y", "1년~3년"),
    ("over_3y", "3년+"),
]
BOOST_SYSTEM_MESSAGE_TYPES = tuple(
    msg_type
    for msg_type in (
        getattr(discord.MessageType, "premium_guild_subscription", None),
        getattr(discord.MessageType, "premium_guild_tier_1", None),
        getattr(discord.MessageType, "premium_guild_tier_2", None),
        getattr(discord.MessageType, "premium_guild_tier_3", None),
    )
    if msg_type is not None
)

def format_timeout_duration(seconds: int) -> str:
    if seconds % 60 == 0:
        minutes = seconds // 60
        return f"{minutes}분"
    return f"{seconds}초"


def build_repeat_warning(remaining_count: int, timeout_seconds: int) -> str:
    duration_text = format_timeout_duration(timeout_seconds)
    return f"**{remaining_count}회 더 반복 호출하면 {duration_text} 타임아웃됩니다.**"


def get_warning_delay_attempts(cfg: dict) -> int:
    """경고 없이 기본 쿨타임 안내만 보낼 반복 호출 횟수."""
    return max(0, int(cfg.get("warning_delay_attempts", 1)))


def get_punishment_attempts(cfg: dict) -> int:
    """첫 경고 후 타임아웃까지 추가로 허용할 반복 호출 횟수."""
    return max(1, int(cfg.get("punishment_attempts", 3)))


def get_timeout_trigger_attempt(cfg: dict) -> int:
    return get_warning_delay_attempts(cfg) + get_punishment_attempts(cfg) + 1


def build_punishment_summary(cfg: dict) -> str:
    warning_delay_attempts = get_warning_delay_attempts(cfg)
    punishment_attempts = get_punishment_attempts(cfg)
    timeout_seconds = int(cfg["timeout_seconds"])

    if warning_delay_attempts == 0:
        warning_text = "쿨타임 중 첫 반복 호출부터 경고"
    else:
        warning_text = f"쿨타임 중 `{warning_delay_attempts}`회까지는 기본 안내만 표시"

    return (
        f"{'활성화' if cfg['punishment_enabled'] else '비활성화'}\n"
        f"{warning_text}\n"
        f"경고 후 `{punishment_attempts}`회 더 반복 호출 시 "
        f"`{timeout_seconds}`초 타임아웃"
    )


def now_ts() -> int:
    return int(time.time())


def parse_id(value: str) -> Optional[int]:
    """멘션/ID 문자열에서 Discord snowflake ID를 추출한다."""
    match = re.search(r"\d{15,25}", str(value))
    if not match:
        return None
    return int(match.group(0))


def parse_int(value: str) -> Optional[int]:
    """초/횟수 설정용 일반 정수 파서. 300 같은 짧은 숫자도 정상 처리한다."""
    text = str(value).strip()
    if not re.fullmatch(r"\d+", text):
        return None
    return int(text)


def clamp_text(text: str, limit: int = 1024) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 20] + "\n...내용이 너무 길어 생략됨"


def make_embed(
    title: str,
    description: Optional[str] = None,
    color: discord.Color = discord.Color.blurple(),
) -> discord.Embed:
    return discord.Embed(
        title=title,
        description=description,
        color=color,
        timestamp=datetime.now(timezone.utc),
    )


def fmt_seconds(seconds: int) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}초"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}분" if sec == 0 else f"{minutes}분 {sec}초"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}시간" if minutes == 0 else f"{hours}시간 {minutes}분"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_ticket_config() -> dict:
    return {
        "next_number": 1,
        "panel_channel_id": None,
        "archive_category_id": None,
        "panel_title": "문의 / 건의 / 신고",
        "panel_description": "문의, 건의, 신고가 필요하면 아래 버튼을 눌러 티켓을 생성해주세요.",
        "panel_button_label": "티켓 생성",
        "open_title": "티켓이 생성되었습니다.",
        "open_description": "문의 내용을 자세히 적어주세요. 관리자가 확인 후 답변합니다.",
        "archive_dir": "ticket_archives",
        "panel_message_id": None,
        "open_tickets": {},
        "tickets": {},
    }


def default_scrim_config() -> dict:
    return {
        "panel_channel_id": None,
        "announce_channel_id": None,
        "alert_role_id": SCRIM_DEFAULT_ALERT_ROLE_ID,
        "rules_channel_id": SCRIM_DEFAULT_RULES_CHANNEL_ID,
        "panel_title": "내전 모집 열기",
        "panel_description": "내전을 열고 싶다면 아래 버튼을 눌러 내전을 생성해주세요.",
        "panel_button_label": "내전 열기",
        "panel_message_id": None,
        "recruit_title": "내전 모집",
        "recruit_description_template": (
            "{date} {weekday} {time_text} 내전을 진행하고자 합니다.\n"
            "진행 방식 / 예상 시간: {duration}\n"
            "필요 참가자: {required_players}명 / 최대 참가자: {max_players}명\n"
            "구경 오셔도 좋고 참여하시려면 아래 버튼을 눌러주세요.\n\n"
            "**내전에 참여하기 전에 꼭 {rules_channel}을 꼭 읽어주세요.**"
        ),
        "recruit_footer_template": "내전을 열고 싶나요? {panel_message_link} 를 참고하세요!",
        "reminder_title": "내전 시작 전 알림",
        "reminder_description_template": (
            "{date} {weekday} {time_text} 예정인 내전이 곧 시작됩니다.\n"
            "진행 방식 / 예상 시간: {duration}\n\n"
            "**내전에 참여하기 전에 꼭 {rules_channel}을 꼭 읽어주세요.**"
        ),
        "cancel_title": "내전 취소 알림",
        "cancel_description_template": "{date} {weekday} {time_text} 예정된 내전이 취소되었습니다.",
        "finish_title": "내전 종료",
        "finish_description_template": "내전이 종료되었습니다. 모두 수고하셨습니다!",
        "creator_notice": "내전을 열었다면 참가자 현황과 시작 시간을 꼭 확인해주세요.",
        "auto_cancel_under_10": False,
        "required_players": 10,
        "allow_user_required_players": False,
        "pre_notice_minutes": 5,
        "create_cooldown_seconds": 300,
        "next_id": 1,
        "active_scrims": {},
    }

def default_voice_room_config() -> dict:
    return {
        "category_id": None,
        "creator_channel_id": None,
        "panel_channel_id": None,
        "panel_title": "통화방 생성",
        "panel_description": "레좋봇이 통화방을 생성하려면 통화방생성 음성채팅에 들어가주세요.",
        "panel_button_label": "도움말",
        "help_title": "통화방 생성 도움말",
        "help_description": (
            "통화방생성 음성채팅에 들어가면 본인 이름으로 임시 통화방이 생성되고 자동으로 이동됩니다.\n\n"
            "생성된 통화방의 내부 채팅에서 이름, 인원 제한, 채널 상태, 잠금, 유저 차단/해제, 소유권 이전을 관리할 수 있습니다.\n"
            "통화방에서 모든 사람이 나가면 채널은 즉시 삭제됩니다."
        ),
        "default_user_limit": 0,
        "panel_message_id": None,
        "temporary_channels": {},
    }



def default_bot_presence_config() -> dict:
    return {
        "status": "online",
        "activity_type": "playing",
        "activity_text": "",
    }


def default_notification_config() -> dict:
    return {
        "panel_channel_id": None,
        "panel_message_id": None,
        "mention_channel_id": None,
        "filtered_trigger_role_ids": [],
        "panel_title": "시간표별 알림 수신 설정",
        "panel_description": (
            "빠른매치, 무계급, 랭크, 내전 알림을 받고 싶은 시간대를 개인별로 설정할 수 있습니다.\n"
            "설정하지 않으면 기존처럼 모든 시간대에 알림을 받습니다."
        ),
        "mention_hint_text": "-# 알림 멘션이 부담스럽다면 {panel_channel}에서 시간표별 알림 수신 시간을 조정해보세요.",
        "user_settings": {},
    }


def migrate_notification_panel_title(guild_id: int) -> bool:
    cfg = get_notification_cfg(guild_id)
    if str(cfg.get("panel_title", "")) != "개인 알림 수신 설정":
        return False
    cfg["panel_title"] = "시간표별 알림 수신 설정"
    store.save()
    return True

def default_smart_notification_config() -> dict:
    return {
        "panel_channel_id": None,
        "panel_message_id": None,
        "panel_title": "스마트 알림 수신 설정",
        "panel_description": (
            "단 4가지 간단한 선택만으로 불필요한 구인 알림 멘션을 확 줄여보세요!\n\n"
            "기존의 시간별 알림 설정보다 더욱 빠르고 간편하게 설정할 수 있어 "
            "**적극 추천드리는 기능입니다.**\n\n"
            "설정은 언제든지 아래 버튼을 다시 눌러 자유롭게 변경하실 수 있습니다."
        ),
        "panel_button_label": "스마트 알림 설정",
        "user_settings": {},
    }

def default_user_block_config() -> dict:
    return {
        "panel_channel_id": None,
        "panel_message_id": None,
        "panel_title": "개인 유저 차단 관리",
        "panel_description": (
            "특정 유저를 차단하면 해당 유저는 내가 만든 임시 통화방을 볼 수 없고, "
            "내가 호출한 개인 구인 알림 대상에서도 제외됩니다.\n"
            "차단 사실은 상대방에게 알려지지 않습니다."
        ),
        "max_blocks": 20,
        "blocked_users": {},
        "block_reasons": {},
    }


BOT_PRESENCE_STATUS_INFO = {
    "online": ("🟢", "온라인", discord.Status.online),
    "idle": ("🌙", "자리비움", discord.Status.idle),
    "dnd": ("🔴", "방해 금지", discord.Status.dnd),
    "invisible": ("⚫", "오프라인 표시", discord.Status.invisible),
}

BOT_PRESENCE_ACTIVITY_INFO = {
    "playing": ("🎮", "게임 중"),
    "watching": ("👀", "시청 중"),
    "listening": ("🎧", "듣는 중"),
    "competing": ("🏆", "경쟁 중"),
}


def get_bot_presence_cfg(guild_id: int) -> dict:
    return store.guild(guild_id)["bot_presence"]


def build_bot_presence_activity(cfg: dict) -> Optional[discord.BaseActivity]:
    text = str(cfg.get("activity_text") or "").strip()
    if not text:
        return None

    activity_type = str(cfg.get("activity_type") or "playing")
    if activity_type == "watching":
        return discord.Activity(type=discord.ActivityType.watching, name=text)
    if activity_type == "listening":
        return discord.Activity(type=discord.ActivityType.listening, name=text)
    if activity_type == "competing":
        return discord.Activity(type=discord.ActivityType.competing, name=text)
    return discord.Game(name=text)


async def apply_bot_presence(client: discord.Client, guild: discord.Guild) -> None:
    cfg = get_bot_presence_cfg(guild.id)
    status_key = str(cfg.get("status") or "online")
    status = BOT_PRESENCE_STATUS_INFO.get(status_key, BOT_PRESENCE_STATUS_INFO["online"])[2]
    activity = build_bot_presence_activity(cfg)
    await client.change_presence(status=status, activity=activity)


BOOSTER_HOLOGRAPHIC_PRIMARY = 11127295
BOOSTER_HOLOGRAPHIC_SECONDARY = 16759788
BOOSTER_HOLOGRAPHIC_TERTIARY = 16761760
BOOSTER_HOLOGRAPHIC_FALLBACK = 0xFF1493
WELCOME_MESSAGE_RETENTION_SECONDS = 3 * 24 * 60 * 60


def default_booster_role_config() -> dict:
    return {
        "panel_channel_id": None,
        "panel_message_id": None,
        "panel_title": "서버 부스터 전용 역할",
        "panel_description": (
            "서버를 부스트해주신 분은 아래 버튼으로 본인의 전용 역할을 만들고 꾸밀 수 있습니다.\n"
            "부스트를 중단하면 전용 역할은 자동으로 삭제됩니다."
        ),
        "role_icon_enabled": False,
        "enhanced_colors_enabled": False,
        "roles": {},
        "boost_counts": {},
    }


def default_welcome_config() -> dict:
    return {
        "enabled": False,
        "channel_id": None,
        "message_template": "{user}님이 들어오셨습니다. 모두 환영해 주세요!",
        "retention_seconds": WELCOME_MESSAGE_RETENTION_SECONDS,
        "tracked_messages": {},
    }


def default_r6_drops_config() -> dict:
    return {
        "enabled": False,
        "channel_id": None,
        "role_id": None,
        "initialized": False,
        "seen_campaigns": {},
        "last_checked_at": None,
        "last_api_update": None,
        "last_active_count": 0,
        "last_source": None,
        "last_sent_at": None,
        "last_error": None,
    }


def default_onboarding_survey_config() -> dict:
    return {
        "enabled": False,
        "panel_channel_id": None,
        "panel_message_id": None,
        "panel_title": "신규 멤버 간단 설문 (선택)",
        "panel_description": (
            "서버에 오신 것을 환영합니다!\n"
            "아래 버튼을 눌러 **서버 유입 경로**와 **게임 시작/복귀 시기**를 선택해 주세요.\n\n"
            "- 필수 설문이 아니며, 참여하지 않아도 서버 이용에 제한이 없습니다.\n"
            "- 설문을 제출하거나 **[참여 안 함 / 채널 숨기기]**를 누르면 이 채널은 즉시 비공개 처리됩니다.\n"
            "- 별도로 응답하지 않아도 입장 후 **3일 뒤 자동으로 비공개 처리**됩니다."
        ),
        "retention_seconds": ONBOARDING_SURVEY_RETENTION_SECONDS,
        "pending_access": {},
        "responses": {},
    }


def merge_dict_defaults(target: dict, defaults: dict) -> bool:
    changed = False
    for key, default_value in defaults.items():
        if key not in target:
            if isinstance(default_value, dict):
                target[key] = dict(default_value)
            else:
                target[key] = default_value
            changed = True
            continue

        if isinstance(target[key], dict) and isinstance(default_value, dict):
            if merge_dict_defaults(target[key], default_value):
                changed = True

    return changed


def ticket_number_text(number: int) -> str:
    if number <= 99999:
        return f"{number:05d}"
    return str(number)


def ticket_channel_name(number: int) -> str:
    return f"티켓-{ticket_number_text(number)}"


def sanitize_filename(name: str) -> str:
    safe = re.sub(r"[\\/:*?\"<>|]+", "_", name).strip()
    if not safe:
        return "file"
    return safe[:180]


def codeblock_safe(text: str) -> str:
    return text.replace("```", "`\u200b``")


class ConfigStore:
    def __init__(self, path: str):
        self.path = path
        self.data = self.load()

    def load(self) -> dict:
        if not os.path.exists(self.path):
            return {"guilds": {}}

        with open(self.path, "r", encoding="utf-8") as f:
            return json.load(f)

    def save(self) -> None:
        # 권한 복구 기록이 저장 도중 중단되어도 직전 파일은 보존한다.
        pending = self.path + ".saving"
        with open(pending, "w", encoding="utf-8", opener=lambda path, flags: os.open(path, flags, 0o600)) as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        os.replace(pending, self.path)

    def guild(self, guild_id: int) -> dict:
        gid = str(guild_id)

        if gid not in self.data["guilds"]:
            self.data["guilds"][gid] = {
                "admins": [OWNER_ID],
                "cooldown_seconds": 300,
                "log_enabled": False,
                "log_channel_id": None,
                "role_map": {},
                "allowed_mention_channel_ids": [],
                "wrong_channel_message": "올바르지 않은 채널입니다. {channels}에서 사용해주세요.",
                "punishment_enabled": True,
                "warning_delay_attempts": 1,
                "punishment_attempts": 3,
                "timeout_seconds": 60,
                "admin_bypass": True,
                "ticket": default_ticket_config(),
                "scrim": default_scrim_config(),
                "voice_room": default_voice_room_config(),
                "bot_presence": default_bot_presence_config(),
                "notification": default_notification_config(),
                "smart_notification": default_smart_notification_config(),
                "user_block": default_user_block_config(),
                "booster_role": default_booster_role_config(),
                "welcome": default_welcome_config(),
                "onboarding_survey": default_onboarding_survey_config(),
                "r6_drops": default_r6_drops_config(),
            }
            self.save()

        cfg = self.data["guilds"][gid]
        changed = False

        defaults = {
            "admins": [],
            "cooldown_seconds": 300,
            "log_enabled": False,
            "log_channel_id": None,
            "role_map": {},
            "allowed_mention_channel_ids": [],
            "wrong_channel_message": "올바르지 않은 채널입니다. {channels}에서 사용해주세요.",
            "punishment_enabled": True,
            "warning_delay_attempts": 1,
            "punishment_attempts": 3,
            "timeout_seconds": 60,
            "admin_bypass": True,
            "ticket": default_ticket_config(),
            "scrim": default_scrim_config(),
            "voice_room": default_voice_room_config(),
            "bot_presence": default_bot_presence_config(),
            "notification": default_notification_config(),
            "smart_notification": default_smart_notification_config(),
            "user_block": default_user_block_config(),
            "booster_role": default_booster_role_config(),
            "welcome": default_welcome_config(),
            "onboarding_survey": default_onboarding_survey_config(),
            "r6_drops": default_r6_drops_config(),
        }

        for key, default_value in defaults.items():
            if key not in cfg:
                if isinstance(default_value, dict):
                    cfg[key] = dict(default_value)
                else:
                    cfg[key] = default_value
                changed = True
                continue

            if isinstance(cfg[key], dict) and isinstance(default_value, dict):
                if merge_dict_defaults(cfg[key], default_value):
                    changed = True

        if OWNER_ID not in cfg["admins"]:
            cfg["admins"].insert(0, OWNER_ID)
            changed = True

        if changed:
            self.save()

        return cfg


store = ConfigStore(CONFIG_PATH)


def allowed_guild_id() -> Optional[int]:
    value = os.getenv("ALLOWED_GUILD_ID")
    if not value:
        return None
    return parse_id(value)


def is_admin(guild_id: int, user_id: int) -> bool:
    cfg = store.guild(guild_id)
    return user_id == OWNER_ID or user_id in cfg["admins"]


def role_text(guild: discord.Guild, role_id: int) -> str:
    role = guild.get_role(role_id)
    return role.mention if role else f"`{role_id}` / 역할 없음"


def channel_text(guild: discord.Guild, channel_id: Optional[int]) -> str:
    if not channel_id:
        return "설정 안 됨"
    channel = guild.get_channel(int(channel_id))
    return channel.mention if channel else f"`{channel_id}` / 채널을 찾을 수 없음"


def category_text(guild: discord.Guild, category_id: Optional[int]) -> str:
    if not category_id:
        return "설정 안 됨"
    channel = guild.get_channel(int(category_id))
    if isinstance(channel, discord.CategoryChannel):
        return f"{channel.name} / `{channel.id}`"
    return f"`{category_id}` / 카테고리를 찾을 수 없음"


def get_ticket_cfg(guild_id: int) -> dict:
    cfg = store.guild(guild_id)
    return cfg["ticket"]


def get_ticket_entry(guild_id: int, channel_id: int) -> Optional[dict]:
    ticket_cfg = get_ticket_cfg(guild_id)
    return ticket_cfg["tickets"].get(str(channel_id))


def is_ticket_channel(guild_id: int, channel_id: int) -> bool:
    return get_ticket_entry(guild_id, channel_id) is not None


def get_scrim_cfg(guild_id: int) -> dict:
    cfg = store.guild(guild_id)
    return cfg["scrim"]


def get_scrim_entry(guild_id: int, message_id: int) -> Optional[dict]:
    scrim_cfg = get_scrim_cfg(guild_id)
    return scrim_cfg["active_scrims"].get(str(message_id))


def parse_bool_text(value: str) -> Optional[bool]:
    text = str(value).strip().lower()
    if text in {"1", "true", "on", "yes", "y", "켜기", "켜짐", "활성화"}:
        return True
    if text in {"0", "false", "off", "no", "n", "끄기", "꺼짐", "비활성화"}:
        return False
    return None


def get_scrim_required_players(scrim_cfg: dict) -> int:
    try:
        value = int(scrim_cfg.get("required_players", 10))
    except (TypeError, ValueError):
        value = 10
    return max(1, min(MAX_SCRIM_PLAYERS, value))


def parse_required_players_text(value: str, default_value: int) -> int:
    text_value = str(value).strip()
    if not text_value:
        return get_scrim_required_players({"required_players": default_value})
    parsed = parse_int(text_value)
    if parsed is None:
        raise ValueError("필요 참가자 수는 숫자로만 입력해주세요. 예: `10`")
    if not (1 <= parsed <= MAX_SCRIM_PLAYERS):
        raise ValueError(f"필요 참가자 수는 1~{MAX_SCRIM_PLAYERS}명만 가능합니다.")
    return parsed


def can_manage_scrim(guild_id: int, user: discord.abc.User) -> bool:
    if is_admin(guild_id, user.id):
        return True
    if isinstance(user, discord.Member) and user.guild_permissions.administrator:
        return True
    return False


def parse_scrim_date(value: str) -> tuple[int, int, int]:
    text = str(value).strip()
    current = datetime.now(KST)

    if text in {"오늘", "금일"}:
        target = current
        return target.year, target.month, target.day
    if text in {"내일", "익일"}:
        target = current + timedelta(days=1)
        return target.year, target.month, target.day
    if text in {"모레"}:
        target = current + timedelta(days=2)
        return target.year, target.month, target.day

    match = re.search(r"(\d{4})\s*[-./년]\s*(\d{1,2})\s*[-./월]\s*(\d{1,2})", text)
    if match:
        return int(match.group(1)), int(match.group(2)), int(match.group(3))

    match = re.search(r"(\d{1,2})\s*[-./월]\s*(\d{1,2})", text)
    if match:
        year = current.year
        month = int(match.group(1))
        day = int(match.group(2))
        candidate = datetime(year, month, day, tzinfo=KST)
        if candidate.date() < current.date():
            year += 1
        return year, month, day

    raise ValueError("날짜는 `2026-07-03`, `7월 3일`, `오늘`, `내일` 같은 형식으로 입력해주세요.")



def scrim_time_label(value: str) -> str:
    for option_value, option_label in SCRIM_START_TIME_OPTIONS:
        if option_value == value:
            return option_label

    hour, minute = scrim_time_value_parts(value)
    ampm = "오전" if hour < 12 else "오후"
    hour12 = hour % 12
    if hour12 == 0:
        hour12 = 12
    if minute == 0:
        return f"{ampm} {hour12}시"
    return f"{ampm} {hour12}시 {minute}분"


def scrim_time_value_parts(value: str) -> tuple[int, int]:
    text = str(value).strip()
    match = re.fullmatch(r"(\d{2}):(\d{2})", text)
    if not match:
        raise ValueError("시작 시간은 24시간 기준 `HH:MM` 형식으로 입력해주세요. 예: `22:10`")

    hour = int(match.group(1))
    minute = int(match.group(2))
    if not (0 <= hour <= 23) or not (0 <= minute <= 59):
        raise ValueError("시작 시간은 00:00~23:59 범위만 가능합니다. 예: `22:10`")
    return hour, minute


def parse_scrim_datetime_from_time_value(date_text: str, time_value: str) -> datetime:
    year, month, day = parse_scrim_date(date_text)
    hour, minute = scrim_time_value_parts(time_value)
    try:
        start_at = datetime(year, month, day, hour, minute, tzinfo=KST)
    except ValueError as exc:
        raise ValueError(f"날짜 또는 시간이 올바르지 않습니다: {exc}") from exc

    if start_at <= datetime.now(KST):
        raise ValueError("내전 시작 시간은 현재보다 이후여야 합니다. 새벽 시간은 날짜를 다음 날로 입력해야 할 수 있습니다.")

    return start_at


def scrim_date_value_from_offset(offset_days: int) -> str:
    target = datetime.now(KST).date() + timedelta(days=offset_days)
    return target.isoformat()


def scrim_date_label_from_value(value: str) -> str:
    year, month, day = parse_scrim_date(value)
    target = datetime(year, month, day, tzinfo=KST).date()
    today = datetime.now(KST).date()
    weekdays = ["월요일", "화요일", "수요일", "목요일", "금요일", "토요일", "일요일"]
    label = f"{target.month}월 {target.day}일 {weekdays[target.weekday()]}"
    if target == today:
        label += " (오늘)"
    elif target == today + timedelta(days=1):
        label += " (내일)"
    return label


def build_scrim_date_options(page: int) -> list[discord.SelectOption]:
    start_offset = max(0, page) * 25
    options = []
    for offset in range(start_offset, start_offset + 25):
        value = scrim_date_value_from_offset(offset)
        options.append(
            discord.SelectOption(
                label=scrim_date_label_from_value(value),
                value=value,
                description=value,
            )
        )
    return options


def parse_scrim_time(value: str) -> tuple[int, int]:
    text = str(value).strip().lower()
    is_pm = any(word in text for word in ["오후", "저녁", "밤", "pm", "p.m"])
    is_am = any(word in text for word in ["오전", "새벽", "am", "a.m"])

    match = re.search(r"(\d{1,2})\s*[:시]\s*(\d{1,2})?", text)
    if not match:
        raise ValueError("시간/진행 방식 안에 알림 기준으로 쓸 시간을 포함해주세요. 예: `21:00`, `오후 9시부터`, `오후 10시부터 3판 정도`")

    hour = int(match.group(1))
    minute = int(match.group(2) or 0)

    if not (0 <= hour <= 24) or not (0 <= minute <= 59):
        raise ValueError("시간 범위가 올바르지 않습니다.")

    if hour == 24:
        if minute != 0:
            raise ValueError("24시는 24:00만 가능합니다.")
        hour = 0

    if is_pm and hour < 12:
        hour += 12
    elif is_am and hour == 12:
        hour = 0
    elif not is_pm and not is_am and 1 <= hour <= 11:
        hour += 12

    return hour, minute


def parse_scrim_datetime(date_text: str, time_text: str) -> datetime:
    year, month, day = parse_scrim_date(date_text)
    hour, minute = parse_scrim_time(time_text)
    try:
        start_at = datetime(year, month, day, hour, minute, tzinfo=KST)
    except ValueError as exc:
        raise ValueError(f"날짜 또는 시간이 올바르지 않습니다: {exc}") from exc

    if start_at <= datetime.now(KST):
        raise ValueError("내전 시작 시간은 현재보다 이후여야 합니다.")

    return start_at


def scrim_datetime_parts(start_ts: int) -> dict:
    start_at = datetime.fromtimestamp(int(start_ts), KST)
    weekdays = ["월요일", "화요일", "수요일", "목요일", "금요일", "토요일", "일요일"]
    ampm = "오전" if start_at.hour < 12 else "오후"
    hour12 = start_at.hour % 12
    if hour12 == 0:
        hour12 = 12
    if start_at.minute == 0:
        time_text = f"{hour12}시"
    else:
        time_text = f"{hour12}시 {start_at.minute}분"

    return {
        "date": f"{start_at.month}월 {start_at.day}일",
        "weekday": weekdays[start_at.weekday()],
        "ampm": ampm,
        "time": time_text,
        "datetime": f"{start_at.month}월 {start_at.day}일 {weekdays[start_at.weekday()]} {ampm} {time_text}",
        "timestamp": f"<t:{int(start_ts)}:F>",
        "relative": f"<t:{int(start_ts)}:R>",
    }


class SafeTemplateDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def scrim_panel_message_link(guild_id: int, scrim_cfg: dict) -> str:
    channel_id = scrim_cfg.get("panel_channel_id")
    message_id = scrim_cfg.get("panel_message_id")
    if channel_id and message_id:
        return f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"
    return "설정된 내전 생성 메시지"


def scrim_template_values(guild: discord.Guild, scrim: dict, scrim_cfg: dict) -> dict:
    parts = scrim_datetime_parts(int(scrim["start_ts"] or scrim["created"]))
    if not scrim["start_ts"]:
        parts.update(date="",weekday="",time="",ampm="",datetime="모이면 바로 시작",timestamp="마감 없음",relative="")
    rules_channel_id = scrim_cfg.get("rules_channel_id")
    rules_channel = f"<#{rules_channel_id}>" if rules_channel_id else "내전 규칙 채널"
    host_id = int(scrim["owner_id"])
    start_text = str(scrim.get("time_text", "")).strip()
    duration_text = str(scrim.get("duration_text", "미정")).strip()
    if not start_text:
        start_text = f"{parts['ampm']} {parts['time']}부터"

    required_players = int(scrim.get("required_players", get_scrim_required_players(scrim_cfg)))
    values = {
        **parts,
        "time_text": start_text,
        "start_text": start_text,
        "duration": duration_text,
        "time_plan": f"{start_text} / {duration_text}" if duration_text else start_text,
        "rules_channel": rules_channel,
        "host": f"<@{host_id}>",
        "host_id": str(host_id),
        "players_count": str(len(scrim.get("players", []))),
        "required_players": str(required_players),
        "max_players": str(get_scrim_player_limit(scrim)),
        "waitlist_count": str(len(scrim.get("waitlist", []))),
        "spectators_count": str(len(scrim.get("spectators", []))),
        "panel_message_link": scrim_panel_message_link(guild.id, scrim_cfg),
        "status": str(scrim.get("status", "open")),
    }
    return values


def format_scrim_template(template: str, guild: discord.Guild, scrim: dict, scrim_cfg: dict) -> str:
    values = SafeTemplateDict(scrim_template_values(guild, scrim, scrim_cfg))
    try:
        return str(template).format_map(values)
    except (ValueError, IndexError):
        return str(template)


def format_user_list(user_ids: list[int], empty_text: str = "없음", numbered: bool = True) -> str:
    if not user_ids:
        return empty_text

    lines = []
    for index, user_id in enumerate(user_ids, start=1):
        if numbered:
            lines.append(f"{index}. <@{user_id}>")
        else:
            lines.append(f"<@{user_id}>")
    return clamp_text("\n".join(lines))


def unique_scrim_user_ids(scrim: dict) -> list[int]:
    result = []
    for key in ["players", "waitlist", "spectators"]:
        for user_id in scrim.get(key, []):
            user_id = int(user_id)
            if user_id not in result:
                result.append(user_id)
    return result


def build_scrim_user_mentions(scrim: dict) -> str:
    mentions = [f"<@{user_id}>" for user_id in unique_scrim_user_ids(scrim)]
    if not mentions:
        return ""
    return clamp_text(" ".join(mentions), 1800)


def scrim_start_mode(scrim: dict) -> str:
    return str(scrim.get("start_mode", "scheduled"))


def scrim_is_waiting_for_full(scrim: dict) -> bool:
    return scrim_start_mode(scrim) == "when_full" and scrim.get("status") == "open"


def get_scrim_player_limit(scrim: dict) -> int:
    try:
        value = int(scrim.get("required_players", MAX_SCRIM_PLAYERS))
    except (TypeError, ValueError):
        value = MAX_SCRIM_PLAYERS
    return max(1, min(MAX_SCRIM_PLAYERS, value))


def scrim_has_required_players(scrim: dict) -> bool:
    return len(scrim.get("players", [])) >= get_scrim_player_limit(scrim)


def should_start_scrim_now(scrim: dict) -> bool:
    return scrim_is_waiting_for_full(scrim) and scrim_has_required_players(scrim)


def remove_user_from_scrim_lists(scrim: dict, user_id: int) -> None:
    for key in ["players", "waitlist", "spectators"]:
        scrim[key] = [int(value) for value in scrim.get(key, []) if int(value) != int(user_id)]


def promote_waitlist_if_possible(scrim: dict) -> Optional[int]:
    if len(scrim.get("players", [])) >= get_scrim_player_limit(scrim):
        return None
    waitlist = scrim.get("waitlist", [])
    if not waitlist:
        return None
    promoted = int(waitlist.pop(0))
    scrim.setdefault("players", []).append(promoted)
    return promoted


def promote_waitlist_until_required(scrim: dict) -> list[int]:
    required_players = get_scrim_player_limit(scrim)
    players = [int(value) for value in scrim.get("players", [])]
    waitlist = [int(value) for value in scrim.get("waitlist", [])]
    promoted: list[int] = []

    while len(players) < required_players and waitlist:
        promoted_user_id = int(waitlist.pop(0))
        if promoted_user_id in players:
            continue
        players.append(promoted_user_id)
        promoted.append(promoted_user_id)

    scrim["players"] = players
    scrim["waitlist"] = waitlist
    return promoted


def build_scrim_recruit_embed(guild: discord.Guild, scrim: dict) -> discord.Embed:
    scrim_cfg = get_scrim_cfg(guild.id)
    status = scrim.get("status", "open")
    color = discord.Color.green()
    if status == "canceled":
        color = discord.Color.red()
    elif status == "finished":
        color = discord.Color.dark_grey()
    elif status == "started":
        color = discord.Color.orange()
    elif scrim.get("reminder_sent"):
        color = discord.Color.orange()

    embed = make_embed(
        str(scrim_cfg.get("recruit_title", "내전 모집")),
        format_scrim_template(str(scrim_cfg.get("recruit_description_template", "")), guild, scrim, scrim_cfg),
        color,
    )
    required_players = int(scrim.get("required_players", get_scrim_required_players(scrim_cfg)))
    embed.add_field(name="개설자", value=f"<@{scrim['owner_id']}>", inline=True)
    if scrim_start_mode(scrim) == "when_full":
        embed.add_field(name="시작 방식", value=f"참가자 `{required_players}`명 모집 완료 즉시", inline=True)
    else:
        embed.add_field(name="시작 기준", value=f"<t:{int(scrim['start_ts'])}:F>\n<t:{int(scrim['start_ts'])}:R>", inline=True)
    embed.add_field(name="선택한 시작 시간", value=clamp_text(str(scrim.get("time_text", "미정")), 1024), inline=True)
    embed.add_field(name="진행 방식 / 예상 시간", value=clamp_text(str(scrim.get("duration_text", "미정")), 1024), inline=True)
    embed.add_field(name="필요 참가자", value=f"`{required_players}`명", inline=True)
    player_limit = get_scrim_player_limit(scrim)
    embed.add_field(
        name=f"참가자 {len(scrim.get('players', []))}/{player_limit}",
        value=format_user_list([int(value) for value in scrim.get("players", [])]),
        inline=False,
    )
    embed.add_field(
        name=f"대기자 {len(scrim.get('waitlist', []))}명",
        value=format_user_list([int(value) for value in scrim.get("waitlist", [])]),
        inline=False,
    )
    embed.add_field(
        name=f"관전자 {len(scrim.get('spectators', []))}명",
        value=format_user_list([int(value) for value in scrim.get("spectators", [])], numbered=False),
        inline=False,
    )

    footer_text = format_scrim_template(str(scrim_cfg.get("recruit_footer_template", "")), guild, scrim, scrim_cfg).strip()
    if footer_text:
        embed.add_field(name="안내", value=clamp_text(footer_text), inline=False)

    if status == "canceled":
        embed.set_footer(text="취소된 내전입니다.")
    elif status == "finished":
        embed.set_footer(text="종료된 내전입니다.")
    elif status == "started":
        embed.set_footer(text="진행 중인 내전입니다. 개설자 또는 관리자는 내전 관리에서 종료해 주세요.")
    elif scrim.get("reminder_sent"):
        embed.set_footer(text="시작 전 알림이 발송된 내전입니다.")
    else:
        embed.set_footer(text="모집이 잠겼습니다." if scrim.get("locked") else "버튼을 눌러 참가 / 대기 / 관전 상태를 변경할 수 있습니다.")
    return embed


def build_scrim_panel_message_embed(scrim_cfg: dict) -> discord.Embed:
    return discord.Embed(
        title=str(scrim_cfg.get("panel_title", "내전 모집 열기")),
        description=str(scrim_cfg.get("panel_description", "내전을 열고 싶다면 아래 버튼을 눌러주세요.")),
        color=discord.Color.green(),
    )


def build_scrim_reminder_embed(guild: discord.Guild, scrim: dict) -> discord.Embed:
    scrim_cfg = get_scrim_cfg(guild.id)
    embed = make_embed(
        str(scrim_cfg.get("reminder_title", "내전 시작 전 알림")),
        format_scrim_template(str(scrim_cfg.get("reminder_description_template", "")), guild, scrim, scrim_cfg),
        discord.Color.orange(),
    )
    player_limit = get_scrim_player_limit(scrim)
    embed.add_field(name=f"참가자 {len(scrim.get('players', []))}/{player_limit}", value=format_user_list([int(value) for value in scrim.get("players", [])]), inline=False)
    embed.add_field(name=f"대기자 {len(scrim.get('waitlist', []))}명", value=format_user_list([int(value) for value in scrim.get("waitlist", [])]), inline=False)
    embed.add_field(name=f"관전자 {len(scrim.get('spectators', []))}명", value=format_user_list([int(value) for value in scrim.get("spectators", [])], numbered=False), inline=False)
    return embed


def build_scrim_cancel_embed(guild: discord.Guild, scrim: dict, reason: str) -> discord.Embed:
    scrim_cfg = get_scrim_cfg(guild.id)
    embed = make_embed(
        str(scrim_cfg.get("cancel_title", "내전 취소 알림")),
        format_scrim_template(str(scrim_cfg.get("cancel_description_template", "")), guild, scrim, scrim_cfg),
        discord.Color.red(),
    )
    embed.add_field(name="취소 사유", value=clamp_text(reason), inline=False)
    embed.add_field(name="개설자", value=f"<@{scrim['owner_id']}>", inline=True)
    if scrim_start_mode(scrim) == "when_full":
        embed.add_field(name="시작 방식", value=clamp_text(str(scrim.get("time_text", "인원 충족 시 조기 시작"))), inline=True)
        if scrim["start_ts"]:
            embed.add_field(name="마감/예약 시간", value=f"<t:{int(scrim['start_ts'])}:F>", inline=True)
    else:
        embed.add_field(name="시작 기준", value=f"<t:{int(scrim['start_ts'])}:F>", inline=True)
    return embed


def build_scrim_start_embed(guild: discord.Guild, scrim: dict) -> discord.Embed:
    scrim_cfg = get_scrim_cfg(guild.id)
    required_players = int(scrim.get("required_players", get_scrim_required_players(scrim_cfg)))
    rules_channel_id = scrim_cfg.get("rules_channel_id")
    rules_line = ""
    if rules_channel_id:
        rules_line = f"\n\n**내전에 참여하기 전에 꼭 <#{rules_channel_id}>을 꼭 읽어주세요.**"

    if scrim.get("manual"):
        description = f"개설자 또는 관리자가 현재 인원으로 내전을 시작했습니다.{rules_line}"
    elif scrim_start_mode(scrim) == "when_full" and scrim_has_required_players(scrim):
        description = f"내전 시작에 성공했습니다. 필요 참가자 {required_players}명이 모두 모였습니다.{rules_line}"
    else:
        description = f"내전 시작에 성공했습니다. 예약된 시작 시간이 되었습니다.{rules_line}"

    embed = make_embed(
        "내전 시작",
        description,
        discord.Color.orange(),
    )
    player_limit = get_scrim_player_limit(scrim)
    embed.add_field(name=f"참가자 {len(scrim.get('players', []))}/{player_limit}", value=format_user_list([int(value) for value in scrim.get("players", [])]), inline=False)
    embed.add_field(name=f"대기자 {len(scrim.get('waitlist', []))}명", value=format_user_list([int(value) for value in scrim.get("waitlist", [])]), inline=False)
    embed.add_field(name=f"관전자 {len(scrim.get('spectators', []))}명", value=format_user_list([int(value) for value in scrim.get("spectators", [])], numbered=False), inline=False)

    promoted_user_ids = [int(value) for value in scrim.get("start_promoted_user_ids", [])]
    if promoted_user_ids:
        embed.add_field(
            name="시작 전 자동 참가 전환",
            value=format_user_list(promoted_user_ids),
            inline=False,
        )
    return embed


def build_scrim_finish_embed(guild: discord.Guild, scrim: dict) -> discord.Embed:
    scrim_cfg = get_scrim_cfg(guild.id)
    return make_embed(
        str(scrim_cfg.get("finish_title", "내전 종료")),
        format_scrim_template(str(scrim_cfg.get("finish_description_template", "내전이 종료되었습니다. 모두 수고하셨습니다!")), guild, scrim, scrim_cfg),
        discord.Color.dark_grey(),
    )


def build_scrim_settings_embed(guild: discord.Guild) -> discord.Embed:
    scrim_cfg = get_scrim_cfg(guild.id)
    active_count = sum(1 for item in scrim_cfg["active_scrims"].values() if item.get("status") == "open")
    started_count = sum(1 for item in scrim_cfg["active_scrims"].values() if item.get("status") == "started")
    canceled_count = sum(1 for item in scrim_cfg["active_scrims"].values() if item.get("status") == "canceled")
    finished_count = sum(1 for item in scrim_cfg["active_scrims"].values() if item.get("status") == "finished")
    alert_role_id = scrim_cfg.get("alert_role_id")
    rules_channel_id = scrim_cfg.get("rules_channel_id")

    embed = make_embed("내전 관리", "내전 생성 패널, 모집 공지, 시작 전 알림 설정을 관리합니다.")
    embed.add_field(name="생성 패널 채널", value=channel_text(guild, scrim_cfg.get("panel_channel_id")), inline=True)
    embed.add_field(name="모집 공지 채널", value=channel_text(guild, scrim_cfg.get("announce_channel_id")), inline=True)
    embed.add_field(name="알림 역할", value=role_text(guild, int(alert_role_id)) if alert_role_id else "설정 안 됨", inline=True)
    embed.add_field(name="규칙 채널", value=channel_text(guild, int(rules_channel_id)) if rules_channel_id else "설정 안 됨", inline=True)
    embed.add_field(name="개설 쿨타임", value=f"`{int(scrim_cfg.get('create_cooldown_seconds', 300))}`초", inline=True)
    embed.add_field(name="시작 전 알림", value=f"시작 `{int(scrim_cfg.get('pre_notice_minutes', 5))}`분 전", inline=True)
    embed.add_field(name="기본 필요 참가자", value=f"`{get_scrim_required_players(scrim_cfg)}`명", inline=True)
    embed.add_field(name="유저 필요인원 변경", value="허용" if scrim_cfg.get("allow_user_required_players") else "관리자만", inline=True)
    embed.add_field(
        name="인원 부족 시",
        value="대기자 승격 후 개설자에게 연장·시작·취소 확인",
        inline=True,
    )
    lim = flow.numbers(guild)
    embed.add_field(name="유지 / 연장 / 응답 / 위임", value=f"{lim['hours']}시간 / {lim['extra']}시간 / {lim['answer']}분 / {lim['accept']}분",inline=False)
    embed.add_field(name="음성방 · 위임 안내", value=" ".join(f"<#{cid}>" for cid in [*flow.rooms(guild),scrim_cfg.get("chat_id",flow.CHAT)]),inline=False)
    embed.add_field(name="진행 중 내전", value=f"모집중 `{active_count}`개 / 진행중 `{started_count}`개 / 취소됨 `{canceled_count}`개 / 종료됨 `{finished_count}`개", inline=False)
    embed.add_field(
        name="생성 패널 문구",
        value=clamp_text(
            f"제목: **{scrim_cfg.get('panel_title')}**\n"
            f"버튼: `{scrim_cfg.get('panel_button_label')}`\n"
            f"내용:\n{scrim_cfg.get('panel_description')}"
        ),
        inline=False,
    )
    embed.add_field(
        name="모집 공지 문구",
        value=clamp_text(
            f"제목: **{scrim_cfg.get('recruit_title')}**\n"
            f"본문:\n{scrim_cfg.get('recruit_description_template')}\n\n"
            f"하단:\n{scrim_cfg.get('recruit_footer_template')}"
        ),
        inline=False,
    )
    embed.add_field(
        name="알림/취소/종료 문구",
        value=clamp_text(
            f"시작 전 알림 제목: **{scrim_cfg.get('reminder_title')}**\n"
            f"시작 전 알림 본문:\n{scrim_cfg.get('reminder_description_template')}\n\n"
            f"취소 제목: **{scrim_cfg.get('cancel_title')}**\n"
            f"취소 본문:\n{scrim_cfg.get('cancel_description_template')}\n\n"
            f"종료 제목: **{scrim_cfg.get('finish_title')}**\n"
            f"종료 본문:\n{scrim_cfg.get('finish_description_template')}"
        ),
        inline=False,
    )
    embed.add_field(name="개설자 주의사항", value=clamp_text(str(scrim_cfg.get("creator_notice", "")) or "설정 안 됨"), inline=False)
    embed.set_footer(text="시작 시간은 24시간 기준 HH:MM 형식으로 직접 입력합니다. 예: 22:10")
    return embed


NOTIFICATION_WEEKDAY_LABELS = ["월", "화", "수", "목", "금", "토", "일"]


def default_notification_user_settings() -> dict:
    return {
        "mode": "always",
        "start_time": "18:00",
        "end_time": "02:00",
        "weekdays": list(range(7)),
        "hour_grid": None,
        "paused": False,
        "snooze_until": None,
    }


def empty_notification_hour_grid(enabled: bool = False) -> list[list[bool]]:
    return [[bool(enabled) for _ in range(24)] for _ in range(7)]


def normalize_notification_hour_grid(value: object) -> Optional[list[list[bool]]]:
    if not isinstance(value, list) or len(value) != 7:
        return None

    result: list[list[bool]] = []
    for day in value:
        if not isinstance(day, list) or len(day) != 24:
            return None
        result.append([bool(cell) for cell in day])
    return result


def notification_hour_is_in_legacy_range(hour: int, start: int, end: int) -> bool:
    minute = int(hour) * 60
    if start == end:
        return True
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end


def notification_hour_grid_from_settings(settings: dict) -> list[list[bool]]:
    stored = normalize_notification_hour_grid(settings.get("hour_grid"))
    if stored is not None:
        return stored

    mode = str(settings.get("mode", "always"))
    if mode == "always":
        return empty_notification_hour_grid(True)

    try:
        start = notification_minutes(str(settings.get("start_time", "18:00")))
        end = notification_minutes(str(settings.get("end_time", "02:00")))
    except ValueError:
        return empty_notification_hour_grid(True)

    grid = empty_notification_hour_grid(False)
    if mode == "basic":
        for weekday in range(7):
            for hour in range(24):
                grid[weekday][hour] = notification_hour_is_in_legacy_range(hour, start, end)
        return grid

    if mode != "advanced":
        return empty_notification_hour_grid(True)

    weekdays: list[int] = []
    for value in settings.get("weekdays", []):
        try:
            weekday = int(value)
        except (TypeError, ValueError):
            continue
        if 0 <= weekday <= 6 and weekday not in weekdays:
            weekdays.append(weekday)

    for weekday in weekdays:
        if start == end:
            grid[weekday] = [True] * 24
            continue
        if start < end:
            for hour in range(24):
                minute = hour * 60
                if start <= minute < end:
                    grid[weekday][hour] = True
            continue
        for hour in range(24):
            if hour * 60 >= start:
                grid[weekday][hour] = True
        next_weekday = (weekday + 1) % 7
        for hour in range(24):
            if hour * 60 < end:
                grid[next_weekday][hour] = True
    return grid


def notification_hour_label(hour: int) -> str:
    hour = int(hour) % 24
    period = "오전" if hour < 12 else "오후"
    display_hour = hour % 12
    if display_hour == 0:
        display_hour = 12
    return f"{period} {display_hour}시"


def notification_clock_emoji(hour: int) -> str:
    emojis = ["🕛", "🕐", "🕑", "🕒", "🕓", "🕔", "🕕", "🕖", "🕗", "🕘", "🕙", "🕚"]
    return emojis[int(hour) % 12]


def notification_grid_enabled_count(grid: list[list[bool]]) -> int:
    return sum(1 for day in grid for cell in day if cell)


def build_notification_schedule_embed(
    guild: discord.Guild,
    user_id: int,
    title: str,
    description: str,
    grid: list[list[bool]],
    editing_day: Optional[int] = None,
) -> discord.Embed:
    embed = make_embed(title, description, discord.Color.blurple())
    enabled_count = notification_grid_enabled_count(grid)
    embed.add_field(
        name="시간표 상태",
        value=f"🟩 수신 허용 · ⬜ 수신 안 함\n현재 주간 `{enabled_count}/168`시간 허용",
        inline=False,
    )
    if editing_day is not None:
        day_count = sum(1 for value in grid[int(editing_day)] if value)
        embed.add_field(
            name="현재 편집",
            value=f"**{NOTIFICATION_WEEKDAY_LABELS[int(editing_day)]}요일** · `{day_count}/24`시간 허용",
            inline=False,
        )
    embed.set_footer(text="시간표는 회색=수신 안 함, 초록색=수신 허용입니다. 시간은 한국 시간(KST) 기준입니다.")
    return embed


def build_notification_schedule_table_file(grid: list[list[bool]]) -> Optional[discord.File]:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return None

    width = 780
    label_width = 165
    header_height = 58
    row_height = 42
    cell_width = (width - label_width - 24) // 7
    height = header_height + row_height * 24 + 24
    image = Image.new("RGB", (width, height), (30, 31, 34))
    draw = ImageDraw.Draw(image)

    font_path = find_booster_preview_font_path()
    try:
        if font_path:
            header_font = ImageFont.truetype(font_path, 22)
            time_font = ImageFont.truetype(font_path, 18)
            cell_font = ImageFont.truetype(font_path, 18)
        else:
            header_font = ImageFont.load_default()
            time_font = ImageFont.load_default()
            cell_font = ImageFont.load_default()
    except (OSError, ValueError):
        header_font = ImageFont.load_default()
        time_font = ImageFont.load_default()
        cell_font = ImageFont.load_default()

    on_color = (35, 165, 90)
    off_color = (78, 80, 88)
    grid_color = (104, 106, 116)
    text_color = (242, 243, 245)

    x0 = label_width
    for weekday, label in enumerate(NOTIFICATION_WEEKDAY_LABELS):
        left = x0 + weekday * cell_width
        right = left + cell_width - 4
        draw.rounded_rectangle((left + 2, 10, right, header_height - 8), radius=8, fill=(43, 45, 49))
        text = f"{label}요일"
        box = draw.textbbox((0, 0), text, font=header_font)
        tx = left + (cell_width - (box[2] - box[0])) / 2
        draw.text((tx, 17), text, font=header_font, fill=text_color)

    for hour in range(24):
        top = header_height + hour * row_height
        bottom = top + row_height - 4
        draw.text((12, top + 9), notification_hour_label(hour), font=time_font, fill=text_color)
        for weekday in range(7):
            left = x0 + weekday * cell_width
            right = left + cell_width - 4
            fill = on_color if grid[weekday][hour] else off_color
            draw.rounded_rectangle((left + 2, top + 3, right, bottom), radius=7, fill=fill, outline=grid_color)
            marker = "ON" if grid[weekday][hour] else "—"
            box = draw.textbbox((0, 0), marker, font=cell_font)
            tx = left + (cell_width - (box[2] - box[0])) / 2
            draw.text((tx, top + 9), marker, font=cell_font, fill=text_color)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    buffer.seek(0)
    return discord.File(buffer, filename="notification_schedule.png")


def build_notification_schedule_circle_file(grid: list[list[bool]]) -> Optional[discord.File]:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return None

    width = 1120
    height = 650
    image = Image.new("RGB", (width, height), (30, 31, 34))
    draw = ImageDraw.Draw(image)

    font_path = find_booster_preview_font_path()
    try:
        if font_path:
            day_font = ImageFont.truetype(font_path, 25)
            hour_font = ImageFont.truetype(font_path, 13)
            legend_font = ImageFont.truetype(font_path, 18)
        else:
            day_font = ImageFont.load_default()
            hour_font = ImageFont.load_default()
            legend_font = ImageFont.load_default()
    except (OSError, ValueError):
        day_font = ImageFont.load_default()
        hour_font = ImageFont.load_default()
        legend_font = ImageFont.load_default()

    on_color = (35, 165, 90)
    off_color = (78, 80, 88)
    line_color = (92, 94, 102)
    outer_line_color = (118, 120, 128)
    text_color = (242, 243, 245)
    subtext_color = (168, 170, 178)

    radius = 106
    top_y = 174
    bottom_y = 458
    top_x = [145, 420, 695, 970]
    bottom_x = [285, 560, 835]
    centers = [(x, top_y) for x in top_x] + [(x, bottom_y) for x in bottom_x]

    import math

    for weekday, (cx, cy) in enumerate(centers):
        day_text = f"{NOTIFICATION_WEEKDAY_LABELS[weekday]}요일"
        box = draw.textbbox((0, 0), day_text, font=day_font)
        draw.text(
            (cx - (box[2] - box[0]) / 2, cy - radius - 42),
            day_text,
            font=day_font,
            fill=text_color,
        )

        bbox = (cx - radius, cy - radius, cx + radius, cy + radius)
        for hour in range(24):
            start_angle = -90 + hour * 15
            end_angle = start_angle + 15
            fill = on_color if grid[weekday][hour] else off_color
            draw.pieslice(
                bbox,
                start=start_angle,
                end=end_angle,
                fill=fill,
                outline=line_color,
                width=1,
            )

        draw.ellipse(bbox, outline=outer_line_color, width=1)

        hour_marks = [
            (0, "오전 12", 0, 12),
            (6, "오전 6", -4, 0),
            (12, "오후 12", 0, -16),
            (18, "오후 6", 4, 0),
        ]
        for hour, label, offset_x, offset_y in hour_marks:
            angle = math.radians(-90 + hour * 15)
            label_radius = radius - 24
            tx = cx + math.cos(angle) * label_radius + offset_x
            ty = cy + math.sin(angle) * label_radius + offset_y
            box = draw.textbbox((0, 0), label, font=hour_font)
            draw.text(
                (tx - (box[2] - box[0]) / 2, ty - (box[3] - box[1]) / 2),
                label,
                font=hour_font,
                fill=subtext_color,
            )

    legend_y = height - 35
    draw.rounded_rectangle((390, legend_y - 8, 418, legend_y + 20), radius=5, fill=on_color)
    draw.text((428, legend_y - 5), "수신 허용", font=legend_font, fill=text_color)
    draw.rounded_rectangle((555, legend_y - 8, 583, legend_y + 20), radius=5, fill=off_color)
    draw.text((593, legend_y - 5), "수신 안 함", font=legend_font, fill=text_color)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    buffer.seek(0)
    return discord.File(buffer, filename="notification_schedule.png")


def build_notification_schedule_file(
    grid: list[list[bool]],
    view_mode: str = "circle",
) -> Optional[discord.File]:
    if str(view_mode) == "table":
        return build_notification_schedule_table_file(grid)
    return build_notification_schedule_circle_file(grid)


def notification_schedule_attachments(
    grid: list[list[bool]],
    view_mode: str = "circle",
) -> list[discord.File]:
    schedule_file = build_notification_schedule_file(grid, view_mode)
    return [schedule_file] if schedule_file is not None else []


def get_notification_cfg(guild_id: int) -> dict:
    return store.guild(guild_id)["notification"]


SMART_PRESENCE_LABELS = {
    "online": "온라인",
    "idle": "자리비움",
    "dnd": "방해 금지",
    "offline": "오프라인",
}
SMART_GAME_LABELS = {
    "all": "제한 없음 (기존 설정 유지)",
    "running": "레식 실행 중일 때만 수신",
    "stopped": "레식 미실행 중일 때만 수신",
}
SMART_VOICE_LABELS = {
    "all": "제한 없음 (기존 설정 유지)",
    "exclude": "레좋 통화방 참여 중 수신 제외",
    "solo": "혼자 있으면 수신 허용 (2명 이상 제외)",
}
SMART_INTERVAL_OPTIONS = (0, 5, 10, 30)


def default_smart_notification_user_settings() -> dict:
    return {
        "statuses": [],
        "game": None,
        "voice": None,
        "interval_minutes": None,
        "last_received": {},
    }


def member_has_recruit_notification_role(guild: discord.Guild, member: discord.Member) -> bool:
    mappings = store.guild(guild.id).get("role_map", {})
    receiving_role_ids: set[int] = set()
    for mapping in mappings.values():
        try:
            role_id = int(mapping.get("target_role_id", 0))
        except (TypeError, ValueError, AttributeError):
            continue
        if guild.get_role(role_id) is not None:
            receiving_role_ids.add(role_id)

    return any(role.id in receiving_role_ids for role in member.roles)


async def check_member_recruit_notification_role(interaction: discord.Interaction) -> bool:
    if not interaction.guild:
        return False
    member = interaction.user if isinstance(interaction.user, discord.Member) else await resolve_member(interaction.guild, interaction.user.id)
    if member is not None and member_has_recruit_notification_role(interaction.guild, member):
        return True

    embed = make_embed(
        "알림을 받을 역할이 없습니다",
        "현재 알림을 받을 수 있는 역할을 하나도 가지고 있지 않습니다.\n"
        "<id:customize>에서 목록을 맨 아래로 내린 후 **받고 싶은 구인 알림들**을 클릭해 선택해주세요.",
        discord.Color.orange(),
    )
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    return False

def get_smart_notification_cfg(guild_id: int) -> dict:
    return store.guild(guild_id)["smart_notification"]


def get_smart_notification_user_settings(guild_id: int, user_id: int, create: bool = False) -> dict:
    cfg = get_smart_notification_cfg(guild_id)
    settings_by_user = cfg.setdefault("user_settings", {})
    key = str(user_id)
    settings = settings_by_user.get(key)
    if settings is None:
        settings = default_smart_notification_user_settings()
        if create:
            settings_by_user[key] = settings
            store.save()
    elif merge_dict_defaults(settings, default_smart_notification_user_settings()):
        store.save()
    return settings


def smart_notification_game_running(member: discord.Member) -> bool:
    for activity in getattr(member, "activities", ()) or ():
        if getattr(activity, "type", None) != discord.ActivityType.playing:
            continue
        name = str(getattr(activity, "name", "") or "").lower()
        if re.search(r"rainbow\s*six.*siege|r6\s*siege|레인보우\s*식스.*시즈", name):
            return True
    return False


def smart_notification_allows(guild: discord.Guild, member: discord.Member, settings: dict) -> tuple[bool, str]:
    statuses = {str(value) for value in settings.get("statuses", [])}
    status = str(getattr(member.status, "value", member.status)).lower()
    if status not in SMART_PRESENCE_LABELS:
        status = "offline"
    if statuses and status not in statuses:
        return False, "접속 상태"

    game = str(settings.get("game", "all"))
    if game in {"running", "stopped"}:
        is_running = smart_notification_game_running(member)
        if (game == "running" and not is_running) or (game == "stopped" and is_running):
            return False, "레식 실행 상태"

    voice = str(settings.get("voice", "all"))
    channel = member.voice.channel if member.voice else None
    if isinstance(channel, discord.VoiceChannel) and is_managed_voice_room(guild.id, channel.id):
        if voice == "exclude":
            return False, "레좋 통화방 참여"
        if voice == "solo" and len([m for m in channel.members if not m.bot]) >= 2:
            return False, "레좋 통화방 2명 이상"
    return True, ""


def smart_notification_same_room(guild: discord.Guild, caller: Optional[discord.Member], receiver: discord.Member) -> bool:
    if not caller or not caller.voice or not receiver.voice:
        return False
    caller_channel = caller.voice.channel
    receiver_channel = receiver.voice.channel
    return (
        isinstance(caller_channel, discord.VoiceChannel)
        and caller_channel.id == getattr(receiver_channel, "id", None)
        and is_managed_voice_room(guild.id, caller_channel.id)
    )


def smart_notification_interval_allows(settings: dict, trigger_ids: set[int], now: int) -> set[int]:
    minutes = int(settings.get("interval_minutes") or 0)
    if minutes not in SMART_INTERVAL_OPTIONS or minutes == 0:
        return set(trigger_ids)
    last_received = settings.get("last_received", {})
    return {
        trigger_id for trigger_id in trigger_ids
        if now - int(last_received.get(str(trigger_id), 0)) >= minutes * 60
    }


def record_smart_notification_receipts(guild_id: int, received_types: dict[int, set[int]], sent_user_ids: list[int]) -> None:
    changed = False
    timestamp = now_ts()
    for user_id in set(sent_user_ids):
        trigger_ids = received_types.get(user_id, set())
        if not trigger_ids:
            continue
        settings = get_smart_notification_user_settings(guild_id, user_id)
        if int(settings.get("interval_minutes") or 0) == 0:
            continue
        settings = get_smart_notification_user_settings(guild_id, user_id, create=True)
        last_received = settings.setdefault("last_received", {})
        for trigger_id in trigger_ids:
            last_received[str(trigger_id)] = timestamp
            changed = True
    if changed:
        store.save()


def build_smart_notification_user_embed(guild: discord.Guild, user_id: int) -> discord.Embed:
    settings = get_smart_notification_user_settings(guild.id, user_id)
    statuses = settings.get("statuses", [])
    status_text = " · ".join(SMART_PRESENCE_LABELS[value] for value in SMART_PRESENCE_LABELS if value in statuses)
    embed = make_embed(
        "🔔 내 스마트 알림 설정",
        "기존 시간별 알림 설정은 유지되며, 아래 스마트 조건을 추가로 적용합니다.",
        discord.Color.blurple(),
    )
    embed.add_field(name="1. Discord 접속 상태", value=status_text or "제한 없음 (선택 안 함)", inline=False)
    embed.add_field(name="2. 레식 실행 상태", value=SMART_GAME_LABELS.get(settings.get("game"), SMART_GAME_LABELS["all"]), inline=False)
    embed.add_field(name="3. 레좋 통화방 상태", value=SMART_VOICE_LABELS.get(settings.get("voice"), SMART_VOICE_LABELS["all"]), inline=False)
    minutes = int(settings.get("interval_minutes") or 0)
    embed.add_field(name="4. 알림 수신 간격", value=f"{minutes}분" if minutes else "제한 없음", inline=False)
    embed.set_footer(text="같은 레좋 통화방의 호출자 · 본인 호출 · 내가 차단한 호출자는 자동 제외됩니다.")
    return embed


def build_smart_notification_settings_embed(guild: discord.Guild) -> discord.Embed:
    cfg = get_smart_notification_cfg(guild.id)
    embed = make_embed("스마트 알림 관리", "스마트 알림용 독립 패널과 사용자별 활동 상태 필터를 관리합니다.")
    embed.add_field(name="패널 채널", value=channel_text(guild, cfg.get("panel_channel_id")), inline=True)
    embed.add_field(name="설정 저장 유저", value=f"`{len(cfg.get('user_settings', {}))}`명", inline=True)
    embed.add_field(name="버튼 문구", value=str(cfg.get("panel_button_label", "스마트 알림 설정")), inline=True)
    embed.add_field(
        name="패널 문구",
        value=clamp_text(f"제목: **{cfg.get('panel_title')}**\n내용:\n{cfg.get('panel_description')}", 1024),
        inline=False,
    )
    embed.set_footer(text="Discord 개발자 포털의 Presence Intent 활성화가 필요합니다.")
    return embed


def get_user_block_cfg(guild_id: int) -> dict:
    return store.guild(guild_id)["user_block"]


def get_notification_user_settings(guild_id: int, user_id: int, create: bool = False) -> dict:
    cfg = get_notification_cfg(guild_id)
    user_settings = cfg.setdefault("user_settings", {})
    key = str(user_id)
    data = user_settings.get(key)
    if data is None:
        data = default_notification_user_settings()
        if create:
            user_settings[key] = data
            store.save()
    else:
        changed = merge_dict_defaults(data, default_notification_user_settings())
        if changed:
            store.save()
    return data


def parse_notification_time(value: str) -> str:
    text = str(value).strip()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if not match:
        raise ValueError("시간은 `HH:MM` 형식으로 입력해주세요. 예: `18:00`, `02:30`")
    hour = int(match.group(1))
    minute = int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("시간은 `00:00`부터 `23:59` 사이여야 합니다.")
    return f"{hour:02d}:{minute:02d}"


def notification_minutes(value: str) -> int:
    hour, minute = parse_notification_time(value).split(":")
    return int(hour) * 60 + int(minute)


def notification_snooze_active(settings: dict, now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(KST)
    until = settings.get("snooze_until")
    if until is None:
        return False
    try:
        return int(until) > int(now.timestamp())
    except (TypeError, ValueError):
        return False


def notification_schedule_allows(settings: dict, now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(KST)
    if settings.get("paused"):
        return False
    if notification_snooze_active(settings, now):
        return False

    mode = str(settings.get("mode", "always"))
    if mode == "always":
        return True
    if mode in {"grid_basic", "grid_advanced"}:
        grid = notification_hour_grid_from_settings(settings)
        return bool(grid[now.weekday()][now.hour])

    try:
        start = notification_minutes(str(settings.get("start_time", "18:00")))
        end = notification_minutes(str(settings.get("end_time", "02:00")))
    except ValueError:
        return True

    minute_now = now.hour * 60 + now.minute
    if mode == "basic":
        if start == end:
            return True
        if start < end:
            return start <= minute_now < end
        return minute_now >= start or minute_now < end

    if mode != "advanced":
        return True

    weekdays = []
    for value in settings.get("weekdays", []):
        try:
            weekday = int(value)
        except (TypeError, ValueError):
            continue
        if 0 <= weekday <= 6 and weekday not in weekdays:
            weekdays.append(weekday)

    if not weekdays:
        return False
    if start == end:
        return now.weekday() in weekdays
    if start < end:
        return now.weekday() in weekdays and start <= minute_now < end
    if now.weekday() in weekdays and minute_now >= start:
        return True
    previous_weekday = (now.weekday() - 1) % 7
    return previous_weekday in weekdays and minute_now < end


def notification_weekdays_text(values: list[int]) -> str:
    normalized = []
    for value in values:
        try:
            weekday = int(value)
        except (TypeError, ValueError):
            continue
        if 0 <= weekday <= 6 and weekday not in normalized:
            normalized.append(weekday)
    normalized.sort()
    if normalized == list(range(7)):
        return "매일"
    if normalized == [0, 1, 2, 3, 4]:
        return "월~금"
    if normalized == [5, 6]:
        return "토·일"
    if not normalized:
        return "선택 안 됨"
    return " · ".join(NOTIFICATION_WEEKDAY_LABELS[value] for value in normalized)


def notification_hour_range_text(start_hour: int, end_hour: int) -> str:
    return f"{notification_hour_label(start_hour)} ~ {notification_hour_label(end_hour % 24)}"


def notification_basic_grid_summary(grid: list[list[bool]]) -> str:
    row = list(grid[0]) if grid else [True] * 24
    enabled = sum(1 for value in row if value)
    if enabled == 24:
        return "매일 · **항상 수신**"
    if enabled == 0:
        return "매일 · **허용된 시간 없음**"

    starts: list[int] = []
    for hour in range(24):
        previous = row[(hour - 1) % 24]
        if row[hour] and not previous:
            starts.append(hour)

    ranges: list[str] = []
    for start_hour in starts:
        end_hour = start_hour
        while row[end_hour % 24]:
            end_hour += 1
            if end_hour - start_hour >= 24:
                break
        ranges.append(notification_hour_range_text(start_hour, end_hour))

    if len(ranges) <= 3:
        return "매일 · " + " · ".join(f"**{value}**" for value in ranges)
    return f"매일 · 하루 **{enabled}시간** 수신 · 여러 시간대로 나뉨"


def notification_saved_time_label(value: object) -> str:
    try:
        hour_text, minute_text = parse_notification_time(str(value)).split(":")
        hour = int(hour_text)
        minute = int(minute_text)
    except (ValueError, TypeError):
        return str(value)

    base = notification_hour_label(hour)
    if minute == 0:
        return base
    return f"{base} {minute:02d}분"


def notification_schedule_summary(settings: dict) -> str:
    mode = str(settings.get("mode", "always"))
    if mode == "always":
        return "**항상 수신**"
    if mode == "grid_basic":
        return notification_basic_grid_summary(notification_hour_grid_from_settings(settings))
    if mode == "grid_advanced":
        return "📅 **요일별 시간표 사용 중**"
    if mode == "basic":
        return (
            "매일 · "
            f"**{notification_saved_time_label(settings.get('start_time'))} ~ "
            f"{notification_saved_time_label(settings.get('end_time'))}**"
        )
    if mode == "advanced":
        return (
            f"{notification_weekdays_text(settings.get('weekdays', []))} · "
            f"**{notification_saved_time_label(settings.get('start_time'))} ~ "
            f"{notification_saved_time_label(settings.get('end_time'))}**"
        )
    return "**항상 수신**"


def notification_current_status_text(settings: dict) -> str:
    if settings.get("paused"):
        return "⏸️ **알림을 일시정지한 상태**"
    if notification_snooze_active(settings):
        return "🌙 **잠시 알림을 꺼둔 상태**"
    if notification_schedule_allows(settings, datetime.now(KST)):
        return "✅ **지금 알림을 받을 수 있음**"
    return "🌙 **지금은 수신 시간이 아님**"


def build_notification_user_embed(guild: discord.Guild, user_id: int) -> discord.Embed:
    settings = get_notification_user_settings(guild.id, user_id)
    embed = make_embed(
        "🔔 내 시간표별 알림 수신 설정",
        "원하는 시간에만 구인 알림을 받을 수 있습니다.",
        discord.Color.blurple(),
    )
    embed.add_field(
        name="현재 상태",
        value=notification_current_status_text(settings),
        inline=False,
    )
    embed.add_field(
        name="수신 시간",
        value=notification_schedule_summary(settings),
        inline=False,
    )

    if settings.get("paused"):
        embed.add_field(
            name="일시정지",
            value="직접 `알림 다시 켜기`를 누를 때까지 알림을 받지 않습니다.",
            inline=False,
        )
    elif notification_snooze_active(settings):
        until = int(settings.get("snooze_until", 0))
        embed.add_field(
            name="잠시 끄기",
            value=f"<t:{until}:f>까지 · <t:{until}:R> 자동으로 다시 켜집니다.",
            inline=False,
        )

    embed.set_footer(text="기준 시간대: 한국 시간(KST)")
    return embed


async def delete_notification_ephemeral_later(interaction: discord.Interaction, delay: float = 2.5) -> None:
    await asyncio.sleep(delay)
    try:
        await interaction.delete_original_response()
    except (discord.NotFound, discord.HTTPException):
        pass


async def finish_notification_settings(
    interaction: discord.Interaction,
    title: str,
    description: str,
) -> None:
    embed = make_embed(title, description, discord.Color.green())
    if interaction.response.is_done():
        await interaction.edit_original_response(embed=embed, view=None, attachments=[])
    else:
        await interaction.response.edit_message(embed=embed, view=None, attachments=[])
    asyncio.create_task(delete_notification_ephemeral_later(interaction))


def build_notification_settings_embed(guild: discord.Guild) -> discord.Embed:
    cfg = get_notification_cfg(guild.id)
    role_lines = []
    for trigger_id in cfg.get("filtered_trigger_role_ids", []):
        mapping = store.guild(guild.id).get("role_map", {}).get(str(trigger_id), {})
        label = mapping.get("name", "이름 없음")
        role_lines.append(f"**{label}**: {role_text(guild, int(trigger_id))}")
    if not role_lines:
        role_lines.append("설정 안 됨")

    settings_count = len(cfg.get("user_settings", {}))
    paused_count = 0
    snoozed_count = 0
    now = datetime.now(KST)
    for settings in cfg.get("user_settings", {}).values():
        if settings.get("paused"):
            paused_count += 1
        if notification_snooze_active(settings, now):
            snoozed_count += 1

    embed = make_embed(
        "시간표별 알림 관리",
        "개인별 요일/시간 필터와 임시 알림 중지를 관리합니다. 실제 개인 멘션은 전용 채널에서 전송 직후 삭제됩니다.",
    )
    embed.add_field(name="유저 설정 패널 채널", value=channel_text(guild, cfg.get("panel_channel_id")), inline=True)
    embed.add_field(name="개인 멘션 전용 채널", value=channel_text(guild, cfg.get("mention_channel_id")), inline=True)
    embed.add_field(name="설정 저장 유저", value=f"`{settings_count}`명", inline=True)
    embed.add_field(name="직접 일시정지", value=f"`{paused_count}`명", inline=True)
    embed.add_field(name="잠시 끄기 활성", value=f"`{snoozed_count}`명", inline=True)
    embed.add_field(name="개인 필터 적용 호출 역할", value=clamp_text("\n".join(role_lines)), inline=False)
    embed.add_field(
        name="유저 패널 문구",
        value=clamp_text(f"제목: **{cfg.get('panel_title')}**\n내용:\n{cfg.get('panel_description')}"),
        inline=False,
    )
    hint_text = str(cfg.get("mention_hint_text", "") or "").strip()
    embed.add_field(
        name="알림 하단 안내 문구",
        value=clamp_text(hint_text) if hint_text else "표시 안 함",
        inline=False,
    )
    embed.set_footer(text="개인 필터 대상이 아닌 역할 연결은 기존 역할 멘션 방식으로 동작합니다.")
    return embed


def get_blocked_user_ids(guild_id: int, blocker_id: int) -> list[int]:
    cfg = get_user_block_cfg(guild_id)
    result = []
    for value in cfg.get("blocked_users", {}).get(str(blocker_id), []):
        try:
            user_id = int(value)
        except (TypeError, ValueError):
            continue
        if user_id not in result:
            result.append(user_id)
    return result


def get_user_block_reason(guild_id: int, blocker_id: int, target_id: int) -> str:
    cfg = get_user_block_cfg(guild_id)
    return str(cfg.get("block_reasons", {}).get(str(blocker_id), {}).get(str(target_id), "") or "")


def set_user_block_reason(guild_id: int, blocker_id: int, target_id: int, reason: str) -> None:
    cfg = get_user_block_cfg(guild_id)
    all_reasons = cfg.setdefault("block_reasons", {})
    user_reasons = all_reasons.setdefault(str(blocker_id), {})
    reason = str(reason or "").strip()[:500]
    if reason:
        user_reasons[str(target_id)] = reason
    else:
        user_reasons.pop(str(target_id), None)
    if not user_reasons:
        all_reasons.pop(str(blocker_id), None)
    store.save()


def is_user_blocked_by(guild_id: int, blocker_id: int, target_id: int) -> bool:
    return int(target_id) in get_blocked_user_ids(guild_id, int(blocker_id))


def build_user_block_manager_embed(guild: discord.Guild, user_id: int) -> discord.Embed:
    cfg = get_user_block_cfg(guild.id)
    blocked_ids = get_blocked_user_ids(guild.id, user_id)
    lines = []
    for index, blocked_id in enumerate(blocked_ids, start=1):
        member = guild.get_member(blocked_id)
        name = member.display_name if member else "서버에 없는 유저"
        reason = get_user_block_reason(guild.id, user_id, blocked_id)
        summary = f" · 사유: {reason[:36]}{'…' if len(reason) > 36 else ''}" if reason else " · 사유 없음"
        lines.append(f"`{index}.` {name} / `{blocked_id}`{summary}")
    if not lines:
        lines.append("차단한 유저가 없습니다.")

    embed = make_embed(
        "내 유저 차단 관리",
        "차단 사실은 상대방에게 안내되지 않습니다.",
        discord.Color.blurple(),
    )
    embed.add_field(
        name=f"차단 목록 {len(blocked_ids)}/{int(cfg.get('max_blocks', 20))}",
        value=clamp_text("\n".join(lines)),
        inline=False,
    )
    embed.add_field(
        name="차단 효과",
        value=(
            "• 상대는 내가 만든 임시 통화방을 볼 수 없습니다.\n"
            "• 현재 내 통화방에 있다면 즉시 나가고 채널이 숨겨집니다.\n"
            "• 내가 호출한 개인 구인 알림 대상에서 제외됩니다.\n"
            "• 내가 차단한 유저가 호출한 개인 구인 알림도 받지 않습니다."
        ),
        inline=False,
    )
    return embed


def build_user_block_settings_embed(guild: discord.Guild) -> discord.Embed:
    cfg = get_user_block_cfg(guild.id)
    relations = sum(len(values) for values in cfg.get("blocked_users", {}).values())
    users = sum(1 for values in cfg.get("blocked_users", {}).values() if values)
    embed = make_embed(
        "개인 유저 차단 관리",
        "유저용 전역 차단 패널을 관리합니다. 차단은 단방향이며 상대방에게 알림을 보내지 않습니다.",
    )
    embed.add_field(name="유저 패널 채널", value=channel_text(guild, cfg.get("panel_channel_id")), inline=True)
    embed.add_field(name="차단 사용 유저", value=f"`{users}`명", inline=True)
    embed.add_field(name="전체 차단 관계", value=f"`{relations}`개", inline=True)
    embed.add_field(name="유저별 최대 차단", value=f"`{int(cfg.get('max_blocks', 20))}`명", inline=True)
    embed.add_field(
        name="유저 패널 문구",
        value=clamp_text(f"제목: **{cfg.get('panel_title')}**\n내용:\n{cfg.get('panel_description')}"),
        inline=False,
    )
    return embed


def build_admin_block_reasons_embed(guild: discord.Guild, page: int = 0, per_page: int = 5) -> discord.Embed:
    cfg = get_user_block_cfg(guild.id)
    records: list[tuple[int, int, str]] = []
    for blocker_id_text, target_ids in cfg.get("blocked_users", {}).items():
        try:
            blocker_id = int(blocker_id_text)
        except (TypeError, ValueError):
            continue
        for target_id in get_blocked_user_ids(guild.id, blocker_id):
            records.append((blocker_id, target_id, get_user_block_reason(guild.id, blocker_id, target_id)))

    records.sort(key=lambda item: (item[0], item[1]))
    total_pages = max(1, (len(records) + per_page - 1) // per_page)
    page = max(0, min(int(page), total_pages - 1))
    embed = make_embed(
        "차단 유저 및 사유 조회",
        f"서버 내 차단 관계 `{len(records)}`건 · {page + 1}/{total_pages}페이지\n관리자만 볼 수 있는 목록입니다.",
        discord.Color.blurple(),
    )
    if not records:
        embed.add_field(name="차단 내역 없음", value="아직 차단 관계가 없습니다.", inline=False)
        return embed

    for blocker_id, target_id, reason in records[page * per_page:(page + 1) * per_page]:
        embed.add_field(
            name=f"차단한 유저: {blocker_id}",
            value=(
                f"차단한 유저: <@{blocker_id}>\n"
                f"차단 대상: <@{target_id}> (`{target_id}`)\n"
                f"차단 사유: {clamp_text(reason, 450) if reason else '기입하지 않음'}"
            ),
            inline=False,
        )
    return embed

def notification_trigger_is_filtered(guild_id: int, trigger_role_id: int) -> bool:
    cfg = get_notification_cfg(guild_id)
    return int(trigger_role_id) in {int(value) for value in cfg.get("filtered_trigger_role_ids", [])}


def voice_room_blocked_ids(room: dict) -> list[int]:
    result = []
    for value in room.get("blocked_user_ids", []):
        try:
            user_id = int(value)
        except (TypeError, ValueError):
            continue
        if user_id not in result:
            result.append(user_id)
    return result


def voice_room_user_should_be_hidden(guild_id: int, room: dict, user_id: int) -> bool:
    owner_id = int(room.get("owner_id", 0))
    return int(user_id) in voice_room_blocked_ids(room) or is_user_blocked_by(guild_id, owner_id, int(user_id))


async def set_voice_room_hidden_override(
    channel: discord.VoiceChannel,
    member: discord.Member,
    hidden: bool,
    reason: str,
) -> None:
    overwrite = channel.overwrites_for(member)
    if hidden:
        overwrite.view_channel = False
        overwrite.connect = False
    else:
        overwrite.view_channel = None
        overwrite.connect = None

    if overwrite.is_empty():
        await channel.set_permissions(member, overwrite=None, reason=reason)
    else:
        await channel.set_permissions(member, overwrite=overwrite, reason=reason)


async def sync_voice_room_block_overwrites(
    guild: discord.Guild,
    channel: discord.VoiceChannel,
    room: dict,
    previous_owner_id: Optional[int] = None,
) -> None:
    owner_id = int(room.get("owner_id", 0))
    candidate_ids = set(voice_room_blocked_ids(room))
    candidate_ids.update(get_blocked_user_ids(guild.id, owner_id))
    if previous_owner_id is not None:
        candidate_ids.update(get_blocked_user_ids(guild.id, int(previous_owner_id)))

    for user_id in candidate_ids:
        member = guild.get_member(int(user_id))
        if not member or member.bot or member.id == owner_id:
            continue
        hidden = voice_room_user_should_be_hidden(guild.id, room, member.id)
        try:
            await set_voice_room_hidden_override(
                channel,
                member,
                hidden,
                "임시 통화방 차단 권한 동기화",
            )
        except discord.HTTPException:
            continue
        if hidden and member.voice and member.voice.channel and member.voice.channel.id == channel.id:
            try:
                await member.move_to(None, reason="임시 통화방 차단 적용")
            except discord.HTTPException:
                pass
        if hidden:
            room["lock_member_ids"] = [
                int(value)
                for value in room.get("lock_member_ids", [])
                if int(value) != member.id
            ]
    store.save()


async def apply_global_user_block_to_rooms(
    guild: discord.Guild,
    blocker_id: int,
    target_id: int,
) -> None:
    voice_cfg = get_voice_room_cfg(guild.id)
    for channel_id_str, room in list(voice_cfg.get("temporary_channels", {}).items()):
        if int(room.get("owner_id", 0)) != int(blocker_id):
            continue
        channel = guild.get_channel(int(channel_id_str))
        if not isinstance(channel, discord.VoiceChannel):
            continue
        member = guild.get_member(int(target_id))
        if not member:
            continue
        hidden = voice_room_user_should_be_hidden(guild.id, room, target_id)
        try:
            await set_voice_room_hidden_override(channel, member, hidden, "전역 개인 차단 변경 적용")
        except discord.HTTPException:
            continue
        if hidden and member.voice and member.voice.channel and member.voice.channel.id == channel.id:
            try:
                await member.move_to(None, reason="전역 개인 차단 적용")
            except discord.HTTPException:
                pass
        if hidden:
            room["lock_member_ids"] = [
                int(value)
                for value in room.get("lock_member_ids", [])
                if int(value) != member.id
            ]
        store.save()
        await update_voice_room_control_panel(guild, channel, room)


async def send_notification_panel_message(interaction: discord.Interaction) -> None:
    if not interaction.guild:
        return
    cfg = get_notification_cfg(interaction.guild.id)
    channel_id = cfg.get("panel_channel_id")
    if not channel_id:
        await interaction.response.send_message(
            embed=make_embed("설정 필요", "먼저 유저 설정 패널 채널을 선택해주세요.", discord.Color.red()),
            ephemeral=True,
        )
        return
    channel = interaction.guild.get_channel(int(channel_id))
    if channel is None or not is_text_sendable_channel(interaction.guild, channel):
        await interaction.response.send_message(
            embed=make_embed("채널 오류", "설정된 유저 설정 패널 채널을 찾을 수 없습니다.", discord.Color.red()),
            ephemeral=True,
        )
        return
    try:
        message = await channel.send(
            embed=discord.Embed(
                title=str(cfg.get("panel_title", "시간표별 알림 수신 설정")),
                description=str(cfg.get("panel_description", "")),
                color=discord.Color.blurple(),
            ),
            view=NotificationPublicPanelView(),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as exc:
        await interaction.response.send_message(
            embed=make_embed("패널 발송 실패", clamp_text(str(exc)), discord.Color.red()),
            ephemeral=True,
        )
        return
    cfg["panel_message_id"] = message.id
    store.save()
    await interaction.response.send_message(
        embed=make_embed("패널 발송 완료", f"{channel.mention}에 시간표별 알림 수신 설정 패널을 보냈습니다.", discord.Color.green()),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


def build_smart_notification_public_embed(cfg: dict) -> discord.Embed:
    return discord.Embed(
        title=str(cfg.get("panel_title", "스마트 알림 수신 설정")),
        description=str(cfg.get("panel_description", "")),
        color=discord.Color.blurple(),
    )


async def refresh_smart_notification_public_panel(guild: discord.Guild) -> None:
    cfg = get_smart_notification_cfg(guild.id)
    channel_id = cfg.get("panel_channel_id")
    message_id = cfg.get("panel_message_id")
    if not channel_id or not message_id:
        return
    channel = guild.get_channel(int(channel_id))
    if channel is None or not is_text_sendable_channel(guild, channel):
        return
    try:
        message = await channel.fetch_message(int(message_id))
        await message.edit(
            embed=build_smart_notification_public_embed(cfg),
            view=SmartNotificationPublicPanelView(str(cfg.get("panel_button_label", "스마트 알림 설정"))),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.NotFound:
        cfg["panel_message_id"] = None
        store.save()
    except discord.HTTPException:
        pass


async def send_smart_notification_panel_message(interaction: discord.Interaction) -> None:
    if not interaction.guild:
        return
    cfg = get_smart_notification_cfg(interaction.guild.id)
    channel_id = cfg.get("panel_channel_id")
    channel = interaction.guild.get_channel(int(channel_id)) if channel_id else None
    if channel is None or not is_text_sendable_channel(interaction.guild, channel):
        await interaction.response.send_message(
            embed=make_embed("설정 필요", "먼저 스마트 알림 패널을 보낼 텍스트 채널을 선택해주세요.", discord.Color.red()),
            ephemeral=True,
        )
        return
    try:
        message = await channel.send(
            embed=build_smart_notification_public_embed(cfg),
            view=SmartNotificationPublicPanelView(str(cfg.get("panel_button_label", "스마트 알림 설정"))),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as exc:
        await interaction.response.send_message(
            embed=make_embed("패널 발송 실패", clamp_text(str(exc)), discord.Color.red()),
            ephemeral=True,
        )
        return
    cfg["panel_message_id"] = message.id
    store.save()
    await interaction.response.send_message(
        embed=make_embed("스마트 알림 패널 발송 완료", f"{channel.mention}에 독립 설정 패널을 보냈습니다.", discord.Color.green()),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    await send_guild_log(
        interaction.guild,
        "스마트 알림 패널 발송",
        discord.Color.green(),
        [("채널", channel.mention, True), ("메시지", f"[바로가기]({message.jump_url})", False)],
    )


async def send_user_block_panel_message(interaction: discord.Interaction) -> None:
    if not interaction.guild:
        return
    cfg = get_user_block_cfg(interaction.guild.id)
    channel_id = cfg.get("panel_channel_id")
    if not channel_id:
        await interaction.response.send_message(
            embed=make_embed("설정 필요", "먼저 유저 차단 패널 채널을 선택해주세요.", discord.Color.red()),
            ephemeral=True,
        )
        return
    channel = interaction.guild.get_channel(int(channel_id))
    if channel is None or not is_text_sendable_channel(interaction.guild, channel):
        await interaction.response.send_message(
            embed=make_embed("채널 오류", "설정된 유저 차단 패널 채널을 찾을 수 없습니다.", discord.Color.red()),
            ephemeral=True,
        )
        return
    try:
        message = await channel.send(
            embed=discord.Embed(
                title=str(cfg.get("panel_title", "개인 유저 차단 관리")),
                description=str(cfg.get("panel_description", "")),
                color=discord.Color.blurple(),
            ),
            view=UserBlockPublicPanelView(),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as exc:
        await interaction.response.send_message(
            embed=make_embed("패널 발송 실패", clamp_text(str(exc)), discord.Color.red()),
            ephemeral=True,
        )
        return
    cfg["panel_message_id"] = message.id
    store.save()
    await interaction.response.send_message(
        embed=make_embed("패널 발송 완료", f"{channel.mention}에 개인 유저 차단 패널을 보냈습니다.", discord.Color.green()),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


def collect_filtered_notification_members(
    guild: discord.Guild,
    caller_id: int,
    target_roles: list[discord.Role],
    role_trigger_ids: dict[int, set[int]],
) -> tuple[list[discord.Member], dict[str, int], dict[int, set[int]]]:
    unique: dict[int, discord.Member] = {}
    member_trigger_ids: dict[int, set[int]] = {}
    for role in target_roles:
        for member in role.members:
            if member.bot:
                continue
            unique[member.id] = member
            member_trigger_ids.setdefault(member.id, set()).update(role_trigger_ids.get(role.id, set()))

    caller = guild.get_member(caller_id)
    counts = {"self": 0, "block": 0, "same_room": 0, "schedule": 0, "smart": 0, "interval": 0}
    result: list[discord.Member] = []
    received_types: dict[int, set[int]] = {}
    timestamp = now_ts()
    for member in unique.values():
        if member.id == caller_id:
            counts["self"] += 1
            continue
        if is_user_blocked_by(guild.id, caller_id, member.id) or is_user_blocked_by(guild.id, member.id, caller_id):
            counts["block"] += 1
            continue
        if smart_notification_same_room(guild, caller, member):
            counts["same_room"] += 1
            continue
        settings = get_notification_user_settings(guild.id, member.id)
        if not notification_schedule_allows(settings):
            counts["schedule"] += 1
            continue
        smart_settings = get_smart_notification_user_settings(guild.id, member.id)
        allowed, _ = smart_notification_allows(guild, member, smart_settings)
        if not allowed:
            counts["smart"] += 1
            continue
        valid_types = smart_notification_interval_allows(smart_settings, member_trigger_ids.get(member.id, set()), timestamp)
        if not valid_types:
            counts["interval"] += 1
            continue
        result.append(member)
        received_types[member.id] = valid_types
    return result, counts, received_types


def chunk_notification_members(members: list[discord.Member]) -> list[list[discord.Member]]:
    chunks: list[list[discord.Member]] = []
    current: list[discord.Member] = []
    current_length = 0
    for member in members:
        mention_length = len(member.mention) + 1
        if current and (len(current) >= 40 or current_length + mention_length > 1800):
            chunks.append(current)
            current = []
            current_length = 0
        current.append(member)
        current_length += mention_length
    if current:
        chunks.append(current)
    return chunks


def notification_source_preview(content: str, limit: int = 50) -> str:
    text = str(content or "")
    text = re.sub(r"<@!?\d+>", "", text)
    text = re.sub(r"<@&\d+>", "", text)
    text = re.sub(r"<#\d+>", "", text)
    text = re.sub(r"(?<!\S)@(everyone|here)(?!\S)", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return "내용 없음"
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


async def dispatch_filtered_notification_mentions(
    guild: discord.Guild,
    members: list[discord.Member],
    source_message: discord.Message,
    alert_labels: list[str],
) -> tuple[bool, Optional[str], int, Optional[str], list[int]]:
    cfg = get_notification_cfg(guild.id)
    channel_id = cfg.get("mention_channel_id")
    if not channel_id:
        return False, "개인 멘션 전용 채널이 설정되지 않았습니다.", 0, None, []
    channel = guild.get_channel(int(channel_id))
    if channel is None or not is_text_sendable_channel(guild, channel):
        return False, "설정된 개인 멘션 전용 채널을 찾을 수 없습니다.", 0, None, []

    sent_count = 0
    sent_user_ids: list[int] = []
    for chunk in chunk_notification_members(members):
        content = " ".join(member.mention for member in chunk)
        try:
            temporary = await channel.send(
                content=content,
                allowed_mentions=discord.AllowedMentions(
                    users=chunk,
                    roles=False,
                    everyone=False,
                    replied_user=False,
                ),
            )
        except discord.HTTPException as exc:
            return False, f"개인 멘션 전송 실패: {exc}", sent_count, None, sent_user_ids
        sent_count += len(chunk)
        sent_user_ids.extend(member.id for member in chunk)
        try:
            await temporary.delete()
        except discord.HTTPException as exc:
            return False, f"개인 멘션은 전송했지만 임시 메시지 삭제에 실패했습니다: {exc}", sent_count, None, sent_user_ids

    clean_labels = []
    for value in alert_labels:
        label = str(value).strip()
        if label and label not in clean_labels:
            clean_labels.append(label)
    alert_text = " / ".join(clean_labels) if clean_labels else "구인 알림"

    notification_panel_channel_id = cfg.get("panel_channel_id")
    notification_panel_channel = guild.get_channel(int(notification_panel_channel_id)) if notification_panel_channel_id else None
    raw_hint = str(
        cfg.get(
            "mention_hint_text",
            "-# 알림 멘션이 부담스럽다면 {panel_channel}에서 시간표별 알림 수신 시간을 조정해보세요.",
        )
        or ""
    ).strip()
    if raw_hint:
        panel_channel_label = (
            notification_panel_channel.mention
            if notification_panel_channel is not None
            else "시간표별 알림 수신 설정 패널"
        )
        try:
            settings_hint = raw_hint.format_map(SafeTemplateDict({"panel_channel": panel_channel_label}))
        except (ValueError, IndexError):
            settings_hint = raw_hint
    else:
        settings_hint = ""

    preview = notification_source_preview(source_message.content, 50)
    description_lines = [
        f"{source_message.author.mention}님이 **알림을 보냈습니다.**",
        f"**내용:** {preview}",
    ]
    if settings_hint:
        description_lines.append("")
        description_lines.append(settings_hint)
    embed = discord.Embed(
        title=f"🔔 {alert_text}",
        description="\n".join(description_lines),
        color=discord.Color.blurple(),
        timestamp=source_message.created_at,
    )

    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label="원본 메시지로 이동",
            emoji="🔗",
            style=discord.ButtonStyle.link,
            url=source_message.jump_url,
        )
    )
    try:
        panel_message = await channel.send(
            embed=embed,
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as exc:
        return False, f"개인 멘션은 전송했지만 알림 안내 패널 전송에 실패했습니다: {exc}", sent_count, None, sent_user_ids

    return True, None, sent_count, panel_message.jump_url, sent_user_ids


def get_voice_room_cfg(guild_id: int) -> dict:
    cfg = store.guild(guild_id)
    return cfg["voice_room"]


def get_voice_room_entry(guild_id: int, channel_id: int) -> Optional[dict]:
    voice_cfg = get_voice_room_cfg(guild_id)
    return voice_cfg["temporary_channels"].get(str(channel_id))


def is_managed_voice_room(guild_id: int, channel_id: int) -> bool:
    return get_voice_room_entry(guild_id, channel_id) is not None


def voice_channel_text(guild: discord.Guild, channel_id: Optional[int]) -> str:
    if not channel_id:
        return "설정 안 됨"
    channel = guild.get_channel(int(channel_id))
    if isinstance(channel, discord.VoiceChannel):
        return channel.mention
    return f"`{channel_id}` / 음성 채널을 찾을 수 없음"


def get_voice_room_default_limit(voice_cfg: dict) -> int:
    try:
        value = int(voice_cfg.get("default_user_limit", 0))
    except (TypeError, ValueError):
        value = 0
    return max(0, min(99, value))


def sanitize_voice_room_name(value: str) -> str:
    name = re.sub(r"[\r\n\t]+", " ", str(value)).strip()
    if not name:
        return "임시 통화방"
    return name[:100]


def build_voice_room_create_panel_embed(voice_cfg: dict) -> discord.Embed:
    return discord.Embed(
        title=str(voice_cfg.get("panel_title", "통화방 생성")),
        description=str(voice_cfg.get("panel_description", "통화방생성 음성채팅에 들어가주세요.")),
        color=discord.Color.green(),
    )


def build_voice_room_settings_embed(guild: discord.Guild) -> discord.Embed:
    voice_cfg = get_voice_room_cfg(guild.id)
    active_count = 0
    for channel_id_str in list(voice_cfg.get("temporary_channels", {}).keys()):
        if isinstance(guild.get_channel(int(channel_id_str)), discord.VoiceChannel):
            active_count += 1

    embed = make_embed(
        "통화방 관리",
        "통화방 생성 카테고리, 생성용 음성 채널과 임시 통화방 기능을 관리합니다.",
    )
    embed.add_field(name="생성 카테고리", value=category_text(guild, voice_cfg.get("category_id")), inline=True)
    embed.add_field(name="통화방 생성 채널", value=voice_channel_text(guild, voice_cfg.get("creator_channel_id")), inline=True)
    embed.add_field(name="안내 패널 채널", value=channel_text(guild, voice_cfg.get("panel_channel_id")), inline=True)
    default_limit = get_voice_room_default_limit(voice_cfg)
    limit_text = "무제한" if default_limit == 0 else f"`{default_limit}`명"
    embed.add_field(name="기본 인원 제한", value=limit_text, inline=True)
    embed.add_field(name="활성 임시 통화방", value=f"`{active_count}`개", inline=True)
    embed.add_field(
        name="생성 안내 패널",
        value=clamp_text(
            f"제목: **{voice_cfg.get('panel_title')}**\n"
            f"버튼: `{voice_cfg.get('panel_button_label')}`\n"
            f"내용:\n{voice_cfg.get('panel_description')}"
        ),
        inline=False,
    )
    embed.add_field(
        name="도움말",
        value=clamp_text(
            f"제목: **{voice_cfg.get('help_title')}**\n"
            f"내용:\n{voice_cfg.get('help_description')}"
        ),
        inline=False,
    )
    embed.set_footer(text="통화방에 사람이 한 명도 남지 않으면 즉시 삭제됩니다.")
    return embed


def voice_room_join_order(room: dict, channel: discord.VoiceChannel) -> list[int]:
    current_ids = {member.id for member in channel.members if not member.bot}
    result: list[int] = []
    for value in room.get("join_order", []):
        user_id = int(value)
        if user_id in current_ids and user_id not in result:
            result.append(user_id)
    for member in channel.members:
        if member.bot or member.id in result:
            continue
        result.append(member.id)
    room["join_order"] = result
    return result


def build_voice_room_control_embed(guild: discord.Guild, channel: discord.VoiceChannel, room: dict) -> discord.Embed:
    owner_id = int(room["owner_id"])
    user_limit = int(getattr(channel, "user_limit", 0) or 0)
    limit_text = "무제한" if user_limit == 0 else f"{user_limit}명"
    status_text = str(room.get("status_text") or getattr(channel, "status", None) or "설정 안 됨")
    member_ids = [member.id for member in channel.members if not member.bot]

    embed = make_embed(
        "통화방 관리 패널",
        "통화방 소유자만 아래 버튼을 사용할 수 있습니다.",
        discord.Color.blurple(),
    )
    embed.add_field(name="소유자", value=f"<@{owner_id}>", inline=True)
    embed.add_field(name="통화방 이름", value=clamp_text(channel.name), inline=True)
    embed.add_field(name="인원 제한", value=limit_text, inline=True)
    embed.add_field(name="채널 상태", value=clamp_text(status_text), inline=False)
    embed.add_field(name="잠금 상태", value="잠김" if room.get("locked") else "열림", inline=True)
    embed.add_field(name="현재 인원", value=f"`{len(member_ids)}`명", inline=True)
    embed.set_footer(text="모든 사람이 나가면 이 통화방과 관리 패널은 즉시 삭제됩니다.")
    return embed


async def update_voice_room_control_panel(guild: discord.Guild, channel: discord.VoiceChannel, room: dict) -> None:
    message_id = room.get("panel_message_id")
    if not message_id:
        return

    try:
        message = await channel.fetch_message(int(message_id))
        await message.edit(
            content=f"<@{int(room['owner_id'])}>",
            embed=build_voice_room_control_embed(guild, channel, room),
            view=VoiceRoomControlView(bool(room.get("locked"))),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException:
        return


async def clear_voice_room_member_connect_override(channel: discord.VoiceChannel, member: discord.Member) -> None:
    overwrite = channel.overwrites_for(member)
    overwrite.connect = None
    try:
        if overwrite.is_empty():
            await channel.set_permissions(member, overwrite=None, reason="통화방 잠금 권한 정리")
        else:
            await channel.set_permissions(member, overwrite=overwrite, reason="통화방 잠금 권한 정리")
    except discord.HTTPException:
        pass


async def grant_voice_room_member_connect(channel: discord.VoiceChannel, member: discord.Member) -> None:
    overwrite = channel.overwrites_for(member)
    overwrite.connect = True
    try:
        await channel.set_permissions(member, overwrite=overwrite, reason="잠긴 통화방 기존 참여자 허용")
    except discord.HTTPException:
        pass


async def set_voice_room_locked(channel: discord.VoiceChannel, room: dict, locked: bool) -> None:
    guild = channel.guild
    default_overwrite = channel.overwrites_for(guild.default_role)
    default_overwrite.connect = False if locked else None
    try:
        if default_overwrite.is_empty():
            await channel.set_permissions(guild.default_role, overwrite=None, reason="임시 통화방 잠금 변경")
        else:
            await channel.set_permissions(guild.default_role, overwrite=default_overwrite, reason="임시 통화방 잠금 변경")
    except discord.HTTPException:
        raise

    previous_ids = [int(value) for value in room.get("lock_member_ids", [])]
    if locked:
        current_members = [member for member in channel.members if not member.bot]
        for member in current_members:
            await grant_voice_room_member_connect(channel, member)
        room["lock_member_ids"] = [member.id for member in current_members]
    else:
        for user_id in previous_ids:
            member = guild.get_member(user_id)
            if member:
                await clear_voice_room_member_connect_override(channel, member)
        room["lock_member_ids"] = []

    room["locked"] = locked
    store.save()


async def delete_voice_room(
    guild: discord.Guild,
    channel_id: int,
    reason: str,
    actor_id: Optional[int] = None,
) -> None:
    voice_cfg = get_voice_room_cfg(guild.id)
    room = voice_cfg.get("temporary_channels", {}).pop(str(channel_id), None)
    channel = guild.get_channel(int(channel_id))
    if room is None and not isinstance(channel, discord.VoiceChannel):
        return
    if room is not None:
        store.save()

    if isinstance(channel, discord.VoiceChannel):
        try:
            await channel.delete(reason=reason)
        except discord.NotFound:
            pass
        except discord.HTTPException:
            if room is not None:
                voice_cfg["temporary_channels"][str(channel_id)] = room
                store.save()
            return

    fields = [("채널", f"`{channel_id}`", True), ("사유", clamp_text(reason), False)]
    if room:
        fields.insert(1, ("소유자", f"<@{room.get('owner_id')}> / `{room.get('owner_id')}`", True))
    if actor_id:
        fields.append(("실행자", f"<@{actor_id}> / `{actor_id}`", True))
    await send_guild_log(guild, "임시 통화방 삭제", discord.Color.red(), fields)


async def verify_voice_room_not_empty_soon(guild_id: int, channel_id: int) -> None:
    for delay in (1.5, 3.0):
        await asyncio.sleep(delay)
        guild = bot.get_guild(guild_id)
        if guild is None:
            return
        if not is_managed_voice_room(guild_id, channel_id):
            return
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.VoiceChannel):
            await delete_voice_room(guild, channel_id, "임시 통화방 상태 불일치 정리")
            return
        current_members = [value for value in channel.members if not value.bot]
        if not current_members:
            await delete_voice_room(guild, channel_id, "생성 직후 빈 임시 통화방 자동 정리")
            return


async def transfer_voice_room_owner(
    guild: discord.Guild,
    channel: discord.VoiceChannel,
    room: dict,
    new_owner: discord.Member,
    actor_id: Optional[int],
    automatic: bool,
) -> None:
    old_owner_id = int(room["owner_id"])
    room["owner_id"] = new_owner.id
    order = voice_room_join_order(room, channel)
    room["join_order"] = [new_owner.id] + [user_id for user_id in order if user_id != new_owner.id]

    if room.get("locked"):
        await grant_voice_room_member_connect(channel, new_owner)
        lock_ids = [int(value) for value in room.get("lock_member_ids", [])]
        if new_owner.id not in lock_ids:
            lock_ids.append(new_owner.id)
        room["lock_member_ids"] = lock_ids

    await sync_voice_room_block_overwrites(guild, channel, room, previous_owner_id=old_owner_id)
    store.save()
    await update_voice_room_control_panel(guild, channel, room)
    try:
        await channel.send(
            content=f"<@{new_owner.id}>",
            embed=make_embed(
                "통화방 소유권 변경",
                f"통화방 소유자가 <@{old_owner_id}> 님에서 <@{new_owner.id}> 님으로 변경되었습니다.",
                discord.Color.green(),
            ),
            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False, replied_user=False),
        )
    except discord.HTTPException:
        pass

    await send_guild_log(
        guild,
        "통화방 소유권 변경",
        discord.Color.green(),
        [
            ("채널", channel.mention, True),
            ("이전 소유자", f"<@{old_owner_id}> / `{old_owner_id}`", True),
            ("새 소유자", f"{new_owner.mention} / `{new_owner.id}`", True),
            ("방식", "자동 이전" if automatic else "소유자 직접 이전", True),
            ("실행자", f"<@{actor_id}> / `{actor_id}`" if actor_id else "자동 처리", True),
        ],
    )


async def create_temporary_voice_room(member: discord.Member) -> None:
    guild = member.guild
    voice_cfg = get_voice_room_cfg(guild.id)
    category_id = voice_cfg.get("category_id")
    creator_channel_id = voice_cfg.get("creator_channel_id")
    if not category_id or not creator_channel_id:
        return

    category = guild.get_channel(int(category_id))
    creator_channel = guild.get_channel(int(creator_channel_id))
    if not isinstance(category, discord.CategoryChannel) or not isinstance(creator_channel, discord.VoiceChannel):
        return
    if not member.voice or member.voice.channel is None or member.voice.channel.id != creator_channel.id:
        return

    key = (guild.id, member.id)
    if key in voice_room_creation_in_progress:
        return
    voice_room_creation_in_progress.add(key)

    channel: Optional[discord.VoiceChannel] = None
    try:
        channel_name = sanitize_voice_room_name(f"{member.display_name}님의 채널")
        blocked_members = []
        for blocked_id in get_blocked_user_ids(guild.id, member.id):
            blocked_member = guild.get_member(int(blocked_id))
            if blocked_member and not blocked_member.bot and blocked_member.id != member.id:
                blocked_members.append(blocked_member)

        create_kwargs = {
            "name": channel_name,
            "category": category,
            "user_limit": get_voice_room_default_limit(voice_cfg),
            "reason": f"임시 통화방 생성: {member} / {member.id}",
        }
        if blocked_members:
            overwrites = dict(category.overwrites)
            for blocked_member in blocked_members:
                overwrite = overwrites.get(blocked_member, discord.PermissionOverwrite())
                overwrite.view_channel = False
                overwrite.connect = False
                overwrites[blocked_member] = overwrite
            create_kwargs["overwrites"] = overwrites

        channel = await guild.create_voice_channel(**create_kwargs)
        room = {
            "owner_id": member.id,
            "created_at": utc_now_iso(),
            "panel_message_id": None,
            "locked": False,
            "status_text": None,
            "join_order": [member.id],
            "lock_member_ids": [],
            "blocked_user_ids": [],
        }
        voice_cfg["temporary_channels"][str(channel.id)] = room
        store.save()

        # 채널 생성 대기 중 유저가 이미 생성 채널을 이탈한 경우 즉시 정리
        fresh_member = guild.get_member(member.id) or member
        if not fresh_member.voice or fresh_member.voice.channel is None or fresh_member.voice.channel.id != creator_channel.id:
            await delete_voice_room(guild, channel.id, "통화방 생성 중 유저가 생성 채널을 이탈하여 즉시 삭제")
            return

        try:
            await fresh_member.move_to(channel, reason="통화방 생성 후 자동 이동")
        except discord.HTTPException as exc:
            await delete_voice_room(guild, channel.id, f"유저 이동 실패로 생성 취소: {exc}")
            return

        # 이동 직후 빠르게 이탈해 이미 삭제된 경우 추가 패널/로그 생략
        if not is_managed_voice_room(guild.id, channel.id):
            return

        try:
            panel_message = await channel.send(
                content=member.mention,
                embed=build_voice_room_control_embed(guild, channel, room),
                view=VoiceRoomControlView(False),
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False, replied_user=False),
            )
            if is_managed_voice_room(guild.id, channel.id):
                room["panel_message_id"] = panel_message.id
                store.save()
        except discord.HTTPException:
            pass

        if not is_managed_voice_room(guild.id, channel.id):
            return

        await send_guild_log(
            guild,
            "임시 통화방 생성",
            discord.Color.green(),
            [
                ("소유자", f"{member.mention} / `{member.id}`", True),
                ("채널", channel.mention, True),
                ("카테고리", f"`{category.name}` / `{category.id}`", True),
            ],
        )
        asyncio.create_task(verify_voice_room_not_empty_soon(guild.id, channel.id))
    except discord.HTTPException as exc:
        try:
            await creator_channel.send(
                content=member.mention,
                embed=make_embed(
                    "통화방 생성 실패",
                    f"통화방을 만들거나 이동시키지 못했습니다. 관리자에게 문의해주세요.\n`{exc}`",
                    discord.Color.red(),
                ),
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False, replied_user=False),
                delete_after=20,
            )
        except discord.HTTPException:
            pass
        await send_guild_log(
            guild,
            "임시 통화방 생성 실패",
            discord.Color.red(),
            [("대상", f"{member.mention} / `{member.id}`", True), ("오류", clamp_text(str(exc)), False)],
        )
        if channel:
            await delete_voice_room(guild, channel.id, "통화방 생성 과정 오류 정리")
    finally:
        voice_room_creation_in_progress.discard(key)


async def handle_voice_room_member_join(member: discord.Member, channel: discord.VoiceChannel, room: dict) -> None:
    if member.bot:
        return
    if voice_room_user_should_be_hidden(member.guild.id, room, member.id):
        try:
            await set_voice_room_hidden_override(channel, member, True, "차단된 유저 통화방 진입 차단")
        except discord.HTTPException:
            pass
        try:
            await member.move_to(None, reason="차단된 임시 통화방 진입 차단")
        except discord.HTTPException:
            pass
        return
    order = voice_room_join_order(room, channel)
    if member.id not in order:
        order.append(member.id)
    room["join_order"] = order

    if room.get("locked"):
        await grant_voice_room_member_connect(channel, member)
        lock_ids = [int(value) for value in room.get("lock_member_ids", [])]
        if member.id not in lock_ids:
            lock_ids.append(member.id)
        room["lock_member_ids"] = lock_ids

    store.save()
    await update_voice_room_control_panel(member.guild, channel, room)


async def handle_voice_room_member_leave(member: discord.Member, channel: discord.VoiceChannel, room: dict) -> None:
    order = [int(value) for value in room.get("join_order", []) if int(value) != member.id]
    room["join_order"] = order
    current_members = [value for value in channel.members if not value.bot]

    if not current_members:
        await delete_voice_room(member.guild, channel.id, "통화방에 남은 유저가 없어 자동 삭제")
        return

    if member.id == int(room["owner_id"]):
        current_ids = {value.id for value in current_members}
        next_owner_id = next((user_id for user_id in order if user_id in current_ids), None)
        if next_owner_id is None:
            next_owner_id = current_members[0].id
        next_owner = member.guild.get_member(int(next_owner_id))
        if next_owner:
            await transfer_voice_room_owner(member.guild, channel, room, next_owner, None, automatic=True)
            return

    store.save()
    await update_voice_room_control_panel(member.guild, channel, room)


async def restore_temporary_voice_rooms() -> None:
    for guild in bot.guilds:
        voice_cfg = get_voice_room_cfg(guild.id)
        changed = False
        for channel_id_str, room in list(voice_cfg.get("temporary_channels", {}).items()):
            if "blocked_user_ids" not in room:
                room["blocked_user_ids"] = []
                changed = True
            channel = guild.get_channel(int(channel_id_str))
            if not isinstance(channel, discord.VoiceChannel):
                voice_cfg["temporary_channels"].pop(channel_id_str, None)
                changed = True
                continue

            members = [member for member in channel.members if not member.bot]
            if not members:
                await delete_voice_room(guild, channel.id, "봇 재시작 후 빈 임시 통화방 정리")
                continue

            owner_id = int(room.get("owner_id", 0))
            if owner_id not in {member.id for member in members}:
                order = voice_room_join_order(room, channel)
                next_owner_id = order[0] if order else members[0].id
                next_owner = guild.get_member(next_owner_id)
                if next_owner:
                    await transfer_voice_room_owner(guild, channel, room, next_owner, None, automatic=True)
            else:
                voice_room_join_order(room, channel)
                await sync_voice_room_block_overwrites(guild, channel, room)
                await update_voice_room_control_panel(guild, channel, room)
            changed = True

        if changed:
            store.save()


async def send_voice_room_panel_message(interaction: discord.Interaction) -> None:
    if not interaction.guild:
        return

    voice_cfg = get_voice_room_cfg(interaction.guild.id)
    category_id = voice_cfg.get("category_id")
    creator_channel_id = voice_cfg.get("creator_channel_id")
    panel_channel_id = voice_cfg.get("panel_channel_id")
    if not category_id or not creator_channel_id or not panel_channel_id:
        await interaction.response.send_message(
            embed=make_embed("설정 필요", "먼저 통화방 생성 카테고리, 생성용 음성 채널, 안내 패널 텍스트 채널을 모두 설정해주세요.", discord.Color.red()),
            ephemeral=True,
        )
        return

    category = interaction.guild.get_channel(int(category_id))
    creator_channel = interaction.guild.get_channel(int(creator_channel_id))
    panel_channel = interaction.guild.get_channel(int(panel_channel_id))
    if not isinstance(category, discord.CategoryChannel) or not isinstance(creator_channel, discord.VoiceChannel):
        await interaction.response.send_message(
            embed=make_embed("채널 오류", "설정된 카테고리 또는 통화방 생성 음성 채널을 찾을 수 없습니다.", discord.Color.red()),
            ephemeral=True,
        )
        return
    if panel_channel is None or not is_text_sendable_channel(interaction.guild, panel_channel):
        await interaction.response.send_message(
            embed=make_embed("채널 오류", "설정된 안내 패널 텍스트 채널을 찾을 수 없거나 메시지를 보낼 수 없습니다.", discord.Color.red()),
            ephemeral=True,
        )
        return
    if creator_channel.category_id != category.id:
        await interaction.response.send_message(
            embed=make_embed("배치 오류", "통화방 생성 음성 채널을 설정된 카테고리 아래로 이동한 뒤 다시 시도해주세요.", discord.Color.red()),
            ephemeral=True,
        )
        return

    try:
        message = await panel_channel.send(
            embed=build_voice_room_create_panel_embed(voice_cfg),
            view=VoiceRoomCreatePanelView(str(voice_cfg.get("panel_button_label", "도움말"))),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as exc:
        await interaction.response.send_message(
            embed=make_embed("발송 실패", f"텍스트 채널에 안내 패널을 보내지 못했습니다.\n`{exc}`", discord.Color.red()),
            ephemeral=True,
        )
        return

    voice_cfg["panel_message_id"] = message.id
    store.save()
    await interaction.response.send_message(
        embed=make_embed("통화방 안내 패널 발송 완료", f"{panel_channel.mention} 채널에 안내 패널을 보냈습니다.", discord.Color.green()),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    await send_guild_log(
        interaction.guild,
        "통화방 안내 패널 발송",
        discord.Color.green(),
        [("채널", panel_channel.mention, True), ("메시지", f"[바로가기]({message.jump_url})", False)],
    )



BOOSTER_COLOUR_PRESETS: dict[str, dict] = {
    "red": {
        "label": "빨강 계열",
        "emoji": "🔴",
        "colors": [
            ("스칼렛", 0xFF2400),
            ("크림슨", 0xDC143C),
            ("루비", 0xE0115F),
            ("파이어브릭", 0xB22222),
            ("토마토", 0xFF6347),
            ("코랄 레드", 0xFF4040),
            ("인디안 레드", 0xCD5C5C),
            ("와인", 0x722F37),
            ("버건디", 0x800020),
            ("로즈우드", 0x65000B),
        ],
    },
    "orange": {
        "label": "주황 계열",
        "emoji": "🟠",
        "colors": [
            ("오렌지", 0xFFA500),
            ("다크 오렌지", 0xFF8C00),
            ("탠저린", 0xF28500),
            ("앰버", 0xFFBF00),
            ("펌킨", 0xFF7518),
            ("캐럿", 0xED9121),
            ("번트 오렌지", 0xCC5500),
            ("피치", 0xFFCBA4),
            ("애프리콧", 0xFBCEB1),
        ],
    },
    "yellow": {
        "label": "노랑 계열",
        "emoji": "🟡",
        "colors": [
            ("골드", 0xFFD700),
            ("옐로우", 0xFFFF00),
            ("레몬", 0xFFF44F),
            ("카나리아", 0xFFEF00),
            ("머스타드", 0xFFDB58),
            ("카키", 0xC3B091),
            ("샴페인", 0xF7E7CE),
            ("콘실크", 0xFFF8DC),
            ("바나나", 0xFFE135),
        ],
    },
    "green": {
        "label": "초록 계열",
        "emoji": "🟢",
        "colors": [
            ("라임", 0x00FF00),
            ("그린", 0x008000),
            ("에메랄드", 0x50C878),
            ("민트", 0x3EB489),
            ("씨 그린", 0x2E8B57),
            ("포레스트", 0x228B22),
            ("올리브", 0x808000),
            ("차트리우스", 0x7FFF00),
            ("스프링 그린", 0x00FF7F),
            ("네온 그린", 0x39FF14),
        ],
    },
    "blue": {
        "label": "파랑 계열",
        "emoji": "🔵",
        "colors": [
            ("시안", 0x00FFFF),
            ("스카이 블루", 0x87CEEB),
            ("도저 블루", 0x1E90FF),
            ("로열 블루", 0x4169E1),
            ("네이비", 0x000080),
            ("틸", 0x008080),
            ("터쿼이즈", 0x40E0D0),
            ("스틸 블루", 0x4682B4),
            ("콘플라워", 0x6495ED),
            ("애저", 0x007FFF),
        ],
    },
    "purple": {
        "label": "보라 계열",
        "emoji": "🟣",
        "colors": [
            ("바이올렛", 0x8F00FF),
            ("퍼플", 0x800080),
            ("인디고", 0x4B0082),
            ("오키드", 0xDA70D6),
            ("플럼", 0xDDA0DD),
            ("아메시스트", 0x9966CC),
            ("그레이프", 0x6F2DA8),
            ("모브", 0xE0B0FF),
            ("라벤더", 0xB57EDC),
        ],
    },
    "pink": {
        "label": "분홍 계열",
        "emoji": "🩷",
        "colors": [
            ("핑크", 0xFFC0CB),
            ("라이트 핑크", 0xFFB6C1),
            ("핫 핑크", 0xFF69B4),
            ("딥 핑크", 0xFF1493),
            ("로즈", 0xFF007F),
            ("마젠타", 0xFF00FF),
            ("푸시아", 0xFF00FF),
            ("살몬 핑크", 0xFF91A4),
            ("버블검", 0xFFC1CC),
            ("스트로베리", 0xFC5A8D),
        ],
    },
    "neutral": {
        "label": "무채색",
        "emoji": "⚪",
        "colors": [
            ("화이트", 0xFFFFFF),
            ("실버", 0xC0C0C0),
            ("라이트 그레이", 0xD3D3D3),
            ("그레이", 0x808080),
            ("슬레이트", 0x708090),
            ("다크 그레이", 0x404040),
            ("차콜", 0x36454F),
            ("블랙", 0x010101),
        ],
    },
    "other": {
        "label": "기타 계열",
        "emoji": "🎨",
        "colors": [
            ("브라운", 0x8B4513),
            ("초콜릿", 0xD2691E),
            ("탄", 0xD2B48C),
            ("베이지", 0xF5F5DC),
            ("브론즈", 0xCD7F32),
            ("코퍼", 0xB87333),
            ("아쿠아", 0x00FFFF),
            ("민트 블루", 0xAAF0D1),
            ("네온 핑크", 0xFF10F0),
            ("일렉트릭 블루", 0x7DF9FF),
        ],
    },
}


def get_booster_cfg(guild_id: int) -> dict:
    return store.guild(guild_id)["booster_role"]


def get_welcome_cfg(guild_id: int) -> dict:
    return store.guild(guild_id)["welcome"]


def booster_role_entry(guild_id: int, user_id: int) -> Optional[dict]:
    return get_booster_cfg(guild_id).get("roles", {}).get(str(user_id))


def member_is_boosting(member: discord.Member) -> bool:
    return member.premium_since is not None


def booster_feature_enabled(guild: discord.Guild, feature: str) -> bool:
    return feature in set(getattr(guild, "features", []) or [])


def booster_role_icon_available(guild: discord.Guild) -> bool:
    return booster_feature_enabled(guild, "ROLE_ICONS")


def booster_enhanced_colors_available(guild: discord.Guild) -> bool:
    return booster_feature_enabled(guild, "ENHANCED_ROLE_COLORS")


def booster_boost_count(guild_id: int, user_id: int) -> int:
    cfg = get_booster_cfg(guild_id)
    try:
        value = int(cfg.get("boost_counts", {}).get(str(user_id), 1))
    except (TypeError, ValueError):
        value = 1
    return max(1, min(99, value))


def booster_color_hex(value: int) -> str:
    return f"#{max(0, min(0xFFFFFF, int(value))):06X}"


def booster_color_rgb(value: int) -> tuple[int, int, int]:
    value = max(0, min(0xFFFFFF, int(value)))
    return (value >> 16) & 0xFF, (value >> 8) & 0xFF, value & 0xFF


def booster_color_rgb_text(value: int) -> str:
    r, g, b = booster_color_rgb(value)
    return f"{r}, {g}, {b}"


def parse_booster_color(value: str) -> int:
    text = str(value).strip()
    if not text:
        raise ValueError("색상을 입력해주세요.")

    hex_match = re.fullmatch(r"#?([0-9a-fA-F]{6})", text)
    if hex_match:
        return int(hex_match.group(1), 16)

    rgb_match = re.fullmatch(
        r"(?:rgb\s*\(\s*)?(\d{1,3})\s*[, ]\s*(\d{1,3})\s*[, ]\s*(\d{1,3})\s*\)?",
        text,
        re.IGNORECASE,
    )
    if rgb_match:
        red, green, blue = (int(rgb_match.group(index)) for index in range(1, 4))
        if not all(0 <= component <= 255 for component in [red, green, blue]):
            raise ValueError("RGB 값은 각각 0~255 범위여야 합니다.")
        return (red << 16) | (green << 8) | blue

    raise ValueError(
        "색상은 HEX 또는 RGB 형식으로 입력해주세요.\n"
        "예: `#FF1493`, `FF1493`, `255, 20, 147`, `rgb(255, 20, 147)`"
    )


def find_booster_preview_font_path() -> Optional[str]:
    cached = getattr(find_booster_preview_font_path, "_cached", None)
    if cached is not None:
        return cached or None

    candidates = [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJKkr-Regular.otf",
        "/usr/share/fonts/opentype/noto/NotoSansKR-Regular.otf",
        "/usr/share/fonts/truetype/noto/NotoSansKR-Regular.ttf",
        "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
        "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf",
        "/usr/share/fonts/truetype/unfonts-core/UnDotum.ttf",
        "/usr/share/fonts/truetype/unfonts-core/UnBatang.ttf",
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            setattr(find_booster_preview_font_path, "_cached", candidate)
            return candidate

    font_root = Path("/usr/share/fonts")
    preferred_tokens = [
        "notosanscjk",
        "notosanskr",
        "nanumgothic",
        "nanumsquare",
        "undotum",
        "unbatang",
    ]
    if font_root.is_dir():
        for token in preferred_tokens:
            for path in font_root.rglob("*"):
                if not path.is_file():
                    continue
                lowered = path.name.lower().replace("-", "").replace("_", "")
                if token in lowered and path.suffix.lower() in {".ttf", ".otf", ".ttc"}:
                    result = str(path)
                    setattr(find_booster_preview_font_path, "_cached", result)
                    return result

    setattr(find_booster_preview_font_path, "_cached", "")
    return None


def load_booster_preview_fonts(large_size: int, small_size: int):
    try:
        from PIL import ImageFont
    except ImportError:
        return None, None, False

    font_path = find_booster_preview_font_path()
    if font_path:
        try:
            return (
                ImageFont.truetype(font_path, large_size),
                ImageFont.truetype(font_path, small_size),
                True,
            )
        except OSError:
            pass

    return ImageFont.load_default(), ImageFont.load_default(), False


def build_booster_palette_preview_file(category: str) -> Optional[discord.File]:
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None

    info = BOOSTER_COLOUR_PRESETS.get(category)
    if not info:
        return None

    colors = list(info.get("colors", []))
    columns = 2
    rows = (len(colors) + columns - 1) // columns
    width = 980
    header_height = 92
    row_height = 92
    bottom_padding = 28
    height = header_height + rows * row_height + bottom_padding

    image = Image.new("RGB", (width, height), (30, 31, 34))
    draw = ImageDraw.Draw(image)
    title_font, text_font, has_korean_font = load_booster_preview_fonts(34, 24)
    if title_font is None or text_font is None:
        return None

    title = str(info.get("label", "색상 미리보기")) if has_korean_font else "Colour palette preview"
    draw.text((34, 24), title, font=title_font, fill=(242, 243, 245))

    for index, (name, value) in enumerate(colors):
        column = index % columns
        row = index // columns
        card_x = 28 + column * 480
        card_y = header_height + row * row_height
        swatch_x1 = card_x
        swatch_y1 = card_y + 12
        swatch_x2 = card_x + 116
        swatch_y2 = card_y + 74
        rgb = booster_color_rgb(value)

        draw.rounded_rectangle(
            (swatch_x1, swatch_y1, swatch_x2, swatch_y2),
            radius=12,
            fill=rgb,
            outline=(78, 80, 88),
            width=2,
        )

        label = str(name) if has_korean_font else booster_color_hex(value)
        draw.text((card_x + 138, card_y + 12), label, font=text_font, fill=(242, 243, 245))
        draw.text(
            (card_x + 138, card_y + 46),
            f"{booster_color_hex(value)} / RGB {booster_color_rgb_text(value)}",
            font=text_font,
            fill=(181, 186, 193),
        )

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    buffer.seek(0)
    return discord.File(buffer, filename="booster_colour_palette.png")


def build_booster_panel_embed(guild: discord.Guild) -> discord.Embed:
    booster_cfg = get_booster_cfg(guild.id)
    description = str(booster_cfg.get("panel_description", "")).strip()
    status_lines = (
        f"역할 이미지 : **{'ON' if booster_role_icon_available(guild) else 'OFF'}**\n"
        f"그라데이션 / 홀로그램 : **{'ON' if booster_enhanced_colors_available(guild) else 'OFF'}**"
    )
    if description:
        description = f"{description}\n\n{status_lines}"
    else:
        description = status_lines

    return discord.Embed(
        title=str(booster_cfg.get("panel_title", "서버 부스터 전용 역할")),
        description=description[:4096],
        color=discord.Color.fuchsia(),
    )


async def refresh_booster_public_panel(guild: discord.Guild) -> None:
    cfg = get_booster_cfg(guild.id)
    channel_id = cfg.get("panel_channel_id")
    message_id = cfg.get("panel_message_id")
    if not channel_id or not message_id:
        return

    channel = guild.get_channel(int(channel_id))
    if not isinstance(channel, discord.TextChannel):
        return

    try:
        message = await channel.fetch_message(int(message_id))
    except discord.NotFound:
        cfg["panel_message_id"] = None
        store.save()
        return
    except (discord.Forbidden, discord.HTTPException):
        return

    try:
        await message.edit(
            embed=build_booster_panel_embed(guild),
            view=BoosterRolePanelView(),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except (discord.Forbidden, discord.HTTPException):
        return


def booster_since_text(member: Optional[discord.Member]) -> str:
    if not member or not member.premium_since:
        return "확인 불가"
    timestamp = int(member.premium_since.timestamp())
    return f"<t:{timestamp}:D> (<t:{timestamp}:R>)"


def booster_sort_records(guild: discord.Guild) -> list[tuple[int, discord.Role, discord.Member, int]]:
    cfg = get_booster_cfg(guild.id)
    records: list[tuple[int, discord.Role, discord.Member, int]] = []
    for user_id_str, entry in cfg.get("roles", {}).items():
        try:
            user_id = int(user_id_str)
            role_id = int(entry.get("role_id"))
        except (TypeError, ValueError):
            continue
        role = guild.get_role(role_id)
        member = guild.get_member(user_id)
        if role is None or member is None or not member_is_boosting(member):
            continue
        records.append((user_id, role, member, booster_boost_count(guild.id, user_id)))

    max_dt = datetime.max.replace(tzinfo=timezone.utc)
    records.sort(
        key=lambda item: (
            -item[3],
            item[2].premium_since or max_dt,
            item[0],
        )
    )
    return records


def booster_sorted_members(guild: discord.Guild) -> list[discord.Member]:
    members = [member for member in guild.members if member_is_boosting(member) and member.id != OWNER_ID]
    max_dt = datetime.max.replace(tzinfo=timezone.utc)
    members.sort(
        key=lambda member: (
            -booster_boost_count(guild.id, member.id),
            member.premium_since or max_dt,
            member.id,
        )
    )
    return members


def escape_booster_supporter_name(value: str) -> str:
    text = str(value).replace("\\", "\\\\")
    for token in ["*", "_", "~", "`", "|", ">"]:
        text = text.replace(token, f"\\{token}")
    return text


def build_booster_supporter_list_text(guild: discord.Guild) -> str:
    items: list[str] = []
    for member in booster_sorted_members(guild):
        boost_count = booster_boost_count(guild.id, member.id)
        name = f"{escape_booster_supporter_name(member.name)}님"
        if boost_count >= 2:
            name = f"**{name}**"
        items.append(name)
    return ", ".join(items) if items else "현재 서버를 부스트 중인 유저가 없습니다."


async def reorder_booster_roles(guild: discord.Guild, reason: str = "부스터 전용 역할 자동 정렬") -> bool:
    premium_role = guild.premium_subscriber_role
    records = booster_sort_records(guild)
    if not records:
        return True
    if premium_role is None:
        await send_guild_log(
            guild,
            "부스터 역할 정렬 실패",
            discord.Color.red(),
            [("사유", "Discord 기본 서버 부스터 역할을 찾지 못했습니다.", False)],
        )
        return False

    me = guild.me
    highest_target_position = int(premium_role.position) + len(records)
    if me and me.top_role.position <= highest_target_position:
        await send_guild_log(
            guild,
            "부스터 역할 정렬 실패",
            discord.Color.red(),
            [
                ("사유", "레좋봇 역할이 전용 역할을 배치할 위치보다 아래에 있습니다.", False),
                ("필요 위치", f"부스터 역할 위 `{len(records)}`개 슬롯", True),
            ],
        )
        return False

    positions: dict[discord.Role, int] = {}
    for index, (_, role, _, _) in enumerate(records):
        positions[role] = int(premium_role.position) + len(records) - index

    try:
        await guild.edit_role_positions(positions=positions, reason=reason)
    except (discord.Forbidden, discord.HTTPException, TypeError):
        await send_guild_log(
            guild,
            "부스터 역할 정렬 실패",
            discord.Color.red(),
            [("사유", "역할 위치 변경에 실패했습니다. 봇의 역할 순서와 역할 관리 권한을 확인해주세요.", False)],
        )
        return False
    return True


def build_booster_settings_embed(guild: discord.Guild) -> discord.Embed:
    cfg = get_booster_cfg(guild.id)
    managed_roles = cfg.get("roles", {})
    boosters = [member for member in guild.members if member_is_boosting(member)]
    embed = make_embed(
        "부스터 전용 역할 관리",
        "서버 부스터가 직접 만드는 꾸미기 전용 역할과 역할 우선순위를 관리합니다.",
    )
    embed.add_field(name="유저 패널 채널", value=channel_text(guild, cfg.get("panel_channel_id")), inline=True)
    embed.add_field(name="현재 부스터", value=f"`{len(boosters)}`명", inline=True)
    embed.add_field(name="관리 중 전용 역할", value=f"`{len(managed_roles)}`개", inline=True)
    embed.add_field(
        name="역할 이미지",
        value=f"자동 상태: **{'ON' if booster_role_icon_available(guild) else 'OFF'}**",
        inline=True,
    )
    embed.add_field(
        name="그라데이션 / 홀로그램",
        value=f"자동 상태: **{'ON' if booster_enhanced_colors_available(guild) else 'OFF'}**",
        inline=True,
    )
    embed.add_field(
        name="정렬 기준",
        value="1순위: 현재 부스트 개수 많은 순\n2순위: 현재 부스트를 더 오래 유지한 순",
        inline=False,
    )

    lines: list[str] = []
    for index, (user_id, role, member, boost_count) in enumerate(booster_sort_records(guild), start=1):
        lines.append(
            f"`{index}.` {role.mention} — <@{user_id}> / 부스트 `{boost_count}`개 / {booster_since_text(member)}"
        )
    embed.add_field(
        name="현재 전용 역할 순서",
        value=clamp_text("\n".join(lines) if lines else "아직 생성된 전용 역할이 없습니다."),
        inline=False,
    )
    embed.add_field(
        name="유저 패널 문구",
        value=clamp_text(
            f"제목: **{cfg.get('panel_title')}**\n"
            f"내용:\n{cfg.get('panel_description')}"
        ),
        inline=False,
    )
    embed.set_footer(text="개인별 부스트 개수는 Discord API에서 제공하지 않으므로 관리자가 수동으로 설정합니다.")
    return embed


def build_welcome_settings_embed(guild: discord.Guild) -> discord.Embed:
    cfg = get_welcome_cfg(guild.id)
    tracked_count = len(cfg.get("tracked_messages", {}))
    embed = make_embed(
        "신규 유저 환영 메시지",
        "신규 입장 시 일반채팅에 환영 메시지를 보내고, 72시간 안에 나가면 해당 메시지를 삭제합니다.",
    )
    embed.add_field(name="상태", value="ON" if cfg.get("enabled") else "OFF", inline=True)
    embed.add_field(name="발송 채널", value=channel_text(guild, cfg.get("channel_id")), inline=True)
    embed.add_field(name="삭제 유예", value="`72시간` 고정", inline=True)
    embed.add_field(name="현재 추적 중", value=f"`{tracked_count}`개", inline=True)
    embed.add_field(
        name="메시지 문구",
        value=clamp_text(str(cfg.get("message_template", "{user}님이 들어오셨습니다. 모두 환영해 주세요!"))),
        inline=False,
    )
    embed.set_footer(text="사용 가능 변수: {user}, {username}, {display_name}, {member_count}")
    return embed


def format_welcome_message(guild: discord.Guild, member: discord.Member, template: str) -> str:
    values = SafeTemplateDict({
        "user": member.mention,
        "username": member.name,
        "display_name": member.display_name,
        "member_count": str(guild.member_count or len(guild.members)),
    })
    try:
        return str(template).format_map(values)
    except (ValueError, IndexError):
        return str(template)


def cancel_welcome_expiry_task(guild_id: int, user_id: int) -> None:
    task = welcome_expiry_tasks.pop((guild_id, user_id), None)
    if task and not task.done():
        task.cancel()


async def welcome_expiry_worker(guild_id: int, user_id: int, delay: float) -> None:
    try:
        await asyncio.sleep(max(0.0, delay))
        while True:
            cfg = get_welcome_cfg(guild_id)
            entry = cfg.get("tracked_messages", {}).get(str(user_id))
            if not entry:
                welcome_expiry_tasks.pop((guild_id, user_id), None)
                return

            joined_ts = int(entry.get("joined_ts", 0))
            retention = int(cfg.get("retention_seconds", WELCOME_MESSAGE_RETENTION_SECONDS))
            remaining = joined_ts + retention - now_ts()
            if remaining <= 0:
                break
            await asyncio.sleep(remaining)
    except asyncio.CancelledError:
        return

    cfg["tracked_messages"].pop(str(user_id), None)
    store.save()
    welcome_expiry_tasks.pop((guild_id, user_id), None)


def schedule_welcome_expiry(guild_id: int, user_id: int) -> None:
    cfg = get_welcome_cfg(guild_id)
    entry = cfg.get("tracked_messages", {}).get(str(user_id))
    if not entry:
        return

    cancel_welcome_expiry_task(guild_id, user_id)
    joined_ts = int(entry.get("joined_ts", 0))
    retention = int(cfg.get("retention_seconds", WELCOME_MESSAGE_RETENTION_SECONDS))
    delay = joined_ts + retention - now_ts()
    if delay <= 0:
        cfg["tracked_messages"].pop(str(user_id), None)
        store.save()
        return

    welcome_expiry_tasks[(guild_id, user_id)] = asyncio.create_task(
        welcome_expiry_worker(guild_id, user_id, delay)
    )


async def send_welcome_message(member: discord.Member) -> None:
    if member.bot:
        return

    cfg = get_welcome_cfg(member.guild.id)
    if not cfg.get("enabled"):
        return
    channel_id = cfg.get("channel_id")
    if not channel_id:
        return

    channel = member.guild.get_channel(int(channel_id))
    if not isinstance(channel, discord.TextChannel):
        return

    content = format_welcome_message(
        member.guild,
        member,
        str(cfg.get("message_template", "{user}님이 들어오셨습니다. 모두 환영해 주세요!")),
    )
    try:
        message = await channel.send(
            content=content,
            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False, replied_user=False),
        )
    except discord.HTTPException:
        return

    cfg.setdefault("tracked_messages", {})[str(member.id)] = {
        "message_id": message.id,
        "channel_id": channel.id,
        "joined_ts": now_ts(),
    }
    store.save()
    schedule_welcome_expiry(member.guild.id, member.id)
    await send_guild_log(
        member.guild,
        "신규 유저 환영 메시지",
        discord.Color.green(),
        [
            ("유저", f"{member.mention} / `{member.id}`", True),
            ("채널", channel.mention, True),
            ("메시지", f"[바로가기]({message.jump_url})", False),
        ],
    )


async def delete_recent_welcome_message(guild: discord.Guild, user_id: int) -> None:
    cfg = get_welcome_cfg(guild.id)
    entry = cfg.get("tracked_messages", {}).pop(str(user_id), None)
    cancel_welcome_expiry_task(guild.id, user_id)
    if not entry:
        return

    store.save()
    joined_ts = int(entry.get("joined_ts", 0))
    retention = int(cfg.get("retention_seconds", WELCOME_MESSAGE_RETENTION_SECONDS))
    if now_ts() >= joined_ts + retention:
        return

    channel = guild.get_channel(int(entry.get("channel_id", 0)))
    deleted = False
    if isinstance(channel, discord.TextChannel):
        try:
            message = await channel.fetch_message(int(entry.get("message_id", 0)))
            await message.delete()
            deleted = True
        except discord.HTTPException:
            pass

    await send_guild_log(
        guild,
        "72시간 이내 탈퇴 환영 메시지 정리",
        discord.Color.orange(),
        [
            ("유저", f"<@{user_id}> / `{user_id}`", True),
            ("결과", "환영 메시지 삭제" if deleted else "메시지를 찾지 못했거나 이미 삭제됨", False),
        ],
    )


async def restore_welcome_tracking() -> None:
    for guild in bot.guilds:
        cfg = get_welcome_cfg(guild.id)
        changed = False
        for user_id_str, entry in list(cfg.get("tracked_messages", {}).items()):
            user_id = int(user_id_str)
            joined_ts = int(entry.get("joined_ts", 0))
            retention = int(cfg.get("retention_seconds", WELCOME_MESSAGE_RETENTION_SECONDS))
            if now_ts() >= joined_ts + retention:
                cfg["tracked_messages"].pop(user_id_str, None)
                changed = True
                continue

            member = await resolve_member(guild, user_id)
            if member is None:
                await delete_recent_welcome_message(guild, user_id)
                continue

            schedule_welcome_expiry(guild.id, user_id)

        if changed:
            store.save()


def get_onboarding_survey_cfg(guild_id: int) -> dict:
    return store.guild(guild_id)["onboarding_survey"]


def onboarding_source_label(value: Optional[str]) -> str:
    for key, label in ONBOARDING_SURVEY_SOURCES:
        if key == value:
            return label
    return str(value) if value else "미선택"


def onboarding_play_period_label(value: Optional[str]) -> str:
    for key, label in ONBOARDING_SURVEY_PLAY_PERIODS:
        if key == value:
            return label
    return str(value) if value else "미선택"


def build_onboarding_survey_public_embed(cfg: dict) -> discord.Embed:
    title = str(cfg.get("panel_title") or "신규 멤버 간단 설문 (선택)")
    description = str(cfg.get("panel_description") or "")
    embed = discord.Embed(
        title=title,
        description=description,
        color=discord.Color.blurple(),
    )
    embed.set_footer(text="선택 설문 · 제출 또는 미참여 선택 시 즉시 비공개 · 미응답 시 3일 후 자동 비공개")
    return embed


def build_onboarding_survey_settings_embed(guild: discord.Guild) -> discord.Embed:
    cfg = get_onboarding_survey_cfg(guild.id)
    enabled = bool(cfg.get("enabled"))
    channel_id = cfg.get("panel_channel_id")
    pending_count = len(cfg.get("pending_access", {}))
    response_count = len(cfg.get("responses", {}))

    privacy_status = "채널 미설정"
    if channel_id:
        channel = guild.get_channel(int(channel_id))
        if isinstance(channel, discord.TextChannel):
            everyone_ow = channel.overwrites_for(guild.default_role)
            if everyone_ow.view_channel is False:
                privacy_status = "@everyone 비공개 (정상)"
            else:
                privacy_status = "@everyone 공개 상태 (비공개 설정 권장)"
        else:
            privacy_status = "채널을 찾을 수 없음"

    embed = make_embed(
        "신규 유저 입장 설문 관리",
        "신규 입장 유저에게만 설문 채널 열람 권한을 부여하고, 고스트 멘션으로 안내합니다.\n"
        "제출·미참여 선택 시 즉시 비공개되며, 응답하지 않아도 3일(72시간) 후 자동으로 비공개 처리됩니다.",
        discord.Color.green() if enabled else discord.Color.blurple(),
    )
    embed.add_field(name="기능 상태", value="**ON**" if enabled else "**OFF**", inline=True)
    embed.add_field(name="설문 채널", value=channel_text(guild, channel_id), inline=True)
    embed.add_field(name="채널 기본 권한", value=privacy_status, inline=True)
    embed.add_field(name="현재 열람 대기(3일)", value=f"`{pending_count}`명", inline=True)
    embed.add_field(name="누적 응답 수", value=f"`{response_count}`명", inline=True)
    embed.add_field(name="재입장 기응답자", value="자동 건너뛰기", inline=True)
    embed.add_field(
        name="패널 문구",
        value=clamp_text(f"제목: **{cfg.get('panel_title')}**\n내용:\n{cfg.get('panel_description')}"),
        inline=False,
    )
    embed.set_footer(text="설문 채널은 @everyone의 '채널 보기' 권한을 꺼두고 사용하세요.")
    return embed


def build_onboarding_survey_stats_embed(guild: discord.Guild) -> discord.Embed:
    cfg = get_onboarding_survey_cfg(guild.id)
    responses: dict = cfg.get("responses", {})
    total = len(responses)
    pending_count = len(cfg.get("pending_access", {}))

    source_counts: dict[str, int] = {key: 0 for key, _ in ONBOARDING_SURVEY_SOURCES}
    period_counts: dict[str, int] = {key: 0 for key, _ in ONBOARDING_SURVEY_PLAY_PERIODS}
    other_reasons: list[tuple[int, str, str]] = []

    for user_id_str, entry in responses.items():
        if not isinstance(entry, dict):
            continue
        src = str(entry.get("source", ""))
        if src in source_counts:
            source_counts[src] += 1
        period = str(entry.get("play_period", ""))
        if period in period_counts:
            period_counts[period] += 1
        reason = str(entry.get("other_reason", "") or "").strip()
        if src == "other" and reason:
            submitted_ts = int(entry.get("submitted_ts", 0) or 0)
            other_reasons.append((submitted_ts, user_id_str, reason))

    def format_stat_lines(items: list[tuple[str, str]], counts: dict[str, int]) -> str:
        lines = []
        for key, label in items:
            count = counts.get(key, 0)
            pct = (count / total * 100.0) if total > 0 else 0.0
            bar_len = int(round(pct / 10.0)) if total > 0 else 0
            bar = "█" * bar_len + "░" * (10 - bar_len)
            lines.append(f"`{bar}` **{label}**: `{count}`명 ({pct:.1f}%)")
        return "\n".join(lines)

    embed = make_embed(
        "신규 유저 입장 설문 통계",
        f"총 누적 응답: **`{total}`명** · 현재 열람 대기(3일 이내): **`{pending_count}`명**",
        discord.Color.blurple(),
    )
    embed.add_field(
        name="서버 유입 경로",
        value=format_stat_lines(ONBOARDING_SURVEY_SOURCES, source_counts),
        inline=False,
    )
    embed.add_field(
        name="게임 시작 / 복귀 시기",
        value=format_stat_lines(ONBOARDING_SURVEY_PLAY_PERIODS, period_counts),
        inline=False,
    )

    if other_reasons:
        other_reasons.sort(key=lambda item: item[0], reverse=True)
        reason_lines = [
            f"- <@{uid}>: {clamp_text(text, 80)}"
            for _, uid, text in other_reasons[:10]
        ]
        if len(other_reasons) > 10:
            reason_lines.append(f"-# 외 {len(other_reasons) - 10}건 더 있음")
        embed.add_field(
            name="최근 기타 유입 경로 사유 (최대 10건)",
            value=clamp_text("\n".join(reason_lines), 1000),
            inline=False,
        )
    else:
        embed.add_field(
            name="최근 기타 유입 경로 사유",
            value="아직 작성된 기타 사유가 없습니다.",
            inline=False,
        )
    return embed


def cancel_onboarding_survey_expiry_task(guild_id: int, user_id: int) -> None:
    task = onboarding_survey_expiry_tasks.pop((guild_id, user_id), None)
    if task and not task.done():
        task.cancel()


async def revoke_onboarding_survey_access(
    guild: discord.Guild,
    user_id: int,
    reason: str,
    channel_id_override: Optional[int] = None,
) -> bool:
    cfg = get_onboarding_survey_cfg(guild.id)
    entry = cfg.get("pending_access", {}).pop(str(user_id), None)
    cancel_onboarding_survey_expiry_task(guild.id, user_id)
    if entry is not None:
        store.save()

    target_channel_id = channel_id_override
    if target_channel_id is None and isinstance(entry, dict):
        target_channel_id = entry.get("channel_id")
    if target_channel_id is None:
        target_channel_id = cfg.get("panel_channel_id")
    if not target_channel_id:
        return False

    channel = guild.get_channel(int(target_channel_id))
    if not isinstance(channel, discord.TextChannel):
        return False

    target = guild.get_member(user_id) or discord.Object(id=user_id)
    try:
        await channel.set_permissions(target, overwrite=None, reason=reason)
        return True
    except discord.HTTPException:
        return False


async def onboarding_survey_expiry_worker(guild_id: int, user_id: int, delay: float) -> None:
    try:
        await asyncio.sleep(max(0.0, delay))
        while True:
            cfg = get_onboarding_survey_cfg(guild_id)
            entry = cfg.get("pending_access", {}).get(str(user_id))
            if not entry:
                onboarding_survey_expiry_tasks.pop((guild_id, user_id), None)
                return

            granted_ts = int(entry.get("granted_ts", 0))
            retention = int(cfg.get("retention_seconds", ONBOARDING_SURVEY_RETENTION_SECONDS))
            remaining = granted_ts + retention - now_ts()
            if remaining <= 0:
                break
            await asyncio.sleep(remaining)
    except asyncio.CancelledError:
        return

    onboarding_survey_expiry_tasks.pop((guild_id, user_id), None)
    guild = bot.get_guild(guild_id)
    if guild is not None:
        await revoke_onboarding_survey_access(guild, user_id, "입장 설문 3일(72시간) 만료 자동 비공개")
    else:
        cfg = get_onboarding_survey_cfg(guild_id)
        if cfg.get("pending_access", {}).pop(str(user_id), None) is not None:
            store.save()


def schedule_onboarding_survey_expiry(guild_id: int, user_id: int) -> None:
    cfg = get_onboarding_survey_cfg(guild_id)
    entry = cfg.get("pending_access", {}).get(str(user_id))
    if not entry:
        return

    cancel_onboarding_survey_expiry_task(guild_id, user_id)
    granted_ts = int(entry.get("granted_ts", 0))
    retention = int(cfg.get("retention_seconds", ONBOARDING_SURVEY_RETENTION_SECONDS))
    delay = granted_ts + retention - now_ts()
    if delay <= 0:
        guild = bot.get_guild(guild_id)
        if guild is not None:
            asyncio.create_task(
                revoke_onboarding_survey_access(guild, user_id, "입장 설문 3일(72시간) 만료 자동 비공개")
            )
        else:
            cfg["pending_access"].pop(str(user_id), None)
            store.save()
        return

    onboarding_survey_expiry_tasks[(guild_id, user_id)] = asyncio.create_task(
        onboarding_survey_expiry_worker(guild_id, user_id, delay)
    )


async def grant_onboarding_survey_access(member: discord.Member) -> None:
    if member.bot:
        return

    cfg = get_onboarding_survey_cfg(member.guild.id)
    if not cfg.get("enabled"):
        return

    # 이미 설문을 제출한 재입장 유저는 건너뜀
    if str(member.id) in cfg.get("responses", {}):
        return

    channel_id = cfg.get("panel_channel_id")
    if not channel_id:
        return

    channel = member.guild.get_channel(int(channel_id))
    if not isinstance(channel, discord.TextChannel):
        return

    try:
        await channel.set_permissions(
            member,
            view_channel=True,
            read_message_history=True,
            send_messages=False,
            reason="신규 유저 입장 설문 채널 열람 허용 (72시간)",
        )
    except discord.HTTPException:
        return

    cfg.setdefault("pending_access", {})[str(member.id)] = {
        "channel_id": channel.id,
        "granted_ts": now_ts(),
    }
    store.save()
    schedule_onboarding_survey_expiry(member.guild.id, member.id)

    try:
        ghost_ping = await channel.send(
            content=member.mention,
            allowed_mentions=discord.AllowedMentions(
                users=[member],
                roles=False,
                everyone=False,
                replied_user=False,
            ),
        )
        await ghost_ping.delete()
    except discord.HTTPException:
        pass


async def handle_onboarding_survey_member_leave(guild: discord.Guild, user_id: int) -> None:
    cfg = get_onboarding_survey_cfg(guild.id)
    if str(user_id) not in cfg.get("pending_access", {}):
        return
    await revoke_onboarding_survey_access(guild, user_id, "유저 탈퇴로 입장 설문 열람 권한 정리")


async def restore_onboarding_survey_state() -> None:
    for guild in bot.guilds:
        cfg = get_onboarding_survey_cfg(guild.id)
        responses = cfg.get("responses", {})
        retention = int(cfg.get("retention_seconds", ONBOARDING_SURVEY_RETENTION_SECONDS))
        for user_id_str, entry in list(cfg.get("pending_access", {}).items()):
            user_id = int(user_id_str)
            granted_ts = int(entry.get("granted_ts", 0))
            if user_id_str in responses:
                await revoke_onboarding_survey_access(guild, user_id, "봇 재시작 정리: 기제출 유저 권한 회수")
                continue
            if now_ts() >= granted_ts + retention:
                await revoke_onboarding_survey_access(guild, user_id, "봇 재시작 정리: 입장 설문 72시간 만료")
                continue
            member = await resolve_member(guild, user_id)
            if member is None:
                await revoke_onboarding_survey_access(guild, user_id, "봇 재시작 정리: 탈퇴 유저 권한 회수")
                continue
            schedule_onboarding_survey_expiry(guild.id, user_id)


async def send_onboarding_survey_panel_message(interaction: discord.Interaction) -> None:
    if not interaction.guild:
        return

    cfg = get_onboarding_survey_cfg(interaction.guild.id)
    channel_id = cfg.get("panel_channel_id")
    if not channel_id:
        await interaction.response.send_message(
            embed=make_embed("설문 채널 미설정", "먼저 설문 전용 채널을 선택해주세요.", discord.Color.orange()),
            ephemeral=True,
        )
        return

    channel = interaction.guild.get_channel(int(channel_id))
    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message(
            embed=make_embed("채널 오류", "설정된 설문 채널을 찾을 수 없습니다.", discord.Color.red()),
            ephemeral=True,
        )
        return

    try:
        message = await channel.send(
            embed=build_onboarding_survey_public_embed(cfg),
            view=OnboardingSurveyPanelView(),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as exc:
        await interaction.response.send_message(
            embed=make_embed("패널 발송 실패", f"설문 패널을 보내지 못했습니다.\n`{exc}`", discord.Color.red()),
            ephemeral=True,
        )
        return

    cfg["panel_message_id"] = message.id
    store.save()
    await interaction.response.send_message(
        embed=make_embed(
            "설문 패널 발송 완료",
            f"{channel.mention}에 신규 유저 입장 설문 패널을 보냈습니다.",
            discord.Color.green(),
        ),
        ephemeral=True,
    )


async def edit_booster_role_colors(
    role: discord.Role,
    primary: int,
    secondary: Optional[int],
    tertiary: Optional[int],
    reason: str,
) -> discord.Role:
    primary = max(0, min(0xFFFFFF, int(primary)))
    secondary = max(0, min(0xFFFFFF, int(secondary))) if secondary is not None else None
    tertiary = max(0, min(0xFFFFFF, int(tertiary))) if tertiary is not None else None

    kwargs = {
        "colour": discord.Colour(primary),
        "secondary_colour": discord.Colour(secondary) if secondary is not None else None,
        "tertiary_colour": discord.Colour(tertiary) if tertiary is not None else None,
        "reason": reason,
    }
    try:
        return await role.edit(**kwargs)
    except TypeError:
        if secondary is not None or tertiary is not None:
            raise RuntimeError(
                "현재 서버의 discord.py가 고급 역할 색상을 지원하지 않습니다. discord.py 2.6 이상으로 업데이트해주세요."
            )
        return await role.edit(colour=discord.Colour(primary), reason=reason)


async def apply_booster_role_colors(
    guild: discord.Guild,
    user_id: int,
    style: str,
    primary: int,
    secondary: Optional[int],
    tertiary: Optional[int],
    actor_id: int,
) -> tuple[bool, str]:
    member = await resolve_member(guild, user_id)
    if not member or not member_is_boosting(member):
        return False, "현재 서버를 부스트 중인 멤버만 전용 역할을 사용할 수 있습니다."

    cfg = get_booster_cfg(guild.id)
    entry = cfg.get("roles", {}).get(str(user_id))
    if not entry:
        return False, "먼저 `전용 역할 생성` 버튼으로 역할을 만들어주세요."

    role = guild.get_role(int(entry.get("role_id", 0)))
    if role is None:
        cfg["roles"].pop(str(user_id), None)
        store.save()
        return False, "기존 전용 역할을 찾을 수 없습니다. 다시 생성해주세요."

    if style in {"gradient", "holographic"}:
        if not booster_enhanced_colors_available(guild):
            return False, "현재 서버에서 그라데이션/홀로그램 역할 색상을 사용할 수 없습니다."

    if style == "solid":
        secondary = None
        tertiary = None
    elif style == "gradient":
        if secondary is None:
            return False, "그라데이션의 2번 색상이 설정되지 않았습니다."
        tertiary = None
    elif style == "holographic":
        primary = BOOSTER_HOLOGRAPHIC_PRIMARY
        secondary = BOOSTER_HOLOGRAPHIC_SECONDARY
        tertiary = BOOSTER_HOLOGRAPHIC_TERTIARY
    else:
        return False, "알 수 없는 역할 색상 방식입니다."

    try:
        edited_role = await edit_booster_role_colors(
            role,
            primary,
            secondary,
            tertiary,
            f"부스터 전용 역할 색상 변경: {member} / {member.id}",
        )
    except (discord.Forbidden, discord.HTTPException, RuntimeError) as exc:
        return False, str(exc)

    entry["role_id"] = edited_role.id
    entry["style"] = style
    entry["primary_color"] = int(primary)
    entry["secondary_color"] = int(secondary) if secondary is not None else None
    entry["tertiary_color"] = int(tertiary) if tertiary is not None else None
    store.save()

    await send_guild_log(
        guild,
        "부스터 전용 역할 색상 변경",
        discord.Color.blurple(),
        [
            ("대상", f"{member.mention} / `{member.id}`", True),
            ("역할", edited_role.mention, True),
            ("방식", style, True),
            ("1번 색상", f"`{booster_color_hex(primary)}` / `{booster_color_rgb_text(primary)}`", True),
            (
                "2번 색상",
                f"`{booster_color_hex(secondary)}` / `{booster_color_rgb_text(secondary)}`" if secondary is not None else "없음",
                True,
            ),
            ("실행자", f"<@{actor_id}> / `{actor_id}`", True),
        ],
    )
    return True, "역할 색상을 적용했습니다."


def interpolate_booster_colour(start: tuple[int, int, int], end: tuple[int, int, int], ratio: float) -> tuple[int, int, int]:
    ratio = max(0.0, min(1.0, ratio))
    return tuple(
        int(round(start[index] + (end[index] - start[index]) * ratio))
        for index in range(3)
    )


def build_booster_colour_preview_file(
    display_name: str,
    style: str,
    primary: int,
    secondary: Optional[int],
    tertiary: Optional[int],
) -> Optional[discord.File]:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return None

    width = 920
    height = 230
    background = (30, 31, 34)
    image = Image.new("RGB", (width, height), background)
    draw = ImageDraw.Draw(image)

    font, small_font, has_korean_font = load_booster_preview_fonts(52, 25)
    if font is None or small_font is None:
        return None

    draw.ellipse((34, 53, 122, 141), fill=(88, 101, 242))
    draw.ellipse((103, 118, 124, 139), fill=(35, 165, 90))

    text_x = 152
    text_y = 58
    preview_name = display_name[:32] or "Nickname"
    if not has_korean_font and any("가" <= char <= "힣" for char in preview_name):
        preview_name = "Nickname Preview"
    try:
        bbox = draw.textbbox((text_x, text_y), preview_name, font=font)
    except (UnicodeEncodeError, OSError):
        preview_name = "Nickname Preview"
        bbox = draw.textbbox((text_x, text_y), preview_name, font=font)

    mask = Image.new("L", (width, height), 0)
    mask_draw = ImageDraw.Draw(mask)
    try:
        mask_draw.text((text_x, text_y), preview_name, font=font, fill=255)
    except (UnicodeEncodeError, OSError):
        preview_name = "Nickname Preview"
        mask_draw.text((text_x, text_y), preview_name, font=font, fill=255)

    start_rgb = booster_color_rgb(primary)
    if style == "solid":
        gradient = Image.new("RGB", (width, height), start_rgb)
    else:
        color_stops = [start_rgb]
        if secondary is not None:
            color_stops.append(booster_color_rgb(secondary))
        if tertiary is not None:
            color_stops.append(booster_color_rgb(tertiary))
        if len(color_stops) == 1:
            color_stops.append(start_rgb)

        gradient = Image.new("RGB", (width, height), start_rgb)
        gradient_draw = ImageDraw.Draw(gradient)
        left = max(0, bbox[0])
        right = max(left + 1, bbox[2])
        segments = len(color_stops) - 1
        for x in range(left, right + 1):
            overall = (x - left) / max(1, right - left)
            segment_float = overall * segments
            segment = min(segments - 1, int(segment_float))
            local_ratio = segment_float - segment
            color = interpolate_booster_colour(color_stops[segment], color_stops[segment + 1], local_ratio)
            gradient_draw.line((x, 0, x, height), fill=color)

    image.paste(gradient, (0, 0), mask)
    subtitle = "부스터 전용 역할 닉네임 색상 미리보기" if has_korean_font else "Booster role nickname colour preview"
    draw.text((152, 131), subtitle, font=small_font, fill=(181, 186, 193))
    draw.text(
        (152, 169),
        f"{booster_color_hex(primary)} / RGB {booster_color_rgb_text(primary)}",
        font=small_font,
        fill=(148, 155, 164),
    )

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    buffer.seek(0)
    return discord.File(buffer, filename="booster_role_colour_preview.png")


async def send_booster_colour_preview(
    interaction: discord.Interaction,
    target_user_id: int,
    style: str,
    primary: int,
    secondary: Optional[int],
    tertiary: Optional[int],
    edit_existing: bool = False,
) -> None:
    if not interaction.guild:
        return

    member = await resolve_member(interaction.guild, target_user_id)
    if not member:
        if edit_existing:
            await interaction.response.edit_message(
                embed=make_embed("미리보기 실패", "멤버 정보를 찾을 수 없습니다.", discord.Color.red()),
                view=None,
                attachments=[],
            )
        else:
            await interaction.response.send_message(
                embed=make_embed("미리보기 실패", "멤버 정보를 찾을 수 없습니다.", discord.Color.red()),
                ephemeral=True,
            )
        return

    if style == "holographic":
        primary = BOOSTER_HOLOGRAPHIC_PRIMARY
        secondary = BOOSTER_HOLOGRAPHIC_SECONDARY
        tertiary = BOOSTER_HOLOGRAPHIC_TERTIARY

    style_labels = {
        "solid": "단색",
        "gradient": "그라데이션",
        "holographic": "홀로그램",
    }
    description = (
        f"대상: **{member.display_name}**\n"
        f"방식: **{style_labels.get(style, style)}**\n"
        f"1번 색상: `{booster_color_hex(primary)}` / RGB `{booster_color_rgb_text(primary)}`"
    )
    if secondary is not None:
        description += f"\n2번 색상: `{booster_color_hex(secondary)}` / RGB `{booster_color_rgb_text(secondary)}`"
    if style == "holographic":
        description += "\n\n홀로그램은 Discord가 정한 고정 색상 조합으로 적용됩니다."

    embed = discord.Embed(
        title="역할 색상 미리보기",
        description=description,
        color=discord.Color(primary),
    )
    embed.set_footer(text="이미지 미리보기와 Discord 실제 닉네임 렌더링은 약간 다를 수 있습니다.")
    if find_booster_preview_font_path() is None:
        embed.add_field(
            name="한글 글꼴 없음",
            value=(
                "현재 서버에 한글 미리보기용 글꼴이 없어 닉네임은 영문 대체 문구로 표시됩니다. "
                "`sudo apt install fonts-noto-cjk` 설치 후 봇을 재시작하면 실제 한글 닉네임으로 표시됩니다."
            ),
            inline=False,
        )

    preview_file = build_booster_colour_preview_file(
        member.display_name,
        style,
        primary,
        secondary,
        tertiary,
    )
    view = BoosterColorConfirmView(
        target_user_id,
        style,
        primary,
        secondary,
        tertiary,
    )

    if preview_file:
        embed.set_image(url="attachment://booster_role_colour_preview.png")
    else:
        font_path = find_booster_preview_font_path()
        if font_path is None:
            preview_reason = (
                "서버에 한글 글꼴이 없어 닉네임 이미지 미리보기를 만들 수 없습니다. "
                "`sudo apt install fonts-noto-cjk` 설치 후 봇을 재시작해주세요."
            )
        else:
            preview_reason = "서버에 Pillow가 설치되지 않아 이미지 미리보기는 생략됩니다. HEX/RGB 값은 정상 적용됩니다."
        embed.add_field(name="이미지 미리보기", value=preview_reason, inline=False)

    if edit_existing:
        await interaction.response.edit_message(
            embed=embed,
            view=view,
            attachments=[preview_file] if preview_file else [],
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    kwargs = {
        "embed": embed,
        "view": view,
        "ephemeral": True,
        "allowed_mentions": discord.AllowedMentions.none(),
    }
    if preview_file:
        kwargs["file"] = preview_file

    if interaction.response.is_done():
        await interaction.followup.send(**kwargs)
    else:
        await interaction.response.send_message(**kwargs)


async def show_booster_gradient_color_step(
    interaction: discord.Interaction,
    user_id: int,
    slot: int,
    primary: int,
    secondary: int,
    edit_existing: bool,
) -> None:
    if slot == 1:
        title = "그라데이션 색상 설정 · 1/2"
        description = (
            "먼저 **1번 색상**을 선택하세요. 선택이 끝나면 바로 2번 색상 선택으로 이어집니다.\n\n"
            f"현재 1번: `{booster_color_hex(primary)}`\n"
            f"현재 2번: `{booster_color_hex(secondary)}`"
        )
        color = primary
    else:
        title = "그라데이션 색상 설정 · 2/2"
        description = (
            "이제 **2번 색상**을 선택하세요. 선택이 끝나면 최종 그라데이션 미리보기가 표시됩니다.\n\n"
            f"선택한 1번: `{booster_color_hex(primary)}`\n"
            f"현재 2번: `{booster_color_hex(secondary)}`"
        )
        color = secondary

    embed = discord.Embed(
        title=title,
        description=description,
        color=discord.Color(color),
    )
    view = BoosterColorCategoryView(user_id, "gradient", slot, primary, secondary)

    if edit_existing:
        await interaction.response.edit_message(
            embed=embed,
            view=view,
            attachments=[],
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    await interaction.response.send_message(
        embed=embed,
        view=view,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


def normalize_booster_role_icon(data: bytes) -> bytes:
    if not data:
        raise ValueError("이미지 파일이 비어 있습니다.")

    try:
        from PIL import Image
    except ImportError:
        if len(data) > 1024 * 1024:
            raise ValueError("1MB가 넘는 이미지는 Pillow 설치 후 사용할 수 있습니다.")
        return data

    try:
        source = Image.open(io.BytesIO(data))
        source = source.convert("RGBA")
        source.thumbnail((256, 256))
        output = io.BytesIO()
        source.save(output, format="PNG", optimize=True)
        return output.getvalue()
    except Exception as exc:
        raise ValueError(f"이미지를 처리할 수 없습니다: {exc}") from exc


async def apply_booster_role_icon(
    interaction: discord.Interaction,
    attachment: discord.Attachment,
    target_user_id: int,
) -> None:
    if not interaction.guild:
        return

    guild = interaction.guild
    cfg = get_booster_cfg(guild.id)
    if not booster_role_icon_available(guild):
        message = "현재 서버에서 역할 이미지 기능을 사용할 수 없습니다."
        if interaction.response.is_done():
            await interaction.followup.send(embed=make_embed("사용 불가", message, discord.Color.orange()), ephemeral=True)
        else:
            await interaction.response.send_message(embed=make_embed("사용 불가", message, discord.Color.orange()), ephemeral=True)
        return

    member = await resolve_member(guild, target_user_id)
    if not member or not member_is_boosting(member):
        message = "현재 서버를 부스트 중인 멤버만 사용할 수 있습니다."
        if interaction.response.is_done():
            await interaction.followup.send(embed=make_embed("사용 불가", message, discord.Color.orange()), ephemeral=True)
        else:
            await interaction.response.send_message(embed=make_embed("사용 불가", message, discord.Color.orange()), ephemeral=True)
        return

    entry = cfg.get("roles", {}).get(str(target_user_id))
    role = guild.get_role(int(entry.get("role_id", 0))) if entry else None
    if role is None:
        message = "먼저 전용 역할을 생성해주세요."
        if interaction.response.is_done():
            await interaction.followup.send(embed=make_embed("역할 없음", message, discord.Color.orange()), ephemeral=True)
        else:
            await interaction.response.send_message(embed=make_embed("역할 없음", message, discord.Color.orange()), ephemeral=True)
        return

    filename = str(getattr(attachment, "filename", "")).lower()
    content_type = str(getattr(attachment, "content_type", "") or "").lower()
    if not (
        content_type in {"image/png", "image/jpeg", "image/jpg"}
        or filename.endswith((".png", ".jpg", ".jpeg"))
    ):
        message = "PNG 또는 JPG/JPEG 이미지만 사용할 수 있습니다."
        if interaction.response.is_done():
            await interaction.followup.send(embed=make_embed("파일 형식 오류", message, discord.Color.red()), ephemeral=True)
        else:
            await interaction.response.send_message(embed=make_embed("파일 형식 오류", message, discord.Color.red()), ephemeral=True)
        return

    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True, thinking=True)

    try:
        raw = await attachment.read()
        icon_bytes = normalize_booster_role_icon(raw)
        edited_role = await role.edit(
            display_icon=icon_bytes,
            reason=f"부스터 전용 역할 이미지 변경: {member} / {member.id}",
        )
    except (discord.Forbidden, discord.HTTPException, ValueError) as exc:
        await interaction.followup.send(
            embed=make_embed("이미지 적용 실패", clamp_text(str(exc), 3500), discord.Color.red()),
            ephemeral=True,
        )
        return

    entry["role_id"] = edited_role.id
    entry["has_icon"] = True
    store.save()
    await interaction.followup.send(
        embed=make_embed("역할 이미지 적용 완료", f"{edited_role.mention} 역할 이미지를 변경했습니다.", discord.Color.green()),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    await send_guild_log(
        guild,
        "부스터 전용 역할 이미지 변경",
        discord.Color.blurple(),
        [
            ("대상", f"{member.mention} / `{member.id}`", True),
            ("역할", edited_role.mention, True),
        ],
    )


async def remove_booster_role_icon(guild: discord.Guild, user_id: int, actor_id: Optional[int]) -> tuple[bool, str]:
    cfg = get_booster_cfg(guild.id)
    entry = cfg.get("roles", {}).get(str(user_id))
    if not entry:
        return False, "전용 역할이 없습니다."

    role = guild.get_role(int(entry.get("role_id", 0)))
    if role is None:
        return False, "전용 역할을 찾을 수 없습니다."

    try:
        edited_role = await role.edit(
            display_icon=None,
            reason=f"부스터 전용 역할 이미지 제거: {user_id}",
        )
    except (discord.Forbidden, discord.HTTPException, ValueError) as exc:
        return False, str(exc)

    entry["role_id"] = edited_role.id
    entry["has_icon"] = False
    store.save()
    await send_guild_log(
        guild,
        "부스터 전용 역할 이미지 제거",
        discord.Color.orange(),
        [
            ("대상", f"<@{user_id}> / `{user_id}`", True),
            ("역할", edited_role.mention, True),
            ("실행자", f"<@{actor_id}> / `{actor_id}`" if actor_id else "자동 처리", True),
        ],
    )
    return True, "역할 이미지를 삭제했습니다."


async def delete_booster_role_for_user(
    guild: discord.Guild,
    user_id: int,
    reason: str,
    clear_boost_count: bool = True,
    actor_id: Optional[int] = None,
    log_title: str = "부스터 전용 역할 자동 삭제",
) -> None:
    cfg = get_booster_cfg(guild.id)
    entry = cfg.get("roles", {}).get(str(user_id))
    role = None
    if entry:
        try:
            role = guild.get_role(int(entry.get("role_id", 0)))
        except (TypeError, ValueError):
            role = None

    if role is not None:
        try:
            await role.delete(reason=reason)
        except (discord.Forbidden, discord.HTTPException):
            await send_guild_log(
                guild,
                "부스터 전용 역할 삭제 실패",
                discord.Color.red(),
                [
                    ("대상", f"<@{user_id}> / `{user_id}`", True),
                    ("역할", role.mention, True),
                    ("사유", reason, False),
                ],
            )
            return

    cfg.get("roles", {}).pop(str(user_id), None)
    if clear_boost_count:
        cfg.get("boost_counts", {}).pop(str(user_id), None)
    store.save()
    log_fields = [
        ("대상", f"<@{user_id}> / `{user_id}`", True),
        ("사유", reason, False),
    ]
    if actor_id is not None:
        log_fields.append(("실행자", f"<@{actor_id}> / `{actor_id}`", True))
    await send_guild_log(
        guild,
        log_title,
        discord.Color.orange(),
        log_fields,
    )


async def create_booster_role_for_member(
    interaction: discord.Interaction,
    role_name: str,
    primary_color: int,
) -> None:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return

    guild = interaction.guild
    member = interaction.user
    if not member_is_boosting(member):
        await interaction.response.send_message(
            embed=make_embed("사용 불가", "현재 이 서버를 부스트 중인 멤버만 전용 역할을 만들 수 있습니다.", discord.Color.orange()),
            ephemeral=True,
        )
        return

    cfg = get_booster_cfg(guild.id)
    existing = cfg.get("roles", {}).get(str(member.id))
    if existing:
        role = guild.get_role(int(existing.get("role_id", 0)))
        if role:
            await interaction.response.send_message(
                embed=make_embed("이미 생성됨", f"이미 전용 역할이 있습니다: {role.mention}", discord.Color.orange()),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        cfg.get("roles", {}).pop(str(member.id), None)

    clean_role_name = re.sub(r"[\r\n\t]+", " ", str(role_name)).strip()[:100]
    if not clean_role_name:
        await interaction.response.send_message(
            embed=make_embed("역할 이름 오류", "역할 이름을 입력해주세요.", discord.Color.red()),
            ephemeral=True,
        )
        return
    if clean_role_name in {"@everyone", "@here"}:
        await interaction.response.send_message(
            embed=make_embed("이름 사용 불가", "`@everyone`, `@here`는 역할 이름으로 사용할 수 없습니다.", discord.Color.red()),
            ephemeral=True,
        )
        return

    primary_color = max(0, min(0xFFFFFF, int(primary_color)))
    me = guild.me
    premium_role = guild.premium_subscriber_role
    if not me or not me.guild_permissions.manage_roles:
        await interaction.response.send_message(
            embed=make_embed("권한 부족", "레좋봇에 `역할 관리` 권한이 필요합니다.", discord.Color.red()),
            ephemeral=True,
        )
        return
    if premium_role is None:
        await interaction.response.send_message(
            embed=make_embed("역할 확인 실패", "Discord 기본 서버 부스터 역할을 찾을 수 없습니다.", discord.Color.red()),
            ephemeral=True,
        )
        return
    if me.top_role <= premium_role:
        await interaction.response.send_message(
            embed=make_embed("역할 순서 오류", "레좋봇 역할을 Discord 서버 부스터 역할보다 위로 올려주세요.", discord.Color.red()),
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    role: Optional[discord.Role] = None
    try:
        role = await guild.create_role(
            name=clean_role_name,
            permissions=discord.Permissions.none(),
            colour=discord.Colour(primary_color),
            hoist=True,
            mentionable=False,
            reason=f"서버 부스터 전용 역할 생성: {member} / {member.id}",
        )
        await member.add_roles(role, reason="서버 부스터 전용 역할 지급")
    except (discord.Forbidden, discord.HTTPException, TypeError) as exc:
        if role is not None:
            try:
                await role.delete(reason="부스터 전용 역할 지급 실패 정리")
            except discord.HTTPException:
                pass
        await interaction.followup.send(
            embed=make_embed("역할 생성 실패", clamp_text(str(exc), 3500), discord.Color.red()),
            ephemeral=True,
        )
        return

    cfg.setdefault("boost_counts", {}).setdefault(str(member.id), 1)
    cfg.setdefault("roles", {})[str(member.id)] = {
        "role_id": role.id,
        "created_at": utc_now_iso(),
        "style": "solid",
        "primary_color": primary_color,
        "secondary_color": None,
        "tertiary_color": None,
        "hoist": True,
        "has_icon": False,
    }
    store.save()
    reordered = await reorder_booster_roles(guild, "새 부스터 전용 역할 생성 후 정렬")
    role = guild.get_role(role.id) or role

    creation_description = (
        f"{role.mention} 역할을 만들고 지급했습니다.\n"
        f"역할 이름: **{role.name}**\n"
        f"역할 색상: `{booster_color_hex(primary_color)}` / RGB `{booster_color_rgb_text(primary_color)}`\n\n"
        "기본적으로 온라인 멤버와 구분되며, 이후 패널에서 이름·색상·이미지·색상 스타일을 다시 수정할 수 있습니다."
    )
    if not reordered:
        creation_description += (
            "\n\n⚠️ 역할 자동 정렬에는 실패했습니다. "
            "관리자에게 레좋봇 역할 위치와 `역할 관리` 권한 확인을 요청해주세요."
        )

    await interaction.followup.send(
        embed=make_embed(
            "전용 역할 생성 완료",
            creation_description,
            discord.Color.green() if reordered else discord.Color.orange(),
        ),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    await send_guild_log(
        guild,
        "부스터 전용 역할 생성",
        discord.Color.green(),
        [
            ("대상", f"{member.mention} / `{member.id}`", True),
            ("역할", f"{role.mention} / `{role.id}`", True),
            ("역할 이름", role.name, True),
            ("역할 색상", f"`{booster_color_hex(primary_color)}` / `{booster_color_rgb_text(primary_color)}`", True),
            ("부스트 개수", f"`{booster_boost_count(guild.id, member.id)}`개", True),
            ("부스트 시작", booster_since_text(member), True),
        ],
    )


async def sync_booster_feature_availability(guild: discord.Guild) -> None:
    cfg = get_booster_cfg(guild.id)
    icon_available = booster_role_icon_available(guild)
    enhanced_available = booster_enhanced_colors_available(guild)
    changed = False

    if bool(cfg.get("role_icon_enabled")) != icon_available:
        cfg["role_icon_enabled"] = icon_available
        changed = True
    if bool(cfg.get("enhanced_colors_enabled")) != enhanced_available:
        cfg["enhanced_colors_enabled"] = enhanced_available
        changed = True

    if changed:
        store.save()

    await refresh_booster_public_panel(guild)


async def restore_booster_state() -> None:
    for guild in bot.guilds:
        cfg = get_booster_cfg(guild.id)
        changed = False

        for user_id_str, entry in list(cfg.get("roles", {}).items()):
            user_id = int(user_id_str)
            member = await resolve_member(guild, user_id)
            role = guild.get_role(int(entry.get("role_id", 0)))

            if member is None or not member_is_boosting(member):
                await delete_booster_role_for_user(
                    guild,
                    user_id,
                    "봇 재시작 후 부스트 중단/탈퇴 상태 확인",
                    clear_boost_count=True,
                )
                continue

            if role is None:
                cfg["roles"].pop(user_id_str, None)
                changed = True
                continue

            cfg.setdefault("boost_counts", {}).setdefault(user_id_str, 1)
            if role not in member.roles:
                try:
                    await member.add_roles(role, reason="봇 재시작 후 부스터 전용 역할 복구")
                except discord.HTTPException:
                    pass

        for user_id_str in list(cfg.get("boost_counts", {}).keys()):
            member = await resolve_member(guild, int(user_id_str))
            if member is None or not member_is_boosting(member):
                cfg["boost_counts"].pop(user_id_str, None)
                changed = True

        if changed:
            store.save()

        await sync_booster_feature_availability(guild)
        await reorder_booster_roles(guild, "봇 재시작 후 부스터 전용 역할 정렬")


async def handle_booster_status_update(before: discord.Member, after: discord.Member) -> None:
    before_boosting = member_is_boosting(before)
    after_boosting = member_is_boosting(after)
    if before_boosting == after_boosting:
        return

    cfg = get_booster_cfg(after.guild.id)
    if not before_boosting and after_boosting:
        if str(after.id) in cfg.get("roles", {}):
            await delete_booster_role_for_user(
                after.guild,
                after.id,
                "새 부스트 시작 감지 전 기존 전용 역할 초기화",
                clear_boost_count=True,
            )
        cfg.setdefault("boost_counts", {})[str(after.id)] = 1
        store.save()
        recent_boost_start_log_ts[(after.guild.id, after.id)] = now_ts()
        await send_guild_log(
            after.guild,
            "서버 부스트 시작 감지",
            discord.Color.green(),
            [
                ("유저", f"{after.mention} / `{after.id}`", True),
                ("처리", "부스트 개수 기록을 1개로 새로 시작", False),
            ],
            content=f"<@{OWNER_ID}>",
            allowed_mentions=discord.AllowedMentions(
                users=[discord.Object(id=OWNER_ID)],
                roles=False,
                everyone=False,
                replied_user=False,
            ),
        )
        return

    await delete_booster_role_for_user(
        after.guild,
        after.id,
        "서버 부스트 중단 감지",
        clear_boost_count=True,
    )
    await reorder_booster_roles(after.guild, "부스트 중단 후 전용 역할 재정렬")


async def handle_booster_member_departure(guild: discord.Guild, user_id: int) -> None:
    cfg = get_booster_cfg(guild.id)
    if str(user_id) not in cfg.get("roles", {}) and str(user_id) not in cfg.get("boost_counts", {}):
        return
    await delete_booster_role_for_user(
        guild,
        user_id,
        "서버 탈퇴로 부스터 전용 역할 삭제",
        clear_boost_count=True,
    )
    await reorder_booster_roles(guild, "부스터 탈퇴 후 전용 역할 재정렬")


async def handle_booster_system_message(message: discord.Message) -> None:
    if not message.guild:
        return
    # 최초 부스트(0 -> 1) 시 on_member_update가 먼저/동시에 처리될 수 있도록 짧게 대기 후 중복 여부 확인
    await asyncio.sleep(1.5)

    raw_qty = (message.content or "").strip()
    boost_qty: Optional[int] = int(raw_qty) if raw_qty.isdigit() else None
    recent_ts = recent_boost_start_log_ts.get((message.guild.id, message.author.id), 0)
    is_recent_initial = (now_ts() - recent_ts) <= 15

    # 최초 1개 부스트로 이미 시작 로그가 발송된 경우 중복 멘션 방지
    if is_recent_initial and (boost_qty is None or boost_qty <= 1):
        return

    fields: list[tuple[str, str, bool]] = [
        ("유저", f"{message.author.mention} / `{message.author.id}`", True),
        ("채널", message.channel.mention, True),
    ]
    if boost_qty is not None and boost_qty >= 1:
        fields.append(("감지된 부스트 수", f"`{boost_qty}`개", True))
    fields.append(("시스템 메시지", f"[바로가기]({message.jump_url})", False))

    await send_guild_log(
        message.guild,
        "서버 추가 부스트 감지",
        discord.Color.green(),
        fields,
        content=f"<@{OWNER_ID}>",
        allowed_mentions=discord.AllowedMentions(
            users=[discord.Object(id=OWNER_ID)],
            roles=False,
            everyone=False,
            replied_user=False,
        ),
    )


async def send_booster_panel_message(interaction: discord.Interaction) -> None:
    if not interaction.guild:
        return

    cfg = get_booster_cfg(interaction.guild.id)
    channel_id = cfg.get("panel_channel_id")
    if not channel_id:
        await interaction.response.send_message(
            embed=make_embed("설정 필요", "먼저 부스터 역할 패널을 보낼 채널을 설정해주세요.", discord.Color.red()),
            ephemeral=True,
        )
        return

    channel = interaction.guild.get_channel(int(channel_id))
    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message(
            embed=make_embed("채널 오류", "설정된 패널 채널을 찾을 수 없습니다.", discord.Color.red()),
            ephemeral=True,
        )
        return

    try:
        message = await channel.send(
            embed=build_booster_panel_embed(interaction.guild),
            view=BoosterRolePanelView(),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as exc:
        await interaction.response.send_message(
            embed=make_embed("패널 발송 실패", clamp_text(str(exc), 3500), discord.Color.red()),
            ephemeral=True,
        )
        return

    cfg["panel_message_id"] = message.id
    store.save()
    await interaction.response.send_message(
        embed=make_embed("부스터 역할 패널 발송 완료", f"{channel.mention}에 패널을 보냈습니다.", discord.Color.green()),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    await send_guild_log(
        interaction.guild,
        "부스터 전용 역할 패널 발송",
        discord.Color.green(),
        [
            ("채널", channel.mention, True),
            ("메시지", f"[바로가기]({message.jump_url})", False),
        ],
    )


async def remove_deleted_booster_role_mapping(role: discord.Role) -> None:
    cfg = get_booster_cfg(role.guild.id)
    removed_user_id = None
    for user_id_str, entry in list(cfg.get("roles", {}).items()):
        if int(entry.get("role_id", 0)) != role.id:
            continue
        removed_user_id = int(user_id_str)
        cfg["roles"].pop(user_id_str, None)
        break

    if removed_user_id is None:
        return

    store.save()
    await send_guild_log(
        role.guild,
        "부스터 전용 역할 외부 삭제 감지",
        discord.Color.orange(),
        [
            ("유저", f"<@{removed_user_id}> / `{removed_user_id}`", True),
            ("역할", f"`{role.name}` / `{role.id}`", True),
        ],
    )



def build_overview_embed(guild: discord.Guild) -> discord.Embed:
    cfg = store.guild(guild.id)

    log_status = "활성화" if cfg["log_enabled"] else "비활성화"
    admin_bypass_status = "활성화" if cfg["admin_bypass"] else "비활성화"

    role_lines = []
    for trigger_id_str, info in cfg["role_map"].items():
        trigger_id = int(trigger_id_str)
        target_id = int(info["target_role_id"])
        label = info.get("name", "이름 없음")
        role_lines.append(f"**{label}**: {role_text(guild, trigger_id)} → {role_text(guild, target_id)}")

    if not role_lines:
        role_lines.append("아직 연결된 역할이 없습니다.")

    current = now_ts()
    active_cooldown_lines = []
    for (guild_id, user_id), end_ts in cooldowns.items():
        if guild_id != guild.id or end_ts <= current:
            continue
        attempts = cooldown_attempts.get((guild_id, user_id), 0)
        active_cooldown_lines.append(
            f"<@{user_id}> / `{user_id}`: <t:{end_ts}:R> / 시도 `{attempts}`회"
        )

    if not active_cooldown_lines:
        active_cooldown_lines.append("현재 진행 중인 쿨타임 없음")

    embed = make_embed(
        "관리자 패널",
        "아래 드롭다운에서 관리할 항목을 선택하세요. 패널은 공개지만 조작은 봇 관리자만 가능합니다.",
    )
    embed.add_field(name="로그", value=f"{log_status}\n{channel_text(guild, cfg['log_channel_id'])}", inline=True)
    embed.add_field(name="쿨타임", value=f"유저별 공유 `{cfg['cooldown_seconds']}`초", inline=True)
    embed.add_field(name="반복 제재", value=build_punishment_summary(cfg), inline=True)
    ticket_cfg = cfg["ticket"]
    archived_count = sum(1 for info in ticket_cfg["tickets"].values() if info.get("status") == "archived")
    scrim_cfg = cfg["scrim"]
    active_scrim_count = sum(1 for info in scrim_cfg["active_scrims"].values() if info.get("status") == "open")
    voice_cfg = cfg["voice_room"]
    active_voice_room_count = sum(
        1
        for channel_id_str in voice_cfg.get("temporary_channels", {})
        if isinstance(guild.get_channel(int(channel_id_str)), discord.VoiceChannel)
    )
    notification_cfg = cfg["notification"]
    smart_cfg = cfg["smart_notification"]
    user_block_cfg = cfg["user_block"]
    notification_user_count = len(notification_cfg.get("user_settings", {}))
    block_relation_count = sum(len(values) for values in user_block_cfg.get("blocked_users", {}).values())
    booster_cfg = cfg["booster_role"]
    welcome_cfg = cfg["welcome"]
    onboarding_cfg = cfg["onboarding_survey"]
    r6_drops_cfg = cfg["r6_drops"]
    managed_booster_role_count = len(booster_cfg.get("roles", {}))
    tracked_welcome_count = len(welcome_cfg.get("tracked_messages", {}))
    onboarding_pending_count = len(onboarding_cfg.get("pending_access", {}))
    onboarding_response_count = len(onboarding_cfg.get("responses", {}))

    embed.add_field(name="관리자 우회", value=admin_bypass_status, inline=True)
    embed.add_field(
        name="티켓",
        value=(
            f"생성 채널: {channel_text(guild, ticket_cfg['panel_channel_id'])}\n"
            f"다음 번호: `{ticket_number_text(int(ticket_cfg['next_number']))}`\n"
            f"보관됨: `{archived_count}`개"
        ),
        inline=True,
    )
    embed.add_field(
        name="내전",
        value=(
            f"생성 채널: {channel_text(guild, scrim_cfg['panel_channel_id'])}\n"
            f"공지 채널: {channel_text(guild, scrim_cfg['announce_channel_id'])}\n"
            f"모집중: `{active_scrim_count}`개"
        ),
        inline=True,
    )
    embed.add_field(
        name="통화방",
        value=(
            f"생성 음성 채널: {voice_channel_text(guild, voice_cfg.get('creator_channel_id'))}\n"
            f"안내 패널 채널: {channel_text(guild, voice_cfg.get('panel_channel_id'))}\n"
            f"카테고리: {category_text(guild, voice_cfg.get('category_id'))}\n"
            f"활성: `{active_voice_room_count}`개"
        ),
        inline=True,
    )
    embed.add_field(
        name="개인 알림",
        value=(
            f"설정 패널: {channel_text(guild, notification_cfg.get('panel_channel_id'))}\n"
            f"멘션 전용: {channel_text(guild, notification_cfg.get('mention_channel_id'))}\n"
            f"설정 유저: `{notification_user_count}`명"
        ),
        inline=True,
    )
    embed.add_field(
        name="스마트 알림",
        value=(
            f"설정 패널: {channel_text(guild, smart_cfg.get('panel_channel_id'))}\n"
            f"설정 유저: `{len(smart_cfg.get('user_settings', {}))}`명"
        ),
        inline=True,
    )
    embed.add_field(
        name="개인 유저 차단",
        value=(
            f"패널: {channel_text(guild, user_block_cfg.get('panel_channel_id'))}\n"
            f"차단 관계: `{block_relation_count}`개\n"
            f"유저별 최대: `{int(user_block_cfg.get('max_blocks', 20))}`명"
        ),
        inline=True,
    )
    embed.add_field(
        name="부스터 전용 역할",
        value=(
            f"패널 채널: {channel_text(guild, booster_cfg.get('panel_channel_id'))}\n"
            f"관리 역할: `{managed_booster_role_count}`개\n"
            f"이미지: **{'ON' if booster_role_icon_available(guild) else 'OFF'}** / "
            f"고급 색상: **{'ON' if booster_enhanced_colors_available(guild) else 'OFF'}**"
        ),
        inline=True,
    )
    embed.add_field(
        name="환영 메시지",
        value=(
            f"상태: **{'ON' if welcome_cfg.get('enabled') else 'OFF'}**\n"
            f"채널: {channel_text(guild, welcome_cfg.get('channel_id'))}\n"
            f"72시간 추적: `{tracked_welcome_count}`명"
        ),
        inline=True,
    )
    embed.add_field(
        name="입장 설문",
        value=(
            f"상태: **{'ON' if onboarding_cfg.get('enabled') else 'OFF'}**\n"
            f"채널: {channel_text(guild, onboarding_cfg.get('panel_channel_id'))}\n"
            f"대기 `{onboarding_pending_count}`명 / 응답 `{onboarding_response_count}`명"
        ),
        inline=True,
    )
    embed.add_field(
        name="레식 트위치 드롭스",
        value=(
            f"상태: **{'ON' if r6_drops_cfg.get('enabled') else 'OFF'}**\n"
            f"공지 채널: {channel_text(guild, r6_drops_cfg.get('channel_id'))}\n"
            f"최근 확인: "
            f"{'<t:' + str(int(r6_drops_cfg['last_checked_at'])) + ':R>' if r6_drops_cfg.get('last_checked_at') else '없음'}"
        ),
        inline=True,
    )
    embed.add_field(name="역할 연결", value=clamp_text("\n".join(role_lines)), inline=False)
    embed.add_field(name="현재 쿨타임", value=clamp_text("\n".join(active_cooldown_lines)), inline=False)
    embed.set_footer(text="/ping은 누구나 사용 가능합니다.")
    return embed


def format_allowed_mention_channels(guild: discord.Guild, channel_ids: list) -> str:
    mentions: list[str] = []
    for value in channel_ids:
        try:
            cid = int(value)
        except (TypeError, ValueError):
            continue
        channel = guild.get_channel(cid)
        mentions.append(channel.mention if channel else f"<#{cid}>")
    return ", ".join(mentions)


def format_wrong_channel_message(guild: discord.Guild, cfg: dict, author: discord.abc.User) -> str:
    template = str(
        cfg.get("wrong_channel_message", "올바르지 않은 채널입니다. {channels}에서 사용해주세요.")
        or ""
    ).strip()
    if not template:
        return ""
    channels_text = format_allowed_mention_channels(guild, cfg.get("allowed_mention_channel_ids", [])) or "지정된 채널"
    try:
        return template.format_map(
            SafeTemplateDict({
                "channels": channels_text,
                "channel": channels_text,
                "user": author.mention,
            })
        )
    except (ValueError, IndexError):
        return template


def build_roles_embed(guild: discord.Guild) -> discord.Embed:
    cfg = store.guild(guild.id)
    lines = []
    for trigger_id_str, info in cfg["role_map"].items():
        trigger_id = int(trigger_id_str)
        target_id = int(info["target_role_id"])
        label = info.get("name", "이름 없음")
        lines.append(f"**{label}**\nB: {role_text(guild, trigger_id)}\nA: {role_text(guild, target_id)}")

    if not lines:
        lines.append("아직 연결된 역할이 없습니다.")

    allowed_ids = cfg.get("allowed_mention_channel_ids", [])
    allowed_text = format_allowed_mention_channels(guild, allowed_ids) if allowed_ids else "제한 없음 (모든 채널 허용)"
    wrong_msg = str(
        cfg.get("wrong_channel_message", "올바르지 않은 채널입니다. {channels}에서 사용해주세요.")
        or ""
    ).strip()

    embed = make_embed("역할 연결 관리", "B유형 역할을 감지하면 A유형 역할을 봇이 대신 호출합니다.")
    embed.add_field(name="현재 연결", value=clamp_text("\n\n".join(lines)), inline=False)
    embed.add_field(name="호출 허용 채널", value=clamp_text(allowed_text), inline=False)
    embed.add_field(
        name="비허용 채널 안내 문구",
        value=clamp_text(wrong_msg) if wrong_msg else "안내 안 함 (무시)",
        inline=False,
    )
    embed.set_footer(text="안내 문구 사용 가능 변수: {channels}, {user}")
    return embed


def build_cooldown_embed(guild: discord.Guild) -> discord.Embed:
    cfg = store.guild(guild.id)
    current = now_ts()
    lines = []
    for (guild_id, user_id), end_ts in cooldowns.items():
        if guild_id != guild.id or end_ts <= current:
            continue
        attempts = cooldown_attempts.get((guild_id, user_id), 0)
        lines.append(f"<@{user_id}> / `{user_id}`: <t:{end_ts}:R> / 반복 `{attempts}`회")
    if not lines:
        lines.append("현재 진행 중인 쿨타임 없음")

    embed = make_embed("쿨타임 · 제재 관리")
    embed.add_field(name="쿨타임", value=f"`{cfg['cooldown_seconds']}`초 / 유저별 공유", inline=True)
    embed.add_field(name="반복 제재", value=build_punishment_summary(cfg), inline=True)
    embed.add_field(name="관리자 우회", value="활성화" if cfg["admin_bypass"] else "비활성화", inline=True)
    embed.add_field(name="현재 쿨타임", value=clamp_text("\n".join(lines)), inline=False)
    return embed


def build_log_embed(guild: discord.Guild) -> discord.Embed:
    cfg = store.guild(guild.id)
    embed = make_embed("로그 관리")
    embed.add_field(name="로그 상태", value="활성화" if cfg["log_enabled"] else "비활성화", inline=True)
    embed.add_field(name="로그 채널", value=channel_text(guild, cfg["log_channel_id"]), inline=True)
    return embed


def build_ticket_embed(guild: discord.Guild) -> discord.Embed:
    cfg = store.guild(guild.id)
    ticket_cfg = cfg["ticket"]
    tickets = ticket_cfg["tickets"]
    open_count = sum(1 for info in tickets.values() if info.get("status") == "open")
    closed_count = sum(1 for info in tickets.values() if info.get("status") == "closed")
    archived_count = sum(1 for info in tickets.values() if info.get("status") == "archived")

    embed = make_embed(
        "티켓 관리",
        "문의 / 건의 / 신고 통합 티켓 생성 메시지와 보관 티켓을 관리합니다.",
    )
    embed.add_field(name="생성 메시지 채널", value=channel_text(guild, ticket_cfg["panel_channel_id"]), inline=True)
    embed.add_field(name="보관 카테고리", value=category_text(guild, ticket_cfg["archive_category_id"]), inline=True)
    embed.add_field(name="다음 티켓 번호", value=f"`{ticket_number_text(int(ticket_cfg['next_number']))}`", inline=True)
    embed.add_field(
        name="생성 메시지",
        value=clamp_text(
            f"제목: **{ticket_cfg['panel_title']}**\n"
            f"버튼: `{ticket_cfg['panel_button_label']}`\n"
            f"내용:\n{ticket_cfg['panel_description']}",
        ),
        inline=False,
    )
    embed.add_field(
        name="티켓 첫 안내",
        value=clamp_text(
            f"제목: **{ticket_cfg['open_title']}**\n"
            f"내용:\n{ticket_cfg['open_description']}",
        ),
        inline=False,
    )
    embed.add_field(name="로컬 저장 폴더", value=f"`{ticket_cfg['archive_dir']}`", inline=True)
    embed.add_field(name="티켓 현황", value=f"열림 `{open_count}`개 / 닫힘 `{closed_count}`개 / 보관 `{archived_count}`개", inline=True)
    embed.set_footer(text="보관 티켓 전체 삭제는 정확한 동의 문구 입력 후 실행됩니다.")
    return embed


def build_admin_embed(guild: discord.Guild) -> discord.Embed:
    cfg = store.guild(guild.id)
    lines = [f"<@{admin_id}> / `{admin_id}`" for admin_id in cfg["admins"]]
    embed = make_embed("봇 관리자 관리")
    embed.add_field(name="관리자 목록", value=clamp_text("\n".join(lines)), inline=False)
    embed.add_field(name="관리자 우회", value="활성화" if cfg["admin_bypass"] else "비활성화", inline=True)
    return embed


def build_system_embed(guild: discord.Guild, bot: discord.Client) -> discord.Embed:
    latency_ms = round(bot.latency * 1000)
    embed = make_embed("시스템")
    embed.add_field(name="서버", value=f"{guild.name}\n`{guild.id}`", inline=True)
    embed.add_field(name="봇 지연시간", value=f"`{latency_ms}ms`", inline=True)
    embed.add_field(name="허용 서버", value=f"`{allowed_guild_id()}`" if allowed_guild_id() else "제한 없음", inline=False)
    return embed


def build_bot_presence_embed(guild: discord.Guild) -> discord.Embed:
    cfg = get_bot_presence_cfg(guild.id)
    status_key = str(cfg.get("status") or "online")
    status_emoji, status_label, _ = BOT_PRESENCE_STATUS_INFO.get(
        status_key,
        BOT_PRESENCE_STATUS_INFO["online"],
    )
    activity_type = str(cfg.get("activity_type") or "playing")
    activity_emoji, activity_label = BOT_PRESENCE_ACTIVITY_INFO.get(
        activity_type,
        BOT_PRESENCE_ACTIVITY_INFO["playing"],
    )
    activity_text = str(cfg.get("activity_text") or "").strip()

    embed = make_embed(
        "봇 상태 관리",
        "레좋봇의 표시 상태와 활동 문구를 변경합니다. 변경 내용은 봇 재시작 후에도 유지됩니다.",
    )
    embed.add_field(
        name="온라인 상태",
        value=f"{status_emoji} **{status_label}**",
        inline=True,
    )
    embed.add_field(
        name="활동 상태",
        value=(
            f"{activity_emoji} **{activity_label}** · {activity_text}"
            if activity_text
            else "설정 안 됨"
        ),
        inline=False,
    )
    if status_key == "invisible":
        embed.set_footer(text="오프라인 표시를 선택하면 봇은 작동 중이어도 멤버 목록에서 오프라인으로 보입니다.")
    return embed


async def edit_panel(interaction: discord.Interaction, embed: discord.Embed, view: discord.ui.View) -> None:
    if interaction.response.is_done():
        await interaction.message.edit(embed=embed, view=view)
    else:
        await interaction.response.edit_message(embed=embed, view=view)


async def safe_edit_panel(message: Optional[discord.Message], guild: discord.Guild) -> None:
    if not message:
        return
    try:
        await message.edit(embed=build_overview_embed(guild), view=AdminHomeView())
    except discord.HTTPException:
        pass


async def send_no_permission(interaction: discord.Interaction) -> None:
    embed = make_embed("권한 없음", "이 패널은 봇 관리자만 조작할 수 있습니다.", discord.Color.red())
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True)


class AdminOnlyView(discord.ui.View):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.guild:
            return False
        if not is_admin(interaction.guild.id, interaction.user.id):
            await send_no_permission(interaction)
            return False
        return True


def is_ticket_staff(interaction: discord.Interaction) -> bool:
    if not interaction.guild:
        return False
    if is_admin(interaction.guild.id, interaction.user.id):
        return True
    if isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator:
        return True
    return False


class TicketStaffOnlyView(discord.ui.View):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not is_ticket_staff(interaction):
            embed = make_embed("권한 없음", "티켓 관리는 서버 관리자만 사용할 수 있습니다.", discord.Color.red())
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
            return False
        return True


class PanelSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(label="현황", description="전체 설정과 현재 쿨타임을 봅니다.", value="overview", emoji="📌"),
            discord.SelectOption(label="역할 연결", description="B유형 → A유형 역할 연결을 관리합니다.", value="roles", emoji="🔔"),
            discord.SelectOption(label="시간표별 알림", description="요일/시간 설정과 개인 멘션 전용 채널을 관리합니다.", value="notification", emoji="🕒"),
            discord.SelectOption(label="스마트 알림", description="게임/통화방/상태 및 수신 간격 설정을 관리합니다.", value="smart_notification", emoji="🧠"),
            discord.SelectOption(label="개인 유저 차단", description="유저별 전역 차단 패널을 관리합니다.", value="user_block", emoji="🚫"),
            discord.SelectOption(label="쿨타임 · 제재", description="쿨타임, 반복 제재, 관리자 우회를 관리합니다.", value="cooldown", emoji="⏱️"),
            discord.SelectOption(label="로그", description="로그 채널과 로그 ON/OFF를 관리합니다.", value="log", emoji="🧾"),
            discord.SelectOption(label="티켓", description="티켓 생성 메시지와 보관 티켓을 관리합니다.", value="ticket", emoji="🎫"),
            discord.SelectOption(label="내전", description="내전 생성 패널과 모집 알림을 관리합니다.", value="scrim", emoji="⚔️"),
            discord.SelectOption(label="통화방", description="임시 통화방 생성과 관리 기능을 설정합니다.", value="voice_room", emoji="🔊"),
            discord.SelectOption(label="부스터 전용 역할", description="서버 부스터 개인 역할과 우선순위를 관리합니다.", value="booster_role", emoji="💎"),
            discord.SelectOption(label="환영 메시지", description="신규 입장 환영 메시지와 72시간 삭제를 관리합니다.", value="welcome", emoji="👋"),
            discord.SelectOption(label="입장 설문", description="신규 유저 선택 설문 채널과 통계를 관리합니다.", value="onboarding_survey", emoji="📋"),
            discord.SelectOption(label="레식 드롭스", description="트위치 드롭스 감지, 공지 채널 및 멘션을 관리합니다.", value="r6_drops", emoji="🎁"),
            discord.SelectOption(label="관리자", description="봇 관리자 추가/제거를 관리합니다.", value="admin", emoji="🛡️"),
            discord.SelectOption(label="봇 상태", description="온라인 상태와 활동 문구를 변경합니다.", value="bot_presence", emoji="🤖"),
            discord.SelectOption(label="시스템", description="지연시간과 서버 제한 설정을 봅니다.", value="system", emoji="⚙️"),
        ]
        super().__init__(
            placeholder="관리할 항목을 선택하세요.",
            options=options,
            custom_id="mention_proxy_panel:select",
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        value = self.values[0]
        if value == "overview":
            await edit_panel(interaction, build_overview_embed(interaction.guild), AdminHomeView())
        elif value == "roles":
            await edit_panel(interaction, build_roles_embed(interaction.guild), RolesView())
        elif value == "notification":
            await edit_panel(interaction, build_notification_settings_embed(interaction.guild), NotificationSettingsView())
        elif value == "smart_notification":
            await edit_panel(interaction, build_smart_notification_settings_embed(interaction.guild), SmartNotificationSettingsView())
        elif value == "user_block":
            await edit_panel(interaction, build_user_block_settings_embed(interaction.guild), UserBlockSettingsView())
        elif value == "cooldown":
            await edit_panel(interaction, build_cooldown_embed(interaction.guild), CooldownView())
        elif value == "log":
            await edit_panel(interaction, build_log_embed(interaction.guild), LogView())
        elif value == "ticket":
            await edit_panel(interaction, build_ticket_embed(interaction.guild), TicketSettingsView())
        elif value == "scrim":
            await edit_panel(interaction, build_scrim_settings_embed(interaction.guild), ScrimSettingsView())
        elif value == "voice_room":
            await edit_panel(interaction, build_voice_room_settings_embed(interaction.guild), VoiceRoomSettingsView())
        elif value == "booster_role":
            await edit_panel(interaction, build_booster_settings_embed(interaction.guild), BoosterSettingsView())
        elif value == "welcome":
            await edit_panel(interaction, build_welcome_settings_embed(interaction.guild), WelcomeSettingsView())
        elif value == "onboarding_survey":
            await edit_panel(interaction, build_onboarding_survey_settings_embed(interaction.guild), OnboardingSurveySettingsView())
        elif value == "r6_drops":
            await edit_panel(interaction, r6_drops_status_embed(interaction.guild), R6DropsSettingsView())
        elif value == "admin":
            await edit_panel(interaction, build_admin_embed(interaction.guild), BotAdminView())
        elif value == "bot_presence":
            await edit_panel(interaction, build_bot_presence_embed(interaction.guild), BotPresenceSettingsView())
        elif value == "system":
            await edit_panel(interaction, build_system_embed(interaction.guild, bot), SystemView())


import warning_panel

class AdminHomeView(AdminOnlyView):
    @discord.ui.button(label="경고 관리", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_home:warnings", row=1)
    async def warnings_menu(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await warning_panel.menu(interaction)

    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(PanelSelect())

    @discord.ui.button(label="새로고침", style=discord.ButtonStyle.primary, custom_id="mention_proxy_home:refresh", row=1)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await edit_panel(interaction, build_overview_embed(interaction.guild), AdminHomeView())


class LogChannelSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__(timeout=300)
        self.panel_message = panel_message
        self.add_item(LogChannelSelect())

    @discord.ui.button(label="ID 직접 입력", style=discord.ButtonStyle.secondary, row=1)
    async def manual(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(LogChannelModal(self.panel_message))


class LogChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="로그를 보낼 채널을 선택하세요.",
            channel_types=TEXT_CHANNEL_SELECT_TYPES,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        channel = self.values[0]
        if not is_text_sendable_channel(interaction.guild, channel):
            await interaction.response.send_message(embed=make_embed("채널 오류", "메시지를 보낼 수 있는 텍스트/공지 채널만 선택할 수 있습니다. 목록에 안 보이면 ID 직접 입력을 사용해주세요.", discord.Color.red()), ephemeral=True)
            return

        channel_id = selected_channel_id(channel)
        if channel_id is None:
            await interaction.response.send_message(embed=make_embed("채널 오류", "선택한 채널 ID를 읽을 수 없습니다. ID 직접 입력을 사용해주세요.", discord.Color.red()), ephemeral=True)
            return

        cfg = store.guild(interaction.guild.id)
        cfg["log_channel_id"] = channel_id
        cfg["log_enabled"] = True
        store.save()

        await interaction.response.edit_message(
            embed=make_embed("로그 채널 설정 완료", f"로그 채널: {selected_channel_mention(channel)}\n로그 상태: 활성화", discord.Color.green()),
            view=None,
        )
        await safe_category_refresh(self.view.panel_message, interaction.guild, "log")


class RoleLinkSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__(timeout=300)
        self.panel_message = panel_message
        self.trigger_role_id: Optional[int] = None
        self.target_role_id: Optional[int] = None
        self.add_item(RoleLinkRoleSelect("trigger"))
        self.add_item(RoleLinkRoleSelect("target"))

    def build_embed(self, guild: discord.Guild) -> discord.Embed:
        trigger_text = role_text(guild, self.trigger_role_id) if self.trigger_role_id else "선택 안 됨"
        target_text = role_text(guild, self.target_role_id) if self.target_role_id else "선택 안 됨"
        embed = make_embed("역할 연결 선택", "B유형 역할과 A유형 역할을 선택한 뒤 이름을 입력해 저장하세요. 선택 메뉴에 역할이 안 보이면 `ID 직접 입력`을 사용하세요.")
        embed.add_field(name="B유형 역할", value=trigger_text, inline=True)
        embed.add_field(name="A유형 역할", value=target_text, inline=True)
        return embed

    @discord.ui.button(label="이름 입력 후 저장", style=discord.ButtonStyle.success, row=3)
    async def save(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        if self.trigger_role_id is None or self.target_role_id is None:
            await interaction.response.send_message(embed=make_embed("선택 필요", "B유형 역할과 A유형 역할을 모두 선택해주세요.", discord.Color.red()), ephemeral=True)
            return
        await interaction.response.send_modal(RoleLinkNameModal(self.panel_message, self.trigger_role_id, self.target_role_id))

    @discord.ui.button(label="ID 직접 입력", style=discord.ButtonStyle.secondary, row=3)
    async def manual(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(RoleLinkIdModal(self.panel_message))

    @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary, row=3)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(embed=make_embed("취소됨", "역할 연결을 취소했습니다."), view=None)


class RoleLinkRoleSelect(discord.ui.RoleSelect):
    def __init__(self, role_kind: str):
        self.role_kind = role_kind
        placeholder = "B유형 역할을 선택하세요."
        if role_kind == "target":
            placeholder = "A유형 역할을 선택하세요."
        super().__init__(placeholder=placeholder, min_values=1, max_values=1, row=1 if role_kind == "trigger" else 2)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        role = self.values[0]
        if self.role_kind == "trigger":
            self.view.trigger_role_id = role.id
        else:
            self.view.target_role_id = role.id

        await interaction.response.edit_message(embed=self.view.build_embed(interaction.guild), view=self.view)


class RoleUnlinkSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__(timeout=300)
        self.panel_message = panel_message
        self.add_item(RoleUnlinkRoleSelect())

    @discord.ui.button(label="ID 직접 입력", style=discord.ButtonStyle.secondary, row=1)
    async def manual(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(RoleUnlinkModal(self.panel_message))


class RoleUnlinkRoleSelect(discord.ui.RoleSelect):
    def __init__(self):
        super().__init__(placeholder="연결을 해제할 B유형 역할을 선택하세요.", min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        role = self.values[0]
        cfg = store.guild(interaction.guild.id)
        removed = cfg["role_map"].pop(str(role.id), None)
        store.save()

        if removed:
            embed = make_embed("역할 연결 해제 완료", f"{role.mention} 연결을 해제했습니다.", discord.Color.green())
        else:
            embed = make_embed("연결 없음", f"{role.mention} 역할은 연결되어 있지 않습니다.", discord.Color.orange())

        await interaction.response.edit_message(embed=embed, view=None, allowed_mentions=discord.AllowedMentions.none())
        await safe_category_refresh(self.view.panel_message, interaction.guild, "roles")


class TicketPanelChannelSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__(timeout=300)
        self.panel_message = panel_message
        self.add_item(TicketPanelChannelSelect())

    @discord.ui.button(label="ID 직접 입력", style=discord.ButtonStyle.secondary, row=1)
    async def manual(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(TicketPanelChannelIdModal(self.panel_message))


class TicketPanelChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="티켓 생성 메시지를 보낼 채널을 선택하세요.",
            channel_types=TEXT_CHANNEL_SELECT_TYPES,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        channel = self.values[0]
        if not is_text_sendable_channel(interaction.guild, channel):
            await interaction.response.send_message(embed=make_embed("채널 오류", "메시지를 보낼 수 있는 텍스트/공지 채널만 선택할 수 있습니다. 목록에 안 보이면 ID 직접 입력을 사용해주세요.", discord.Color.red()), ephemeral=True)
            return

        channel_id = selected_channel_id(channel)
        if channel_id is None:
            await interaction.response.send_message(embed=make_embed("채널 오류", "선택한 채널 ID를 읽을 수 없습니다. ID 직접 입력을 사용해주세요.", discord.Color.red()), ephemeral=True)
            return

        ticket_cfg = get_ticket_cfg(interaction.guild.id)
        ticket_cfg["panel_channel_id"] = channel_id
        store.save()

        await interaction.response.edit_message(
            embed=make_embed("티켓 생성 채널 설정 완료", f"생성 메시지 채널: {selected_channel_mention(channel)}", discord.Color.green()),
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await safe_category_refresh(self.view.panel_message, interaction.guild, "ticket")


class TicketArchiveCategorySelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__(timeout=300)
        self.panel_message = panel_message
        self.add_item(TicketArchiveCategorySelect())

    @discord.ui.button(label="ID 직접 입력", style=discord.ButtonStyle.secondary, row=1)
    async def manual(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(TicketArchiveCategoryModal(self.panel_message))


class TicketArchiveCategorySelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="티켓 보관 카테고리를 선택하세요.",
            channel_types=CATEGORY_CHANNEL_SELECT_TYPES,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        category = self.values[0]
        if not is_category_channel(interaction.guild, category):
            await interaction.response.send_message(embed=make_embed("카테고리 오류", "카테고리만 선택할 수 있습니다.", discord.Color.red()), ephemeral=True)
            return

        category_id = selected_channel_id(category)
        if category_id is None:
            await interaction.response.send_message(embed=make_embed("카테고리 오류", "선택한 카테고리 ID를 읽을 수 없습니다. ID 직접 입력을 사용해주세요.", discord.Color.red()), ephemeral=True)
            return

        ticket_cfg = get_ticket_cfg(interaction.guild.id)
        ticket_cfg["archive_category_id"] = category_id
        store.save()

        await interaction.response.edit_message(
            embed=make_embed("티켓 보관 카테고리 설정 완료", f"보관 카테고리: {selected_channel_mention(category)}", discord.Color.green()),
            view=None,
        )
        await safe_category_refresh(self.view.panel_message, interaction.guild, "ticket")


class ScrimBasicSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message], guild: discord.Guild):
        super().__init__(timeout=300)
        self.panel_message = panel_message
        scrim_cfg = get_scrim_cfg(guild.id)
        self.panel_channel_id: Optional[int] = scrim_cfg.get("panel_channel_id")
        self.announce_channel_id: Optional[int] = scrim_cfg.get("announce_channel_id")
        self.alert_role_id: Optional[int] = scrim_cfg.get("alert_role_id")
        self.rules_channel_id: Optional[int] = scrim_cfg.get("rules_channel_id")
        self.add_item(ScrimChannelSelect("panel"))
        self.add_item(ScrimChannelSelect("announce"))
        self.add_item(ScrimRoleSelect())
        self.add_item(ScrimChannelSelect("rules"))

    def build_embed(self, guild: discord.Guild) -> discord.Embed:
        embed = make_embed("내전 채널/역할 선택", "아래 선택 메뉴로 내전 기본 대상을 설정하세요. 안 보이는 채널/역할은 `ID 직접 입력`을 사용하면 됩니다.")
        embed.add_field(name="생성 패널 채널", value=channel_text(guild, self.panel_channel_id), inline=True)
        embed.add_field(name="모집 공지 채널", value=channel_text(guild, self.announce_channel_id), inline=True)
        embed.add_field(name="내전 알림 역할", value=role_text(guild, self.alert_role_id) if self.alert_role_id else "설정 안 됨", inline=True)
        embed.add_field(name="내전 규칙 채널", value=channel_text(guild, self.rules_channel_id), inline=True)
        return embed

    @discord.ui.button(label="선택한 값 저장", style=discord.ButtonStyle.success, row=4)
    async def save(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        if None in [self.panel_channel_id, self.announce_channel_id, self.alert_role_id, self.rules_channel_id]:
            await interaction.response.send_message(embed=make_embed("선택 필요", "생성 패널 채널, 모집 공지 채널, 알림 역할, 규칙 채널을 모두 선택해주세요.", discord.Color.red()), ephemeral=True)
            return

        scrim_cfg = get_scrim_cfg(interaction.guild.id)
        scrim_cfg["panel_channel_id"] = int(self.panel_channel_id)
        scrim_cfg["announce_channel_id"] = int(self.announce_channel_id)
        scrim_cfg["alert_role_id"] = int(self.alert_role_id)
        scrim_cfg["rules_channel_id"] = int(self.rules_channel_id)
        store.save()

        await interaction.response.edit_message(embed=make_embed("내전 기본 대상 설정 완료", "선택한 채널과 역할을 저장했습니다.", discord.Color.green()), view=None)
        await send_guild_log(
            interaction.guild,
            "내전 설정 변경",
            discord.Color.blurple(),
            [
                ("항목", "채널/역할 선택", True),
                ("생성 패널 채널", channel_text(interaction.guild, self.panel_channel_id), True),
                ("모집 공지 채널", channel_text(interaction.guild, self.announce_channel_id), True),
                ("알림 역할", role_text(interaction.guild, int(self.alert_role_id)), True),
                ("규칙 채널", channel_text(interaction.guild, self.rules_channel_id), True),
            ],
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "scrim")

    @discord.ui.button(label="ID 직접 입력", style=discord.ButtonStyle.secondary, row=4)
    async def manual(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(ScrimBasicIdModal(self.panel_message))

    @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary, row=4)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(embed=make_embed("취소됨", "내전 기본 대상 설정을 취소했습니다."), view=None)


class ScrimChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, channel_kind: str):
        self.channel_kind = channel_kind
        placeholder = "내전 생성 패널 채널을 선택하세요."
        row = 0
        channel_types = TEXT_CHANNEL_SELECT_TYPES
        if channel_kind == "announce":
            placeholder = "내전 모집 공지 채널을 선택하세요."
            row = 1
        elif channel_kind == "rules":
            placeholder = "내전 규칙 채널을 선택하세요."
            row = 3
            channel_types = RULES_CHANNEL_SELECT_TYPES or TEXT_CHANNEL_SELECT_TYPES

        super().__init__(
            placeholder=placeholder,
            channel_types=channel_types,
            min_values=1,
            max_values=1,
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        channel = self.values[0]
        channel_id = selected_channel_id(channel)
        if channel_id is None:
            await interaction.response.send_message(embed=make_embed("채널 오류", "선택한 채널 ID를 읽을 수 없습니다. ID 직접 입력을 사용해주세요.", discord.Color.red()), ephemeral=True)
            return

        if self.channel_kind in ["panel", "announce"] and not is_text_sendable_channel(interaction.guild, channel):
            await interaction.response.send_message(embed=make_embed("채널 오류", "메시지를 보낼 수 있는 텍스트/공지 채널만 선택할 수 있습니다. 목록에 안 보이면 ID 직접 입력을 사용해주세요.", discord.Color.red()), ephemeral=True)
            return
        if self.channel_kind == "rules" and is_category_channel(interaction.guild, channel):
            await interaction.response.send_message(embed=make_embed("채널 오류", "규칙 채널은 카테고리가 아닌 실제 채널을 선택해주세요.", discord.Color.red()), ephemeral=True)
            return

        if self.channel_kind == "panel":
            self.view.panel_channel_id = channel_id
        elif self.channel_kind == "announce":
            self.view.announce_channel_id = channel_id
        else:
            self.view.rules_channel_id = channel_id

        await interaction.response.edit_message(embed=self.view.build_embed(interaction.guild), view=self.view)


class ScrimRoleSelect(discord.ui.RoleSelect):
    def __init__(self):
        super().__init__(placeholder="내전 알림 역할을 선택하세요.", min_values=1, max_values=1, row=2)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        role = self.values[0]
        self.view.alert_role_id = role.id
        await interaction.response.edit_message(embed=self.view.build_embed(interaction.guild), view=self.view)


class RoleAllowedChannelsSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="역할 멘션 호출을 허용할 채널을 선택하세요 (다중 선택 가능)",
            channel_types=TEXT_CHANNEL_SELECT_TYPES,
            min_values=1,
            max_values=25,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        selected_ids: list[int] = []
        for ch in self.values:
            cid = selected_channel_id(ch)
            if cid is not None and cid not in selected_ids:
                selected_ids.append(cid)

        cfg = store.guild(interaction.guild.id)
        cfg["allowed_mention_channel_ids"] = selected_ids
        store.save()

        channels_text = format_allowed_mention_channels(interaction.guild, selected_ids)
        await interaction.response.edit_message(
            embed=make_embed(
                "호출 허용 채널 저장 완료",
                f"허용 채널: {channels_text}",
                discord.Color.green(),
            ),
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await safe_category_refresh(self.view.panel_message, interaction.guild, "roles")


class RoleAllowedChannelsSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__(timeout=300)
        self.panel_message = panel_message
        self.add_item(RoleAllowedChannelsSelect())


class RoleWrongChannelMessageModal(discord.ui.Modal, title="비허용 채널 안내 문구"):
    message_text = discord.ui.TextInput(
        label="안내 문구 (비워두면 답장 없이 무시)",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=500,
        placeholder="올바르지 않은 채널입니다. {channels}에서 사용해주세요.",
    )

    def __init__(self, panel_message: Optional[discord.Message], guild_id: int):
        super().__init__()
        self.panel_message = panel_message
        cfg = store.guild(guild_id)
        self.message_text.default = str(
            cfg.get("wrong_channel_message", "올바르지 않은 채널입니다. {channels}에서 사용해주세요.")
            or ""
        )[:500]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        cfg = store.guild(interaction.guild.id)
        value = str(self.message_text.value or "").strip()
        cfg["wrong_channel_message"] = value
        store.save()
        desc = (
            "비허용 채널 안내 문구를 저장했습니다.\n사용 가능 변수: `{channels}`, `{user}`"
            if value
            else "안내 문구를 비워 비허용 채널에서 답장 없이 무시하도록 저장했습니다."
        )
        await interaction.response.send_message(
            embed=make_embed("안내 문구 저장 완료", desc, discord.Color.green()),
            ephemeral=True,
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "roles")


class RolesView(AdminOnlyView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(PanelSelect())

    @discord.ui.button(label="역할 연결", style=discord.ButtonStyle.success, custom_id="mention_proxy_roles:link", row=1)
    async def link(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        view = RoleLinkSelectView(interaction.message)
        await interaction.response.send_message(embed=view.build_embed(interaction.guild), view=view, ephemeral=True)

    @discord.ui.button(label="역할 해제", style=discord.ButtonStyle.danger, custom_id="mention_proxy_roles:unlink", row=1)
    async def unlink(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed("역할 연결 해제", "연결을 해제할 B유형 역할을 선택하세요."),
            view=RoleUnlinkSelectView(interaction.message),
            ephemeral=True,
        )

    @discord.ui.button(label="새로고침", style=discord.ButtonStyle.primary, custom_id="mention_proxy_roles:refresh", row=1)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await edit_panel(interaction, build_roles_embed(interaction.guild), RolesView())

    @discord.ui.button(label="허용 채널 설정", style=discord.ButtonStyle.success, custom_id="mention_proxy_roles:allowed_channels", row=2)
    async def allowed_channels(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed(
                "호출 허용 채널 설정",
                "역할 멘션 호출을 허용할 채널을 선택하세요. (여러 개 선택 가능)",
            ),
            view=RoleAllowedChannelsSelectView(interaction.message),
            ephemeral=True,
        )

    @discord.ui.button(label="허용 채널 초기화", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_roles:clear_channels", row=2)
    async def clear_channels(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        cfg = store.guild(interaction.guild.id)
        cfg["allowed_mention_channel_ids"] = []
        store.save()
        await edit_panel(interaction, build_roles_embed(interaction.guild), RolesView())

    @discord.ui.button(label="차단 안내 문구", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_roles:wrong_channel_text", row=2)
    async def wrong_channel_text(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await interaction.response.send_modal(RoleWrongChannelMessageModal(interaction.message, interaction.guild.id))


class CooldownView(AdminOnlyView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(PanelSelect())

    @discord.ui.button(label="설정 변경", style=discord.ButtonStyle.success, custom_id="mention_proxy_cd:settings", row=1)
    async def settings(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(CooldownPunishmentModal(interaction.message))

    @discord.ui.button(label="반복 제재 ON/OFF", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_cd:toggle_punishment", row=1)
    async def toggle_punishment(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        cfg = store.guild(interaction.guild.id)
        cfg["punishment_enabled"] = not cfg["punishment_enabled"]
        store.save()
        await edit_panel(interaction, build_cooldown_embed(interaction.guild), CooldownView())

    @discord.ui.button(label="관리자 우회 ON/OFF", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_cd:toggle_bypass", row=1)
    async def toggle_bypass(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        cfg = store.guild(interaction.guild.id)
        cfg["admin_bypass"] = not cfg["admin_bypass"]
        store.save()
        await edit_panel(interaction, build_cooldown_embed(interaction.guild), CooldownView())

    @discord.ui.button(label="쿨타임 초기화", style=discord.ButtonStyle.danger, custom_id="mention_proxy_cd:reset", row=2)
    async def reset(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        before = len(cooldowns)
        for key in list(cooldowns.keys()):
            if key[0] == interaction.guild.id:
                cooldowns.pop(key, None)
                cooldown_attempts.pop(key, None)
        removed = before - len(cooldowns)
        await edit_panel(interaction, build_cooldown_embed(interaction.guild), CooldownView())
        await interaction.followup.send(embed=make_embed("초기화 완료", f"`{removed}`명의 쿨타임을 초기화했습니다."), ephemeral=True)


class LogView(AdminOnlyView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(PanelSelect())

    @discord.ui.button(label="로그 ON/OFF", style=discord.ButtonStyle.primary, custom_id="mention_proxy_log:toggle", row=1)
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        cfg = store.guild(interaction.guild.id)
        cfg["log_enabled"] = not cfg["log_enabled"]
        store.save()
        await edit_panel(interaction, build_log_embed(interaction.guild), LogView())

    @discord.ui.button(label="로그 채널 선택", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_log:set_channel", row=1)
    async def set_channel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed("로그 채널 선택", "로그를 보낼 텍스트 채널을 선택하세요."),
            view=LogChannelSelectView(interaction.message),
            ephemeral=True,
        )


class BotAdminView(AdminOnlyView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(PanelSelect())

    @discord.ui.button(label="관리자 추가", style=discord.ButtonStyle.success, custom_id="mention_proxy_admins:add", row=1)
    async def add_admin(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(AdminAddModal(interaction.message))

    @discord.ui.button(label="관리자 제거", style=discord.ButtonStyle.danger, custom_id="mention_proxy_admins:remove", row=1)
    async def remove_admin(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(AdminRemoveModal(interaction.message))

    @discord.ui.button(label="새로고침", style=discord.ButtonStyle.primary, custom_id="mention_proxy_admins:refresh", row=1)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await edit_panel(interaction, build_admin_embed(interaction.guild), BotAdminView())


class BotPresenceStatusSelect(discord.ui.Select):
    def __init__(self, panel_message: Optional[discord.Message]):
        self.panel_message = panel_message
        options = [
            discord.SelectOption(label="온라인", value="online", emoji="🟢"),
            discord.SelectOption(label="자리비움", value="idle", emoji="🌙"),
            discord.SelectOption(label="방해 금지", value="dnd", emoji="🔴"),
            discord.SelectOption(label="오프라인 표시", value="invisible", emoji="⚫"),
        ]
        super().__init__(
            placeholder="봇의 온라인 상태를 선택하세요.",
            options=options,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        cfg = get_bot_presence_cfg(interaction.guild.id)
        cfg["status"] = self.values[0]
        store.save()
        try:
            await apply_bot_presence(interaction.client, interaction.guild)
        except Exception as exc:
            await interaction.response.edit_message(
                embed=make_embed("상태 변경 실패", clamp_text(str(exc), 3500), discord.Color.red()),
                view=None,
            )
            return

        label = BOT_PRESENCE_STATUS_INFO[self.values[0]][1]
        await interaction.response.edit_message(
            embed=make_embed("온라인 상태 변경 완료", f"레좋봇 상태를 **{label}**(으)로 변경했습니다.", discord.Color.green()),
            view=None,
        )
        await send_guild_log(
            interaction.guild,
            "봇 온라인 상태 변경",
            discord.Color.blurple(),
            [("변경자", f"{interaction.user.mention} / `{interaction.user.id}`", True), ("상태", label, True)],
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "bot_presence")


class BotPresenceStatusSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__(timeout=300)
        self.add_item(BotPresenceStatusSelect(panel_message))


class BotPresenceActivityTypeSelect(discord.ui.Select):
    def __init__(self, panel_message: Optional[discord.Message], guild_id: int):
        self.panel_message = panel_message
        self.guild_id = guild_id
        options = [
            discord.SelectOption(label="게임 중", value="playing", emoji="🎮"),
            discord.SelectOption(label="시청 중", value="watching", emoji="👀"),
            discord.SelectOption(label="듣는 중", value="listening", emoji="🎧"),
            discord.SelectOption(label="경쟁 중", value="competing", emoji="🏆"),
        ]
        super().__init__(
            placeholder="활동 상태 유형을 선택하세요.",
            options=options,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            BotPresenceActivityModal(self.panel_message, self.guild_id, self.values[0])
        )


class BotPresenceActivityTypeSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message], guild_id: int):
        super().__init__(timeout=300)
        self.add_item(BotPresenceActivityTypeSelect(panel_message, guild_id))


class BotPresenceActivityModal(discord.ui.Modal, title="봇 활동 상태 설정"):
    activity_text = discord.ui.TextInput(
        label="표시할 활동 문구",
        placeholder="예: Rainbow Six Siege",
        min_length=1,
        max_length=128,
    )

    def __init__(self, panel_message: Optional[discord.Message], guild_id: int, activity_type: str):
        super().__init__()
        self.panel_message = panel_message
        self.guild_id = guild_id
        self.activity_type = activity_type
        cfg = get_bot_presence_cfg(guild_id)
        current_text = str(cfg.get("activity_text") or "").strip()
        if current_text:
            self.activity_text.default = current_text[:128]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        text = str(self.activity_text.value).strip()
        cfg = get_bot_presence_cfg(interaction.guild.id)
        cfg["activity_type"] = self.activity_type
        cfg["activity_text"] = text
        store.save()
        try:
            await apply_bot_presence(interaction.client, interaction.guild)
        except Exception as exc:
            await interaction.response.send_message(
                embed=make_embed("활동 상태 변경 실패", clamp_text(str(exc), 3500), discord.Color.red()),
                ephemeral=True,
            )
            return

        activity_label = BOT_PRESENCE_ACTIVITY_INFO.get(
            self.activity_type,
            BOT_PRESENCE_ACTIVITY_INFO["playing"],
        )[1]
        await interaction.response.send_message(
            embed=make_embed(
                "활동 상태 변경 완료",
                f"**{activity_label}** · {text}",
                discord.Color.green(),
            ),
            ephemeral=True,
        )
        await send_guild_log(
            interaction.guild,
            "봇 활동 상태 변경",
            discord.Color.blurple(),
            [
                ("변경자", f"{interaction.user.mention} / `{interaction.user.id}`", True),
                ("유형", activity_label, True),
                ("문구", text, False),
            ],
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "bot_presence")


class BotPresenceSettingsView(AdminOnlyView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(PanelSelect())

    @discord.ui.button(label="온라인 상태 변경", style=discord.ButtonStyle.primary, custom_id="mention_proxy_presence:status", row=1)
    async def status(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed("온라인 상태 변경", "레좋봇이 Discord에서 표시할 상태를 선택하세요."),
            view=BotPresenceStatusSelectView(interaction.message),
            ephemeral=True,
        )

    @discord.ui.button(label="활동 상태 설정", style=discord.ButtonStyle.primary, custom_id="mention_proxy_presence:activity", row=1)
    async def activity(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_message(
            embed=make_embed("활동 상태 설정", "표시 유형을 선택한 뒤 문구를 입력하세요."),
            view=BotPresenceActivityTypeSelectView(interaction.message, interaction.guild.id),
            ephemeral=True,
        )

    @discord.ui.button(label="활동 상태 삭제", style=discord.ButtonStyle.danger, custom_id="mention_proxy_presence:clear_activity", row=1)
    async def clear_activity(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        cfg = get_bot_presence_cfg(interaction.guild.id)
        cfg["activity_text"] = ""
        store.save()
        try:
            await apply_bot_presence(interaction.client, interaction.guild)
        except Exception as exc:
            await interaction.response.send_message(
                embed=make_embed("활동 상태 삭제 실패", clamp_text(str(exc), 3500), discord.Color.red()),
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            embed=make_embed("활동 상태 삭제 완료", "레좋봇의 활동 문구를 삭제했습니다.", discord.Color.green()),
            ephemeral=True,
        )
        await send_guild_log(
            interaction.guild,
            "봇 활동 상태 삭제",
            discord.Color.blurple(),
            [("변경자", f"{interaction.user.mention} / `{interaction.user.id}`", True)],
        )
        await safe_category_refresh(interaction.message, interaction.guild, "bot_presence")

    @discord.ui.button(label="새로고침", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_presence:refresh", row=1)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await edit_panel(interaction, build_bot_presence_embed(interaction.guild), BotPresenceSettingsView())


class SystemView(AdminOnlyView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(PanelSelect())

    @discord.ui.button(label="새로고침", style=discord.ButtonStyle.primary, custom_id="mention_proxy_system:refresh", row=1)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await edit_panel(interaction, build_system_embed(interaction.guild, bot), SystemView())


async def resolve_member(guild: discord.Guild, user_id: int) -> Optional[discord.Member]:
    member = guild.get_member(user_id)
    if member:
        return member

    try:
        return await guild.fetch_member(user_id)
    except discord.HTTPException:
        return None


async def find_existing_open_ticket(guild: discord.Guild, user_id: int) -> Optional[discord.TextChannel]:
    ticket_cfg = get_ticket_cfg(guild.id)
    channel_id = ticket_cfg["open_tickets"].get(str(user_id))
    if not channel_id:
        return None

    channel = guild.get_channel(int(channel_id))
    ticket = ticket_cfg["tickets"].get(str(channel_id))
    if isinstance(channel, discord.TextChannel) and ticket and ticket.get("status") == "open":
        return channel

    ticket_cfg["open_tickets"].pop(str(user_id), None)
    store.save()
    return None


def build_ticket_panel_message_embed(ticket_cfg: dict) -> discord.Embed:
    return make_embed(
        str(ticket_cfg["panel_title"]),
        str(ticket_cfg["panel_description"]),
        discord.Color.green(),
    )


def build_ticket_open_embed(ticket_cfg: dict, member: discord.Member, ticket_number: int) -> discord.Embed:
    embed = make_embed(
        str(ticket_cfg["open_title"]),
        str(ticket_cfg["open_description"]),
        discord.Color.green(),
    )
    embed.add_field(name="티켓 번호", value=f"`{ticket_number_text(ticket_number)}`", inline=True)
    embed.add_field(name="생성자", value=f"{member.mention}\n`{member.id}`", inline=True)
    embed.set_footer(text="아래 버튼으로 티켓을 닫을 수 있습니다.")
    return embed


def build_ticket_closed_embed(ticket: dict, archive_path: Optional[str]) -> discord.Embed:
    embed = make_embed(
        "티켓이 닫혔습니다.",
        "이제 티켓 생성자는 이 채널을 볼 수 없으며, 관리자만 확인할 수 있습니다.",
        discord.Color.orange(),
    )
    embed.add_field(name="티켓 번호", value=f"`{ticket_number_text(int(ticket['number']))}`", inline=True)
    embed.add_field(name="상태", value="닫힘", inline=True)
    if archive_path:
        embed.add_field(name="로컬 저장 경로", value=clamp_text(f"`{archive_path}`"), inline=False)
    embed.set_footer(text="관리자는 아래 버튼으로 다시 열거나, 보관 또는 삭제할 수 있습니다.")
    return embed


def component_to_data(component) -> object:
    if hasattr(component, "to_dict"):
        try:
            return component.to_dict()
        except Exception:
            return repr(component)
    return repr(component)


async def export_ticket_channel(
    channel: discord.TextChannel,
    ticket: dict,
    actor: discord.abc.User,
    reason: str,
) -> str:
    if ticket.get("archive_path") and os.path.exists(str(ticket["archive_path"])):
        return str(ticket["archive_path"])

    ticket_cfg = get_ticket_cfg(channel.guild.id)
    archive_root = str(ticket_cfg.get("archive_dir", "ticket_archives"))
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    folder_name = f"{sanitize_filename(channel.name)}_{timestamp}"
    base_dir = os.path.join(archive_root, str(channel.guild.id), folder_name)
    attachments_dir = os.path.join(base_dir, "attachments")
    os.makedirs(attachments_dir, exist_ok=True)

    metadata = {
        "exported_at": utc_now_iso(),
        "export_reason": reason,
        "exported_by": {
            "id": actor.id,
            "name": str(actor),
            "display_name": getattr(actor, "display_name", str(actor)),
        },
        "guild": {
            "id": channel.guild.id,
            "name": channel.guild.name,
        },
        "channel": {
            "id": channel.id,
            "name": channel.name,
        },
        "ticket": ticket,
    }

    records = []
    md_lines = [
        f"# {channel.name} 티켓 기록",
        "",
        f"- 서버: {channel.guild.name} (`{channel.guild.id}`)",
        f"- 채널: {channel.name} (`{channel.id}`)",
        f"- 티켓 번호: `{ticket_number_text(int(ticket['number']))}`",
        f"- 생성자 ID: `{ticket.get('owner_id')}`",
        f"- 내보내기 시간: `{metadata['exported_at']}`",
        f"- 내보내기 사유: `{reason}`",
        "",
        "---",
        "",
    ]

    async for msg in channel.history(limit=None, oldest_first=True):
        attachment_records = []
        for attachment in msg.attachments:
            safe_name = sanitize_filename(attachment.filename)
            local_name = f"{msg.id}_{attachment.id}_{safe_name}"
            local_path = os.path.join(attachments_dir, local_name)
            rel_path = os.path.join("attachments", local_name)
            saved = True
            error = None
            try:
                await attachment.save(local_path)
            except Exception as exc:
                saved = False
                error = str(exc)

            attachment_records.append({
                "id": attachment.id,
                "filename": attachment.filename,
                "content_type": attachment.content_type,
                "size": attachment.size,
                "url": attachment.url,
                "proxy_url": attachment.proxy_url,
                "description": attachment.description,
                "saved": saved,
                "local_path": rel_path if saved else None,
                "error": error,
            })

        reference = None
        if msg.reference:
            reference = {
                "message_id": msg.reference.message_id,
                "channel_id": msg.reference.channel_id,
                "guild_id": msg.reference.guild_id,
            }

        record = {
            "id": msg.id,
            "type": str(msg.type),
            "created_at": msg.created_at.isoformat() if msg.created_at else None,
            "edited_at": msg.edited_at.isoformat() if msg.edited_at else None,
            "pinned": msg.pinned,
            "tts": msg.tts,
            "flags": msg.flags.value,
            "author": {
                "id": msg.author.id,
                "name": str(msg.author),
                "display_name": getattr(msg.author, "display_name", str(msg.author)),
                "bot": msg.author.bot,
            },
            "content": msg.content,
            "clean_content": msg.clean_content,
            "jump_url": msg.jump_url,
            "reference": reference,
            "mentions": [
                {"id": user.id, "name": str(user), "display_name": getattr(user, "display_name", str(user))}
                for user in msg.mentions
            ],
            "role_mentions": [
                {"id": role.id, "name": role.name}
                for role in msg.role_mentions
            ],
            "channel_mentions": [
                {"id": mentioned_channel.id, "name": mentioned_channel.name}
                for mentioned_channel in msg.channel_mentions
            ],
            "attachments": attachment_records,
            "embeds": [embed.to_dict() for embed in msg.embeds],
            "stickers": [
                {
                    "id": sticker.id,
                    "name": sticker.name,
                    "format": str(sticker.format),
                    "url": sticker.url,
                }
                for sticker in msg.stickers
            ],
            "reactions": [
                {
                    "emoji": str(reaction.emoji),
                    "count": reaction.count,
                    "me": reaction.me,
                }
                for reaction in msg.reactions
            ],
            "components": [component_to_data(component) for component in msg.components],
        }
        records.append(record)

        md_lines.append(f"## {record['created_at']} | {record['author']['display_name']} (`{record['author']['id']}`)")
        md_lines.append(f"- 메시지 ID: `{record['id']}`")
        if record["edited_at"]:
            md_lines.append(f"- 수정됨: `{record['edited_at']}`")
        if reference:
            md_lines.append(f"- 답장 대상 메시지: `{reference['message_id']}`")
        if msg.content:
            md_lines.append("")
            md_lines.append("```text")
            md_lines.append(codeblock_safe(msg.content))
            md_lines.append("```")
        if attachment_records:
            md_lines.append("")
            md_lines.append("첨부파일:")
            for item in attachment_records:
                status = item["local_path"] if item["saved"] else f"저장 실패: {item['error']}"
                md_lines.append(f"- {item['filename']} / {item['size']} bytes / {status}")
        if msg.embeds:
            md_lines.append("")
            md_lines.append(f"임베드: `{len(msg.embeds)}`개")
        if msg.reactions:
            md_lines.append("")
            md_lines.append("반응: " + ", ".join(f"{item['emoji']} x{item['count']}" for item in record["reactions"]))
        md_lines.append("")
        md_lines.append("---")
        md_lines.append("")

    with open(os.path.join(base_dir, "metadata.json"), "w", encoding="utf-8") as f:
        json.dump(metadata, f, ensure_ascii=False, indent=2)

    with open(os.path.join(base_dir, "transcript.json"), "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False, indent=2)

    with open(os.path.join(base_dir, "transcript.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(md_lines))

    ticket["archive_path"] = base_dir
    return base_dir


async def send_ticket_panel_message(interaction: discord.Interaction) -> None:
    if not interaction.guild:
        return

    cfg = store.guild(interaction.guild.id)
    ticket_cfg = cfg["ticket"]
    channel_id = ticket_cfg.get("panel_channel_id")
    if not channel_id:
        await interaction.response.send_message(
            embed=make_embed("설정 필요", "먼저 티켓 생성 메시지를 보낼 채널을 설정해주세요.", discord.Color.red()),
            ephemeral=True,
        )
        return

    channel = interaction.guild.get_channel(int(channel_id))
    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message(
            embed=make_embed("채널 오류", "설정된 티켓 생성 채널을 찾을 수 없습니다.", discord.Color.red()),
            ephemeral=True,
        )
        return

    message = await channel.send(
        embed=build_ticket_panel_message_embed(ticket_cfg),
        view=TicketPanelView(str(ticket_cfg["panel_button_label"])),
        allowed_mentions=discord.AllowedMentions.none(),
    )
    ticket_cfg["panel_message_id"] = message.id
    store.save()

    await interaction.response.send_message(
        embed=make_embed("티켓 생성 메시지 발송 완료", f"{channel.mention} 채널에 티켓 생성 메시지를 보냈습니다.", discord.Color.green()),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def create_ticket_from_interaction(interaction: discord.Interaction) -> None:
    if not interaction.guild:
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    if not isinstance(interaction.user, discord.Member):
        await interaction.followup.send(embed=make_embed("생성 실패", "서버 멤버 정보를 확인할 수 없습니다.", discord.Color.red()), ephemeral=True)
        return

    existing_channel = await find_existing_open_ticket(interaction.guild, interaction.user.id)
    if existing_channel:
        await interaction.followup.send(
            embed=make_embed("이미 열린 티켓이 있습니다", f"먼저 기존 티켓을 사용해주세요: {existing_channel.mention}", discord.Color.orange()),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    cfg = store.guild(interaction.guild.id)
    ticket_cfg = cfg["ticket"]
    ticket_number = int(ticket_cfg["next_number"])
    channel_name = ticket_channel_name(ticket_number)
    me = interaction.guild.me

    overwrites = {
        interaction.guild.default_role: discord.PermissionOverwrite(view_channel=False),
        interaction.user: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            attach_files=True,
            embed_links=True,
        ),
    }
    if me:
        overwrites[me] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            manage_channels=True,
            manage_messages=True,
            attach_files=True,
            embed_links=True,
        )

    try:
        channel = await interaction.guild.create_text_channel(
            name=channel_name,
            overwrites=overwrites,
            category=None,
            reason=f"티켓 생성: {interaction.user} / {interaction.user.id}",
        )
    except discord.HTTPException as exc:
        await interaction.followup.send(embed=make_embed("생성 실패", f"티켓 채널을 만들지 못했습니다.\n`{exc}`", discord.Color.red()), ephemeral=True)
        return

    try:
        await channel.edit(position=0, sync_permissions=False, reason="티켓 채널을 서버 상단으로 이동")
    except discord.HTTPException:
        pass

    ticket = {
        "number": ticket_number,
        "owner_id": interaction.user.id,
        "owner_name": str(interaction.user),
        "channel_id": channel.id,
        "channel_name": channel.name,
        "status": "open",
        "created_at": utc_now_iso(),
        "closed_at": None,
        "closed_by": None,
        "archived_at": None,
        "archived_by": None,
        "deleted_at": None,
        "deleted_by": None,
        "archive_path": None,
    }
    ticket_cfg["tickets"][str(channel.id)] = ticket
    ticket_cfg["open_tickets"][str(interaction.user.id)] = channel.id
    ticket_cfg["next_number"] = ticket_number + 1
    store.save()

    await channel.send(
        content=interaction.user.mention,
        embed=build_ticket_open_embed(ticket_cfg, interaction.user, ticket_number),
        view=TicketOpenView(),
        allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False, replied_user=False),
    )

    await interaction.followup.send(
        embed=make_embed("티켓 생성 완료", f"티켓이 생성되었습니다: {channel.mention}", discord.Color.green()),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def close_ticket_from_interaction(interaction: discord.Interaction, channel_id: int) -> None:
    if not interaction.guild:
        return

    channel = interaction.guild.get_channel(channel_id)
    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message(embed=make_embed("오류", "티켓 채널을 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
        return

    ticket = get_ticket_entry(interaction.guild.id, channel.id)
    if not ticket:
        await interaction.response.send_message(embed=make_embed("오류", "티켓 정보를 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
        return
    if ticket.get("status") != "open":
        await interaction.response.send_message(embed=make_embed("이미 닫힘", "이미 닫혔거나 보관된 티켓입니다.", discord.Color.orange()), ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    archive_path = await export_ticket_channel(channel, ticket, interaction.user, "closed")
    ticket_cfg = get_ticket_cfg(interaction.guild.id)
    owner_id = int(ticket["owner_id"])
    ticket["status"] = "closed"
    ticket["closed_at"] = utc_now_iso()
    ticket["closed_by"] = interaction.user.id
    ticket_cfg["open_tickets"].pop(str(owner_id), None)

    owner_member = await resolve_member(interaction.guild, owner_id)
    if owner_member:
        try:
            await channel.set_permissions(
                owner_member,
                overwrite=discord.PermissionOverwrite(view_channel=False, send_messages=False, read_message_history=False),
                reason="티켓 닫힘",
            )
        except discord.HTTPException:
            pass

    store.save()

    closed_message = await channel.send(
        embed=build_ticket_closed_embed(ticket, archive_path),
        view=TicketClosedManageView(),
        allowed_mentions=discord.AllowedMentions.none(),
    )
    ticket["closed_panel_message_id"] = closed_message.id
    store.save()
    await interaction.followup.send(embed=make_embed("티켓 닫기 완료", "티켓을 닫고 로컬 기록을 저장했습니다.", discord.Color.green()), ephemeral=True)


async def reopen_ticket_from_interaction(interaction: discord.Interaction, channel_id: int) -> None:
    if not interaction.guild:
        return
    channel = interaction.guild.get_channel(channel_id)
    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message("티켓 채널을 찾을 수 없습니다.", ephemeral=True)
        return

    ticket = get_ticket_entry(interaction.guild.id, channel.id)
    if not ticket or ticket.get("status") != "closed":
        await interaction.response.send_message("닫힌 상태의 티켓만 다시 열 수 있습니다.", ephemeral=True)
        return

    owner_id = int(ticket["owner_id"])
    other_open_ticket = await find_existing_open_ticket(interaction.guild, owner_id)
    if other_open_ticket and other_open_ticket.id != channel.id:
        await interaction.response.send_message(
            f"티켓 생성자에게 이미 열린 티켓이 있습니다: {other_open_ticket.mention}",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    owner = await resolve_member(interaction.guild, owner_id)
    if owner is None:
        await interaction.response.send_message("티켓 생성자가 서버에 없어 다시 열 수 없습니다.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        await channel.set_permissions(
            owner,
            overwrite=discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                attach_files=True,
                embed_links=True,
            ),
            reason=f"티켓 다시 열기: {interaction.user} / {interaction.user.id}",
        )
    except discord.HTTPException as exc:
        await interaction.followup.send(
            embed=make_embed("다시 열기 실패", f"생성자 접근 권한을 복원하지 못했습니다.\n`{exc}`", discord.Color.red()),
            ephemeral=True,
        )
        return

    ticket_cfg = get_ticket_cfg(interaction.guild.id)
    ticket["status"] = "open"
    ticket["reopened_at"] = utc_now_iso()
    ticket["reopened_by"] = interaction.user.id
    ticket.setdefault("reopen_history", []).append({"at": ticket["reopened_at"], "by": interaction.user.id})
    ticket["archive_path"] = None
    ticket_cfg["open_tickets"][str(owner_id)] = channel.id
    store.save()

    closed_message_id = ticket.get("closed_panel_message_id")
    if closed_message_id:
        try:
            closed_message = await channel.fetch_message(int(closed_message_id))
            await closed_message.edit(
                embed=make_embed("티켓이 다시 열렸습니다.", "관리자가 티켓을 다시 열었습니다.", discord.Color.green()),
                view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            pass

    try:
        await channel.send(
            embed=make_embed(
                "티켓이 다시 열렸습니다.",
                "티켓 생성자가 다시 채널을 열람하고 메시지를 보낼 수 있습니다.",
                discord.Color.green(),
            ),
            view=TicketOpenView(),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as exc:
        await interaction.followup.send(
            embed=make_embed("티켓 복구 완료", f"접근 권한은 복구했으나 안내 메시지를 보내지 못했습니다.\n`{exc}`", discord.Color.orange()),
            ephemeral=True,
        )
        return

    await interaction.followup.send(
        embed=make_embed("티켓 다시 열기 완료", f"{owner.mention}님이 {channel.mention}을 다시 이용할 수 있습니다.", discord.Color.green()),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    await send_guild_log(
        interaction.guild,
        "티켓 다시 열기",
        discord.Color.green(),
        [("티켓", channel.mention, True), ("생성자", owner.mention, True), ("처리 관리자", interaction.user.mention, True)],
    )

async def archive_ticket_from_interaction(interaction: discord.Interaction, channel_id: int) -> None:
    if not interaction.guild:
        return

    channel = interaction.guild.get_channel(channel_id)
    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message(embed=make_embed("오류", "티켓 채널을 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
        return

    ticket = get_ticket_entry(interaction.guild.id, channel.id)
    if not ticket:
        await interaction.response.send_message(embed=make_embed("오류", "티켓 정보를 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
        return
    if ticket.get("status") == "open":
        await interaction.response.send_message(embed=make_embed("보관 불가", "열려있는 티켓은 먼저 닫아야 보관할 수 있습니다.", discord.Color.red()), ephemeral=True)
        return
    if ticket.get("status") == "archived":
        await interaction.response.send_message(embed=make_embed("이미 보관됨", "이미 보관된 티켓입니다.", discord.Color.orange()), ephemeral=True)
        return

    ticket_cfg = get_ticket_cfg(interaction.guild.id)
    category_id = ticket_cfg.get("archive_category_id")
    if not category_id:
        await interaction.response.send_message(embed=make_embed("설정 필요", "보관 카테고리가 설정되지 않았습니다.", discord.Color.red()), ephemeral=True)
        return

    category = interaction.guild.get_channel(int(category_id))
    if not isinstance(category, discord.CategoryChannel):
        await interaction.response.send_message(embed=make_embed("카테고리 오류", "설정된 보관 카테고리를 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    if not ticket.get("archive_path"):
        await export_ticket_channel(channel, ticket, interaction.user, "archived")

    try:
        await channel.edit(category=category, sync_permissions=False, reason=f"티켓 보관: {interaction.user} / {interaction.user.id}")
    except discord.HTTPException as exc:
        await interaction.followup.send(embed=make_embed("보관 실패", f"카테고리 이동에 실패했습니다.\n`{exc}`", discord.Color.red()), ephemeral=True)
        return

    ticket["status"] = "archived"
    ticket["archived_at"] = utc_now_iso()
    ticket["archived_by"] = interaction.user.id
    store.save()

    await channel.send(embed=make_embed("티켓 보관 완료", f"이 티켓은 `{category.name}` 카테고리로 보관되었습니다.", discord.Color.green()))
    await interaction.followup.send(embed=make_embed("보관 완료", "티켓을 보관 카테고리로 이동했습니다.", discord.Color.green()), ephemeral=True)


async def delete_ticket_channel(interaction: discord.Interaction, channel_id: int) -> None:
    if not interaction.guild:
        return

    channel = interaction.guild.get_channel(channel_id)
    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message(embed=make_embed("오류", "티켓 채널을 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
        return

    ticket_cfg = get_ticket_cfg(interaction.guild.id)
    ticket = ticket_cfg["tickets"].get(str(channel.id))
    if not ticket:
        await interaction.response.send_message(embed=make_embed("오류", "티켓 정보를 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    if not ticket.get("archive_path"):
        await export_ticket_channel(channel, ticket, interaction.user, "deleted")

    ticket["deleted_at"] = utc_now_iso()
    ticket["deleted_by"] = interaction.user.id
    ticket_cfg["open_tickets"].pop(str(ticket.get("owner_id")), None)
    ticket_cfg["tickets"].pop(str(channel.id), None)
    store.save()

    await interaction.followup.send(embed=make_embed("삭제 완료", "티켓 채널을 삭제합니다. 로컬 기록은 유지됩니다.", discord.Color.green()), ephemeral=True)
    await channel.delete(reason=f"티켓 삭제: {interaction.user} / {interaction.user.id}")


async def bulk_delete_archived_tickets(interaction: discord.Interaction) -> None:
    if not interaction.guild:
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    ticket_cfg = get_ticket_cfg(interaction.guild.id)
    targets = []
    for channel_id_str, ticket in list(ticket_cfg["tickets"].items()):
        if ticket.get("status") != "archived":
            continue
        channel = interaction.guild.get_channel(int(channel_id_str))
        if isinstance(channel, discord.TextChannel):
            targets.append((channel_id_str, channel, ticket))
        else:
            ticket_cfg["tickets"].pop(channel_id_str, None)

    deleted = 0
    failed = 0
    for channel_id_str, channel, ticket in targets:
        try:
            if not ticket.get("archive_path"):
                await export_ticket_channel(channel, ticket, interaction.user, "bulk_deleted")
            await channel.delete(reason=f"보관 티켓 전체 삭제: {interaction.user} / {interaction.user.id}")
            ticket_cfg["tickets"].pop(channel_id_str, None)
            deleted += 1
        except discord.HTTPException:
            failed += 1

    store.save()
    await interaction.followup.send(
        embed=make_embed("보관 티켓 전체 삭제 완료", f"삭제 성공: `{deleted}`개\n삭제 실패: `{failed}`개", discord.Color.green()),
        ephemeral=True,
    )


class TicketSettingsView(AdminOnlyView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(PanelSelect())

    @discord.ui.button(label="생성 채널 선택", style=discord.ButtonStyle.success, custom_id="mention_proxy_ticket:panel_channel", row=1)
    async def panel_channel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed("티켓 생성 채널 선택", "티켓 생성 메시지를 보낼 텍스트 채널을 선택하세요."),
            view=TicketPanelChannelSelectView(interaction.message),
            ephemeral=True,
        )

    @discord.ui.button(label="생성 메시지 문구", style=discord.ButtonStyle.success, custom_id="mention_proxy_ticket:panel_settings", row=1)
    async def panel_settings(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(TicketPanelMessageModal(interaction.message))

    @discord.ui.button(label="티켓 안내 설정", style=discord.ButtonStyle.success, custom_id="mention_proxy_ticket:open_settings", row=1)
    async def open_settings(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(TicketOpenMessageModal(interaction.message))

    @discord.ui.button(label="보관 카테고리 선택", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_ticket:archive_category", row=2)
    async def archive_category(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed("티켓 보관 카테고리 선택", "닫힌 티켓을 보관할 카테고리를 선택하세요."),
            view=TicketArchiveCategorySelectView(interaction.message),
            ephemeral=True,
        )

    @discord.ui.button(label="티켓 생성 메시지 발송", style=discord.ButtonStyle.primary, custom_id="mention_proxy_ticket:send_panel", row=2)
    async def send_panel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await send_ticket_panel_message(interaction)
        if interaction.guild:
            await safe_category_refresh(interaction.message, interaction.guild, "ticket")

    @discord.ui.button(label="보관 티켓 전체 삭제", style=discord.ButtonStyle.danger, custom_id="mention_proxy_ticket:bulk_delete", row=3)
    async def bulk_delete(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed("1차 확인", "보관된 티켓 채널을 모두 삭제하려면 아래 버튼을 누른 뒤 동의 문구를 입력해야 합니다.", discord.Color.red()),
            view=TicketBulkDeleteConfirmView(),
            ephemeral=True,
        )

    @discord.ui.button(label="새로고침", style=discord.ButtonStyle.primary, custom_id="mention_proxy_ticket:refresh", row=3)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await edit_panel(interaction, build_ticket_embed(interaction.guild), TicketSettingsView())


class TicketPanelView(discord.ui.View):
    def __init__(self, button_label: str = "티켓 생성"):
        super().__init__(timeout=None)
        for item in self.children:
            if isinstance(item, discord.ui.Button) and item.custom_id == "mention_proxy_ticket:create":
                item.label = button_label[:80] if button_label else "티켓 생성"

    @discord.ui.button(label="티켓 생성", emoji="🎫", style=discord.ButtonStyle.success, custom_id="mention_proxy_ticket:create")
    async def create_ticket(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await create_ticket_from_interaction(interaction)


class TicketOpenView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="티켓 닫기", style=discord.ButtonStyle.danger, custom_id="mention_proxy_ticket:close")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
            return
        ticket = get_ticket_entry(interaction.guild.id, interaction.channel.id)
        if not ticket:
            await interaction.response.send_message(embed=make_embed("오류", "티켓 정보를 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
            return
        await interaction.response.send_message(
            embed=make_embed("티켓 닫기 확인", "정말 이 티켓을 닫을까요? 닫으면 티켓 생성자는 더 이상 이 채널을 볼 수 없습니다.", discord.Color.orange()),
            view=TicketCloseConfirmView(interaction.channel.id),
            ephemeral=True,
        )


class TicketCloseConfirmView(discord.ui.View):
    def __init__(self, channel_id: int):
        super().__init__(timeout=60)
        self.channel_id = channel_id

    @discord.ui.button(label="네, 닫겠습니다", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await close_ticket_from_interaction(interaction, self.channel_id)

    @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(embed=make_embed("취소됨", "티켓 닫기를 취소했습니다."), view=None)


class TicketClosedManageView(TicketStaffOnlyView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="다시 열기", style=discord.ButtonStyle.success, custom_id="mention_proxy_ticket:reopen")
    async def reopen(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
            return
        await reopen_ticket_from_interaction(interaction, interaction.channel.id)

    @discord.ui.button(label="보관", style=discord.ButtonStyle.primary, custom_id="mention_proxy_ticket:archive")
    async def archive(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
            return
        await archive_ticket_from_interaction(interaction, interaction.channel.id)

    @discord.ui.button(label="삭제", style=discord.ButtonStyle.danger, custom_id="mention_proxy_ticket:delete")
    async def delete(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
            return
        await interaction.response.send_message(
            embed=make_embed("티켓 삭제 확인", "정말 이 티켓 채널을 삭제할까요? 로컬 기록은 유지됩니다.", discord.Color.red()),
            view=TicketDeleteConfirmView(interaction.channel.id),
            ephemeral=True,
        )


class TicketDeleteConfirmView(TicketStaffOnlyView):
    def __init__(self, channel_id: int):
        super().__init__(timeout=60)
        self.channel_id = channel_id

    @discord.ui.button(label="네, 삭제합니다", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await delete_ticket_channel(interaction, self.channel_id)

    @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(embed=make_embed("취소됨", "티켓 삭제를 취소했습니다."), view=None)


class TicketBulkDeleteConfirmView(AdminOnlyView):
    def __init__(self):
        super().__init__(timeout=60)

    @discord.ui.button(label="동의 문구 입력으로 진행", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(TicketBulkDeleteModal())

    @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(embed=make_embed("취소됨", "보관 티켓 전체 삭제를 취소했습니다."), view=None)


class TicketPanelMessageModal(discord.ui.Modal, title="티켓 생성 메시지 문구"):
    panel_title = discord.ui.TextInput(label="임베드 제목", placeholder="예: 문의 / 건의 / 신고", min_length=1, max_length=256)
    panel_description = discord.ui.TextInput(label="임베드 내용", placeholder="아래 버튼을 눌러 티켓을 생성해주세요.", style=discord.TextStyle.paragraph, min_length=1, max_length=4000)
    button_label = discord.ui.TextInput(label="버튼 이름", placeholder="예: 티켓 생성", min_length=1, max_length=80)

    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__()
        self.panel_message = panel_message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        ticket_cfg = get_ticket_cfg(interaction.guild.id)
        ticket_cfg["panel_title"] = str(self.panel_title.value).strip()
        ticket_cfg["panel_description"] = str(self.panel_description.value).strip()
        ticket_cfg["panel_button_label"] = str(self.button_label.value).strip()
        store.save()

        await interaction.response.send_message(
            embed=make_embed("티켓 생성 메시지 문구 저장 완료", "티켓 생성 메시지의 제목, 내용, 버튼 이름을 저장했습니다.", discord.Color.green()),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "ticket")


class TicketOpenMessageModal(discord.ui.Modal, title="티켓 첫 안내 설정"):
    open_title = discord.ui.TextInput(label="임베드 제목", placeholder="예: 티켓이 생성되었습니다.", min_length=1, max_length=256)
    open_description = discord.ui.TextInput(label="임베드 내용", placeholder="문의 내용을 자세히 적어주세요.", style=discord.TextStyle.paragraph, min_length=1, max_length=4000)

    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__()
        self.panel_message = panel_message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        ticket_cfg = get_ticket_cfg(interaction.guild.id)
        ticket_cfg["open_title"] = str(self.open_title.value).strip()
        ticket_cfg["open_description"] = str(self.open_description.value).strip()
        store.save()

        await interaction.response.send_message(embed=make_embed("티켓 첫 안내 설정 완료", "새 티켓에 표시될 안내 문구를 저장했습니다.", discord.Color.green()), ephemeral=True)
        await safe_category_refresh(self.panel_message, interaction.guild, "ticket")


class TicketPanelChannelIdModal(discord.ui.Modal, title="티켓 생성 채널 ID 입력"):
    channel_id = discord.ui.TextInput(label="티켓 생성 메시지 채널 ID", placeholder="Discord에서 복사한 숫자 ID", min_length=15, max_length=25)

    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__()
        self.panel_message = panel_message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        cid = parse_id(str(self.channel_id.value))
        if cid is None:
            await interaction.response.send_message(embed=make_embed("입력 오류", "채널 ID를 제대로 입력해주세요.", discord.Color.red()), ephemeral=True)
            return

        channel = interaction.guild.get_channel(cid)
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(embed=make_embed("채널 오류", "해당 ID의 텍스트/공지 채널을 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
            return

        ticket_cfg = get_ticket_cfg(interaction.guild.id)
        ticket_cfg["panel_channel_id"] = cid
        store.save()

        await interaction.response.send_message(embed=make_embed("티켓 생성 채널 설정 완료", f"생성 메시지 채널: {channel.mention}", discord.Color.green()), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await safe_category_refresh(self.panel_message, interaction.guild, "ticket")


class TicketArchiveCategoryModal(discord.ui.Modal, title="티켓 보관 카테고리 설정"):
    category_id = discord.ui.TextInput(label="보관 카테고리 ID", placeholder="Discord에서 복사한 숫자 ID", min_length=15, max_length=25)

    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__()
        self.panel_message = panel_message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        cid = parse_id(str(self.category_id.value))
        if cid is None:
            await interaction.response.send_message(embed=make_embed("입력 오류", "카테고리 ID를 제대로 입력해주세요.", discord.Color.red()), ephemeral=True)
            return

        category = interaction.guild.get_channel(cid)
        if not isinstance(category, discord.CategoryChannel):
            await interaction.response.send_message(embed=make_embed("카테고리 오류", "해당 ID의 카테고리를 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
            return

        ticket_cfg = get_ticket_cfg(interaction.guild.id)
        ticket_cfg["archive_category_id"] = cid
        store.save()

        await interaction.response.send_message(embed=make_embed("보관 카테고리 설정 완료", f"보관 카테고리: `{category.name}`", discord.Color.green()), ephemeral=True)
        await safe_category_refresh(self.panel_message, interaction.guild, "ticket")


class TicketBulkDeleteModal(discord.ui.Modal, title="보관 티켓 전체 삭제 동의"):
    phrase = discord.ui.TextInput(label="동의 문구", placeholder="티켓 모두 삭제에 동의합니다.", min_length=1, max_length=50)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if str(self.phrase.value).strip() != "티켓 모두 삭제에 동의합니다.":
            await interaction.response.send_message(embed=make_embed("동의 문구 불일치", "정확히 `티켓 모두 삭제에 동의합니다.` 를 입력해야 합니다.", discord.Color.red()), ephemeral=True)
            return

        await bulk_delete_archived_tickets(interaction)


async def send_scrim_panel_message(interaction: discord.Interaction) -> None:
    if not interaction.guild:
        return

    scrim_cfg = get_scrim_cfg(interaction.guild.id)
    channel_id = scrim_cfg.get("panel_channel_id")
    if not channel_id:
        await interaction.response.send_message(
            embed=make_embed("설정 필요", "먼저 내전 생성 패널을 보낼 채널을 설정해주세요.", discord.Color.red()),
            ephemeral=True,
        )
        return

    channel = interaction.guild.get_channel(int(channel_id))
    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message(
            embed=make_embed("채널 오류", "설정된 내전 생성 패널 채널을 찾을 수 없습니다.", discord.Color.red()),
            ephemeral=True,
        )
        return

    message = await channel.send(
        embed=build_scrim_panel_message_embed(scrim_cfg),
        view=ScrimPanelView(str(scrim_cfg.get("panel_button_label", "내전 열기"))),
        allowed_mentions=discord.AllowedMentions.none(),
    )
    scrim_cfg["panel_message_id"] = message.id
    store.save()

    await interaction.response.send_message(
        embed=make_embed("내전 생성 패널 발송 완료", f"{channel.mention} 채널에 내전 생성 패널을 보냈습니다.", discord.Color.green()),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    await send_guild_log(
        interaction.guild,
        "내전 생성 패널 발송",
        discord.Color.green(),
        [
            ("채널", channel.mention, True),
            ("메시지", f"[바로가기]({message.jump_url})", False),
        ],
    )


class VoiceRoomBasicSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message], guild: discord.Guild):
        super().__init__(timeout=300)
        self.panel_message = panel_message
        voice_cfg = get_voice_room_cfg(guild.id)
        self.category_id: Optional[int] = voice_cfg.get("category_id")
        self.creator_channel_id: Optional[int] = voice_cfg.get("creator_channel_id")
        self.panel_channel_id: Optional[int] = voice_cfg.get("panel_channel_id")
        self.add_item(VoiceRoomCategorySelect())
        self.add_item(VoiceRoomCreatorChannelSelect())
        self.add_item(VoiceRoomPanelChannelSelect())

    def build_embed(self, guild: discord.Guild) -> discord.Embed:
        embed = make_embed(
            "통화방 생성 위치 선택",
            "임시 통화방을 만들 카테고리, 생성용 음성 채널, 안내 패널을 올릴 텍스트 채널을 선택하세요.",
        )
        embed.add_field(name="생성 카테고리", value=category_text(guild, self.category_id), inline=True)
        embed.add_field(name="통화방 생성 채널", value=voice_channel_text(guild, self.creator_channel_id), inline=True)
        embed.add_field(name="안내 패널 채널", value=channel_text(guild, self.panel_channel_id), inline=True)
        return embed

    @discord.ui.button(label="선택한 값 저장", style=discord.ButtonStyle.success, row=3)
    async def save(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        if self.category_id is None or self.creator_channel_id is None or self.panel_channel_id is None:
            await interaction.response.send_message(
                embed=make_embed("선택 필요", "카테고리, 통화방 생성 음성 채널, 안내 패널 텍스트 채널을 모두 선택해주세요.", discord.Color.red()),
                ephemeral=True,
            )
            return

        category = interaction.guild.get_channel(int(self.category_id))
        creator_channel = interaction.guild.get_channel(int(self.creator_channel_id))
        panel_channel = interaction.guild.get_channel(int(self.panel_channel_id))
        if not isinstance(category, discord.CategoryChannel):
            await interaction.response.send_message(
                embed=make_embed("카테고리 오류", "선택한 카테고리를 찾을 수 없습니다.", discord.Color.red()),
                ephemeral=True,
            )
            return
        if not isinstance(creator_channel, discord.VoiceChannel):
            await interaction.response.send_message(
                embed=make_embed("채널 오류", "선택한 통화방 생성 채널은 음성 채널이어야 합니다.", discord.Color.red()),
                ephemeral=True,
            )
            return
        if panel_channel is None or not is_text_sendable_channel(interaction.guild, panel_channel):
            await interaction.response.send_message(
                embed=make_embed("채널 오류", "안내 패널 채널은 메시지를 보낼 수 있는 텍스트/공지 채널이어야 합니다.", discord.Color.red()),
                ephemeral=True,
            )
            return
        if creator_channel.category_id != category.id:
            await interaction.response.send_message(
                embed=make_embed("배치 오류", "통화방 생성 음성 채널을 선택한 카테고리 아래에 배치해주세요.", discord.Color.red()),
                ephemeral=True,
            )
            return

        voice_cfg = get_voice_room_cfg(interaction.guild.id)
        voice_cfg["category_id"] = category.id
        voice_cfg["creator_channel_id"] = creator_channel.id
        voice_cfg["panel_channel_id"] = panel_channel.id
        store.save()
        await interaction.response.edit_message(
            embed=make_embed(
                "통화방 생성 위치 저장 완료",
                f"카테고리: `{category.name}`\n생성 음성 채널: {creator_channel.mention}\n안내 패널 채널: {panel_channel.mention}",
                discord.Color.green(),
            ),
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await send_guild_log(
            interaction.guild,
            "통화방 설정 변경",
            discord.Color.blurple(),
            [
                ("항목", "생성 위치", True),
                ("카테고리", f"`{category.name}` / `{category.id}`", True),
                ("생성 음성 채널", f"{creator_channel.mention} / `{creator_channel.id}`", True),
                ("안내 패널 채널", f"{panel_channel.mention} / `{panel_channel.id}`", True),
            ],
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "voice_room")

    @discord.ui.button(label="ID 직접 입력", style=discord.ButtonStyle.secondary, row=3)
    async def manual(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(VoiceRoomBasicIdModal(self.panel_message))

    @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary, row=3)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(embed=make_embed("취소됨", "통화방 생성 위치 설정을 취소했습니다."), view=None)


class VoiceRoomCategorySelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="임시 통화방 생성 카테고리를 선택하세요.",
            channel_types=CATEGORY_CHANNEL_SELECT_TYPES,
            min_values=1,
            max_values=1,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        channel_id = selected_channel_id(self.values[0])
        channel = interaction.guild.get_channel(int(channel_id)) if channel_id else None
        if not isinstance(channel, discord.CategoryChannel):
            await interaction.response.send_message(
                embed=make_embed("카테고리 오류", "카테고리만 선택할 수 있습니다. 목록에 없다면 ID 직접 입력을 사용해주세요.", discord.Color.red()),
                ephemeral=True,
            )
            return
        self.view.category_id = channel.id
        await interaction.response.edit_message(embed=self.view.build_embed(interaction.guild), view=self.view)


class VoiceRoomCreatorChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="통화방 생성용 음성 채널을 선택하세요.",
            channel_types=VOICE_CHANNEL_SELECT_TYPES,
            min_values=1,
            max_values=1,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        channel_id = selected_channel_id(self.values[0])
        channel = interaction.guild.get_channel(int(channel_id)) if channel_id else None
        if not isinstance(channel, discord.VoiceChannel):
            await interaction.response.send_message(
                embed=make_embed("채널 오류", "음성 채널만 선택할 수 있습니다. 목록에 없다면 ID 직접 입력을 사용해주세요.", discord.Color.red()),
                ephemeral=True,
            )
            return
        self.view.creator_channel_id = channel.id
        await interaction.response.edit_message(embed=self.view.build_embed(interaction.guild), view=self.view)


class VoiceRoomPanelChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="통화방 안내 패널을 보낼 텍스트 채널을 선택하세요.",
            channel_types=TEXT_CHANNEL_SELECT_TYPES,
            min_values=1,
            max_values=1,
            row=2,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        channel_id = selected_channel_id(self.values[0])
        channel = interaction.guild.get_channel(int(channel_id)) if channel_id else None
        if channel is None or not is_text_sendable_channel(interaction.guild, channel):
            await interaction.response.send_message(
                embed=make_embed("채널 오류", "메시지를 보낼 수 있는 텍스트/공지 채널만 선택할 수 있습니다. 목록에 없다면 ID 직접 입력을 사용해주세요.", discord.Color.red()),
                ephemeral=True,
            )
            return
        self.view.panel_channel_id = channel.id
        await interaction.response.edit_message(embed=self.view.build_embed(interaction.guild), view=self.view)


class VoiceRoomSettingsView(AdminOnlyView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(PanelSelect())

    @discord.ui.button(label="생성 위치 선택", style=discord.ButtonStyle.success, custom_id="mention_proxy_voice_room:location", row=1)
    async def location(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        view = VoiceRoomBasicSelectView(interaction.message, interaction.guild)
        await interaction.response.send_message(embed=view.build_embed(interaction.guild), view=view, ephemeral=True)

    @discord.ui.button(label="기본 인원 제한", style=discord.ButtonStyle.success, custom_id="mention_proxy_voice_room:default_limit", row=1)
    async def default_limit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_modal(VoiceRoomDefaultLimitModal(interaction.message, interaction.guild.id))

    @discord.ui.button(label="안내/도움말 문구", style=discord.ButtonStyle.success, custom_id="mention_proxy_voice_room:text", row=1)
    async def text(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_modal(VoiceRoomTextModal(interaction.message, interaction.guild.id))

    @discord.ui.button(label="안내 패널 발송", style=discord.ButtonStyle.primary, custom_id="mention_proxy_voice_room:send_panel", row=2)
    async def send_panel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await send_voice_room_panel_message(interaction)
        if interaction.guild:
            await safe_category_refresh(interaction.message, interaction.guild, "voice_room")

    @discord.ui.button(label="통화방 강제 삭제", style=discord.ButtonStyle.danger, custom_id="mention_proxy_voice_room:force_delete", row=2)
    async def force_delete(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed("통화방 강제 삭제", "삭제할 임시 통화방을 선택하세요."),
            view=VoiceRoomForceDeleteSelectView(),
            ephemeral=True,
        )

    @discord.ui.button(label="새로고침", style=discord.ButtonStyle.primary, custom_id="mention_proxy_voice_room:refresh", row=2)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await edit_panel(interaction, build_voice_room_settings_embed(interaction.guild), VoiceRoomSettingsView())


class VoiceRoomForceDeleteSelectView(AdminOnlyView):
    def __init__(self):
        super().__init__(timeout=120)
        self.add_item(VoiceRoomForceDeleteSelect())

    @discord.ui.button(label="채널 ID 직접 입력", style=discord.ButtonStyle.secondary, row=1)
    async def manual(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(VoiceRoomForceDeleteIdModal())


class VoiceRoomForceDeleteSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="삭제할 임시 통화방을 선택하세요.",
            channel_types=VOICE_CHANNEL_SELECT_TYPES,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        channel_id = selected_channel_id(self.values[0])
        channel = interaction.guild.get_channel(int(channel_id)) if channel_id else None
        if not isinstance(channel, discord.VoiceChannel) or not get_voice_room_entry(interaction.guild.id, channel.id):
            await interaction.response.send_message(
                embed=make_embed("선택 오류", "레좋봇이 생성하고 관리 중인 임시 통화방만 선택할 수 있습니다.", discord.Color.red()),
                ephemeral=True,
            )
            return
        await interaction.response.edit_message(
            embed=make_embed("통화방 강제 삭제 확인", f"정말 {channel.mention} 통화방을 삭제할까요?", discord.Color.red()),
            view=VoiceRoomForceDeleteConfirmView(channel.id),
            allowed_mentions=discord.AllowedMentions.none(),
        )


class VoiceRoomForceDeleteIdModal(discord.ui.Modal, title="임시 통화방 강제 삭제 ID 입력"):
    channel_id = discord.ui.TextInput(label="삭제할 임시 통화방 채널 ID", placeholder="Discord에서 복사한 숫자 ID", min_length=15, max_length=25)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        channel_id = parse_id(str(self.channel_id.value))
        channel = interaction.guild.get_channel(int(channel_id)) if channel_id else None
        if not isinstance(channel, discord.VoiceChannel) or not get_voice_room_entry(interaction.guild.id, channel.id):
            await interaction.response.send_message(embed=make_embed("입력 오류", "레좋봇이 관리 중인 임시 통화방 ID를 입력해주세요.", discord.Color.red()), ephemeral=True)
            return
        await interaction.response.send_message(
            embed=make_embed("통화방 강제 삭제 확인", f"정말 {channel.mention} 통화방을 삭제할까요?", discord.Color.red()),
            view=VoiceRoomForceDeleteConfirmView(channel.id),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class VoiceRoomForceDeleteConfirmView(AdminOnlyView):
    def __init__(self, channel_id: int):
        super().__init__(timeout=60)
        self.channel_id = int(channel_id)

    @discord.ui.button(label="정말 삭제", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        if not get_voice_room_entry(interaction.guild.id, self.channel_id):
            await interaction.response.edit_message(embed=make_embed("통화방 없음", "이미 삭제되었거나 관리 대상이 아닙니다.", discord.Color.orange()), view=None)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await delete_voice_room(interaction.guild, self.channel_id, "관리자 강제 삭제", interaction.user.id)
        await interaction.followup.send(embed=make_embed("삭제 완료", "임시 통화방을 강제로 삭제했습니다.", discord.Color.green()), ephemeral=True)

    @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(embed=make_embed("취소됨", "통화방 강제 삭제를 취소했습니다."), view=None)


class VoiceRoomCreatePanelView(discord.ui.View):
    def __init__(self, button_label: str = "도움말"):
        super().__init__(timeout=None)
        self.help.label = button_label[:80] if button_label else "도움말"

    @discord.ui.button(label="도움말", emoji="❓", style=discord.ButtonStyle.primary, custom_id="mention_proxy_voice_room:help")
    async def help(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        voice_cfg = get_voice_room_cfg(interaction.guild.id)
        await interaction.response.send_message(
            embed=make_embed(
                str(voice_cfg.get("help_title", "통화방 생성 도움말")),
                str(voice_cfg.get("help_description", "통화방 생성 음성 채널에 들어가주세요.")),
                discord.Color.blurple(),
            ),
            ephemeral=True,
        )


async def resolve_voice_room_owner_interaction(
    interaction: discord.Interaction,
) -> Optional[tuple[discord.VoiceChannel, dict]]:
    if not interaction.guild or not isinstance(interaction.channel, discord.VoiceChannel):
        if interaction.response.is_done():
            await interaction.followup.send(embed=make_embed("통화방 오류", "통화방 정보를 확인할 수 없습니다.", discord.Color.red()), ephemeral=True)
        else:
            await interaction.response.send_message(embed=make_embed("통화방 오류", "통화방 정보를 확인할 수 없습니다.", discord.Color.red()), ephemeral=True)
        return None

    room = get_voice_room_entry(interaction.guild.id, interaction.channel.id)
    if not room:
        if interaction.response.is_done():
            await interaction.followup.send(embed=make_embed("통화방 없음", "이 통화방은 레좋봇의 관리 대상이 아닙니다.", discord.Color.red()), ephemeral=True)
        else:
            await interaction.response.send_message(embed=make_embed("통화방 없음", "이 통화방은 레좋봇의 관리 대상이 아닙니다.", discord.Color.red()), ephemeral=True)
        return None
    if interaction.user.id != int(room["owner_id"]):
        if interaction.response.is_done():
            await interaction.followup.send(embed=make_embed("권한 없음", "통화방 관리 버튼은 현재 소유자만 사용할 수 있습니다.", discord.Color.red()), ephemeral=True)
        else:
            await interaction.response.send_message(embed=make_embed("권한 없음", "통화방 관리 버튼은 현재 소유자만 사용할 수 있습니다.", discord.Color.red()), ephemeral=True)
        return None
    return interaction.channel, room


class VoiceRoomControlView(discord.ui.View):
    def __init__(self, locked: bool = False):
        super().__init__(timeout=None)
        self.lock_toggle.label = "통화방 잠금 해제" if locked else "통화방 잠금"
        self.lock_toggle.style = discord.ButtonStyle.success if locked else discord.ButtonStyle.secondary

    @discord.ui.button(label="통화방 이름 바꾸기", style=discord.ButtonStyle.primary, custom_id="mention_proxy_voice_room:rename", row=0)
    async def rename(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await resolve_voice_room_owner_interaction(interaction)
        if not resolved:
            return
        channel, _ = resolved
        await interaction.response.send_modal(VoiceRoomRenameModal(channel.id, channel.name))

    @discord.ui.button(label="통화방 인원 제한", style=discord.ButtonStyle.primary, custom_id="mention_proxy_voice_room:user_limit", row=0)
    async def user_limit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await resolve_voice_room_owner_interaction(interaction)
        if not resolved:
            return
        channel, _ = resolved
        await interaction.response.send_modal(VoiceRoomUserLimitModal(channel.id, int(channel.user_limit or 0)))

    @discord.ui.button(label="채널 상태 설정", style=discord.ButtonStyle.primary, custom_id="mention_proxy_voice_room:status", row=0)
    async def status(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await resolve_voice_room_owner_interaction(interaction)
        if not resolved:
            return
        channel, room = resolved
        current_status = str(room.get("status_text") or getattr(channel, "status", None) or "")
        await interaction.response.send_modal(VoiceRoomStatusModal(channel.id, current_status))

    @discord.ui.button(label="통화방 잠금", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_voice_room:lock", row=1)
    async def lock_toggle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await resolve_voice_room_owner_interaction(interaction)
        if not resolved or not interaction.guild:
            return
        channel, room = resolved
        new_locked = not bool(room.get("locked"))
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await set_voice_room_locked(channel, room, new_locked)
        except discord.HTTPException as exc:
            await interaction.followup.send(embed=make_embed("설정 실패", f"통화방 잠금 상태를 변경하지 못했습니다.\n`{exc}`", discord.Color.red()), ephemeral=True)
            return
        await update_voice_room_control_panel(interaction.guild, channel, room)
        await interaction.followup.send(
            embed=make_embed("잠금 상태 변경", "통화방을 잠갔습니다." if new_locked else "통화방 잠금을 해제했습니다.", discord.Color.green()),
            ephemeral=True,
        )
        await send_guild_log(
            interaction.guild,
            "통화방 잠금 변경",
            discord.Color.blurple(),
            [("채널", channel.mention, True), ("소유자", f"<@{interaction.user.id}> / `{interaction.user.id}`", True), ("상태", "잠김" if new_locked else "열림", True)],
        )

    @discord.ui.button(label="특정 유저 차단", style=discord.ButtonStyle.danger, custom_id="mention_proxy_voice_room:block", row=1)
    async def block_user(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await resolve_voice_room_owner_interaction(interaction)
        if not resolved:
            return
        channel, _ = resolved
        await interaction.response.send_message(
            embed=make_embed("통화방 유저 차단", "이 통화방에서 차단할 유저를 선택하세요. 현재 방에 없어도 선택할 수 있습니다."),
            view=VoiceRoomBlockUserSelectView(channel.id),
            ephemeral=True,
        )

    @discord.ui.button(label="특정 유저 차단 해제", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_voice_room:unblock", row=1)
    async def unblock_user(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await resolve_voice_room_owner_interaction(interaction)
        if not resolved:
            return
        channel, room = resolved
        blocked_ids = voice_room_blocked_ids(room)
        if not blocked_ids:
            await interaction.response.send_message(
                embed=make_embed("차단 목록 없음", "현재 통화방에서 별도로 차단한 유저가 없습니다.", discord.Color.orange()),
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            embed=make_embed("통화방 유저 차단 해제", "이 통화방에서 차단을 해제할 유저를 선택하세요."),
            view=VoiceRoomUnblockUserSelectView(channel.id, interaction.guild, blocked_ids),
            ephemeral=True,
        )

    @discord.ui.button(label="소유권 넘기기", style=discord.ButtonStyle.success, custom_id="mention_proxy_voice_room:transfer", row=1)
    async def transfer(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        resolved = await resolve_voice_room_owner_interaction(interaction)
        if not resolved:
            return
        channel, _ = resolved
        await interaction.response.send_message(
            embed=make_embed("통화방 소유권 넘기기", "현재 이 통화방에 들어와 있는 새 소유자를 선택하세요."),
            view=VoiceRoomTransferUserSelectView(channel.id),
            ephemeral=True,
        )


class VoiceRoomBlockUserSelectView(discord.ui.View):
    def __init__(self, channel_id: int):
        super().__init__(timeout=120)
        self.channel_id = int(channel_id)
        self.add_item(VoiceRoomBlockUserSelect(self.channel_id))


class VoiceRoomBlockUserSelect(discord.ui.UserSelect):
    def __init__(self, channel_id: int):
        self.channel_id = int(channel_id)
        super().__init__(placeholder="차단할 유저를 선택하세요.", min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        channel = interaction.guild.get_channel(self.channel_id)
        room = get_voice_room_entry(interaction.guild.id, self.channel_id)
        if not isinstance(channel, discord.VoiceChannel) or not room:
            await interaction.response.edit_message(embed=make_embed("통화방 없음", "통화방 정보를 찾을 수 없습니다.", discord.Color.red()), view=None)
            return
        owner_id = int(room["owner_id"])
        if interaction.user.id != owner_id:
            await interaction.response.edit_message(embed=make_embed("권한 없음", "현재 통화방 소유자만 차단할 수 있습니다.", discord.Color.red()), view=None)
            return

        selected = self.values[0]
        member = interaction.guild.get_member(int(selected.id))
        if not member:
            await interaction.response.edit_message(embed=make_embed("차단 불가", "선택한 유저의 서버 멤버 정보를 찾을 수 없습니다.", discord.Color.red()), view=None)
            return
        if member.bot:
            await interaction.response.edit_message(embed=make_embed("차단 불가", "봇 계정은 통화방 차단 대상으로 선택할 수 없습니다.", discord.Color.red()), view=None)
            return
        if member.id == owner_id:
            await interaction.response.edit_message(embed=make_embed("차단 불가", "통화방 소유자는 본인을 차단할 수 없습니다.", discord.Color.red()), view=None)
            return
        if is_user_blocked_by(interaction.guild.id, owner_id, member.id):
            await interaction.response.edit_message(
                embed=make_embed("이미 전역 차단됨", "이 유저는 이미 전역 개인 차단으로 현재 통화방에서 숨겨져 있습니다.", discord.Color.orange()),
                view=None,
            )
            return

        blocked_ids = voice_room_blocked_ids(room)
        if member.id in blocked_ids:
            await interaction.response.edit_message(embed=make_embed("이미 차단됨", "이 유저는 현재 통화방에서 이미 차단되어 있습니다.", discord.Color.orange()), view=None)
            return

        blocked_ids.append(member.id)
        room["blocked_user_ids"] = blocked_ids
        room["lock_member_ids"] = [int(value) for value in room.get("lock_member_ids", []) if int(value) != member.id]
        store.save()

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await set_voice_room_hidden_override(channel, member, True, "통화방 전용 유저 차단")
        except discord.HTTPException as exc:
            room["blocked_user_ids"] = [value for value in blocked_ids if value != member.id]
            store.save()
            await interaction.followup.send(embed=make_embed("차단 실패", f"채널 권한을 변경하지 못했습니다.\n`{exc}`", discord.Color.red()), ephemeral=True)
            return

        if member.voice and member.voice.channel and member.voice.channel.id == channel.id:
            try:
                await member.move_to(None, reason=f"임시 통화방 전용 차단: {interaction.user} / {interaction.user.id}")
            except discord.HTTPException:
                pass

        await update_voice_room_control_panel(interaction.guild, channel, room)
        await interaction.followup.send(
            embed=make_embed("통화방 차단 완료", "선택한 유저를 현재 통화방에서 차단했습니다.", discord.Color.green()),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await send_guild_log(
            interaction.guild,
            "통화방 전용 유저 차단",
            discord.Color.orange(),
            [
                ("채널", channel.mention, True),
                ("소유자", f"<@{owner_id}> / `{owner_id}`", True),
                ("대상", f"<@{member.id}> / `{member.id}`", True),
            ],
        )


class VoiceRoomUnblockUserSelectView(discord.ui.View):
    def __init__(self, channel_id: int, guild: discord.Guild, blocked_ids: list[int]):
        super().__init__(timeout=120)
        self.channel_id = int(channel_id)
        self.add_item(VoiceRoomUnblockUserSelect(self.channel_id, guild, blocked_ids))


class VoiceRoomUnblockUserSelect(discord.ui.Select):
    def __init__(self, channel_id: int, guild: discord.Guild, blocked_ids: list[int]):
        self.channel_id = int(channel_id)
        options = []
        for user_id in blocked_ids[:25]:
            member = guild.get_member(int(user_id))
            label = member.display_name if member else f"유저 {user_id}"
            options.append(discord.SelectOption(label=label[:100], value=str(user_id), description=f"ID: {user_id}"))
        super().__init__(placeholder="차단 해제할 유저를 선택하세요.", options=options, min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        channel = interaction.guild.get_channel(self.channel_id)
        room = get_voice_room_entry(interaction.guild.id, self.channel_id)
        if not isinstance(channel, discord.VoiceChannel) or not room:
            await interaction.response.edit_message(embed=make_embed("통화방 없음", "통화방 정보를 찾을 수 없습니다.", discord.Color.red()), view=None)
            return
        owner_id = int(room["owner_id"])
        if interaction.user.id != owner_id:
            await interaction.response.edit_message(embed=make_embed("권한 없음", "현재 통화방 소유자만 차단을 해제할 수 있습니다.", discord.Color.red()), view=None)
            return

        user_id = int(self.values[0])
        blocked_ids = voice_room_blocked_ids(room)
        if user_id not in blocked_ids:
            await interaction.response.edit_message(embed=make_embed("차단 정보 없음", "이미 이 통화방의 차단 목록에서 해제된 유저입니다.", discord.Color.orange()), view=None)
            return

        room["blocked_user_ids"] = [value for value in blocked_ids if value != user_id]
        store.save()
        member = interaction.guild.get_member(user_id)
        still_hidden = is_user_blocked_by(interaction.guild.id, owner_id, user_id)
        if member:
            try:
                await set_voice_room_hidden_override(channel, member, still_hidden, "통화방 전용 유저 차단 해제")
            except discord.HTTPException as exc:
                await interaction.response.edit_message(embed=make_embed("해제 실패", f"채널 권한을 변경하지 못했습니다.\n`{exc}`", discord.Color.red()), view=None)
                return

        description = "현재 통화방의 전용 차단을 해제했습니다."
        if still_hidden:
            description += "\n다만 전역 개인 차단이 유지 중이라 이 통화방은 계속 보이지 않습니다."
        await interaction.response.edit_message(embed=make_embed("통화방 차단 해제 완료", description, discord.Color.green()), view=None)
        await update_voice_room_control_panel(interaction.guild, channel, room)
        await send_guild_log(
            interaction.guild,
            "통화방 전용 유저 차단 해제",
            discord.Color.green(),
            [
                ("채널", channel.mention, True),
                ("소유자", f"<@{owner_id}> / `{owner_id}`", True),
                ("대상", f"<@{user_id}> / `{user_id}`", True),
            ],
        )


class VoiceRoomTransferUserSelectView(discord.ui.View):
    def __init__(self, channel_id: int):
        super().__init__(timeout=120)
        self.channel_id = int(channel_id)
        self.add_item(VoiceRoomTransferUserSelect(self.channel_id))


class VoiceRoomTransferUserSelect(discord.ui.UserSelect):
    def __init__(self, channel_id: int):
        self.channel_id = int(channel_id)
        super().__init__(placeholder="새 소유자를 선택하세요.", min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        channel = interaction.guild.get_channel(self.channel_id)
        room = get_voice_room_entry(interaction.guild.id, self.channel_id)
        if not isinstance(channel, discord.VoiceChannel) or not room:
            await interaction.response.edit_message(embed=make_embed("통화방 없음", "통화방 정보를 찾을 수 없습니다.", discord.Color.red()), view=None)
            return
        if interaction.user.id != int(room["owner_id"]):
            await interaction.response.edit_message(embed=make_embed("권한 없음", "현재 통화방 소유자만 소유권을 넘길 수 있습니다.", discord.Color.red()), view=None)
            return

        selected = self.values[0]
        member = interaction.guild.get_member(int(selected.id))
        if not member or member.bot or not member.voice or not member.voice.channel or member.voice.channel.id != channel.id:
            await interaction.response.edit_message(embed=make_embed("이전 불가", "현재 이 통화방에 들어와 있는 일반 유저만 선택할 수 있습니다.", discord.Color.red()), view=None)
            return
        if member.id == int(room["owner_id"]):
            await interaction.response.edit_message(embed=make_embed("이전 불가", "이미 통화방 소유자인 유저입니다.", discord.Color.orange()), view=None)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        await transfer_voice_room_owner(interaction.guild, channel, room, member, interaction.user.id, automatic=False)
        await interaction.followup.send(embed=make_embed("소유권 이전 완료", f"{member.mention} 님에게 통화방 소유권을 넘겼습니다.", discord.Color.green()), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class VoiceRoomRenameModal(discord.ui.Modal, title="통화방 이름 바꾸기"):
    room_name = discord.ui.TextInput(label="새 통화방 이름", min_length=1, max_length=100)

    def __init__(self, channel_id: int, current_name: str):
        super().__init__()
        self.channel_id = int(channel_id)
        self.room_name.default = current_name[:100]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        channel = interaction.guild.get_channel(self.channel_id)
        room = get_voice_room_entry(interaction.guild.id, self.channel_id)
        if not isinstance(channel, discord.VoiceChannel) or not room:
            await interaction.response.send_message(embed=make_embed("통화방 없음", "통화방 정보를 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
            return
        if interaction.user.id != int(room["owner_id"]):
            await interaction.response.send_message(embed=make_embed("권한 없음", "현재 통화방 소유자만 이름을 변경할 수 있습니다.", discord.Color.red()), ephemeral=True)
            return

        new_name = sanitize_voice_room_name(str(self.room_name.value))
        old_name = channel.name
        try:
            updated = await channel.edit(name=new_name, reason=f"임시 통화방 이름 변경: {interaction.user} / {interaction.user.id}")
            if isinstance(updated, discord.VoiceChannel):
                channel = updated
        except discord.HTTPException as exc:
            await interaction.response.send_message(embed=make_embed("변경 실패", f"통화방 이름을 변경하지 못했습니다.\n`{exc}`", discord.Color.red()), ephemeral=True)
            return

        await update_voice_room_control_panel(interaction.guild, channel, room)
        await interaction.response.send_message(embed=make_embed("이름 변경 완료", f"`{old_name}` → `{new_name}`", discord.Color.green()), ephemeral=True)
        await send_guild_log(interaction.guild, "통화방 이름 변경", discord.Color.blurple(), [("소유자", f"<@{interaction.user.id}> / `{interaction.user.id}`", True), ("변경 전", old_name, True), ("변경 후", new_name, True)])


class VoiceRoomUserLimitModal(discord.ui.Modal, title="통화방 인원 제한"):
    user_limit = discord.ui.TextInput(label="인원 제한", placeholder="0은 무제한, 1~99", min_length=1, max_length=2)

    def __init__(self, channel_id: int, current_limit: int):
        super().__init__()
        self.channel_id = int(channel_id)
        self.user_limit.default = str(current_limit)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        channel = interaction.guild.get_channel(self.channel_id)
        room = get_voice_room_entry(interaction.guild.id, self.channel_id)
        if not isinstance(channel, discord.VoiceChannel) or not room:
            await interaction.response.send_message(embed=make_embed("통화방 없음", "통화방 정보를 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
            return
        if interaction.user.id != int(room["owner_id"]):
            await interaction.response.send_message(embed=make_embed("권한 없음", "현재 통화방 소유자만 인원 제한을 변경할 수 있습니다.", discord.Color.red()), ephemeral=True)
            return

        limit = parse_int(str(self.user_limit.value))
        if limit is None or not (0 <= limit <= 99):
            await interaction.response.send_message(embed=make_embed("입력 오류", "인원 제한은 0~99 사이 숫자로 입력해주세요. 0은 무제한입니다.", discord.Color.red()), ephemeral=True)
            return
        try:
            updated = await channel.edit(user_limit=limit, reason=f"임시 통화방 인원 제한 변경: {interaction.user} / {interaction.user.id}")
            if isinstance(updated, discord.VoiceChannel):
                channel = updated
        except discord.HTTPException as exc:
            await interaction.response.send_message(embed=make_embed("변경 실패", f"인원 제한을 변경하지 못했습니다.\n`{exc}`", discord.Color.red()), ephemeral=True)
            return

        await update_voice_room_control_panel(interaction.guild, channel, room)
        limit_text = "무제한" if limit == 0 else f"{limit}명"
        await interaction.response.send_message(embed=make_embed("인원 제한 변경 완료", f"통화방 인원 제한: **{limit_text}**", discord.Color.green()), ephemeral=True)
        await send_guild_log(interaction.guild, "통화방 인원 제한 변경", discord.Color.blurple(), [("채널", channel.mention, True), ("소유자", f"<@{interaction.user.id}> / `{interaction.user.id}`", True), ("인원 제한", limit_text, True)])


class VoiceRoomStatusModal(discord.ui.Modal, title="통화방 채널 상태 설정"):
    status_text = discord.ui.TextInput(
        label="채널 상태 문구",
        placeholder="",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=500,
    )

    def __init__(self, channel_id: int, current_status: str):
        super().__init__()
        self.channel_id = int(channel_id)
        self.status_text.default = current_status[:500]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        channel = interaction.guild.get_channel(self.channel_id)
        room = get_voice_room_entry(interaction.guild.id, self.channel_id)
        if not isinstance(channel, discord.VoiceChannel) or not room:
            await interaction.response.send_message(embed=make_embed("통화방 없음", "통화방 정보를 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
            return
        if interaction.user.id != int(room["owner_id"]):
            await interaction.response.send_message(embed=make_embed("권한 없음", "현재 통화방 소유자만 채널 상태를 변경할 수 있습니다.", discord.Color.red()), ephemeral=True)
            return

        status_value = str(self.status_text.value).strip() or None
        try:
            updated = await channel.edit(status=status_value, reason=f"임시 통화방 상태 변경: {interaction.user} / {interaction.user.id}")
            if isinstance(updated, discord.VoiceChannel):
                channel = updated
        except TypeError:
            await interaction.response.send_message(
                embed=make_embed("버전 오류", "채널 상태 설정은 discord.py 2.4 이상이 필요합니다. `pip install -U discord.py`로 업데이트해주세요.", discord.Color.red()),
                ephemeral=True,
            )
            return
        except discord.HTTPException as exc:
            await interaction.response.send_message(embed=make_embed("변경 실패", f"채널 상태를 변경하지 못했습니다.\n`{exc}`", discord.Color.red()), ephemeral=True)
            return

        room["status_text"] = status_value
        store.save()
        await update_voice_room_control_panel(interaction.guild, channel, room)
        await interaction.response.send_message(embed=make_embed("채널 상태 변경 완료", status_value or "채널 상태를 삭제했습니다.", discord.Color.green()), ephemeral=True)
        await send_guild_log(interaction.guild, "통화방 채널 상태 변경", discord.Color.blurple(), [("채널", channel.mention, True), ("소유자", f"<@{interaction.user.id}> / `{interaction.user.id}`", True), ("상태", status_value or "삭제됨", False)])


class VoiceRoomBasicIdModal(discord.ui.Modal, title="통화방 생성 위치 ID 입력"):
    category_id = discord.ui.TextInput(label="생성 카테고리 ID", placeholder="Discord에서 복사한 숫자 ID", min_length=15, max_length=25)
    creator_channel_id = discord.ui.TextInput(label="통화방 생성 음성 채널 ID", placeholder="Discord에서 복사한 숫자 ID", min_length=15, max_length=25)
    panel_channel_id = discord.ui.TextInput(label="안내 패널 텍스트 채널 ID", placeholder="Discord에서 복사한 숫자 ID", min_length=15, max_length=25)

    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__()
        self.panel_message = panel_message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        category_id = parse_id(str(self.category_id.value))
        creator_channel_id = parse_id(str(self.creator_channel_id.value))
        panel_channel_id = parse_id(str(self.panel_channel_id.value))
        category = interaction.guild.get_channel(int(category_id)) if category_id else None
        creator_channel = interaction.guild.get_channel(int(creator_channel_id)) if creator_channel_id else None
        panel_channel = interaction.guild.get_channel(int(panel_channel_id)) if panel_channel_id else None
        if not isinstance(category, discord.CategoryChannel):
            await interaction.response.send_message(embed=make_embed("카테고리 오류", "해당 ID의 카테고리를 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
            return
        if not isinstance(creator_channel, discord.VoiceChannel):
            await interaction.response.send_message(embed=make_embed("채널 오류", "해당 ID의 음성 채널을 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
            return
        if panel_channel is None or not is_text_sendable_channel(interaction.guild, panel_channel):
            await interaction.response.send_message(embed=make_embed("채널 오류", "해당 ID의 메시지를 보낼 수 있는 텍스트/공지 채널을 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
            return
        if creator_channel.category_id != category.id:
            await interaction.response.send_message(embed=make_embed("배치 오류", "통화방 생성 음성 채널을 입력한 카테고리 아래에 배치해주세요.", discord.Color.red()), ephemeral=True)
            return

        voice_cfg = get_voice_room_cfg(interaction.guild.id)
        voice_cfg["category_id"] = category.id
        voice_cfg["creator_channel_id"] = creator_channel.id
        voice_cfg["panel_channel_id"] = panel_channel.id
        store.save()
        await interaction.response.send_message(
            embed=make_embed(
                "통화방 생성 위치 저장 완료",
                f"카테고리: `{category.name}`\n생성 음성 채널: {creator_channel.mention}\n안내 패널 채널: {panel_channel.mention}",
                discord.Color.green(),
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await send_guild_log(
            interaction.guild,
            "통화방 설정 변경",
            discord.Color.blurple(),
            [
                ("항목", "생성 위치 ID 입력", True),
                ("카테고리", f"`{category.name}` / `{category.id}`", True),
                ("생성 음성 채널", f"{creator_channel.mention} / `{creator_channel.id}`", True),
                ("안내 패널 채널", f"{panel_channel.mention} / `{panel_channel.id}`", True),
            ],
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "voice_room")


class VoiceRoomDefaultLimitModal(discord.ui.Modal, title="통화방 기본 인원 제한"):
    default_user_limit = discord.ui.TextInput(label="기본 인원 제한", placeholder="0은 무제한, 1~99", min_length=1, max_length=2)

    def __init__(self, panel_message: Optional[discord.Message], guild_id: int):
        super().__init__()
        self.panel_message = panel_message
        self.default_user_limit.default = str(get_voice_room_default_limit(get_voice_room_cfg(guild_id)))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        value = parse_int(str(self.default_user_limit.value))
        if value is None or not (0 <= value <= 99):
            await interaction.response.send_message(embed=make_embed("입력 오류", "기본 인원 제한은 0~99 사이 숫자로 입력해주세요. 0은 무제한입니다.", discord.Color.red()), ephemeral=True)
            return

        voice_cfg = get_voice_room_cfg(interaction.guild.id)
        voice_cfg["default_user_limit"] = value
        store.save()
        limit_text = "무제한" if value == 0 else f"{value}명"
        await interaction.response.send_message(embed=make_embed("기본 인원 제한 저장 완료", f"새 통화방의 기본 인원 제한: **{limit_text}**", discord.Color.green()), ephemeral=True)
        await send_guild_log(interaction.guild, "통화방 설정 변경", discord.Color.blurple(), [("항목", "기본 인원 제한", True), ("값", limit_text, True)])
        await safe_category_refresh(self.panel_message, interaction.guild, "voice_room")


class VoiceRoomTextModal(discord.ui.Modal, title="통화방 안내/도움말 문구"):
    panel_title = discord.ui.TextInput(label="안내 패널 제목", min_length=1, max_length=256)
    panel_description = discord.ui.TextInput(label="안내 패널 내용", style=discord.TextStyle.paragraph, min_length=1, max_length=4000)
    panel_button_label = discord.ui.TextInput(label="도움말 버튼 이름", min_length=1, max_length=80)
    help_title = discord.ui.TextInput(label="도움말 제목", min_length=1, max_length=256)
    help_description = discord.ui.TextInput(label="도움말 내용", style=discord.TextStyle.paragraph, min_length=1, max_length=4000)

    def __init__(self, panel_message: Optional[discord.Message], guild_id: int):
        super().__init__()
        self.panel_message = panel_message
        voice_cfg = get_voice_room_cfg(guild_id)
        self.panel_title.default = str(voice_cfg.get("panel_title", "통화방 생성"))[:256]
        self.panel_description.default = str(voice_cfg.get("panel_description", ""))[:4000]
        self.panel_button_label.default = str(voice_cfg.get("panel_button_label", "도움말"))[:80]
        self.help_title.default = str(voice_cfg.get("help_title", "통화방 생성 도움말"))[:256]
        self.help_description.default = str(voice_cfg.get("help_description", ""))[:4000]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        voice_cfg = get_voice_room_cfg(interaction.guild.id)
        voice_cfg["panel_title"] = str(self.panel_title.value).strip()
        voice_cfg["panel_description"] = str(self.panel_description.value).strip()
        voice_cfg["panel_button_label"] = str(self.panel_button_label.value).strip()
        voice_cfg["help_title"] = str(self.help_title.value).strip()
        voice_cfg["help_description"] = str(self.help_description.value).strip()
        store.save()
        await interaction.response.send_message(embed=make_embed("통화방 안내 문구 저장 완료", "안내 패널과 도움말 문구를 저장했습니다.", discord.Color.green()), ephemeral=True)
        await send_guild_log(interaction.guild, "통화방 설정 변경", discord.Color.blurple(), [("항목", "안내 패널 / 도움말 문구", False)])
        await safe_category_refresh(self.panel_message, interaction.guild, "voice_room")



class ScrimSettingsView(AdminOnlyView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(PanelSelect())

    @discord.ui.button(label="채널/역할 선택", style=discord.ButtonStyle.success, custom_id="mention_proxy_scrim:basic_select", row=1)
    async def basic_select(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        view = ScrimBasicSelectView(interaction.message, interaction.guild)
        await interaction.response.send_message(embed=view.build_embed(interaction.guild), view=view, ephemeral=True)

    @discord.ui.button(label="시간/쿨타임/인원", style=discord.ButtonStyle.success, custom_id="mention_proxy_scrim:basic_settings", row=1)
    async def basic_settings(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(ScrimTimingSettingsModal(interaction.message))

    @discord.ui.button(label="생성 패널 문구", style=discord.ButtonStyle.success, custom_id="mention_proxy_scrim:panel_text", row=1)
    async def panel_text(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(ScrimPanelTextModal(interaction.message))

    @discord.ui.button(label="모집/하단 문구", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_scrim:recruit_text", row=2)
    async def recruit_text(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(ScrimRecruitTextModal(interaction.message))

    @discord.ui.button(label="알림/취소/종료 문구", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_scrim:notice_text", row=2)
    async def notice_text(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(ScrimNoticeTextModal(interaction.message))

    @discord.ui.button(label="진행 중인 내전 관리",style=discord.ButtonStyle.primary,custom_id="scrim2:overview",row=2)
    async def active_list(self,interaction,button):
        await flow.admin_menu(interaction)

    @discord.ui.button(label="음성방 및 내전챗",style=discord.ButtonStyle.secondary,custom_id="scrim2:rooms",row=4)
    async def voice_config(self,interaction,button):
        await interaction.response.send_modal(flow.Settings(interaction.guild,True))

    @discord.ui.button(label="연장 및 위임 시간",style=discord.ButtonStyle.secondary,custom_id="scrim2:times",row=4)
    async def timer_config(self,interaction,button):
        await interaction.response.send_modal(flow.Settings(interaction.guild,False))

    @discord.ui.button(label="유저 인원변경 ON/OFF", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_scrim:toggle_user_required", row=3)
    async def toggle_user_required(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        scrim_cfg = get_scrim_cfg(interaction.guild.id)
        scrim_cfg["allow_user_required_players"] = not bool(scrim_cfg.get("allow_user_required_players"))
        store.save()
        await send_guild_log(interaction.guild, "내전 설정 변경", discord.Color.blurple(), [("항목", "유저 필요 참가자 변경", True), ("상태", "허용" if scrim_cfg["allow_user_required_players"] else "관리자만", True)])
        await edit_panel(interaction, build_scrim_settings_embed(interaction.guild), ScrimSettingsView())

    @discord.ui.button(label="내전 생성 패널 발송", style=discord.ButtonStyle.primary, custom_id="mention_proxy_scrim:send_panel", row=3)
    async def send_panel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await send_scrim_panel_message(interaction)
        if interaction.guild:
            await safe_category_refresh(interaction.message, interaction.guild, "scrim")

    @discord.ui.button(label="새로고침", style=discord.ButtonStyle.primary, custom_id="mention_proxy_scrim:refresh", row=3)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await edit_panel(interaction, build_scrim_settings_embed(interaction.guild), ScrimSettingsView())


class ScrimPanelView(discord.ui.View):
    def __init__(self, button_label: str = "내전 열기"):
        super().__init__(timeout=None)
        self.create_scrim.label = button_label[:80] if button_label else "내전 열기"

    @discord.ui.button(label="내전 열기", style=discord.ButtonStyle.success, custom_id="mention_proxy_scrim:create")
    async def create_scrim(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        try:
            await flow.mode_menu(interaction)
        except flow.Reject as exc:
            await flow.reply(interaction,str(exc))


class ScrimBasicIdModal(discord.ui.Modal, title="내전 채널/역할 ID 직접 입력"):
    panel_channel_id = discord.ui.TextInput(label="내전 생성 패널 채널 ID", placeholder="Discord에서 복사한 숫자 ID", min_length=15, max_length=25)
    announce_channel_id = discord.ui.TextInput(label="내전 모집 공지 채널 ID", placeholder="Discord에서 복사한 숫자 ID", min_length=15, max_length=25)
    alert_role_id = discord.ui.TextInput(label="내전 알림 역할 ID", placeholder="Discord에서 복사한 숫자 ID", min_length=15, max_length=25)
    rules_channel_id = discord.ui.TextInput(label="내전 규칙 채널 ID", placeholder="Discord에서 복사한 숫자 ID", min_length=15, max_length=25)

    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__()
        self.panel_message = panel_message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        panel_id = parse_id(str(self.panel_channel_id.value))
        announce_id = parse_id(str(self.announce_channel_id.value))
        role_id = parse_id(str(self.alert_role_id.value))
        rules_id = parse_id(str(self.rules_channel_id.value))
        if None in [panel_id, announce_id, role_id, rules_id]:
            await interaction.response.send_message(embed=make_embed("입력 오류", "모든 ID를 제대로 입력해주세요.", discord.Color.red()), ephemeral=True)
            return

        panel_channel = interaction.guild.get_channel(int(panel_id))
        announce_channel = interaction.guild.get_channel(int(announce_id))
        alert_role = interaction.guild.get_role(int(role_id))
        rules_channel = interaction.guild.get_channel(int(rules_id))

        if panel_channel is None or not is_text_sendable_channel(interaction.guild, panel_channel):
            await interaction.response.send_message(embed=make_embed("채널 오류", "내전 생성 패널 채널은 텍스트/공지 채널이어야 합니다.", discord.Color.red()), ephemeral=True)
            return
        if announce_channel is None or not is_text_sendable_channel(interaction.guild, announce_channel):
            await interaction.response.send_message(embed=make_embed("채널 오류", "내전 모집 공지 채널은 텍스트/공지 채널이어야 합니다.", discord.Color.red()), ephemeral=True)
            return
        if alert_role is None:
            await interaction.response.send_message(embed=make_embed("역할 오류", "내전 알림 역할을 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
            return
        if rules_channel is None or is_category_channel(interaction.guild, rules_channel):
            await interaction.response.send_message(embed=make_embed("채널 오류", "내전 규칙 채널을 찾을 수 없거나 카테고리입니다.", discord.Color.red()), ephemeral=True)
            return

        scrim_cfg = get_scrim_cfg(interaction.guild.id)
        scrim_cfg["panel_channel_id"] = int(panel_id)
        scrim_cfg["announce_channel_id"] = int(announce_id)
        scrim_cfg["alert_role_id"] = int(role_id)
        scrim_cfg["rules_channel_id"] = int(rules_id)
        store.save()

        await interaction.response.send_message(embed=make_embed("내전 기본 대상 설정 완료", "입력한 채널과 역할 ID를 저장했습니다.", discord.Color.green()), ephemeral=True)
        await send_guild_log(
            interaction.guild,
            "내전 설정 변경",
            discord.Color.blurple(),
            [
                ("항목", "채널/역할 ID 직접 입력", True),
                ("생성 패널 채널", channel_text(interaction.guild, int(panel_id)), True),
                ("모집 공지 채널", channel_text(interaction.guild, int(announce_id)), True),
                ("알림 역할", role_text(interaction.guild, int(role_id)), True),
                ("규칙 채널", channel_text(interaction.guild, int(rules_id)), True),
            ],
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "scrim")


class ScrimTimingSettingsModal(discord.ui.Modal, title="내전 시간/쿨타임/인원 설정"):
    pre_notice_minutes = discord.ui.TextInput(label="시작 전 알림 분", placeholder="예: 5", min_length=1, max_length=4)
    cooldown_seconds = discord.ui.TextInput(label="개설 쿨타임 초", placeholder="예: 300", min_length=1, max_length=8)
    required_players = discord.ui.TextInput(label="기본 필요 참가자 수", placeholder="예: 10", min_length=1, max_length=2)

    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__()
        self.panel_message = panel_message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        pre_notice = parse_int(str(self.pre_notice_minutes.value))
        cooldown = parse_int(str(self.cooldown_seconds.value))
        required = parse_int(str(self.required_players.value))

        if pre_notice is None or cooldown is None or required is None:
            await interaction.response.send_message(embed=make_embed("입력 오류", "알림 분, 쿨타임, 필요 참가자 수는 숫자로만 입력해주세요.", discord.Color.red()), ephemeral=True)
            return
        if not (1 <= pre_notice <= 1440):
            await interaction.response.send_message(embed=make_embed("입력 오류", "시작 전 알림은 1~1440분만 가능합니다.", discord.Color.red()), ephemeral=True)
            return
        if not (0 <= cooldown <= 86400):
            await interaction.response.send_message(embed=make_embed("입력 오류", "개설 쿨타임은 0~86400초만 가능합니다.", discord.Color.red()), ephemeral=True)
            return
        if not (1 <= required <= MAX_SCRIM_PLAYERS):
            await interaction.response.send_message(embed=make_embed("입력 오류", f"기본 필요 참가자는 1~{MAX_SCRIM_PLAYERS}명만 가능합니다.", discord.Color.red()), ephemeral=True)
            return

        scrim_cfg = get_scrim_cfg(interaction.guild.id)
        scrim_cfg["pre_notice_minutes"] = pre_notice
        scrim_cfg["create_cooldown_seconds"] = cooldown
        scrim_cfg["required_players"] = required
        store.save()

        await interaction.response.send_message(
            embed=make_embed("내전 시간/쿨타임/인원 설정 완료", f"시작 전 알림: `{pre_notice}`분 전\n개설 쿨타임: `{cooldown}`초\n기본 필요 참가자: `{required}`명", discord.Color.green()),
            ephemeral=True,
        )
        await send_guild_log(
            interaction.guild,
            "내전 설정 변경",
            discord.Color.blurple(),
            [
                ("시작 전 알림", f"`{pre_notice}`분 전", True),
                ("개설 쿨타임", f"`{cooldown}`초", True),
                ("기본 필요 참가자", f"`{required}`명", True),
            ],
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "scrim")


class ScrimPanelTextModal(discord.ui.Modal, title="내전 생성 패널 문구"):
    panel_title = discord.ui.TextInput(label="패널 임베드 제목", placeholder="예: 내전 모집 열기", min_length=1, max_length=256)
    panel_description = discord.ui.TextInput(label="패널 임베드 내용", placeholder="아래 버튼을 눌러 내전을 열어주세요.", style=discord.TextStyle.paragraph, min_length=1, max_length=4000)
    button_label = discord.ui.TextInput(label="버튼 이름", placeholder="예: 내전 열기", min_length=1, max_length=80)
    creator_notice = discord.ui.TextInput(label="개설자 주의사항", placeholder="내전 생성자에게만 보일 주의사항", style=discord.TextStyle.paragraph, required=False, max_length=1000)

    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__()
        self.panel_message = panel_message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        scrim_cfg = get_scrim_cfg(interaction.guild.id)
        scrim_cfg["panel_title"] = str(self.panel_title.value).strip()
        scrim_cfg["panel_description"] = str(self.panel_description.value).strip()
        scrim_cfg["panel_button_label"] = str(self.button_label.value).strip()
        scrim_cfg["creator_notice"] = str(self.creator_notice.value).strip()
        store.save()

        await interaction.response.send_message(embed=make_embed("내전 생성 패널 문구 저장", "내전 생성 패널 문구와 개설자 주의사항을 저장했습니다.", discord.Color.green()), ephemeral=True)
        await send_guild_log(interaction.guild, "내전 설정 변경", discord.Color.blurple(), [("항목", "생성 패널 문구 / 개설자 주의사항", False)])
        await safe_category_refresh(self.panel_message, interaction.guild, "scrim")


class ScrimRecruitTextModal(discord.ui.Modal, title="내전 모집 공지 문구"):
    recruit_title = discord.ui.TextInput(label="모집 임베드 제목", placeholder="예: 내전 모집", min_length=1, max_length=256)
    recruit_description = discord.ui.TextInput(label="모집 공지 본문 템플릿", placeholder="{date} {weekday} {time_text} 내전을 진행하고자 합니다.", style=discord.TextStyle.paragraph, min_length=1, max_length=4000)
    recruit_footer = discord.ui.TextInput(label="하단 안내 문구 템플릿", placeholder="내전을 열고 싶나요? {panel_message_link} 참고!", style=discord.TextStyle.paragraph, required=False, max_length=1000)

    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__()
        self.panel_message = panel_message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        scrim_cfg = get_scrim_cfg(interaction.guild.id)
        scrim_cfg["recruit_title"] = str(self.recruit_title.value).strip()
        scrim_cfg["recruit_description_template"] = str(self.recruit_description.value).strip()
        scrim_cfg["recruit_footer_template"] = str(self.recruit_footer.value).strip()
        store.save()

        await interaction.response.send_message(embed=make_embed("내전 모집 공지 문구 저장", "내전 모집 공지 문구를 저장했습니다.", discord.Color.green()), ephemeral=True)
        await send_guild_log(interaction.guild, "내전 설정 변경", discord.Color.blurple(), [("항목", "모집/하단 문구", False)])
        await safe_category_refresh(self.panel_message, interaction.guild, "scrim")


class ScrimNoticeTextModal(discord.ui.Modal, title="내전 알림/취소/종료 문구"):
    reminder_title = discord.ui.TextInput(label="시작 전 알림 제목", placeholder="예: 내전 시작 전 알림", min_length=1, max_length=256)
    reminder_description = discord.ui.TextInput(label="시작 전 알림 본문", placeholder="{date} {weekday} {time_text} 내전이 곧 시작됩니다.", style=discord.TextStyle.paragraph, min_length=1, max_length=4000)
    cancel_title = discord.ui.TextInput(label="취소 알림 제목", placeholder="예: 내전 취소 알림", min_length=1, max_length=256)
    cancel_description = discord.ui.TextInput(label="취소 알림 본문", placeholder="{date} {weekday} {time_text} 예정 내전이 취소되었습니다.", style=discord.TextStyle.paragraph, min_length=1, max_length=4000)
    finish_description = discord.ui.TextInput(label="종료 알림 본문", placeholder="내전이 종료되었습니다. 모두 수고하셨습니다!", style=discord.TextStyle.paragraph, min_length=1, max_length=1000)

    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__()
        self.panel_message = panel_message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        scrim_cfg = get_scrim_cfg(interaction.guild.id)
        scrim_cfg["reminder_title"] = str(self.reminder_title.value).strip()
        scrim_cfg["reminder_description_template"] = str(self.reminder_description.value).strip()
        scrim_cfg["cancel_title"] = str(self.cancel_title.value).strip()
        scrim_cfg["cancel_description_template"] = str(self.cancel_description.value).strip()
        scrim_cfg["finish_description_template"] = str(self.finish_description.value).strip()
        store.save()

        await interaction.response.send_message(embed=make_embed("내전 알림 문구 저장", "내전 시작 전 알림, 취소 알림, 종료 알림 문구를 저장했습니다.", discord.Color.green()), ephemeral=True)
        await send_guild_log(interaction.guild, "내전 설정 변경", discord.Color.blurple(), [("항목", "알림/취소/종료 문구", False)])
        await safe_category_refresh(self.panel_message, interaction.guild, "scrim")


class CooldownPunishmentModal(discord.ui.Modal, title="쿨타임 · 제재 설정"):
    cooldown_seconds = discord.ui.TextInput(label="쿨타임 초", placeholder="예: 300", min_length=1, max_length=8)
    warning_delay_attempts = discord.ui.TextInput(label="경고 전 기본 안내 횟수", placeholder="예: 1", min_length=1, max_length=4)
    punishment_attempts = discord.ui.TextInput(label="경고 후 몇 회 더 반복 시 타임아웃", placeholder="예: 3", min_length=1, max_length=4)
    timeout_seconds = discord.ui.TextInput(label="타임아웃 초", placeholder="예: 60", min_length=1, max_length=8)

    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__()
        self.panel_message = panel_message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        cooldown = parse_int(str(self.cooldown_seconds.value))
        warning_delay = parse_int(str(self.warning_delay_attempts.value))
        attempts = parse_int(str(self.punishment_attempts.value))
        timeout = parse_int(str(self.timeout_seconds.value))

        if cooldown is None or warning_delay is None or attempts is None or timeout is None:
            await interaction.response.send_message(
                embed=make_embed("입력 오류", "모든 값은 숫자로만 입력해주세요. 예: `300`, `1`, `3`, `60`", discord.Color.red()),
                ephemeral=True,
            )
            return

        if not (0 <= cooldown <= 86400):
            await interaction.response.send_message(embed=make_embed("입력 오류", "쿨타임은 0~86400초만 가능합니다.", discord.Color.red()), ephemeral=True)
            return
        if not (0 <= warning_delay <= 99):
            await interaction.response.send_message(embed=make_embed("입력 오류", "경고 전 기본 안내 횟수는 0~99회만 가능합니다.", discord.Color.red()), ephemeral=True)
            return
        if not (1 <= attempts <= 99):
            await interaction.response.send_message(embed=make_embed("입력 오류", "경고 후 반복 횟수는 1~99회만 가능합니다.", discord.Color.red()), ephemeral=True)
            return
        if not (1 <= timeout <= 2419200):
            await interaction.response.send_message(embed=make_embed("입력 오류", "타임아웃은 1초~2419200초만 가능합니다.", discord.Color.red()), ephemeral=True)
            return

        cfg = store.guild(interaction.guild.id)
        cfg["cooldown_seconds"] = cooldown
        cfg["warning_delay_attempts"] = warning_delay
        cfg["punishment_attempts"] = attempts
        cfg["timeout_seconds"] = timeout
        store.save()

        if warning_delay == 0:
            warning_text = "첫 반복 호출부터 경고"
        else:
            warning_text = f"`{warning_delay}`회까지 기본 안내 후 경고"

        await interaction.response.send_message(
            embed=make_embed(
                "설정 변경 완료",
                (
                    f"쿨타임: `{cooldown}`초\n"
                    f"경고 시작: {warning_text}\n"
                    f"타임아웃 기준: 경고 후 `{attempts}`회 더 반복 호출\n"
                    f"타임아웃 시간: `{timeout}`초"
                ),
                discord.Color.green(),
            ),
            ephemeral=True,
        )
        if self.panel_message:
            await safe_category_refresh(self.panel_message, interaction.guild, "cooldown")


async def safe_category_refresh(message: Optional[discord.Message], guild: discord.Guild, category: str) -> None:
    if not message:
        return
    try:
        if category == "roles":
            await message.edit(embed=build_roles_embed(guild), view=RolesView())
        elif category == "notification":
            await message.edit(embed=build_notification_settings_embed(guild), view=NotificationSettingsView())
        elif category == "smart_notification":
            await message.edit(embed=build_smart_notification_settings_embed(guild), view=SmartNotificationSettingsView())
        elif category == "user_block":
            await message.edit(embed=build_user_block_settings_embed(guild), view=UserBlockSettingsView())
        elif category == "cooldown":
            await message.edit(embed=build_cooldown_embed(guild), view=CooldownView())
        elif category == "log":
            await message.edit(embed=build_log_embed(guild), view=LogView())
        elif category == "ticket":
            await message.edit(embed=build_ticket_embed(guild), view=TicketSettingsView())
        elif category == "scrim":
            await message.edit(embed=build_scrim_settings_embed(guild), view=ScrimSettingsView())
        elif category == "voice_room":
            await message.edit(embed=build_voice_room_settings_embed(guild), view=VoiceRoomSettingsView())
        elif category == "booster_role":
            await message.edit(embed=build_booster_settings_embed(guild), view=BoosterSettingsView())
        elif category == "welcome":
            await message.edit(embed=build_welcome_settings_embed(guild), view=WelcomeSettingsView())
        elif category == "onboarding_survey":
            await message.edit(embed=build_onboarding_survey_settings_embed(guild), view=OnboardingSurveySettingsView())
        elif category == "r6_drops":
            await message.edit(embed=r6_drops_status_embed(guild), view=R6DropsSettingsView())
        elif category == "admin":
            await message.edit(embed=build_admin_embed(guild), view=BotAdminView())
        elif category == "bot_presence":
            await message.edit(embed=build_bot_presence_embed(guild), view=BotPresenceSettingsView())
        else:
            await message.edit(embed=build_overview_embed(guild), view=AdminHomeView())
    except discord.HTTPException:
        pass


class LogChannelModal(discord.ui.Modal, title="로그 채널 설정"):
    channel_id = discord.ui.TextInput(label="로그 채널 ID", placeholder="Discord에서 복사한 숫자 ID", min_length=15, max_length=25)

    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__()
        self.panel_message = panel_message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        cid = parse_id(str(self.channel_id.value))
        if cid is None:
            await interaction.response.send_message(embed=make_embed("입력 오류", "채널 ID를 제대로 입력해주세요.", discord.Color.red()), ephemeral=True)
            return

        channel = interaction.guild.get_channel(cid)
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(embed=make_embed("채널 오류", "해당 ID의 텍스트 채널을 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
            return

        cfg = store.guild(interaction.guild.id)
        cfg["log_channel_id"] = cid
        cfg["log_enabled"] = True
        store.save()

        await interaction.response.send_message(embed=make_embed("로그 채널 설정 완료", f"로그 채널: {channel.mention}\n로그 상태: 활성화"), ephemeral=True)
        await safe_category_refresh(self.panel_message, interaction.guild, "log")


class RoleLinkIdModal(discord.ui.Modal, title="역할 연결 ID 직접 입력"):
    name = discord.ui.TextInput(label="알림 이름", placeholder="예: 랭겜 / 빠른매치 / 내전알림", min_length=1, max_length=30)
    trigger_role_id = discord.ui.TextInput(label="B유형 역할 ID", placeholder="유저가 멘션할 역할 ID", min_length=15, max_length=25)
    target_role_id = discord.ui.TextInput(label="A유형 역할 ID", placeholder="봇이 대신 호출할 역할 ID", min_length=15, max_length=25)

    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__()
        self.panel_message = panel_message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        trigger_id = parse_id(str(self.trigger_role_id.value))
        target_id = parse_id(str(self.target_role_id.value))
        if trigger_id is None or target_id is None:
            await interaction.response.send_message(embed=make_embed("입력 오류", "역할 ID를 제대로 입력해주세요.", discord.Color.red()), ephemeral=True)
            return

        trigger_role = interaction.guild.get_role(trigger_id)
        target_role = interaction.guild.get_role(target_id)
        if trigger_role is None or target_role is None:
            await interaction.response.send_message(embed=make_embed("역할 오류", "B유형 또는 A유형 역할을 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
            return

        cfg = store.guild(interaction.guild.id)
        cfg["role_map"][str(trigger_id)] = {"name": str(self.name.value).strip(), "target_role_id": target_id}
        store.save()

        await interaction.response.send_message(
            embed=make_embed("역할 연결 완료", f"**{self.name.value}**\n{trigger_role.mention} → {target_role.mention}", discord.Color.green()),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "roles")


class RoleLinkNameModal(discord.ui.Modal, title="역할 연결 이름"):
    name = discord.ui.TextInput(label="알림 이름", placeholder="예: 랭겜 / 빠른매치 / 내전알림", min_length=1, max_length=30)

    def __init__(self, panel_message: Optional[discord.Message], trigger_role_id: int, target_role_id: int):
        super().__init__()
        self.panel_message = panel_message
        self.trigger_role_id = int(trigger_role_id)
        self.target_role_id = int(target_role_id)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        trigger_role = interaction.guild.get_role(self.trigger_role_id)
        target_role = interaction.guild.get_role(self.target_role_id)

        if trigger_role is None or target_role is None:
            await interaction.response.send_message(embed=make_embed("역할 오류", "B유형 또는 A유형 역할을 찾을 수 없습니다.", discord.Color.red()), ephemeral=True)
            return

        cfg = store.guild(interaction.guild.id)
        cfg["role_map"][str(self.trigger_role_id)] = {"name": str(self.name.value).strip(), "target_role_id": self.target_role_id}
        store.save()

        await interaction.response.send_message(
            embed=make_embed("역할 연결 완료", f"**{self.name.value}**\n{trigger_role.mention} → {target_role.mention}", discord.Color.green()),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "roles")


class RoleUnlinkModal(discord.ui.Modal, title="역할 연결 해제"):
    trigger_role_id = discord.ui.TextInput(label="해제할 B유형 역할 ID", placeholder="Discord에서 복사한 숫자 ID", min_length=15, max_length=25)

    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__()
        self.panel_message = panel_message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        trigger_id = parse_id(str(self.trigger_role_id.value))
        if trigger_id is None:
            await interaction.response.send_message(embed=make_embed("입력 오류", "역할 ID를 제대로 입력해주세요.", discord.Color.red()), ephemeral=True)
            return

        cfg = store.guild(interaction.guild.id)
        removed = cfg["role_map"].pop(str(trigger_id), None)
        store.save()

        if removed:
            embed = make_embed("역할 연결 해제 완료", f"`{trigger_id}` 연결을 해제했습니다.")
        else:
            embed = make_embed("연결 없음", f"`{trigger_id}` 역할은 연결되어 있지 않습니다.", discord.Color.orange())
        await interaction.response.send_message(embed=embed, ephemeral=True)
        await safe_category_refresh(self.panel_message, interaction.guild, "roles")


class AdminAddModal(discord.ui.Modal, title="관리자 추가"):
    user_id = discord.ui.TextInput(label="추가할 유저 ID", placeholder="Discord에서 복사한 숫자 ID", min_length=15, max_length=25)

    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__()
        self.panel_message = panel_message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        uid = parse_id(str(self.user_id.value))
        if uid is None:
            await interaction.response.send_message(embed=make_embed("입력 오류", "유저 ID를 제대로 입력해주세요.", discord.Color.red()), ephemeral=True)
            return
        cfg = store.guild(interaction.guild.id)
        if uid not in cfg["admins"]:
            cfg["admins"].append(uid)
            store.save()
        await interaction.response.send_message(embed=make_embed("관리자 추가 완료", f"<@{uid}> 님을 봇 관리자에 추가했습니다."), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await safe_category_refresh(self.panel_message, interaction.guild, "admin")


class AdminRemoveModal(discord.ui.Modal, title="관리자 제거"):
    user_id = discord.ui.TextInput(label="제거할 유저 ID", placeholder="Discord에서 복사한 숫자 ID", min_length=15, max_length=25)

    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__()
        self.panel_message = panel_message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        uid = parse_id(str(self.user_id.value))
        if uid is None:
            await interaction.response.send_message(embed=make_embed("입력 오류", "유저 ID를 제대로 입력해주세요.", discord.Color.red()), ephemeral=True)
            return
        if uid == OWNER_ID:
            await interaction.response.send_message(embed=make_embed("제거 불가", "최고 관리자는 제거할 수 없습니다.", discord.Color.red()), ephemeral=True)
            return

        cfg = store.guild(interaction.guild.id)
        if uid in cfg["admins"]:
            cfg["admins"].remove(uid)
            store.save()
            embed = make_embed("관리자 제거 완료", f"<@{uid}> 님을 봇 관리자에서 제거했습니다.")
        else:
            embed = make_embed("관리자 아님", f"<@{uid}> 님은 봇 관리자 목록에 없습니다.", discord.Color.orange())
        await interaction.response.send_message(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await safe_category_refresh(self.panel_message, interaction.guild, "admin")



async def require_booster_role(
    interaction: discord.Interaction,
) -> tuple[Optional[discord.Member], Optional[discord.Role], Optional[dict]]:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return None, None, None

    member = interaction.user
    if not member_is_boosting(member):
        await interaction.response.send_message(
            embed=make_embed("사용 불가", "현재 이 서버를 부스트 중인 멤버만 사용할 수 있습니다.", discord.Color.orange()),
            ephemeral=True,
        )
        return None, None, None

    cfg = get_booster_cfg(interaction.guild.id)
    entry = cfg.get("roles", {}).get(str(member.id))
    if not entry:
        await interaction.response.send_message(
            embed=make_embed("전용 역할 없음", "먼저 `전용 역할 생성` 버튼을 눌러 역할을 만들어주세요.", discord.Color.orange()),
            ephemeral=True,
        )
        return None, None, None

    role = interaction.guild.get_role(int(entry.get("role_id", 0)))
    if role is None:
        cfg.get("roles", {}).pop(str(member.id), None)
        store.save()
        await interaction.response.send_message(
            embed=make_embed("역할 없음", "기존 전용 역할을 찾을 수 없습니다. `전용 역할 생성`으로 다시 만들어주세요.", discord.Color.orange()),
            ephemeral=True,
        )
        return None, None, None

    return member, role, entry


class BoosterPanelChannelSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__(timeout=300)
        self.panel_message = panel_message
        self.add_item(BoosterPanelChannelSelect())


class BoosterPanelChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="부스터 역할 패널을 보낼 채널을 선택하세요.",
            channel_types=TEXT_CHANNEL_SELECT_TYPES,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        selected = self.values[0]
        channel_id = selected_channel_id(selected)
        channel = interaction.guild.get_channel(int(channel_id)) if channel_id else None
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(
                embed=make_embed("채널 오류", "메시지를 보낼 수 있는 텍스트 채널을 선택해주세요.", discord.Color.red()),
                ephemeral=True,
            )
            return

        cfg = get_booster_cfg(interaction.guild.id)
        cfg["panel_channel_id"] = channel.id
        store.save()
        await interaction.response.edit_message(
            embed=make_embed("패널 채널 저장 완료", f"부스터 역할 패널 채널: {channel.mention}", discord.Color.green()),
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await safe_category_refresh(self.view.panel_message, interaction.guild, "booster_role")


class BoosterPanelTextModal(discord.ui.Modal, title="부스터 역할 패널 문구"):
    panel_title = discord.ui.TextInput(label="패널 제목", min_length=1, max_length=256)
    panel_description = discord.ui.TextInput(
        label="패널 내용",
        style=discord.TextStyle.paragraph,
        min_length=1,
        max_length=4000,
    )

    def __init__(self, panel_message: Optional[discord.Message], guild_id: int):
        super().__init__()
        self.panel_message = panel_message
        cfg = get_booster_cfg(guild_id)
        self.panel_title.default = str(cfg.get("panel_title", "서버 부스터 전용 역할"))[:256]
        self.panel_description.default = str(cfg.get("panel_description", ""))[:4000]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        cfg = get_booster_cfg(interaction.guild.id)
        cfg["panel_title"] = str(self.panel_title.value).strip()
        cfg["panel_description"] = str(self.panel_description.value).strip()
        store.save()
        await refresh_booster_public_panel(interaction.guild)
        await interaction.response.send_message(
            embed=make_embed("패널 문구 저장 완료", "부스터 역할 패널 문구를 저장했습니다.", discord.Color.green()),
            ephemeral=True,
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "booster_role")


class BoosterBoostCountSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__(timeout=300)
        self.panel_message = panel_message
        self.add_item(BoosterBoostCountUserSelect())


class BoosterBoostCountUserSelect(discord.ui.UserSelect):
    def __init__(self):
        super().__init__(
            placeholder="부스트 개수를 설정할 유저를 선택하세요.",
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        selected = self.values[0]
        member = interaction.guild.get_member(selected.id)
        if member is None:
            member = await resolve_member(interaction.guild, selected.id)
        if member is None:
            await interaction.response.send_message(
                embed=make_embed("멤버 오류", "선택한 유저의 서버 멤버 정보를 찾을 수 없습니다.", discord.Color.red()),
                ephemeral=True,
            )
            return
        if not member_is_boosting(member):
            await interaction.response.send_message(
                embed=make_embed("설정 불가", "현재 서버를 부스트 중인 유저만 부스트 개수를 설정할 수 있습니다.", discord.Color.orange()),
                ephemeral=True,
            )
            return

        await interaction.response.send_modal(
            BoosterBoostCountModal(self.view.panel_message, interaction.guild.id, member.id)
        )


class BoosterBoostCountModal(discord.ui.Modal, title="부스터 개수 설정"):
    count = discord.ui.TextInput(
        label="현재 이 유저의 부스트 개수",
        placeholder="예: 1, 2, 3",
        min_length=1,
        max_length=2,
    )

    def __init__(self, panel_message: Optional[discord.Message], guild_id: int, user_id: int):
        super().__init__()
        self.panel_message = panel_message
        self.guild_id = guild_id
        self.user_id = user_id
        self.count.default = str(booster_boost_count(guild_id, user_id))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        value = parse_int(str(self.count.value))
        if value is None or not (1 <= value <= 99):
            await interaction.response.send_message(
                embed=make_embed("입력 오류", "부스트 개수는 1~99 사이의 숫자로 입력해주세요.", discord.Color.red()),
                ephemeral=True,
            )
            return

        member = await resolve_member(interaction.guild, self.user_id)
        if not member or not member_is_boosting(member):
            await interaction.response.send_message(
                embed=make_embed("설정 불가", "해당 유저는 현재 서버를 부스트 중이 아닙니다.", discord.Color.orange()),
                ephemeral=True,
            )
            return

        cfg = get_booster_cfg(interaction.guild.id)
        cfg.setdefault("boost_counts", {})[str(self.user_id)] = value
        store.save()
        await reorder_booster_roles(interaction.guild, "관리자 부스트 개수 변경 후 정렬")
        await interaction.response.send_message(
            embed=make_embed(
                "부스트 개수 저장 완료",
                f"{member.mention}님의 부스트 개수를 `{value}`개로 저장하고 전용 역할 순서를 다시 정렬했습니다.",
                discord.Color.green(),
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await send_guild_log(
            interaction.guild,
            "부스터 개수 수동 설정",
            discord.Color.blurple(),
            [
                ("대상", f"{member.mention} / `{member.id}`", True),
                ("개수", f"`{value}`개", True),
                ("관리자", f"<@{interaction.user.id}> / `{interaction.user.id}`", True),
            ],
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "booster_role")


class NotificationChannelSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message], kind: str):
        super().__init__(timeout=300)
        self.panel_message = panel_message
        self.kind = kind
        self.add_item(NotificationChannelSelect(kind))


class NotificationChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, kind: str):
        self.kind = kind
        placeholder = "유저 설정 패널 채널을 선택하세요."
        if kind == "mention":
            placeholder = "개인 멘션 전용 채널을 선택하세요."
        super().__init__(
            placeholder=placeholder,
            channel_types=TEXT_CHANNEL_SELECT_TYPES,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        channel = self.values[0]
        if not is_text_sendable_channel(interaction.guild, channel):
            await interaction.response.send_message(
                embed=make_embed("채널 오류", "메시지를 보낼 수 있는 텍스트/공지 채널만 선택할 수 있습니다.", discord.Color.red()),
                ephemeral=True,
            )
            return
        channel_id = selected_channel_id(channel)
        if channel_id is None:
            await interaction.response.send_message(
                embed=make_embed("채널 오류", "선택한 채널 ID를 읽을 수 없습니다.", discord.Color.red()),
                ephemeral=True,
            )
            return

        cfg = get_notification_cfg(interaction.guild.id)
        key = "panel_channel_id" if self.kind == "panel" else "mention_channel_id"
        cfg[key] = channel_id
        store.save()
        title = "유저 설정 패널 채널 저장 완료" if self.kind == "panel" else "개인 멘션 전용 채널 저장 완료"
        await interaction.response.edit_message(
            embed=make_embed(title, f"설정 채널: {selected_channel_mention(channel)}", discord.Color.green()),
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await safe_category_refresh(self.view.panel_message, interaction.guild, "notification")


class NotificationFilteredRolesSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__(timeout=300)
        self.panel_message = panel_message
        self.add_item(NotificationFilteredRolesSelect())


class NotificationFilteredRolesSelect(discord.ui.RoleSelect):
    def __init__(self):
        super().__init__(
            placeholder="개인 알림 필터를 적용할 호출 역할을 선택하세요. (최대 4개)",
            min_values=1,
            max_values=4,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        cfg = store.guild(interaction.guild.id)
        selected_ids = [int(role.id) for role in self.values]
        invalid = [role_id for role_id in selected_ids if str(role_id) not in cfg.get("role_map", {})]
        if invalid:
            await interaction.response.send_message(
                embed=make_embed(
                    "역할 선택 오류",
                    "개인 필터 대상은 `역할 연결`에 등록된 B유형 호출 역할만 선택할 수 있습니다.",
                    discord.Color.red(),
                ),
                ephemeral=True,
            )
            return
        notification_cfg = get_notification_cfg(interaction.guild.id)
        notification_cfg["filtered_trigger_role_ids"] = selected_ids
        store.save()
        await interaction.response.edit_message(
            embed=make_embed(
                "개인 필터 역할 저장 완료",
                "선택한 호출 역할은 개인별 시간/요일 설정과 전역 유저 차단을 적용합니다.",
                discord.Color.green(),
            ),
            view=None,
        )
        await safe_category_refresh(self.view.panel_message, interaction.guild, "notification")


class NotificationPanelTextModal(discord.ui.Modal, title="시간표별 알림 패널 문구"):
    panel_title = discord.ui.TextInput(label="패널 제목", min_length=1, max_length=256)
    panel_description = discord.ui.TextInput(label="패널 내용", style=discord.TextStyle.paragraph, min_length=1, max_length=1500)

    def __init__(self, panel_message: Optional[discord.Message], guild_id: int):
        super().__init__()
        self.panel_message = panel_message
        cfg = get_notification_cfg(guild_id)
        self.panel_title.default = str(cfg.get("panel_title", "시간표별 알림 수신 설정"))
        self.panel_description.default = str(cfg.get("panel_description", ""))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        cfg = get_notification_cfg(interaction.guild.id)
        cfg["panel_title"] = str(self.panel_title.value).strip()
        cfg["panel_description"] = str(self.panel_description.value).strip()
        store.save()
        await interaction.response.send_message(
            embed=make_embed("패널 문구 저장 완료", "시간표별 알림 수신 설정 패널 문구를 저장했습니다.", discord.Color.green()),
            ephemeral=True,
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "notification")


class NotificationHintTextModal(discord.ui.Modal, title="알림 하단 안내 문구"):
    hint_text = discord.ui.TextInput(
        label="안내 문구 (비워두면 표시 안 함)",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=500,
        placeholder="-# 알림 멘션이 부담스럽다면 {panel_channel}에서 시간표별 알림 수신 시간을 조정해보세요.",
    )

    def __init__(self, panel_message: Optional[discord.Message], guild_id: int):
        super().__init__()
        self.panel_message = panel_message
        cfg = get_notification_cfg(guild_id)
        self.hint_text.default = str(
            cfg.get(
                "mention_hint_text",
                "-# 알림 멘션이 부담스럽다면 {panel_channel}에서 시간표별 알림 수신 시간을 조정해보세요.",
            )
            or ""
        )[:500]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        cfg = get_notification_cfg(interaction.guild.id)
        value = str(self.hint_text.value or "").strip()
        cfg["mention_hint_text"] = value
        store.save()
        desc = (
            "알림 패널 하단 안내 문구를 저장했습니다.\n사용 가능 변수: `{panel_channel}`"
            if value
            else "알림 패널 하단 안내 문구를 비워 표시하지 않도록 저장했습니다."
        )
        await interaction.response.send_message(
            embed=make_embed("안내 문구 저장 완료", desc, discord.Color.green()),
            ephemeral=True,
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "notification")


class NotificationSettingsView(AdminOnlyView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(PanelSelect())

    @discord.ui.button(label="패널 채널", style=discord.ButtonStyle.success, custom_id="mention_proxy_notification:panel_channel", row=1)
    async def panel_channel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed("시간표별 알림 패널 채널", "유저용 시간표별 알림 수신 설정 패널을 보낼 채널을 선택하세요."),
            view=NotificationChannelSelectView(interaction.message, "panel"),
            ephemeral=True,
        )

    @discord.ui.button(label="멘션 전용 채널", style=discord.ButtonStyle.success, custom_id="mention_proxy_notification:mention_channel", row=1)
    async def mention_channel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed("개인 멘션 전용 채널", "필터링된 실제 유저 멘션을 보내고 즉시 삭제할 채널을 선택하세요."),
            view=NotificationChannelSelectView(interaction.message, "mention"),
            ephemeral=True,
        )

    @discord.ui.button(label="적용 역할 선택", style=discord.ButtonStyle.success, custom_id="mention_proxy_notification:roles", row=1)
    async def roles(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed("개인 필터 적용 역할", "빠른매치 / 무계급 / 랭크 / 내전의 B유형 호출 역할을 선택하세요."),
            view=NotificationFilteredRolesSelectView(interaction.message),
            ephemeral=True,
        )

    @discord.ui.button(label="적용 역할 초기화", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_notification:clear_roles", row=2)
    async def clear_roles(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        cfg = get_notification_cfg(interaction.guild.id)
        cfg["filtered_trigger_role_ids"] = []
        store.save()
        await edit_panel(interaction, build_notification_settings_embed(interaction.guild), NotificationSettingsView())

    @discord.ui.button(label="패널 문구", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_notification:text", row=2)
    async def panel_text(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await interaction.response.send_modal(NotificationPanelTextModal(interaction.message, interaction.guild.id))

    @discord.ui.button(label="안내 문구", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_notification:hint_text", row=2)
    async def hint_text(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await interaction.response.send_modal(NotificationHintTextModal(interaction.message, interaction.guild.id))

    @discord.ui.button(label="패널 발송", style=discord.ButtonStyle.primary, custom_id="mention_proxy_notification:send_panel", row=2)
    async def send_panel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await send_notification_panel_message(interaction)
        if interaction.guild:
            await safe_category_refresh(interaction.message, interaction.guild, "notification")

    @discord.ui.button(label="새로고침", style=discord.ButtonStyle.primary, custom_id="mention_proxy_notification:refresh", row=3)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await edit_panel(interaction, build_notification_settings_embed(interaction.guild), NotificationSettingsView())


class SmartNotificationPanelChannelSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__(timeout=300)
        self.panel_message = panel_message
        self.add_item(SmartNotificationPanelChannelSelect())


class SmartNotificationPanelChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="스마트 알림 패널을 보낼 채널을 선택하세요.",
            channel_types=TEXT_CHANNEL_SELECT_TYPES,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        channel = self.values[0]
        if not is_text_sendable_channel(interaction.guild, channel):
            await interaction.response.send_message("텍스트/공지 채널만 선택해주세요.", ephemeral=True)
            return
        channel_id = selected_channel_id(channel)
        if channel_id is None:
            await interaction.response.send_message("채널 ID를 확인할 수 없습니다.", ephemeral=True)
            return
        cfg = get_smart_notification_cfg(interaction.guild.id)
        cfg["panel_channel_id"] = channel_id
        cfg["panel_message_id"] = None
        store.save()
        await interaction.response.edit_message(
            embed=make_embed("스마트 알림 패널 채널 설정 완료", selected_channel_mention(channel), discord.Color.green()),
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await safe_category_refresh(self.view.panel_message, interaction.guild, "smart_notification")


class SmartNotificationPanelTextModal(discord.ui.Modal, title="스마트 알림 패널 문구"):
    panel_title = discord.ui.TextInput(label="패널 제목", min_length=1, max_length=256)
    panel_description = discord.ui.TextInput(label="패널 설명", style=discord.TextStyle.paragraph, min_length=1, max_length=3500)
    panel_button_label = discord.ui.TextInput(label="설정 버튼 문구", min_length=1, max_length=80)

    def __init__(self, panel_message: Optional[discord.Message], guild_id: int):
        super().__init__()
        self.panel_message = panel_message
        cfg = get_smart_notification_cfg(guild_id)
        self.panel_title.default = str(cfg.get("panel_title", "스마트 알림 수신 설정"))
        self.panel_description.default = str(cfg.get("panel_description", ""))
        self.panel_button_label.default = str(cfg.get("panel_button_label", "스마트 알림 설정"))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not is_admin(interaction.guild.id, interaction.user.id):
            return
        cfg = get_smart_notification_cfg(interaction.guild.id)
        cfg["panel_title"] = str(self.panel_title.value).strip()
        cfg["panel_description"] = str(self.panel_description.value).strip()
        cfg["panel_button_label"] = str(self.panel_button_label.value).strip()
        store.save()
        await refresh_smart_notification_public_panel(interaction.guild)
        await interaction.response.send_message(
            embed=make_embed("패널 문구 저장 완료", "제목·설명·버튼 문구를 저장하고 기존 공개 패널에 반영했습니다.", discord.Color.green()),
            ephemeral=True,
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "smart_notification")


class SmartNotificationSettingsView(AdminOnlyView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(PanelSelect())

    @discord.ui.button(label="패널 채널", style=discord.ButtonStyle.success, custom_id="mention_proxy_smart:panel_channel", row=1)
    async def panel_channel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed("스마트 알림 패널 채널", "별도 스마트 알림 패널을 보낼 채널을 선택하세요."),
            view=SmartNotificationPanelChannelSelectView(interaction.message),
            ephemeral=True,
        )

    @discord.ui.button(label="패널 문구", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_smart:text", row=1)
    async def panel_text(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await interaction.response.send_modal(SmartNotificationPanelTextModal(interaction.message, interaction.guild.id))

    @discord.ui.button(label="패널 발송", style=discord.ButtonStyle.primary, custom_id="mention_proxy_smart:send_panel", row=1)
    async def send_panel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await send_smart_notification_panel_message(interaction)
        if interaction.guild:
            await safe_category_refresh(interaction.message, interaction.guild, "smart_notification")

    @discord.ui.button(label="패널 갱신", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_smart:update_panel", row=2)
    async def update_panel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        await refresh_smart_notification_public_panel(interaction.guild)
        await edit_panel(interaction, build_smart_notification_settings_embed(interaction.guild), SmartNotificationSettingsView())

    @discord.ui.button(label="새로고침", style=discord.ButtonStyle.primary, custom_id="mention_proxy_smart:refresh", row=2)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await edit_panel(interaction, build_smart_notification_settings_embed(interaction.guild), SmartNotificationSettingsView())


class UserBlockAdminReasonsView(AdminOnlyView):
    def __init__(self, page: int = 0):
        super().__init__(timeout=300)
        self.page = max(0, int(page))

    async def show_page(self, interaction: discord.Interaction, page: int) -> None:
        if not interaction.guild:
            return
        cfg = get_user_block_cfg(interaction.guild.id)
        total = sum(len(get_blocked_user_ids(interaction.guild.id, int(uid))) for uid in cfg.get("blocked_users", {}) if str(uid).isdigit())
        last_page = max(0, (total - 1) // 5)
        self.page = max(0, min(page, last_page))
        await interaction.response.edit_message(
            embed=build_admin_block_reasons_embed(interaction.guild, self.page),
            view=UserBlockAdminReasonsView(self.page),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(label="이전", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.show_page(interaction, self.page - 1)

    @discord.ui.button(label="다음", style=discord.ButtonStyle.primary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.show_page(interaction, self.page + 1)

class UserBlockPanelChannelSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__(timeout=300)
        self.panel_message = panel_message
        self.add_item(UserBlockPanelChannelSelect())


class UserBlockPanelChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="유저 차단 패널을 보낼 채널을 선택하세요.",
            channel_types=TEXT_CHANNEL_SELECT_TYPES,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        channel = self.values[0]
        if not is_text_sendable_channel(interaction.guild, channel):
            await interaction.response.send_message(
                embed=make_embed("채널 오류", "메시지를 보낼 수 있는 텍스트/공지 채널만 선택할 수 있습니다.", discord.Color.red()),
                ephemeral=True,
            )
            return
        channel_id = selected_channel_id(channel)
        if channel_id is None:
            await interaction.response.send_message(embed=make_embed("채널 오류", "선택한 채널 ID를 읽을 수 없습니다.", discord.Color.red()), ephemeral=True)
            return
        cfg = get_user_block_cfg(interaction.guild.id)
        cfg["panel_channel_id"] = channel_id
        store.save()
        await interaction.response.edit_message(
            embed=make_embed("유저 차단 패널 채널 저장 완료", f"패널 채널: {selected_channel_mention(channel)}", discord.Color.green()),
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await safe_category_refresh(self.view.panel_message, interaction.guild, "user_block")


class UserBlockPanelTextModal(discord.ui.Modal, title="유저 차단 패널 문구"):
    panel_title = discord.ui.TextInput(label="패널 제목", min_length=1, max_length=256)
    panel_description = discord.ui.TextInput(label="패널 내용", style=discord.TextStyle.paragraph, min_length=1, max_length=1500)

    def __init__(self, panel_message: Optional[discord.Message], guild_id: int):
        super().__init__()
        self.panel_message = panel_message
        cfg = get_user_block_cfg(guild_id)
        self.panel_title.default = str(cfg.get("panel_title", "개인 유저 차단 관리"))
        self.panel_description.default = str(cfg.get("panel_description", ""))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        cfg = get_user_block_cfg(interaction.guild.id)
        cfg["panel_title"] = str(self.panel_title.value).strip()
        cfg["panel_description"] = str(self.panel_description.value).strip()
        store.save()
        await interaction.response.send_message(
            embed=make_embed("패널 문구 저장 완료", "유저 차단 패널 문구를 저장했습니다.", discord.Color.green()),
            ephemeral=True,
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "user_block")


class UserBlockSettingsView(AdminOnlyView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(PanelSelect())

    @discord.ui.button(label="차단 사유 조회", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_user_block:reasons", row=2)
    async def reasons(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_message(
            embed=build_admin_block_reasons_embed(interaction.guild),
            view=UserBlockAdminReasonsView(),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(label="패널 채널", style=discord.ButtonStyle.success, custom_id="mention_proxy_user_block:panel_channel", row=1)
    async def panel_channel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed("유저 차단 패널 채널", "유저용 개인 차단 패널을 보낼 채널을 선택하세요."),
            view=UserBlockPanelChannelSelectView(interaction.message),
            ephemeral=True,
        )

    @discord.ui.button(label="패널 문구", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_user_block:text", row=1)
    async def panel_text(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await interaction.response.send_modal(UserBlockPanelTextModal(interaction.message, interaction.guild.id))

    @discord.ui.button(label="패널 발송", style=discord.ButtonStyle.primary, custom_id="mention_proxy_user_block:send_panel", row=1)
    async def send_panel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await send_user_block_panel_message(interaction)
        if interaction.guild:
            await safe_category_refresh(interaction.message, interaction.guild, "user_block")

    @discord.ui.button(label="새로고침", style=discord.ButtonStyle.primary, custom_id="mention_proxy_user_block:refresh", row=2)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await edit_panel(interaction, build_user_block_settings_embed(interaction.guild), UserBlockSettingsView())


class NotificationPublicPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="시간표별 알림 설정", emoji="🔔", style=discord.ButtonStyle.primary, custom_id="mention_proxy_notification_user:open")
    async def open_settings(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        if not await check_member_recruit_notification_role(interaction):
            return
        await interaction.response.send_message(
            embed=build_notification_user_embed(interaction.guild, interaction.user.id),
            view=NotificationUserSettingsView(interaction.guild.id, interaction.user.id),
            ephemeral=True,
        )


class NotificationUserSettingsView(discord.ui.View):
    def __init__(self, guild_id: int, user_id: int):
        super().__init__(timeout=600)
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        settings = get_notification_user_settings(self.guild_id, self.user_id)
        if settings.get("paused") or notification_snooze_active(settings):
            self.pause_resume.label = "알림 다시 켜기"
            self.pause_resume.style = discord.ButtonStyle.success

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return False
        return await check_member_recruit_notification_role(interaction)

    @discord.ui.button(label="기본 설정", style=discord.ButtonStyle.primary, row=0)
    async def basic(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        settings = get_notification_user_settings(self.guild_id, self.user_id)
        grid = notification_hour_grid_from_settings(settings)
        first_day = list(grid[0])
        grid = [list(first_day) for _ in range(7)]

        if notification_checkbox_modal_supported():
            description = "모든 요일에 같은 시간을 적용합니다. `시간 선택`에서 원하는 시간을 체크하세요."
            view = NotificationBasicCheckboxEditorView(self.guild_id, self.user_id, grid, "circle")
        else:
            description = "현재 환경에서는 시간 버튼으로 편집합니다."
            view = NotificationBasicHourEditorView(self.guild_id, self.user_id, grid, "circle")

        embed = build_notification_schedule_embed(
            interaction.guild,
            self.user_id,
            "🔔 기본 알림 시간표",
            description,
            grid,
        )
        attachments = notification_schedule_attachments(grid, "circle")
        if attachments:
            embed.set_image(url="attachment://notification_schedule.png")
        await interaction.response.edit_message(
            embed=embed,
            view=view,
            attachments=attachments,
        )

    @discord.ui.button(label="요일별 설정", style=discord.ButtonStyle.primary, row=0)
    async def advanced(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        settings = get_notification_user_settings(self.guild_id, self.user_id)
        grid = notification_hour_grid_from_settings(settings)

        if notification_checkbox_modal_supported():
            description = "요일별로 시간을 다르게 정하거나 여러 요일을 한꺼번에 편집할 수 있습니다."
            view = NotificationAdvancedCheckboxDaySelectView(self.guild_id, self.user_id, grid, "circle")
        else:
            description = "현재 환경에서는 시간 버튼으로 편집합니다."
            view = NotificationAdvancedDaySelectView(self.guild_id, self.user_id, grid, "circle")

        embed = build_notification_schedule_embed(
            interaction.guild,
            self.user_id,
            "🔔 요일별 알림 시간표",
            description,
            grid,
        )
        attachments = notification_schedule_attachments(grid, "circle")
        if attachments:
            embed.set_image(url="attachment://notification_schedule.png")
        await interaction.response.edit_message(
            embed=embed,
            view=view,
            attachments=attachments,
        )

    @discord.ui.button(label="잠시 끄기", style=discord.ButtonStyle.secondary, row=0)
    async def snooze(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(
            embed=make_embed(
                "🌙 알림 잠시 끄기",
                "원하는 단위를 선택한 뒤 기간을 직접 입력하세요. 기간이 끝나면 자동으로 다시 켜집니다.",
                discord.Color.blurple(),
            ),
            view=NotificationSnoozeUnitView(self.guild_id, self.user_id),
            attachments=[],
        )

    @discord.ui.button(label="알림 일시정지", style=discord.ButtonStyle.danger, row=1)
    async def pause_resume(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        settings = get_notification_user_settings(self.guild_id, self.user_id, create=True)
        was_disabled = bool(settings.get("paused") or notification_snooze_active(settings))
        if was_disabled:
            settings["paused"] = False
            settings["snooze_until"] = None
            title = "알림을 다시 켰습니다"
            description = "기존 시간표 설정에 따라 다시 알림을 받습니다."
        else:
            settings["paused"] = True
            settings["snooze_until"] = None
            title = "알림을 일시정지했습니다"
            description = "직접 다시 켤 때까지 개인 구인 알림을 받지 않습니다."
        store.save()
        await finish_notification_settings(interaction, title, description)

    @discord.ui.button(label="설정 초기화", style=discord.ButtonStyle.secondary, row=1)
    async def reset(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        cfg = get_notification_cfg(self.guild_id)
        cfg.setdefault("user_settings", {}).pop(str(self.user_id), None)
        store.save()
        await finish_notification_settings(
            interaction,
            "알림 설정을 초기화했습니다",
            "시간 제한을 없애고 기본 상태인 항상 수신으로 되돌렸습니다.",
        )

    @discord.ui.button(label="닫기", style=discord.ButtonStyle.secondary, row=1)
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        try:
            await interaction.delete_original_response()
        except (discord.NotFound, discord.HTTPException):
            pass


class NotificationHourButton(discord.ui.Button):
    def __init__(
        self,
        guild_id: int,
        user_id: int,
        hour: int,
        grid: list[list[bool]],
        mode: str,
        editing_day: Optional[int] = None,
        view_mode: str = "circle",
        period: str = "am",
    ):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.hour = int(hour)
        self.grid = [list(day) for day in grid]
        self.mode = str(mode)
        self.editing_day = editing_day
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        self.period = "pm" if str(period) == "pm" else "am"
        if self.mode == "basic":
            enabled = bool(self.grid[0][self.hour])
        else:
            enabled = bool(self.grid[int(self.editing_day)][self.hour])
        super().__init__(
            label=notification_hour_label(self.hour),
            emoji=notification_clock_emoji(self.hour),
            style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.secondary,
            row=(self.hour % 12) // 4,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return

        grid = [list(day) for day in self.grid]
        if self.mode == "basic":
            new_value = not bool(grid[0][self.hour])
            for weekday in range(7):
                grid[weekday][self.hour] = new_value
            embed = build_notification_schedule_embed(
                interaction.guild,
                self.user_id,
                "🔔 기본 알림 시간표",
                "모든 요일에 동일하게 적용할 시간을 버튼으로 선택하세요.",
                grid,
            )
            view = NotificationBasicHourEditorView(
                self.guild_id,
                self.user_id,
                grid,
                self.view_mode,
                self.period,
            )
        else:
            day = int(self.editing_day)
            grid[day][self.hour] = not bool(grid[day][self.hour])
            embed = build_notification_schedule_embed(
                interaction.guild,
                self.user_id,
                "🔔 요일별 알림 시간표",
                f"**{NOTIFICATION_WEEKDAY_LABELS[day]}요일**에 알림을 받을 시간을 선택하세요.",
                grid,
                editing_day=day,
            )
            view = NotificationAdvancedHourEditorView(
                self.guild_id,
                self.user_id,
                grid,
                day,
                self.view_mode,
                self.period,
            )

        attachments = notification_schedule_attachments(grid, self.view_mode)
        if attachments:
            embed.set_image(url="attachment://notification_schedule.png")
        await interaction.response.edit_message(embed=embed, view=view, attachments=attachments)


class NotificationEditorPeriodButton(discord.ui.Button):
    def __init__(
        self,
        guild_id: int,
        user_id: int,
        grid: list[list[bool]],
        mode: str,
        target_period: str,
        current_period: str,
        view_mode: str,
        editing_day: Optional[int] = None,
    ):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.mode = str(mode)
        self.target_period = "pm" if str(target_period) == "pm" else "am"
        self.current_period = "pm" if str(current_period) == "pm" else "am"
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        self.editing_day = editing_day
        super().__init__(
            label="오후" if self.target_period == "pm" else "오전",
            style=discord.ButtonStyle.success if self.target_period == self.current_period else discord.ButtonStyle.secondary,
            row=3,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        if self.mode == "basic":
            view = NotificationBasicHourEditorView(
                self.guild_id,
                self.user_id,
                self.grid,
                self.view_mode,
                self.target_period,
            )
            embed = build_notification_schedule_embed(
                interaction.guild,
                self.user_id,
                "🔔 기본 알림 시간표",
                f"모든 요일에 동일하게 적용할 **{'오후' if self.target_period == 'pm' else '오전'} 시간**을 선택하세요.",
                self.grid,
            )
        else:
            day = int(self.editing_day)
            view = NotificationAdvancedHourEditorView(
                self.guild_id,
                self.user_id,
                self.grid,
                day,
                self.view_mode,
                self.target_period,
            )
            embed = build_notification_schedule_embed(
                interaction.guild,
                self.user_id,
                "🔔 요일별 알림 시간표",
                f"**{NOTIFICATION_WEEKDAY_LABELS[day]}요일 · {'오후' if self.target_period == 'pm' else '오전'}** 시간을 선택하세요.",
                self.grid,
                editing_day=day,
            )
        attachments = notification_schedule_attachments(self.grid, self.view_mode)
        if attachments:
            embed.set_image(url="attachment://notification_schedule.png")
        await interaction.response.edit_message(embed=embed, view=view, attachments=attachments)


class NotificationEditorBulkButton(discord.ui.Button):
    def __init__(
        self,
        guild_id: int,
        user_id: int,
        grid: list[list[bool]],
        mode: str,
        enabled: bool,
        view_mode: str,
        period: str,
        editing_day: Optional[int] = None,
    ):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.mode = str(mode)
        self.enabled = bool(enabled)
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        self.period = "pm" if str(period) == "pm" else "am"
        self.editing_day = editing_day
        label = "전체 켜기" if self.enabled else "전체 끄기"
        if self.mode == "advanced":
            label = "요일 전체 켜기" if self.enabled else "요일 전체 끄기"
        super().__init__(
            label=label,
            style=discord.ButtonStyle.success if self.enabled else discord.ButtonStyle.secondary,
            row=3,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        grid = [list(day) for day in self.grid]
        if self.mode == "basic":
            grid = empty_notification_hour_grid(self.enabled)
            embed = build_notification_schedule_embed(
                interaction.guild,
                self.user_id,
                "🔔 기본 알림 시간표",
                "모든 요일에 동일하게 적용할 시간을 버튼으로 선택하세요.",
                grid,
            )
            view = NotificationBasicHourEditorView(
                self.guild_id,
                self.user_id,
                grid,
                self.view_mode,
                self.period,
            )
        else:
            day = int(self.editing_day)
            grid[day] = [self.enabled] * 24
            embed = build_notification_schedule_embed(
                interaction.guild,
                self.user_id,
                "🔔 요일별 알림 시간표",
                f"**{NOTIFICATION_WEEKDAY_LABELS[day]}요일**에 알림을 받을 시간을 선택하세요.",
                grid,
                editing_day=day,
            )
            view = NotificationAdvancedHourEditorView(
                self.guild_id,
                self.user_id,
                grid,
                day,
                self.view_mode,
                self.period,
            )
        attachments = notification_schedule_attachments(grid, self.view_mode)
        if attachments:
            embed.set_image(url="attachment://notification_schedule.png")
        await interaction.response.edit_message(embed=embed, view=view, attachments=attachments)


class NotificationEditorViewModeButton(discord.ui.Button):
    def __init__(
        self,
        guild_id: int,
        user_id: int,
        grid: list[list[bool]],
        mode: str,
        view_mode: str,
        period: str,
        editing_day: Optional[int] = None,
    ):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.mode = str(mode)
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        self.period = "pm" if str(period) == "pm" else "am"
        self.editing_day = editing_day
        next_label = "원형 보기" if self.view_mode == "table" else "표 보기"
        super().__init__(label=next_label, style=discord.ButtonStyle.secondary, row=4)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        view_mode = "circle" if self.view_mode == "table" else "table"
        if self.mode == "basic":
            embed = build_notification_schedule_embed(
                interaction.guild,
                self.user_id,
                "🔔 기본 알림 시간표",
                "모든 요일에 동일하게 적용할 시간을 버튼으로 선택하세요.",
                self.grid,
            )
            view = NotificationBasicHourEditorView(
                self.guild_id,
                self.user_id,
                self.grid,
                view_mode,
                self.period,
            )
        else:
            day = int(self.editing_day)
            embed = build_notification_schedule_embed(
                interaction.guild,
                self.user_id,
                "🔔 요일별 알림 시간표",
                f"**{NOTIFICATION_WEEKDAY_LABELS[day]}요일**에 알림을 받을 시간을 선택하세요.",
                self.grid,
                editing_day=day,
            )
            view = NotificationAdvancedHourEditorView(
                self.guild_id,
                self.user_id,
                self.grid,
                day,
                view_mode,
                self.period,
            )
        attachments = notification_schedule_attachments(self.grid, view_mode)
        if attachments:
            embed.set_image(url="attachment://notification_schedule.png")
        await interaction.response.edit_message(embed=embed, view=view, attachments=attachments)


class NotificationBasicApplyDirectButton(discord.ui.Button):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]]):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        super().__init__(label="적용하기", style=discord.ButtonStyle.primary, row=4)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        settings = get_notification_user_settings(self.guild_id, self.user_id, create=True)
        settings["mode"] = "grid_basic"
        settings["hour_grid"] = [list(day) for day in self.grid]
        settings["weekdays"] = list(range(7))
        store.save()
        await interaction.response.edit_message(
            embed=build_notification_user_embed(interaction.guild, self.user_id),
            view=NotificationUserSettingsView(self.guild_id, self.user_id),
            attachments=[],
        )


class NotificationAdvancedSaveDayDirectButton(discord.ui.Button):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], view_mode: str):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        super().__init__(label="요일 저장", style=discord.ButtonStyle.primary, row=4)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        embed = build_notification_schedule_embed(
            interaction.guild,
            self.user_id,
            "🔔 요일별 알림 시간표",
            "편집할 요일을 선택하세요. 모든 요일 편집이 끝나면 `전체 적용`을 누르세요.",
            self.grid,
        )
        attachments = notification_schedule_attachments(self.grid, self.view_mode)
        if attachments:
            embed.set_image(url="attachment://notification_schedule.png")
        await interaction.response.edit_message(
            embed=embed,
            view=NotificationAdvancedDaySelectView(
                self.guild_id,
                self.user_id,
                self.grid,
                self.view_mode,
            ),
            attachments=attachments,
        )


class NotificationBasicHourEditorView(discord.ui.View):
    def __init__(
        self,
        guild_id: int,
        user_id: int,
        grid: list[list[bool]],
        view_mode: str = "circle",
        period: str = "am",
    ):
        super().__init__(timeout=600)
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        self.period = "pm" if str(period) == "pm" else "am"
        hours = range(12, 24) if self.period == "pm" else range(12)
        for hour in hours:
            self.add_item(
                NotificationHourButton(
                    guild_id,
                    user_id,
                    hour,
                    self.grid,
                    "basic",
                    view_mode=self.view_mode,
                    period=self.period,
                )
            )
        self.add_item(NotificationEditorPeriodButton(guild_id, user_id, self.grid, "basic", "am", self.period, self.view_mode))
        self.add_item(NotificationEditorPeriodButton(guild_id, user_id, self.grid, "basic", "pm", self.period, self.view_mode))
        self.add_item(NotificationEditorBulkButton(guild_id, user_id, self.grid, "basic", True, self.view_mode, self.period))
        self.add_item(NotificationEditorBulkButton(guild_id, user_id, self.grid, "basic", False, self.view_mode, self.period))
        self.add_item(NotificationEditorViewModeButton(guild_id, user_id, self.grid, "basic", self.view_mode, self.period))
        self.add_item(NotificationBasicApplyDirectButton(guild_id, user_id, self.grid))


class NotificationBasicToolsButton(discord.ui.Button):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], view_mode: str):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        super().__init__(label="전체 설정 / 적용", style=discord.ButtonStyle.primary, row=4)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.send_message(
            embed=make_embed(
                "기본 시간표 전체 설정",
                "전체 시간을 한꺼번에 켜거나 끌 수 있고, 이미지 형태를 바꾸거나 현재 편집 내용을 적용할 수 있습니다.",
                discord.Color.blurple(),
            ),
            view=NotificationBasicToolsView(
                self.guild_id,
                self.user_id,
                self.grid,
                self.view_mode,
                interaction.message,
            ),
            ephemeral=True,
        )


class NotificationBasicToolsView(discord.ui.View):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], view_mode: str, source_message):
        super().__init__(timeout=600)
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        self.source_message = source_message

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return False
        return True

    async def update_source(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        embed = build_notification_schedule_embed(
            interaction.guild,
            self.user_id,
            "🔔 기본 알림 시간표",
            "모든 요일에 동일하게 적용할 시간을 버튼으로 선택하세요.",
            self.grid,
        )
        attachments = notification_schedule_attachments(self.grid, self.view_mode)
        if attachments:
            embed.set_image(url="attachment://notification_schedule.png")
        await self.source_message.edit(
            embed=embed,
            view=NotificationBasicHourEditorView(self.guild_id, self.user_id, self.grid, self.view_mode),
            attachments=attachments,
        )

    @discord.ui.button(label="전체 켜기", style=discord.ButtonStyle.success, row=0)
    async def all_on(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.grid = empty_notification_hour_grid(True)
        await self.update_source(interaction)
        await interaction.response.edit_message(
            embed=make_embed("전체 켜기 완료", "모든 요일의 24시간을 수신 허용으로 바꿨습니다. 아직 `적용하기` 전입니다.", discord.Color.green()),
            view=NotificationBasicToolsView(self.guild_id, self.user_id, self.grid, self.view_mode, self.source_message),
        )

    @discord.ui.button(label="전체 끄기", style=discord.ButtonStyle.secondary, row=0)
    async def all_off(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.grid = empty_notification_hour_grid(False)
        await self.update_source(interaction)
        await interaction.response.edit_message(
            embed=make_embed("전체 끄기 완료", "모든 요일의 24시간을 수신 안 함으로 바꿨습니다. 아직 `적용하기` 전입니다.", discord.Color.orange()),
            view=NotificationBasicToolsView(self.guild_id, self.user_id, self.grid, self.view_mode, self.source_message),
        )

    @discord.ui.button(label="원형 보기", style=discord.ButtonStyle.success, row=1)
    async def circle_view(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.view_mode = "circle"
        await self.update_source(interaction)
        await interaction.response.edit_message(
            embed=make_embed("이미지 변경", "시간표 이미지를 원형 계획표 형태로 바꿨습니다.", discord.Color.blurple()),
            view=NotificationBasicToolsView(self.guild_id, self.user_id, self.grid, self.view_mode, self.source_message),
        )

    @discord.ui.button(label="표 보기", style=discord.ButtonStyle.secondary, row=1)
    async def table_view(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.view_mode = "table"
        await self.update_source(interaction)
        await interaction.response.edit_message(
            embed=make_embed("이미지 변경", "시간표 이미지를 표 형태로 바꿨습니다.", discord.Color.blurple()),
            view=NotificationBasicToolsView(self.guild_id, self.user_id, self.grid, self.view_mode, self.source_message),
        )

    @discord.ui.button(label="적용하기", style=discord.ButtonStyle.primary, row=2)
    async def apply(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        settings = get_notification_user_settings(self.guild_id, self.user_id, create=True)
        settings["mode"] = "grid_basic"
        settings["hour_grid"] = [list(day) for day in self.grid]
        settings["weekdays"] = list(range(7))
        store.save()
        await self.source_message.edit(
            embed=build_notification_user_embed(interaction.guild, self.user_id),
            view=NotificationUserSettingsView(self.guild_id, self.user_id),
            attachments=[],
        )
        await interaction.response.edit_message(
            embed=make_embed("적용 완료", "기본 알림 시간표를 저장했습니다.", discord.Color.green()),
            view=None,
        )


class NotificationAdvancedDayButton(discord.ui.Button):
    def __init__(
        self,
        guild_id: int,
        user_id: int,
        grid: list[list[bool]],
        weekday: int,
        view_mode: str = "circle",
    ):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.weekday = int(weekday)
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        enabled_count = sum(1 for value in self.grid[self.weekday] if value)
        super().__init__(
            label=f"{NOTIFICATION_WEEKDAY_LABELS[self.weekday]}요일 {enabled_count}/24",
            style=discord.ButtonStyle.success if enabled_count else discord.ButtonStyle.secondary,
            row=0 if self.weekday < 4 else 1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        embed = build_notification_schedule_embed(
            interaction.guild,
            self.user_id,
            "🔔 요일별 알림 시간표",
            f"**{NOTIFICATION_WEEKDAY_LABELS[self.weekday]}요일**에 알림을 받을 시간을 선택하세요.",
            self.grid,
            editing_day=self.weekday,
        )
        attachments = notification_schedule_attachments(self.grid, self.view_mode)
        if attachments:
            embed.set_image(url="attachment://notification_schedule.png")
        await interaction.response.edit_message(
            embed=embed,
            view=NotificationAdvancedHourEditorView(
                self.guild_id,
                self.user_id,
                self.grid,
                self.weekday,
                self.view_mode,
            ),
            attachments=attachments,
        )


class NotificationAdvancedDaySelectView(discord.ui.View):
    def __init__(
        self,
        guild_id: int,
        user_id: int,
        grid: list[list[bool]],
        view_mode: str = "circle",
    ):
        super().__init__(timeout=600)
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        for weekday in range(7):
            self.add_item(NotificationAdvancedDayButton(guild_id, user_id, self.grid, weekday, self.view_mode))
        self.add_item(NotificationAdvancedAllOnButton(guild_id, user_id, self.grid, self.view_mode))
        self.add_item(NotificationAdvancedAllOffButton(guild_id, user_id, self.grid, self.view_mode))
        self.add_item(NotificationAdvancedViewModeButton(guild_id, user_id, self.grid, self.view_mode))
        self.add_item(NotificationAdvancedApplyButton(guild_id, user_id, self.grid, self.view_mode))


class NotificationAdvancedAllOnButton(discord.ui.Button):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], view_mode: str):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        super().__init__(label="전체 켜기", style=discord.ButtonStyle.success, row=2)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        grid = empty_notification_hour_grid(True)
        embed = build_notification_schedule_embed(
            interaction.guild,
            self.user_id,
            "🔔 요일별 알림 시간표",
            "편집할 요일을 선택하세요. 모든 요일 편집이 끝나면 `전체 적용`을 누르세요.",
            grid,
        )
        attachments = notification_schedule_attachments(grid, self.view_mode)
        if attachments:
            embed.set_image(url="attachment://notification_schedule.png")
        await interaction.response.edit_message(
            embed=embed,
            view=NotificationAdvancedDaySelectView(self.guild_id, self.user_id, grid, self.view_mode),
            attachments=attachments,
        )


class NotificationAdvancedAllOffButton(discord.ui.Button):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], view_mode: str):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        super().__init__(label="전체 끄기", style=discord.ButtonStyle.secondary, row=2)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        grid = empty_notification_hour_grid(False)
        embed = build_notification_schedule_embed(
            interaction.guild,
            self.user_id,
            "🔔 요일별 알림 시간표",
            "편집할 요일을 선택하세요. 모든 요일 편집이 끝나면 `전체 적용`을 누르세요.",
            grid,
        )
        attachments = notification_schedule_attachments(grid, self.view_mode)
        if attachments:
            embed.set_image(url="attachment://notification_schedule.png")
        await interaction.response.edit_message(
            embed=embed,
            view=NotificationAdvancedDaySelectView(self.guild_id, self.user_id, grid, self.view_mode),
            attachments=attachments,
        )


class NotificationAdvancedViewModeButton(discord.ui.Button):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], view_mode: str):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        next_label = "원형 보기" if self.view_mode == "table" else "표 보기"
        super().__init__(label=next_label, style=discord.ButtonStyle.secondary, row=2)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        view_mode = "circle" if self.view_mode == "table" else "table"
        embed = build_notification_schedule_embed(
            interaction.guild,
            self.user_id,
            "🔔 요일별 알림 시간표",
            "편집할 요일을 선택하세요. 모든 요일 편집이 끝나면 `전체 적용`을 누르세요.",
            self.grid,
        )
        attachments = notification_schedule_attachments(self.grid, view_mode)
        if attachments:
            embed.set_image(url="attachment://notification_schedule.png")
        await interaction.response.edit_message(
            embed=embed,
            view=NotificationAdvancedDaySelectView(self.guild_id, self.user_id, self.grid, view_mode),
            attachments=attachments,
        )


class NotificationAdvancedApplyButton(discord.ui.Button):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], view_mode: str = "circle"):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        super().__init__(label="전체 적용", style=discord.ButtonStyle.primary, row=2)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        settings = get_notification_user_settings(self.guild_id, self.user_id, create=True)
        settings["mode"] = "grid_advanced"
        settings["hour_grid"] = [list(day) for day in self.grid]
        store.save()
        await interaction.response.edit_message(
            embed=build_notification_user_embed(interaction.guild, self.user_id),
            view=NotificationUserSettingsView(self.guild_id, self.user_id),
            attachments=[],
        )


class NotificationAdvancedHourEditorView(discord.ui.View):
    def __init__(
        self,
        guild_id: int,
        user_id: int,
        grid: list[list[bool]],
        weekday: int,
        view_mode: str = "circle",
        period: str = "am",
    ):
        super().__init__(timeout=600)
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.weekday = int(weekday)
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        self.period = "pm" if str(period) == "pm" else "am"
        hours = range(12, 24) if self.period == "pm" else range(12)
        for hour in hours:
            self.add_item(
                NotificationHourButton(
                    guild_id,
                    user_id,
                    hour,
                    self.grid,
                    "advanced",
                    self.weekday,
                    self.view_mode,
                    self.period,
                )
            )
        self.add_item(
            NotificationEditorPeriodButton(
                guild_id,
                user_id,
                self.grid,
                "advanced",
                "am",
                self.period,
                self.view_mode,
                self.weekday,
            )
        )
        self.add_item(
            NotificationEditorPeriodButton(
                guild_id,
                user_id,
                self.grid,
                "advanced",
                "pm",
                self.period,
                self.view_mode,
                self.weekday,
            )
        )
        self.add_item(
            NotificationEditorBulkButton(
                guild_id,
                user_id,
                self.grid,
                "advanced",
                True,
                self.view_mode,
                self.period,
                self.weekday,
            )
        )
        self.add_item(
            NotificationEditorBulkButton(
                guild_id,
                user_id,
                self.grid,
                "advanced",
                False,
                self.view_mode,
                self.period,
                self.weekday,
            )
        )
        self.add_item(
            NotificationEditorViewModeButton(
                guild_id,
                user_id,
                self.grid,
                "advanced",
                self.view_mode,
                self.period,
                self.weekday,
            )
        )
        self.add_item(NotificationAdvancedSaveDayDirectButton(guild_id, user_id, self.grid, self.view_mode))


class NotificationAdvancedDayToolsButton(discord.ui.Button):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], weekday: int, view_mode: str):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.weekday = int(weekday)
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        super().__init__(label="요일 설정 / 저장", style=discord.ButtonStyle.primary, row=4)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.send_message(
            embed=make_embed(
                f"{NOTIFICATION_WEEKDAY_LABELS[self.weekday]}요일 전체 설정",
                "현재 요일을 한꺼번에 켜거나 끄고, 이미지 형태를 바꾸거나 요일 편집을 저장할 수 있습니다.",
                discord.Color.blurple(),
            ),
            view=NotificationAdvancedDayToolsView(
                self.guild_id,
                self.user_id,
                self.grid,
                self.weekday,
                self.view_mode,
                interaction.message,
            ),
            ephemeral=True,
        )


class NotificationAdvancedDayToolsView(discord.ui.View):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], weekday: int, view_mode: str, source_message):
        super().__init__(timeout=600)
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.weekday = int(weekday)
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        self.source_message = source_message

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return False
        return True

    async def update_source(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        embed = build_notification_schedule_embed(
            interaction.guild,
            self.user_id,
            "🔔 요일별 알림 시간표",
            f"**{NOTIFICATION_WEEKDAY_LABELS[self.weekday]}요일**에 알림을 받을 시간을 선택하세요.",
            self.grid,
            editing_day=self.weekday,
        )
        attachments = notification_schedule_attachments(self.grid, self.view_mode)
        if attachments:
            embed.set_image(url="attachment://notification_schedule.png")
        await self.source_message.edit(
            embed=embed,
            view=NotificationAdvancedHourEditorView(
                self.guild_id,
                self.user_id,
                self.grid,
                self.weekday,
                self.view_mode,
            ),
            attachments=attachments,
        )

    @discord.ui.button(label="요일 전체 켜기", style=discord.ButtonStyle.success, row=0)
    async def day_on(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.grid[self.weekday] = [True] * 24
        await self.update_source(interaction)
        await interaction.response.edit_message(
            embed=make_embed("요일 전체 켜기 완료", f"{NOTIFICATION_WEEKDAY_LABELS[self.weekday]}요일 24시간을 모두 허용했습니다.", discord.Color.green()),
            view=NotificationAdvancedDayToolsView(self.guild_id, self.user_id, self.grid, self.weekday, self.view_mode, self.source_message),
        )

    @discord.ui.button(label="요일 전체 끄기", style=discord.ButtonStyle.secondary, row=0)
    async def day_off(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.grid[self.weekday] = [False] * 24
        await self.update_source(interaction)
        await interaction.response.edit_message(
            embed=make_embed("요일 전체 끄기 완료", f"{NOTIFICATION_WEEKDAY_LABELS[self.weekday]}요일 24시간을 모두 차단했습니다.", discord.Color.orange()),
            view=NotificationAdvancedDayToolsView(self.guild_id, self.user_id, self.grid, self.weekday, self.view_mode, self.source_message),
        )

    @discord.ui.button(label="원형 보기", style=discord.ButtonStyle.success, row=1)
    async def circle_view(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.view_mode = "circle"
        await self.update_source(interaction)
        await interaction.response.edit_message(
            embed=make_embed("이미지 변경", "시간표 이미지를 원형 계획표 형태로 바꿨습니다.", discord.Color.blurple()),
            view=NotificationAdvancedDayToolsView(self.guild_id, self.user_id, self.grid, self.weekday, self.view_mode, self.source_message),
        )

    @discord.ui.button(label="표 보기", style=discord.ButtonStyle.secondary, row=1)
    async def table_view(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.view_mode = "table"
        await self.update_source(interaction)
        await interaction.response.edit_message(
            embed=make_embed("이미지 변경", "시간표 이미지를 표 형태로 바꿨습니다.", discord.Color.blurple()),
            view=NotificationAdvancedDayToolsView(self.guild_id, self.user_id, self.grid, self.weekday, self.view_mode, self.source_message),
        )

    @discord.ui.button(label="요일 저장", style=discord.ButtonStyle.primary, row=2)
    async def save_day(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        embed = build_notification_schedule_embed(
            interaction.guild,
            self.user_id,
            "🔔 요일별 알림 시간표",
            "편집할 요일을 선택하세요. 모든 요일 편집이 끝나면 `전체 적용`을 누르세요.",
            self.grid,
        )
        attachments = notification_schedule_attachments(self.grid, self.view_mode)
        if attachments:
            embed.set_image(url="attachment://notification_schedule.png")
        await self.source_message.edit(
            embed=embed,
            view=NotificationAdvancedDaySelectView(self.guild_id, self.user_id, self.grid, self.view_mode),
            attachments=attachments,
        )
        await interaction.response.edit_message(
            embed=make_embed("요일 저장 완료", f"{NOTIFICATION_WEEKDAY_LABELS[self.weekday]}요일 편집 내용을 임시 저장했습니다. 전체 적용 전까지 실제 설정은 바뀌지 않습니다.", discord.Color.green()),
            view=None,
        )


# -----------------------------------------------------------------------------
# 개인 알림 시간표 - 체크박스 일괄 편집 UI (discord.py 2.7+)
# -----------------------------------------------------------------------------

def notification_checkbox_modal_supported() -> bool:
    return all(
        (
            getattr(discord.ui, "CheckboxGroup", None),
            getattr(discord.ui, "Label", None),
            getattr(discord, "CheckboxGroupOption", None),
        )
    )


def notification_checkbox_selected_hours(groups: list[object]) -> set[int]:
    selected: set[int] = set()
    for group in groups:
        for value in getattr(group, "values", []):
            try:
                hour = int(value)
            except (TypeError, ValueError):
                continue
            if 0 <= hour <= 23:
                selected.add(hour)
    return selected


def add_notification_hour_checkbox_groups(
    modal: discord.ui.Modal,
    selected_hours: set[int],
    custom_prefix: str,
) -> list[object]:
    checkbox_group_cls = getattr(discord.ui, "CheckboxGroup", None)
    label_cls = getattr(discord.ui, "Label", None)
    option_cls = getattr(discord, "CheckboxGroupOption", None)
    if checkbox_group_cls is None or label_cls is None or option_cls is None:
        raise RuntimeError("현재 discord.py 버전에서 CheckboxGroup을 지원하지 않습니다.")

    ranges = [
        (0, 6, "오전 12시 ~ 오전 5시"),
        (6, 12, "오전 6시 ~ 오전 11시"),
        (12, 18, "오후 12시 ~ 오후 5시"),
        (18, 24, "오후 6시 ~ 오후 11시"),
    ]
    groups: list[object] = []
    for index, (start, end, title) in enumerate(ranges):
        options = [
            option_cls(
                label=f"{notification_clock_emoji(hour)} {notification_hour_label(hour)}",
                value=str(hour),
                default=hour in selected_hours,
            )
            for hour in range(start, end)
        ]
        group = checkbox_group_cls(
            custom_id=f"{custom_prefix}:{index}",
            options=options,
            min_values=0,
            max_values=len(options),
            required=False,
        )
        modal.add_item(
            label_cls(
                text=title,
                description="체크한 시간에는 알림을 받을 수 있습니다.",
                component=group,
            )
        )
        groups.append(group)
    return groups


async def update_notification_basic_checkbox_message(
    interaction: discord.Interaction,
    guild: discord.Guild,
    user_id: int,
    grid: list[list[bool]],
    view_mode: str,
) -> None:
    embed = build_notification_schedule_embed(
        guild,
        user_id,
        "🔔 기본 알림 시간표",
        "`시간 선택`을 눌러 원하는 시간을 한꺼번에 체크한 뒤 `적용하기`를 누르세요.",
        grid,
    )
    attachments = notification_schedule_attachments(grid, view_mode)
    if attachments:
        embed.set_image(url="attachment://notification_schedule.png")
    if interaction.message is not None:
        await interaction.response.edit_message(
            embed=embed,
            view=NotificationBasicCheckboxEditorView(guild.id, user_id, grid, view_mode),
            attachments=attachments,
        )
    else:
        await interaction.response.send_message(
            embed=embed,
            view=NotificationBasicCheckboxEditorView(guild.id, user_id, grid, view_mode),
            files=attachments,
            ephemeral=True,
        )


async def update_notification_advanced_checkbox_message(
    interaction: discord.Interaction,
    guild: discord.Guild,
    user_id: int,
    grid: list[list[bool]],
    view_mode: str,
) -> None:
    embed = build_notification_schedule_embed(
        guild,
        user_id,
        "🔔 요일별 알림 시간표",
        "요일별로 편집하거나 `여러 요일 일괄 설정`으로 여러 요일을 한 번에 바꾼 뒤 `전체 적용`을 누르세요.",
        grid,
    )
    attachments = notification_schedule_attachments(grid, view_mode)
    if attachments:
        embed.set_image(url="attachment://notification_schedule.png")
    if interaction.message is not None:
        await interaction.response.edit_message(
            embed=embed,
            view=NotificationAdvancedCheckboxDaySelectView(guild.id, user_id, grid, view_mode),
            attachments=attachments,
        )
    else:
        await interaction.response.send_message(
            embed=embed,
            view=NotificationAdvancedCheckboxDaySelectView(guild.id, user_id, grid, view_mode),
            files=attachments,
            ephemeral=True,
        )


class NotificationBasicTimeCheckboxModal(discord.ui.Modal):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], view_mode: str):
        super().__init__(title="기본 알림 시간 선택", timeout=600)
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        selected_hours = {hour for hour in range(24) if self.grid[0][hour]}
        self.hour_groups = add_notification_hour_checkbox_groups(
            self,
            selected_hours,
            f"notification_basic:{self.guild_id}:{self.user_id}",
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return False
        return True

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        selected_hours = notification_checkbox_selected_hours(self.hour_groups)
        row = [hour in selected_hours for hour in range(24)]
        grid = [list(row) for _ in range(7)]
        await update_notification_basic_checkbox_message(
            interaction,
            interaction.guild,
            self.user_id,
            grid,
            self.view_mode,
        )


class NotificationAdvancedDayTimeCheckboxModal(discord.ui.Modal):
    def __init__(
        self,
        guild_id: int,
        user_id: int,
        grid: list[list[bool]],
        weekday: int,
        view_mode: str,
    ):
        super().__init__(title=f"{NOTIFICATION_WEEKDAY_LABELS[int(weekday)]}요일 알림 시간", timeout=600)
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.weekday = int(weekday)
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        selected_hours = {hour for hour in range(24) if self.grid[self.weekday][hour]}
        self.hour_groups = add_notification_hour_checkbox_groups(
            self,
            selected_hours,
            f"notification_day:{self.guild_id}:{self.user_id}:{self.weekday}",
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return False
        return True

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        selected_hours = notification_checkbox_selected_hours(self.hour_groups)
        grid = [list(day) for day in self.grid]
        grid[self.weekday] = [hour in selected_hours for hour in range(24)]
        await update_notification_advanced_checkbox_message(
            interaction,
            interaction.guild,
            self.user_id,
            grid,
            self.view_mode,
        )


class NotificationAdvancedMultiDayTimeCheckboxModal(discord.ui.Modal):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], view_mode: str):
        super().__init__(title="여러 요일 일괄 설정", timeout=600)
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.view_mode = "table" if str(view_mode) == "table" else "circle"

        checkbox_group_cls = getattr(discord.ui, "CheckboxGroup", None)
        label_cls = getattr(discord.ui, "Label", None)
        option_cls = getattr(discord, "CheckboxGroupOption", None)
        if checkbox_group_cls is None or label_cls is None or option_cls is None:
            raise RuntimeError("현재 discord.py 버전에서 CheckboxGroup을 지원하지 않습니다.")

        weekday_options = [
            option_cls(label=f"{NOTIFICATION_WEEKDAY_LABELS[weekday]}요일", value=str(weekday), default=False)
            for weekday in range(7)
        ]
        self.weekday_group = checkbox_group_cls(
            custom_id=f"notification_multi_days:{self.guild_id}:{self.user_id}",
            options=weekday_options,
            min_values=1,
            max_values=7,
            required=True,
        )
        self.add_item(
            label_cls(
                text="적용할 요일",
                description="선택한 요일의 기존 시간표를 아래 시간 선택으로 교체합니다.",
                component=self.weekday_group,
            )
        )
        self.hour_groups = add_notification_hour_checkbox_groups(
            self,
            set(),
            f"notification_multi_hours:{self.guild_id}:{self.user_id}",
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return False
        return True

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        weekdays: list[int] = []
        for value in getattr(self.weekday_group, "values", []):
            try:
                weekday = int(value)
            except (TypeError, ValueError):
                continue
            if 0 <= weekday <= 6 and weekday not in weekdays:
                weekdays.append(weekday)

        if not weekdays:
            await interaction.response.send_message("적용할 요일을 하나 이상 선택해주세요.", ephemeral=True)
            return

        selected_hours = notification_checkbox_selected_hours(self.hour_groups)
        row = [hour in selected_hours for hour in range(24)]
        grid = [list(day) for day in self.grid]
        for weekday in weekdays:
            grid[weekday] = list(row)

        await update_notification_advanced_checkbox_message(
            interaction,
            interaction.guild,
            self.user_id,
            grid,
            self.view_mode,
        )


class NotificationBasicCheckboxOpenButton(discord.ui.Button):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], view_mode: str):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        super().__init__(label="시간 선택", style=discord.ButtonStyle.primary, row=0)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.send_modal(
            NotificationBasicTimeCheckboxModal(
                self.guild_id,
                self.user_id,
                self.grid,
                self.view_mode,
            )
        )


class NotificationBasicCheckboxSetAllButton(discord.ui.Button):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], view_mode: str, enabled: bool):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        self.enabled = bool(enabled)
        super().__init__(
            label="전체 켜기" if self.enabled else "전체 끄기",
            style=discord.ButtonStyle.success if self.enabled else discord.ButtonStyle.secondary,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        grid = empty_notification_hour_grid(self.enabled)
        embed = build_notification_schedule_embed(
            interaction.guild,
            self.user_id,
            "🔔 기본 알림 시간표",
            "`시간 선택`을 눌러 원하는 시간을 한꺼번에 체크한 뒤 `적용하기`를 누르세요.",
            grid,
        )
        attachments = notification_schedule_attachments(grid, self.view_mode)
        if attachments:
            embed.set_image(url="attachment://notification_schedule.png")
        await interaction.response.edit_message(
            embed=embed,
            view=NotificationBasicCheckboxEditorView(self.guild_id, self.user_id, grid, self.view_mode),
            attachments=attachments,
        )


class NotificationBasicCheckboxViewModeButton(discord.ui.Button):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], view_mode: str):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        label = "원형 보기" if self.view_mode == "table" else "표 보기"
        super().__init__(label=label, style=discord.ButtonStyle.secondary, row=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        view_mode = "circle" if self.view_mode == "table" else "table"
        embed = build_notification_schedule_embed(
            interaction.guild,
            self.user_id,
            "🔔 기본 알림 시간표",
            "`시간 선택`을 눌러 원하는 시간을 한꺼번에 체크한 뒤 `적용하기`를 누르세요.",
            self.grid,
        )
        attachments = notification_schedule_attachments(self.grid, view_mode)
        if attachments:
            embed.set_image(url="attachment://notification_schedule.png")
        await interaction.response.edit_message(
            embed=embed,
            view=NotificationBasicCheckboxEditorView(self.guild_id, self.user_id, self.grid, view_mode),
            attachments=attachments,
        )


class NotificationBasicCheckboxApplyButton(discord.ui.Button):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]]):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        super().__init__(label="적용하기", style=discord.ButtonStyle.success, row=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        settings = get_notification_user_settings(self.guild_id, self.user_id, create=True)
        settings["mode"] = "grid_basic"
        settings["hour_grid"] = [list(day) for day in self.grid]
        settings["weekdays"] = list(range(7))
        store.save()
        await finish_notification_settings(
            interaction,
            "알림 시간표를 저장했습니다",
            "모든 요일에 같은 시간표를 적용했습니다.",
        )


class NotificationSettingsBackButton(discord.ui.Button):
    def __init__(self, guild_id: int, user_id: int, row: int = 2):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        super().__init__(label="← 돌아가기", style=discord.ButtonStyle.secondary, row=row)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.edit_message(
            embed=build_notification_user_embed(interaction.guild, self.user_id),
            view=NotificationUserSettingsView(self.guild_id, self.user_id),
            attachments=[],
        )


class NotificationBasicCheckboxEditorView(discord.ui.View):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], view_mode: str = "circle"):
        super().__init__(timeout=600)
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        self.add_item(NotificationBasicCheckboxOpenButton(guild_id, user_id, self.grid, self.view_mode))
        self.add_item(NotificationBasicCheckboxSetAllButton(guild_id, user_id, self.grid, self.view_mode, True))
        self.add_item(NotificationBasicCheckboxSetAllButton(guild_id, user_id, self.grid, self.view_mode, False))
        self.add_item(NotificationBasicCheckboxViewModeButton(guild_id, user_id, self.grid, self.view_mode))
        self.add_item(NotificationBasicCheckboxApplyButton(guild_id, user_id, self.grid))
        self.add_item(NotificationSettingsBackButton(guild_id, user_id, row=2))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return False
        return True


class NotificationAdvancedCheckboxDayButton(discord.ui.Button):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], weekday: int, view_mode: str):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.weekday = int(weekday)
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        enabled_count = sum(1 for value in self.grid[self.weekday] if value)
        super().__init__(
            label=f"{NOTIFICATION_WEEKDAY_LABELS[self.weekday]}요일 {enabled_count}/24",
            style=discord.ButtonStyle.success if enabled_count else discord.ButtonStyle.secondary,
            row=0 if self.weekday < 4 else 1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.send_modal(
            NotificationAdvancedDayTimeCheckboxModal(
                self.guild_id,
                self.user_id,
                self.grid,
                self.weekday,
                self.view_mode,
            )
        )


class NotificationAdvancedCheckboxMultiDayButton(discord.ui.Button):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], view_mode: str):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        super().__init__(label="여러 요일 일괄 설정", style=discord.ButtonStyle.primary, row=2)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.send_modal(
            NotificationAdvancedMultiDayTimeCheckboxModal(
                self.guild_id,
                self.user_id,
                self.grid,
                self.view_mode,
            )
        )


class NotificationAdvancedCheckboxAllButton(discord.ui.Button):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], view_mode: str, enabled: bool):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        self.enabled = bool(enabled)
        super().__init__(
            label="전체 켜기" if self.enabled else "전체 끄기",
            style=discord.ButtonStyle.success if self.enabled else discord.ButtonStyle.secondary,
            row=2,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        grid = empty_notification_hour_grid(self.enabled)
        embed = build_notification_schedule_embed(
            interaction.guild,
            self.user_id,
            "🔔 요일별 알림 시간표",
            "요일별로 편집하거나 `여러 요일 일괄 설정`으로 여러 요일을 한 번에 바꾼 뒤 `전체 적용`을 누르세요.",
            grid,
        )
        attachments = notification_schedule_attachments(grid, self.view_mode)
        if attachments:
            embed.set_image(url="attachment://notification_schedule.png")
        await interaction.response.edit_message(
            embed=embed,
            view=NotificationAdvancedCheckboxDaySelectView(self.guild_id, self.user_id, grid, self.view_mode),
            attachments=attachments,
        )


class NotificationAdvancedCheckboxViewModeButton(discord.ui.Button):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], view_mode: str):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        label = "원형 보기" if self.view_mode == "table" else "표 보기"
        super().__init__(label=label, style=discord.ButtonStyle.secondary, row=3)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        view_mode = "circle" if self.view_mode == "table" else "table"
        embed = build_notification_schedule_embed(
            interaction.guild,
            self.user_id,
            "🔔 요일별 알림 시간표",
            "요일별로 편집하거나 `여러 요일 일괄 설정`으로 여러 요일을 한 번에 바꾼 뒤 `전체 적용`을 누르세요.",
            self.grid,
        )
        attachments = notification_schedule_attachments(self.grid, view_mode)
        if attachments:
            embed.set_image(url="attachment://notification_schedule.png")
        await interaction.response.edit_message(
            embed=embed,
            view=NotificationAdvancedCheckboxDaySelectView(self.guild_id, self.user_id, self.grid, view_mode),
            attachments=attachments,
        )


class NotificationAdvancedCheckboxApplyButton(discord.ui.Button):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]]):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        super().__init__(label="전체 적용", style=discord.ButtonStyle.success, row=3)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        settings = get_notification_user_settings(self.guild_id, self.user_id, create=True)
        settings["mode"] = "grid_advanced"
        settings["hour_grid"] = [list(day) for day in self.grid]
        store.save()
        await finish_notification_settings(
            interaction,
            "알림 시간표를 저장했습니다",
            "요일별 시간표를 적용했습니다.",
        )


class NotificationAdvancedCheckboxDaySelectView(discord.ui.View):
    def __init__(self, guild_id: int, user_id: int, grid: list[list[bool]], view_mode: str = "circle"):
        super().__init__(timeout=600)
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.grid = [list(day) for day in grid]
        self.view_mode = "table" if str(view_mode) == "table" else "circle"
        for weekday in range(7):
            self.add_item(NotificationAdvancedCheckboxDayButton(guild_id, user_id, self.grid, weekday, self.view_mode))
        self.add_item(NotificationAdvancedCheckboxMultiDayButton(guild_id, user_id, self.grid, self.view_mode))
        self.add_item(NotificationAdvancedCheckboxAllButton(guild_id, user_id, self.grid, self.view_mode, True))
        self.add_item(NotificationAdvancedCheckboxAllButton(guild_id, user_id, self.grid, self.view_mode, False))
        self.add_item(NotificationAdvancedCheckboxViewModeButton(guild_id, user_id, self.grid, self.view_mode))
        self.add_item(NotificationAdvancedCheckboxApplyButton(guild_id, user_id, self.grid))
        self.add_item(NotificationSettingsBackButton(guild_id, user_id, row=4))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return False
        return True


class NotificationSnoozeUnitView(discord.ui.View):
    def __init__(self, guild_id: int, user_id: int):
        super().__init__(timeout=120)
        self.add_item(NotificationSnoozeUnitSelect(guild_id, user_id))
        self.add_item(NotificationSettingsBackButton(guild_id, user_id, row=1))


class NotificationSnoozeUnitSelect(discord.ui.Select):
    def __init__(self, guild_id: int, user_id: int):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        options = [
            discord.SelectOption(label="시간 단위", value="hours", emoji="🕐", description="1~168시간 동안 알림 끄기"),
            discord.SelectOption(label="일 단위", value="days", emoji="📅", description="1~30일 동안 알림 끄기"),
        ]
        super().__init__(placeholder="잠시 끌 단위를 선택하세요.", options=options, min_values=1, max_values=1, row=0)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.send_modal(NotificationSnoozeDurationModal(self.guild_id, self.user_id, self.values[0]))


class NotificationSnoozeDurationModal(discord.ui.Modal, title="알림 잠시 끄기"):
    def __init__(self, guild_id: int, user_id: int, unit: str):
        super().__init__()
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.unit = unit
        unit_label = "시간" if unit == "hours" else "일"
        example = "6" if unit == "hours" else "3"
        self.amount = discord.ui.TextInput(
            label=f"몇 {unit_label} 동안 끌까요?",
            placeholder=f"예: {example}",
            min_length=1,
            max_length=3,
        )
        self.add_item(self.amount)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id or not interaction.guild:
            return
        value = parse_int(str(self.amount.value))
        maximum = 168 if self.unit == "hours" else 30
        if value is None or not (1 <= value <= maximum):
            unit_text = "시간" if self.unit == "hours" else "일"
            await interaction.response.send_message(
                embed=make_embed("기간 입력 오류", f"`1~{maximum}` 사이의 {unit_text} 숫자를 입력해주세요.", discord.Color.red()),
                ephemeral=True,
            )
            return
        now = datetime.now(timezone.utc)
        delta = timedelta(hours=value) if self.unit == "hours" else timedelta(days=value)
        until = int((now + delta).timestamp())
        settings = get_notification_user_settings(self.guild_id, self.user_id, create=True)
        settings["paused"] = False
        settings["snooze_until"] = until
        store.save()
        unit_text = "시간" if self.unit == "hours" else "일"
        await finish_notification_settings(
            interaction,
            "알림을 잠시 껐습니다",
            f"{value}{unit_text} 동안 알림을 받지 않습니다. 기간이 끝나면 자동으로 다시 켜집니다.",
        )


class SmartNotificationChoicesModal(discord.ui.Modal):
    def __init__(self, guild_id: int, user_id: int):
        super().__init__(title="스마트 알림 수신 설정", timeout=600)
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        settings = get_smart_notification_user_settings(guild_id, user_id)
        statuses = set(settings.get("statuses", []))
        self.presence_group = discord.ui.CheckboxGroup(
            custom_id="smart:presence",
            required=False,
            min_values=0,
            max_values=4,
            options=[
                discord.CheckboxGroupOption(label=label, value=value, default=value in statuses)
                for value, label in SMART_PRESENCE_LABELS.items()
            ],
        )
        self.game_group = discord.ui.CheckboxGroup(
            custom_id="smart:game",
            required=False,
            min_values=0,
            max_values=1,
            options=[
                discord.CheckboxGroupOption(label=label, value=value, default=value == settings.get("game"))
                for value, label in SMART_GAME_LABELS.items()
            ],
        )
        self.voice_group = discord.ui.CheckboxGroup(
            custom_id="smart:voice",
            required=False,
            min_values=0,
            max_values=1,
            options=[
                discord.CheckboxGroupOption(label=label, value=value, default=value == settings.get("voice"))
                for value, label in SMART_VOICE_LABELS.items()
            ],
        )
        selected_minutes = settings.get("interval_minutes")
        self.interval_group = discord.ui.CheckboxGroup(
            custom_id="smart:interval",
            required=False,
            min_values=0,
            max_values=1,
            options=[
                discord.CheckboxGroupOption(
                    label="제한 없음 (기존 설정 유지)" if value == 0 else f"{value}분",
                    value=str(value),
                    default=selected_minutes is not None and value == int(selected_minutes),
                )
                for value in SMART_INTERVAL_OPTIONS
            ],
        )
        self.add_item(discord.ui.Label(text="1. Discord 접속 상태", description="받고 싶은 접속 상태를 선택하세요. 미선택 시 제한 없음", component=self.presence_group))
        self.add_item(discord.ui.Label(text="2. 레식 실행 상태", description="미선택 시 레식 실행 여부와 무관하게 수신", component=self.game_group))
        self.add_item(discord.ui.Label(text="3. 레좋 통화방 상태", description="미선택 시 통화방 참여 여부와 무관하게 수신", component=self.voice_group))
        self.add_item(discord.ui.Label(text="4. 알림 수신 간격", description="같은 종류의 구인 알림을 다시 받기까지 기다릴 시간을 정합니다.", component=self.interval_group))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.guild or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 스마트 알림 설정만 변경할 수 있습니다.", ephemeral=True)
            return False
        return True

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        if not await check_member_recruit_notification_role(interaction):
            return
        statuses = [value for value in SMART_PRESENCE_LABELS if value in self.presence_group.values]
        game = list(self.game_group.values)
        voice = list(self.voice_group.values)
        interval = list(self.interval_group.values)
        if len(game) > 1 or len(voice) > 1 or len(interval) > 1:
            await interaction.response.send_message("단일 선택 질문에서는 하나만 선택해주세요.", ephemeral=True)
            return
        if (game and game[0] not in SMART_GAME_LABELS) or (voice and voice[0] not in SMART_VOICE_LABELS):
            await interaction.response.send_message("잘못된 스마트 설정 값입니다.", ephemeral=True)
            return
        if interval and not interval[0].isdigit():
            await interaction.response.send_message("수신 간격 값이 올바르지 않습니다.", ephemeral=True)
            return
        minutes = int(interval[0]) if interval else None
        if minutes is not None and minutes not in SMART_INTERVAL_OPTIONS:
            await interaction.response.send_message("지원하지 않는 수신 간격입니다.", ephemeral=True)
            return

        if not (statuses or game or voice or interval):
            cfg = get_smart_notification_cfg(self.guild_id)
            cfg.get("user_settings", {}).pop(str(self.user_id), None)
            store.save()
            await interaction.response.send_message(
                embed=make_embed(
                    "스마트 알림 제한 없음",
                    "선택한 스마트 조건이 없어 기존 시간표별 알림 수신 설정에 따라 알림을 받습니다.",
                    discord.Color.green(),
                ),
                ephemeral=True,
            )
            return

        settings = get_smart_notification_user_settings(self.guild_id, self.user_id, create=True)
        settings["statuses"] = statuses
        settings["game"] = game[0] if game else None
        settings["voice"] = voice[0] if voice else None
        settings["interval_minutes"] = minutes
        settings["last_received"] = {}
        store.save()
        await interaction.response.send_message(
            embed=build_smart_notification_user_embed(interaction.guild, self.user_id),
            ephemeral=True,
        )


class SmartNotificationPublicPanelView(discord.ui.View):
    def __init__(self, button_label: str = "스마트 알림 설정"):
        super().__init__(timeout=None)
        self.open_settings.label = str(button_label or "스마트 알림 설정")[:80]

    @discord.ui.button(label="스마트 알림 설정", emoji="🔔", style=discord.ButtonStyle.primary, custom_id="mention_proxy_smart_user:open")
    async def open_settings(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        if not await check_member_recruit_notification_role(interaction):
            return
        if not hasattr(discord.ui, "CheckboxGroup"):
            await interaction.response.send_message("discord.py 2.7 이상으로 업데이트해주세요.", ephemeral=True)
            return
        await interaction.response.send_modal(SmartNotificationChoicesModal(interaction.guild.id, interaction.user.id))

    @discord.ui.button(label="초기화", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_smart_user:manage")
    async def reset(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        cfg = get_smart_notification_cfg(interaction.guild.id)
        cfg.get("user_settings", {}).pop(str(interaction.user.id), None)
        store.save()
        await interaction.response.send_message(
            embed=make_embed(
                "스마트 알림 초기화 완료",
                "스마트 조건을 모두 해제했습니다. 이제 스마트 조건으로 알림을 제한하지 않으며, 기존 시간표별 알림 수신 설정은 그대로 적용됩니다.\n"
                "본인 호출·같은 레좋 통화방·개인 차단에 따른 기본 제외 규칙은 유지됩니다.",
                discord.Color.green(),
            ),
            ephemeral=True,
        )

class UserBlockPublicPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="내 차단 관리", emoji="🚫", style=discord.ButtonStyle.primary, custom_id="mention_proxy_user_block_user:open")
    async def open_manager(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_message(
            embed=build_user_block_manager_embed(interaction.guild, interaction.user.id),
            view=UserBlockManagerView(interaction.guild.id, interaction.user.id),
            ephemeral=True,
        )


class UserBlockManagerView(discord.ui.View):
    def __init__(self, guild_id: int, user_id: int):
        super().__init__(timeout=600)
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 차단 목록만 관리할 수 있습니다.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="유저 차단", style=discord.ButtonStyle.danger, row=0)
    async def block(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        cfg = get_user_block_cfg(self.guild_id)
        blocked_ids = get_blocked_user_ids(self.guild_id, self.user_id)
        if len(blocked_ids) >= int(cfg.get("max_blocks", 20)):
            await interaction.response.send_message(
                embed=make_embed("차단 한도 도달", f"전역 개인 차단은 최대 `{int(cfg.get('max_blocks', 20))}`명까지 가능합니다.", discord.Color.orange()),
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            embed=make_embed("유저 차단", "차단할 유저를 선택하세요. 상대방에게 차단 사실은 안내되지 않습니다."),
            view=UserBlockAddSelectView(self.guild_id, self.user_id),
            ephemeral=True,
        )

    @discord.ui.button(label="차단 해제", style=discord.ButtonStyle.success, row=0)
    async def unblock(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        blocked_ids = get_blocked_user_ids(self.guild_id, self.user_id)
        if not blocked_ids:
            await interaction.response.send_message(
                embed=make_embed("차단 목록 없음", "현재 차단한 유저가 없습니다.", discord.Color.orange()),
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            embed=make_embed("차단 해제", "전역 차단을 해제할 유저를 선택하세요."),
            view=UserBlockRemoveSelectView(self.guild_id, self.user_id, interaction.guild, blocked_ids),
            ephemeral=True,
        )

    @discord.ui.button(label="차단 사유 수정", style=discord.ButtonStyle.secondary, row=1)
    async def edit_reason(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        blocked_ids = get_blocked_user_ids(self.guild_id, self.user_id)
        if not blocked_ids:
            await interaction.response.send_message("차단한 유저가 없습니다.", ephemeral=True)
            return
        await interaction.response.send_message(
            embed=make_embed("차단 사유 수정", "사유를 수정할 차단 유저를 선택하세요."),
            view=UserBlockEditReasonSelectView(self.guild_id, self.user_id, interaction.guild, blocked_ids),
            ephemeral=True,
        )

    @discord.ui.button(label="새로고침", style=discord.ButtonStyle.secondary, row=0)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await interaction.response.edit_message(
                embed=build_user_block_manager_embed(interaction.guild, self.user_id),
                view=UserBlockManagerView(self.guild_id, self.user_id),
            )


class UserBlockAddSelectView(discord.ui.View):
    def __init__(self, guild_id: int, user_id: int):
        super().__init__(timeout=120)
        self.add_item(UserBlockAddSelect(guild_id, user_id))


class UserBlockAddSelect(discord.ui.UserSelect):
    def __init__(self, guild_id: int, user_id: int):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        super().__init__(placeholder="차단할 유저를 선택하세요.", min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or interaction.user.id != self.user_id:
            return
        selected = self.values[0]
        member = await resolve_member(interaction.guild, int(selected.id))
        if not member:
            await interaction.response.edit_message(embed=make_embed("차단 불가", "선택한 유저를 서버에서 찾을 수 없습니다.", discord.Color.red()), view=None)
            return
        if member.bot:
            await interaction.response.edit_message(embed=make_embed("차단 불가", "봇 계정은 개인 차단할 수 없습니다.", discord.Color.red()), view=None)
            return
        if member.id == self.user_id:
            await interaction.response.edit_message(embed=make_embed("차단 불가", "본인을 차단할 수 없습니다.", discord.Color.red()), view=None)
            return

        cfg = get_user_block_cfg(self.guild_id)
        blocked_ids = get_blocked_user_ids(self.guild_id, self.user_id)
        if member.id in blocked_ids:
            await interaction.response.edit_message(embed=make_embed("이미 차단됨", "이미 차단 목록에 있는 유저입니다.", discord.Color.orange()), view=None)
            return
        if len(blocked_ids) >= int(cfg.get("max_blocks", 20)):
            await interaction.response.edit_message(embed=make_embed("차단 한도 도달", "전역 개인 차단은 최대 20명까지 가능합니다.", discord.Color.orange()), view=None)
            return

        await interaction.response.send_modal(UserBlockReasonModal(self.guild_id, self.user_id, member.id))


class UserBlockReasonModal(discord.ui.Modal, title="유저 차단"):
    reason = discord.ui.TextInput(
        label="차단 사유 (선택사항)",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=500,
        placeholder="공란으로 제출해도 차단할 수 있습니다.",
    )

    def __init__(self, guild_id: int, blocker_id: int, target_id: int):
        super().__init__(timeout=300)
        self.guild_id = int(guild_id)
        self.blocker_id = int(blocker_id)
        self.target_id = int(target_id)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or interaction.user.id != self.blocker_id:
            return
        member = await resolve_member(interaction.guild, self.target_id)
        if not member or member.bot or member.id == self.blocker_id:
            await interaction.response.send_message("차단할 수 없는 유저입니다.", ephemeral=True)
            return
        cfg = get_user_block_cfg(self.guild_id)
        blocked_ids = get_blocked_user_ids(self.guild_id, self.blocker_id)
        if self.target_id in blocked_ids or len(blocked_ids) >= int(cfg.get("max_blocks", 20)):
            await interaction.response.send_message("이미 차단했거나 차단 가능한 인원을 초과했습니다.", ephemeral=True)
            return
        blocked_ids.append(self.target_id)
        cfg.setdefault("blocked_users", {})[str(self.blocker_id)] = blocked_ids
        set_user_block_reason(self.guild_id, self.blocker_id, self.target_id, str(self.reason.value or ""))
        await interaction.response.defer(ephemeral=True, thinking=True)
        await apply_global_user_block_to_rooms(interaction.guild, self.blocker_id, self.target_id)
        await interaction.followup.send(
            embed=make_embed("유저 차단 완료", "선택한 유저를 차단했습니다. 상대방에게 별도 알림은 가지 않습니다.", discord.Color.green()),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await send_guild_log(
            interaction.guild,
            "전역 개인 유저 차단",
            discord.Color.orange(),
            [
                ("차단한 유저", f"<@{self.blocker_id}> / `{self.blocker_id}`", True),
                ("차단 대상", f"<@{self.target_id}> / `{self.target_id}`", True),
            ],
        )


class UserBlockEditReasonSelectView(discord.ui.View):
    def __init__(self, guild_id: int, user_id: int, guild: discord.Guild, blocked_ids: list[int]):
        super().__init__(timeout=120)
        self.add_item(UserBlockEditReasonSelect(guild_id, user_id, guild, blocked_ids))


class UserBlockEditReasonSelect(discord.ui.Select):
    def __init__(self, guild_id: int, user_id: int, guild: discord.Guild, blocked_ids: list[int]):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        options = []
        for blocked_id in blocked_ids[:20]:
            member = guild.get_member(int(blocked_id))
            label = member.display_name if member else f"유저 {blocked_id}"
            options.append(discord.SelectOption(label=label[:100], value=str(blocked_id)))
        super().__init__(placeholder="사유를 수정할 유저를 선택하세요.", options=options, min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or interaction.user.id != self.user_id:
            return
        target_id = int(self.values[0])
        if target_id not in get_blocked_user_ids(self.guild_id, self.user_id):
            await interaction.response.send_message("이미 차단이 해제된 유저입니다.", ephemeral=True)
            return
        await interaction.response.send_modal(UserBlockEditReasonModal(self.guild_id, self.user_id, target_id))


class UserBlockEditReasonModal(discord.ui.Modal, title="차단 사유 수정"):
    reason = discord.ui.TextInput(
        label="차단 사유 (선택사항)",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=500,
    )

    def __init__(self, guild_id: int, blocker_id: int, target_id: int):
        super().__init__(timeout=300)
        self.guild_id = int(guild_id)
        self.blocker_id = int(blocker_id)
        self.target_id = int(target_id)
        self.reason.default = get_user_block_reason(guild_id, blocker_id, target_id)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or interaction.user.id != self.blocker_id:
            return
        if self.target_id not in get_blocked_user_ids(self.guild_id, self.blocker_id):
            await interaction.response.send_message("이미 차단이 해제된 유저입니다.", ephemeral=True)
            return
        set_user_block_reason(self.guild_id, self.blocker_id, self.target_id, str(self.reason.value or ""))
        await interaction.response.send_message(
            embed=make_embed("차단 사유 변경 완료", "본인의 차단 사유 기록을 저장했습니다. 사유는 상대방에게 공개되지 않습니다.", discord.Color.green()),
            ephemeral=True,
        )


class UserBlockRemoveSelectView(discord.ui.View):
    def __init__(self, guild_id: int, user_id: int, guild: discord.Guild, blocked_ids: list[int]):
        super().__init__(timeout=120)
        self.add_item(UserBlockRemoveSelect(guild_id, user_id, guild, blocked_ids))


class UserBlockRemoveSelect(discord.ui.Select):
    def __init__(self, guild_id: int, user_id: int, guild: discord.Guild, blocked_ids: list[int]):
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        options = []
        for blocked_id in blocked_ids[:20]:
            member = guild.get_member(int(blocked_id))
            label = member.display_name if member else f"유저 {blocked_id}"
            options.append(discord.SelectOption(label=label[:100], value=str(blocked_id), description=f"ID: {blocked_id}"))
        super().__init__(placeholder="차단 해제할 유저를 선택하세요.", options=options, min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or interaction.user.id != self.user_id:
            return
        target_id = int(self.values[0])
        cfg = get_user_block_cfg(self.guild_id)
        blocked_ids = get_blocked_user_ids(self.guild_id, self.user_id)
        if target_id not in blocked_ids:
            await interaction.response.edit_message(embed=make_embed("차단 정보 없음", "이미 차단이 해제된 유저입니다.", discord.Color.orange()), view=None)
            return

        cfg.setdefault("blocked_users", {})[str(self.user_id)] = [value for value in blocked_ids if value != target_id]
        if not cfg["blocked_users"][str(self.user_id)]:
            cfg["blocked_users"].pop(str(self.user_id), None)
        set_user_block_reason(self.guild_id, self.user_id, target_id, "")
        store.save()
        await interaction.response.defer(ephemeral=True, thinking=True)
        await apply_global_user_block_to_rooms(interaction.guild, self.user_id, target_id)
        await interaction.followup.send(
            embed=make_embed("유저 차단 해제 완료", "선택한 유저의 전역 개인 차단을 해제했습니다.", discord.Color.green()),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await send_guild_log(
            interaction.guild,
            "전역 개인 유저 차단 해제",
            discord.Color.green(),
            [
                ("해제한 유저", f"<@{self.user_id}> / `{self.user_id}`", True),
                ("해제 대상", f"<@{target_id}> / `{target_id}`", True),
            ],
        )


class BoosterSettingsView(AdminOnlyView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(PanelSelect())

    @discord.ui.button(
        label="패널 채널 선택",
        style=discord.ButtonStyle.success,
        custom_id="mention_proxy_booster:panel_channel",
        row=1,
    )
    async def panel_channel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed("부스터 역할 패널 채널", "유저용 부스터 역할 패널을 보낼 텍스트 채널을 선택하세요."),
            view=BoosterPanelChannelSelectView(interaction.message),
            ephemeral=True,
        )

    @discord.ui.button(
        label="패널 문구",
        style=discord.ButtonStyle.success,
        custom_id="mention_proxy_booster:panel_text",
        row=1,
    )
    async def panel_text(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_modal(BoosterPanelTextModal(interaction.message, interaction.guild.id))

    @discord.ui.button(
        label="패널 발송",
        style=discord.ButtonStyle.primary,
        custom_id="mention_proxy_booster:send_panel",
        row=1,
    )
    async def send_panel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await send_booster_panel_message(interaction)
        if interaction.guild:
            await safe_category_refresh(interaction.message, interaction.guild, "booster_role")

    @discord.ui.button(
        label="부스트 개수 설정",
        style=discord.ButtonStyle.success,
        custom_id="mention_proxy_booster:set_count",
        row=2,
    )
    async def set_count(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed(
                "부스트 개수 수동 설정",
                "유저를 선택한 뒤 현재 해당 유저가 넣고 있는 부스트 개수를 입력하세요.",
            ),
            view=BoosterBoostCountSelectView(interaction.message),
            ephemeral=True,
        )

    @discord.ui.button(
        label="부스터 명단 출력",
        style=discord.ButtonStyle.secondary,
        custom_id="mention_proxy_booster:list_supporters",
        row=2,
    )
    async def list_supporters(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return

        supporters = booster_sorted_members(interaction.guild)
        supporter_text = build_booster_supporter_list_text(interaction.guild)
        description = f"```md\n{supporter_text}\n```"
        embed = make_embed(
            "현재 서버 부스터 명단",
            description,
            discord.Color.fuchsia(),
        )
        embed.set_footer(
            text=(
                f"총 {len(supporters)}명 · 부스트 개수 많은 순 → 같은 개수는 현재 부스트 시작이 오래된 순 · "
                "코드 블록 내용을 복사해 붙여넣으면 2개 이상 부스트는 굵게 표시됩니다."
            )
        )
        await interaction.response.send_message(
            embed=embed,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(
        label="역할 전체 재정렬",
        style=discord.ButtonStyle.primary,
        custom_id="mention_proxy_booster:reorder",
        row=3,
    )
    async def reorder(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        success = await reorder_booster_roles(interaction.guild, "관리자 수동 전체 재정렬")
        await interaction.followup.send(
            embed=make_embed(
                "역할 재정렬 완료" if success else "역할 재정렬 실패",
                (
                    "부스트 개수 우선, 같은 개수에서는 오래 부스트한 순서로 다시 정렬했습니다."
                    if success
                    else "역할 순서 또는 봇 권한을 확인해주세요."
                ),
                discord.Color.green() if success else discord.Color.red(),
            ),
            ephemeral=True,
        )
        await safe_category_refresh(interaction.message, interaction.guild, "booster_role")

    @discord.ui.button(
        label="새로고침",
        style=discord.ButtonStyle.primary,
        custom_id="mention_proxy_booster:refresh",
        row=3,
    )
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await edit_panel(interaction, build_booster_settings_embed(interaction.guild), BoosterSettingsView())


class BoosterRoleRenameModal(discord.ui.Modal, title="전용 역할 이름 수정"):
    role_name = discord.ui.TextInput(
        label="새 역할 이름",
        placeholder="원하는 역할 이름을 입력하세요.",
        min_length=1,
        max_length=100,
    )

    def __init__(self, guild_id: int, user_id: int, current_name: str):
        super().__init__()
        self.guild_id = guild_id
        self.user_id = user_id
        self.role_name.default = current_name[:100]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or interaction.user.id != self.user_id:
            return

        member = await resolve_member(interaction.guild, self.user_id)
        if not member or not member_is_boosting(member):
            await interaction.response.send_message(
                embed=make_embed("사용 불가", "현재 서버를 부스트 중인 멤버만 수정할 수 있습니다.", discord.Color.orange()),
                ephemeral=True,
            )
            return

        entry = booster_role_entry(interaction.guild.id, self.user_id)
        role = interaction.guild.get_role(int(entry.get("role_id", 0))) if entry else None
        if role is None:
            await interaction.response.send_message(
                embed=make_embed("역할 없음", "전용 역할을 찾을 수 없습니다.", discord.Color.red()),
                ephemeral=True,
            )
            return

        new_name = re.sub(r"[\r\n\t]+", " ", str(self.role_name.value)).strip()[:100]
        if new_name in {"@everyone", "@here"}:
            await interaction.response.send_message(
                embed=make_embed("이름 사용 불가", "`@everyone`, `@here`는 역할 이름으로 사용할 수 없습니다.", discord.Color.red()),
                ephemeral=True,
            )
            return

        try:
            edited_role = await role.edit(
                name=new_name,
                reason=f"부스터 전용 역할 이름 수정: {member} / {member.id}",
            )
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.response.send_message(
                embed=make_embed("역할 수정 실패", clamp_text(str(exc), 3500), discord.Color.red()),
                ephemeral=True,
            )
            return

        entry["role_id"] = edited_role.id
        store.save()
        await interaction.response.send_message(
            embed=make_embed("역할 이름 수정 완료", f"새 역할 이름: **{edited_role.name}**", discord.Color.green()),
            ephemeral=True,
        )
        await send_guild_log(
            interaction.guild,
            "부스터 전용 역할 이름 변경",
            discord.Color.blurple(),
            [
                ("대상", f"{member.mention} / `{member.id}`", True),
                ("역할", edited_role.mention, True),
                ("새 이름", edited_role.name, False),
            ],
        )


class BoosterColorConfirmView(discord.ui.View):
    def __init__(
        self,
        target_user_id: int,
        style: str,
        primary: int,
        secondary: Optional[int],
        tertiary: Optional[int],
    ):
        super().__init__(timeout=180)
        self.target_user_id = target_user_id
        self.style = style
        self.primary = primary
        self.secondary = secondary
        self.tertiary = tertiary

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.target_user_id:
            return True
        await interaction.response.send_message("본인의 색상 미리보기만 적용할 수 있습니다.", ephemeral=True)
        return False

    @discord.ui.button(label="이 색상 적용", style=discord.ButtonStyle.success)
    async def apply(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        success, message = await apply_booster_role_colors(
            interaction.guild,
            self.target_user_id,
            self.style,
            self.primary,
            self.secondary,
            self.tertiary,
            interaction.user.id,
        )
        await interaction.edit_original_response(
            embed=make_embed(
                "색상 적용 완료" if success else "색상 적용 실패",
                message,
                discord.Color.green() if success else discord.Color.red(),
            ),
            view=None,
            attachments=[],
        )
        if not success:
            return

        self.stop()
        await asyncio.sleep(2)
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            pass

    @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(
            embed=make_embed("색상 변경 취소", "색상 변경을 취소했습니다."),
            view=None,
            attachments=[],
        )
        self.stop()
        await asyncio.sleep(1.5)
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            pass


class BoosterColorCategoryView(discord.ui.View):
    def __init__(
        self,
        user_id: int,
        style: str,
        slot: int,
        primary: Optional[int],
        secondary: Optional[int],
    ):
        super().__init__(timeout=300)
        self.user_id = user_id
        self.style = style
        self.slot = slot
        self.primary = primary
        self.secondary = secondary
        self.add_item(BoosterColorCategorySelect())

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message("본인의 전용 역할만 수정할 수 있습니다.", ephemeral=True)
        return False

    @discord.ui.button(label="HEX / RGB 직접 입력", style=discord.ButtonStyle.secondary, row=1)
    async def direct(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.style == "gradient":
            await interaction.response.send_modal(
                BoosterOneColorDirectModal(
                    self.user_id,
                    self.slot,
                    self.primary,
                    self.secondary,
                )
            )
            return
        await interaction.response.send_modal(BoosterSolidDirectColorModal(self.user_id))


class BoosterColorCategorySelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(
                label=info["label"],
                value=key,
                emoji=info["emoji"],
                description=f"{len(info['colors'])}개 색상",
            )
            for key, info in BOOSTER_COLOUR_PRESETS.items()
        ]
        super().__init__(
            placeholder="색상 계열을 선택하세요.",
            options=options,
            min_values=1,
            max_values=1,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        category = self.values[0]
        info = BOOSTER_COLOUR_PRESETS[category]
        if self.view.style == "gradient" and self.view.slot == 1:
            guide_text = "1번 색상을 선택하면 바로 2번 색상 선택으로 이어집니다."
        elif self.view.style == "gradient":
            guide_text = "2번 색상을 선택하면 최종 그라데이션 미리보기가 표시됩니다."
        else:
            guide_text = "선택하면 닉네임에 적용됐을 때의 미리보기가 표시됩니다."

        embed = discord.Embed(
            title=f"{info['emoji']} {info['label']} 색상표",
            description=(
                "아래 이미지에서 실제 색을 확인한 뒤 드롭다운에서 색상 이름을 선택하세요.\n"
                f"{guide_text}"
            ),
            color=discord.Color(info["colors"][0][1]),
        )
        palette_file = build_booster_palette_preview_file(category)
        attachments = []
        if palette_file:
            embed.set_image(url="attachment://booster_colour_palette.png")
            attachments = [palette_file]
        else:
            embed.add_field(
                name="색상표 생성 불가",
                value="Pillow가 설치되지 않아 색상표 이미지를 만들 수 없습니다. HEX/RGB 선택은 그대로 사용할 수 있습니다.",
                inline=False,
            )

        await interaction.response.edit_message(
            embed=embed,
            view=BoosterColorPresetView(
                self.view.user_id,
                self.view.style,
                self.view.slot,
                self.view.primary,
                self.view.secondary,
                category,
            ),
            attachments=attachments,
        )


class BoosterColorPresetView(discord.ui.View):
    def __init__(
        self,
        user_id: int,
        style: str,
        slot: int,
        primary: Optional[int],
        secondary: Optional[int],
        category: str,
    ):
        super().__init__(timeout=300)
        self.user_id = user_id
        self.style = style
        self.slot = slot
        self.primary = primary
        self.secondary = secondary
        self.category = category
        self.add_item(BoosterColorPresetSelect(category))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message("본인의 전용 역할만 수정할 수 있습니다.", ephemeral=True)
        return False

    @discord.ui.button(label="색상 계열로 돌아가기", style=discord.ButtonStyle.secondary, row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="역할 색상 선택",
                description="색상 계열을 선택하거나 HEX/RGB를 직접 입력하세요.",
                color=discord.Color.blurple(),
            ),
            view=BoosterColorCategoryView(
                self.user_id,
                self.style,
                self.slot,
                self.primary,
                self.secondary,
            ),
            attachments=[],
        )


class BoosterColorPresetSelect(discord.ui.Select):
    def __init__(self, category: str):
        self.category = category
        info = BOOSTER_COLOUR_PRESETS[category]
        options = [
            discord.SelectOption(
                label=name,
                value=f"{index}:{value}",
                description=f"{booster_color_hex(value)} · RGB {booster_color_rgb_text(value)}",
                emoji=info["emoji"],
            )
            for index, (name, value) in enumerate(info["colors"])
        ]
        super().__init__(
            placeholder=f"{info['label']}에서 색상을 선택하세요.",
            options=options,
            min_values=1,
            max_values=1,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            option_index_text, selected_color_text = self.values[0].split(":", 1)
            option_index = int(option_index_text)
            selected_color = int(selected_color_text)
            expected_name, expected_color = BOOSTER_COLOUR_PRESETS[self.category]["colors"][option_index]
            if int(expected_color) != selected_color:
                raise ValueError("색상 선택 정보가 일치하지 않습니다.")
        except (ValueError, IndexError):
            await interaction.response.send_message(
                embed=make_embed("색상 선택 오류", "선택한 색상 정보를 읽지 못했습니다. 색상 계열부터 다시 선택해주세요.", discord.Color.red()),
                ephemeral=True,
            )
            return

        primary = self.view.primary
        secondary = self.view.secondary

        if self.view.slot == 1:
            primary = selected_color
        else:
            secondary = selected_color

        if primary is None or primary == 0:
            primary = 0xFF1493

        if self.view.style == "gradient":
            if secondary is None:
                secondary = 0x5865F2
            if self.view.slot == 1:
                await show_booster_gradient_color_step(
                    interaction,
                    self.view.user_id,
                    2,
                    int(primary),
                    int(secondary),
                    True,
                )
                return

        await send_booster_colour_preview(
            interaction,
            self.view.user_id,
            self.view.style,
            int(primary),
            int(secondary) if secondary is not None else None,
            None,
            edit_existing=True,
        )


class BoosterSolidDirectColorModal(discord.ui.Modal, title="단색 직접 입력"):
    color_value = discord.ui.TextInput(
        label="HEX 또는 RGB",
        placeholder="#FF1493 또는 255, 20, 147",
        min_length=3,
        max_length=40,
    )

    def __init__(self, user_id: int):
        super().__init__()
        self.user_id = user_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            return
        try:
            color = parse_booster_color(str(self.color_value.value))
        except ValueError as exc:
            await interaction.response.send_message(
                embed=make_embed("색상 입력 오류", str(exc), discord.Color.red()),
                ephemeral=True,
            )
            return

        await send_booster_colour_preview(
            interaction,
            self.user_id,
            "solid",
            color,
            None,
            None,
            edit_existing=True,
        )


class BoosterOneColorDirectModal(discord.ui.Modal, title="그라데이션 색상 직접 입력"):
    color_value = discord.ui.TextInput(
        label="HEX 또는 RGB",
        placeholder="#5865F2 또는 88, 101, 242",
        min_length=3,
        max_length=40,
    )

    def __init__(
        self,
        user_id: int,
        slot: int,
        primary: Optional[int],
        secondary: Optional[int],
    ):
        super().__init__()
        self.user_id = user_id
        self.slot = slot
        self.primary = primary
        self.secondary = secondary

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            return
        try:
            color = parse_booster_color(str(self.color_value.value))
        except ValueError as exc:
            await interaction.response.send_message(
                embed=make_embed("색상 입력 오류", str(exc), discord.Color.red()),
                ephemeral=True,
            )
            return

        primary = self.primary or 0xFF1493
        secondary = self.secondary or 0x5865F2
        if self.slot == 1:
            primary = color
        else:
            secondary = color

        if self.slot == 1:
            await show_booster_gradient_color_step(
                interaction,
                self.user_id,
                2,
                int(primary),
                int(secondary),
                True,
            )
            return

        await send_booster_colour_preview(
            interaction,
            self.user_id,
            "gradient",
            int(primary),
            int(secondary),
            None,
            edit_existing=True,
        )


class BoosterGradientDirectColorModal(discord.ui.Modal, title="그라데이션 두 색 직접 입력"):
    primary_color = discord.ui.TextInput(
        label="1번 색상 HEX 또는 RGB",
        placeholder="#FF1493 또는 255, 20, 147",
        min_length=3,
        max_length=40,
    )
    secondary_color = discord.ui.TextInput(
        label="2번 색상 HEX 또는 RGB",
        placeholder="#5865F2 또는 88, 101, 242",
        min_length=3,
        max_length=40,
    )

    def __init__(self, user_id: int, primary: int, secondary: int):
        super().__init__()
        self.user_id = user_id
        self.primary_color.default = booster_color_hex(primary)
        self.secondary_color.default = booster_color_hex(secondary)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            return
        try:
            primary = parse_booster_color(str(self.primary_color.value))
            secondary = parse_booster_color(str(self.secondary_color.value))
        except ValueError as exc:
            await interaction.response.send_message(
                embed=make_embed("색상 입력 오류", str(exc), discord.Color.red()),
                ephemeral=True,
            )
            return

        await send_booster_colour_preview(
            interaction,
            self.user_id,
            "gradient",
            primary,
            secondary,
            None,
            edit_existing=True,
        )


class BoosterGradientColorView(discord.ui.View):
    def __init__(self, user_id: int, primary: int, secondary: int):
        super().__init__(timeout=300)
        self.user_id = user_id
        self.primary = primary
        self.secondary = secondary

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message("본인의 전용 역할만 수정할 수 있습니다.", ephemeral=True)
        return False

    @discord.ui.button(label="1번 색상 선택", style=discord.ButtonStyle.primary, row=0)
    async def primary_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="그라데이션 1번 색상",
                description="첫 번째 색상 계열을 선택하세요.",
                color=discord.Color(self.primary),
            ),
            view=BoosterColorCategoryView(
                self.user_id,
                "gradient",
                1,
                self.primary,
                self.secondary,
            ),
        )

    @discord.ui.button(label="2번 색상 선택", style=discord.ButtonStyle.primary, row=0)
    async def secondary_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="그라데이션 2번 색상",
                description="두 번째 색상 계열을 선택하세요.",
                color=discord.Color(self.secondary),
            ),
            view=BoosterColorCategoryView(
                self.user_id,
                "gradient",
                2,
                self.primary,
                self.secondary,
            ),
        )

    @discord.ui.button(label="두 색 HEX/RGB 입력", style=discord.ButtonStyle.secondary, row=0)
    async def direct(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(
            BoosterGradientDirectColorModal(self.user_id, self.primary, self.secondary)
        )

    @discord.ui.button(label="현재 조합 미리보기", style=discord.ButtonStyle.success, row=1)
    async def preview(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await send_booster_colour_preview(
            interaction,
            self.user_id,
            "gradient",
            self.primary,
            self.secondary,
            None,
            edit_existing=True,
        )


class BoosterStyleSelectView(discord.ui.View):
    def __init__(self, user_id: int):
        super().__init__(timeout=300)
        self.user_id = user_id
        self.add_item(BoosterStyleSelect())

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message("본인의 전용 역할만 수정할 수 있습니다.", ephemeral=True)
        return False


class BoosterStyleSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(
            placeholder="역할 색상 스타일을 선택하세요.",
            options=[
                discord.SelectOption(label="단색", value="solid", emoji="🎨", description="한 가지 색상"),
                discord.SelectOption(label="그라데이션", value="gradient", emoji="🌈", description="두 색상 사이의 그라데이션"),
                discord.SelectOption(label="홀로그램", value="holographic", emoji="✨", description="Discord 고정 홀로그램 스타일"),
            ],
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        style = self.values[0]
        if style in {"gradient", "holographic"}:
            if not booster_enhanced_colors_available(interaction.guild):
                await interaction.response.send_message(
                    embed=make_embed("사용 불가", "현재 서버에서 그라데이션/홀로그램 역할 색상을 사용할 수 없습니다.", discord.Color.orange()),
                    ephemeral=True,
                )
                return

        entry = booster_role_entry(interaction.guild.id, self.view.user_id)
        primary = int(entry.get("primary_color", 0)) if entry else 0
        secondary = entry.get("secondary_color") if entry else None

        if style == "solid":
            await interaction.response.edit_message(
                embed=discord.Embed(
                    title="단색 선택",
                    description="원하는 색상 계열을 선택하거나 HEX/RGB를 직접 입력하세요.",
                    color=discord.Color(primary or 0x5865F2),
                ),
                view=BoosterColorCategoryView(
                    self.view.user_id,
                    "solid",
                    1,
                    primary or None,
                    None,
                ),
            )
            return

        if style == "gradient":
            if not primary:
                primary = 0xFF1493
            if secondary is None:
                secondary = 0x5865F2
            await show_booster_gradient_color_step(
                interaction,
                self.view.user_id,
                1,
                int(primary),
                int(secondary),
                True,
            )
            return

        await send_booster_colour_preview(
            interaction,
            self.view.user_id,
            "holographic",
            BOOSTER_HOLOGRAPHIC_PRIMARY,
            BOOSTER_HOLOGRAPHIC_SECONDARY,
            BOOSTER_HOLOGRAPHIC_TERTIARY,
            edit_existing=True,
        )


async def open_booster_colour_editor(
    interaction: discord.Interaction,
    member: discord.Member,
    role: discord.Role,
    entry: dict,
) -> None:
    style = str(entry.get("style", "solid"))
    primary = int(entry.get("primary_color", getattr(role.colour, "value", 0) or 0))
    secondary = entry.get("secondary_color")

    if style == "holographic":
        await send_booster_colour_preview(
            interaction,
            member.id,
            "holographic",
            BOOSTER_HOLOGRAPHIC_PRIMARY,
            BOOSTER_HOLOGRAPHIC_SECONDARY,
            BOOSTER_HOLOGRAPHIC_TERTIARY,
        )
        return

    if style == "gradient":
        if not primary:
            primary = 0xFF1493
        if secondary is None:
            secondary = 0x5865F2
        await show_booster_gradient_color_step(
            interaction,
            member.id,
            1,
            int(primary),
            int(secondary),
            False,
        )
        return

    await interaction.response.send_message(
        embed=discord.Embed(
            title="단색 역할 색상",
            description="색상 계열을 선택하거나 HEX/RGB를 직접 입력하세요.",
            color=discord.Color(primary or 0x5865F2),
        ),
        view=BoosterColorCategoryView(member.id, "solid", 1, primary or None, None),
        ephemeral=True,
    )


def create_booster_icon_upload_modal(user_id: int) -> Optional[discord.ui.Modal]:
    file_upload_cls = getattr(discord.ui, "FileUpload", None)
    label_cls = getattr(discord.ui, "Label", None)
    if file_upload_cls is None or label_cls is None:
        return None

    class BoosterRoleIconUploadModal(discord.ui.Modal, title="전용 역할 이미지 업로드"):
        def __init__(self):
            super().__init__()
            self.target_user_id = user_id
            self.upload = file_upload_cls(required=True, min_values=1, max_values=1)
            self.add_item(
                label_cls(
                    text="역할 이미지",
                    description="PNG 또는 JPG/JPEG 이미지를 1개 업로드하세요.",
                    component=self.upload,
                )
            )

        async def on_submit(self, interaction: discord.Interaction) -> None:
            attachments = list(self.upload.values)
            if not attachments:
                await interaction.response.send_message(
                    embed=make_embed("파일 없음", "이미지 파일을 선택해주세요.", discord.Color.red()),
                    ephemeral=True,
                )
                return
            await apply_booster_role_icon(interaction, attachments[0], self.target_user_id)

    return BoosterRoleIconUploadModal()


class BoosterImageManageView(discord.ui.View):
    def __init__(self, user_id: int):
        super().__init__(timeout=300)
        self.user_id = user_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message("본인의 전용 역할만 수정할 수 있습니다.", ephemeral=True)
        return False

    @discord.ui.button(label="이미지 업로드", style=discord.ButtonStyle.primary)
    async def upload(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return

        if not booster_role_icon_available(interaction.guild):
            await interaction.response.send_message(
                embed=make_embed("사용 불가", "현재 서버에서 역할 이미지를 사용할 수 없습니다.", discord.Color.orange()),
                ephemeral=True,
            )
            return

        modal = create_booster_icon_upload_modal(self.user_id)
        if modal is not None:
            await interaction.response.send_modal(modal)
            return

        await interaction.response.send_message(
            embed=make_embed(
                "이미지 업로드",
                "현재 discord.py 버전은 모달 파일 선택을 지원하지 않습니다.\n"
                "이 채널에 **60초 안에 PNG/JPG 이미지를 1개 첨부해서 보내주세요.** "
                "처리가 끝나면 업로드한 메시지는 봇이 삭제합니다.",
                discord.Color.blurple(),
            ),
            ephemeral=True,
        )

        channel_id = interaction.channel_id

        def check(message: discord.Message) -> bool:
            return (
                message.author.id == self.user_id
                and message.channel.id == channel_id
                and bool(message.attachments)
            )

        try:
            message = await bot.wait_for("message", timeout=60, check=check)
        except asyncio.TimeoutError:
            await interaction.followup.send(
                embed=make_embed("시간 초과", "60초 안에 이미지가 올라오지 않아 취소했습니다.", discord.Color.orange()),
                ephemeral=True,
            )
            return

        try:
            await apply_booster_role_icon(interaction, message.attachments[0], self.user_id)
        finally:
            try:
                await message.delete()
            except discord.HTTPException:
                pass

    @discord.ui.button(label="현재 이미지 삭제", style=discord.ButtonStyle.danger)
    async def delete(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        success, message = await remove_booster_role_icon(
            interaction.guild,
            self.user_id,
            interaction.user.id,
        )
        await interaction.followup.send(
            embed=make_embed(
                "이미지 삭제 완료" if success else "이미지 삭제 실패",
                message,
                discord.Color.green() if success else discord.Color.red(),
            ),
            ephemeral=True,
        )


class BoosterRoleCreateNameModal(discord.ui.Modal, title="전용 역할 생성"):
    role_name = discord.ui.TextInput(
        label="역할 이름",
        placeholder="원하는 전용 역할 이름을 입력하세요.",
        min_length=1,
        max_length=100,
    )

    def __init__(self, user_id: int, default_name: str):
        super().__init__()
        self.user_id = user_id
        self.role_name.default = default_name[:100]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or interaction.user.id != self.user_id:
            return

        member = await resolve_member(interaction.guild, self.user_id)
        if not member or not member_is_boosting(member):
            await interaction.response.send_message(
                embed=make_embed("사용 불가", "현재 이 서버를 부스트 중인 멤버만 전용 역할을 만들 수 있습니다.", discord.Color.orange()),
                ephemeral=True,
            )
            return

        existing = booster_role_entry(interaction.guild.id, self.user_id)
        if existing:
            role = interaction.guild.get_role(int(existing.get("role_id", 0)))
            if role:
                await interaction.response.send_message(
                    embed=make_embed("이미 생성됨", f"이미 전용 역할이 있습니다: {role.mention}", discord.Color.orange()),
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

        role_name = re.sub(r"[\r\n\t]+", " ", str(self.role_name.value)).strip()[:100]
        if not role_name:
            await interaction.response.send_message(
                embed=make_embed("역할 이름 오류", "역할 이름을 입력해주세요.", discord.Color.red()),
                ephemeral=True,
            )
            return
        if role_name in {"@everyone", "@here"}:
            await interaction.response.send_message(
                embed=make_embed("이름 사용 불가", "`@everyone`, `@here`는 역할 이름으로 사용할 수 없습니다.", discord.Color.red()),
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            embed=discord.Embed(
                title="전용 역할 색상 선택",
                description=(
                    f"역할 이름: **{role_name}**\n\n"
                    "역할은 아직 생성되지 않았습니다.\n"
                    "색상 계열을 선택하거나 HEX/RGB를 직접 입력한 뒤 미리보기에서 최종 생성해주세요."
                ),
                color=discord.Color.blurple(),
            ),
            view=BoosterCreateColorCategoryView(self.user_id, role_name),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class BoosterCreateColorCategoryView(discord.ui.View):
    def __init__(self, user_id: int, role_name: str):
        super().__init__(timeout=300)
        self.user_id = user_id
        self.role_name = role_name
        self.add_item(BoosterCreateColorCategorySelect())

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message("본인의 전용 역할만 생성할 수 있습니다.", ephemeral=True)
        return False

    @discord.ui.button(label="HEX / RGB 직접 입력", style=discord.ButtonStyle.secondary, row=1)
    async def direct(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(
            BoosterCreateDirectColorModal(self.user_id, self.role_name)
        )


class BoosterCreateColorCategorySelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(
                label=info["label"],
                value=key,
                emoji=info["emoji"],
                description=f"{len(info['colors'])}개 색상",
            )
            for key, info in BOOSTER_COLOUR_PRESETS.items()
        ]
        super().__init__(
            placeholder="역할 색상 계열을 선택하세요.",
            options=options,
            min_values=1,
            max_values=1,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        category = self.values[0]
        info = BOOSTER_COLOUR_PRESETS[category]
        embed = discord.Embed(
            title=f"{info['emoji']} {info['label']} 색상표",
            description=(
                f"생성할 역할: **{self.view.role_name}**\n\n"
                "아래 이미지에서 실제 색을 확인한 뒤 드롭다운에서 색상 이름을 선택하세요.\n"
                "색상을 선택해도 역할은 바로 생성되지 않고 최종 미리보기가 먼저 표시됩니다."
            ),
            color=discord.Color(info["colors"][0][1]),
        )
        palette_file = build_booster_palette_preview_file(category)
        attachments = []
        if palette_file:
            embed.set_image(url="attachment://booster_colour_palette.png")
            attachments = [palette_file]
        else:
            embed.add_field(
                name="색상표 생성 불가",
                value="Pillow가 설치되지 않아 색상표 이미지를 만들 수 없습니다. HEX/RGB 선택은 그대로 사용할 수 있습니다.",
                inline=False,
            )

        await interaction.response.edit_message(
            embed=embed,
            view=BoosterCreateColorPresetView(
                self.view.user_id,
                self.view.role_name,
                category,
            ),
            attachments=attachments,
        )


class BoosterCreateColorPresetView(discord.ui.View):
    def __init__(self, user_id: int, role_name: str, category: str):
        super().__init__(timeout=300)
        self.user_id = user_id
        self.role_name = role_name
        self.category = category
        self.add_item(BoosterCreateColorPresetSelect(category))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message("본인의 전용 역할만 생성할 수 있습니다.", ephemeral=True)
        return False

    @discord.ui.button(label="색상 계열로 돌아가기", style=discord.ButtonStyle.secondary, row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="전용 역할 색상 선택",
                description=(
                    f"역할 이름: **{self.role_name}**\n\n"
                    "색상 계열을 선택하거나 HEX/RGB를 직접 입력하세요."
                ),
                color=discord.Color.blurple(),
            ),
            view=BoosterCreateColorCategoryView(self.user_id, self.role_name),
            attachments=[],
        )


class BoosterCreateColorPresetSelect(discord.ui.Select):
    def __init__(self, category: str):
        self.category = category
        info = BOOSTER_COLOUR_PRESETS[category]
        options = [
            discord.SelectOption(
                label=name,
                value=f"{index}:{value}",
                description=f"{booster_color_hex(value)} · RGB {booster_color_rgb_text(value)}",
                emoji=info["emoji"],
            )
            for index, (name, value) in enumerate(info["colors"])
        ]
        super().__init__(
            placeholder=f"{info['label']}에서 색상을 선택하세요.",
            options=options,
            min_values=1,
            max_values=1,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            option_index_text, selected_color_text = self.values[0].split(":", 1)
            option_index = int(option_index_text)
            selected_color = int(selected_color_text)
            expected_name, expected_color = BOOSTER_COLOUR_PRESETS[self.category]["colors"][option_index]
            if int(expected_color) != selected_color:
                raise ValueError("색상 선택 정보가 일치하지 않습니다.")
        except (ValueError, IndexError):
            await interaction.response.send_message(
                embed=make_embed("색상 선택 오류", "선택한 색상 정보를 읽지 못했습니다. 색상 계열부터 다시 선택해주세요.", discord.Color.red()),
                ephemeral=True,
            )
            return

        await send_booster_create_preview(
            interaction,
            self.view.user_id,
            self.view.role_name,
            selected_color,
        )


class BoosterCreateDirectColorModal(discord.ui.Modal, title="전용 역할 색상 직접 입력"):
    color_value = discord.ui.TextInput(
        label="HEX 또는 RGB",
        placeholder="#FF1493 또는 255, 20, 147",
        min_length=3,
        max_length=40,
    )

    def __init__(self, user_id: int, role_name: str):
        super().__init__()
        self.user_id = user_id
        self.role_name = role_name

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            return
        try:
            color = parse_booster_color(str(self.color_value.value))
        except ValueError as exc:
            await interaction.response.send_message(
                embed=make_embed("색상 입력 오류", str(exc), discord.Color.red()),
                ephemeral=True,
            )
            return

        await send_booster_create_preview(
            interaction,
            self.user_id,
            self.role_name,
            color,
        )


async def send_booster_create_preview(
    interaction: discord.Interaction,
    target_user_id: int,
    role_name: str,
    primary_color: int,
) -> None:
    if not interaction.guild:
        return

    member = await resolve_member(interaction.guild, target_user_id)
    if not member or not member_is_boosting(member):
        await interaction.response.send_message(
            embed=make_embed("사용 불가", "현재 이 서버를 부스트 중인 멤버만 전용 역할을 만들 수 있습니다.", discord.Color.orange()),
            ephemeral=True,
        )
        return

    embed = discord.Embed(
        title="전용 역할 생성 미리보기",
        description=(
            f"역할 이름: **{role_name}**\n"
            f"역할 색상: `{booster_color_hex(primary_color)}` / RGB `{booster_color_rgb_text(primary_color)}`\n"
            "온라인 멤버와 구분: **ON**\n\n"
            "아직 역할은 생성되지 않았습니다. 아래 버튼을 누르면 이 설정으로 생성됩니다."
        ),
        color=discord.Color(primary_color),
    )
    embed.set_footer(text="닉네임 색상 이미지는 실제 Discord 렌더링과 약간 다를 수 있습니다.")
    if find_booster_preview_font_path() is None:
        embed.add_field(
            name="한글 글꼴 없음",
            value="서버에 한글 글꼴이 없으면 이미지 미리보기에서 한글 닉네임이 대체 문구로 표시됩니다.",
            inline=False,
        )

    preview_file = build_booster_colour_preview_file(
        member.display_name,
        "solid",
        primary_color,
        None,
        None,
    )
    view = BoosterCreateConfirmView(
        target_user_id,
        role_name,
        primary_color,
    )

    kwargs = {
        "embed": embed,
        "view": view,
        "ephemeral": True,
        "allowed_mentions": discord.AllowedMentions.none(),
    }
    if preview_file:
        kwargs["file"] = preview_file

    if interaction.response.is_done():
        await interaction.followup.send(**kwargs)
    else:
        await interaction.response.send_message(**kwargs)


class BoosterCreateConfirmView(discord.ui.View):
    def __init__(self, user_id: int, role_name: str, primary_color: int):
        super().__init__(timeout=180)
        self.user_id = user_id
        self.role_name = role_name
        self.primary_color = primary_color

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message("본인의 전용 역할만 생성할 수 있습니다.", ephemeral=True)
        return False

    @discord.ui.button(label="이 설정으로 역할 생성", style=discord.ButtonStyle.success)
    async def create(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await create_booster_role_for_member(
            interaction,
            self.role_name,
            self.primary_color,
        )
        self.stop()

    @discord.ui.button(label="색상 다시 선택", style=discord.ButtonStyle.primary)
    async def color_again(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=discord.Embed(
                title="전용 역할 색상 다시 선택",
                description=(
                    f"역할 이름: **{self.role_name}**\n\n"
                    "색상 계열을 선택하거나 HEX/RGB를 직접 입력하세요."
                ),
                color=discord.Color(self.primary_color),
            ),
            view=BoosterCreateColorCategoryView(self.user_id, self.role_name),
            ephemeral=True,
        )

    @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message("전용 역할 생성을 취소했습니다.", ephemeral=True)
        self.stop()


class BoosterRoleDeleteConfirmView(discord.ui.View):
    def __init__(self, user_id: int):
        super().__init__(timeout=60)
        self.user_id = user_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message("본인의 전용 역할만 삭제할 수 있습니다.", ephemeral=True)
        return False

    @discord.ui.button(label="네, 전용 역할 삭제", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return

        member, role, _ = await require_booster_role(interaction)
        if not member or not role:
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        await delete_booster_role_for_user(
            interaction.guild,
            self.user_id,
            "부스터가 패널에서 직접 전용 역할을 삭제함",
            clear_boost_count=False,
            actor_id=interaction.user.id,
            log_title="부스터 전용 역할 직접 삭제",
        )

        if booster_role_entry(interaction.guild.id, self.user_id):
            await interaction.followup.send(
                embed=make_embed(
                    "전용 역할 삭제 실패",
                    "역할을 삭제하지 못했습니다. 봇의 역할 관리 권한과 역할 순서를 확인해주세요.",
                    discord.Color.red(),
                ),
                ephemeral=True,
            )
            return

        await reorder_booster_roles(interaction.guild, "부스터 전용 역할 직접 삭제 후 재정렬")
        await interaction.followup.send(
            embed=make_embed(
                "전용 역할 삭제 완료",
                "전용 역할을 삭제했습니다. 현재 부스트 중이라면 언제든 `전용 역할 생성`으로 다시 만들 수 있습니다.",
                discord.Color.green(),
            ),
            ephemeral=True,
        )
        self.stop()

    @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(
            embed=make_embed("취소됨", "전용 역할 삭제를 취소했습니다."),
            view=None,
        )
        self.stop()


class BoosterRolePanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="전용 역할 생성",
        style=discord.ButtonStyle.success,
        custom_id="mention_proxy_booster_user:create",
        row=0,
    )
    async def create(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return

        member = interaction.user
        if not member_is_boosting(member):
            await interaction.response.send_message(
                embed=make_embed("사용 불가", "현재 이 서버를 부스트 중인 멤버만 전용 역할을 만들 수 있습니다.", discord.Color.orange()),
                ephemeral=True,
            )
            return

        existing = booster_role_entry(interaction.guild.id, member.id)
        if existing:
            role = interaction.guild.get_role(int(existing.get("role_id", 0)))
            if role:
                await interaction.response.send_message(
                    embed=make_embed("이미 생성됨", f"이미 전용 역할이 있습니다: {role.mention}", discord.Color.orange()),
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

        await interaction.response.send_modal(
            BoosterRoleCreateNameModal(
                member.id,
                f"{member.display_name}님의 역할",
            )
        )

    @discord.ui.button(
        label="역할 이름 수정",
        style=discord.ButtonStyle.primary,
        custom_id="mention_proxy_booster_user:rename",
        row=0,
    )
    async def rename(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        member, role, _ = await require_booster_role(interaction)
        if not member or not role:
            return
        await interaction.response.send_modal(
            BoosterRoleRenameModal(interaction.guild.id, member.id, role.name)
        )

    @discord.ui.button(
        label="역할 색상 수정",
        style=discord.ButtonStyle.primary,
        custom_id="mention_proxy_booster_user:color",
        row=0,
    )
    async def color(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        member, role, entry = await require_booster_role(interaction)
        if not member or not role or not entry:
            return
        await open_booster_colour_editor(interaction, member, role, entry)

    @discord.ui.button(
        label="멤버 목록 구분/통합",
        style=discord.ButtonStyle.secondary,
        custom_id="mention_proxy_booster_user:hoist",
        row=1,
    )
    async def hoist(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        member, role, entry = await require_booster_role(interaction)
        if not member or not role or not entry:
            return

        new_hoist = not bool(role.hoist)
        try:
            edited_role = await role.edit(
                hoist=new_hoist,
                reason=f"부스터 전용 역할 멤버 목록 표시 변경: {member} / {member.id}",
            )
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.response.send_message(
                embed=make_embed("변경 실패", clamp_text(str(exc), 3500), discord.Color.red()),
                ephemeral=True,
            )
            return

        entry["role_id"] = edited_role.id
        entry["hoist"] = new_hoist
        store.save()
        await interaction.response.send_message(
            embed=make_embed(
                "멤버 목록 표시 변경",
                "다른 온라인 멤버와 **구분해서 표시**합니다." if new_hoist else "다른 온라인 멤버와 **통합해서 표시**합니다.",
                discord.Color.green(),
            ),
            ephemeral=True,
        )
        await send_guild_log(
            interaction.guild,
            "부스터 전용 역할 멤버 목록 표시 변경",
            discord.Color.blurple(),
            [
                ("대상", f"{member.mention} / `{member.id}`", True),
                ("상태", "구분" if new_hoist else "통합", True),
            ],
        )

    @discord.ui.button(
        label="역할 이미지",
        style=discord.ButtonStyle.secondary,
        custom_id="mention_proxy_booster_user:image",
        row=1,
    )
    async def image(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        member, _, _ = await require_booster_role(interaction)
        if not member:
            return
        await interaction.response.send_message(
            embed=discord.Embed(
                title="전용 역할 이미지",
                description="역할 이미지를 업로드하거나 현재 이미지를 삭제할 수 있습니다.",
                color=discord.Color.blurple(),
            ),
            view=BoosterImageManageView(member.id),
            ephemeral=True,
        )

    @discord.ui.button(
        label="단색/그라데이션/홀로그램",
        style=discord.ButtonStyle.secondary,
        custom_id="mention_proxy_booster_user:style",
        row=1,
    )
    async def style(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        member, _, entry = await require_booster_role(interaction)
        if not member or not entry:
            return

        description = f"현재 방식: **{str(entry.get('style', 'solid'))}**"
        if not booster_enhanced_colors_available(interaction.guild):
            description += "\n현재 서버에서 그라데이션/홀로그램 기능을 사용할 수 없습니다."

        await interaction.response.send_message(
            embed=discord.Embed(
                title="역할 색상 스타일",
                description=description,
                color=discord.Color.blurple(),
            ),
            view=BoosterStyleSelectView(member.id),
            ephemeral=True,
        )

    @discord.ui.button(
        label="전용 역할 삭제",
        style=discord.ButtonStyle.danger,
        custom_id="mention_proxy_booster_user:delete",
        row=2,
    )
    async def delete_role(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        member, role, _ = await require_booster_role(interaction)
        if not member or not role:
            return

        await interaction.response.send_message(
            embed=make_embed(
                "전용 역할 삭제 확인",
                (
                    f"현재 전용 역할 {role.mention}을 정말 삭제할까요?\n"
                    "색상, 이름, 이미지 설정은 복구되지 않습니다. 현재 부스트 중이면 삭제 후 새 역할을 다시 만들 수 있습니다."
                ),
                discord.Color.red(),
            ),
            view=BoosterRoleDeleteConfirmView(member.id),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class WelcomeChannelSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__(timeout=300)
        self.panel_message = panel_message
        self.add_item(WelcomeChannelSelect())


class WelcomeChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="신규 유저 환영 메시지를 보낼 채널을 선택하세요.",
            channel_types=TEXT_CHANNEL_SELECT_TYPES,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        channel_id = selected_channel_id(self.values[0])
        channel = interaction.guild.get_channel(int(channel_id)) if channel_id else None
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(
                embed=make_embed("채널 오류", "메시지를 보낼 수 있는 텍스트 채널을 선택해주세요.", discord.Color.red()),
                ephemeral=True,
            )
            return

        cfg = get_welcome_cfg(interaction.guild.id)
        cfg["channel_id"] = channel.id
        store.save()
        await interaction.response.edit_message(
            embed=make_embed("환영 메시지 채널 저장 완료", f"발송 채널: {channel.mention}", discord.Color.green()),
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await safe_category_refresh(self.view.panel_message, interaction.guild, "welcome")


class WelcomeTextModal(discord.ui.Modal, title="환영 메시지 문구"):
    message_template = discord.ui.TextInput(
        label="환영 메시지",
        style=discord.TextStyle.paragraph,
        min_length=1,
        max_length=1800,
        placeholder="{user}님이 들어오셨습니다. 모두 환영해 주세요!",
    )

    def __init__(self, panel_message: Optional[discord.Message], guild_id: int):
        super().__init__()
        self.panel_message = panel_message
        cfg = get_welcome_cfg(guild_id)
        self.message_template.default = str(
            cfg.get("message_template", "{user}님이 들어오셨습니다. 모두 환영해 주세요!")
        )[:1800]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        template = str(self.message_template.value).strip()
        cfg = get_welcome_cfg(interaction.guild.id)
        cfg["message_template"] = template
        store.save()
        await interaction.response.send_message(
            embed=make_embed(
                "환영 메시지 문구 저장 완료",
                "문구를 저장했습니다.\n사용 가능 변수: `{user}`, `{username}`, `{display_name}`, `{member_count}`",
                discord.Color.green(),
            ),
            ephemeral=True,
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "welcome")


class WelcomeSettingsView(AdminOnlyView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(PanelSelect())

    @discord.ui.button(
        label="환영 메시지 ON/OFF",
        style=discord.ButtonStyle.primary,
        custom_id="mention_proxy_welcome:toggle",
        row=1,
    )
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return

        cfg = get_welcome_cfg(interaction.guild.id)
        if not cfg.get("enabled") and not cfg.get("channel_id"):
            await interaction.response.send_message(
                embed=make_embed("채널 설정 필요", "먼저 환영 메시지를 보낼 채널을 선택해주세요.", discord.Color.orange()),
                ephemeral=True,
            )
            return

        cfg["enabled"] = not bool(cfg.get("enabled"))
        store.save()
        await edit_panel(interaction, build_welcome_settings_embed(interaction.guild), WelcomeSettingsView())
        await send_guild_log(
            interaction.guild,
            "환영 메시지 기능 변경",
            discord.Color.green() if cfg["enabled"] else discord.Color.orange(),
            [
                ("상태", "ON" if cfg["enabled"] else "OFF", True),
                ("관리자", f"<@{interaction.user.id}> / `{interaction.user.id}`", True),
            ],
        )

    @discord.ui.button(
        label="발송 채널 선택",
        style=discord.ButtonStyle.success,
        custom_id="mention_proxy_welcome:channel",
        row=1,
    )
    async def channel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed("환영 메시지 채널", "신규 입장 환영 메시지를 보낼 일반 텍스트 채널을 선택하세요."),
            view=WelcomeChannelSelectView(interaction.message),
            ephemeral=True,
        )

    @discord.ui.button(
        label="문구 변경",
        style=discord.ButtonStyle.success,
        custom_id="mention_proxy_welcome:text",
        row=1,
    )
    async def text(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_modal(WelcomeTextModal(interaction.message, interaction.guild.id))

    @discord.ui.button(
        label="새로고침",
        style=discord.ButtonStyle.primary,
        custom_id="mention_proxy_welcome:refresh",
        row=2,
    )
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await edit_panel(interaction, build_welcome_settings_embed(interaction.guild), WelcomeSettingsView())


class OnboardingSurveyOtherReasonModal(discord.ui.Modal, title="기타 유입 경로 입력"):
    reason = discord.ui.TextInput(
        label="어떻게 서버를 알게 되셨나요? (선택 입력)",
        style=discord.TextStyle.short,
        required=False,
        max_length=200,
        placeholder="예: 유튜브 영상, 특정 커뮤니티, 블로그 등 (비워두고 제출 가능)",
    )

    def __init__(self, parent_view: "OnboardingSurveyFormView"):
        super().__init__()
        self.parent_view = parent_view
        if parent_view.other_reason:
            self.reason.default = parent_view.other_reason[:200]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        self.parent_view.source = "other"
        self.parent_view.other_reason = str(self.reason.value or "").strip()
        self.parent_view.rebuild_items()
        try:
            await interaction.response.edit_message(
                embed=self.parent_view.build_embed(),
                view=self.parent_view,
            )
        except discord.HTTPException:
            await interaction.response.send_message(
                embed=self.parent_view.build_embed(),
                view=self.parent_view,
                ephemeral=True,
            )


class OnboardingSurveySourceSelect(discord.ui.Select):
    def __init__(self, selected_value: Optional[str]):
        options = [
            discord.SelectOption(
                label=label,
                value=key,
                default=(key == selected_value),
                description="선택 시 상세 사유 입력 창이 열립니다 (선택 입력)" if key == "other" else None,
            )
            for key, label in ONBOARDING_SURVEY_SOURCES
        ]
        super().__init__(
            placeholder="1. 서버 유입 경로를 선택하세요",
            options=options,
            min_values=1,
            max_values=1,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        value = self.values[0]
        if value == "other":
            await interaction.response.send_modal(OnboardingSurveyOtherReasonModal(self.view))
            return

        self.view.source = value
        self.view.other_reason = ""
        self.view.rebuild_items()
        await interaction.response.edit_message(
            embed=self.view.build_embed(),
            view=self.view,
        )


class OnboardingSurveyPlayPeriodSelect(discord.ui.Select):
    def __init__(self, selected_value: Optional[str]):
        options = [
            discord.SelectOption(
                label=label,
                value=key,
                default=(key == selected_value),
            )
            for key, label in ONBOARDING_SURVEY_PLAY_PERIODS
        ]
        super().__init__(
            placeholder="2. 게임 시작 / 복귀 시기를 선택하세요",
            options=options,
            min_values=1,
            max_values=1,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        self.view.play_period = self.values[0]
        self.view.rebuild_items()
        await interaction.response.edit_message(
            embed=self.view.build_embed(),
            view=self.view,
        )


class OnboardingSurveyFormView(discord.ui.View):
    def __init__(self, guild_id: int, user_id: int):
        super().__init__(timeout=600)
        self.guild_id = guild_id
        self.user_id = user_id
        self.source: Optional[str] = None
        self.other_reason: str = ""
        self.play_period: Optional[str] = None
        self.rebuild_items()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 조작할 수 있습니다.", ephemeral=True)
            return False
        return True

    def build_embed(self) -> discord.Embed:
        source_text = onboarding_source_label(self.source)
        if self.source == "other":
            if self.other_reason:
                source_text = f"{source_text} ({self.other_reason})"
            else:
                source_text = f"{source_text} (사유 미입력)"
        period_text = onboarding_play_period_label(self.play_period)
        ready = bool(self.source and self.play_period)

        embed = make_embed(
            "신규 멤버 설문 작성",
            "아래 2가지 항목을 모두 선택한 뒤 **[제출하기]** 버튼을 눌러주세요.\n"
            "제출하면 설문 채널은 자동으로 숨겨집니다.",
            discord.Color.green() if ready else discord.Color.blurple(),
        )
        embed.add_field(name="1. 서버 유입 경로", value=source_text, inline=False)
        embed.add_field(name="2. 게임 시작 / 복귀 시기", value=period_text, inline=False)
        return embed

    def rebuild_items(self) -> None:
        self.clear_items()
        self.add_item(OnboardingSurveySourceSelect(self.source))
        self.add_item(OnboardingSurveyPlayPeriodSelect(self.play_period))

        submit_btn = discord.ui.Button(
            label="제출하기",
            style=discord.ButtonStyle.success,
            emoji="✅",
            disabled=not (self.source and self.play_period),
            row=2,
        )
        submit_btn.callback = self.on_submit_click
        self.add_item(submit_btn)

        if self.source == "other":
            edit_reason_btn = discord.ui.Button(
                label="기타 사유 수정",
                style=discord.ButtonStyle.secondary,
                emoji="✏️",
                row=2,
            )
            edit_reason_btn.callback = self.on_edit_other_reason
            self.add_item(edit_reason_btn)

    async def on_edit_other_reason(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(OnboardingSurveyOtherReasonModal(self))

    async def on_submit_click(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        if not self.source or not self.play_period:
            await interaction.response.send_message(
                embed=make_embed("선택 필요", "유입 경로와 게임 시작/복귀 시기를 모두 선택해주세요.", discord.Color.orange()),
                ephemeral=True,
            )
            return

        cfg = get_onboarding_survey_cfg(interaction.guild.id)
        if str(interaction.user.id) in cfg.get("responses", {}):
            await revoke_onboarding_survey_access(
                interaction.guild,
                interaction.user.id,
                "입장 설문 중복 제출 확인 후 권한 정리",
            )
            await interaction.response.edit_message(
                embed=make_embed("이미 제출 완료", "이미 설문을 제출하셨습니다. 감사합니다!", discord.Color.green()),
                view=None,
            )
            return

        source_label = onboarding_source_label(self.source)
        period_label = onboarding_play_period_label(self.play_period)
        other_reason = self.other_reason if self.source == "other" else ""

        cfg.setdefault("responses", {})[str(interaction.user.id)] = {
            "source": self.source,
            "source_label": source_label,
            "other_reason": other_reason,
            "play_period": self.play_period,
            "play_period_label": period_label,
            "submitted_at": utc_now_iso(),
            "submitted_ts": now_ts(),
        }
        store.save()

        await revoke_onboarding_survey_access(
            interaction.guild,
            interaction.user.id,
            "입장 설문 제출 완료로 채널 비공개 처리",
        )

        source_display = f"{source_label} ({other_reason})" if other_reason else source_label
        await interaction.response.edit_message(
            embed=make_embed(
                "설문 제출 완료",
                f"응답해 주셔서 감사합니다!\n\n"
                f"- **서버 유입 경로**: {source_display}\n"
                f"- **게임 시작 / 복귀 시기**: {period_label}\n\n"
                f"설문 채널은 자동으로 비공개 처리되었습니다.",
                discord.Color.green(),
            ),
            view=None,
        )

        await send_guild_log(
            interaction.guild,
            "신규 유저 입장 설문 제출",
            discord.Color.green(),
            [
                ("유저", f"{interaction.user.mention} / `{interaction.user.id}`", True),
                ("유입 경로", source_display, True),
                ("게임 시작 / 복귀 시기", period_label, True),
            ],
        )


class OnboardingSurveyPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="설문 참여하기",
        style=discord.ButtonStyle.primary,
        emoji="📋",
        custom_id="mention_proxy_survey:open",
        row=0,
    )
    async def open_survey(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return

        cfg = get_onboarding_survey_cfg(interaction.guild.id)
        existing = cfg.get("responses", {}).get(str(interaction.user.id))
        if isinstance(existing, dict):
            await revoke_onboarding_survey_access(
                interaction.guild,
                interaction.user.id,
                "기제출 유저 입장 설문 권한 정리",
            )
            source_label = existing.get("source_label") or onboarding_source_label(existing.get("source"))
            other_reason = str(existing.get("other_reason", "") or "").strip()
            source_display = f"{source_label} ({other_reason})" if other_reason else source_label
            period_label = existing.get("play_period_label") or onboarding_play_period_label(existing.get("play_period"))
            await interaction.response.send_message(
                embed=make_embed(
                    "이미 설문을 제출하셨습니다",
                    f"- **서버 유입 경로**: {source_display}\n"
                    f"- **게임 시작 / 복귀 시기**: {period_label}",
                    discord.Color.green(),
                ),
                ephemeral=True,
            )
            return

        view = OnboardingSurveyFormView(interaction.guild.id, interaction.user.id)
        await interaction.response.send_message(
            embed=view.build_embed(),
            view=view,
            ephemeral=True,
        )

    @discord.ui.button(
        label="참여 안 함 / 채널 숨기기",
        style=discord.ButtonStyle.secondary,
        emoji="❌",
        custom_id="mention_proxy_survey:dismiss",
        row=0,
    )
    async def dismiss_survey(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return

        await revoke_onboarding_survey_access(
            interaction.guild,
            interaction.user.id,
            "유저가 입장 설문 미참여 선택으로 채널 숨김",
        )
        await interaction.response.send_message(
            embed=make_embed(
                "채널 숨김 완료",
                "설문에 참여하지 않고 채널을 숨겼습니다. 즐거운 서버 이용 되세요!",
                discord.Color.blurple(),
            ),
            ephemeral=True,
        )


class OnboardingSurveyChannelSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__(timeout=300)
        self.panel_message = panel_message
        self.add_item(OnboardingSurveyChannelSelect())


class OnboardingSurveyChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="신규 유저 입장 설문 전용 채널을 선택하세요.",
            channel_types=TEXT_CHANNEL_SELECT_TYPES,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        channel_id = selected_channel_id(self.values[0])
        channel = interaction.guild.get_channel(int(channel_id)) if channel_id else None
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(
                embed=make_embed("채널 오류", "메시지를 보낼 수 있는 일반 텍스트 채널을 선택해주세요.", discord.Color.red()),
                ephemeral=True,
            )
            return

        cfg = get_onboarding_survey_cfg(interaction.guild.id)
        cfg["panel_channel_id"] = channel.id
        store.save()
        await interaction.response.edit_message(
            embed=make_embed("설문 채널 저장 완료", f"설문 채널: {channel.mention}", discord.Color.green()),
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await safe_category_refresh(self.view.panel_message, interaction.guild, "onboarding_survey")


class OnboardingSurveyPanelTextModal(discord.ui.Modal, title="입장 설문 패널 문구"):
    panel_title = discord.ui.TextInput(label="패널 제목", min_length=1, max_length=256)
    panel_description = discord.ui.TextInput(
        label="패널 내용",
        style=discord.TextStyle.paragraph,
        min_length=1,
        max_length=1500,
    )

    def __init__(self, panel_message: Optional[discord.Message], guild_id: int):
        super().__init__()
        self.panel_message = panel_message
        cfg = get_onboarding_survey_cfg(guild_id)
        self.panel_title.default = str(cfg.get("panel_title", "신규 멤버 간단 설문 (선택)"))[:256]
        self.panel_description.default = str(cfg.get("panel_description", ""))[:1500]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        cfg = get_onboarding_survey_cfg(interaction.guild.id)
        cfg["panel_title"] = str(self.panel_title.value).strip()
        cfg["panel_description"] = str(self.panel_description.value).strip()
        store.save()
        await interaction.response.send_message(
            embed=make_embed("패널 문구 저장 완료", "입장 설문 패널 문구를 저장했습니다.", discord.Color.green()),
            ephemeral=True,
        )
        await safe_category_refresh(self.panel_message, interaction.guild, "onboarding_survey")


class OnboardingSurveySettingsView(AdminOnlyView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(PanelSelect())

    @discord.ui.button(
        label="설문 ON/OFF",
        style=discord.ButtonStyle.primary,
        custom_id="mention_proxy_survey_admin:toggle",
        row=1,
    )
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return

        cfg = get_onboarding_survey_cfg(interaction.guild.id)
        if not cfg.get("enabled") and not cfg.get("panel_channel_id"):
            await interaction.response.send_message(
                embed=make_embed("채널 설정 필요", "먼저 설문 전용 채널을 선택해주세요.", discord.Color.orange()),
                ephemeral=True,
            )
            return

        cfg["enabled"] = not bool(cfg.get("enabled"))
        store.save()
        await edit_panel(
            interaction,
            build_onboarding_survey_settings_embed(interaction.guild),
            OnboardingSurveySettingsView(),
        )
        await send_guild_log(
            interaction.guild,
            "입장 설문 기능 변경",
            discord.Color.green() if cfg["enabled"] else discord.Color.orange(),
            [
                ("상태", "ON" if cfg["enabled"] else "OFF", True),
                ("관리자", f"<@{interaction.user.id}> / `{interaction.user.id}`", True),
            ],
        )

    @discord.ui.button(
        label="설문 채널 선택",
        style=discord.ButtonStyle.success,
        custom_id="mention_proxy_survey_admin:channel",
        row=1,
    )
    async def channel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed("입장 설문 채널", "신규 유저 입장 설문 패널을 배치할 비공개 텍스트 채널을 선택하세요."),
            view=OnboardingSurveyChannelSelectView(interaction.message),
            ephemeral=True,
        )

    @discord.ui.button(
        label="패널 문구",
        style=discord.ButtonStyle.secondary,
        custom_id="mention_proxy_survey_admin:text",
        row=1,
    )
    async def text(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await interaction.response.send_modal(
                OnboardingSurveyPanelTextModal(interaction.message, interaction.guild.id)
            )

    @discord.ui.button(
        label="패널 발송",
        style=discord.ButtonStyle.primary,
        custom_id="mention_proxy_survey_admin:send_panel",
        row=1,
    )
    async def send_panel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await send_onboarding_survey_panel_message(interaction)
        if interaction.guild:
            await safe_category_refresh(interaction.message, interaction.guild, "onboarding_survey")

    @discord.ui.button(
        label="통계 보기",
        style=discord.ButtonStyle.success,
        emoji="📊",
        custom_id="mention_proxy_survey_admin:stats",
        row=2,
    )
    async def stats(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_message(
            embed=build_onboarding_survey_stats_embed(interaction.guild),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(
        label="새로고침",
        style=discord.ButtonStyle.primary,
        custom_id="mention_proxy_survey_admin:refresh",
        row=2,
    )
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await edit_panel(
                interaction,
                build_onboarding_survey_settings_embed(interaction.guild),
                OnboardingSurveySettingsView(),
            )



async def refresh_registered_public_panels_on_startup() -> None:
    for guild in bot.guilds:
        migrate_notification_panel_title(guild.id)
        cfg = store.guild(guild.id)
        panel_specs = [
            ("notification", lambda item: discord.Embed(
                title=str(item.get("panel_title", "시간표별 알림 수신 설정")),
                description=str(item.get("panel_description", "")),
                color=discord.Color.blurple(),
            ), lambda item: NotificationPublicPanelView()),
            ("smart_notification", build_smart_notification_public_embed,
             lambda item: SmartNotificationPublicPanelView(str(item.get("panel_button_label", "스마트 알림 설정")))),
            ("user_block", lambda item: discord.Embed(
                title=str(item.get("panel_title", "개인 유저 차단 관리")),
                description=str(item.get("panel_description", "")),
                color=discord.Color.blurple(),
            ), lambda item: UserBlockPublicPanelView()),
            ("ticket", build_ticket_panel_message_embed,
             lambda item: TicketPanelView(str(item.get("panel_button_label", "티켓 생성")))),
            ("scrim", build_scrim_panel_message_embed,
             lambda item: ScrimPanelView(str(item.get("panel_button_label", "내전 열기")))),
            ("voice_room", build_voice_room_create_panel_embed,
             lambda item: VoiceRoomCreatePanelView(str(item.get("panel_button_label", "도움말")))),
            ("booster_role", lambda item: build_booster_panel_embed(guild),
             lambda item: BoosterRolePanelView()),
            ("onboarding_survey", build_onboarding_survey_public_embed,
             lambda item: OnboardingSurveyPanelView()),
        ]
        for key, build_embed, build_view in panel_specs:
            panel_cfg = cfg.get(key, {})
            channel_id = panel_cfg.get("panel_channel_id")
            message_id = panel_cfg.get("panel_message_id")
            if not channel_id or not message_id:
                continue
            channel = guild.get_channel(int(channel_id))
            if not isinstance(channel, discord.TextChannel):
                continue
            try:
                message = await channel.fetch_message(int(message_id))
                if message.author.id != bot.user.id:
                    continue
                await message.edit(
                    embed=build_embed(panel_cfg),
                    view=build_view(panel_cfg),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.NotFound:
                panel_cfg["panel_message_id"] = None
                store.save()
            except (discord.Forbidden, discord.HTTPException) as exc:
                print(f"공개 패널 자동 갱신 실패: {guild.id} / {key} / {exc}")

        await refresh_closed_ticket_controls_on_startup(guild)


async def refresh_closed_ticket_controls_on_startup(guild: discord.Guild) -> None:
    ticket_cfg = get_ticket_cfg(guild.id)
    for channel_id_text, ticket in ticket_cfg.get("tickets", {}).items():
        if ticket.get("status") != "closed":
            continue
        channel = guild.get_channel(int(channel_id_text))
        if not isinstance(channel, discord.TextChannel):
            continue

        message = None
        message_id = ticket.get("closed_panel_message_id")
        if message_id:
            try:
                message = await channel.fetch_message(int(message_id))
            except discord.HTTPException:
                pass
        if message is None:
            try:
                async for candidate in channel.history(limit=100):
                    if candidate.author.id != bot.user.id:
                        continue
                    if any(embed.title == "티켓이 닫혔습니다." for embed in candidate.embeds):
                        message = candidate
                        break
            except (discord.Forbidden, discord.HTTPException):
                continue
        if message is None:
            continue
        try:
            await message.edit(
                embed=build_ticket_closed_embed(ticket, ticket.get("archive_path")),
                view=TicketClosedManageView(),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            if ticket.get("closed_panel_message_id") != message.id:
                ticket["closed_panel_message_id"] = message.id
                store.save()
        except (discord.Forbidden, discord.HTTPException) as exc:
            print(f"닫힌 티켓 버튼 갱신 실패: {guild.id} / {channel.id} / {exc}")

# ------------------------------------------------------------
# Rainbow Six Siege Twitch Drops campaign notifications
# No extra Oracle instance or separate bot process is needed.
# ------------------------------------------------------------

R6_DROPS_GAME_ID = "460630"
R6_DROPS_API_URL = "https://api.ttv-alerts.com/drops/campaigns"
R6_DROPS_BACKUP_URL = "https://raw.githubusercontent.com/SunkwiBOT/twitch-drops-api/main/drops.json"
R6_DROPS_CAMPAIGNS_URL = "https://www.twitch.tv/drops/campaigns"
R6_DROPS_INTERVAL_SECONDS = 15 * 60 + 30  # Anonymous quota: one request per 15 min, with a 30s margin.
R6_DROPS_MAX_API_BYTES = 32 * 1024 * 1024
r6_drops_check_lock = asyncio.Lock()
r6_drops_wakeup = asyncio.Event()


def r6_drops_schedule() -> dict:
    # One public IP and one quota shared across all guilds and manual checks.
    if "r6_drops_schedule" not in store.data:
        previous = max((int(g.get("r6_drops", {}).get("last_checked_at") or 0)
                        for g in store.data.get("guilds", {}).values()), default=0)
        store.data["r6_drops_schedule"] = {"next_at": previous + R6_DROPS_INTERVAL_SECONDS if previous else 0}
    return store.data["r6_drops_schedule"]


def r6_drops_next_at() -> int:
    state = r6_drops_schedule()
    return max(int(state.get("next_at", 0)), int(state.get("retry_at", 0)))


def r6_drops_retry_at(raw: str) -> int:
    from email.utils import parsedate_to_datetime
    from math import ceil
    try:
        return ceil(time.time()) + max(0, int(raw))
    except (TypeError, ValueError):
        try:
            return ceil(parsedate_to_datetime(raw).timestamp())
        except (TypeError, ValueError, OverflowError, OSError):
            return now_ts() + R6_DROPS_INTERVAL_SECONDS


def get_r6_drops_cfg(guild_id: int) -> dict:
    return store.guild(guild_id)["r6_drops"]


def r6_drops_parse_utc(value: object) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        result = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if result.tzinfo is None:
        return None
    return result.astimezone(timezone.utc)


def r6_drops_safe_url(value: object) -> Optional[str]:
    text = str(value or "").strip()
    if not text.startswith("https://") and not text.startswith("http://"):
        return None
    if any(char.isspace() for char in text) or len(text) > 2000:
        return None
    return text


def r6_drops_active_campaigns(payload: object, now: Optional[datetime] = None, *, backup=False) -> tuple[list[dict], str]:
    if not isinstance(payload, dict) or not isinstance(payload.get("campaigns"), list):
        raise ValueError("드롭스 응답의 campaigns 배열을 찾을 수 없습니다.")
    now = now or datetime.now(timezone.utc)
    updated = r6_drops_parse_utc(payload.get("refreshedAt"))
    if not updated or (updated - now).total_seconds() > 300:
        raise ValueError("드롭스 갱신 시각이 올바르지 않습니다.")
    if not backup and (now - updated).total_seconds() > 1800:
        raise ValueError("기본 API 갱신이 30분 이상 지연됐습니다.")
    campaigns = {}
    if payload["campaigns"] and not any(isinstance(r, dict) and isinstance(r.get("game"), dict) and r["game"].get("id") for r in payload["campaigns"]):
        raise ValueError("캠페인 데이터의 game.id를 확인할 수 없습니다.")
    for row in payload["campaigns"]:
        if not isinstance(row, dict) or not isinstance(row.get("game"), dict):
            continue
        if str(row["game"].get("id")) != R6_DROPS_GAME_ID:
            continue
        cid = str(row.get("id") or "").strip()
        start = r6_drops_parse_utc(row.get("startAt"))
        end = r6_drops_parse_utc(row.get("endAt"))
        if not cid or not start or not end or start >= end:
            raise ValueError("레식 캠페인의 ID 또는 기간이 올바르지 않습니다.")
        # Snapshots are only committed on change. UPCOMING may now be active.
        status = str(row.get("status") or "").upper()
        if start <= now < end and (status == "ACTIVE" or (backup and status == "UPCOMING")):
            campaigns[cid] = {**row, "id": cid}
    return sorted(campaigns.values(), key=lambda item: (item["startAt"], item["id"])), payload["refreshedAt"]


async def r6_drops_request_json(
    session: aiohttp.ClientSession,
    url: str,
    headers: dict[str, str],
    primary: bool = False,
) -> object:
    async with session.get(url, headers=headers, allow_redirects=False) as response:
        if response.status in (429, 503):
            retry = r6_drops_retry_at(response.headers.get("Retry-After", ""))
            if primary:
                r6_drops_schedule()["retry_at"] = retry
                store.save()
            raise RuntimeError(f"HTTP {response.status} · {max(0, retry-now_ts())}초 대기")
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status} (정상 응답 아님)")

        content_length = response.content_length
        if content_length is not None and content_length > R6_DROPS_MAX_API_BYTES:
            raise RuntimeError("응답 크기 제한 초과")
        # StreamReader.read(n) may return only the currently buffered bytes.
        # Collect every chunk until EOF so multi-megabyte JSON is not truncated.
        chunks: list[bytes] = []
        total_bytes = 0
        async for chunk in response.content.iter_chunked(64 * 1024):
            total_bytes += len(chunk)
            if total_bytes > R6_DROPS_MAX_API_BYTES:
                raise RuntimeError("응답 크기 제한 초과")
            chunks.append(chunk)
        body = b"".join(chunks)
        content_type = response.headers.get("Content-Type", "알 수 없음").split(";", 1)[0]

    if not body:
        raise RuntimeError(f"HTTP 200이지만 응답 본문이 비어 있습니다 (Content-Type: {content_type})")

    try:
        return json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        # Show the response kind without leaking whole HTML pages or credentials.
        preview = body[:120].decode("utf-8", errors="replace")
        preview = re.sub(r"<[^>]*>", " ", preview)
        preview = re.sub(r"\s+", " ", preview).strip()[:60]
        kind = "HTML/텍스트" if body.lstrip().startswith(b"<") else "JSON이 아닌 데이터"
        raise RuntimeError(
            f"HTTP 200이지만 {kind} 수신 (Content-Type: {content_type}, "
            f"크기: {len(body)}바이트, 앞부분: {preview or '없음'})"
        ) from exc


async def r6_drops_fetch_active() -> tuple[list[dict], str, str, Optional[str]]:
    headers = {"Accept": "application/json", "User-Agent": "R6SiegeDropsDiscordBot/2.0"}
    timeout = aiohttp.ClientTimeout(total=30, connect=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        try:
            data = await r6_drops_request_json(session, R6_DROPS_API_URL, headers, primary=True)
            active, updated = r6_drops_active_campaigns(data)
            limit = data.get("rateLimit")
            if isinstance(limit, dict) and limit.get("remaining") == 0:
                reset = r6_drops_parse_utc(limit.get("resetAt"))
                if reset and reset.timestamp() > r6_drops_next_at():
                    r6_drops_schedule()["retry_at"] = int(reset.timestamp()) + 1
                    store.save()
            return active, updated, "Twitch Alerts 기본 API", None
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError, ValueError) as exc:
            primary_error = (str(exc) or type(exc).__name__)[:180]
            print(f"[R6 Drops] 기본 API 실패, GitHub 백업 조회: {primary_error}")
        try:
            data = await r6_drops_request_json(session, R6_DROPS_BACKUP_URL, headers)
            active, updated = r6_drops_active_campaigns(data, backup=True)
            return active, updated, "GitHub 백업", primary_error
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError, ValueError) as exc:
            backup_error = (str(exc) or type(exc).__name__)[:170]
            raise RuntimeError(f"기본 API: {primary_error} / GitHub 백업: {backup_error}") from exc


def r6_drops_build_embed(campaign: dict, testing: bool = False) -> discord.Embed:
    name = str(campaign.get("name") or "이름 없는 캠페인").strip()
    description = clamp_text(str(campaign.get("description") or "").strip(), 1000)
    if not description:
        description = "레인보우 식스 시즈 트위치 드롭스 캠페인이 감지되었습니다."

    embed = discord.Embed(
        title=f"{'[발송 테스트] ' if testing else ''}🎁 R6 드롭스: {name[:190]}",
        description=description,
        color=discord.Color.purple(),
        url=R6_DROPS_CAMPAIGNS_URL,
        timestamp=datetime.now(timezone.utc),
    )
    start_at = r6_drops_parse_utc(campaign.get("startAt"))
    end_at = r6_drops_parse_utc(campaign.get("endAt"))
    if start_at and end_at:
        embed.add_field(
            name="캠페인 진행 기간",
            value=f"<t:{int(start_at.timestamp())}:f> ~ <t:{int(end_at.timestamp())}:f>",
            inline=False,
        )

    drops = campaign.get("drops")
    reward_lines: list[str] = []
    image_url = None
    if isinstance(drops, list):
        for drop in drops:
            if not isinstance(drop, dict):
                continue
            watch_minutes = drop.get("requiredMinutes")
            required_subs = drop.get("requiredSubs")
            conditions: list[str] = []
            if isinstance(watch_minutes, (int, float)) and watch_minutes > 0:
                conditions.append(f"시청 {int(watch_minutes)}분")
            if isinstance(required_subs, (int, float)) and required_subs > 0:
                conditions.append(f"구독 {int(required_subs)}회")
            label = " / ".join(conditions) if conditions else "조건은 트위치에서 확인"

            benefits: list[str] = []
            for benefit in drop.get("rewards") or []:
                if not isinstance(benefit, dict):
                    continue
                benefit_name = str(benefit.get("name") or "").strip()
                if benefit_name and benefit_name not in benefits:
                    benefits.append(benefit_name)
                if image_url is None:
                    image_url = r6_drops_safe_url(benefit.get("imageUrl"))
            if not benefits:
                benefits = [str(drop.get("name") or "보상")[:100]]
            reward_lines.append(f"• {', '.join(benefits)[:105]} — {label}")

    if reward_lines:
        summary = "\n".join(reward_lines[:9])
        if len(reward_lines) > 9:
            summary += f"\n외 {len(reward_lines) - 9}개 보상 조건"
        embed.add_field(name="보상 및 획득 조건 (제공 API 기준)", value=clamp_text(summary, 1024), inline=False)
    else:
        embed.add_field(name="획득 조건", value="보상 상세 정보는 트위치 캠페인 페이지에서 확인하세요.", inline=False)

    channel_info = campaign.get("channels")
    if isinstance(channel_info, dict):
        allowed_channels = channel_info.get("allowed")
        if isinstance(allowed_channels, list) and allowed_channels:
            channel_names = [str(item.get("displayName") or item.get("login") or "").strip() for item in allowed_channels if isinstance(item, dict)]
            channel_names = [name for name in channel_names if name]
            if channel_names:
                text = ", ".join(channel_names[:4])
                if len(channel_names) > 4:
                    text += f" 외 {len(channel_names) - 4}개 채널"
                embed.add_field(name="참여 채널 예시", value=clamp_text(text, 1024), inline=False)

    details_url = r6_drops_safe_url(campaign.get("detailsUrl"))
    account_url = r6_drops_safe_url(campaign.get("accountLinkUrl"))
    links = [f"[트위치 캠페인 확인]({R6_DROPS_CAMPAIGNS_URL})"]
    if details_url:
        links.append(f"[상세 안내]({details_url})")
    if account_url:
        links.append(f"[계정 연동]({account_url})")
    embed.add_field(name="바로가기", value=" · ".join(links)[:1024], inline=False)

    if image_url:
        embed.set_thumbnail(url=image_url)
    embed.set_footer(text="비공식 감지 정보입니다. 시청 가능 지역·조건·드롭스 적용 여부는 Twitch에서 최종 확인해주세요.")
    return embed


async def r6_drops_run_check(client: discord.Client) -> dict:
    async with r6_drops_check_lock:
        configured = []
        for guild in client.guilds:
            cfg = get_r6_drops_cfg(guild.id)
            if cfg.get("enabled") and cfg.get("channel_id"):
                configured.append((guild, cfg))
        if not configured:
            return {"status": "disabled", "active": 0, "sent": 0, "initialized": 0}

        state = r6_drops_schedule()
        now = now_ts()
        if now < r6_drops_next_at():
            return {"status": "cached", "next_at": r6_drops_next_at()}
        # Reserve the slot on disk before network I/O, even if the process restarts mid-request.
        state.update(last_attempt_at=now, next_at=now + R6_DROPS_INTERVAL_SECONDS, retry_at=0)
        store.save()
        try:
            active, api_updated_at, source, primary_error = await r6_drops_fetch_active()
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError, ValueError) as exc:
            message = str(exc)[:250]
            print(f"[R6 Drops] 확인 실패: {message}")
            for _, cfg in configured:
                cfg["last_error"] = message
            store.save()
            return {"status": "error", "error": message}

        checked_at = now_ts()
        sent_count = 0
        baseline_count = 0
        for guild, cfg in configured:
            if not cfg.get("enabled") or not cfg.get("channel_id"):
                continue
            channel = guild.get_channel(int(cfg["channel_id"]))
            if not isinstance(channel, discord.TextChannel):
                cfg["last_error"] = "설정된 공지 텍스트 채널이 없거나 접근할 수 없습니다."
                continue

            cfg["last_checked_at"] = checked_at
            cfg["last_api_update"] = api_updated_at
            cfg["last_active_count"] = len(active)
            cfg["last_source"] = source
            cfg["primary_error"] = primary_error
            cfg["last_error"] = None
            seen = cfg.setdefault("seen_campaigns", {})
            if not isinstance(seen, dict):
                seen = {}
                cfg["seen_campaigns"] = seen

            # First successful poll is a silent baseline: never flood a guild with old campaigns.
            if not cfg.get("initialized"):
                for campaign in active:
                    seen[str(campaign["id"])] = checked_at
                cfg["initialized"] = True
                baseline_count += len(active)
                store.save()
                print(f"[R6 Drops] {guild.name}: 최초 기준점 저장 (현재 {len(active)}개, 공지 없음)")
                continue

            role = guild.get_role(int(cfg["role_id"])) if cfg.get("role_id") else None
            for campaign in active:
                campaign_id = str(campaign["id"])
                if campaign_id in seen:
                    seen[campaign_id] = checked_at
                    continue
                content = role.mention if role else None
                try:
                    await channel.send(
                        content=content,
                        embed=r6_drops_build_embed(campaign),
                        allowed_mentions=discord.AllowedMentions(
                            roles=[role] if role else False,
                            users=False,
                            everyone=False,
                            replied_user=False,
                        ),
                    )
                except (discord.Forbidden, discord.HTTPException) as exc:
                    cfg["last_error"] = f"공지 발송 실패: {exc}"[:250]
                    print(f"[R6 Drops] {guild.name}: {cfg['last_error']}")
                    continue
                seen[campaign_id] = checked_at
                cfg["last_sent_at"] = checked_at
                sent_count += 1
                store.save()  # Persist each successful send to avoid duplicates on restart.

            expiry_time = checked_at - 90 * 24 * 60 * 60
            for campaign_id, last_seen in list(seen.items()):
                try:
                    timestamp = int(last_seen)
                except (TypeError, ValueError):
                    timestamp = 0
                if timestamp < expiry_time:
                    seen.pop(campaign_id, None)

        store.save()
        result = {
            "status": "ok",
            "active": len(active),
            "sent": sent_count,
            "initialized": baseline_count,
            "checked_at": checked_at,
        }
        print(f"[R6 Drops] 검사 완료: {source} / 현재 {len(active)}개 / 전송 {sent_count}개 / 다음 {r6_drops_next_at()}")
        return result


async def r6_drops_monitor_loop(client: discord.Client) -> None:
    await client.wait_until_ready()
    while not client.is_closed():
        r6_drops_wakeup.clear()
        try:
            result = await r6_drops_run_check(client)
            delay = R6_DROPS_INTERVAL_SECONDS if result["status"] == "disabled" else max(1, r6_drops_next_at() - time.time())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[R6 Drops] 감시 작업 오류: {exc}")
            delay = max(30, r6_drops_next_at() - time.time())
        try:
            await asyncio.wait_for(r6_drops_wakeup.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass


def r6_drops_status_embed(guild: discord.Guild) -> discord.Embed:
    cfg = get_r6_drops_cfg(guild.id)
    enabled = bool(cfg.get("enabled"))
    embed = make_embed(
        "🎁 레식 트위치 드롭스 자동 감지",
        "레식의 모든 트위치 드롭스를 감시합니다. 새 캠페인이 감지되면 아래 공지 채널로 자동 발송합니다.",
        discord.Color.green() if enabled else discord.Color.orange(),
    )
    embed.add_field(name="감시 상태", value="켜짐" if enabled else "꺼짐", inline=True)
    embed.add_field(name="공지 채널", value=channel_text(guild, cfg.get("channel_id")), inline=True)
    role_id = cfg.get("role_id")
    embed.add_field(name="공지 시 멘션", value=role_text(guild, int(role_id)) if role_id else "멘션 없음", inline=True)
    embed.add_field(name="확인 간격", value="15분 30초", inline=True)
    embed.add_field(name="기준점 등록", value="완료" if cfg.get("initialized") else "첫 성공 조회 대기", inline=True)
    embed.add_field(name="직전 활성 캠페인", value=f"{int(cfg.get('last_active_count') or 0)}개", inline=True)
    embed.add_field(name="마지막 데이터 출처", value=str(cfg.get("last_source") or "아직 없음"), inline=False)
    checked = cfg.get("last_checked_at")
    def stamp(t):
        return f"<t:{int(t)}:f> (<t:{int(t)}:R>)"
    embed.add_field(name="마지막 정상 조회", value=stamp(checked) if checked else "아직 없음", inline=False)
    next_at = r6_drops_next_at()
    pending = stamp(next_at) if next_at > now_ts() else "조회 대기 중"
    embed.add_field(name="다음 자동 조회", value=pending if enabled and cfg.get("channel_id") else "예약 없음", inline=False)
    retry = r6_drops_schedule().get("retry_at", 0)
    if retry > now_ts():
        embed.add_field(name="기본 API 제한 해제 예정", value=stamp(retry), inline=False)
    if cfg.get("primary_error") and not cfg.get("last_error"):
        embed.add_field(name="백업 사용 사유", value=cfg["primary_error"], inline=False)
    refreshed = r6_drops_parse_utc(cfg.get("last_api_update"))
    if refreshed:
        embed.add_field(name="자료 갱신 시각", value=stamp(refreshed.timestamp()), inline=False)
    sent = cfg.get("last_sent_at")
    embed.add_field(name="마지막 공지", value=f"<t:{int(sent)}:R>" if sent else "아직 없음", inline=True)
    embed.add_field(name="최근 오류", value=clamp_text(str(cfg.get("last_error") or "없음")), inline=False)
    embed.add_field(
        name="자동 공지 동작",
        value=(
            "새 캠페인 ID가 감지되면 설정한 채널에 보상·기간·트위치 링크를 공지합니다.\n"
            "**지금 확인**은 실제 신규 캠페인을 공지할 수 있으며, "
            "**테스트 공지**는 멘션 없는 예시 메시지만 보냅니다."
        ),
        inline=False,
    )
    embed.set_footer(text="최초 정상 조회에서 기존 진행 중인 캠페인은 기록만 합니다. 비공식 API 사용.")
    return embed


def r6_drops_admin_allowed(interaction: discord.Interaction) -> bool:
    return interaction.guild is not None and is_admin(interaction.guild.id, interaction.user.id)


def r6_drops_channel_permission_error(guild: discord.Guild, channel: object) -> Optional[str]:
    if not isinstance(channel, discord.TextChannel):
        return "텍스트 채널 또는 공지 채널을 선택해주세요."

    member = guild.me
    if member is None:
        return "봇의 서버 멤버 정보를 확인할 수 없습니다."

    permissions = channel.permissions_for(member)
    if not permissions.view_channel or not permissions.send_messages or not permissions.embed_links:
        return "봇에 채널 보기, 메시지 보내기, 링크 첨부 권한을 부여해주세요."
    return None


def r6_drops_manual_check_notice(result: dict) -> str:
    status = str(result.get("status") or "")
    if status == "error":
        return f"API 확인 실패: {result.get('error', '알 수 없는 오류')}"
    if status == "disabled":
        return "감시가 켜진 서버가 없습니다. 먼저 공지 채널을 지정하고 감시를 켜주세요."
    if status == "rate_limited":
        return f"API 요청 제한 중입니다. 약 {result.get('remaining', 0)}초 후에 재시도할 수 있습니다."
    if status == "cached":
        return f"중복 요청을 생략했습니다. 다음 조회 <t:{result['next_at']}:R> · 마지막 정상 결과는 아래에서 확인하세요."
    return (
        f"확인 완료: 현재 활성 {result.get('active', 0)}개 / "
        f"신규 공지 {result.get('sent', 0)}개 / "
        f"최초 기준점 등록 {result.get('initialized', 0)}개"
    )


class R6DropsChannelSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__(timeout=300)
        self.panel_message = panel_message
        self.add_item(R6DropsChannelSelect())


class R6DropsChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="드롭스 공지를 보낼 텍스트·공지 채널을 선택하세요.",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        channel_id = selected_channel_id(self.values[0])
        channel = interaction.guild.get_channel(channel_id) if channel_id else None
        error = r6_drops_channel_permission_error(interaction.guild, channel)
        if error:
            await interaction.response.send_message(
                embed=make_embed("공지 채널 설정 실패", error, discord.Color.red()),
                ephemeral=True,
            )
            return

        cfg = get_r6_drops_cfg(interaction.guild.id)
        cfg["channel_id"] = channel.id
        store.save()
        r6_drops_wakeup.set()
        await interaction.response.edit_message(
            embed=make_embed(
                "공지 채널 설정 완료",
                f"{channel.mention}에 새로운 레식 드롭스 캠페인을 공지합니다. "
                "감시가 꺼져 있다면 관리자 패널에서 감시를 켜주세요.",
                discord.Color.green(),
            ),
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await safe_category_refresh(self.view.panel_message, interaction.guild, "r6_drops")


class R6DropsRoleSelectView(AdminOnlyView):
    def __init__(self, panel_message: Optional[discord.Message]):
        super().__init__(timeout=300)
        self.panel_message = panel_message
        self.add_item(R6DropsRoleSelect())


class R6DropsRoleSelect(discord.ui.RoleSelect):
    def __init__(self):
        super().__init__(
            placeholder="드롭스 신규 공지 시 멘션할 역할을 선택하세요.",
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return

        selected = self.values[0]
        role = interaction.guild.get_role(int(selected.id))
        if role is None or role.is_default():
            await interaction.response.send_message("유효한 알림 역할을 선택해주세요.", ephemeral=True)
            return

        cfg = get_r6_drops_cfg(interaction.guild.id)
        cfg["role_id"] = role.id
        store.save()

        member = interaction.guild.me
        channel = interaction.guild.get_channel(int(cfg["channel_id"])) if cfg.get("channel_id") else None
        can_ping = role.mentionable or (
            isinstance(channel, discord.TextChannel)
            and member is not None
            and channel.permissions_for(member).mention_everyone
        )
        warning = "" if can_ping else "\n※ 역할이 멘션 허용 상태가 아니면 실제 알림이 울리지 않을 수 있습니다."
        await interaction.response.edit_message(
            embed=make_embed(
                "멘션 역할 설정 완료",
                f"새 캠페인 공지 시 {role.mention} 역할을 멘션합니다.{warning}",
                discord.Color.green(),
            ),
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await safe_category_refresh(self.view.panel_message, interaction.guild, "r6_drops")


class R6DropsSettingsView(AdminOnlyView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(PanelSelect())

    @discord.ui.button(label="감시 켜기/끄기", style=discord.ButtonStyle.primary, custom_id="mention_proxy_drops:toggle", row=1)
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return

        cfg = get_r6_drops_cfg(interaction.guild.id)
        if not cfg.get("enabled"):
            channel = interaction.guild.get_channel(int(cfg["channel_id"])) if cfg.get("channel_id") else None
            error = r6_drops_channel_permission_error(interaction.guild, channel)
            if error:
                await interaction.response.send_message(
                    embed=make_embed("감시 시작 불가", f"먼저 유효한 공지 채널을 선택하세요.\n{error}", discord.Color.orange()),
                    ephemeral=True,
                )
                return

        cfg["enabled"] = not bool(cfg.get("enabled"))
        store.save()
        r6_drops_wakeup.set()
        await edit_panel(interaction, r6_drops_status_embed(interaction.guild), R6DropsSettingsView())
        await send_guild_log(
            interaction.guild,
            "레식 드롭스 자동 감시 변경",
            discord.Color.green() if cfg["enabled"] else discord.Color.orange(),
            [
                ("감시 상태", "켜짐" if cfg["enabled"] else "꺼짐", True),
                ("관리자", f"<@{interaction.user.id}> / `{interaction.user.id}`", True),
            ],
        )

    @discord.ui.button(label="공지 채널", style=discord.ButtonStyle.success, custom_id="mention_proxy_drops:channel", row=1)
    async def channel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed("드롭스 공지 채널", "새 드롭스 캠페인을 자동으로 게시할 채널을 선택하세요."),
            view=R6DropsChannelSelectView(interaction.message),
            ephemeral=True,
        )

    @discord.ui.button(label="멘션 역할", style=discord.ButtonStyle.success, custom_id="mention_proxy_drops:role", row=1)
    async def role(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=make_embed("드롭스 공지 멘션 역할", "새 드롭스 공지가 게시될 때 알림을 받을 역할을 선택하세요."),
            view=R6DropsRoleSelectView(interaction.message),
            ephemeral=True,
        )

    @discord.ui.button(label="멘션 없애기", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_drops:clear_role", row=2)
    async def clear_role(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return

        cfg = get_r6_drops_cfg(interaction.guild.id)
        cfg["role_id"] = None
        store.save()
        await edit_panel(interaction, r6_drops_status_embed(interaction.guild), R6DropsSettingsView())

    @discord.ui.button(label="지금 확인", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_drops:check", row=2)
    async def check(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await r6_drops_run_check(interaction.client)
        await interaction.followup.send(
            content=r6_drops_manual_check_notice(result),
            embed=r6_drops_status_embed(interaction.guild),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await safe_category_refresh(interaction.message, interaction.guild, "r6_drops")

    @discord.ui.button(label="테스트 공지", style=discord.ButtonStyle.secondary, custom_id="mention_proxy_drops:test", row=2)
    async def test(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return

        cfg = get_r6_drops_cfg(interaction.guild.id)
        channel = interaction.guild.get_channel(int(cfg["channel_id"])) if cfg.get("channel_id") else None
        error = r6_drops_channel_permission_error(interaction.guild, channel)
        if error:
            await interaction.response.send_message(
                embed=make_embed("테스트 공지 실패", f"공지 채널부터 설정해주세요.\n{error}", discord.Color.orange()),
                ephemeral=True,
            )
            return

        now = datetime.now(timezone.utc)
        campaign = {
            "name": "테스트 캠페인 (실제 드롭스 아님)",
            "description": "관리자 패널의 테스트로 발송한 메시지입니다. 실제 드롭스가 시작된 것이 아닙니다.",
            "startAt": now.isoformat(),
            "endAt": (now + timedelta(days=2)).isoformat(),
            "drops": [
                {
                    "name": "테스트 보상",
                    "requiredMinutes": 60,
                    "rewards": [{"name": "테스트 무기 스킨 (예시)"}],
                },
            ],
        }
        try:
            message = await channel.send(
                embed=r6_drops_build_embed(campaign, testing=True),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.response.send_message(
                embed=make_embed("테스트 공지 실패", clamp_text(str(exc), 1000), discord.Color.red()),
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            embed=make_embed(
                "테스트 공지 발송 완료",
                f"{channel.mention}에 **멘션 없이** 예시 공지를 전송했습니다. [메시지 확인]({message.jump_url})",
                discord.Color.green(),
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(label="새로고침", style=discord.ButtonStyle.primary, custom_id="mention_proxy_drops:refresh", row=2)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild:
            await edit_panel(interaction, r6_drops_status_embed(interaction.guild), R6DropsSettingsView())


class MentionProxyBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.guilds = True
        intents.messages = True
        intents.message_content = True
        intents.voice_states = True
        intents.members = True
        intents.presences = True

        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.tree = app_commands.CommandTree(self)
        self.r6_drops_task: Optional[asyncio.Task] = None

    async def setup_hook(self) -> None:
        self.add_view(AdminHomeView())
        self.add_view(RolesView())
        self.add_view(NotificationSettingsView())
        self.add_view(SmartNotificationSettingsView())
        self.add_view(UserBlockSettingsView())
        self.add_view(NotificationPublicPanelView())
        self.add_view(SmartNotificationPublicPanelView())
        self.add_view(UserBlockPublicPanelView())
        self.add_view(CooldownView())
        self.add_view(LogView())
        self.add_view(TicketSettingsView())
        self.add_view(TicketPanelView())
        self.add_view(TicketOpenView())
        self.add_view(TicketClosedManageView())
        self.add_view(ScrimSettingsView())
        self.add_view(ScrimPanelView())
        self.add_view(flow.public())
        for mode in ("transfer","short","long"):
            self.add_view(flow.prompt_view(mode))
        self.add_view(VoiceRoomSettingsView())
        self.add_view(VoiceRoomCreatePanelView())
        self.add_view(VoiceRoomControlView())
        self.add_view(BoosterSettingsView())
        self.add_view(BoosterRolePanelView())
        self.add_view(WelcomeSettingsView())
        self.add_view(OnboardingSurveySettingsView())
        self.add_view(OnboardingSurveyPanelView())
        self.add_view(R6DropsSettingsView())
        self.add_view(BotAdminView())
        self.add_view(SystemView())

        test_guild_id = os.getenv("TEST_GUILD_ID")
        if test_guild_id:
            guild = discord.Object(id=int(test_guild_id))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            print(f"테스트 서버 명령어 동기화 완료: {test_guild_id}")
        else:
            await self.tree.sync()
            print("전역 명령어 동기화 완료")

    async def on_ready(self) -> None:
        global scrim_tasks_restored, voice_rooms_restored, booster_state_restored, welcome_state_restored, onboarding_survey_state_restored, public_panels_restored

        print(f"로그인 완료: {self.user} / ID: {self.user.id}")
        allowed_id = allowed_guild_id()
        if allowed_id is not None:
            for guild in list(self.guilds):
                if guild.id != allowed_id:
                    print(f"허용되지 않은 서버 감지: {guild.name} / {guild.id} → 나가기")
                    await guild.leave()

        presence_guild = self.get_guild(allowed_id) if allowed_id is not None else (self.guilds[0] if self.guilds else None)
        if presence_guild is not None:
            try:
                await apply_bot_presence(self, presence_guild)
                print("봇 표시 상태 복구 완료")
            except Exception as exc:
                print(f"봇 표시 상태 복구 실패: {exc}")

        if not scrim_tasks_restored:
            scrim_tasks_restored = True
            flow.boot()
            print("내전 예약 태스크 복구 완료")

        if not voice_rooms_restored:
            voice_rooms_restored = True
            await restore_temporary_voice_rooms()
            print("임시 통화방 상태 복구 완료")

        if not booster_state_restored:
            booster_state_restored = True
            await restore_booster_state()
            print("부스터 전용 역할 상태 복구 완료")

        if not welcome_state_restored:
            welcome_state_restored = True
            await restore_welcome_tracking()
            print("환영 메시지 추적 상태 복구 완료")

        if not onboarding_survey_state_restored:
            onboarding_survey_state_restored = True
            await restore_onboarding_survey_state()
            print("신규 유저 입장 설문 상태 복구 완료")

        if not public_panels_restored:
            public_panels_restored = True
            try:
                await refresh_registered_public_panels_on_startup()
                print("기존 공개 패널 및 닫힌 티켓 관리 버튼 자동 갱신 완료")
            except Exception as exc:
                print(f"공개 패널 자동 갱신 중 오류: {exc}")

        if self.r6_drops_task is None or self.r6_drops_task.done():
            self.r6_drops_task = asyncio.create_task(r6_drops_monitor_loop(self))
            print("R6 트위치 드롭스 감시 작업 시작")

    async def on_member_join(self, member: discord.Member) -> None:
        if flow.active(member.guild):
            asyncio.create_task(flow.member_change(member.guild, member.id, False))
        await send_welcome_message(member)
        await grant_onboarding_survey_access(member)

        voice_cfg = get_voice_room_cfg(member.guild.id)
        for channel_id_text, room in list(voice_cfg.get("temporary_channels", {}).items()):
            if not voice_room_user_should_be_hidden(member.guild.id, room, member.id):
                continue
            channel = member.guild.get_channel(int(channel_id_text))
            if not isinstance(channel, discord.VoiceChannel):
                continue
            try:
                await set_voice_room_hidden_override(channel, member, True, "재입장 유저 통화방 차단 복구")
            except discord.HTTPException:
                continue
            if member.voice and member.voice.channel and member.voice.channel.id == channel.id:
                try:
                    await member.move_to(None, reason="재입장 유저 통화방 차단 복구")
                except discord.HTTPException:
                    pass

    async def on_raw_member_remove(self, payload) -> None:
        guild = self.get_guild(payload.guild_id)
        if not guild:
            return

        if flow.active(guild):
            asyncio.create_task(flow.member_change(guild, payload.user.id, True))
        await delete_recent_welcome_message(guild, payload.user.id)
        await handle_onboarding_survey_member_leave(guild, payload.user.id)
        await handle_booster_member_departure(guild, payload.user.id)

    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        await handle_booster_status_update(before, after)

    async def on_guild_update(self, before: discord.Guild, after: discord.Guild) -> None:
        await sync_booster_feature_availability(after)

    async def on_guild_role_delete(self, role: discord.Role) -> None:
        await remove_deleted_booster_role_mapping(role)

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if member.bot:
            return

        before_channel = before.channel if isinstance(before.channel, discord.VoiceChannel) else None
        after_channel = after.channel if isinstance(after.channel, discord.VoiceChannel) else None
        if before_channel and (not after_channel or before_channel.id != after_channel.id):
            room = get_voice_room_entry(member.guild.id, before_channel.id)
            if room:
                await handle_voice_room_member_leave(member, before_channel, room)

        voice_cfg = get_voice_room_cfg(member.guild.id)
        creator_channel_id = voice_cfg.get("creator_channel_id")
        if after_channel and creator_channel_id and after_channel.id == int(creator_channel_id):
            await create_temporary_voice_room(member)
            return

        if after_channel and (not before_channel or before_channel.id != after_channel.id):
            room = get_voice_room_entry(member.guild.id, after_channel.id)
            if room:
                await handle_voice_room_member_join(member, after_channel, room)

    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        if not isinstance(channel, discord.VoiceChannel):
            return
        voice_cfg = get_voice_room_cfg(channel.guild.id)
        if voice_cfg.get("temporary_channels", {}).pop(str(channel.id), None) is not None:
            store.save()
            await send_guild_log(
                channel.guild,
                "임시 통화방 외부 삭제 감지",
                discord.Color.orange(),
                [("채널", f"`{channel.name}` / `{channel.id}`", True)],
            )

    async def on_guild_join(self, guild: discord.Guild) -> None:
        allowed_id = allowed_guild_id()
        if allowed_id is not None and guild.id != allowed_id:
            print(f"허용되지 않은 서버에 추가됨: {guild.name} / {guild.id} → 나가기")
            await guild.leave()


bot = MentionProxyBot()


async def send_guild_log(
    guild: discord.Guild,
    title: str,
    color: discord.Color,
    fields: Optional[list[tuple[str, str, bool]]] = None,
    content: Optional[str] = None,
    allowed_mentions: Optional[discord.AllowedMentions] = None,
) -> None:
    cfg = store.guild(guild.id)
    if not cfg.get("log_enabled") or not cfg.get("log_channel_id"):
        return

    log_channel = guild.get_channel(int(cfg["log_channel_id"]))
    if not isinstance(log_channel, discord.TextChannel):
        return

    embed = make_embed(f"레좋봇로그 - {title}", color=color)
    for name, value, inline in fields or []:
        embed.add_field(name=name, value=clamp_text(str(value)), inline=inline)

    try:
        await log_channel.send(
            content=content,
            embed=embed,
            allowed_mentions=allowed_mentions or discord.AllowedMentions.none(),
        )
    except discord.HTTPException:
        pass


async def send_log(
    message: discord.Message,
    trigger_role_ids: list[int],
    target_role_ids: list[int],
    result: str,
    cooldown_end: Optional[int] = None,
    extra: Optional[str] = None,
    color: Optional[discord.Color] = None,
) -> None:
    if not message.guild:
        return

    cfg = store.guild(message.guild.id)
    if not cfg["log_enabled"] or not cfg["log_channel_id"]:
        return

    log_channel = message.guild.get_channel(int(cfg["log_channel_id"]))
    if not isinstance(log_channel, discord.TextChannel):
        return

    if color is None:
        color = discord.Color.green()
        if "차단" in result or "쿨타임" in result:
            color = discord.Color.orange()
        elif "실패" in result or "타임아웃" in result:
            color = discord.Color.red()

    embed = make_embed(f"멘션 로그 - {result}", color=color)

    trigger_lines = []
    for trigger_id in trigger_role_ids:
        mapping = cfg["role_map"].get(str(trigger_id), {})
        label = mapping.get("name", "알 수 없음")
        trigger_lines.append(f"**{label}**: {role_text(message.guild, trigger_id)}")
    if not trigger_lines:
        trigger_lines.append("없음")

    target_lines = [role_text(message.guild, target_id) for target_id in target_role_ids]
    if not target_lines:
        target_lines.append("없음")

    key = (message.guild.id, message.author.id)
    attempts = cooldown_attempts.get(key, 0)

    embed.add_field(name="호출자", value=f"{message.author.mention}\n`{message.author.id}`", inline=True)
    embed.add_field(name="채널", value=message.channel.mention, inline=True)
    embed.add_field(name="반복 감지", value=f"`{attempts}`회", inline=True)
    embed.add_field(name="감지된 B유형 역할", value=clamp_text("\n".join(trigger_lines)), inline=False)
    embed.add_field(name="호출된 A유형 역할", value=clamp_text("\n".join(target_lines)), inline=False)

    if cooldown_end:
        embed.add_field(name="다음 가능 시간", value=f"<t:{cooldown_end}:R>\n<t:{cooldown_end}:T>", inline=True)
    if extra:
        embed.add_field(name="추가 정보", value=clamp_text(extra), inline=False)

    embed.add_field(name="원본 메시지", value=f"[바로가기]({message.jump_url})", inline=False)
    embed.set_footer(text=f"메시지 ID: {message.id}")

    await log_channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())


async def apply_timeout_if_needed(
    message: discord.Message,
    cfg: dict,
    matched_trigger_ids: list[int],
    matched_target_ids: list[int],
    cooldown_end: int,
) -> bool:
    """쿨타임 중 반복 호출 카운트를 올리고, 기준 도달 시 타임아웃한다. 타임아웃 시 True."""
    if not message.guild:
        return False

    if not cfg["punishment_enabled"]:
        return False

    if cfg["admin_bypass"] and is_admin(message.guild.id, message.author.id):
        return False

    key = (message.guild.id, message.author.id)
    cooldown_attempts[key] = cooldown_attempts.get(key, 0) + 1
    attempts = cooldown_attempts[key]
    warning_delay_attempts = get_warning_delay_attempts(cfg)
    limit = get_punishment_attempts(cfg)
    timeout_trigger_attempt = get_timeout_trigger_attempt(cfg)

    # 예: warning_delay_attempts=1, limit=3이면
    # 1번째 추가 시도: 기본 쿨타임 안내만
    # 2번째 추가 시도: 3회 더 반복 호출하면 타임아웃 경고
    # 3번째 추가 시도: 2회 더 경고
    # 4번째 추가 시도: 1회 더 경고
    # 5번째 추가 시도: 타임아웃
    if attempts < timeout_trigger_attempt:
        return False

    timeout_seconds = int(cfg["timeout_seconds"])
    if not isinstance(message.author, discord.Member):
        await send_log(
            message,
            matched_trigger_ids,
            matched_target_ids,
            "타임아웃 실패 / 멤버 객체 없음",
            cooldown_end=cooldown_end,
            extra=f"반복 감지 `{attempts}/{timeout_trigger_attempt}`회",
            color=discord.Color.red(),
        )
        return False

    until = datetime.now(timezone.utc) + timedelta(seconds=timeout_seconds)
    try:
        await message.author.edit(
            timed_out_until=until,
            reason=f"쿨타임 중 알림 멘션 반복 호출 {attempts}/{timeout_trigger_attempt}회",
        )
    except discord.Forbidden:
        await send_log(
            message,
            matched_trigger_ids,
            matched_target_ids,
            "타임아웃 실패 / 권한 부족",
            cooldown_end=cooldown_end,
            extra=(
                f"반복 감지 `{attempts}/{timeout_trigger_attempt}`회\n"
                "봇에게 `멤버 타임아웃` 권한이 있는지, 봇 역할이 대상 유저보다 위인지 확인하세요."
            ),
            color=discord.Color.red(),
        )
        await message.reply(
            content=(
                f"현재 쿨타임이 지나지 않았습니다. 호출 가능 시간: <t:{cooldown_end}:R> / <t:{cooldown_end}:T>\n"
                f"**반복 호출 기준에 도달했지만 봇 권한 부족으로 타임아웃하지 못했습니다.**"
            ),
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return False
    except discord.HTTPException as exc:
        await send_log(
            message,
            matched_trigger_ids,
            matched_target_ids,
            "타임아웃 실패 / Discord 오류",
            cooldown_end=cooldown_end,
            extra=f"반복 감지 `{attempts}/{timeout_trigger_attempt}`회\n오류: `{exc}`",
            color=discord.Color.red(),
        )
        return False

    cooldown_attempts[key] = 0
    await send_log(
        message,
        matched_trigger_ids,
        matched_target_ids,
        "타임아웃 적용",
        cooldown_end=cooldown_end,
        extra=f"반복 감지 `{attempts}/{timeout_trigger_attempt}`회\n타임아웃: `{timeout_seconds}`초",
        color=discord.Color.red(),
    )
    await message.reply(
        content=(
            f"현재 쿨타임이 지나지 않았습니다. 호출 가능 시간: <t:{cooldown_end}:R> / <t:{cooldown_end}:T>\n"
            f"**반복 호출로 {fmt_seconds(timeout_seconds)} 동안 타임아웃되었습니다.**"
        ),
        mention_author=False,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    return True


@bot.event
async def on_message(message: discord.Message) -> None:
    if message.author.bot or not message.guild:
        return

    if BOOST_SYSTEM_MESSAGE_TYPES and message.type in BOOST_SYSTEM_MESSAGE_TYPES:
        asyncio.create_task(handle_booster_system_message(message))
        return

    cfg = store.guild(message.guild.id)
    if not cfg["role_map"]:
        return

    mentioned_role_ids = {role.id for role in message.role_mentions}
    if not mentioned_role_ids:
        return

    matched_trigger_ids: list[int] = []
    matched_target_ids: list[int] = []
    filtered_target_roles: list[discord.Role] = []
    unfiltered_target_roles: list[discord.Role] = []
    filtered_target_ids: set[int] = set()
    unfiltered_target_ids: set[int] = set()
    missing_target_info: list[str] = []

    for trigger_id_str, mapping in list(cfg["role_map"].items()):
        trigger_role_id = int(trigger_id_str)
        if trigger_role_id not in mentioned_role_ids:
            continue

        target_role_id = int(mapping["target_role_id"])
        target_role = message.guild.get_role(target_role_id)
        if target_role is None:
            label = mapping.get("name", "알 수 없음")
            missing_target_info.append(f"{label}: B `{trigger_role_id}` → A `{target_role_id}` 대상 역할 없음")
            continue

        matched_trigger_ids.append(trigger_role_id)
        if target_role_id not in matched_target_ids:
            matched_target_ids.append(target_role_id)

        if notification_trigger_is_filtered(message.guild.id, trigger_role_id):
            if target_role_id not in filtered_target_ids:
                filtered_target_ids.add(target_role_id)
                filtered_target_roles.append(target_role)
        elif target_role_id not in unfiltered_target_ids:
            unfiltered_target_ids.add(target_role_id)
            unfiltered_target_roles.append(target_role)

    if missing_target_info:
        await send_log(
            message,
            trigger_role_ids=[],
            target_role_ids=[],
            result="실패 / A유형 역할을 찾을 수 없음",
            extra="\n".join(missing_target_info),
            color=discord.Color.red(),
        )

    if not matched_trigger_ids or not matched_target_ids:
        return

    allowed_channel_ids = {
        int(value) for value in cfg.get("allowed_mention_channel_ids", []) if str(value).isdigit()
    }
    if allowed_channel_ids and message.channel.id not in allowed_channel_ids:
        wrong_text = format_wrong_channel_message(message.guild, cfg, message.author)
        if wrong_text:
            try:
                await message.reply(
                    content=wrong_text,
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                pass
        await send_log(
            message,
            trigger_role_ids=matched_trigger_ids,
            target_role_ids=matched_target_ids,
            result="허용되지 않은 채널 차단",
            extra=f"허용 채널: {format_allowed_mention_channels(message.guild, list(allowed_channel_ids))}",
            color=discord.Color.orange(),
        )
        return

    if unfiltered_target_ids:
        filtered_target_roles = [role for role in filtered_target_roles if role.id not in unfiltered_target_ids]

    current = now_ts()
    cooldown_key = (message.guild.id, message.author.id)
    cooldown_end = cooldowns.get(cooldown_key, 0)
    admin_bypass = cfg["admin_bypass"] and is_admin(message.guild.id, message.author.id)

    if not admin_bypass and cooldown_end > current:
        timed_out = await apply_timeout_if_needed(
            message,
            cfg,
            matched_trigger_ids,
            matched_target_ids,
            cooldown_end,
        )
        if timed_out:
            return

        attempts = cooldown_attempts.get(cooldown_key, 0)
        warning_delay_attempts = get_warning_delay_attempts(cfg)
        timeout_seconds = int(cfg["timeout_seconds"])
        timeout_trigger_attempt = get_timeout_trigger_attempt(cfg)

        if cfg["punishment_enabled"] and attempts > warning_delay_attempts:
            remaining = max(timeout_trigger_attempt - attempts, 1)
            warning_line = "\n\n" + build_repeat_warning(remaining, timeout_seconds)
        else:
            warning_line = ""

        await message.reply(
            content=(
                f"현재 쿨타임이 지나지 않았습니다. 호출 가능 시간: <t:{cooldown_end}:R> / <t:{cooldown_end}:T>"
                f"{warning_line}"
            ),
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

        await send_log(
            message,
            trigger_role_ids=matched_trigger_ids,
            target_role_ids=matched_target_ids,
            result="쿨타임 차단",
            cooldown_end=cooldown_end,
            extra=f"반복 감지 `{attempts}/{timeout_trigger_attempt}`회",
            color=discord.Color.orange(),
        )
        return

    filtered_members: list[discord.Member] = []
    filter_counts: dict[str, int] = {}
    received_types: dict[int, set[int]] = {}
    if filtered_target_roles:
        notification_cfg = get_notification_cfg(message.guild.id)
        mention_channel_id = notification_cfg.get("mention_channel_id")
        mention_channel = message.guild.get_channel(int(mention_channel_id)) if mention_channel_id else None
        if mention_channel is None or not is_text_sendable_channel(message.guild, mention_channel):
            await message.reply(
                content="개인 알림 멘션 전용 채널이 설정되지 않았거나 사용할 수 없습니다. 관리자에게 문의해주세요.",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await send_log(
                message,
                trigger_role_ids=matched_trigger_ids,
                target_role_ids=matched_target_ids,
                result="실패 / 개인 멘션 전용 채널 없음",
                color=discord.Color.red(),
            )
            return

        filtered_trigger_id_set = {
            int(value) for value in notification_cfg.get("filtered_trigger_role_ids", [])
        }
        eligible_target_ids = {role.id for role in filtered_target_roles}
        role_trigger_ids: dict[int, set[int]] = {}
        for trigger_id in matched_trigger_ids:
            if trigger_id not in filtered_trigger_id_set:
                continue
            mapping = cfg.get("role_map", {}).get(str(trigger_id), {})
            target_id = int(mapping.get("target_role_id", 0))
            if target_id in eligible_target_ids:
                role_trigger_ids.setdefault(target_id, set()).add(trigger_id)
        filtered_members, filter_counts, received_types = collect_filtered_notification_members(
            message.guild,
            message.author.id,
            filtered_target_roles,
            role_trigger_ids,
        )

    new_cooldown_end = current + int(cfg["cooldown_seconds"])
    if not admin_bypass:
        cooldowns[cooldown_key] = new_cooldown_end
        cooldown_attempts[cooldown_key] = 0

    dispatch_ok = True
    dispatch_error = None
    dispatch_message_url = None
    sent_count = 0
    sent_user_ids: list[int] = []
    role_mentions = " ".join(role.mention for role in unfiltered_target_roles)
    progress_reply: Optional[discord.Message] = None

    if filtered_target_roles:
        initial_lines = []
        if role_mentions:
            initial_lines.append(role_mentions)
        initial_lines.append("⏳ 알림 멘션을 보내는 중입니다...")
        try:
            progress_reply = await message.reply(
                content="\n".join(initial_lines),
                mention_author=True,
                allowed_mentions=discord.AllowedMentions(
                    roles=unfiltered_target_roles,
                    users=False,
                    everyone=False,
                    replied_user=True,
                ),
            )
        except discord.HTTPException:
            progress_reply = None

        filtered_trigger_labels: list[str] = []
        notification_cfg = get_notification_cfg(message.guild.id)
        filtered_trigger_ids = {int(value) for value in notification_cfg.get("filtered_trigger_role_ids", [])}
        for trigger_id in matched_trigger_ids:
            if trigger_id not in filtered_trigger_ids:
                continue
            mapping = cfg.get("role_map", {}).get(str(trigger_id), {})
            label = str(mapping.get("name") or "").strip()
            if not label:
                role = message.guild.get_role(trigger_id)
                label = role.name if role else "구인 알림"
            if label not in filtered_trigger_labels:
                filtered_trigger_labels.append(label)

        dispatch_ok, dispatch_error, sent_count, dispatch_message_url, sent_user_ids = await dispatch_filtered_notification_mentions(
            message.guild,
            filtered_members,
            message,
            filtered_trigger_labels,
        )
        record_smart_notification_receipts(message.guild.id, received_types, sent_user_ids)

    lines = []
    if role_mentions:
        lines.append(role_mentions)

    if filtered_target_roles:
        if dispatch_ok:
            if dispatch_message_url:
                lines.append(f"{message.author.mention} [알림 전송 완료]({dispatch_message_url})")
            else:
                lines.append(f"{message.author.mention} 알림 전송 완료")
        else:
            lines.append(f"{message.author.mention} ⚠️ 개인 알림 전송 중 오류가 발생했습니다. 전송 완료 `{sent_count}`명")
            if dispatch_error:
                lines.append(f"-# {clamp_text(dispatch_error, 500)}")
    else:
        lines.append(f"{message.author.mention} 알림 전송 완료")

    if admin_bypass:
        lines.append("관리자 권한으로 알림을 보냈습니다.")
        lines.append("-# 관리자 우회로 쿨타임이 적용되지 않았습니다.")
    else:
        lines.append(f"다음 호출 가능 시간: <t:{new_cooldown_end}:R> / <t:{new_cooldown_end}:T>")

    final_content = "\n".join(lines)
    if filtered_target_roles:
        edited = False
        if progress_reply is not None:
            try:
                await progress_reply.edit(
                    content=final_content,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                edited = True
            except discord.HTTPException:
                edited = False
        if not edited:
            try:
                await message.reply(
                    content=final_content,
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                try:
                    await message.channel.send(
                        content=final_content,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except discord.HTTPException:
                    pass
    else:
        await message.reply(
            content=final_content,
            mention_author=False,
            allowed_mentions=discord.AllowedMentions(
                roles=unfiltered_target_roles,
                users=False,
                everyone=False,
                replied_user=False,
            ),
        )

    log_extra = []
    if filtered_target_roles:
        log_extra.append(f"개인 알림 전송 `{sent_count}`명")
        log_extra.append(f"자기 호출 제외 `{filter_counts.get('self', 0)}`명")
        log_extra.append(f"개인 차단 양방향 제외 `{filter_counts.get('block', 0)}`명")
        log_extra.append(f"같은 레좋 통화방 제외 `{filter_counts.get('same_room', 0)}`명")
        log_extra.append(f"시간/요일/일시정지 제외 `{filter_counts.get('schedule', 0)}`명")
        log_extra.append(f"스마트 상태 조건 제외 `{filter_counts.get('smart', 0)}`명")
        log_extra.append(f"스마트 수신 간격 제외 `{filter_counts.get('interval', 0)}`명")
        if dispatch_error:
            log_extra.append(f"오류: {dispatch_error}")
    if admin_bypass:
        log_extra.append("관리자 우회")

    await send_log(
        message,
        trigger_role_ids=matched_trigger_ids,
        target_role_ids=matched_target_ids,
        result=(
            "성공 / 관리자 우회"
            if admin_bypass and dispatch_ok
            else "성공"
            if dispatch_ok
            else "부분 성공 / 개인 알림 오류"
        ),
        cooldown_end=None if admin_bypass else new_cooldown_end,
        extra="\n".join(log_extra) if log_extra else None,
        color=discord.Color.green() if dispatch_ok else discord.Color.orange(),
    )

@bot.tree.command(name="관리자패널", description="멘션 프록시 봇 관리자 패널을 공개로 엽니다.")
async def admin_panel(interaction: discord.Interaction):
    if not interaction.guild:
        return

    if not is_admin(interaction.guild.id, interaction.user.id):
        await interaction.response.send_message(
            embed=make_embed("권한 없음", "관리자 패널은 봇 관리자만 열 수 있습니다.", discord.Color.red()),
            ephemeral=True,
        )
        return

    await interaction.response.send_message(
        embed=build_overview_embed(interaction.guild),
        view=AdminHomeView(),
        ephemeral=False,
        allowed_mentions=discord.AllowedMentions.none(),
    )



@bot.tree.command(name="ping", description="봇의 Discord 지연시간을 확인합니다.")
async def ping(interaction: discord.Interaction):
    latency_ms = round(bot.latency * 1000)
    await interaction.response.send_message(f"pong! `{latency_ms}ms`")




token = os.getenv("DISCORD_TOKEN")
if not token:
    raise RuntimeError(".env에 DISCORD_TOKEN이 없습니다.")

warning_panel.install(bot, is_admin, OWNER_ID, allowed_guild_id, send_guild_log)
flow.bind(sys.modules[__name__])
bot.run(token)
