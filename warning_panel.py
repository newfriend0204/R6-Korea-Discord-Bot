"""경고 관리."""

import calendar
import re
import sqlite3
from pathlib import Path
from datetime import datetime, timedelta, timezone

import discord

KST = timezone(timedelta(hours=9))


def now():
    return datetime.now(KST).replace(microsecond=0)


def user_number(value):
    value = value.strip()
    if not re.fullmatch(r"[1-9][0-9]{14,18}", value) or int(value) >= 2**63:
        raise ValueError("대상자의 Discord 숫자 ID를 확인해 주세요.")
    return int(value)


def balance(events, at):
    """오래된 지급일부터 재계산. 무경고 상태가 되면 다음 지급부터 새 주기를 시작한다."""
    count = 0
    deadline = None
    for date, amount in sorted(events, key=lambda e: e[0]) + [(at, 0)]:
        if date > at:
            break
        while deadline and deadline <= date:
            count -= 1
            cycle += 1
            deadline = due(anchor, cycle) if count else None
        if amount < 0:
            count = max(0, count + amount)
            if not count:
                deadline = None
            continue
        if amount and not count:
            anchor, cycle = date, 1
            deadline = due(anchor, cycle)
        count += amount
    return count, deadline


def due(anchor, cycle):
    years, m = divmod(anchor.month - 1 + cycle * 6, 12)
    year, month = anchor.year + years, m + 1
    day = min(anchor.day, calendar.monthrange(year, month)[1])
    return anchor.replace(year=year, month=month, day=day)


class Ledger:
    def __init__(self, connection):
        self.db = connection
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS warnings (
            id INTEGER PRIMARY KEY, guild INTEGER NOT NULL, target INTEGER NOT NULL,
            issued TEXT NOT NULL, amount INTEGER NOT NULL CHECK(amount >= 0),
            reason TEXT NOT NULL, importer INTEGER NOT NULL, imported TEXT NOT NULL,
            source TEXT DEFAULT 'import', evidence TEXT DEFAULT '', memo TEXT DEFAULT '', cancelled INTEGER DEFAULT 0, version INTEGER DEFAULT 0)"""
        )

        self.db.execute(
            "CREATE INDEX IF NOT EXISTS by_user ON warnings(guild,target,issued)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS audit(guild INTEGER,target INTEGER,actor INTEGER,stamp TEXT,detail TEXT)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS settings(guild INTEGER PRIMARY KEY,dm INTEGER DEFAULT 1,suggest INTEGER DEFAULT 1)"
        )

    def add(
        self,
        guild,
        target,
        issued,
        amount,
        reason,
        actor,
        source="import",
        evidence="",
        memo="",
    ):
        if issued > now() or not 0 <= amount <= 2147483647 or not reason.strip():
            raise ValueError("지급일, 개수, 사유를 확인해 주세요.")
        with self.db:
            if (
                source == "import"
                and self.db.execute(
                    "SELECT 1 FROM warnings WHERE guild=? AND target=? AND issued=? AND amount=? AND reason=? AND cancelled=0",
                    (guild, target, issued.isoformat(), amount, reason.strip()),
                ).fetchone()
            ):
                raise ValueError("동일한 기록이 있어 저장하지 않았습니다.")
            result = self.db.execute(
                """INSERT INTO warnings
                (guild,target,issued,amount,reason,importer,imported,source,evidence,memo)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    guild,
                    target,
                    issued.isoformat(),
                    amount,
                    reason.strip(),
                    actor,
                    now().isoformat(),
                    source,
                    evidence,
                    memo,
                ),
            )
            if not result.rowcount:
                raise ValueError(
                    "이미 등록된 동일 기록입니다. 중복 저장하지 않았습니다."
                )
            audit(
                guild,
                target,
                actor,
                f"#{result.lastrowid} {source} {amount}개 · {reason}",
            )
            return result.lastrowid

    def list_for(self, guild, target):
        return self.db.execute(
            """SELECT id,issued,CASE WHEN source='deduct' THEN -amount ELSE amount END,reason,importer FROM warnings
            WHERE guild=? AND target=? AND cancelled=0 ORDER BY issued DESC,id DESC""",
            (guild, target),
        ).fetchall()

    def summary(self, guild, target):
        rows = self.list_for(guild, target)
        count, deadline = balance(
            [(datetime.fromisoformat(r[1]), r[2]) for r in reversed(rows)], now()
        )
        when = deadline.strftime("%Y-%m-%d %H:%M KST") if deadline else "없음"
        return f"등록 기록 {len(rows)}건 · 구두 {sum(r[2]==0 for r in rows)}회 · 남은 경고 {count}개\n다음 차감 예정 {when}"


