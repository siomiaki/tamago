"""飲み比べ Discord BOT。起動: start.bat をダブルクリック（または python bot.py）"""
from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import secrets
import socket
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from discord import app_commands, ui

import game
import storage
from game import Match, Player, Trinity
from narrator import Narrator

HERE = Path(__file__).parent
SHEETS_FILE = HERE / "data" / "sheets.json"
RECORDS_FILE = HERE / "data" / "records.json"
JST = timezone(timedelta(hours=9))
BOOT = secrets.token_hex(4)     # 再起動前に出したボタンを見分ける印
log = logging.getLogger("nomikurabe")

SETTINGS, DRINKS = game.load_data()
NARRATOR = Narrator.load()
TIMEOUT = min(SETTINGS.turn_timeout, 840)   # Discord の操作の有効期限が15分のため
NUMBERS = ("①", "②", "③", "④")
CHEAT_NAMES = {"dilute": "薄める", "pour": "相手のお酒に盛る", "double": "2杯飲む"}
TIER_COLORS = (0x2ECC71, 0xA3CB38, 0xF1C40F, 0xE67E22, 0xC0392B)    # 弱い酒 → 強い酒
SLIP_NAMES = {"appraise": "見抜く", "dilute": "薄める", "pour": "盛る", "double": "2杯飲む"}
NIGHT = 0x2C2F5B        # 最終局面の枠の色
AMBER, RED, GOLD, GREY = 0xD98E04, 0xC0392B, 0xF1C40F, 0x7F8C8D


# --- 能力値の記憶（入力欄の初期値に使う） ---
def load_sheets() -> dict:
    try:
        return storage.load(SHEETS_FILE)
    except OSError:
        log.exception("能力値の記憶を読めませんでした。空として扱います")
        return {}


def save_sheet(uid: int, values: dict):
    sheets = storage.load(SHEETS_FILE)
    sheets[str(uid)] = {**sheets.get(str(uid), {}), **values}
    storage.save(SHEETS_FILE, sheets)


# --- 表示 ---
def gauge(p: Player) -> str:
    filled = min(10, int(p.ratio * 10))
    color = "🟩" if p.ratio < 0.5 else "🟨" if p.ratio < 0.8 else "🟥"
    return color * filled + "⬛" * (10 - filled)


def names(players) -> str:
    return "・".join(p.name for p in players)


def mood(p: Player) -> str:
    if p.gave_up:
        return "🏳️ 降参"
    if p.busted:
        return "💫 撃沈"
    for border, text in ((0.9, "🫠 限界寸前"), (0.7, "🥴 千鳥足"), (0.45, "😵‍💫 酔っぱらい"),
                         (0.2, "😊 ほろ酔い")):
        if p.ratio >= border:
            return text
    return "😐 しらふ"


def strength_text(drink: game.Drink) -> str:
    return f"酔い {drink.strength}"


def full_name(drink: game.Drink) -> str:
    """正体を明かすときの名前。"""
    return f"{drink.emoji} **{drink.name}**" + ("　✨**レア**" if drink.rare else "")


def glass_text(drink: game.Drink, label: str) -> str:
    """まだ飲まれていないグラスの見え方。"""
    text = f"{drink.emoji} **{drink.name}**" if SETTINGS.show_name else f"🥃 **{label}**"
    return f"{text}　`{strength_text(drink)}`" if SETTINGS.show_strength else text


