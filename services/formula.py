"""天气与轮次解析公式（配置驱动，纯函数，无 I/O）。

v3 只保留展示插件用到的部分：天气抽取/系数固化、轮次 token 解析、星期展示。
所有阈值/系数来自 config.defaults.DEFAULT_CONFIG / _conf_schema.json。
"""

import random
import re
from dataclasses import dataclass

from ..config.defaults import parse_json_object

# 天气键（对应 weather_ranges / weather_probabilities）
WX_SUNNY = "晴"
WX_CLOUDY = "多云"
WX_RAIN = "雨"
WX_SNOW = "雪"

_WEEKDAY_CHARS = ("一", "二", "三", "四", "五", "六", "日")


def weekday_name(day_no) -> str:
    """星期单字：1→一 … 7→日；非法返回空。"""
    try:
        idx = int(day_no) - 1
    except (TypeError, ValueError):
        return ""
    if 0 <= idx < len(_WEEKDAY_CHARS):
        return _WEEKDAY_CHARS[idx]
    return ""


DEFAULT_COMPETITION_ALIASES = {
    "次级联赛": ["次级", "次"],
    "顶级联赛": ["顶级", "顶", "超级", "联赛"],
    "冠军杯": ["冠军杯", "冠军", "冠", "小组", "欧冠", "杯"],
}

# 库内 competition 文本的等价集：v15 以前迁移行存「联赛」（= tournament_id 1），
# v3 写路径统一「顶级联赛」——读侧按集合匹配，两种文本都命中（设计 §2 纯数字=全部赛事）。
_COMPETITION_TEXT_ALIASES = {
    "顶级联赛": ("顶级联赛", "联赛"),
}
# 单向归一（写出方向，如 club 天气推送的 competition 只认三类标准名）
_COMPETITION_TEXT_NORMALIZE = {"联赛": "顶级联赛"}


def normalize_competition(text: str) -> str:
    """库内 competition 文本归一：「联赛」→「顶级联赛」，其余原样。"""
    return _COMPETITION_TEXT_NORMALIZE.get(str(text), str(text))


def competition_texts(competition: str | None) -> tuple[str, ...]:
    """某赛事在库内的全部等价文本；None（全部赛事）返回空元组（调用方不加过滤）。"""
    if not competition:
        return ()
    return _COMPETITION_TEXT_ALIASES.get(competition, (competition,))


def competition_aliases(cfg: dict) -> dict:
    aliases = parse_json_object(cfg.get("competition_aliases", {}))
    return aliases if aliases else DEFAULT_COMPETITION_ALIASES


def split_competition(cfg: dict, s: str) -> tuple[str | None, str]:
    """按轮次前缀识别赛事，返回 (赛事, 剥离前缀后的剩余)；无前缀命中为 None（全部赛事）。"""
    aliases = competition_aliases(cfg)
    for name, prefixes in aliases.items():
        for p in prefixes:
            p = str(p)
            if s.startswith(p):
                return name, s[len(p):]
    return None, s


_STAGE_NAMES = (
    ("1/4决赛", ("1/4决赛", "四分之一决赛", "八强")),
    ("半决赛", ("半决赛",)),
    # 次级决赛阶段两组（tour 真名）；旧「冠军组」按强组别名兼容。必须排在「决赛」之前。
    ("决赛阶段冲刺组", ("决赛阶段冲刺组", "冲刺组", "冠军组")),
    ("决赛阶段挑战组", ("决赛阶段挑战组", "挑战组")),
    ("决赛", ("决赛",)),
    ("小组赛", ("小组赛",)),
    ("附加赛", ("附加赛",)),
    ("预赛阶段", ("预赛阶段", "预赛")),
)
_CUP_ELIM = {"1/4决赛": 1, "半决赛": 2, "决赛": 3}