def install(bot, admin, owner, guild_id, logger):
    global ledger, allowed, log, owner_id, allowed_admin
    allowed_admin = admin
    owner_id = owner
    allowed = lambda i: bool(
        i.guild_id and guild_id() in (None, i.guild_id) and admin(i.guild_id, i.user.id)
    )
    log = logger
    conn = sqlite3.connect(Path(__file__).with_name("warnings.sqlite3"))
    conn.row_factory = sqlite3.Row
    ledger = Ledger(conn)


def audit(g, u, a, msg):
    ledger.db.execute(
        "INSERT INTO audit VALUES(?,?,?,?,?)", (g, u, a, now().isoformat(), msg)
    )


def options(g):
    return ledger.db.execute(
        "SELECT dm,suggest FROM settings WHERE guild=?", (g,)
    ).fetchone() or (1, 1)


def view(i, actions):
    v = discord.ui.View(timeout=300)
    for label, fn in actions:
        b = discord.ui.Button(
            label=label,
            style=(
                discord.ButtonStyle.danger
                if "확정" in label
                else discord.ButtonStyle.secondary
            ),
        )

        async def run(j, fn=fn):
            if (
                not allowed(j)
                or j.guild_id != i.guild_id
                or j.user.id != i.user.id
                or v.is_finished()
            ):
                return await reply(j, "권한이 없거나 종료된 화면입니다.")
            if getattr(fn, "__name__", "") == "commit":
                v.stop()
            await fn(j)

        b.callback = run
        v.add_item(b)
    return v


async def reply(i, msg, actions=None):
    await i.response.send_message(
        msg,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
        view=view(i, actions or []),
    )


async def close(i):
    await i.response.edit_message(content="종료했습니다.", view=None)


async def menu(i):
    if not allowed(i):
        return await reply(i, "운영진 전용입니다.")
    g = i.guild_id
    dm, suggest = options(g)
    actions = [
        (k, lambda j, k=k: j.response.send_modal(Form(k)))
        for k in [
            "경고 지급",
            "경고 조회",
            "기록 수정",
            "지급 취소",
            "경고 차감",
            "추가 제재",
            "변경 이력",
        ]
    ]

    async def toggle(j, key):
        if j.user.id != owner_id:
            return await reply(j, "소유자 전용입니다.")
        with ledger.db:
            ledger.db.execute("INSERT OR IGNORE INTO settings(guild) VALUES(?)", (g,))
            ledger.db.execute(f"UPDATE settings SET {key}=1-{key} WHERE guild=?", (g,))
        await menu(j)

    if i.user.id == owner_id:
        actions += [
            ("DM 설정 전환", lambda j: toggle(j, "dm")),
            ("제안 설정 전환", lambda j: toggle(j, "suggest")),
        ]
    ids = ledger.db.execute(
        "SELECT DISTINCT target FROM warnings WHERE guild=?", (g,)
    ).fetchall()
    totals = [total(g, r[0]) for r in ids]
    await reply(
        i,
        f"**경고 관리** · 현재 {sum(totals)}개 / {sum(t>0 for t in totals)}명\n신규 경고 DM {'켜짐' if dm else '꺼짐'} · 제재 제안 {'켜짐' if suggest else '꺼짐'}\n수정·취소 시 조회 화면의 기록 번호를 입력하세요.",
        actions,
    )


def total(g, u):
    return balance(
        [(datetime.fromisoformat(r[1]), r[2]) for r in reversed(ledger.list_for(g, u))],
        now(),
    )[0]