class Table:
    """1つの勝負の画面と進行。"""

    def __init__(self, match: Match):
        self.match = match
        self.edit = None        # いまの巡のメッセージを書き換える関数
        self.log: list[str] = []
        self.color = AMBER      # いまの枠の色。飲んだ酒の強さで変わる
        self.final = False      # 最終局面に入ったか
        self.drinks: list[game.DrinkResult] = []    # 伝票に載せる記録
        self.cheats: list[game.CheatResult] = []
        self.trinity = isinstance(match, Trinity)

    # --- 画面 ---
    def embed(self, extra: str | None = None, *, title=None, color=None) -> discord.Embed:
        m = self.match
        head = "🕯️ 最終局面" if self.final else "🔱 トリニティバトル" if self.trinity else "🍻 飲み比べ"
        e = discord.Embed(title=title or f"{head}　第{m.round_no}巡",
                          color=self.color if color is None else color)
        body = self.log + ([extra] if extra else [])
        e.description = "\n".join(body)[:4000] or None
        for p in m.players:
            mark = "" if len(m.players) == 2 or self.trinity else "👤 " if m.side(p) == 0 else "👥 "
            e.add_field(name=f"{mark}{p.name}　{mood(p)}",
                        value=f"{gauge(p)}\n酔い **{p.drunk}** / 限界 {p.limit}", inline=False)
        return e

    def menu(self) -> str:
        m = self.match
        rows = []
        for i, d in enumerate(m.glasses):
            if i in m.taken:
                rows.append(f"{NUMBERS[i]} ~~{d.name if SETTINGS.show_name else m.labels[i]}~~（{m.taken[i].name}が取った）")
            else:
                rows.append(f"{NUMBERS[i]} {glass_text(d, m.labels[i])}")
        p = m.current
        order = f"{m.turn + 1}番手" if self.trinity else "先攻" if m.turn == 0 else "後攻"
        ask = "グラスを選んでください。"
        if m.double and m.turn == 0:
            ask = f"2杯飲む宣言！　あと{2 - len(m.taken)}杯選んでください。"
        elif len(m.free) == 1:
            ask = "残った1杯を飲むしかない！"
        rows.append(f"\n👉 {order}：**{p.name}** の番。{ask}")
        if p.cheats_left:
            rows.append(f"🃏 イカサマ 残り{p.cheats_left}回")
        if p.diluted or p.pouring:
            rows.append(f"🤫 次の1杯に【{CHEAT_NAMES['dilute' if p.diluted else 'pour']}】を仕込み済み")
        return "\n".join(rows)

    async def reveal(self, glasses: list[game.Drink], labels: list[str], taken: dict[int, Player],
                     poured: set[int], slow: bool = True):
        """伏せていたグラスの正体を、並んでいた順に1杯ずつ公開する。"""
        if SETTINGS.show_name and SETTINGS.show_strength:
            return
        self.log.append("\n🔍 **種明かし**")
        if slow:
            await self.beat(wait=0.7)
        for i, d in enumerate(glasses):
            who = "誰も飲まなかった"
            if i in taken:
                who = f"{taken[i].name}が" + ("相手に盛った" if i in poured else "飲んだ")
            alias = "" if SETTINGS.show_name else f"{labels[i]} → "
            self.log.append(f"{NUMBERS[i]} {alias}{full_name(d)}　`{strength_text(d)}`（{who}）")
            if slow:
                await self.beat()

    def bill(self, p: Player) -> int:
        """お勘定。取ったグラス（相手に盛ったものも含む）と罰杯の代金。"""
        cups = sum(r.drink.price for r in self.drinks if r.player is p)
        return cups + SETTINGS.penalty_price * sum(1 for r in self.cheats if r.player is p and r.penalty)

    def record(self):
        """戦績を保存する。失敗しても勝負の結果はそのまま表示する。"""
        m = self.match
        date = datetime.now(JST).strftime("%m/%d")
        try:
            records = storage.load(RECORDS_FILE)
            for p in m.players:
                if p.is_cpu:
                    continue
                mine, foes = m.sides[m.side(p)], m.rivals(p)
                cups = [r for r in self.drinks if r.player is p and not r.poured]
                top = max(cups, key=lambda r: r.gained, default=None)
                storage.add_result(
                    records, p.uid, won=m.won(p), vs_cpu=all(x.is_cpu for x in foes),
                    mode="trinity" if self.trinity else "team" if len(m.players) > 2 else None,
                    me=names(mine), foe=names(foes),
                    cups=len(cups), yen=self.bill(p), date=date,
                    best=(f"{top.drink.emoji} {top.drink.name}", top.gained) if top else None)
            storage.save(RECORDS_FILE, records)
        except OSError:
            log.exception("戦績を保存できませんでした")

    def slip(self) -> str:
        """勝負全体をまとめた伝票。"""
        rows = ["\n🧾 **本日の伝票**"]
        for p in self.match.players:
            cups = [r for r in self.drinks if r.player is p and not r.poured]
            tricks = [r for r in self.cheats if r.player is p]
            rows.append(f"**{p.name}**　{len(cups)}杯　酔い {p.drunk} / {p.limit}")
            if cups:
                top = max(cups, key=lambda r: r.gained)
                mixed = "（盛られた1杯）" if top.spiked else ""
                rows.append(f"・いちばん効いた酒：{top.drink.emoji} {top.drink.name}{mixed} +{top.gained}")
            if tricks:
                rows.append("・イカサマ：" + "　".join(
                    f"{SLIP_NAMES[r.kind]}{'⭕' if r.success else '❌'}" for r in tricks))
            penalty = sum(r.penalty for r in tricks)
            if penalty:
                rows.append(f"・罰杯：+{penalty}")
            rows.append(f"・お勘定：{self.bill(p):,}円")
        rows.append(f"💴 **お会計　合計 {sum(map(self.bill, self.match.players)):,}円**")
        return "\n".join(rows)

    async def show(self, embed: discord.Embed, view: ui.View | None = None):
        """演出の書き換え。通信に失敗しても勝負は止めない。"""
        try:
            await self.edit(embed=embed, view=view)
        except discord.HTTPException:
            log.exception("メッセージを書き換えられませんでした")

    async def beat(self, extra: str = "", color=None, title=None, wait: float = 1):
        """画面を書き換えて間を置く。wait は設定の pause の何倍待つか。"""
        await self.show(self.embed(extra, color=color, title=title))
        await asyncio.sleep(SETTINGS.pause * wait)

    async def raise_gauge(self, p: Player, before: int, after: int):
        """酔いを段階的に増やして見せる。限界に迫る1杯は、手前で一度止める。"""
        steps = [(before + after) // 2]
        edge = p.limit * 95 // 100
        if before < edge < after:
            steps = [s for s in steps if s < edge] + [edge]
        for value in steps:
            if before < value < after:
                p.drunk = value
                await self.beat(wait=1.6 if value == edge else 0.7)
        p.drunk = after

    # --- 進行 ---
    async def open_round(self, itx: discord.Interaction, announce: str | None = None):
        """新しい巡のメッセージを出す。"""
        m = self.match
        self.log, self.color = [], NIGHT if self.final else AMBER
        if announce:
            self.log.append(announce)
        content = None if m.current.is_cpu else f"<@{m.current.uid}>"
        view = None if m.current.is_cpu else TurnView(self)
        msg = await itx.followup.send(
            content=content, embed=self.embed(self.menu()), wait=True,
            view=view or discord.utils.MISSING,
            allowed_mentions=discord.AllowedMentions(users=True))
        self.edit = msg.edit

    async def advance(self, itx: discord.Interaction, last_round: int):
        """1手が終わったあとの処理。人の番になるか決着するまで進める。"""
        m = self.match
        while True:
            if m.winner:
                return await self.finish()
            announce = self.enter_final()
            opened = m.round_no != last_round
            if last_round == 0:
                announce = f"🧔 **マスター**「{m.rng.choice(SETTINGS.master_lines)}」\n"
            if opened:
                last_round = m.round_no
                await self.open_round(itx, announce)
            elif announce:      # 巡の途中で入ったときは、次の人の番の前に見せる
                self.color = NIGHT
                self.log.append(announce)
                await self.beat(wait=1.6)
            if not m.current.is_cpu:
                if not opened:      # 新しい巡のメッセージには、もうボタンが付いている
                    await self.show(self.embed(self.menu()), TurnView(self))
                return
            await self.beat(self.menu())
            cheat = m.cpu_cheat()
            if cheat:
                await self.play_cheat(*cheat)
                if m.winner or not m.current.is_cpu:    # 罰杯でつぶれて、番が人に移ることがある
                    continue
            await self.play_pick(m.cpu_pick())

    def enter_final(self) -> str | None:
        """どちらかの側の最後の1人が限界に近づいたら最終局面に入り、そのときの文面を返す。1つの勝負で1回だけ。"""
        m = self.match
        if self.trinity and len(m.alive) > 2:
            return None
        last = [alive[0] for side in m.sides if len(alive := [p for p in side if not p.out]) == 1]
        near = [p for p in last if p.ratio * 100 >= SETTINGS.final_percent]
        if self.final or not near:
            return None
        self.final = True
        rest = "　".join(f"**{p.name}** 限界まであと **{p.limit - p.drunk}**" for p in near)
        return f"🕯️ *{m.rng.choice(SETTINGS.final_lines)}*\n⚠️ {rest}\n"

    async def play_pick(self, index: int):
        m = self.match
        p = m.current
        drunk_before, round_no = p.drunk, m.round_no
        glasses, labels, taken, poured_set = m.glasses, m.labels, m.taken, m.poured
        r = m.pick(index)
        self.drinks.append(r)
        # pick で酔いも巡も先に進むので、演出が終わるまでは飲む前の値で見せる
        after, next_round = p.drunk, m.round_no
        p.drunk, m.round_no = drunk_before, round_no
        writing = None
        if not r.poured:    # 手を伸ばす演出のあいだに文章を作らせて、待ち時間を減らす
            writing = asyncio.create_task(NARRATOR.drink(r.gained, r.drink))
        try:
            await self.beat(f"**{p.name}** は {NUMBERS[index]} {glass_text(r.drink, labels[index])} に手を伸ばした……")
            if writing:
                emoji = r.drink.emoji if SETTINGS.show_name else "🥃"
                scene = f"{emoji} **{p.name}** が {NUMBERS[index]} {r.drink.name if SETTINGS.show_name else labels[index]} を飲み干した。\n*{await writing}*"
            else:
                scene = f"🧪 {p.name}は飲むふりをして、中身を{r.target.name}の次のグラスへそっと注いだ。"
            self.log.append(scene)
            tier = NARRATOR.tier(r.gained)
            if writing:
                self.color = TIER_COLORS[min(tier, len(TIER_COLORS) - 1)]
            await self.beat(wait=1 + tier * 0.25)       # 強い酒ほど、結果までの間を長く取る
            await self.raise_gauge(p, drunk_before, after)
        finally:
            p.drunk = after
        if not r.poured:
            detail = f"🎲 {r.drink.strength} → {r.rolled}　" if SETTINGS.show_strength else "🎲 "
            detail += f"酔い **+{r.gained}**"
            if r.diluted:
                detail += "　💧 薄めてあった！"
            elif r.spiked:
                detail += f"　🧪 盛られていた！（うち +{r.spiked}）"
            self.log.append(detail)
        try:
            await self.beat()
            await self.fallen(p)
            if next_round != round_no and not m.winner:
                await self.reveal(glasses, labels, taken, poured_set)
        finally:
            m.round_no = next_round

    async def play_cheat(self, kind: str, index: int | None = None,
                         itx: discord.Interaction | None = None, target: Player | None = None):
        m = self.match
        p = m.current
        if kind == "appraise":
            return await self.play_appraise(index, itx)
        if kind == "double":
            self.cheats.append(m.cheat(kind))
            rest, left = m.waiting(), len(m.glasses) - 2
            text = f"🍻 **{p.name}** がグラスを2つ引き寄せた！【2杯飲む】\n" + (
                f"残った{left}杯は、{names(rest)}が必ず飲むことになる。" if left == len(rest)
                else f"残りの{left}杯から、{names(rest)}が選ぶことになる。")
            await self.beat(text)
            self.log.append(text)
            return
        rival = target or (m.mark(p) if kind == "pour" else m.opponent(p))
        drunk_before, round_no, table = p.drunk, m.round_no, (m.glasses, m.labels, m.taken, m.poured)
        r = m.cheat(kind, target=rival if kind == "pour" else None)
        self.cheats.append(r)
        after, p.drunk = p.drunk, drunk_before
        next_round, m.round_no = m.round_no, round_no
        try:        # 判定の結果が出るまで、罰杯のぶんをゲージに出さない
            await self.beat(f"🤫 **{p.name}** の手が、テーブルの下で怪しく動く……")
            await self.beat(f"👁️ {rival.name}の看破判定！　1d100 ≦ {r.chance} ……")
        finally:
            p.drunk = after
        dice = f"👁️ {rival.name}の看破判定：1d100 ≦ {r.chance} → **{r.roll}**"
        if r.success:
            effect = ("次の1杯は酔いが軽くなる。" if kind == "dilute"
                      else f"次の1杯は{rival.name}のグラスへ流れ込む。")
            self.log.append(f"{dice}　失敗\n🃏 {p.name}のイカサマ成功！【{CHEAT_NAMES[kind]}】{effect}")
        else:
            self.log.append(f"{dice}　成功\n🚨 **バレた！** {p.name}の【{CHEAT_NAMES[kind]}】は見抜かれた。"
                            f"店中の視線の中、罰杯をあおる。酔い **+{r.penalty}**")
        try:
            await self.beat(color=AMBER if r.success else RED)
            await self.fallen(p)
            if next_round != round_no and not m.winner:     # 巡の最後の人が、飲む前に罰杯でつぶれた
                await self.reveal(*table)
        finally:
            m.round_no = next_round

    def handover(self, p: Player) -> str:
        """p が抜けたあとも勝負が続くときの一言。"""
        if self.trinity:
            return f"⚔️ 残るは、**{'** と **'.join(x.name for x in self.match.alive)}** の一騎打ち！"
        mate = next(x for x in self.match.sides[self.match.side(p)] if not x.out)
        return f"🤝 勝負の行方は、**{mate.name}** ひとりに託された！"

    async def fallen(self, p: Player):
        """1人がつぶれても、勝負がまだ続くときの演出。"""
        if self.match.winner or not p.out:
            return
        self.log.append(f"💥 **ガシャーン！** {p.name}は笑顔のままテーブルに沈んだ。\n{self.handover(p)}")
        await self.beat(color=RED, wait=1.6)

    async def play_appraise(self, index: int, itx: discord.Interaction | None):
        """結果は使った本人だけに見せる。全員の画面には、調べたことだけを出す。"""
        r = self.match.cheat("appraise", index)
        self.cheats.append(r)
        text = f"🔍 **{r.player.name}** は {NUMBERS[index]} のグラスをじっと見つめ、香りを確かめた……"
        self.log.append(text)
        await self.beat("")
        if itx is None:
            return
        drink = self.match.glasses[index]
        result = (f"成功！　{NUMBERS[index]} の正体は {full_name(drink)}　`{strength_text(drink)}`"
                  if r.success else f"失敗……　{NUMBERS[index]} の正体はわからなかった。")
        try:
            await itx.followup.send(f"🔍 INT判定：1d100 ≦ {r.chance} → **{r.roll}**　{result}\n"
                                    "（あなただけに見えています）", ephemeral=True)
        except discord.HTTPException:
            log.exception("見抜いた結果を送れませんでした")

    async def finish(self, reason: str | None = None):
        m = self.match
        loser = m.loser
        self.record()
        if reason is None:
            await self.beat(f"\n……{loser.name}の動きが止まった。", color=RED, title="🍻 …………")
            reason = f"💥 **ガシャーン！** {loser.name}は笑顔のままテーブルに沈んだ。"
        self.log.append(f"\n{reason}")
        await self.beat(color=RED)
        await self.reveal(m.glasses, m.labels, m.taken, m.poured)
        self.log.append(self.slip())
        self.log.append(f"\n🏆 **{names(m.sides[m.side(m.winner)])} の勝ち！**　（全{m.round_no}巡）")
        await self.show(self.embed(title="🏆 決着", color=GOLD))


# --- ボタン ---
class TurnView(ui.View):
    def __init__(self, table: Table):
        super().__init__(timeout=TIMEOUT)
        self.table = table
        self.giving_up: set[int] = set()
        self.busy = False
        m = table.match
        for i, d in enumerate(m.glasses):
            b = ui.Button(label=f"{NUMBERS[i]} {d.name if SETTINGS.show_name else m.labels[i]}"[:80],
                          style=discord.ButtonStyle.primary,
                          disabled=i in m.taken, custom_id=self.cid(f"pick{i}"))
            b.callback = self.picker(i)
            self.add_item(b)
        if m.can_cheat("appraise"):
            for i in m.free:
                self.add_cheat(f"{NUMBERS[i]} を見抜く", "🔍", 1, "appraise", i)
        for kind, emoji in (("dilute", "💧"), ("pour", "🧪"), ("double", "🍻")):
            if kind == "pour" and table.trinity and m.can_cheat(kind):      # ねらう相手を選べる
                for p in m.alive:
                    if p is not m.current:
                        name = re.sub(r"\\(.)", r"\1", p.name)      # ボタンでは記号の打ち消しがそのまま見える
                        self.add_cheat(f"{name}に盛る"[:80], emoji, 2, kind, target=p)
            elif m.can_cheat(kind):
                self.add_cheat(CHEAT_NAMES[kind], emoji, 2, kind)
        b = ui.Button(label="降参", emoji="🏳️", row=3, custom_id=self.cid("giveup"))
        b.callback = self.give_up
        self.add_item(b)

    def add_cheat(self, label: str, emoji: str, row: int, kind: str, index: int | None = None,
                  target: Player | None = None):
        b = ui.Button(label=label, emoji=emoji, row=row,
                      custom_id=self.cid(kind if index is None else f"{kind}{index}"))
        b.callback = self.cheater(kind, index, target)
        self.add_item(b)

    def cid(self, name: str) -> str:
        return f"nomi:{BOOT}:{secrets.token_hex(4)}:{name}"

    async def claim(self, itx: discord.Interaction) -> bool:
        """押した人が手番かを確かめ、二重押しを防いでボタンを閉じる。"""
        if itx.user.id != self.table.match.current.uid:
            await itx.response.send_message("いまはあなたの番ではありません。", ephemeral=True)
            return False
        return await self.close(itx)

    async def close(self, itx: discord.Interaction) -> bool:
        if self.busy or self.is_finished():
            await itx.response.defer()
            return False
        self.busy = True
        try:
            await itx.response.defer()
        except discord.HTTPException:
            self.busy = False       # 受け付けられなかったので、もう一度押せるように戻す
            raise
        self.stop()
        self.table.edit = itx.edit_original_response
        return True

    def picker(self, index: int):
        async def callback(itx: discord.Interaction):
            if await self.claim(itx):
                round_no = self.table.match.round_no
                await self.table.play_pick(index)
                await self.table.advance(itx, round_no)
        return callback

    def cheater(self, kind: str, index: int | None = None, target: Player | None = None):
        async def callback(itx: discord.Interaction):
            if await self.claim(itx):
                round_no = self.table.match.round_no
                await self.table.play_cheat(kind, index, itx, target)
                await self.table.advance(itx, round_no)
        return callback

    async def give_up(self, itx: discord.Interaction):
        m = self.table.match
        player = next((p for p in m.players if p.uid == itx.user.id), None)
        if player is None:
            return await itx.response.send_message("勝負の参加者ではありません。", ephemeral=True)
        if player.out:
            return await itx.response.send_message("あなたはもう勝負から抜けています。", ephemeral=True)
        stay = [p for p in (m.alive if self.table.trinity else m.sides[m.side(player)])
                if p is not player and not p.out]
        goes_on = len(stay) > (1 if self.table.trinity else 0)
        if player.uid not in self.giving_up:
            self.giving_up.add(player.uid)
            result = ("負けになります" if not goes_on else
                      f"あなたは抜けて、あとは{names(stay)}が{'' if self.table.trinity else '1人で'}続けます")
            return await itx.response.send_message(
                f"本当に降参しますか？　もう一度「降参」を押すと{result}。", ephemeral=True)
        if await self.close(itx):
            round_no, text = m.round_no, f"🏳️ {player.name}はそっとグラスを伏せた。"
            table = (m.glasses, m.labels, m.taken, m.poured)
            m.forfeit(player)
            if m.winner:
                return await self.table.finish(text)
            next_round, m.round_no = m.round_no, round_no
            try:
                self.table.log.append(f"{text}\n{self.table.handover(player)}")
                await self.table.beat()
                if next_round != round_no:      # 巡の最後の人が、飲む前に降参した
                    await self.table.reveal(*table)
            finally:
                m.round_no = next_round
            await self.table.advance(itx, round_no)

    async def on_timeout(self):
        t = self.table
        t.log.append(f"⌛ {t.match.current.name}は席で眠ってしまったようだ。この勝負は流局。")
        await t.reveal(t.match.glasses, t.match.labels, t.match.taken, t.match.poured, slow=False)
        t.log.append(t.slip())
        await t.show(t.embed(title="⌛ 流局", color=GREY))

    async def on_error(self, itx, error, item):
        log.error("勝負の処理中にエラー", exc_info=error)
        if self.is_finished():      # ボタンを閉じたあとの失敗は、続けられないことを伝える
            await itx.followup.send("エラーが起きたため、この勝負は中断しました。")


class ChallengeView(ui.View):
    """挑戦状。相手が受けると能力値の入力に進む。"""

    def __init__(self, challenger: Player, target: discord.abc.User | None, cheats: bool):
        super().__init__(timeout=TIMEOUT)
        self.challenger, self.target, self.cheats = challenger, target, cheats
        self.message_edit = None
        for label, emoji, style, callback in (
            ("受けて立つ", "🍻", discord.ButtonStyle.success, self.accept),
            ("やめておく", None, discord.ButtonStyle.secondary, self.decline),
        ):
            b = ui.Button(label=label, emoji=emoji, style=style,
                          custom_id=f"nomi:{BOOT}:{secrets.token_hex(4)}")
            b.callback = callback
            self.add_item(b)

    async def accept(self, itx: discord.Interaction):
        if itx.user.id == self.challenger.uid:
            return await itx.response.send_message("自分の挑戦は受けられません。", ephemeral=True)
        if self.target and itx.user.id != self.target.id:
            return await itx.response.send_message("この挑戦状は別の人宛てです。", ephemeral=True)
        await itx.response.send_modal(SheetModal(itx.user, self.join))

    async def join(self, itx: discord.Interaction, player: Player):
        if self.is_finished():
            return await itx.response.send_message("この挑戦はもう締め切られました。", ephemeral=True)
        self.stop()
        await itx.response.edit_message(
            content=f"🍻 **{self.challenger.name}** 対 **{player.name}**　勝負成立！",
            embed=None, view=None)
        await start_match(itx, self.challenger, player, cheats=self.cheats)

    async def decline(self, itx: discord.Interaction):
        allowed = {self.challenger.uid} | ({self.target.id} if self.target else set())
        if itx.user.id not in allowed:
            return await itx.response.send_message("この挑戦状は別の人のものです。", ephemeral=True)
        self.stop()
        await itx.response.edit_message(content="🍵 今夜の飲み比べはお流れになった。",
                                        embed=None, view=None)

    async def on_timeout(self):
        try:
            await self.message_edit(content="⌛ 挑戦状の期限が切れた。", embed=None, view=None)
        except discord.HTTPException:
            log.exception("挑戦状を閉じられませんでした")

    async def on_error(self, itx, error, item):
        log.error("挑戦状の処理中にエラー", exc_info=error)


class LobbyView(ui.View):
    """2対1の募集。1人側1席、2人側2席が埋まると始まる。"""

    def __init__(self, host: int, handicap: bool, cheats: bool):
        super().__init__(timeout=TIMEOUT)
        self.host, self.handicap, self.cheats = host, handicap, cheats
        self.solo: Player | None = None
        self.pair: list[Player] = []
        self.message_edit = None
        self.solo_button = self.add_button("1人側で参加", "👤", discord.ButtonStyle.danger, self.joiner("solo"))
        self.pair_button = self.add_button("2人側で参加", "👥", discord.ButtonStyle.success, self.joiner("pair"))
        self.add_button("抜ける・取りやめ", None, discord.ButtonStyle.secondary, self.leave)

    def add_button(self, label, emoji, style, callback) -> ui.Button:
        b = ui.Button(label=label, emoji=emoji, style=style,
                      custom_id=f"nomi:{BOOT}:{secrets.token_hex(4)}")
        b.callback = callback
        self.add_item(b)
        return b

    def is_open(self, seat: str) -> bool:
        return self.solo is None if seat == "solo" else len(self.pair) < 2

    def joined(self, uid: int) -> bool:
        return any(p.uid == uid for p in (self.solo, *self.pair) if p)

    def sit(self, seat: str, player: Player):
        if seat == "solo":
            player.limit_percent = SETTINGS.handicap_percent if self.handicap else 100
            self.solo = player
        else:
            self.pair.append(player)
        self.refresh()

    def stand(self, uid: int):
        if self.solo and self.solo.uid == uid:
            self.solo = None
        self.pair = [p for p in self.pair if p.uid != uid]
        self.refresh()

    def is_full(self) -> bool:
        return self.solo is not None and len(self.pair) == 2

    def refresh(self):
        self.solo_button.disabled = not self.is_open("solo")
        self.pair_button.disabled = not self.is_open("pair")

    @staticmethod
    def seat_text(p: Player | None) -> str:
        if p is None:
            return "（募集中）"
        sheet = f"　CON {p.con}・DEX {p.dex}・INT {p.int_}" if p.is_cpu else ""
        return f"**{p.name}**{'（CPU）' if p.is_cpu else ''}　酔い限界 {p.limit}{sheet}"

    def embed(self) -> discord.Embed:
        rate = SETTINGS.handicap_percent / 100
        cheats = f"あり（1人{SETTINGS.cheat_count}回まで。2杯飲むは数えない）" if self.cheats else "なし"
        e = discord.Embed(title="📜 2対1の飲み比べ", color=AMBER, description=(
            "・並んだ3つのグラスから、両側が交互に1つ選んで飲む\n"
            "・2人側は、1巡ごとに交代で飲む。先攻と後攻は2巡ごとに交代\n"
            "・2人側は、1人がつぶれても相方が続ける。2人ともつぶれたら負け\n"
            f"・ハンデ：**{f'あり（1人側の酔い限界が{rate:g}倍）' if self.handicap else 'なし'}**\n"
            f"・イカサマ：**{cheats}**"))
        e.add_field(name="👤 1人側", value=self.seat_text(self.solo), inline=False)
        e.add_field(name="👥 2人側", inline=False,
                    value="\n".join(self.seat_text(p) for p in (*self.pair, None, None)[:2]))
        return e

    def joiner(self, seat: str):
        async def callback(itx: discord.Interaction):
            if self.joined(itx.user.id):
                return await itx.response.send_message("もう席についています。", ephemeral=True)

            async def done(modal_itx: discord.Interaction, player: Player):
                await self.join(modal_itx, seat, player)
            await itx.response.send_modal(SheetModal(itx.user, done))
        return callback

    async def join(self, itx: discord.Interaction, seat: str, player: Player):
        if self.is_finished() or not self.is_open(seat) or self.joined(player.uid):
            return await itx.response.send_message("その席はもう埋まったか、募集が終わっています。", ephemeral=True)
        self.sit(seat, player)
        self.message_edit = itx.edit_original_response
        if not self.is_full():
            return await itx.response.edit_message(embed=self.embed(), view=self)
        await self.begin(itx, itx.response.edit_message, view=None)

    async def begin(self, itx: discord.Interaction, show, **kw):
        """席が埋まったので勝負を始める。show は顔ぶれを見せる方法（新しく送るか、募集を書き換えるか）。"""
        self.stop()
        await show(content=f"🍻 **{self.solo.name}** 対 **{names(self.pair)}**　2対1の勝負成立！",
                   embed=self.embed(), **kw)
        await start_match(itx, self.solo, *self.pair, cheats=self.cheats)

    async def leave(self, itx: discord.Interaction):
        uid = itx.user.id
        if uid == self.host:
            self.stop()
            return await itx.response.edit_message(content="🍵 今夜の勝負はお流れになった。",
                                                   embed=None, view=None)
        if not self.joined(uid):
            return await itx.response.send_message("まだ席についていません。", ephemeral=True)
        self.stand(uid)
        self.message_edit = itx.edit_original_response
        await itx.response.edit_message(embed=self.embed(), view=self)

    async def on_timeout(self):
        try:
            await self.message_edit(content="⌛ 募集の期限が切れた。", embed=None, view=None)
        except discord.HTTPException:
            log.exception("募集を閉じられませんでした")

    async def on_error(self, itx, error, item):
        log.error("募集の処理中にエラー", exc_info=error)


class TrinityLobby(LobbyView):
    """1対1対1の募集。3席が埋まると始まる。"""

    def __init__(self, host: int, cheats: bool):
        ui.View.__init__(self, timeout=TIMEOUT)
        self.host, self.cheats = host, cheats
        self.seats: list[Player] = []
        self.message_edit = None
        self.add_button("参加する", "🔱", discord.ButtonStyle.success, self.joiner(""))
        self.add_button("抜ける・取りやめ", None, discord.ButtonStyle.secondary, self.leave)

    def is_open(self, seat: str) -> bool:
        return len(self.seats) < 3

    def joined(self, uid: int) -> bool:
        return any(p.uid == uid for p in self.seats)

    def sit(self, seat: str, player: Player):
        self.seats.append(player)

    def stand(self, uid: int):
        self.seats = [p for p in self.seats if p.uid != uid]

    def is_full(self) -> bool:
        return not self.is_open("")

    def embed(self) -> discord.Embed:
        cheats = f"あり（1人{SETTINGS.cheat_count}回まで。2杯飲むは数えない）" if self.cheats else "なし"
        e = discord.Embed(title="🔱 トリニティバトル（1対1対1）", color=AMBER, description=(
            "・3人全員が敵どうし。最後まで残った1人が勝ち\n"
            "・4つのグラスから、順番に1つずつ選んで飲む\n"
            "・1人つぶれたら、残った2人の一騎打ち（グラスは3つ）\n"
            "・先に飲む人は1巡ごとに交代\n"
            f"・イカサマ：**{cheats}**"))
        e.add_field(name="🪑 席", inline=False,
                    value="\n".join(self.seat_text(p) for p in (*self.seats, None, None, None)[:3]))
        return e

    async def begin(self, itx: discord.Interaction, show, **kw):
        self.stop()
        await show(content=f"🔱 **{'** 対 **'.join(p.name for p in self.seats)}**　トリニティバトル開始！",
                   embed=self.embed(), **kw)
        await start_match(itx, *self.seats, cheats=self.cheats, rule=Trinity)


class SheetModal(ui.Modal, title="飲み比べ：能力値の入力"):
    """名前と能力値を入力する。前回の値が初期値になる。"""

    def __init__(self, user: discord.abc.User, done):
        super().__init__(timeout=TIMEOUT)
        self.done = done
        old = load_sheets().get(str(user.id), {})
        self.name_in = ui.TextInput(label="名前（探索者名など）", max_length=20,
                                    default=old.get("name") or user.display_name[:20])
        self.add_item(self.name_in)
        self.stats: dict[str, ui.TextInput] = {}
        labels = {"con": "CON（酔い限界 = CON×5）", "dex": "DEX（薄める・盛るの腕）",
                  "int": "INT（お酒を見抜く・相手のイカサマを看破）"}
        for key, label in labels.items():
            field = ui.TextInput(label=label, max_length=2, placeholder="1〜99の数字",
                                 default=str(old[key]) if key in old else None)
            self.stats[key] = field
            self.add_item(field)

    async def on_submit(self, itx: discord.Interaction):
        values = {}
        for key, field in self.stats.items():
            text = field.value.strip()
            if not text.isdecimal() or not 1 <= int(text) <= 99:
                return await itx.response.send_message(
                    f"{key.upper()} は1〜99の数字で入力してください。もう一度やり直せます。", ephemeral=True)
            values[key] = int(text)
        raw_name = " ".join(self.name_in.value.split()) or itx.user.display_name[:20]
        try:
            save_sheet(itx.user.id, {"name": raw_name, **values})
        except OSError:
            log.exception("能力値を保存できませんでした")
        name = discord.utils.escape_markdown(raw_name)
        await self.done(itx, Player(itx.user.id, name, values["con"], values["dex"], values["int"]))

    async def on_error(self, itx, error):
        log.error("入力の処理中にエラー", exc_info=error)


async def start_cpu_match(itx: discord.Interaction, player: Player, cpu: Player, cheats: bool):
    await itx.response.send_message(
        f"🍻 **{player.name}** 対 **{cpu.name}**（CPU：CON {cpu.con}・DEX {cpu.dex}・INT {cpu.int_}）　勝負成立！")
    await start_match(itx, player, cpu, cheats=cheats)


async def start_match(itx: discord.Interaction, *players: Player, cheats: bool, rule: type[Match] = Match):
    table = Table(rule(players, SETTINGS, DRINKS, cheats))
    await table.advance(itx, last_round=0)


def make_cpus(count: int, name: str | None, con: int | None, dex: int | None, int_: int | None) -> list[Player]:
    """CPU を count 人作る。能力値は、空欄なら1人ずつダイスで決まる。"""
    name = discord.utils.escape_markdown(" ".join((name or "").split()))
    labels = (name or "酒場の常連", f"{name}の相棒" if name else "酒場の用心棒")
    # 見抜いた結果は番号ごとに覚えるので、2人目は別の番号にする
    return [game.make_cpu(-i if i else bot.user.id, random.SystemRandom(), labels[i], con, dex, int_)
            for i in range(count)]


# --- コマンド ---
class Bot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents(guilds=True),
                         allowed_mentions=discord.AllowedMentions.none())
        self.tree = app_commands.CommandTree(self)
        self.synced: set[int] = set()

    async def setup_hook(self):
        # コマンドはサーバーごとに登録する（すぐ反映される）。共通の登録が残ると二重に並ぶので消す
        await self.http.bulk_upsert_global_commands(self.application_id, [])

    async def sync_guild(self, guild: discord.abc.Snowflake):
        if guild.id in self.synced:
            return
        self.tree.copy_global_to(guild=guild)
        try:
            commands = await self.tree.sync(guild=guild)
        except discord.HTTPException:
            log.exception("コマンドを登録できませんでした。招待リンクから入れ直してください")
            return
        self.synced.add(guild.id)
        log.info("コマンドを登録しました: %s", "、".join(f"/{c.name}" for c in commands))

    async def on_guild_join(self, guild: discord.Guild):
        await self.sync_guild(guild)

    async def on_ready(self):
        for guild in self.guilds:
            await self.sync_guild(guild)
        log.info("起動しました: %s（%dサーバー）", self.user, len(self.guilds))
        if not self.guilds:
            log.info("招待リンク: %s", discord.utils.oauth_url(
                self.user.id, scopes=("bot", "applications.commands")))

    async def on_interaction(self, itx: discord.Interaction):
        """再起動前に出したボタンが押されたときの案内。"""
        cid = (itx.data or {}).get("custom_id", "")
        if (itx.type is discord.InteractionType.component and cid.startswith("nomi:")
                and cid.split(":")[1] != BOOT):
            await itx.response.send_message(
                "BOTが再起動したため、この勝負は続けられません。もう一度 `/飲み比べ` から始めてください。",
                ephemeral=True)