@dataclass(frozen=True)
class RoundRef:
    """一次轮次查询的完整定位：赛事 + 阶段 + 阶段内轮次 + 回合。"""

    competition: str | None
    stage_id: int | None
    stage_name: str | None
    stage_round: int | None
    leg: int
    label: str
    # 同一展示轮次可能跨多个 tour stage（次级 15–20 轮 = 冲刺组 stage3 + 挑战组 stage4）
    stage_ids: tuple[int, ...] = ()
    # 赛历展示轮次（如次级决赛阶段 15–20）；没有跨阶段换算时可为 None
    display_round: int | None = None

    def stage_match(self, stage_id: int | None) -> bool:
        """该行 stage_id 是否属于本次轮次查询。"""
        if stage_id is None:
            return True
        if self.stage_ids:
            return int(stage_id) in self.stage_ids
        if self.stage_id is not None:
            return int(stage_id) == self.stage_id
        return True


def _stage_id_for(competition: str | None, stage_name: str | None, round_no: int | None) -> int | None:
    """把「赛事 + 阶段名」落到 tour stage id；数字轮次用默认阶段。"""
    comp = competition or ""
    name = stage_name or ""
    if comp == "顶级联赛":
        return 1
    if comp == "次级联赛":
        return {
            "决赛阶段冲刺组": 3,
            "冠军组": 3,
            "决赛阶段挑战组": 4,
            "挑战组": 4,
            "附加赛": 5,
            "预赛阶段": 2,
        }.get(name, 2)
    if comp == "冠军杯":
        if name in _CUP_ELIM:
            return 7
        if name == "小组赛":
            return 6
        return 6 if round_no is not None and 1 <= round_no <= 3 else None
    return None


def parse_round_ref(cfg: dict, token) -> RoundRef:
    """解析轮次定位，支持无空格连写。

    例：顶级12 / 次级11 / 冠军3 / 冠军杯半决赛 / 冠军杯半决赛次回合 /
        次级附加赛首回合 / 冠军杯小组赛3 / 冠军杯1/4决赛。
    中文阶段名优先于数字；冠军杯「4/5/6」仍按旧口径兼容为 1/4 决赛/半决赛/决赛。
    """
    s = str(token or "").strip()
    if not s:
        raise ValueError("轮次不能为空")
    comp, rest = split_competition(cfg, s)
    rest = re.sub(r"\s+", "", rest)
    leg = 0
    for suffix, v in (("首回合", 1), ("第一回合", 1), ("次回合", 2), ("第二回合", 2)):
        if rest.endswith(suffix):
            leg = v
            rest = rest[: -len(suffix)]
            break

    stage_name = None
    for canonical, aliases in _STAGE_NAMES:
        if any(a in rest for a in aliases):
            stage_name = canonical
            for a in aliases:
                rest = rest.replace(a, "")
            break

    digits = re.sub(r"\D", "", rest)
    round_no = int(digits) if digits else None
    if round_no is not None and round_no < 1:
        raise ValueError(f"轮次需为正数: {token}")

    if stage_name is None and round_no is None:
        raise ValueError(f"轮次需包含数字或阶段名: {token}")

    if comp == "冠军杯":
        if stage_name is None and round_no is not None:
            if 1 <= round_no <= 3:
                stage_name, round_no = "小组赛", round_no
            elif 4 <= round_no <= 6:
                # 旧口径兼容：4/5/6 = 1/4 决赛/半决赛/决赛
                stage_name = {4: "1/4决赛", 5: "半决赛", 6: "决赛"}[round_no]
                round_no = round_no - 3
            else:
                raise ValueError("冠军杯轮次只能是 1-3 或 1/4决赛/半决赛/决赛")
        elif stage_name in _CUP_ELIM and round_no is None:
            round_no = _CUP_ELIM[stage_name]
        elif stage_name == "小组赛" and round_no is None:
            raise ValueError("冠军杯小组赛需要轮次数字，如 冠军杯小组赛3")

    if round_no is None and stage_name in _CUP_ELIM:
        round_no = _CUP_ELIM[stage_name]
    if round_no is None and stage_name == "附加赛":
        # 次级附加赛只有一轮淘汰，首/次回合共用一个 stage_round
        round_no = 1

    stage_ids: tuple[int, ...] = ()
    display_round: int | None = None
    if comp == "次级联赛":
        if stage_name is None and round_no is not None:
            if 15 <= round_no <= 20:
                # 展示 15–20 轮 = 决赛阶段第 1–6 轮（冲刺组 stage3 + 挑战组 stage4）
                display_round = round_no
                round_no -= 14
                stage_id = 3
                stage_ids = (3, 4)
            elif 1 <= round_no <= 14:
                display_round = round_no
                stage_id = 2
                stage_ids = (2,)
            else:
                raise ValueError("次级联赛轮次只能是 1-20（1-14 预赛阶段，15-20 决赛阶段）")
        elif stage_name in ("决赛阶段冲刺组", "决赛阶段挑战组"):
            if round_no is not None and not (1 <= round_no <= 6):
                raise ValueError("次级决赛阶段轮次只能是 1-6")
            if round_no is not None:
                display_round = round_no + 14
            stage_id = 3 if stage_name == "决赛阶段冲刺组" else 4
            stage_ids = (stage_id,)
        elif stage_name == "附加赛":
            stage_id = 5
            stage_ids = (5,)
        elif stage_name == "预赛阶段":
            display_round = round_no
            stage_id = 2
            stage_ids = (2,)
        else:
            stage_id = 2
            stage_ids = (2,)
    else:
        stage_id = _stage_id_for(comp, stage_name, round_no)
        if stage_id is not None:
            stage_ids = (stage_id,)

    if comp == "冠军杯" and stage_id is None:
        raise ValueError("冠军杯需要明确阶段：小组赛/1/4决赛/半决赛/决赛")

    if (
        comp == "次级联赛"
        and stage_name is None
        and display_round is not None
        and display_round > 14
    ):
        label = f"决赛阶段·第{display_round}轮"
    elif comp == "冠军杯" and stage_name in _CUP_ELIM:
        # 冠军杯淘汰赛的 stage_round 是 1/2/3，不再拼「第 N 轮」，标题就是「半决赛·次回合」
        label = stage_name
    elif stage_name and round_no is not None:
        label = f"{stage_name}·第{round_no}轮"
    elif stage_name:
        label = stage_name
    else:
        label = f"第{round_no}轮"
    if leg:
        label += "·首回合" if leg == 1 else "·次回合"
    return RoundRef(
        comp,
        stage_id,
        stage_name,
        round_no,
        leg,
        label,
        stage_ids=stage_ids,
        display_round=display_round,
    )