class Form(discord.ui.Modal):
    def __init__(self, k):
        super().__init__(title=k, timeout=300)
        self.k = k

        def field(label, n=500, required=True, default=None):
            f = discord.ui.TextInput(
                label=label, max_length=n, required=required, default=default
            )
            self.add_item(f)
            return f

        self.target = field(
            (
                "기록 번호 (# 제외)"
                if k in ("기록 수정", "지급 취소")
                else "대상 Discord ID"
            ),
            19,
        )
        if k in ("경고 지급", "경고 차감", "기록 수정"):
            self.amount = field("개수 (구두 경고는 0)", 9)
            self.reason = field("사유")
            self.evidence = field(
                "증거 링크 (관리진 전용, 수정 시 빈칸은 유지)", 350, False
            )
            self.memo = field("메모 (관리진 전용, 수정 시 빈칸은 유지)", 350, False)
        elif k in ("경고 조회", "변경 이력"):
            self.page = field("페이지", 6, True, "1")
        else:
            self.reason = field("사유")

    async def on_submit(self, i):
        if not allowed(i):
            return await reply(i, "운영진 전용입니다.")
        k, g, a = self.k, i.guild_id, i.user.id
        db = ledger.db
        row = None
        if k in ("기록 수정", "지급 취소"):
            row = db.execute(
                "SELECT * FROM warnings WHERE guild=? AND id=? AND cancelled=0",
                (g, self.target.value),
            ).fetchone()
            if not row:
                return await reply(i, "기록 번호를 확인하세요.")
            u = row["target"]
        else:
            try:
                u = user_number(self.target.value)
            except ValueError as e:
                return await reply(i, str(e))
        if k in ("경고 조회", "변경 이력"):
            p = self.page.value
            if not p.isdecimal() or int(p) < 1:
                return await reply(i, "페이지 번호를 확인하세요.")
            history = k == "변경 이력"
            sql = (
                "SELECT stamp,actor,detail FROM audit WHERE guild=? AND target=? ORDER BY rowid DESC"
                if history
                else "SELECT * FROM warnings WHERE guild=? AND target=? ORDER BY issued DESC,id DESC"
            )
            rows = db.execute(sql + " LIMIT 1 OFFSET ?", (g, u, int(p) - 1)).fetchall()
            text = f"**{u}** · {p}페이지\n" + ledger.summary(g, u)
            for r in rows:
                if history:
                    text += f"\n{r[0][:16]} · {r[1]}\n{r[2][:1600]}"
                else:
                    kind = {"import": "이관", "live": "지급", "deduct": "차감"}[
                        r["source"]
                    ]
                    text += f"\n#{r['id']} · {kind} · {r['amount'] or '구두'} · {'취소됨' if r['cancelled'] else '등록'}\n{r['issued'][:16]} KST · 등록자 {r['importer']}\n{r['reason']}\n증거 {r['evidence']}\n메모 {r['memo']}"
            return await reply(
                i, text if rows else text + "\n해당 페이지에 기록이 없습니다."
            )
        reason = self.reason.value.strip()
        if not reason:
            return await reply(i, "사유를 입력하세요.")
        if k == "추가 제재":
            return await sanctions(i, u, reason)
        amount = 0
        if k != "지급 취소":
            if not self.amount.value.isdecimal():
                return await reply(i, "개수는 숫자로 입력하세요.")
            amount = int(self.amount.value)
            if (k == "경고 차감" or (row and row["source"] == "deduct")) and not amount:
                return await reply(i, "차감은 1개 이상입니다.")
        if not row and (u in (a, i.guild.owner_id) or allowed_admin(g, u)):
            return await reply(i, "본인 또는 운영진은 대상에서 제외됩니다.")

        async def commit(j):
            with db:
                if row:
                    old = f"#{row['id']} {row['amount']}개 {row['reason']} / {row['evidence']} / {row['memo']}"
                    values = (row["id"], row["version"])
                    if k == "지급 취소":
                        cur = db.execute(
                            "UPDATE warnings SET cancelled=1,version=version+1 WHERE id=? AND version=?",
                            values,
                        )
                    else:
                        cur = db.execute(
                            "UPDATE warnings SET amount=?,reason=?,evidence=?,memo=?,version=version+1 WHERE id=? AND version=?",
                            (
                                amount,
                                reason,
                                self.evidence.value or row["evidence"],
                                self.memo.value or row["memo"],
                                *values,
                            ),
                        )
                    if not cur.rowcount:
                        return await reply(j, "다른 변경이 있어 다시 조회해 주세요.")
                    audit(g, u, a, f"{k} {amount}개 {reason} · 이전 {old}")
                    key = row["id"]
                else:
                    if k == "경고 차감" and amount > total(g, u):
                        return await reply(j, "잔여 경고를 초과합니다.")
                    key = ledger.add(
                        g,
                        u,
                        now(),
                        amount,
                        reason,
                        a,
                        "deduct" if k == "경고 차감" else "live",
                        self.evidence.value,
                        self.memo.value,
                    )
            msg = f"#{key} {k} 완료 · {u}\n" + ledger.summary(g, u)
            await j.response.edit_message(content=msg, view=None)
            dm, suggest = options(g)
            if k == "경고 지급" and dm:
                try:
                    user = await j.client.fetch_user(u)
                    await user.send(
                        f"{j.guild.name} · {'경고 '+str(amount)+'개' if amount else '구두 경고'}\n사유 {reason}\n"
                        + ledger.summary(g, u),
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except discord.HTTPException:
                    msg += "\nDM 전송 실패"
                    with db:
                        audit(g, u, a, "DM 전송 실패")
                    await j.edit_original_response(content=msg)
            await log(
                j.guild,
                k,
                discord.Color.orange(),
                [("기록", msg, False), ("담당자", str(a), True)],
            )
            if k == "경고 지급" and amount and suggest and total(g, u) >= 2:
                await sanctions(j, u, reason, True)

        before = (
            f"#{row['id']} · 기존 {row['amount']}개 · {row['reason']}\n" if row else ""
        )
        await reply(
            i,
            f"**{k} 확인** · {u}\n{before}현재 {total(g,u)}개 · {k} {amount if k!='지급 취소' else ''}\n{reason}",
            [("확정", commit), ("취소", close)],
        )


async def sanctions(i, u, reason, suggest=False):
    g = i.guild_id
    n = total(g, u)
    labels = {1: "1일 타임아웃", 7: "7일 타임아웃", 14: "14일 타임아웃", 0: "영구 차단"}
    rec = labels[{2: 1, 3: 7, 4: 14}.get(n, 0)] if n >= 2 else "추가 제재 없음"

    async def choose(j, d):
        async def commit(click):
            guild = click.guild
            await click.response.defer()
            try:
                member = await guild.fetch_member(u)
                actor = await guild.fetch_member(click.user.id)
                if (
                    member.bot
                    or member.guild_permissions.administrator
                    or allowed_admin(g, u)
                    or member.top_role >= guild.me.top_role
                    or u in (actor.id, guild.owner_id)
                    or (
                        actor.id not in (owner_id, guild.owner_id)
                        and (
                            actor.top_role <= member.top_role
                            or not (
                                actor.guild_permissions.moderate_members
                                if d
                                else actor.guild_permissions.ban_members
                            )
                        )
                    )
                ):
                    return await click.edit_original_response(
                        content="대상 보호 또는 권한 제한으로 중단했습니다.", view=None
                    )
                why = f"{actor.id} / {reason}"[:450]
                if d:
                    end = now() + timedelta(days=d)
                    if member.timed_out_until and member.timed_out_until >= end:
                        return await click.edit_original_response(
                            content="기존 타임아웃을 유지합니다.", view=None
                        )
                    await member.timeout(end, reason=why)
                else:
                    await guild.ban(member, delete_message_seconds=0, reason=why)
                status = "완료"
            except discord.HTTPException as exc:
                status = f"실패 (Discord {exc.code})"
            text = f"{u} · {labels[d]} {status}"
            with ledger.db:
                audit(g, u, click.user.id, text + " " + reason)
            await click.edit_original_response(content=text, view=None)
            await log(
                guild,
                "제재 처리",
                discord.Color.orange(),
                [("결과", text, False), ("담당자", str(click.user.id), True)],
            )

        await reply(
            j,
            f"대상 {u} · **{labels[d]}** 최종 확인\n{reason}",
            [("제재 확정", commit), ("취소", close)],
        )

    actions = [(label, lambda j, d=d: choose(j, d)) for d, label in labels.items()] + [
        ("추가 제재 없음", close)
    ]
    message = f"대상 {u} · 누적 {n}개 · 자동 집행 없음"
    if suggest:
        await i.followup.send(
            message + f"\n제안 **{rec}**", ephemeral=True, view=view(i, actions)
        )
    else:
        await reply(i, message, actions)
