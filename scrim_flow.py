"""내전 운영. 기존 봇의 저장소, 권한 검사, 임베드 템플릿을 공유한다."""

import asyncio
import logging
import os
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta
from functools import partial
import discord
from discord.ext import tasks

LOG = logging.getLogger("scrim")
LOCK = defaultdict(asyncio.Lock)
NONE = discord.AllowedMentions.none()
PRIMARY = discord.ButtonStyle.primary
OK = discord.ButtonStyle.success
RED = discord.ButtonStyle.danger
ACTIVE = ("open", "started")
GROUPS = {"players": "참가자", "waitlist": "대기자", "spectators": "관전자"}
ROOMS = ("내전 통합", "1팀", "2팀", "관전")


def required_id(name):
    value = os.getenv(name, "").strip()
    if not re.fullmatch(r"[1-9][0-9]{14,19}", value) or int(value) >= 2**64:
        raise RuntimeError(f"{name} 환경변수에 Discord 숫자 ID를 지정하세요.")
    return int(value)


CATEGORY = required_id("SCRIM_CATEGORY_ID")
DEFAULT_ROOMS = [
    required_id("SCRIM_LOBBY_ID"),
    required_id("SCRIM_TEAM_1_ID"),
    required_id("SCRIM_TEAM_2_ID"),
    required_id("SCRIM_SPECTATOR_ID"),
]
CHAT = required_id("SCRIM_CHAT_ID")
DEFAULTS = {"hours": 8, "extra": 4, "answer": 5, "accept": 2}
app = None


def bind(module):
    global app
    app = module


def now():
    return int(time.time())


def cfg(g):
    return app.get_scrim_cfg(g.id)


def save():
    app.store.save()


def sessions(g):
    return cfg(g)["active_scrims"].values()


def numbers(g):
    return {**DEFAULTS, **cfg(g).get("limits", {})}


def rooms(g):
    return cfg(g).get("rooms", DEFAULT_ROOMS)


def active(g):
    return [s for s in sessions(g) if s["status"] in ACTIVE]


def admin(i):
    return app.can_manage_scrim(i.guild_id, i.user)


def owner(i, s):
    return i.user.id == s["owner_id"] or admin(i)


def ids(s):
    return app.unique_scrim_user_ids(s)


def is_open(s):
    return s["status"] == "open"


def ts(t):
    return f"<t:{t}:F> (<t:{t}:R>)"


def key(s):
    return s["message_id"]


def member_name(g, u):
    m = g.get_member(u)
    return f"{m.display_name[:60] if m else '유저'} · {u}"


def event(g, s):
    return f"내전 #{s['id']:03d}"


def link(s, g):
    return f"https://discord.com/channels/{g.id}/{s['channel_id']}/{key(s)}"


def time_desc(mode, t):
    if not t:
        return "모이면 바로 시작 · 마감 없음"
    local = datetime.fromtimestamp(t, app.KST).strftime("%H:%M")
    return local + (
        "까지 모집 · 인원 충족 시 조기 시작" if mode == "when_full" else "부터"
    )


def group(s, u):
    return next((k for k in GROUPS if u in s[k]), None)


def put(s, u, k):
    if group(s, u) == k:
        return
    app.remove_user_from_scrim_lists(s, u)
    if k:
        s[k].append(u)


def expired(p):
    return not p or now() >= p["until"]


class Reject(Exception):
    pass


def check(cond, msg="이미 처리됐거나 권한이 변경됐어요. 공지에서 다시 열어 주세요."):
    if not cond:
        raise Reject(msg)


def embed(title, body="", color=discord.Color.blurple()):
    return discord.Embed(title=title, description=body or None, color=color)


async def reply(i, text=None, view=None, e=None, edit=False):
    args = dict(content=text, embed=e, view=view, allowed_mentions=NONE)
    if i.response.is_done():
        await i.edit_original_response(**args)
    elif edit and i.message and i.message.flags.ephemeral:
        await i.response.edit_message(**args)
    else:
        await i.response.send_message(ephemeral=True, **args)


async def defer(i):
    # 공개 공지는 그대로 두고 비공개 관리 화면만 같은 자리에서 갱신한다.
    edit_private = bool(
        i.message
        and i.message.flags.ephemeral
        and getattr(i, "type", None) == discord.InteractionType.component
    )
    await i.response.defer(ephemeral=True, thinking=not edit_private)


async def audit(g, s, user, what, detail=""):
    await app.send_guild_log(
        g,
        "내전 · " + what,
        discord.Color.blurple(),
        [
            ("내전", f"[#{s['id']}]({link(s,g)})", True),
            ("처리자", f"<@{user}>" if user else "자동 처리", True),
            ("내용", detail[:1000] or "—", False),
        ],
    )


async def report(i):
    LOG.exception("내전 처리 오류")
    msg = "처리 중 오류가 발생했습니다. 내전 공지에서 상태를 확인하고 관리자에게 알려 주세요."
    if i.response.is_done():
        await i.edit_original_response(content=msg, embed=None, view=None)
    else:
        await reply(i, msg)


class Controls(discord.ui.View):
    def __init__(self, persistent=False):
        super().__init__(timeout=None if persistent else 600)

    async def on_error(self, i, error, item):
        if isinstance(error, Reject):
            if i.response.is_done():
                await i.edit_original_response(
                    content=str(error), embed=None, view=None
                )
            else:
                await reply(i, str(error))
        else:
            await report(i)

    def button(
        self, label, cb, style=discord.ButtonStyle.secondary, row=None, cid=None
    ):
        b = discord.ui.Button(label=label, style=style, row=row, custom_id=cid)
        b.callback = cb
        self.add_item(b)
        return self

    def select(self, label, choices, cb):
        sel = discord.ui.Select(
            placeholder=label,
            options=[
                discord.SelectOption(label=str(l)[:100], value=str(v))
                for l, v in choices
            ],
        )

        async def pick(i):
            await cb(i, i.data["values"][0])

        sel.callback = pick
        self.add_item(sel)
        return self


async def dismiss(i):
    await reply(i, "취소했습니다.", edit=True)


def confirm(fn, label="확정"):
    return Controls().button(label, fn, RED).button("취소", dismiss)


async def announce(
    g, s, title, text, users=(), view=None, channel_id=None, final=False, e=None
):
    channel = g.get_channel(channel_id or s["channel_id"])
    check(channel, "내전 채널을 찾지 못했습니다. 관리자에게 알려 주세요.")
    users = list(dict.fromkeys(users))[:75]
    msg = await channel.send(
        content=" ".join(f"<@{u}>" for u in users) or None,
        embed=e or embed(event(g, s) + " · " + title, text),
        allowed_mentions=discord.AllowedMentions(
            users=[discord.Object(id=u) for u in users],
            roles=False,
            everyone=False,
            replied_user=False,
        ),
        view=view,
    )
    if final:
        s["final_message_id"] = msg.id
    else:
        s.setdefault("extras", {})[str(msg.id)] = channel.id
    save()
    return msg.id