def parse_round_token(cfg: dict, token) -> tuple[str | None, int]:
    """兼容旧接口：返回 (赛事, 轮次号)。新代码请用 parse_round_ref。"""
    ref = parse_round_ref(cfg, token)
    if ref.stage_round is None:
        raise ValueError(f"轮次需包含数字: {token}")
    return ref.competition, ref.stage_round


def weather_ranges(cfg: dict) -> dict:
    return parse_json_object(cfg.get("weather_ranges", {}))


def weather_probabilities(cfg: dict) -> dict:
    return parse_json_object(cfg.get("weather_probabilities", {}))


def roll_weather(cfg: dict) -> str:
    """按配置概率掷一种天气。"""
    probs = weather_probabilities(cfg)
    items = list(probs.items())
    total = sum(float(v) for _, v in items)
    if total <= 0:
        return WX_CLOUDY
    r = random.uniform(0, total)
    acc = 0.0
    for name, p in items:
        acc += float(p)
        if r <= acc:
            return name
    return items[-1][0] if items else WX_CLOUDY


def weather_coef(cfg: dict, weather: str | None) -> float:
    """天气系数：S8 表比例拉伸到 0.75-1.25，区间内均匀。"""
    ranges = weather_ranges(cfg)
    bounds = ranges.get(weather or "")
    if not bounds:
        return 1.0
    lo, hi = float(bounds[0]), float(bounds[1])
    if hi <= lo:
        return lo
    return random.uniform(lo, hi)


def roll_weather_with_coef(cfg: dict) -> tuple[str, float]:
    """掷天气并抽定系数（一次抽定、落库固化，平台推送同源）。

    返回 (weather, coef)：coef 固定 round(.,4) 存储，跨端比对不因浮点尾数漂移。
    """
    weather = roll_weather(cfg)
    return weather, round(weather_coef(cfg, weather), 4)