bot = Bot()


@bot.tree.command(name="飲み比べ", description="お酒の飲み比べを挑む。先に酔い限界（CON×5）を超えたら負け")
@app_commands.describe(相手="対戦相手。空欄なら誰でも受けられる。このBOTを選ぶとCPU戦",
                       イカサマ=f"最初はあり（1人{SETTINGS.cheat_count}回まで）。False にするとイカサマなしの勝負になる")
@app_commands.guild_only()
async def challenge(itx: discord.Interaction, 相手: discord.User | None = None, イカサマ: bool = True):
    target, cheats = 相手, イカサマ
    vs_cpu = target is not None and target.id == bot.user.id
    if target and target.id == itx.user.id:
        return await itx.response.send_message("自分とは勝負できません。", ephemeral=True)
    if target and target.bot and not vs_cpu:
        return await itx.response.send_message("そのBOTはお酒が飲めません。", ephemeral=True)

    async def ready(modal_itx: discord.Interaction, player: Player):
        if vs_cpu:
            cpu = game.make_cpu(bot.user.id, random.SystemRandom())
            return await start_cpu_match(modal_itx, player, cpu, cheats)
        view = ChallengeView(player, target, cheats)
        e = discord.Embed(title="📜 飲み比べの挑戦状", color=AMBER, description=(
            f"**{player.name}**（酔い限界 {player.limit}）が飲み比べの相手を求めている！\n\n"
            "・並んだ3つのグラスから、交互に1つ選んで飲む\n"
            "・先攻と後攻は1巡ごとに交代\n"
            "・酔いが自分の限界（CON×5）を超えたら負け\n"
            f"・イカサマ：**{f'あり（1人{SETTINGS.cheat_count}回まで。2杯飲むは数えない）' if cheats else 'なし'}**"))
        view.message_edit = modal_itx.edit_original_response
        await modal_itx.response.send_message(
            content=f"<@{target.id}>" if target else None, embed=e, view=view,
            allowed_mentions=discord.AllowedMentions(users=True))

    await itx.response.send_modal(SheetModal(itx.user, ready))