async def remove_notice(g, s, mid):
    if not mid or mid in (key(s), s.get("final_message_id")):
        return
    tracked = s.setdefault("extras", {})
    cid = tracked.get(str(mid))
    if not cid:
        return
    try:
        ch = g.get_channel(cid)
        if not ch:
            ch = await g.fetch_channel(cid)
        msg = await ch.fetch_message(mid)
        if msg.author.id == app.bot.user.id:
            await msg.delete()
    except discord.NotFound:
        pass
    except discord.HTTPException:
        LOG.warning("내전 안내 삭제 재시도 예정 %s", mid)
        return
    tracked.pop(str(mid), None)
    save()


def card(g, s):
    e = app.build_scrim_recruit_embed(g, s)
    if not s["start_ts"]:
        e.description = (
            (e.description or "")
            .strip()
            .replace(
                "모이면 바로 시작 · 마감 없음 내전을 진행하고자 합니다.",
                "모집 인원이 모두 모이면 바로 시작합니다.",
            )
        )
    elif s["start_mode"] == "when_full":
        e.set_field_at(2, name="모집 마감", value=ts(s["start_ts"]), inline=True)
    state = {
        "open": "모집 중",
        "started": "진행 중",
        "finished": "종료",
        "canceled": "취소",
    }[s["status"]]
    if s.get("locked") and s["status"] in ACTIVE:
        state += " · 모집 잠금"
    e.title = f"{e.title[:210]} #{s['id']:03d}  ┃  {state}"
    if s.get("prompt"):
        e.set_footer(text="개설자 응답 대기 중 · 내전 관리에서 확인하세요.")
    return e


async def refresh(g, s):
    ch = g.get_channel(s["channel_id"])
    if ch:
        try:
            await ch.get_partial_message(key(s)).edit(
                embed=card(g, s),
                view=public() if s["status"] in ACTIVE else None,
                allowed_mentions=NONE,
            )
        except discord.NotFound:
            pass
        except discord.HTTPException:
            s["redraw"] = True
            save()
            return
        s.pop("redraw", None)


