"""飲み比べのルール。Discord には依存しない。"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DATA_FILE = Path(__file__).with_name("game_data.yaml")
_DICE = re.compile(r"(?:(\d+)d(\d+))?(?:(?:^|\+)(\d+))?", re.IGNORECASE)


class GameError(Exception):
    """ルール上できない操作。"""


@dataclass(frozen=True)
class Dice:
    count: int
    sides: int
    bonus: int

    @classmethod
    def parse(cls, value) -> "Dice":
        text = str(value).replace(" ", "")
        m = _DICE.fullmatch(text)
        if not text or not m or (m[1] and (int(m[1]) < 1 or int(m[2]) < 1)):
            raise ValueError(f"ダイス式が読めません: {value!r}（例: 1d6+2, 5）")
        return cls(int(m[1] or 0), int(m[2] or 0), int(m[3] or 0))

    def roll(self, rng) -> int:
        return sum(rng.randint(1, self.sides) for _ in range(self.count)) + self.bonus

    @property
    def average(self) -> float:
        return self.count * (self.sides + 1) / 2 + self.bonus

    def __str__(self) -> str:
        if not self.count:
            return str(self.bonus)
        return f"{self.count}d{self.sides}" + (f"+{self.bonus}" if self.bonus else "")


@dataclass(frozen=True)
class Drink:
    name: str
    emoji: str
    strength: Dice
    taste: str
    price: int = 0
    lines: tuple[str, ...] = ()     # 飲んだときの味の文
    rare: bool = False


@dataclass(frozen=True)
class Settings:
    show_name: bool = False
    show_strength: bool = False
    turn_timeout: float = 600
    pause: float = 1.5
    cheat_count: int = 3
    cheat_bonus: int = 10
    final_percent: int = 80
    dilute_percent: int = 50
    handicap_percent: int = 220     # 2対1で、1人側の酔い限界を何%にするか
    rare_percent: int = 10          # 1巡に1杯、レア酒が混ざる確率
    penalty_dice: Dice = Dice(1, 6, 0)
    penalty_price: int = 500
    aliases: tuple[str, ...] = ()   # グラスに付ける架空の名前
    final_lines: tuple[str, ...] = ("店の灯りが、静かに落ちた。",)
    master_lines: tuple[str, ...] = ("いらっしゃい。",)
    updates: tuple[dict, ...] = ()  # 更新履歴（新しい順）


def load_data(path: Path = DATA_FILE) -> tuple[Settings, list[Drink]]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    opts = dict(raw.get("settings") or {})
    for key in ("penalty_dice",):
        if key in opts:
            opts[key] = Dice.parse(opts[key])
    aliases = tuple(dict.fromkeys(str(a) for a in raw["aliases"]))
    if len(aliases) < 8:
        raise ValueError("aliases は8つ以上必要です")
    for key in ("final_lines", "master_lines", "updates"):
        if raw.get(key):
            opts[key] = tuple(raw[key])
    settings = Settings(**opts, aliases=aliases)
    drinks = [_drink(d) for d in raw["drinks"]] + _mixed(raw.get("bases") or [], raw.get("styles") or {})
    if len(drinks) < 3:
        raise ValueError("お酒は3種類以上必要です")
    drinks += [_drink(d, rare=True) for d in raw.get("rare_drinks") or []]
    if len({d.name for d in drinks}) < len(drinks):
        raise ValueError("同じ名前のお酒があります")
    return settings, drinks


def _drink(d: dict, rare: bool = False) -> Drink:
    return Drink(d["name"], d["emoji"], Dice.parse(d["strength"]), d["taste"], int(d.get("price", 0)),
                 tuple(d["lines"]), rare)


def _mixed(bases: list[dict], styles: dict[str, dict]) -> list[Drink]:
    """もとのお酒と割り方を組み合わせる。"""
    drinks = []
    for b in bases:
        dice = Dice.parse(b["dice"])
        for s in (styles[name] for name in b["styles"]):
            drinks.append(Drink(
                s["name"].format(b["name"]), b["emoji"], Dice(dice.count, dice.sides, dice.bonus + int(s["bonus"])),
                f"{b['taste']}、{s['taste']}", int(b["price"]) + int(s["price"]),
                tuple(x + y for x in b["lines"] for y in s["lines"])))
    return drinks


@dataclass
class Player:
    uid: int
    name: str
    con: int
    dex: int = 10
    int_: int = 10
    is_cpu: bool = False
    limit_percent: int = 100    # 2対1のハンデ
    gave_up: bool = False
    drunk: int = 0
    cheats_left: int = 0
    diluted: bool = False   # 次の1杯を薄めてある
    pouring: bool = False   # 次の1杯を飲まずに、相手のグラスへ入れる
    spiked: int = 0         # 相手に入れられ、次の1杯に足される酔い
    aim: "Player | None" = field(default=None, repr=False, compare=False)   # トリニティで盛る相手

    @property
    def limit(self) -> int:
        return self.con * 5 * self.limit_percent // 100

    @property
    def busted(self) -> bool:
        return self.drunk > self.limit

    @property
    def out(self) -> bool:
        return self.busted or self.gave_up

    @property
    def ratio(self) -> float:
        return self.drunk / self.limit


@dataclass(frozen=True)
class DrinkResult:
    player: Player
    drink: Drink
    rolled: int     # グラスそのものの酔い
    spiked: int     # 盛られていたぶん
    diluted: bool
    poured: bool    # 飲まずに相手のグラスへ入れた
    gained: int     # 実際に増えた酔い
    target: Player | None = None    # 盛った相手


@dataclass(frozen=True)
class CheatResult:
    player: Player
    kind: str
    chance: int     # appraise は成功率、dilute と pour は相手に看破される確率
    roll: int
    success: bool
    penalty: int = 0
    index: int | None = None    # appraise で調べたグラス


@dataclass
class Match:
    """1対1、または2対1の勝負。2対1では players[0] が1人側で、2人側は1巡ごとに交代で飲む。"""
    players: tuple[Player, ...]
    settings: Settings
    drinks: list[Drink]
    cheats: bool = False
    rng: random.Random = field(default_factory=random.SystemRandom)
    round_no: int = 0
    first: int = 0                  # この巡の先攻
    turn: int = 0                   # 0 = 先攻の番、1 = 後攻の番
    glasses: list[Drink] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)     # グラスの架空の名前。中身とは無関係
    taken: dict[int, Player] = field(default_factory=dict)
    poured: set[int] = field(default_factory=set)       # 飲まれずに相手へ入れられたグラス
    known: dict[int, set[int]] = field(default_factory=dict)    # uid -> 見抜いたグラス
    double: bool = False            # 先攻が「2杯飲む」を使った巡
    winner: Player | None = None    # 2人側が勝ったときは、そのうちの1人
    loser: Player | None = None     # 最後に抜けた人
    up: list[int] = field(default_factory=lambda: [0, 0])   # 各側で、次に飲む人の番号

    def __post_init__(self):
        for p in self.players:
            p.cheats_left = self.settings.cheat_count if self.cheats else 0
        self.first = self.rng.randrange(len(self.sides))
        self._deal()

    @property
    def current(self) -> Player:
        return self._active((self.first + self.turn) % 2)

    @property
    def sides(self) -> tuple[tuple[Player, ...], ...]:
        return self.players[:1], self.players[1:]

    def side(self, player: Player) -> int:
        return 0 if player is self.players[0] else 1

    def _active(self, side: int) -> Player:
        return self.sides[side][self.up[side]]

    def opponent(self, player: Player) -> Player:
        """相手側で、次に飲む人。"""
        return self._active(1 - self.side(player))

    def mark(self, player: Player) -> Player:
        """CPU がねらう相手。"""
        return self.opponent(player)

    def watcher(self, player: Player, kind: str, target: Player | None = None) -> Player:
        """player のイカサマを看破しようとする人。"""
        return self.opponent(player)

    def pour_to(self, player: Player) -> Player:
        """盛ったお酒が入る相手。"""
        return self.opponent(player)

    def waiting(self) -> list[Player]:
        """この巡で、いまの番の人のあとに飲む人。"""
        return [self.opponent(self.current)]

    def rivals(self, player: Player) -> list[Player]:
        """敵の全員。つぶれた人も含む。"""
        return [p for i, side in enumerate(self.sides) if i != self.side(player) for p in side]

    @property
    def free(self) -> list[int]:
        """まだ取られていないグラスの番号。"""
        return [i for i in range(len(self.glasses)) if i not in self.taken]

    def won(self, player: Player) -> bool:
        return self.winner is not None and self.side(player) == self.side(self.winner)

    def _rotate(self, side: int):
        """次に飲む人を、まだ飲める相方に替える。いなければそのまま。"""
        team = self.sides[side]
        for k in range(1, len(team)):
            i = (self.up[side] + k) % len(team)
            if not team[i].out:
                self.up[side] = i
                return

    def _drop(self, player: Player):
        """つぶれた、または降参した人を外す。その側が全滅したら決着。"""
        self.loser = player
        side = self.side(player)
        if all(p.out for p in self.sides[side]):
            self.winner = self.opponent(player)
        elif self._active(side) is player:
            self._rotate(side)

    def _deal(self, count: int = 3):
        self.round_no += 1
        self.turn = 0
        self.taken, self.poured, self.known, self.double = {}, set(), {}, False
        self.glasses = self.rng.sample([d for d in self.drinks if not d.rare], count)
        rares = [d for d in self.drinks if d.rare]
        if rares and self.rng.random() * 100 < self.settings.rare_percent:
            self.glasses[self.rng.randrange(count)] = self.rng.choice(rares)
        # 前の巡と同じ名前は続けて出さない
        self.labels = self.rng.sample([a for a in self.settings.aliases if a not in self.labels], count)

    def _check_open(self):
        if self.winner:
            raise GameError("この勝負はもう終わっています")

    def _add(self, player: Player, amount: int):
        player.drunk += amount
        if player.busted:
            self._drop(player)

    def pick(self, index: int) -> DrinkResult:
        """いまの番の人がグラスを選んで飲む。勝負が続くなら番が進む。"""
        self._check_open()
        if index not in self.free:
            raise GameError("そのグラスは選べません")
        p, drink = self.current, self.glasses[index]
        self.taken[index] = p
        rolled = drink.strength.roll(self.rng)
        spiked, diluted, poured = p.spiked, p.diluted, p.pouring
        p.spiked, p.diluted, p.pouring = 0, False, False
        gained = rolled + spiked
        target = self.pour_to(p) if poured else None
        if target:
            target.spiked += gained
            self.poured.add(index)
            gained = 0
        elif diluted:
            gained = -(-gained * self.settings.dilute_percent // 100)   # 切り上げ
        self._add(p, gained)
        self._advance(p)
        return DrinkResult(p, drink, rolled, spiked, diluted, poured, gained, target)

    def _advance(self, p: Player):
        """p が1杯飲んだあと、番を進める。"""
        # 2杯飲む途中でつぶれたら、残りは相方が引き継ぐ
        if not self.winner and not (self.double and len(self.taken) == 1):
            if not p.out:       # つぶれたときは、もう相方に替わっている
                self._rotate(self.side(p))
            if self.turn == 0:
                self.turn = 1
            else:
                # 2人側が交代で飲む間は2巡ごと。1巡ごとだと、相方の片方がいつも後攻になる
                if self.round_no % 2 == 0 or not any(sum(not p.out for p in s) > 1 for s in self.sides):
                    self.first = 1 - self.first
                self._deal()

    def detect_chance(self, player: Player, rival: Player | None = None) -> int:
        """player のイカサマが rival（省略すると相手）に看破される確率。"""
        diff = (rival or self.opponent(player)).int_ - player.dex
        return max(5, min(95, 50 + diff * 5 - self.settings.cheat_bonus))

    def appraise_chance(self, player: Player) -> int:
        return max(5, min(95, player.int_ * 5))

    def can_cheat(self, kind: str) -> bool:
        """いまの番の人が、そのイカサマを使えるか。"""
        p = self.current
        if self.winner or not self.cheats:
            return False
        if kind == "double":        # 回数に数えないので、残り0回でも使える
            return self.turn == 0 and not self.taken and not self.double
        if p.cheats_left <= 0:
            return False
        if kind in ("dilute", "pour"):
            return not (p.diluted or p.pouring)     # 1杯に仕込めるのはどちらか1つ
        return kind == "appraise"

    def cheat(self, kind: str, index: int | None = None, target: Player | None = None) -> CheatResult:
        """イカサマを使う。飲むまでは同じ番のまま続けて使える。

        appraise  グラスを1つ見抜く。INT x 5。失敗しても罰なし
        dilute    次の1杯を薄める。相手の看破判定あり
        pour      次の1杯を、飲まずに相手の次の1杯へ入れる。相手の看破判定あり
        double    先攻だけ。2杯飲み、残った1杯を相手に飲ませる。必ず成功し、回数に数えない
        """
        self._check_open()
        if not self.can_cheat(kind):
            raise GameError("いまそのイカサマは使えません")
        if kind == "appraise" and index not in self.free:
            raise GameError("そのグラスは見抜けません")
        p = self.current
        rival = self.watcher(p, kind, target)
        if kind == "double":
            self.double = True
            return CheatResult(p, kind, 100, 0, True)
        p.cheats_left -= 1
        roll = self.rng.randint(1, 100)
        if kind == "appraise":
            chance = self.appraise_chance(p)
            if roll <= chance:
                self.known.setdefault(p.uid, set()).add(index)
            return CheatResult(p, kind, chance, roll, roll <= chance, index=index)
        chance = self.detect_chance(p, rival)
        if roll <= chance:
            penalty = self.settings.penalty_dice.roll(self.rng)
            self._add(p, penalty)
            return CheatResult(p, kind, chance, roll, False, penalty)
        if kind == "dilute":
            p.diluted = True
        else:
            p.pouring, p.aim = True, rival
        return CheatResult(p, kind, chance, roll, True)

    def forfeit(self, player: Player):
        self._check_open()
        player.gave_up = True
        self._drop(player)

    # --- CPU ---
    def cpu_pick(self) -> int:
        """見えている中でいちばん弱い酒を選ぶ。見抜いた酒が平均より強ければ避ける。"""
        free = self.free
        known = set(free) if self.settings.show_strength else self.known.get(self.current.uid, set())
        common = [d for d in self.drinks if not d.rare]
        usual = sum(d.strength.average for d in common) / len(common)
        guess = {i: self.glasses[i].strength.average if i in known else usual for i in free}
        best = min(guess.values())
        return self.rng.choice([i for i in free if guess[i] == best])

    def cpu_cheat(self) -> tuple[str, int | None] | None:
        p, rival = self.current, self.mark(self.current)
        if self.can_cheat("double") and rival.ratio >= 0.75 and p.ratio < 0.5:
            return "double", None
        if self.can_cheat("dilute") and self.detect_chance(p) <= 50 and self.rng.random() < 0.3:
            return self.rng.choice(("dilute", "pour")), None
        if self.can_cheat("appraise") and not self.settings.show_strength and self.rng.random() < 0.2:
            return "appraise", self.rng.choice(self.free)
        return None


@dataclass
class Trinity(Match):
    """1対1対1の勝負。グラスは「残っている人数+1」個で、最後まで残った1人が勝つ。"""
    order: list[Player] = field(default_factory=list)   # この巡で、これから飲む人（先頭がいまの番）

    @property
    def current(self) -> Player:
        return self.order[0]

    @property
    def sides(self) -> tuple[tuple[Player, ...], ...]:
        return tuple((p,) for p in self.players)

    @property
    def alive(self) -> list[Player]:
        return [p for p in self.players if not p.out]

    def side(self, player: Player) -> int:
        return next(i for i, p in enumerate(self.players) if p is player)

    def _foes(self, player: Player) -> list[Player]:
        return [p for p in self.alive if p is not player]

    def opponent(self, player: Player) -> Player:
        """いちばん勘の鋭い（INTの高い）相手。"""
        return max(self._foes(player), key=lambda p: p.int_)

    def mark(self, player: Player) -> Player:
        """限界にいちばん近い相手。並んでいたらランダム。"""
        foes = self._foes(player)
        top = max(p.ratio for p in foes)
        return self.rng.choice([p for p in foes if p.ratio == top])

    def watcher(self, player: Player, kind: str, target: Player | None = None) -> Player:
        """盛るときはねらった相手、それ以外はいちばん勘の鋭い相手。"""
        if kind != "pour":
            return self.opponent(player)
        if target is None:
            return self.mark(player)
        if target is player or target.out:
            raise GameError("その相手には盛れません")
        return target

    def pour_to(self, player: Player) -> Player:
        """ねらった相手。飲む前に降参していたら、ほかの相手。"""
        return player.aim if player.aim and not player.aim.out else self.mark(player)

    def waiting(self) -> list[Player]:
        return self.order[1:]

    def _deal(self):
        """先攻の席から順に並べる。先攻は1巡ごとに、次に残っている人へ移る。"""
        n = len(self.players)
        if self.round_no:
            self.first += 1
        while self.players[self.first % n].out:
            self.first += 1
        self.first %= n
        self.order = [p for p in self.players[self.first:] + self.players[:self.first] if not p.out]
        super()._deal(len(self.order) + 1)

    def _drop(self, player: Player):
        self.loser = player
        if len(self.alive) == 1:
            self.winner = self.alive[0]
            return
        if self.current is player and any(p is player for p in self.taken.values()):
            self.turn += 1      # 飲んでつぶれた。飲む前に抜けたときは、次の人がその番を引き継ぐ
        self.order = [p for p in self.order if p is not player]
        if not self.order:
            self._deal()

    def _advance(self, p: Player):
        if self.winner or p.out or (self.double and len(self.taken) == 1):
            return      # つぶれたときは _drop が番を進めてある
        self.order.pop(0)
        self.turn += 1
        if not self.order:
            self._deal()


def make_cpu(uid: int, rng: random.Random, name: str | None = None, con: int | None = None,
             dex: int | None = None, int_: int | None = None) -> Player:
    """CPU の相手を作る。指定のない能力値はダイスで決める。"""
    d = lambda n: sum(rng.randint(1, 6) for _ in range(n))
    return Player(uid, name or "酒場の常連", con=con or d(2) + 6, dex=dex or d(3),
                  int_=int_ or d(2) + 6, is_cpu=True)