@bot.tree.command(name="cpu戦", description="名前と能力値を決めたCPUと飲み比べる。空欄の能力値はダイスで決まる")
@app_commands.rename(cpu_name="名前", con="con", dex="dex", int_="int")
@app_commands.describe(cpu_name="CPUの名前（空欄なら「酒場の常連」）", con="CPUのCON（酔い限界 = CON×5）",
                       dex="CPUのDEX（薄める・盛るの腕）", int_="CPUのINT（見抜く・看破）",
                       イカサマ="False にするとイカサマなしの勝負になる")
@app_commands.guild_only()
async def cpu_battle(itx: discord.Interaction,
                     cpu_name: app_commands.Range[str, 1, 20] | None = None,
                     con: app_commands.Range[int, 1, 99] | None = None,
                     dex: app_commands.Range[int, 1, 99] | None = None,
                     int_: app_commands.Range[int, 1, 99] | None = None,
                     イカサマ: bool = True):
    name = discord.utils.escape_markdown(" ".join((cpu_name or "").split()))
    cpu = game.make_cpu(bot.user.id, random.SystemRandom(), name, con, dex, int_)

    async def ready(modal_itx: discord.Interaction, player: Player):
        await start_cpu_match(modal_itx, player, cpu, イカサマ)

    await itx.response.send_modal(SheetModal(itx.user, ready))