def final_card(g, s):
    e = (
        app.build_scrim_cancel_embed(g, s, s["reason"])
        if s["status"] == "canceled"
        else app.build_scrim_finish_embed(g, s)
    )
    e.title = f"{e.title[:200]} #{s['id']:03d}"
    if s["creator"] != s["owner_id"]:
        e.add_field(name="최초 개설자", value=f"<@{s['creator']}>")
    if s["status"] == "finished":
        e.add_field(name="최종 개설자", value=f"<@{s['owner_id']}>")
    if s.get("began"):
        mins = max(0, (s["ended"] - s["began"]) // 60)
        e.add_field(name="시작", value=f"<t:{s['began']}:F>")
        e.add_field(name="진행 시간", value=f"{mins//60}시간 {mins%60}분")
    e.add_field(name="종료", value=f"<t:{s['ended']}:F>")
    e.add_field(
        name="최종 인원",
        value=f"참가 {len(s['players'])}명 · 대기 {len(s['waitlist'])}명 · 관전 {len(s['spectators'])}명",
        inline=False,
    )
    e.set_footer(text=s["reason"])
    return e


# 한 서버의 고정 음성방은 한 내전만 관리한다. 진행 중인 내전 우선.
def controller(g):
    return min(
        active(g),
        key=lambda s: (is_open(s), s.get("began") or s["created"], s["id"]),
        default=None,
    )


def config_voice(g, s):
    if not s:
        return None
    return (
        key(s),
        s["owner_id"],
        sorted(s["locks"]),
        s["denied"],
        sorted(s["blocked"]),
        sorted(ids(s)) if s["locks"] else [],
    )


def voice_dirty(g):
    cfg(g)["voice_pending"] = True


def plan(g, channel, s, history):
    """권한마다 변경 전 값과 마지막 적용값만 추적하고 외부에서 수정한 값은 유지한다."""
    if not s and not history:
        return {}, {}, False
    raw = channel.overwrites
    targets = {str(t.id): t for t in raw}
    rules = {str(t.id): p for t, p in raw.items()}

    def signature():
        return {u: tuple(x.value for x in p.pair()) for u, p in rules.items()}

    original = signature()
    exempt = set()
    for uid, fields in history.items():
        if uid not in rules:
            continue
        for name, (base, applied) in fields.items():
            if name == "_empty":
                continue
            if getattr(rules[uid], name) == applied:
                setattr(rules[uid], name, base)
            elif getattr(rules[uid], name) != base:
                exempt.add((uid, name))
    changes = {}

    def grant(t, field, value):
        uid = str(t.id)
        if (uid, field) in exempt:
            return
        targets.setdefault(uid, t)
        perm = rules.setdefault(uid, discord.PermissionOverwrite())
        base = getattr(perm, field)
        if base == value:
            return
        if history.get(uid, {}).get("_empty") or (
            uid not in history and original.get(uid) == (0, 0)
        ):
            changes.setdefault(uid, {})["_empty"] = [True, True]
        changes.setdefault(uid, {})[field] = [base, value]
        setattr(perm, field, value)

    if s:
        users = set(ids(s)) | {s["owner_id"]} | set(app.store.guild(g.id)["admins"])
        blocks = set(s["blocked"]) | set(s["denied"].get(str(channel.id), []))
        blocks.difference_update(
            [s["owner_id"], g.owner_id, *app.store.guild(g.id)["admins"]]
        )
        host = g.get_member(s["owner_id"])
        if channel.id in s["locks"]:
            # 기존 개별 접속 금지는 유지. 다른 역할/멤버의 명시적 허용도 잠시 해제한다.
            for uid, p in list(rules.items()):
                if (
                    int(uid) != g.id
                    and int(uid) not in users | blocks
                    and p.connect is True
                ):
                    grant(targets[uid], "connect", False)
            grant(g.default_role, "connect", False)
            for uid in users - blocks:
                m = g.get_member(uid)
                if (
                    m
                    and rules.get(str(uid), discord.PermissionOverwrite()).connect
                    is not False
                ):
                    grant(m, "connect", True)
        for uid in blocks:
            m = g.get_member(uid)
            if m and not m.guild_permissions.administrator:
                grant(m, "connect", False)
        if (
            host
            and not host.guild_permissions.administrator
            and rules.get(str(host.id), discord.PermissionOverwrite()).move_members
            is not False
        ):
            grant(host, "move_members", True)
    for uid in list(rules):
        if rules[uid].is_empty() and (
            uid not in original or (uid in history and "_empty" not in history[uid])
        ):
            rules.pop(uid)
    return (
        {targets[uid]: p for uid, p in rules.items()},
        changes,
        signature() != original,
    )


async def restore_channel(g, cid, s):
    journals = cfg(g).setdefault("voice_journal", {})
    c = str(cid)
    try:
        channel = await g.fetch_channel(cid)
    except discord.NotFound:
        journals.pop(c, None)
        save()
        return
    if not isinstance(channel, discord.VoiceChannel) or channel.guild.id != g.id:
        raise ValueError("내전 음성 채널 오류")
    if channel.category_id != CATEGORY:
        s = None
    old = journals.get(c, {})
    update, new, changed = plan(g, channel, s, old)
    if changed:
        # API 응답 전에 종료되어도 이전 작업과 새 작업 모두 복원 가능하도록 기록.
        merged = {u: dict(f) for u, f in old.items()}
        for u, f in new.items():
            merged.setdefault(u, {}).update(f)
        journals[c] = merged
        save()
        await channel.edit(
            overwrites=update, reason="내전 관리 권한 및 임시 접속 설정 동기화"
        )
    if new:
        journals[c] = new
    else:
        journals.pop(c, None)
    save()


voice_tasks = {}


async def sync_voice(g):
    from copy import deepcopy

    c = cfg(g)
    while c.get("voice_pending") and app.bot.is_ready():
        s = deepcopy(controller(g))
        before = deepcopy(config_voice(g, s))
        wanted = set(rooms(g)) if s else set()
        channels = wanted | {int(k) for k in c.get("voice_journal", {})}
        results = await asyncio.gather(
            *(restore_channel(g, ch, s if ch in wanted else None) for ch in channels),
            return_exceptions=True,
        )
        failure = next((r for r in results if isinstance(r, BaseException)), None)
        if failure:
            LOG.error("내전 음성 권한 재시도 예정 %r", failure)
            if not c.get("voice_retry"):
                await app.send_guild_log(
                    g,
                    "내전 음성 권한 복구 필요",
                    discord.Color.red(),
                    [("상태", "일부 권한 변경 실패 · 30초 후 재시도", False)],
                )
            c["voice_retry"] = now() + 30
            save()
            return
        c.pop("voice_retry", None)
        if before == config_voice(g, controller(g)) and (
            not s or wanted == set(rooms(g))
        ):
            c["voice_pending"] = False
        save()


def kick_voice(g):
    if (
        cfg(g).get("voice_pending")
        and now() >= cfg(g).get("voice_retry", 0)
        and (g.id not in voice_tasks or voice_tasks[g.id].done())
    ):
        voice_tasks[g.id] = asyncio.create_task(sync_voice(g))


def changed(g, s):
    s["redraw"] = True
    voice_dirty(g)
    save()
    kick_voice(g)


async def member_change(g, u, left):
    async with LOCK[g.id]:
        for s in active(g):
            if not left:
                if (
                    u in ids(s)
                    or u in s["blocked"]
                    or u == s["owner_id"]
                    or any(u in users for users in s["denied"].values())
                ):
                    voice_dirty(g)
                    save()
                    kick_voice(g)
                continue
            if u == s["owner_id"]:
                await audit(
                    g,
                    s,
                    None,
                    "개설자 서버 탈퇴",
                    "관리자 패널에서 개설자를 변경하거나 종료하세요.",
                )
            if group(s, u):
                was_player = u in s["players"]
                put(s, u, None)
                if was_player:
                    app.promote_waitlist_if_possible(s)
                await after_roster(g, s, None, f"<@{u}> 서버 탈퇴")


def managed(g, s):
    check(
        controller(g) is s,
        "다른 내전이 음성방을 사용 중입니다. 해당 내전 종료 후 이용할 수 있어요.",
    )


async def clear(g, s, field):
    p = s.pop(field, None)
    if p:
        save()
        await remove_notice(g, s, p.get("mid"))


async def start(g, s, actor, manual=False):
    check(is_open(s) and s["players"], "참가자가 있어야 시작할 수 있어요.")
    if not manual:
        check(app.scrim_has_required_players(s))
    s.update(
        status="started",
        started_at=app.utc_now_iso(),
        began=now(),
        started_by=actor,
        due=now() + numbers(g)["hours"] * 3600,
        extensions=0,
        manual=manual,
    )
    changed(g, s)
    await clear(g, s, "prompt")
    await announce(g, s, "시작", "", ids(s), e=app.build_scrim_start_embed(g, s))
    await audit(g, s, actor, "시작", f"참가 {len(s['players'])}명")
    await refresh(g, s)


async def cleanup(g, s):
    s["retry"] = now() + 45
    if not s.get("final_message_id") and g.get_channel(s["channel_id"]):
        await announce(
            g,
            s,
            "종료",
            "",
            ids(s) if s["status"] == "canceled" else (),
            final=True,
            e=final_card(g, s),
        )
    for mid in list(s.get("extras", {})):
        await remove_notice(g, s, int(mid))
    if s.get("redraw"):
        if g.get_channel(s["channel_id"]):
            await refresh(g, s)
        else:
            s.pop("redraw", None)
    s["cleanup"] = bool(s.get("extras") or s.get("redraw"))
    s["retry"] = now() + 45
    save()


async def end(g, s, actor, reason):
    check(s["status"] in ACTIVE)
    canceled = is_open(s)
    field = "canceled" if canceled else "finished"
    s.update(
        status=field,
        ended=now(),
        reason=reason,
        cleanup=True,
        locked=False,
        locks=[],
        denied={},
        blocked=[],
    )
    s[field + "_at"] = app.utc_now_iso()
    s[field + "_by"] = actor
    if canceled:
        s["cancel_reason"] = reason
    s.pop("transfer", None)
    s.pop("prompt", None)
    changed(g, s)
    await audit(g, s, actor, "취소" if canceled else "종료", reason)
    await cleanup(g, s)


async def after_roster(g, s, actor, description, access_changed=False):
    # 명단과 음성 접근 정책이 연결된 경우에만 권한을 다시 계산한다.
    if s["locks"] or access_changed or actor is None:
        changed(g, s)
    else:
        s["redraw"] = True
        save()
    await audit(g, s, actor, "인원 변경", description)
    if s.get("transfer") and s["transfer"]["target"] not in s["players"]:
        await clear(g, s, "transfer")
    if (
        is_open(s)
        and app.scrim_has_required_players(s)
        and (
            s["start_mode"] == "when_full" or s.get("prompt", {}).get("kind") == "short"
        )
    ):
        await start(g, s, actor)
    else:
        await refresh(g, s)


async def ask(g, s, kind):
    lim = numbers(g)
    until = now() + lim["answer"] * 60
    if kind == "short":
        text = f"현재 {len(s['players'])}/{s['required_players']}명입니다. 시간을 연장하거나 현재 인원으로 시작할 수 있어요."
        title = "모집 인원 부족"
    else:
        mins = (now() - (s.get("began") or s["created"])) // 60
        title = "모집 유지 확인" if is_open(s) else "내전 진행 여부 확인"
        text = f"경과 {mins//60}시간 {mins%60}분 · 연장 {s['extensions']}회\n계속하려면 {lim['extra']}시간 연장을 선택해 주세요."
    text += f"\n\n**{lim['answer']}분 이내에 응답하지 않으면 자동으로 {'취소' if is_open(s) else '종료'}됩니다.**\n{ts(until)}"
    try:
        mid = await announce(g, s, title, text, [s["owner_id"]], prompt_view(kind, lim))
    except (discord.Forbidden, discord.NotFound, Reject):
        # 채널 삭제 또는 전송 권한 상실 시 권한 방치를 피하고 관리자에게 알린다.
        await audit(
            g, s, None, "확인 안내 발송 실패", "관리 패널 응답 기한 " + ts(until)
        )
        mid = None
    s["prompt"] = dict(kind=kind, mid=mid, until=until, extra=lim["extra"])
    save()
    await refresh(g, s)


async def tick(g, s):
    t = now()
    if s.get("cleanup"):
        if t >= s.get("retry", 0):
            await cleanup(g, s)
        return
    if s["status"] not in ACTIVE:
        return
    if s.get("transfer") and expired(s["transfer"]):
        await clear(g, s, "transfer")
    if s.get("redraw"):
        await refresh(g, s)
        save()
    p = s.get("prompt")
    if p:
        if expired(p):
            await end(
                g,
                s,
                None,
                (
                    "인원 부족 안내 미응답으로 자동 취소"
                    if p["kind"] == "short"
                    else "유지 확인 미응답으로 자동 처리"
                ),
            )
        return
    if app.should_start_scrim_now(s):
        await start(g, s, None)
        return
    if is_open(s) and s.get("start_ts"):
        start_ts = s["start_ts"]
        if start_ts <= t:
            promoted = app.promote_waitlist_until_required(s)
            s["start_promoted_user_ids"] = promoted
            if promoted:
                changed(g, s)
            if app.scrim_has_required_players(s):
                await start(g, s, None)
            else:
                await ask(g, s, "short")
        elif (
            not s["reminder_sent"] and start_ts - t <= cfg(g)["pre_notice_minutes"] * 60
        ):
            await announce(
                g, s, "시작 전 알림", "", ids(s), e=app.build_scrim_reminder_embed(g, s)
            )
            s["reminder_sent"] = True
            save()
    elif t >= s["due"]:
        await ask(g, s, "long")


@tasks.loop(seconds=4)
async def clock():
    if not app.bot.is_ready():
        return
    for g in app.bot.guilds:
        try:
            kick_voice(g)
            for s in list(sessions(g)):
                if s.get("cleanup") or s["status"] in ACTIVE:
                    async with LOCK[g.id]:
                        try:
                            await tick(g, s)
                        except Exception:
                            LOG.exception("내전 #%s 예약 처리 오류", s["id"])
        except Exception:
            LOG.exception("내전 예약 확인 오류")


def boot():
    for g in app.bot.guilds:
        for s in active(g):
            # 구 버전 모집글이 배포 직전에 생긴 경우에도 같은 버튼으로 이어간다.
            if "creator" not in s:
                created = int(datetime.fromisoformat(s["created_at"]).timestamp())
                began = (
                    int(datetime.fromisoformat(s["started_at"]).timestamp())
                    if s.get("started_at")
                    else None
                )
                s.update(
                    creator=s["owner_id"],
                    created=created,
                    began=began,
                    extensions=0,
                    locks=[],
                    denied={},
                    blocked=[],
                    locked=False,
                    due=(began or created) + numbers(g)["hours"] * 3600,
                    extras={
                        str(m): s["channel_id"] for m in s.get("linked_message_ids", [])
                    },
                )
            s["redraw"] = True
        if active(g) or cfg(g).get("voice_journal"):
            voice_dirty(g)
            save()
    if not clock.is_running():
        clock.start()


async def answer(i, choice):
    await defer(i)
    g = i.guild
    async with LOCK[g.id]:
        transfer = choice in ("accept", "decline")
        field = "transfer" if transfer else "prompt"
        s = next(
            (x for x in active(g) if x.get(field, {}).get("mid") == i.message.id), None
        )
        check(s)
        p = s[field]
        check(not expired(p), "응답 기한이 지났습니다.")
        if transfer:
            check(i.user.id == p["target"], "위임 대상자만 응답할 수 있어요.")
            if choice == "accept":
                check(i.user.id in s["players"])
                await assign(g, s, i.user, i.user.id)
                return await reply(i, "개설자 권한을 인계받았습니다.")
            await clear(g, s, field)
            return await reply(i, "위임 요청을 거절했습니다.")
        check(owner(i, s))
        await decision(i, s, choice)


async def decision(i, s, choice):
    g = i.guild
    p = s.get("prompt")
    check(not expired(p))
    if choice == "end":
        await end(g, s, i.user.id, "개설자 또는 관리자 요청")
        return await reply(i, "처리했습니다.")
    if choice == "start":
        check(p["kind"] == "short")
        await start(g, s, i.user.id, True)
        return await reply(i, "현재 인원으로 시작했습니다.")
    if p["kind"] == "short":
        check(choice in (5, 10, 15))
        s["start_ts"] = now() + choice * 60
        s["time_text"] = time_desc(s["start_mode"], s["start_ts"])
        s["reminder_sent"] = True
        text = f"{choice}분 연장 · {ts(s['start_ts'])}"
    else:
        check(choice == "extend")
        s["extensions"] += 1
        s["due"] = now() + p["extra"] * 3600
        text = f"{p['extra']}시간 연장 · 다음 확인 {ts(s['due'])}"
    await clear(g, s, "prompt")
    await refresh(g, s)
    await audit(g, s, i.user.id, "연장", text)
    if p["kind"] == "short":
        await announce(g, s, "모집 연장", text, ids(s))
    await reply(i, text)


def prompt_view(kind, lim=DEFAULTS):
    v = Controls(True)
    choices = {
        "transfer": [("수락", "accept"), ("거절", "decline")],
        "short": [
            ("5분 연장", 5),
            ("10분 연장", 10),
            ("15분 연장", 15),
            ("현재 인원으로 시작", "start"),
            ("취소하기", "end"),
        ],
        "long": [(f"{lim['extra']}시간 연장", "extend"), ("끝내기", "end")],
    }[kind]
    for label, action in choices:
        v.button(
            label,
            partial(answer, choice=action),
            RED if action in ("end", "decline") else PRIMARY,
            cid=f"scrim2:{kind}:{action}",
        )
    return v


async def assign(g, s, m, actor):
    previous = s["owner_id"]
    s.update(owner_id=m.id, owner_name=str(m))
    for blocked in s["denied"].values():
        if m.id in blocked:
            blocked.remove(m.id)
    changed(g, s)
    await clear(g, s, "transfer")
    await refresh(g, s)
    if s.get("prompt", {}).get("mid"):
        await announce(
            g,
            s,
            "개설자 변경",
            f"응답 요청을 확인해 주세요. <t:{s['prompt']['until']}:R> 만료\nhttps://discord.com/channels/{g.id}/{s['channel_id']}/{s['prompt']['mid']}",
            [m.id],
        )
    await audit(g, s, actor, "개설자 변경", f"<@{previous}> → {m.mention}")


def parse_input(mode, date, clock_text, reference=None):
    ref = reference or datetime.now(app.KST)
    if not clock_text.strip() and mode == "when_full":
        return 0, False
    m = re.fullmatch(r"([01]?\d|2[0-3])(?:\s*:\s*|\s+)?([0-5]\d)", clock_text.strip())
    if not m:
        raise ValueError(
            "시간은 21:30, 21 30, 2130처럼 입력하세요. 자정은 00:00입니다."
        )
    h, minute = map(int, m.groups())
    if not re.fullmatch(r"오늘|내일|모레|\d{4}-\d{1,2}-\d{1,2}", date.strip()):
        raise ValueError("날짜는 오늘, 내일, 모레 또는 YYYY-MM-DD로 입력해 주세요.")
    y, mo, d = app.parse_scrim_date(date)
    target = datetime(y, mo, d, h, minute, tzinfo=app.KST)
    roll = target.date() == ref.date() and h == minute == 0
    if roll:
        target += timedelta(days=1)
    if target <= ref:
        raise ValueError("미래 시각을 입력해 주세요. 새벽 시간은 날짜도 확인해 주세요.")
    return int(target.timestamp()), roll


def check_delay(i):
    if not admin(i):
        until = cfg(i.guild).get("cooldowns", {}).get(str(i.user.id), 0)
        check(
            until <= now(),
            f"개설 쿨타임이 남아 있어요. <t:{until}:R> 다시 열 수 있습니다.",
        )


async def mode_menu(i, s=None):
    if s:
        check(owner(i, s) and is_open(s))
    else:
        check_delay(i)

    async def full(j):
        await j.response.send_modal(Details(j, "when_full", s=s))

    async def dates(j, page=0):
        v = Controls()

        async def selected(k, day):
            await k.response.send_modal(Details(k, "scheduled", s=s, date=day))

        v.select(
            "예약 날짜 선택",
            [(o.label, o.value) for o in app.build_scrim_date_options(page)],
            selected,
        )
        if page:
            v.button("이전 날짜", partial(dates, page=page - 1))
        v.button("다음 날짜", partial(dates, page=page + 1)).button(
            "뒤로", partial(mode_menu, s=s)
        )
        await reply(j, "**예약 날짜 선택** · 한국 시간", v, edit=True)

    v = (
        Controls()
        .button("모이면 바로 시작", full, OK)
        .button("예약 시간에 시작", dates, PRIMARY)
        .button("취소", dismiss)
    )
    await reply(
        i,
        "**내전 시작 방식 선택**\n모바시는 마감 시간을 비워 둘 수 있어요. 예약은 날짜와 시간을 선택합니다.",
        v,
        edit=True,
    )


class Modal(discord.ui.Modal):
    def field(self, label, default="", hint=None, n=40, required=True):
        f = discord.ui.TextInput(
            label=label,
            default=str(default),
            placeholder=hint,
            max_length=n,
            required=required,
        )
        self.add_item(f)
        return f

    async def on_error(self, i, error):
        if isinstance(error, Reject):
            if i.response.is_done():
                await i.edit_original_response(
                    content=str(error), view=None, embed=None
                )
            else:
                await reply(i, str(error))
        else:
            await report(i)


class Details(Modal):
    def __init__(self, i, mode, s=None, date=None, values=None):
        super().__init__(
            title="모이면 바로 시작" if mode == "when_full" else "예약 내전",
            timeout=600,
        )
        self.mode, self.s = mode, s
        self.rev = s.get("rev", 0) if s else None
        c = cfg(i.guild)
        old = s or {}
        t = old.get("start_ts") if old.get("start_mode") == mode else None
        dt = datetime.fromtimestamp(t, app.KST) if t else None
        self.default = old.get("required_players", app.get_scrim_required_players(c))
        values = values or [
            date or (dt.date().isoformat() if dt else "오늘"),
            dt.strftime("%H:%M") if dt else "",
            str(self.default),
            old.get("duration_text", ""),
        ]
        self.day = self.field(
            "날짜 (한국 시간)", values[0], "오늘 / 내일 / YYYY-MM-DD", 12
        )
        self.hour = self.field(
            "모집 마감 시각 (비우면 제한 없음)" if mode == "when_full" else "시작 시각",
            values[1],
            "21:30 / 21 30 / 2130",
            10,
            mode != "when_full",
        )
        self.num = (
            self.field("모집 인원 (1~10)", values[2], "10 / 8 / 6", 2)
            if c.get("allow_user_required_players") or admin(i)
            else None
        )
        self.duration = self.field(
            "진행 방식 / 예상 시간", values[3], "5:5 · 약 2시간", 200
        )

    async def on_submit(self, i):
        s, mode = self.s, self.mode
        if s:
            check(owner(i, s) and is_open(s))
        else:
            check_delay(i)
        c = cfg(i.guild)
        vals = [
            self.day.value,
            self.hour.value,
            self.num.value if self.num is not None else str(self.default),
            self.duration.value.strip(),
        ]

        async def retry(j):
            await j.response.send_modal(Details(j, mode, s, values=vals))

        v = (
            Controls()
            .button("내용 수정", retry)
            .button("방식 변경", partial(mode_menu, s=s))
            .button("취소", dismiss)
        )
        try:
            stamp, roll = parse_input(mode, *vals[:2])
            n = app.parse_required_players_text(vals[2], self.default)
            if not vals[3]:
                raise ValueError("진행 방식을 입력해 주세요.")
            if s and n < len(s["players"]):
                raise ValueError(
                    "현재 참가 인원보다 적게 설정할 수 없습니다. 먼저 명단을 조정하세요."
                )
        except ValueError as exc:
            return await reply(i, str(exc), v, edit=True)
        d = dict(
            start_ts=stamp,
            start_mode=mode,
            time_text=time_desc(mode, stamp),
            duration_text=vals[3],
            required_players=n,
        )
        info = (
            "**다음 날 자정으로 설정합니다.** 날짜를 확인해 주세요.\n" if roll else ""
        )
        info += ("모바시 · 마감 " if mode == "when_full" else "예약 시작 ") + (
            ts(stamp) if stamp else "없음"
        )
        info += f"\n모집 **{n}명** · {vals[3]}"
        if s:
            info += "\n\n등록자에게 변경 알림이 전송됩니다."
            if mode == "when_full" and n == len(s["players"]):
                info += "\n**현재 인원이 충족돼 확정 즉시 시작됩니다.**"
        else:
            role = i.guild.get_role(c.get("alert_role_id") or 0)
            rules = c.get("rules_channel_id")
            info += f"\n\n**개설 전 주의사항**\n진행이 어려우면 개설자를 위임하고, 끝나면 종료해 주세요. 관리 권한 남용과 부당한 참가 배제는 금지됩니다.\n{str(c.get('creator_notice',''))[:1200]}\n"
            info += (f"<#{rules}>" if rules else "내전 규칙") + " 확인 필수"
            if role:
                info += f" · 게시 시 {role.mention} 알림"
            if not admin(i):
                info += (
                    f"\n공지 게시 성공 후 재개설 제한 {c['create_cooldown_seconds']}초"
                )

        async def commit(j):
            await defer(j)
            async with LOCK[j.guild_id]:
                check(not v.is_finished(), "이미 처리된 요청입니다.")
                check(
                    not stamp or stamp > now(),
                    "입력한 시간이 지났습니다. 다시 설정해 주세요.",
                )
                if not (admin(j) or c.get("allow_user_required_players")):
                    check(
                        n
                        == (
                            s["required_players"]
                            if s
                            else app.get_scrim_required_players(c)
                        ),
                        "인원 설정 권한이 변경됐어요.",
                    )
                if s:
                    check(owner(j, s) and is_open(s) and self.rev == s.get("rev", 0))
                    check(
                        n >= len(s["players"]),
                        "모집 인원이 바뀌었습니다. 다시 확인해 주세요.",
                    )
                    v.stop()
                    if s["start_ts"] and not stamp:
                        s["due"] = now() + numbers(j.guild)["hours"] * 3600
                    s.update(d, rev=self.rev + 1, reminder_sent=False)
                    await clear(j.guild, s, "prompt")
                    changed(j.guild, s)
                    await announce(
                        j.guild, s, "모집 변경", info.split("\n\n")[0], ids(s)
                    )
                    await audit(j.guild, s, j.user.id, "모집 변경", info)
                    if app.should_start_scrim_now(s):
                        await start(j.guild, s, j.user.id)
                    else:
                        await refresh(j.guild, s)
                    await reply(j, "모집 내용을 수정했습니다.")
                else:
                    check_delay(j)
                    await publish(j, d, v)

        if self.num is not None:

            async def preset(j, size):
                await j.response.send_modal(
                    Details(j, mode, s, values=[vals[0], vals[1], size, vals[3]])
                )

            for size in (10, 8, 6):
                if size != n and (not s or len(s["players"]) <= size):
                    v.button(
                        f"{size//2}:{size//2}로 수정",
                        partial(preset, size=str(size)),
                        row=1,
                    )
        v.button("변경 확정" if s else "동의하고 개설", commit, OK, row=0)
        await reply(
            i,
            None,
            v,
            embed("모집 정보 변경 확인" if s else "내전 개설 확인", info),
            edit=True,
        )


async def publish(i, d, v):
    g, u = i.guild, i.user.id
    c = cfg(g)
    ch = g.get_channel(c.get("announce_channel_id") or 0)
    check(ch, "관리자에게 모집 공지 채널 설정을 요청하세요.")
    role = g.get_role(c.get("alert_role_id") or 0)
    s = dict(
        d,
        id=c["next_id"],
        owner_id=u,
        creator=u,
        owner_name=str(i.user),
        channel_id=ch.id,
        players=[u],
        spectators=[],
        waitlist=[],
        status="open",
        reminder_sent=False,
        locked=False,
        blocked=[],
        locks=[],
        denied={},
        extras={},
        created=now(),
        created_at=app.utc_now_iso(),
        due=now() + numbers(g)["hours"] * 3600,
        extensions=0,
    )
    try:
        msg = await ch.send(
            content=role.mention if role else None,
            embed=card(g, s),
            view=public(),
            allowed_mentions=discord.AllowedMentions(
                roles=[role] if role else False,
                users=False,
                everyone=False,
                replied_user=False,
            ),
        )
    except discord.HTTPException:
        return await reply(
            i, "모집 공지 전송에 실패했습니다. 개설 쿨타임은 적용되지 않았습니다."
        )
    v.stop()
    s["message_id"] = msg.id
    c["active_scrims"][str(msg.id)] = s
    c["next_id"] += 1
    c["cooldowns"] = {k: t for k, t in c.get("cooldowns", {}).items() if t > now()}
    if not admin(i):
        c["cooldowns"][str(u)] = now() + c["create_cooldown_seconds"]
    voice_dirty(g)
    save()
    kick_voice(g)
    await reply(
        i,
        f"[내전 모집 공지]({msg.jump_url})를 게시했습니다. 공지의 **내전 관리**에서 진행하세요.",
    )
    await audit(
        g,
        s,
        u,
        "모집 개설",
        f"{s['time_text']} · {s['required_players']}명 · {s['duration_text']}",
    )
    if app.should_start_scrim_now(s):
        await start(g, s, u)


async def join(i, k):
    await defer(i)
    g, u = i.guild, i.user.id
    async with LOCK[g.id]:
        s = app.get_scrim_entry(g.id, i.message.id)
        check(s and s["status"] in ACTIVE)
        old = group(s, u)
        if k == "manage":
            check(owner(i, s), "개설자 또는 관리자만 사용할 수 있어요.")
            return await panel(i, s)
        if k is None and u == s["owner_id"]:
            return await reply(
                i,
                "개설자는 권한을 위임한 뒤 나가거나 내전 전체를 종료해 주세요.",
                Controls()
                .button("개설자 위임", partial(people, s=s, transfer=True))
                .button(
                    "전체 취소" if is_open(s) else "내전 종료",
                    partial(confirm_end, s=s),
                    RED,
                ),
            )
        if k:
            check(u not in s["blocked"], "이번 내전에 참여할 수 없습니다.")
            check(not s["locked"], "모집이 잠겨 있어요. 참여 취소는 가능합니다.")
            if (
                k == "players"
                and old != "players"
                and app.scrim_has_required_players(s)
            ):
                k = "waitlist"
        check(k != old, "이미 같은 상태입니다. 순번은 유지됩니다.")
        put(s, u, k)
        promoted = (
            app.promote_waitlist_if_possible(s)
            if old == "players" and (k != "waitlist" or len(s["waitlist"]) > 1)
            else None
        )
        result = GROUPS[k] + " 등록" if k else "참여 취소"
        if k == "waitlist":
            result += f" · 대기 {s[k].index(u)+1}번째"
        await after_roster(
            g, s, u, result + (f" · <@{promoted}> 자동 승격" if promoted else "")
        )
        await reply(i, result)


def public():
    v = Controls(True)
    for k, tag in zip(GROUPS, ("player", "waitlist", "spectator")):
        v.button(
            GROUPS[k] + "로 참여",
            partial(join, k=k),
            OK if k == "players" else discord.ButtonStyle.secondary,
            row=0,
            cid="mention_proxy_scrim:join_" + tag,
        )
    v.button(
        "참여 취소", partial(join, k=None), RED, row=1, cid="mention_proxy_scrim:leave"
    )
    v.button(
        "⚙️ 내전 관리 (개설자 전용)",
        partial(join, k="manage"),
        PRIMARY,
        row=1,
        cid="mention_proxy_scrim:manage",
    )
    return v


def guard(i, s):
    check(
        i.guild
        and owner(i, s)
        and s["status"] in ACTIVE
        and app.get_scrim_entry(i.guild_id, key(s)) is s
    )


def guarded(s, fn, *args):
    async def click(i):
        await defer(i)
        async with LOCK[i.guild_id]:
            guard(i, s)
            await fn(i, s, *args)

    return click


async def panel(i, s):
    guard(i, s)
    g = i.guild
    text = f"👑 <@{s['owner_id']}> · {'모집 중' if is_open(s) else '진행 중'}\n참가 {len(s['players'])}/{s['required_players']} · 대기 {len(s['waitlist'])} · 관전 {len(s['spectators'])}\n"
    text += (
        "음성방 관리 가능" if controller(g) is s else "음성방은 다른 내전에서 사용 중"
    )
    if s.get("began"):
        text += f"\n시작 <t:{s['began']}:R>"
    if s.get("transfer"):
        text += f"\n<@{s['transfer']['target']}> 위임 응답 대기 · <t:{s['transfer']['until']}:R>"
    v = Controls()
    if s.get("prompt"):
        p = s["prompt"]
        text += f"\n응답 마감 {ts(p['until'])}"

        async def respond(j, target, mid, choice):
            check(target.get("prompt", {}).get("mid") == mid)
            await decision(j, target, choice)

        if p["kind"] == "long":
            v.button(
                f"{p['extra']}시간 연장", guarded(s, respond, p["mid"], "extend"), OK
            )
        else:
            for n in (5, 10, 15):
                v.button(f"{n}분 연장", guarded(s, respond, p["mid"], n), OK)
    elif is_open(s) and s["start_ts"]:
        text += "\n예약 / 마감 " + ts(s["start_ts"])
    else:
        text += "\n다음 연장 확인 " + ts(s["due"])
    v.button("인원 관리", partial(people, s=s), PRIMARY).button(
        "음성방 관리", partial(voice, s=s), PRIMARY
    )
    if is_open(s):
        v.button("모집 정보 수정", partial(mode_menu, s=s))
    v.button("개설자 위임", partial(people, s=s, transfer=True))
    if s.get("transfer"):
        v.button("위임 요청 취소", guarded(s, revoke, s["transfer"]["mid"]))
    v.button(
        "모집 잠금 해제" if s["locked"] else "모집 잠금",
        guarded(s, lock_recruit, not s["locked"]),
    )
    v.button("새로고침", partial(panel, s=s))
    if is_open(s):
        v.button("내전 시작", partial(start_check, s=s), OK)
    v.button("내전 취소" if is_open(s) else "내전 종료", partial(confirm_end, s=s), RED)
    await reply(i, None, v, embed(event(g, s) + " 관리", text), edit=True)


async def revoke(i, s, mid):
    check(s.get("transfer", {}).get("mid") == mid)
    await clear(i.guild, s, "transfer")
    await panel(i, s)


async def lock_recruit(i, s, state):
    s["locked"] = state
    save()
    await refresh(i.guild, s)
    await audit(i.guild, s, i.user.id, "모집 잠금" if state else "모집 재개")
    await panel(i, s)


async def start_check(i, s):
    guard(i, s)

    async def begin(j, target, players):
        check(
            target["players"] == players, "참가자가 변경됐습니다. 다시 확인해 주세요."
        )
        await start(j.guild, target, j.user.id, True)
        await panel(j, target)

    await reply(
        i,
        f"현재 참가자 {len(s['players'])}명으로 시작할까요?",
        confirm(guarded(s, begin, s["players"][:]), "시작 확정"),
        edit=True,
    )


async def confirm_end(i, s):
    guard(i, s)

    async def finish(j, target, state):
        check(target["status"] == state)
        await end(j.guild, target, j.user.id, "개설자 또는 관리자에 의한 " + label)
        await reply(
            j, f"{label} 완료 · 임시 권한은 복구되며 음성방의 사람은 이동하지 않습니다."
        )

    label = "내전 취소" if is_open(s) else "내전 종료"
    await reply(
        i,
        f"**{label}**를 확정할까요? 모집 공지와 최종 안내만 남고 임시 권한이 해제됩니다.",
        confirm(guarded(s, finish, s["status"]), label + " 확정"),
        edit=True,
    )


def pages(v, items, page, cb, render):
    start = page * 25
    if items[start : start + 25]:
        v.select("대상 선택", items[start : start + 25], cb)
    if page:
        v.button("이전", partial(render, page=page - 1))
    if len(items) > start + 25:
        v.button("다음", partial(render, page=page + 1))


async def people(i, s, transfer=False, page=0):
    guard(i, s)
    g = i.guild
    v = Controls()
    choices = [
        (f"{GROUPS[k]} · {member_name(g,u)}", u)
        for k in GROUPS
        for u in s[k]
        if u != s["owner_id"] and (not transfer or k == "players")
    ]
    if not transfer:
        choices.extend((f"차단 · {member_name(g,u)}", u) for u in s["blocked"])

    async def pick(j, value):
        guard(j, s)
        uid = int(value)
        actions = Controls()
        if transfer:
            actions.button("위임 요청", guarded(s, delegate, uid, False), PRIMARY)
            if admin(j):
                actions.button("관리자 강제 위임", guarded(s, delegate, uid, True), RED)
        elif uid in s["blocked"]:
            actions.button("차단 해제", guarded(s, roster, uid, "unblock", ""), OK)
        else:
            for k, label in GROUPS.items():
                if uid not in s[k]:
                    actions.button(label + "로 변경", guarded(s, roster, uid, k, ""))
            for k, label in [("kick", "명단 제외"), ("block", "이번 내전 차단")]:

                async def reason(j, k=k, label=label):
                    guard(j, s)
                    await j.response.send_modal(Reason(s, uid, k, label))

                actions.button(label, reason, RED)
        actions.button("뒤로", partial(people, s=s, transfer=transfer))
        await reply(
            j,
            f"<@{uid}> · {GROUPS.get(group(s,uid),'차단')}\n"
            + (
                "수락하면 관리 권한이 이전됩니다."
                if transfer
                else "명단 제외는 재신청 가능 · 차단은 이번 내전 종료까지 적용"
            ),
            actions,
            edit=True,
        )

    pages(v, choices, page, pick, partial(people, s=s, transfer=transfer))
    v.button("뒤로", partial(panel, s=s))
    text = (
        f"위임 대상 선택 · 수락 기한 {numbers(g)['accept']}분"
        if transfer
        else f"참가·대기·관전 및 차단 관리 · 차단 {len(s['blocked'])}명"
    )
    await reply(
        i, text + ("" if choices else "\n선택 가능한 유저가 없습니다."), v, edit=True
    )


async def delegate(i, s, u, force):
    g = i.guild
    check(u in s["players"] and u != s["owner_id"])
    m = g.get_member(u)
    check(m and not m.bot, "서버에 있는 참가자만 위임할 수 있어요.")
    if force:
        check(admin(i))
        await assign(g, s, m, i.user.id)
        return await reply(i, "개설자를 변경했습니다.")
    check(not s.get("transfer"), "기존 위임 요청을 먼저 취소해 주세요.")
    period = numbers(g)["accept"]
    until = now() + period * 60
    text = f"<@{s['owner_id']}> 님이 개설자 권한을 위임하려 합니다. 수락하면 인원과 음성방 관리 권한이 이전됩니다.\n\n**{period}분 이내에 수락해 주세요.** 미응답 시 요청이 취소됩니다.\n{ts(until)}"
    mid = await announce(
        g,
        s,
        "개설자 위임 요청",
        text,
        [u],
        prompt_view("transfer"),
        cfg(g).get("chat_id", CHAT),
    )
    s["transfer"] = dict(target=u, until=until, mid=mid)
    save()
    await audit(g, s, i.user.id, "위임 요청", m.mention)
    await reply(i, f"내전챗으로 위임 요청을 보냈습니다. {period}분간 유효합니다.")


class Reason(Modal):
    def __init__(self, s, u, k, label, room=None):
        super().__init__(title=label, timeout=300)
        self.args = (s, u, k, room)
        self.reason = self.field("처리 사유", n=300)

    async def on_submit(self, i):
        s, u, k, room = self.args
        reason = self.reason.value.strip()
        check(reason, "사유를 입력해 주세요.")
        if room:
            await guarded(s, voice_block, room, u, True, reason)(i)
        else:
            await guarded(s, roster, u, k, reason)(i)


async def roster(i, s, u, k, reason):
    g = i.guild
    old = group(s, u)
    check(u != s["owner_id"])
    if k == "unblock":
        check(u in s["blocked"])
        s["blocked"].remove(u)
        label = "차단 해제"
    else:
        check(old and old != k)
        if k == "players":
            check(not app.scrim_has_required_players(s), "참가 인원이 가득 찼습니다.")
        if k == "block":
            m = g.get_member(u)
            check(
                not app.is_admin(g.id, u) and not (m and app.can_manage_scrim(g.id, m)),
                "관리자는 차단할 수 없습니다.",
            )
            s["blocked"].append(u)
        put(s, u, k if k in GROUPS else None)
        label = GROUPS.get(k, "명단 제외" if k == "kick" else "이번 내전 차단")
        if old == "players" and (k != "waitlist" or len(s["waitlist"]) > 1):
            promoted = app.promote_waitlist_if_possible(s)
            if promoted:
                label += f" · <@{promoted}> 승격"
    await after_roster(
        g, s, i.user.id, f"<@{u}> · {label} {reason}", k in ("block", "unblock")
    )
    await reply(
        i, f"<@{u}> · {label} 완료", Controls().button("내전 관리", partial(panel, s=s))
    )


async def voice(i, s, room=None, page=0):
    guard(i, s)
    g = i.guild
    managed(g, s)
    v = Controls()
    lines = []
    for rid in rooms(g):
        lines.append(
            ("🔒" if rid in s["locks"] else "🔓")
            + f" <#{rid}> · 차단 {len(s['denied'].get(str(rid),[]))}명"
        )
    if not room:

        async def pick(j, val):
            await voice(j, s, int(val))

        v.select("음성방 선택", list(zip(ROOMS, rooms(g))), pick)
        v.button("일괄 잠금", guarded(s, change_lock, None, True), PRIMARY).button(
            "일괄 해제", guarded(s, change_lock, None, False)
        )
        v.button("뒤로", partial(panel, s=s))
    else:
        check(room in rooms(g))
        locked = room in s["locks"]
        lines.append(f"\n선택한 방 <#{room}>")
        v.button(
            "잠금 해제" if locked else "잠금",
            guarded(s, change_lock, room, not locked),
            PRIMARY,
        )
        choose = discord.ui.UserSelect(placeholder="이 방 입장 차단 대상 선택")

        async def ban(j):
            guard(j, s)
            uid = int(j.data["values"][0])
            await j.response.send_modal(Reason(s, uid, "voice", "입장 차단", room))

        choose.callback = ban
        v.add_item(choose)
        blocked = s["denied"].get(str(room), [])

        async def release(j, val):
            await guarded(s, voice_block, room, int(val), False, "")(j)

        if blocked:
            lines.append("차단 해제할 유저를 목록에서 선택하세요.")
            pages(
                v,
                [(member_name(g, u), u) for u in blocked],
                page,
                release,
                partial(voice, s=s, room=room),
            )
        v.button("방 목록", partial(voice, s=s))
    lines.append(
        "\n잠금 시 등록자와 관리진만 입장 가능 · 기존 접속자는 이동하지 않습니다.\n개별 이동과 연결 끊기는 Discord 음성방에서 직접 진행하세요."
    )
    if cfg(g).get("voice_pending"):
        lines.append("⚠ 권한 반영 중 · 실패 시 자동 재시도")
    v.button("새로고침", partial(voice, s=s, room=room))
    await reply(i, None, v, embed("내전 음성방 관리", "\n".join(lines)), edit=True)


async def change_lock(i, s, room, state):
    g = i.guild
    managed(g, s)
    check(not room or room in rooms(g))
    targets = {room} if room else set(rooms(g))
    s["locks"] = sorted(
        set(s["locks"]) | targets if state else set(s["locks"]) - targets
    )
    voice_dirty(g)
    save()
    kick_voice(g)
    await audit(
        g,
        s,
        i.user.id,
        "음성방 잠금" if state else "음성방 잠금 해제",
        " ".join(f"<#{t}>" for t in targets),
    )
    await voice(i, s, room)


async def voice_block(i, s, room, u, state, reason):
    g = i.guild
    managed(g, s)
    check(room in rooms(g))
    denied = s["denied"].setdefault(str(room), [])
    if state:
        m = g.get_member(u)
        check(
            m
            and not m.bot
            and not app.can_manage_scrim(g.id, m)
            and s["owner_id"] != u,
            "관리진·개설자·봇은 차단할 수 없습니다.",
        )
        check(u not in denied, "이미 차단된 유저입니다.")
        denied.append(u)
    else:
        check(u in denied)
        denied.remove(u)
    voice_dirty(g)
    save()
    kick_voice(g)
    await audit(
        g,
        s,
        i.user.id,
        "입장 차단" if state else "입장 허용",
        f"<#{room}> · <@{u}> · {reason}",
    )
    await voice(i, s, room)


async def admin_menu(i, page=0):
    check(admin(i))
    g = i.guild
    entries = active(g)
    v = Controls()

    async def select(j, val):
        s = app.get_scrim_entry(g.id, int(val))
        check(admin(j) and s)
        await panel(j, s)

    pages(
        v,
        [
            (
                f"#{s['id']} {'모집' if is_open(s) else '진행'} · {member_name(g,s['owner_id'])}",
                key(s),
            )
            for s in entries
        ],
        page,
        select,
        admin_menu,
    )
    await reply(
        i, f"관리 가능한 내전 {len(entries)}개 · 인계 및 종료 가능", v, edit=True
    )


class Settings(Modal):
    def __init__(self, g, channels):
        super().__init__(
            title="내전 음성방 및 채팅" if channels else "연장 및 위임 시간",
            timeout=300,
        )
        self.channels = channels
        if channels:
            self.inputs = [
                self.field(f"{name} 채널 ID", cid, n=19)
                for name, cid in zip(
                    (*ROOMS, "내전챗"), [*rooms(g), cfg(g).get("chat_id", CHAT)]
                )
            ]
        else:
            self.inputs = [
                self.field(label, n, n=3)
                for label, n in zip(
                    [
                        "유지 시간 (시간)",
                        "추가 연장 (시간)",
                        "응답 제한 (분)",
                        "위임 수락 제한 (분)",
                    ],
                    numbers(g).values(),
                )
            ]

    async def on_submit(self, i):
        g = i.guild
        check(app.is_admin(g.id, i.user.id))
        check(
            all(x.value.isdecimal() and int(x.value) > 0 for x in self.inputs),
            "양의 정수로 입력해 주세요.",
        )
        vals = [int(x.value) for x in self.inputs]
        async with LOCK[g.id]:
            if self.channels:
                check(
                    not active(g) and not cfg(g).get("voice_journal"),
                    "진행 중인 내전이나 복구 대기 권한이 있습니다.",
                )
                check(len(set(vals)) == 5)
                for k, cid in enumerate(vals):
                    ch = g.get_channel(cid)
                    check(
                        isinstance(
                            ch, discord.VoiceChannel if k < 4 else discord.TextChannel
                        )
                        and ch.category_id == CATEGORY,
                        "내전 카테고리의 올바른 채널 ID만 입력하세요.",
                    )
                cfg(g).update(rooms=vals[:4], chat_id=vals[-1])
            else:
                cfg(g)["limits"] = dict(zip(DEFAULTS, vals))
            save()
        await reply(i, "설정 완료 · 이미 진행 중인 타이머는 다음 예약부터 적용됩니다.")
        await app.send_guild_log(
            g,
            "내전 설정 변경",
            discord.Color.blurple(),
            [("관리자", i.user.mention, True), ("설정", str(vals), False)],
        )
