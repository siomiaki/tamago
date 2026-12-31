import asyncio
import dataclasses
import random
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import bot
import game
import storage
from game import Dice, GameError, Match, Player, Trinity
from narrator import Narrator


def match(seed=1, con=(10, 10), cheats=False, **kw):
    a, b = Player(1, "A", con[0], **kw), Player(2, "B", con[1], **kw)
    return Match((a, b), bot.SETTINGS, bot.DRINKS, cheats, random.Random(seed))


class RuleTest(unittest.TestCase):
    def test_dice(self):
        self.assertEqual(str(Dice.parse("1d6+2")), "1d6+2")
        self.assertEqual(Dice.parse(5).roll(random), 5)
        for bad in ("", "d", "1d", "1d6+", "abc", "0d6", "1d0", "+3x"):
            with self.assertRaises(ValueError, msg=bad):
                Dice.parse(bad)

    def test_drinks(self):
        self.assertEqual(len({d.name for d in bot.DRINKS}), 100)
        self.assertEqual(sum(d.rare for d in bot.DRINKS), 10)
        mixed = next(d for d in bot.DRINKS if d.name == "米焼酎のお湯割り")
        self.assertEqual((str(mixed.strength), mixed.price, len(mixed.lines)), ("2d6+2", 550, 6))
        self.assertFalse([(a, d.name) for a in bot.SETTINGS.aliases for d in bot.DRINKS if d.name in a])
        self.assertTrue(all(d.price > 0 for d in bot.DRINKS))
        n = Narrator.load()
        for text in [d.taste for d in bot.DRINKS] + [x for d in bot.DRINKS for x in d.lines] + list(bot.SETTINGS.aliases) + [x for t in n.tiers for x in t["lines"]]:
            self.assertEqual(n.clean(text), text)       # 種類の名前や台詞が混ざっていない

    def test_lines_vary(self):
        n = Narrator.load()
        self.assertFalse(n.enabled)         # 最初の設定では通信しない
        lines = [x for d in bot.DRINKS for x in d.lines]
        self.assertEqual(len(set(lines)), len(lines))
        n._request = AsyncMock()
        for d in bot.DRINKS:
            for gained in (1, 6, 10, 16, 30):
                texts = [asyncio.run(n.drink(gained, d)) for _ in range(12)]
                self.assertGreaterEqual(len(set(texts)), 3)
                self.assertTrue(all(a != b for a, b in zip(texts, texts[1:])))
                self.assertLessEqual(max(map(len, texts)), 90)
        n._request.assert_not_awaited()

    def test_rare(self):
        def rounds(percent):
            m = match(con=(99, 99))
            m.settings = dataclasses.replace(m.settings, rare_percent=percent)
            for _ in range(4000):
                m._deal()
                self.assertEqual(len({d.name for d in m.glasses}), 3)
                yield sum(d.rare for d in m.glasses)
        self.assertEqual(set(rounds(0)), {0})
        self.assertEqual(set(rounds(100)), {1})
        self.assertAlmostEqual(sum(rounds(10)) / 4000, 0.1, delta=0.02)

    def test_turn_order_alternates(self):
        m = match(con=(99, 99))
        first = m.current
        m.pick(0)
        self.assertIsNot(m.current, first)
        with self.assertRaises(GameError):
            m.pick(0)
        second = m.current
        m.pick(1)
        self.assertEqual(m.round_no, 2)
        self.assertIs(m.current, second)

    def test_labels_change_every_round(self):
        m = match(con=(99, 99))
        old = m.labels
        self.assertEqual(len(set(old)), 3)
        m.pick(0)
        self.assertIs(m.labels, old)
        m.pick(1)
        self.assertFalse(set(old) & set(m.labels))

    def test_exact_limit_is_safe(self):
        m = match()
        p = m.current
        m._add(p, p.limit)
        self.assertIsNone(m.winner)
        m._add(p, 1)
        self.assertIs(m.winner, m.opponent(p))
        with self.assertRaises(GameError):
            m.pick(0)

    def test_dilute_and_pour(self):
        with patch.object(Match, "detect_chance", return_value=0):
            m = match(con=(99, 99), cheats=True)
            p, q = m.current, m.opponent(m.current)
            m.cheat("dilute")
            for kind in ("dilute", "pour"):
                with self.assertRaises(GameError):
                    m.cheat(kind)
            r = m.pick(0)
            self.assertEqual((p.cheats_left, r.gained), (2, (r.rolled + 1) // 2))
            m.cheat("pour")
            r = m.pick(1)
            self.assertTrue(r.poured)
            self.assertEqual((q.drunk, p.spiked), (0, r.rolled))
            self.assertIs(m.current, q)             # 次の巡は q が先攻
            m.pick(0)
            r2 = m.pick(1)
            self.assertEqual((r2.player, r2.gained), (p, r.rolled + r2.rolled))
        with patch.object(Match, "detect_chance", return_value=100):
            m = match(con=(99, 99), cheats=True)
            p = m.current
            r = m.cheat("pour")
            self.assertEqual(p.drunk, r.penalty)
            self.assertGreater(r.penalty, 0)
            self.assertFalse(p.pouring)

    def test_appraise(self):
        m = match(cheats=True, int_=19)
        p = m.current
        m.rng = NS(randint=lambda a, b: 95)
        self.assertTrue(m.cheat("appraise", 1).success)
        m.rng = NS(randint=lambda a, b: 96)
        self.assertFalse(m.cheat("appraise", 2).success)
        self.assertEqual((m.known[p.uid], p.drunk), ({1}, 0))
        m.cheat("appraise", 0)
        with self.assertRaises(GameError):          # 合計3回まで
            m.cheat("appraise", 0)

    def test_double(self):
        m = match(con=(99, 99), cheats=True)
        p, q = m.current, m.opponent(m.current)
        self.assertFalse(match().can_cheat("double"))       # イカサマなしの勝負では使えない
        p.cheats_left = 0
        self.assertFalse(m.can_cheat("appraise"))
        m.cheat("double")                           # 使い切っていても使え、回数は減らない
        self.assertEqual(p.cheats_left, 0)
        with self.assertRaises(GameError):          # 同じ巡に重ねては使えない
            m.cheat("double")
        m.pick(0)
        self.assertIs(m.current, p)
        m.pick(2)
        self.assertIs(m.current, q)
        self.assertFalse(m.can_cheat("double"))     # 後攻は使えない
        for i in (0, 2):
            with self.assertRaises(GameError):
                m.pick(i)
        m.pick(1)
        self.assertEqual((m.round_no, m.double), (2, False))
        m.pick(0)
        self.assertFalse(m.can_cheat("double"))


def trio(seed=1, con=99, cheats=False, **kw):
    ps = [Player(i, n, con, **kw) for i, n in ((1, "S"), (2, "A"), (3, "B"))]
    return Match(tuple(ps), bot.SETTINGS, bot.DRINKS, cheats, random.Random(seed)), *ps


def step(m, side):
    """side の番になるまで進める。"""
    while m.side(m.current) != side:
        m.pick(next(i for i in range(3) if i not in m.taken))


class TeamRuleTest(unittest.TestCase):
    def test_pair_alternates(self):
        for seed in range(6):
            m, s, a, b = trio(seed)
            order = []
            for _ in range(12):
                order.append(m.current.name)
                m.pick(next(i for i in range(3) if i not in m.taken))
            for i in range(0, 12, 2):
                self.assertIn("S", order[i:i + 2])          # 1人側は毎巡飲む
            self.assertEqual([x for x in order if x != "S"], ["A", "B"] * 3)
            self.assertEqual({"A", "B", "S"}, set(order[::2]))      # 全員に先攻が回る

    def test_partner_continues(self):
        m, s, a, b = trio()
        step(m, 1)
        self.assertIs(m.current, a)
        a.drunk = a.limit
        m.pick(next(i for i in range(3) if i not in m.taken))
        self.assertTrue(a.out)
        self.assertIsNone(m.winner)
        for _ in range(4):
            step(m, 1)
            self.assertIs(m.current, b)
            m.pick(next(i for i in range(3) if i not in m.taken))
        step(m, 1)
        b.drunk = b.limit
        m.pick(next(i for i in range(3) if i not in m.taken))
        self.assertIs(m.winner, s)
        self.assertEqual((m.won(s), m.won(a), m.won(b)), (True, False, False))

    def test_solo_loses_and_fallen_partner_wins(self):
        m, s, a, b = trio()
        m.forfeit(a)
        self.assertIsNone(m.winner)
        m.forfeit(s)
        self.assertIs(m.winner, b)
        self.assertEqual((m.won(s), m.won(a), m.won(b)), (False, True, True))

    def test_handover_on_same_turn(self):
        for kind in ("penalty", "double", "forfeit"):
            m, s, a, b = trio(cheats=True)
            while not (m.current is a and m.turn == 0):
                m.pick(next(i for i in range(3) if i not in m.taken))
            a.drunk = a.limit
            if kind == "penalty":
                with patch.object(Match, "detect_chance", return_value=100):
                    m.cheat("dilute")
            elif kind == "double":
                m.cheat("double")
                m.pick(0)
            else:
                m.forfeit(a)
            self.assertEqual((m.current, m.turn, m.winner), (b, 0, None))   # 同じ番を相方が引き継ぐ
            free = [i for i in range(3) if i not in m.taken]
            m.pick(free[0])
            self.assertEqual((m.current, m.turn, len(m.taken)), (s, 1, 2 if kind == "double" else 1))

    def test_pour_hits_next_drinker(self):
        for turn in (0, 1):
            m, s, a, b = trio(cheats=True)
            while not (m.current is s and m.turn == turn):
                m.pick(next(i for i in range(3) if i not in m.taken))
            target = m.opponent(s)
            with patch.object(Match, "detect_chance", return_value=0):
                m.cheat("pour")
            r = m.pick(next(i for i in range(3) if i not in m.taken))
            self.assertEqual(target.spiked, r.rolled)
            step(m, 1)
            self.assertIs(m.current, target)


def three(seed=1, con=99, cheats=False, **kw):
    ps = [Player(i, n, con, **kw) for i, n in ((1, "A"), (2, "B"), (3, "C"))]
    return Trinity(tuple(ps), bot.SETTINGS, bot.DRINKS, cheats, random.Random(seed)), *ps


class TrinityRuleTest(unittest.TestCase):
    def test_order(self):
        for seed in range(6):
            m, *ps = three(seed)
            leads = []
            for n in range(1, 7):
                self.assertEqual((m.round_no, len(m.glasses), len(set(m.labels))), (n, 4, 4))
                names = [p.name for p in m.order]
                self.assertIn("".join(names), ("ABC", "BCA", "CAB"))
                leads.append(names[0])
                for turn in range(3):
                    self.assertEqual((m.turn, m.current.name), (turn, names[turn]))
                    m.pick(m.free[-1])
            self.assertEqual(set(leads[:3]), {"A", "B", "C"})
            self.assertEqual(leads[:3], leads[3:])

    def test_leaving(self):
        for turn in range(3):
            for how in ("drink", "penalty", "forfeit", "double"):
                if how == "double" and turn:
                    continue
                m, *_ = three(turn, cheats=True)
                for _ in range(turn):
                    m.pick(m.free[0])
                p, rest = m.current, m.waiting()
                p.drunk = p.limit
                if how == "penalty":
                    with patch.object(Trinity, "detect_chance", return_value=100):
                        m.cheat("dilute")
                elif how == "forfeit":
                    m.forfeit(p)
                else:
                    if how == "double":
                        m.cheat("double")
                    m.pick(m.free[0])
                self.assertTrue(p.out)
                self.assertIsNone(m.winner)
                self.assertFalse(any(x is p for x in m.order))
                if rest:        # 残りの人が、同じ巡を続ける
                    self.assertEqual((m.round_no, len(m.glasses)), (1, 4))
                    self.assertIs(m.current, rest[0])
                    self.assertEqual(m.turn, turn + (how in ("drink", "double")))
                    while m.round_no == 1:
                        m.pick(m.free[0])
                self.assertEqual((m.round_no, m.turn, len(m.order), len(m.glasses)), (2, 0, 2, 3))
                first = m.current
                m.pick(0), m.pick(1)
                self.assertIsNot(m.current, first)      # 一騎打ちでも先攻は1巡ごとに交代
                last = m.current
                m.forfeit(m.waiting()[0])
                self.assertIs(m.winner, last)
                self.assertEqual(sum(map(m.won, m.players)), 1)

    def test_forfeit_out_of_turn(self):
        m, *_ = three()
        cur, second, third = m.order
        m.forfeit(second)
        self.assertEqual((m.current, m.turn), (cur, 0))
        m.pick(0)
        self.assertIs(m.current, third)

    def test_cheats(self):
        m, *_ = three(cheats=True)
        p, q, r = m.order
        q.int_, r.int_ = 5, 18
        self.assertIs(m.watcher(p, "dilute"), r)        # いちばん勘の鋭い人が見張る
        self.assertIs(m.watcher(p, "pour", q), q)
        self.assertLess(m.detect_chance(p, q), m.detect_chance(p))
        with self.assertRaises(GameError):
            m.cheat("pour", target=p)
        self.assertEqual(p.cheats_left, 3)
        with patch.object(Trinity, "detect_chance", return_value=0):
            m.cheat("pour", target=r)
        res = m.pick(0)
        self.assertEqual((res.target, r.spiked, q.spiked, p.drunk), (r, res.rolled, 0, 0))
        m.pick(1)
        self.assertEqual(m.pick(2).spiked, res.rolled)
        # ねらった相手が先に降参したら、残った相手に入る
        p = m.current
        a, b = m.waiting()
        with patch.object(Trinity, "detect_chance", return_value=0):
            m.cheat("pour", target=a)
        m.forfeit(a)
        self.assertIs(m.pick(0).target, b)

    def test_double(self):
        m, *_ = three(cheats=True)
        p, q, r = m.order
        m.cheat("double")
        m.pick(0), m.pick(1)
        self.assertEqual((m.current, len(m.free)), (q, 2))
        self.assertFalse(m.can_cheat("double"))
        m.pick(2)
        self.assertEqual((m.current, m.free), (r, [3]))
        m.pick(3)
        self.assertEqual(m.round_no, 2)


class Screen:
    """Discord の代わりに、送られた画面と押せるボタンを覚える。"""

    def __init__(self):
        self.view, self.embed, self.sent, self.private = None, None, 0, []

    async def edit(self, embed=None, view=None, **kw):
        self.embed, self.view = embed, view
        assert len(embed) <= 6000

    async def send(self, content=None, embed=None, view=None, **kw):
        if kw.get("ephemeral"):
            self.private.append(content)
            return
        self.sent += 1
        await self.edit(embed, view if isinstance(view, bot.ui.View) else None)
        return NS(edit=self.edit)

    def itx(self, uid):
        return NS(user=NS(id=uid), response=AsyncMock(), followup=NS(send=self.send),
                  edit_original_response=self.edit)


def button(screen, text):
    return next(c for c in screen.view.children if text in c.label)


class FlowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        p = patch("bot.asyncio.sleep", AsyncMock())
        p.start()
        self.addCleanup(p.stop)
        bot.NARRATOR.enabled = False    # テストでは通信しない
        folder = tempfile.TemporaryDirectory()      # 本物の戦績に書き込まない
        self.addCleanup(folder.cleanup)
        p = patch("bot.RECORDS_FILE", Path(folder.name) / "data" / "records.json")
        p.start()
        self.addCleanup(p.stop)

    async def play(self, seed, cpu, cheats):
        rng, s = random.Random(seed), Screen()
        a = Player(1, "A", 10, 13, 10)
        b = game.make_cpu(2, rng) if cpu else Player(2, "B", 10, 13, 10)
        table = bot.Table(Match((a, b), bot.SETTINGS, bot.DRINKS, cheats, rng))
        await table.advance(s.itx(1), 0)
        for _ in range(200):
            if table.match.winner:
                break
            self.assertIsNotNone(s.view)
            self.assertFalse(table.match.current.is_cpu)
            wrong = s.itx(99)
            buttons = [c for c in s.view.children if not c.disabled and c.label != "降参"]
            await rng.choice(buttons).callback(wrong)
            wrong.response.send_message.assert_awaited_once()
            await rng.choice(buttons).callback(s.itx(table.match.current.uid))
        self.assertIsNone(s.view)
        self.assertEqual(s.embed.title, "🏆 決着")
        self.assertEqual(s.embed.description.count("種明かし"), 1)
        self.assertEqual(s.embed.description.count("本日の伝票"), 1)
        self.assertLess(len(s.embed.description), 3000)
        for p in table.match.players:       # 記録した酔いの合計が、最終の酔いと一致する
            self.assertEqual(p.drunk, sum(r.gained for r in table.drinks if r.player is p)
                             + sum(r.penalty for r in table.cheats if r.player is p))
        self.assertEqual(s.sent, table.match.round_no)
        loser = table.match.opponent(table.match.winner)
        self.assertTrue(loser.busted)
        self.assertFalse(table.match.winner.busted)

    async def play_team(self, seed, cpu, cheats, handicap):
        rng, s = random.Random(seed), Screen()
        solo = game.make_cpu(9, rng) if cpu else Player(9, "S", 10, 13, 10)
        solo.limit_percent = 200 if handicap else 100
        a, b = Player(1, "A", 10, 13, 10), Player(2, "B", 8, 13, 10)
        t = bot.Table(Match((solo, a, b), bot.SETTINGS, bot.DRINKS, cheats, rng))
        m = t.match
        await t.advance(s.itx(1), 0)
        for _ in range(300):
            if m.winner:
                break
            self.assertFalse(m.current.is_cpu or m.current.out)
            self.assertIn(f"**{m.current.name}** の番", s.embed.description)
            buttons = [c for c in s.view.children if not c.disabled]
            c = rng.choice(buttons)
            uid = rng.choice([p.uid for p in m.players if not p.is_cpu]) if c.label == "降参" else m.current.uid
            await c.callback(s.itx(uid))
        self.assertIsNone(s.view)
        self.assertEqual(s.embed.title, "🏆 決着")
        self.assertLess(len(s.embed.description), 3900)
        self.assertEqual(s.sent, m.round_no)
        lost = m.sides[1 - m.side(m.winner)]
        self.assertTrue(all(p.out for p in lost))
        self.assertFalse(m.winner.out)
        self.assertIn(f"{bot.names(m.sides[m.side(m.winner)])} の勝ち", s.embed.description)
        for p in m.players:
            self.assertEqual(p.drunk, sum(r.gained for r in t.drinks if r.player is p)
                             + sum(r.penalty for r in t.cheats if r.player is p))
        return m

    async def test_team_games(self):
        for seed in range(60):
            for cpu in (False, True):
                for cheats in (False, True):
                    with self.subTest(seed=seed, cpu=cpu, cheats=cheats):
                        await self.play_team(seed, cpu, cheats, seed % 2 == 0)

    async def test_team_records(self):
        wins = sum([m.won(m.players[1]) for m in [await self.play_team(i, True, True, True) for i in range(8)]])
        records = storage.load(bot.RECORDS_FILE)
        self.assertEqual(set(records), {"1", "2"})
        for uid in "12":
            self.assertEqual(records[uid]["team"], [wins, 8 - wins])
            self.assertNotIn("cpu", records[uid])
            self.assertEqual(records[uid]["recent"][0]["me"], "A・B")
        self.assertIn("2対1", str(bot.record_embed("A", records["1"]).to_dict()))
        long = {**records["1"], "recent": [{"date": "12/26", "me": "\\*" * 40 + "・", "foe": "\\*" * 20,
                                            "won": True, "cpu": True}] * 10}
        e = bot.record_embed("A", long)
        self.assertLessEqual(max(len(f.value) for f in e.fields), 1024)

    async def test_lobby(self):
        pct = bot.SETTINGS.handicap_percent
        user = lambda i: NS(id=i, display_name=f"U{i}")
        def itx(i):
            return NS(user=user(i), response=AsyncMock(), edit_original_response=AsyncMock())
        for solo, handicap in (("cpu", True), ("me", False), ("open", True)):
            with patch.object(bot.Bot, "user", NS(id=9)), patch("bot.load_sheets", return_value={}), \
                    patch("bot.start_match", AsyncMock()) as start:
                i = itx(1)
                await bot.two_on_one.callback(i, solo, handicap, True, "店長" if solo == "cpu" else None, 18)
                await i.response.send_modal.await_args.args[0].done(i, Player(1, "P1", 10))
                view = i.response.send_message.await_args.kwargs["view"]
                self.assertEqual(view.solo_button.disabled, solo != "open")
                i = itx(1)
                await view.pair_button.callback(i)      # 二重には座れない
                i.response.send_modal.assert_not_awaited()
                i = itx(2)
                await view.join(i, "pair", Player(2, "P2", 10))
                if solo != "cpu":
                    start.assert_not_awaited()
                    await view.leave(itx(2))            # 抜けると席が空く
                    self.assertFalse(view.joined(2))
                    await view.join(itx(3), "pair", Player(3, "P3", 10))
                    await view.join(itx(2), "pair" if solo == "me" else "solo", Player(2, "P2", 10))
                start.assert_awaited_once()
                players = start.await_args.args[1:]
                self.assertEqual(len(players), 3)
                self.assertEqual(players[0].name, {"cpu": "店長", "me": "P1", "open": "P2"}[solo])
                self.assertEqual(players[0].limit, {"cpu": 90 * pct // 100, "me": 50, "open": 50 * pct // 100}[solo])
                self.assertEqual([p.limit for p in players[1:]], [50, 50])
                late = itx(4)
                await view.join(late, "pair", Player(4, "P4", 10))
                late.response.edit_message.assert_not_awaited()
                start.assert_awaited_once()

    async def play_trinity(self, seed, cpus, cheats, con=10):
        rng, s = random.Random(seed), Screen()
        ps = [Player(1, "A\\_", con, 13, 10), Player(2, "B", con, 13, 10), Player(3, "C", con, 13, 10)]
        for n in range(cpus):
            ps[2 - n] = game.make_cpu(-n or 9, rng, f"CPU{n}", con)
        t = bot.Table(Trinity(tuple(ps), bot.SETTINGS, bot.DRINKS, cheats, rng))
        m, reveals, original = t.match, [], t.reveal

        async def spy(glasses, *a, **kw):
            reveals.append(len(glasses))
            await original(glasses, *a, **kw)
        t.reveal = spy
        await t.advance(s.itx(1), 0)
        for _ in range(400):
            if m.winner:
                break
            self.assertFalse(m.current.is_cpu or m.current.out)
            self.assertIn(f"{m.turn + 1}番手：**{m.current.name}** の番", s.embed.description)
            self.assertEqual(sum(c.label[0] in "①②③④" and "見抜く" not in c.label for c in s.view.children), len(m.glasses))
            pours = [c.label for c in s.view.children if c.label.endswith("に盛る")]
            if m.can_cheat("pour"):
                self.assertEqual(len(pours), len(m.alive) - 1)
                self.assertFalse(any("\\" in x for x in pours))
            c = rng.choice([c for c in s.view.children if not c.disabled])
            uid = rng.choice([p.uid for p in m.players if not p.is_cpu]) if c.label == "降参" else m.current.uid
            await c.callback(s.itx(uid))
        self.assertIsNone(s.view)
        self.assertEqual(s.embed.title, "🏆 決着")
        self.assertLess(len(s.embed.description), 3900)
        self.assertEqual((s.sent, len(reveals)), (m.round_no, m.round_no))     # どの巡も1回ずつ種明かしする
        self.assertEqual(sum(p.out for p in ps), 2)
        self.assertIn(f"**{m.winner.name} の勝ち", s.embed.description)
        for p in ps:
            self.assertEqual(p.drunk, sum(r.gained for r in t.drinks if r.player is p)
                             + sum(r.penalty for r in t.cheats if r.player is p))
        return m

    async def test_trinity_games(self):
        for seed in range(50):
            for cpus in range(3):
                for cheats in (False, True):
                    with self.subTest(seed=seed, cpus=cpus, cheats=cheats):
                        await self.play_trinity(seed, cpus, cheats)

    async def test_trinity_records(self):
        wins = {1: 0, 2: 0, 3: 0}
        for i in range(8):
            wins[(await self.play_trinity(i, 0, True)).winner.uid] += 1
        records = storage.load(bot.RECORDS_FILE)
        for uid, n in wins.items():
            self.assertEqual(records[str(uid)]["trinity"], [n, 8 - n])
            self.assertEqual(set(records[str(uid)]) & {"pvp", "cpu", "team"}, set())
        self.assertEqual(records["2"]["recent"][0]["foe"], "A\\_・C")
        self.assertIn("トリニティ", str(bot.record_embed("A", records["1"]).to_dict()))

    async def test_trinity_lobby(self):
        def itx(i):
            return NS(user=NS(id=i, display_name=f"U{i}"), response=AsyncMock(), edit_original_response=AsyncMock())
        for cpus in range(3):
            with patch.object(bot.Bot, "user", NS(id=9)), patch("bot.load_sheets", return_value={}), \
                    patch("bot.start_match", AsyncMock()) as start:
                i = itx(1)
                await bot.trinity.callback(i, cpus, False, "店長", 12)
                await i.response.send_modal.await_args.args[0].done(i, Player(1, "P1", 10))
                if cpus < 2:
                    view = i.response.send_message.await_args.kwargs["view"]
                    await view.join(itx(1), "", Player(1, "P1", 10))        # 二重には座れない
                    self.assertEqual(len(view.seats), 1 + cpus)
                    await view.join(itx(2), "", Player(2, "P2", 10))
                    if not cpus:
                        start.assert_not_awaited()
                        await view.leave(itx(2))
                        self.assertFalse(view.joined(2))
                        await view.join(itx(3), "", Player(3, "P3", 10))
                        await view.join(itx(2), "", Player(2, "P2", 10))
                start.assert_awaited_once()
                players = start.await_args.args[1:]
                self.assertEqual(len({p.uid for p in players}), 3)
                self.assertEqual([p.con for p in players if p.is_cpu], [12] * cpus)
                self.assertEqual(start.await_args.kwargs, {"cheats": False, "rule": Trinity})

    async def test_cpu_duo(self):
        """CPU2人との勝負は、入力するとすぐ始まり、最後まで進む。"""
        rolled = set()
        for seed in range(24):
            handicap, named = seed % 2 == 0, seed % 3 == 0
            s, rng, tables = Screen(), random.Random(seed), []
            i = s.itx(1)
            i.user.display_name = "U1"
            real = bot.Table
            with patch.object(bot.Bot, "user", NS(id=9)), patch("bot.load_sheets", return_value={}), \
                    patch("bot.Table", lambda m: tables.append(real(m)) or tables[-1]):
                await bot.two_on_one.callback(i, "duo", handicap, True, "店長" if named else None, 15 if named else None)
                await i.response.send_modal.await_args.args[0].done(i, Player(1, "P1", 12))
            shown = i.response.send_message.await_args.kwargs
            self.assertNotIn("view", shown)
            self.assertNotIn("募集中", str(shown["embed"].to_dict()))
            m = tables[0].match
            me, *cpus = m.players
            self.assertEqual([p.name for p in cpus], ["店長", "店長の相棒"] if named else ["酒場の常連", "酒場の用心棒"])
            if named:
                self.assertEqual([p.con for p in cpus], [15, 15])
            else:       # 空欄なら1人ずつダイス（2d6+6）
                self.assertTrue(all(8 <= p.con <= 18 for p in cpus))
                rolled.add(tuple(p.con for p in cpus))
            self.assertEqual(me.limit, 60 * (bot.SETTINGS.handicap_percent if handicap else 100) // 100)
            for _ in range(200):
                if m.winner:
                    break
                self.assertIs(m.current, me)        # CPU の番は自動で進む
                free = [n for n in range(3) if n not in m.taken]
                await s.view.children[rng.choice(free)].callback(s.itx(1))
            self.assertIsNotNone(m.winner)
            self.assertEqual(all(p.out for p in cpus), m.won(me))
        self.assertGreater(len(rolled), 1)
        self.assertTrue(any(a != b for a, b in rolled))
        self.assertEqual(sum(storage.load(bot.RECORDS_FILE)["1"]["team"]), 24)
        self.assertEqual(set(storage.load(bot.RECORDS_FILE)), {"1"})

    async def test_full_games(self):
        for seed in range(100):
            for cpu in (False, True):
                for cheats in (False, True):
                    with self.subTest(seed=seed, cpu=cpu, cheats=cheats):
                        await self.play(seed, cpu, cheats)

    async def test_help_and_updates(self):
        for command, make in ((bot.show_help, bot.help_embed), (bot.show_updates, bot.updates_embed)):
            itx = NS(response=NS(send_message=AsyncMock()))
            await command.callback(itx)
            sent = itx.response.send_message.call_args.kwargs
            self.assertTrue(sent["ephemeral"])
            e = sent["embed"]
            self.assertLessEqual(len(e), 6000)
            self.assertLessEqual(max(len(f.value) for f in e.fields), 1024)
        for c in bot.bot.tree.get_commands():       # 説明に載せ忘れたコマンドがない
            self.assertIn(f"`/{c.name}`", bot.help_embed().fields[0].value)
        dates = [u["date"] for u in bot.SETTINGS.updates]
        self.assertEqual(dates, sorted(dates, reverse=True))

    async def test_drink_list_pages(self):
        itx = NS(response=NS(send_message=AsyncMock()), followup=NS(send=AsyncMock()))
        await bot.drink_list.callback(itx)
        itx.response.send_message.assert_awaited_once()
        calls = itx.response.send_message.call_args_list + itx.followup.send.call_args_list
        self.assertTrue(all(c.kwargs["ephemeral"] for c in calls))
        pages = [c.kwargs["embed"].description for c in calls]
        self.assertLessEqual(max(p.count("\n") + 1 for p in pages), 35)
        self.assertLessEqual(max(map(len, pages)), 4000)
        rows = "\n".join(pages).split("\n")
        self.assertEqual(len(rows), len(bot.DRINKS))
        for d in bot.DRINKS:
            self.assertEqual(sum(f"**{d.name}**" in r for r in rows), 1)

    async def test_double_click_drinks_once(self):
        s, m = Screen(), match(con=(99, 99))
        t = bot.Table(m)
        await t.advance(s.itx(1), 0)
        uid, view = m.current.uid, s.view
        await asyncio.gather(view.children[0].callback(s.itx(uid)),
                             view.children[1].callback(s.itx(uid)))
        self.assertEqual(len(m.taken), 1)

    async def test_names_hidden_until_drunk(self):
        s, m = Screen(), match(con=(99, 99))
        t = bot.Table(m)
        await t.advance(s.itx(1), 0)
        glasses, seen = list(m.glasses), []
        original = s.edit

        async def spy(embed=None, view=None, **kw):
            await original(embed, view, **kw)
            seen.append((embed.description or "") + "".join(
                c.label for c in (view.children if view else [])))
        s.edit = spy

        def screen():
            return s.embed.description + "".join(c.label for c in s.view.children)
        def hidden(text):
            return not any(d.name in text or str(d.strength) in text or f"{d.emoji} **" in re.sub("|".join(f"🥃 [*]{{2}}{x}" for x in bot.SETTINGS.aliases), "", text)
                           for d in glasses)
        self.assertTrue(hidden(screen()))
        await s.view.children[0].callback(s.itx(m.current.uid))
        self.assertTrue(all(hidden(text) for text in seen))     # 1人目が飲んでもまだ秘密
        self.assertTrue(hidden(screen()))
        seen.clear()
        await s.view.children[1].callback(s.itx(m.current.uid))
        shown = [sum(d.name in text for d in glasses) for text in seen if "種明かし" in text]
        self.assertEqual(shown[:4], [0, 1, 2, 3])       # 1杯ずつ公開される
        reveal = next(text for text in seen if "誰も飲まなかった" in text and shown
                      and all(d.name in text for d in glasses))
        places = [reveal.index(f"**{d.name}**") for d in glasses]
        self.assertEqual(places, sorted(places))        # 並んでいた順に公開される
        self.assertIn("誰も飲まなかった", reveal)

    async def test_penalty_shown_after_detection(self):
        s, m = Screen(), match(con=(99, 99), cheats=True)
        t = bot.Table(m)
        await t.advance(s.itx(1), 0)
        uid, seen, original = m.current.uid, [], s.edit
        name = m.current.name

        async def spy(embed=None, view=None, **kw):
            await original(embed, view, **kw)
            field = next(f for f in embed.fields if f.name.startswith(name))
            seen.append(("バレた" in (embed.description or ""), "酔い **0**" in field.value))
        s.edit = spy
        with patch.object(Match, "detect_chance", return_value=100):
            await button(s, "薄める").callback(s.itx(uid))
        self.assertEqual(seen[:3], [(False, True), (False, True), (True, False)])
        self.assertIn("残り2回", s.embed.description)
        self.assertEqual(m.current.uid, uid)        # イカサマのあとも自分の番のまま

    async def test_appraise_is_private(self):
        s, m = Screen(), match(con=(99, 99), cheats=True, int_=19)
        t = bot.Table(m)
        await t.advance(s.itx(1), 0)
        m.rng = NS(randint=lambda a, b: 1)
        await button(s, "② を見抜く").callback(s.itx(m.current.uid))
        d = m.glasses[1]
        self.assertIn(d.name, s.private[0])
        self.assertIn(str(d.strength), s.private[0])
        self.assertNotIn(d.name, s.embed.description)
        self.assertNotIn(str(d.strength), s.embed.description)

    async def test_double_forces_last_glass(self):
        s, m = Screen(), match(con=(99, 99), cheats=True)
        t = bot.Table(m)
        await t.advance(s.itx(1), 0)
        first = m.current.uid
        for label in ("2杯飲む", "①", "③"):
            await button(s, label).callback(s.itx(first))
            if label == "2杯飲む":
                self.assertIn("残り3回", s.embed.description)
        self.assertNotEqual(m.current.uid, first)
        glasses = [c for c in s.view.children if c.label[0] in "①②③" and "見抜く" not in c.label]
        self.assertEqual([c.disabled for c in glasses], [True, False, True])
        self.assertIn("飲むしかない", s.embed.description)

    async def test_gauge_stops_before_limit(self):
        for before, after, expected in ((0, 10, [5]), (40, 60, [47]), (20, 60, [40, 47]), (48, 55, [51]),
                                        (5, 5, []), (5, 6, [])):
            s, m = Screen(), match()
            t, seen, p = bot.Table(m), [], m.players[0]

            async def spy(embed=None, view=None, **kw):
                seen.append(p.drunk)
            t.edit = spy
            await t.raise_gauge(p, before, after)
            self.assertEqual((seen, p.drunk), (expected, after))

    async def test_final_phase_announced_once(self):
        for mid_round in (True, False):
            s, m = Screen(), match(con=(99, 99))
            t = bot.Table(m)
            await t.advance(s.itx(1), 0)
            self.assertIn("飲み比べ", s.embed.title)
            if not mid_round:
                await s.view.children[0].callback(s.itx(m.current.uid))
            m.current.drunk = 400       # 限界 495 の80%以上
            free = next(c for c in s.view.children if not c.disabled)
            await free.callback(s.itx(m.current.uid))
            self.assertIsNotNone(s.view)
            self.assertIn("最終局面", s.embed.title)
            self.assertEqual(s.embed.description.count("限界まであと"), 1)
            for _ in range(2):
                free = next(c for c in s.view.children if not c.disabled)
                await free.callback(s.itx(m.current.uid))
            self.assertIn("最終局面", s.embed.title)
            self.assertNotIn("限界まであと", s.embed.description)   # 次の巡では繰り返さない

    async def test_records(self):
        for seed in range(24):
            await self.play(seed, cpu=seed % 2 == 0, cheats=True)
        records = storage.load(bot.RECORDS_FILE)
        self.assertEqual(set(records), {"1", "2"})      # CPU の戦績は残さない
        one, two = records["1"], records["2"]
        self.assertEqual((sum(one["cpu"]), sum(one["pvp"]), sum(two["pvp"])), (12, 12, 12))
        self.assertEqual(one["pvp"], two["pvp"][::-1])
        self.assertEqual(len(one["recent"]), 10)
        long = {**one, "recent": [{**x, "me": "\\*" * 20, "foe": "\\*" * 20, "cpu": True} for x in one["recent"]]}
        for r in (one, long):       # 名前が長くても10戦ぶんが欄の上限に収まる
            fields = [f.value for f in bot.record_embed("A", r).fields]
            self.assertLessEqual(max(map(len, fields)), 1024)
            self.assertEqual(sum(v.count(" 対 ") for v in fields), 10)
        self.assertGreater(one["yen"], 0)
        e = bot.record_embed("A", one)
        self.assertIn(f"{one['yen']:,}円", str(e.to_dict()))
        self.assertIn("まだ記録がありません", bot.record_embed("B", {}).description)
        bot.RECORDS_FILE.write_text("{こわれた", encoding="utf-8")
        self.assertEqual(storage.load(bot.RECORDS_FILE), {})
        self.assertEqual(len(list(bot.RECORDS_FILE.parent.glob("records.broken-*"))), 1)

    async def test_master_and_bill(self):
        s, m = Screen(), match(con=(99, 99), cheats=True)
        t = bot.Table(m)
        await t.advance(s.itx(1), 0)
        self.assertIn("マスター", s.embed.description)
        p, glass = m.current, m.glasses[0]
        with patch.object(Match, "detect_chance", return_value=100):
            await button(s, "薄める").callback(s.itx(p.uid))
        with patch.object(Match, "detect_chance", return_value=0):
            await button(s, "盛る").callback(s.itx(p.uid))
        await s.view.children[0].callback(s.itx(p.uid))
        self.assertEqual(t.bill(p), glass.price + bot.SETTINGS.penalty_price)   # 盛った酒も代金は払う
        self.assertIn(f"{t.bill(p):,}円", t.slip())
        await s.view.children[1].callback(s.itx(m.current.uid))
        self.assertNotIn("マスター", s.embed.description)       # 2巡目には出ない

    async def test_cpu_battle(self):
        cpu = game.make_cpu(9, random.Random(1), "店長", 18, 15, 17)
        self.assertEqual((cpu.name, cpu.con, cpu.dex, cpu.int_, cpu.is_cpu), ("店長", 18, 15, 17, True))
        half = game.make_cpu(9, random.Random(1), "", 18)
        self.assertEqual((half.name, half.con), ("酒場の常連", 18))
        self.assertTrue(3 <= half.dex <= 18 and 8 <= half.int_ <= 18)
        with patch.object(bot.Bot, "user", NS(id=9)), patch("bot.start_cpu_match", AsyncMock()) as start, \
                patch("bot.load_sheets", return_value={}):
            itx = NS(user=NS(id=1, display_name="A"), response=AsyncMock())
            await bot.cpu_battle.callback(itx, cpu_name=" 店 *長* ", con=18, dex=15, int_=17)
            await itx.response.send_modal.await_args.args[0].done(itx, Player(1, "A", 10))
        cpu, cheats = start.await_args.args[2:]
        self.assertEqual((cpu.name, cpu.con, cpu.dex, cpu.int_, cheats), ("店 \\*長\\*", 18, 15, 17, True))

    async def test_narrator(self):
        n = Narrator.load()
        n.enabled, d = True, bot.DRINKS[0]
        self.assertEqual([n.tier(x) for x in (1, 4, 5, 13, 19, 20, 99)], [0, 0, 1, 2, 3, 4, 4])
        good = "焼けつく熱が喉を駆け下りる。"
        for raw in (good, "", "これはワインの香りだ。", "「うまい」と声が出る。", "あ" * 200, RuntimeError("x")):
            n._request = AsyncMock(side_effect=raw) if isinstance(raw, Exception) \
                else AsyncMock(return_value=raw)
            text = await n.drink(10, d)
            self.assertIn(text, [good] if raw == good else [a + b for a in d.lines for b in n.tiers[2]["lines"]])

    async def test_give_up_and_timeout(self):
        s, m = Screen(), match()
        t = bot.Table(m)
        await t.advance(s.itx(1), 0)
        give_up = s.view.children[-1]
        await give_up.callback(s.itx(1))
        self.assertIsNone(m.winner)
        await give_up.callback(s.itx(1))
        self.assertEqual(m.winner.uid, 2)
        t = bot.Table(match())
        await t.advance(s.itx(1), 0)
        await s.view.on_timeout()
        self.assertEqual(s.embed.title, "⌛ 流局")

    async def test_challenge_and_modal(self):
        with tempfile.TemporaryDirectory() as d, \
                patch("bot.SHEETS_FILE", Path(d) / "data" / "sheets.json"):
            got = AsyncMock()
            user = NS(id=1, display_name="ユーザー")
            modal = bot.SheetModal(user, got)
            self.assertEqual(len(modal.children), 4)
            modal.name_in._value = "探*索*者"
            for k, v in (("con", "１２"), ("dex", "9"), ("int", "abc")):
                modal.stats[k]._value = v
            itx = NS(user=user, response=AsyncMock())
            await modal.on_submit(itx)
            got.assert_not_awaited()
            modal.stats["int"]._value = "14"
            await modal.on_submit(itx)
            p = got.await_args.args[1]
            self.assertEqual((p.con, p.dex, p.int_), (12, 9, 14))
            again = bot.SheetModal(user, got)
            self.assertEqual(again.stats["con"].default, "12")

            view = bot.ChallengeView(p, NS(id=2), False)
            for uid in (1, 3):
                i = NS(user=NS(id=uid), response=AsyncMock())
                await view.accept(i)
                i.response.send_modal.assert_not_awaited()
            i = NS(user=NS(id=2, display_name="B"), response=AsyncMock())
            await view.accept(i)
            i.response.send_modal.assert_awaited_once()
            s = Screen()
            await view.join(s.itx(2), Player(2, "B", 10))
            self.assertIsNotNone(s.view)

    async def test_commands_are_valid(self):
        names = {c.name for c in bot.bot.tree.get_commands()}
        self.assertEqual(names, {"飲み比べ", "cpu戦", "2対1", "トリニティ", "戦績", "お酒リスト", "help", "アップデート"})
        for c in bot.bot.tree.get_commands():
            c.to_dict(bot.bot.tree)


if __name__ == "__main__":
    unittest.main()