@bot.tree.command(name="2対1", description="1人対2人で飲み比べる。1人側はCPUでもPLでもよい")
@app_commands.rename(solo="1人側", cpu_name="cpu名前", con="cpu_con", dex="cpu_dex", int_="cpu_int")
@app_commands.describe(solo="1人側で飲む人", ハンデ="最初はあり（1人側の酔い限界が増える）。False にするとハンデなし",
                       イカサマ="False にするとイカサマなしの勝負になる",
                       cpu_name="CPUの名前（空欄なら「酒場の常連」）",
                       con="CPUのCON（空欄ならダイス）",
                       dex="CPUのDEX（空欄ならダイス）", int_="CPUのINT（空欄ならダイス）")
@app_commands.choices(solo=[
    app_commands.Choice(name="CPU（自分は2人側。相方を1人募集）", value="cpu"),
    app_commands.Choice(name="自分（2人側を2人募集）", value="me"),
    app_commands.Choice(name="自分（相手はCPU2人。すぐ始まる）", value="duo"),
    app_commands.Choice(name="募集する（自分は2人側。相方と相手を募集）", value="open")])
@app_commands.guild_only()
async def two_on_one(itx: discord.Interaction, solo: str, ハンデ: bool = True, イカサマ: bool = True,
                     cpu_name: app_commands.Range[str, 1, 20] | None = None,
                     con: app_commands.Range[int, 1, 99] | None = None,
                     dex: app_commands.Range[int, 1, 99] | None = None,
                     int_: app_commands.Range[int, 1, 99] | None = None):
    async def ready(modal_itx: discord.Interaction, player: Player):
        view = LobbyView(player.uid, ハンデ, イカサマ)
        if solo == "duo":       # 人を待たないので、募集せずに始める
            view.sit("solo", player)
            for cpu in make_cpus(2, cpu_name, con, dex, int_):
                view.sit("pair", cpu)
            return await view.begin(modal_itx, modal_itx.response.send_message)
        if solo == "cpu":
            view.sit("solo", *make_cpus(1, cpu_name, con, dex, int_))
        view.sit("solo" if solo == "me" else "pair", player)
        view.message_edit = modal_itx.edit_original_response
        await modal_itx.response.send_message(embed=view.embed(), view=view)

    await itx.response.send_modal(SheetModal(itx.user, ready))


