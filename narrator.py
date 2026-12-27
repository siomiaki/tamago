"""飲んだときの演出。game_data.yaml の「お酒ごとの味の文」と「強さごとの締めの文」をつなげる。

設定で OpenAI に書かせることもできる（失敗したら用意した文を使う）。送るのは「酔いの強さ」と「味の特徴」だけ。プレイヤー名とお酒の名前は送らない。
"""
from __future__ import annotations

import collections
import logging
import os
import random
from pathlib import Path

import aiohttp
import yaml

import game

log = logging.getLogger("nomikurabe")
URL = "https://api.openai.com/v1/chat/completions"

PROMPT = """正体不明の酒を口にした瞬間の、酒そのものの描写を1つ書いてください。

決まり:
- 日本語で1〜2文、{max_chars}字以内。常体で、短く印象的に。
- 書くのは酒の内容だけ。香り、口当たり、味、喉ごし、余韻、熱さなど。
- 描写の激しさを「強さ」にはっきり合わせる。弱ければあっさり、強ければ荒々しく。
- 「特徴」にないものは足さない。「特徴」の言葉をそのまま並べず、言い換える。
- 台詞、かぎ括弧、人物の表情やしぐさ、周りの反応は書かない。
- 酒の名前や種類（ビール、ワインなど）は書かない。正体はまだ秘密。
- 数値、前置き、説明は書かない。
- 今回は「{focus}」を中心に書く。
{avoid}
強さ: {level}（5段階中{rank}）
特徴: {taste}
"""
FOCUS = ("香り", "口当たり", "味わい", "喉ごし", "余韻")
# 種類を言い当ててしまう言葉。出力に混ざったら使わない
KINDS = ("ビール", "ワイン", "シャンパン", "サワー", "カクテル", "ハイボール", "焼酎", "日本酒", "清酒", "濁り酒",
         "梅酒", "甘酒", "紹興酒", "老酒", "ウイスキー", "テキーラ", "ラム", "ウォッカ", "アブサン", "スピリタス",
         "シードル", "どぶろく", "熱燗", "ジントニック", "ブランデー", "バーボン", "泡盛", "マッコリ", "サングリア",
         "モヒート", "マティーニ", "グラッパ", "白酒")


class Narrator:
    def __init__(self, options: dict, tiers: list[dict], drink_names: list[str], rng=None):
        self.enabled = options.get("type") == "openai"
        self.model = options.get("model", "gpt-6-luna")
        self.effort = options.get("reasoning_effort")
        self.timeout = float(options.get("timeout", 6))
        self.max_chars = int(options.get("max_chars", 80))
        self.key_file = Path(__file__).parent / Path(
            options.get("api_key_file", "openAI.key")).expanduser()
        self.tiers, self.drink_names = tiers, drink_names
        self.rng = rng or random.SystemRandom()
        self.recent = collections.deque(maxlen=4)
        self.last: dict = {}    # 直前に使った文。同じ文を続けて出さない

    @classmethod
    def load(cls, path: Path = game.DATA_FILE) -> "Narrator":
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        return cls(raw.get("narrator") or {}, raw["tiers"], [d.name for d in game.load_data(path)[1]])

    def tier(self, gained: int) -> int:
        for i, t in enumerate(self.tiers[:-1]):
            if gained <= t["max"]:
                return i
        return len(self.tiers) - 1

    async def drink(self, gained: int, drink: game.Drink) -> str:
        """お酒の描写を返す。必ず何かの文を返し、例外は出さない。"""
        rank, text = self.tier(gained), None
        if self.enabled:
            try:
                raw = await self._request(self._prompt(rank, drink.taste))
                text = self.clean(raw)
                if text is None:
                    log.warning("演出の出力を使えなかったので用意した文にします: %r", raw[:80])
            except Exception as err:    # 演出の失敗で勝負を止めない
                log.warning("演出を作れなかったので用意した文にします: %s: %s", type(err).__name__, err)
        if text is None:
            return self._pick(drink.name, drink.lines) + self._pick(rank, self.tiers[rank]["lines"])
        self.recent.append(text)
        return text

    def _pick(self, key, lines) -> str:
        """前回と違う文を選ぶ。"""
        text = self.rng.choice([x for x in lines if x != self.last.get(key)] or lines)
        self.last[key] = text
        return text

    def _prompt(self, rank: int, taste: str) -> str:
        avoid = "- 次の文と似た言い回しを避ける: " + " / ".join(self.recent) + "\n" if self.recent else ""
        return PROMPT.format(max_chars=self.max_chars, focus=self.rng.choice(FOCUS), avoid=avoid,
                             level=self.tiers[rank]["level"], rank=rank + 1, taste=taste)

    def clean(self, raw: str) -> str | None:
        text = " ".join((raw or "").split())
        if not text or len(text) > self.max_chars * 1.5:
            return None
        if any(w in text for w in (*self.drink_names, *KINDS)) or any(c in text for c in "「」『』{}<>@`*_"):
            return None
        return text

    def _key(self) -> str:
        """使うたびに読み、保持も記録もしない。"""
        key = ""
        if self.key_file.is_file():
            for line in self.key_file.read_text(encoding="utf-8-sig").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    key = line.split("=", 1)[-1].strip().strip("\"'")
                    break
        key = key or os.environ.get("OPENAI_API_KEY", "").strip()
        if not key:
            raise RuntimeError(f"OpenAI の API キーがありません（{self.key_file} か環境変数 OPENAI_API_KEY）")
        return key

    async def _request(self, prompt: str) -> str:
        payload = {"model": self.model, "messages": [{"role": "user", "content": prompt}]}
        if self.effort:
            payload["reasoning_effort"] = str(self.effort)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as session:
            async with session.post(URL, json=payload,
                                    headers={"Authorization": f"Bearer {self._key()}"}) as res:
                if res.status != 200:
                    raise RuntimeError(f"HTTP {res.status}")
                data = await res.json()
        return data["choices"][0]["message"]["content"] or ""