@bot.tree.command(name="トリニティ", description="3人全員が敵どうしの飲み比べ（1対1対1）。最後まで残った1人が勝ち")
@app_commands.rename(cpus="cpu人数", cpu_name="cpu名前", con="cpu_con", dex="cpu_dex", int_="cpu_int")
@app_commands.describe(cpus="CPUを何人入れるか（0〜2）。2人ならすぐ始まる。空欄なら3人とも人",
                       イカサマ="False にするとイカサマなしの勝負になる",
                       cpu_name="CPUの名前（空欄なら「酒場の常連」）", con="CPUのCON（空欄ならダイス）",
                       dex="CPUのDEX（空欄ならダイス）", int_="CPUのINT（空欄ならダイス）")
@app_commands.guild_only()
async def trinity(itx: discord.Interaction, cpus: app_commands.Range[int, 0, 2] = 0, イカサマ: bool = True,
                  cpu_name: app_commands.Range[str, 1, 20] | None = None,
                  con: app_commands.Range[int, 1, 99] | None = None,
                  dex: app_commands.Range[int, 1, 99] | None = None,
                  int_: app_commands.Range[int, 1, 99] | None = None):
    async def ready(modal_itx: discord.Interaction, player: Player):
        view = TrinityLobby(player.uid, イカサマ)
        for p in (player, *make_cpus(cpus, cpu_name, con, dex, int_)):
            view.sit("", p)
        if view.is_full():      # 人を待たないので、募集せずに始める
            return await view.begin(modal_itx, modal_itx.response.send_message)
        view.message_edit = modal_itx.edit_original_response
        await modal_itx.response.send_message(embed=view.embed(), view=view)

    await itx.response.send_modal(SheetModal(itx.user, ready))


def record_embed(name: str, r: dict) -> discord.Embed:
    e = discord.Embed(title=f"📒 {name} の戦績", color=AMBER)
    if not r:
        e.description = "まだ記録がありません。"
        return e
    for key, label in (("pvp", "👥 対人戦"), ("cpu", "🤖 CPU戦"), ("team", "⚔️ 2対1"),
                       ("trinity", "🔱 トリニティ")):
        win, lose = r.get(key, [0, 0])
        rate = f"（勝率 {win * 100 // (win + lose)}%）" if win + lose else ""
        e.add_field(name=label, value=f"**{win}勝 {lose}敗**{rate}")
    best = f"\nいちばん効いた酒：{r['best'][0]} +{r['best'][1]}" if r.get("best") else ""
    e.add_field(name="🍶 通算", inline=False,
                value=f"{r['cups']:,}杯　飲み代 {r['yen']:,}円{best}")
    rows = [f"{x['date']}　{'⭕' if x['won'] else '❌'}　{x['me']} 対 {x['foe']}{'（CPU）' if x['cpu'] else ''}"
            for x in r["recent"]]
    size = len(rows) if len("\n".join(rows)) <= 1024 else 5     # Discord の1欄の上限を超えるなら分ける
    for i in range(0, len(rows), size):
        e.add_field(name="\u200b" if i else f"🕘 過去{storage.RECENT}戦", inline=False,
                    value="\n".join(rows[i:i + size]))
    return e


@bot.tree.command(name="戦績", description="飲み比べの戦績を見る")
@app_commands.describe(相手="見たい人。空欄なら自分")
@app_commands.guild_only()
async def show_record(itx: discord.Interaction, 相手: discord.User | None = None):
    user = 相手 or itx.user
    try:
        r = storage.load(RECORDS_FILE).get(str(user.id), {})
    except OSError:
        log.exception("戦績を読めませんでした")
        return await itx.response.send_message("戦績を読み込めませんでした。", ephemeral=True)
    await itx.response.send_message(embed=record_embed(discord.utils.escape_markdown(user.display_name), r))


LIST_ROWS = 35      # お酒リストの1通に載せる数


@bot.tree.command(name="お酒リスト", description="飲み比べに出てくるお酒の一覧")
async def drink_list(itx: discord.Interaction):
    rows = [f"{full_name(d)}　`{strength_text(d)}`　{d.price:,}円"
            for d in sorted(DRINKS, key=lambda d: (d.rare, d.strength.average))]
    # 絵文字や太字が多すぎると、Discord の画面では字数の上限より手前で表示が切れるので、行数で分ける
    pages = ["\n".join(rows[i:i + LIST_ROWS]) for i in range(0, len(rows), LIST_ROWS)]
    for i, page in enumerate(pages):
        send = itx.followup.send if i else itx.response.send_message
        await send(ephemeral=True, embed=discord.Embed(
            title=f"🍾 お酒リスト（全{len(DRINKS)}種）{i + 1}/{len(pages)}", description=page, color=AMBER))


REPO = "https://github.com/siomiaki/tamago/blob/main"


def help_embed() -> discord.Embed:
    s = SETTINGS
    e = discord.Embed(title="📖 飲み比べの遊び方", color=AMBER, description=(
        "3つのグラスから交互に1つ選んで飲み、先に酔い限界（CON×5）を**超えた**ほうが負け。"))
    e.add_field(name="🍻 コマンド", inline=False, value=(
        "`/飲み比べ` 挑戦状を出す。相手を空欄にすると誰でも受けられる\n"
        "`/cpu戦` CPUと戦う。名前と能力値も決められる\n"
        "`/2対1` 1人対2人の勝負。CPU2人を1人で相手にもできる\n"
        "`/トリニティ` 3人全員が敵どうしの勝負（1対1対1）。CPUも入れられる\n"
        "`/戦績` 勝敗と過去の勝負を見る\n"
        "`/お酒リスト` お酒と酔い度、値段の一覧\n"
        "`/アップデート` 最近の更新内容\n"
        "`/help` この説明"))
    e.add_field(name="🥃 流れ", inline=False, value=(
        "1. 名前と CON・DEX・INT を入力する\n"
        "2. 先攻、後攻の順にグラスを1つずつ選んで飲む。グラスの名前は中身と関係ない\n"
        "3. お酒の酔い度のダイスを振り、出た目だけ酔いがたまる\n"
        "4. 2人が飲み終えると、3杯の正体がわかる\n"
        "5. 先攻と後攻を入れ替えて、次の巡へ\n"
        f"{TIMEOUT / 60:g}分間操作がないと流局。「降参」は2回押すと成立"))
    e.add_field(name=f"🃏 イカサマ（1つの勝負で1人{s.cheat_count}回まで）", inline=False, value=(
        "自分の番の、飲む前に使える。失敗しても1回に数える\n"
        "・**見抜く** INT×5%で成功。グラス1つの正体が自分だけにわかる\n"
        f"・**薄める** 自分の次の1杯の酔いが{s.dilute_percent}%になる\n"
        "・**盛る** 自分の次の1杯を飲まずに、相手の次の1杯へ入れる\n"
        "・**2杯飲む** 先攻だけ。2杯飲み、残った1杯を相手に飲ませる。必ず成功し、回数に数えない\n"
        f"「薄める」「盛る」は {50 - s.cheat_bonus}＋（相手のINT−自分のDEX）×5% で見破られ、"
        f"罰杯で酔い +{s.penalty_dice}"))
    e.add_field(name="⚔️ 2対1", inline=False, value=(
        "2人側は1巡ごとに交代で飲み、1人がつぶれても相方が続ける。"
        f"ハンデありなら、1人側の酔い限界が{s.handicap_percent / 100:g}倍になる"))
    e.add_field(name="🔱 トリニティ（1対1対1）", inline=False, value=(
        "4つのグラスから順番に選んで飲み、最後まで残った1人が勝ち。1人つぶれたら残る2人の一騎打ち。"
        "「盛る」は相手を選べ、見破るのはねらわれた人。「薄める」を見破るのは、残っている中でINTがいちばん高い相手"))
    e.add_field(name="📄 規約", inline=False, value=(
        f"[利用規約]({REPO}/TERMS.md)　[プライバシーポリシー]({REPO}/PRIVACY.md)"))
    return e


def updates_embed() -> discord.Embed:
    e = discord.Embed(title="📢 アップデート情報", color=AMBER)
    for u in SETTINGS.updates[:5]:
        e.add_field(name=f"{u['date']}　{u['title']}", inline=False,
                    value="\n".join(f"・{x}" for x in u["items"]))
    if not e.fields:
        e.description = "まだお知らせはありません。"
    return e


@bot.tree.command(name="help", description="飲み比べの遊び方とコマンドの説明を見る")
async def show_help(itx: discord.Interaction):
    await itx.response.send_message(embed=help_embed(), ephemeral=True)


@bot.tree.command(name="アップデート", description="飲み比べBOTの最近の更新内容を見る")
async def show_updates(itx: discord.Interaction):
    await itx.response.send_message(embed=updates_embed(), ephemeral=True)


def read_token() -> str:
    token = os.environ.get("NOMIKURABE_TOKEN", "")
    file = HERE / "token.txt"
    if not token and file.exists():
        token = file.read_text(encoding="utf-8-sig")
    return token.strip()


def stop(message: str):
    """設定の問題で終了する。終了コード2のとき start.bat は再起動しない。"""
    print(message)
    sys.exit(2)


def main():
    token = read_token()
    if not token:
        stop("BOTのトークンがありません。このフォルダに token.txt を作り、トークンだけを1行で書いてください。"
             "クラウドで動かす場合は、環境変数 NOMIKURABE_TOKEN に設定してください。"
             "取得手順は README.md にあります。")
    lock = socket.socket()          # 二重起動の防止。終了すると自動で外れる
    try:
        lock.bind(("127.0.0.1", 47653))
    except OSError:
        stop("BOTはすでに起動しています。")
    try:
        bot.run(token, root_logger=True)
    except discord.LoginFailure:
        stop("トークンが正しくありません。token.txt を確認してください。")


if __name__ == "__main__":
    main()
