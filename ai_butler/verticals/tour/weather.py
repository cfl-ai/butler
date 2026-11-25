"""实时天气采集（U96/U97）。

裁定 U96（2026-10-26）
---------------------
主源 **Open-Meteo**（免费、无 key、CC BY 4.0）。U37 原选的和风天气保留为
**可选增强**——需要 key，本项目没有配置；没有 key 就明说没有，
不拿别家的数据冒充和风。地理编码（地名→坐标）用同一提供方的免费 API；
 nominatim 本机实测连接重置，不采用（U71「不做地址反查」的立场在地名解析
上有一个例外：不反查「精确地址」，只解析「城市名」，且结果带歧义标记）。

补充裁定（2026-11-18）
---------------------
Open-Meteo 在本机网络下**间歇不可达**：api.open-meteo.com 实测 000 超时
与恢复交替出现（当天 16:48 失败 → 17:02 恢复 → 17:20 再次超时），而
wttr.in（免费、无 key、j1 JSON 端点）实测 200/1.5s 稳定。据此：
**wttr.in 升为主源，Open-Meteo 降为备用源**，由 `FailoverWeather` 串联——
某一跳失败自动切下一源，全部失败时如实抛出并列出每一跳的原因。
这不违反 U97「禁止回退」：failover 切换的是**源**，每一跳拿到的都是
**当下新采集**的数据——拿旧数据冒充新采集才是回退。每条事实带
`provider` 标记（表 11：统一来源标记），走的是 wttr 还是 open-meteo
可追溯。wttr.in 免费端点最多 3 天预报：请求超过 3 天时本实现**如实报错**
触发 failover，而不是静默只回 3 天（不让预报静默变短）。

裁定 U97（2026-10-26）
---------------------
「实时」必须被定义成可检验的语义：**数据获取时间距当前 ≤ TTL（默认 10 分钟）**。
每条天气事实带 `fetched_at`；缓存只吐新鲜数据，过期重新采集；
采集失败照实报错（表 12：失败不回退到「假装成功」）。"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol, Sequence

import httpx

from ai_butler.verticals.tour.sources import CollectedFact, CollectError

#: Open-Meteo 天气预报 API（免费无 key）
OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
#: Open-Meteo 地理编码 API（免费无 key；地名 → 坐标）
OPEN_METEO_GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
#: 预报最多取几天。Open-Meteo 免费额度内 7 天足够，再长只会把上下文撑大（U119）
MAX_FORECAST_DAYS = 7

#: WMO 天气码 → 中文（Open-Meteo `weather_code` 用的就是 WMO 4677 码表）
WMO_CODE_TEXT: dict[int, str] = {
    0: "晴", 1: "大致晴朗", 2: "多云", 3: "阴",
    45: "雾", 48: "冻雾",
    51: "毛毛雨", 53: "小雨", 55: "中毛毛雨",
    56: "冻毛毛雨", 57: "冻小雨",
    61: "小雨", 63: "中雨", 65: "大雨",
    66: "冻雨", 67: "强冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
    80: "小阵雨", 81: "阵雨", 82: "强阵雨",
    85: "阵雪", 86: "强阵雪",
    95: "雷暴", 96: "雷暴伴冰雹", 99: "强雷暴伴冰雹",
}


class WeatherError(RuntimeError):
    """天气采集失败。**禁止回退**（表 12）：拿旧数据冒充新采集是回退的一种。"""


@dataclass(frozen=True)
class GeoPoint:
    """地名解析结果（U96）。"""

    name: str
    latitude: float
    longitude: float
    country: str = ""
    admin1: str = ""
    #: 同名地点数量 > 1 时为 True（如「北京」在重庆也有一个）——
    #: 解析带歧义时必须在输出里说，不能悄悄取第一条当唯一答案
    ambiguous: bool = False


@dataclass(frozen=True)
class WeatherFact:
    """一条当前天气事实。**公共数据**，不含任何用户私有信息。"""

    latitude: float
    longitude: float
    temperature_c: float
    weather_code: int
    weather_text: str
    wind_kmh: float
    #: 获取时间（UTC ISO8601）——「实时」的可检验锚点（U97）
    fetched_at: str
    provider: str
    #: 地名解析结果（经 geocode 采集时有；直接给坐标时为 None）
    place: GeoPoint | None = None
    #: 是否来自缓存（U97：走缓存与走源必须可区分）
    from_cache: bool = False

    def age_seconds(self, *, now: float | None = None) -> float:
        """距获取时间过了多少秒。"""
        try:
            stamp = datetime.fromisoformat(self.fetched_at.replace("Z", "+00:00"))
        except ValueError:
            return float("inf")
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return max(0.0, (now if now is not None else time.time())
                   - stamp.timestamp())

    def is_stale(self, *, ttl_seconds: float, now: float | None = None) -> bool:
        """是否已超 TTL（U97 的「实时」判定）。"""
        return self.age_seconds(now=now) > ttl_seconds

    def as_payload(self) -> dict[str, Any]:
        """转为采集结果 payload（source 页存原始码 + 译文两份）。"""
        return {
            "latitude": self.latitude,
            "longitude": self.longitude,
            "temperature_c": self.temperature_c,
            "weather_code": self.weather_code,
            "weather_text": self.weather_text,
            "wind_kmh": self.wind_kmh,
            "fetched_at": self.fetched_at,
            "from_cache": self.from_cache,
            "place": (None if self.place is None else {
                "name": self.place.name, "country": self.place.country,
                "admin1": self.place.admin1, "ambiguous": self.place.ambiguous}),
        }


class WeatherPort(Protocol):
    """天气采集端口。真机实现走 Open-Meteo；测试注入假实现。"""

    async def current(self, *, latitude: float, longitude: float) -> WeatherFact: ...

    async def geocode(self, name: str) -> GeoPoint | None: ...


@dataclass(frozen=True)
class DailyForecast:
    """一天的预报（U119）。**不是实况**：日最高/最低与降水概率是当日汇总。

    为什么不塞进 `WeatherFact`：「当前 20℃」和「明天 15~24℃、六成概率下雨」
    是两种事实，混在一个结构里，下游只能靠字段名猜哪个是哪个（E-44 老路）。
    """

    date: str                   # 当地日期 YYYY-MM-DD
    weather_code: int
    weather_text: str
    temp_max_c: float
    temp_min_c: float
    #: 当日最大降水概率（%）；源没给就是 0，不编造
    precip_prob_max: int
    precip_mm: float

    def as_payload(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "weather_code": self.weather_code,
            "weather_text": self.weather_text,
            "temp_max_c": self.temp_max_c,
            "temp_min_c": self.temp_min_c,
            "precip_prob_max": self.precip_prob_max,
            "precip_mm": self.precip_mm,
            # 现成的一句话：模型照着说就不会漏单位（实测过「降水概率0」
            # 这种念法 —— 数字给了，单位没给，读起来像 0 次）
            "text": (f"{self.date} {self.weather_text} "
                     f"{self.temp_min_c}~{self.temp_max_c}℃，"
                     f"降水概率{self.precip_prob_max}%"),
        }


class ForecastPort(Protocol):
    """**可选**能力：能给未来几天预报的天气源。

    与 `WeatherPort` 分开声明，而不是给它加方法 —— 加方法会让所有既有实现
    （含测试替身）在协议意义上立刻不合格（E-102 同族）。调用侧用
    `getattr(port, "forecast", None)` 探测：没有就如实说「这个源不提供预报」，
    而不是假装查到了。
    """

    async def forecast(self, *, latitude: float, longitude: float,
                       days: int = 3) -> tuple[DailyForecast, ...]: ...


class OpenMeteoWeather:
    """Open-Meteo 实现：当前天气 + 地名解析（U96）。

    `transport` 是测试缝（`httpx.MockTransport`）；`forecast_url` /
    `geocode_url` 可覆盖以便指向镜像。
    """

    name = "open-meteo"

    def __init__(self, *, timeout: float = 10.0,
                 timezone_name: str = "UTC",
                 daily_timezone: str = "auto",
                 forecast_url: str = OPEN_METEO_FORECAST_URL,
                 geocode_url: str = OPEN_METEO_GEOCODE_URL,
                 transport: httpx.BaseTransport | None = None) -> None:
        for url in (forecast_url, geocode_url):
            if not url.startswith("https://"):
                raise WeatherError(f"Open-Meteo URL 必须 https：{url!r}")
        self._timeout = timeout
        # 固定 UTC：`current.time` 原样进 fetched_at，本地时间会让
        # 「距现在多久」差出整个时区偏移（本模块第一版就踩了这个坑）
        self._timezone = timezone_name
        # 预报日期必须是**当地日期**（U119）：用 UTC 取 daily，东八区
        # 早上 8 点前算出来的「今天」会是昨天 —— 用户问「明天」直接错一天。
        # "auto" 让源按坐标所在时区返回日期。
        self._daily_timezone = daily_timezone
        self._forecast_url = forecast_url
        self._geocode_url = geocode_url
        self._transport = transport

    async def current(self, *, latitude: float, longitude: float) -> WeatherFact:
        params = {
            "latitude": latitude,
            "longitude": longitude,
            "current": "temperature_2m,weather_code,wind_speed_10m",
            "timezone": self._timezone,
        }
        async with httpx.AsyncClient(timeout=self._timeout,
                                     transport=self._transport) as client:
            try:
                response = await client.get(self._forecast_url, params=params)
                response.raise_for_status()
            except httpx.HTTPError as exc:
                raise WeatherError(f"Open-Meteo 天气预报请求失败：{exc}") from exc
            data: Mapping[str, Any] = response.json()
        current = data.get("current") or {}
        try:
            code = int(current["weather_code"])
            temperature = float(current["temperature_2m"])
        except (KeyError, TypeError, ValueError) as exc:
            # 错误信息要指名缺的是哪个字段。写成「缺少 current 字段：['time']」
            # 会把「现有字段」当成「缺少字段」，排查时指向完全相反的方向。
            missing = [k for k in ("weather_code", "temperature_2m")
                       if k not in current]
            raise WeatherError(
                f"Open-Meteo 响应缺少字段 {missing}"
                f"（current 现有：{sorted(current)}）") from exc
        fetched_at = str(current.get("time") or "")
        return WeatherFact(
            latitude=float(data.get("latitude", latitude)),
            longitude=float(data.get("longitude", longitude)),
            temperature_c=round(temperature, 1),
            weather_code=code,
            weather_text=WMO_CODE_TEXT.get(code, f"未知天气码 {code}"),
            wind_kmh=round(float(current.get("wind_speed_10m") or 0.0), 1),
            fetched_at=fetched_at,
            provider=self.name,
        )

    async def forecast(self, *, latitude: float, longitude: float,
                       days: int = 3) -> tuple[DailyForecast, ...]:
        """取未来 `days` 天预报（U119）。真实源，不做任何插值/补齐。"""
        try:
            count = max(1, min(int(days), MAX_FORECAST_DAYS))
        except (TypeError, ValueError):
            count = 3
        params = {
            "latitude": latitude,
            "longitude": longitude,
            "daily": ("weather_code,temperature_2m_max,temperature_2m_min,"
                      "precipitation_probability_max,precipitation_sum"),
            "forecast_days": count,
            "timezone": self._daily_timezone,
        }
        async with httpx.AsyncClient(timeout=self._timeout,
                                     transport=self._transport) as client:
            try:
                response = await client.get(self._forecast_url, params=params)
                response.raise_for_status()
            except httpx.HTTPError as exc:
                raise WeatherError(f"Open-Meteo 预报请求失败：{exc}") from exc
            data: Mapping[str, Any] = response.json()
        daily = data.get("daily") or {}
        dates = list(daily.get("time") or ())
        if not dates:
            raise WeatherError(
                f"Open-Meteo 预报响应没有 daily.time（顶层字段：{sorted(data)}）")
        out: list[DailyForecast] = []
        for index, day in enumerate(dates[:count]):
            try:
                code = int(daily["weather_code"][index])
                t_max = float(daily["temperature_2m_max"][index])
                t_min = float(daily["temperature_2m_min"][index])
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                # 缺哪天就报哪天，不让整条预报静默变短
                raise WeatherError(
                    f"Open-Meteo 预报在第 {index + 1} 天缺字段"
                    f"（daily 现有：{sorted(daily)}）") from exc
            prob = daily.get("precipitation_probability_max") or ()
            rain = daily.get("precipitation_sum") or ()
            out.append(DailyForecast(
                date=str(day),
                weather_code=code,
                weather_text=WMO_CODE_TEXT.get(code, f"未知天气码 {code}"),
                temp_max_c=round(t_max, 1),
                temp_min_c=round(t_min, 1),
                precip_prob_max=int(round(float(prob[index] or 0))) if index < len(prob) else 0,
                precip_mm=round(float(rain[index] or 0.0), 1) if index < len(rain) else 0.0,
            ))
        return tuple(out)

    async def geocode(self, name: str) -> GeoPoint | None:
        query = (name or "").strip()
        if not query:
            return None
        params = {"name": query, "count": 5, "language": "zh", "format": "json"}
        async with httpx.AsyncClient(timeout=self._timeout,
                                     transport=self._transport) as client:
            try:
                response = await client.get(self._geocode_url, params=params)
                response.raise_for_status()
            except httpx.HTTPError as exc:
                raise WeatherError(f"Open-Meteo 地名解析请求失败：{exc}") from exc
            data: Mapping[str, Any] = response.json()
        results = data.get("results") or []
        if not results:
            return None
        top = results[0]
        try:
            return GeoPoint(
                name=str(top.get("name") or query),
                latitude=float(top["latitude"]),
                longitude=float(top["longitude"]),
                country=str(top.get("country") or ""),
                admin1=str(top.get("admin1") or ""),
                ambiguous=len(results) > 1,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise WeatherError(f"地名解析响应缺少坐标字段：{exc}") from exc


#: wttr.in 主端点（j1 JSON，免费无 key）
WTTR_BASE_URL = "https://wttr.in"
#: wttr.in 免费端点能给的最多预报天数。超过就在本源**如实报错**触发 failover，
#: 不静默只回 3 天（E-117 同族：让预报静默变短和静默缺字段同罪）
WTTR_MAX_FORECAST_DAYS = 3

#: wttr.in 天气码（WorldWeatherOnline 码表）→ 中文。
#: **与 WMO 4677 码表不是一套**：wttr 的 "113" 是晴，塞进 WMO 表会读出
#: 错误天气——所以这里单独一张表，不许复用 `WMO_CODE_TEXT`（E-44：两处
#: 口径迟早分叉）。
WTTR_CODE_TEXT: dict[int, str] = {
    113: "晴", 114: "大致晴朗", 116: "多云", 119: "阴", 122: "阴",
    143: "薄雾", 248: "雾", 260: "冻雾",
    176: "小阵雨", 263: "零星毛毛雨", 266: "毛毛雨",
    281: "冻毛毛雨", 284: "强冻毛毛雨",
    293: "零星小雨", 296: "小雨", 299: "中雨（间歇）", 302: "中雨",
    305: "大雨（间歇）", 308: "大雨",
    311: "小冻雨", 314: "中到大冻雨",
    317: "小雨夹雪", 320: "中到大雨夹雪",
    323: "零星小雪", 326: "小雪", 329: "零星中雪", 332: "中雪",
    335: "零星大雪", 338: "大雪",
    350: "冰粒",
    353: "小阵雨", 356: "中到大阵雨", 359: "暴雨",
    362: "小阵性雨夹雪", 365: "中到大阵性雨夹雪",
    368: "小阵雪", 371: "中到大阵雪",
    374: "小阵性冰粒", 377: "中到大阵性冰粒",
    179: "零星小雪", 182: "零星雨夹雪", 185: "零星冻毛毛雨",
    200: "雷暴", 227: "吹雪", 230: "暴风雪",
    386: "零星雷阵雨", 389: "雷阵雨",
    392: "零星雷伴雪", 395: "雷伴大雪",
    # --- wttr.in 新上游扩展码（2026-11-25 实测）---
    # wttr.in 更换数据上游后开始返回经典 WWO 码表之外的码：本机当天 3 天
    # 小时级码集合出现 {146, 149}，官方 weatherDesc 分别为 Smoke / Smoky
    # haze。码表是**快照不是合同**——上游随时可能再冒新码，所以表外码
    # 一律走 `_wttr_weather_text` 用源自带的 weatherDesc 兜底（描述来自
    # 数据源本身，不是本地编造的映射）。
    146: "烟", 149: "烟霾",
}


def _wttr_weather_text(code: int, row: Mapping[str, Any]) -> str:
    """wttr 天气码 → 中文文案。

    三级口径：① 表内码直接用审过的中文；② 表外码取**源自带**
    `weatherDesc[0].value`（英文官方描述，原样透出并标注源码，
    让上层模型/用户知道这不是本地翻译）；③ 连描述都没有才报
    「未知天气码 N」——宁可透明，不编造映射。
    """
    known = WTTR_CODE_TEXT.get(code)
    if known is not None:
        return known
    for entry in (row.get("weatherDesc") or ()):
        if isinstance(entry, Mapping):
            desc = str(entry.get("value") or "").strip()
            if desc:
                return f"{desc}（源码 {code}）"
    return f"未知天气码 {code}"


class WttrWeather:
    """wttr.in 实现：实况 + ≤3 天预报 + 地名解析（2026-11-18 主源）。

    `transport` 是测试缝（`httpx.MockTransport`）；`base_url` 可覆盖以便
    指向镜像。j1 端点对「坐标」与「城市名」都接受：`wttr.in/30.25,120.17`
    与 `wttr.in/杭州` 返回同一结构，因此本实现同时覆盖
    `current` / `forecast`（按坐标）与 `geocode`（按城市名）。
    """

    name = "wttr.in"

    def __init__(self, *, timeout: float = 10.0,
                 base_url: str = WTTR_BASE_URL,
                 transport: httpx.BaseTransport | None = None) -> None:
        if not base_url.startswith("https://"):
            raise WeatherError(f"wttr.in URL 必须 https：{base_url!r}")
        self._timeout = timeout
        self._base_url = base_url.rstrip("/")
        self._transport = transport

    async def _get_j1(self, location: str) -> Mapping[str, Any]:
        url = f"{self._base_url}/{location}"
        async with httpx.AsyncClient(timeout=self._timeout,
                                     transport=self._transport) as client:
            try:
                response = await client.get(url, params={"format": "j1"})
                response.raise_for_status()
            except httpx.HTTPError as exc:
                raise WeatherError(f"wttr.in 请求失败（{location}）：{exc}") from exc
            data: Mapping[str, Any] = response.json()
        if not data.get("current_condition"):
            raise WeatherError(
                f"wttr.in 响应没有 current_condition（顶层字段：{sorted(data)}）")
        return data

    async def current(self, *, latitude: float, longitude: float) -> WeatherFact:
        data = await self._get_j1(f"{latitude},{longitude}")
        row = dict(data["current_condition"][0] or {})
        try:
            code = int(row["weatherCode"])
            temperature = float(row["temp_C"])
        except (KeyError, TypeError, ValueError) as exc:
            missing = [k for k in ("weatherCode", "temp_C") if k not in row]
            raise WeatherError(
                f"wttr.in 实况缺少字段 {missing}（现有：{sorted(row)}）") from exc
        # fetched_at = **数据获取时间**（U97 的新鲜度锚点语义）。wttr.in 的
        # localObsDateTime 不带时区标记，拿它算 age 会差出时区偏移——
        # 本实现以采集时刻为准（刚取回来的就是新鲜的，语义自洽）。
        fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return WeatherFact(
            latitude=latitude, longitude=longitude,
            temperature_c=round(temperature, 1),
            weather_code=code,
            weather_text=_wttr_weather_text(code, row),
            wind_kmh=round(float(row.get("windspeedKmph") or 0.0), 1),
            fetched_at=fetched_at,
            provider=self.name,
        )

    async def forecast(self, *, latitude: float, longitude: float,
                       days: int = 3) -> tuple[DailyForecast, ...]:
        try:
            count = max(1, min(int(days), MAX_FORECAST_DAYS))
        except (TypeError, ValueError):
            count = 3
        if count > WTTR_MAX_FORECAST_DAYS:
            raise WeatherError(
                f"wttr.in 免费端点最多 {WTTR_MAX_FORECAST_DAYS} 天预报"
                f"（请求 {count} 天）——多天预报请由备用源承接")
        data = await self._get_j1(f"{latitude},{longitude}")
        day_rows = list(data.get("weather") or ())
        if not day_rows:
            raise WeatherError(
                f"wttr.in 预报响应没有 weather（顶层字段：{sorted(data)}）")
        out: list[DailyForecast] = []
        for index, day in enumerate(day_rows[:count]):
            hourly = list(day.get("hourly") or ())
            if not hourly:
                raise WeatherError(
                    f"wttr.in 预报第 {index + 1} 天没有 hourly")
            # 日天气取正午时段（time=="1200"），没有就取中间段——
            # 日最高最低温是 day 级字段，天气现象只有 hourly 级的
            midday = next((h for h in hourly
                           if str(h.get("time")) == "1200"),
                          hourly[len(hourly) // 2])
            try:
                code = int(midday["weatherCode"])
                t_max = float(day["maxtempC"])
                t_min = float(day["mintempC"])
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                raise WeatherError(
                    f"wttr.in 预报第 {index + 1} 天缺字段"
                    f"（day 现有：{sorted(day)}）") from exc
            probs = [int(h.get("chanceofrain") or 0) for h in hourly]
            probs += [int(h.get("chanceofsnow") or 0) for h in hourly]
            out.append(DailyForecast(
                date=str(day.get("date") or ""),
                weather_code=code,
                weather_text=_wttr_weather_text(code, midday),
                temp_max_c=round(t_max, 1),
                temp_min_c=round(t_min, 1),
                precip_prob_max=max(probs) if probs else 0,
                precip_mm=round(float(day.get("totalprecipMM") or 0.0), 1),
            ))
        return tuple(out)

    async def geocode(self, name: str) -> GeoPoint | None:
        query = (name or "").strip()
        if not query:
            return None
        data = await self._get_j1(query)
        areas = list(data.get("nearest_area") or ())
        if not areas:
            return None
        top = dict(areas[0] or {})
        try:
            latitude = float(top["latitude"])
            longitude = float(top["longitude"])
        except (KeyError, TypeError, ValueError) as exc:
            raise WeatherError(
                f"wttr.in 地名解析缺少坐标字段：{exc}") from exc

        def _first(field: str) -> str:
            values = list(top.get(field) or ())
            return str(values[0].get("value") or "") if values else ""

        return GeoPoint(
            name=_first("areaName") or query,
            latitude=latitude, longitude=longitude,
            country=_first("country"), admin1=_first("region"),
            ambiguous=len(areas) > 1,
        )


class FailoverWeather:
    """多源串联故障转移（2026-11-18 补充裁定）。

    - 按 `ports` 顺序逐源尝试，某一跳抛 `WeatherError` 就切下一源；
    - 某源没有某方法（如只做实况不做地名解析）就**跳过**并记录，
      不把"没这能力"当成失败冒充（探测式能力声明，ForecastPort 同款）；
    - 全部源失败时如实抛出，错误信息列出每一跳的失败原因，不吞细节；
    - 每条返回事实自带 `provider`，走的是哪个源可追溯。
    """

    def __init__(self, ports: Sequence[WeatherPort]) -> None:
        ports = tuple(ports)
        if not ports:
            raise WeatherError("FailoverWeather 至少需要一个天气源")
        self._ports = ports
        #: 聚合名（缓存键不参与，仅日志/证据用）：如 "wttr.in+open-meteo"
        self.name = "+".join(
            str(getattr(p, "name", type(p).__name__)) for p in ports)

    async def _try(self, method: str, **kwargs: Any) -> Any:
        failures: list[str] = []
        for port in self._ports:
            label = str(getattr(port, "name", type(port).__name__))
            handler = getattr(port, method, None)
            if handler is None:
                failures.append(f"{label}：不提供 {method}")
                continue
            try:
                return await handler(**kwargs)
            except WeatherError as exc:
                failures.append(f"{label}：{exc}")
        raise WeatherError(
            f"全部 {len(self._ports)} 个天气源失败 → " + "；".join(failures))

    async def current(self, *, latitude: float,
                      longitude: float) -> WeatherFact:
        fact = await self._try("current", latitude=latitude, longitude=longitude)
        return fact

    async def forecast(self, *, latitude: float, longitude: float,
                       days: int = 3) -> tuple[DailyForecast, ...]:
        return await self._try("forecast", latitude=latitude,
                               longitude=longitude, days=days)

    async def geocode(self, name: str) -> GeoPoint | None:
        return await self._try("geocode", name=name)


class WeatherCache:
    """TTL 缓存 + 单飞（U97）。

    - 只吐**新鲜**数据（age ≤ ttl）；过期重新采集；
    - 同一坐标并发只打一次源（单飞）——免费 API 有限流，
    一次页面刷新不该变成 N 次上游请求；
    - 采集失败照实抛出，**不吐陈旧数据冒充新鲜**。
    """

    def __init__(self, port: WeatherPort, *, ttl_seconds: float = 600.0) -> None:
        if ttl_seconds <= 0:
            raise WeatherError("weather TTL 必须为正")
        self._port = port
        self._ttl = ttl_seconds
        self._facts: dict[tuple[float, float], WeatherFact] = {}
        self._inflight: dict[tuple[float, float], asyncio.Future] = {}
        #: 预报缓存：(lat, lon, days) → (写入时刻, 预报)
        self._forecasts: dict[tuple[float, float, int],
                              tuple[float, tuple[DailyForecast, ...]]] = {}

    @staticmethod
    def _key(latitude: float, longitude: float) -> tuple[float, float]:
        # 与 U71 同口径的粗化：3 位小数 ≈ 110 m。
        # 不粗化则「北京」两次查询坐标差 1e-6 就会打两次源。
        return (round(latitude, 3), round(longitude, 3))

    async def current(self, *, latitude: float, longitude: float) -> WeatherFact:
        key = self._key(latitude, longitude)
        cached = self._facts.get(key)
        if cached is not None and not cached.is_stale(ttl_seconds=self._ttl):
            # dataclasses.replace 保里子（place 等）只换 from_cache 标记
            return replace(cached, from_cache=True)
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.ensure_future(
                self._port.current(latitude=latitude, longitude=longitude))
            self._inflight[key] = task
        try:
            fact = await asyncio.shield(task)
        finally:
            # shield 让等待方被取消时不牵连共享任务；
            # 只摘自己放进去的那个，别把后来者新建的任务顺手清掉
            if self._inflight.get(key) is task:
                self._inflight.pop(key, None)
        self._facts[key] = fact
        return fact

    async def forecast(self, *, latitude: float, longitude: float,
                       days: int = 3) -> tuple[DailyForecast, ...]:
        """预报缓存（U119）。**按 (坐标, 天数) 缓存**：3 天与 7 天不是一回事，
        共用一格会让「问明天」拿到按 7 天缓存的长度，或反之。"""
        inner = getattr(self._port, "forecast", None)
        if inner is None:
            raise WeatherError(
                f"当前天气源 {type(self._port).__name__} 不提供预报能力")
        try:
            count = max(1, min(int(days), MAX_FORECAST_DAYS))
        except (TypeError, ValueError):
            count = 3
        key = (*self._key(latitude, longitude), count)
        cached = self._forecasts.get(key)
        if cached is not None and (time.time() - cached[0]) <= self._ttl:
            return cached[1]
        fresh = await inner(latitude=latitude, longitude=longitude, days=count)
        self._forecasts[key] = (time.time(), fresh)
        return fresh

    async def geocode(self, name: str) -> GeoPoint | None:
        return await self._port.geocode(name)


class WeatherCollector:
    """把天气端口桥接成统一采集端口（U37 的 `CollectorPort`）。

    `subject` 两种形态：`"lat,lon"` 直接取坐标；其它按地名解析
    （解析失败 = 采集失败，记入 `failures`，不猜坐标）。
    """

    def __init__(self, weather: WeatherPort) -> None:
        self._weather = weather

    async def fetch(self, kind: str, *, subject: str) -> CollectedFact:
        if kind != "weather":
            raise CollectError(
                f"WeatherCollector 只服务 weather，不服务 {kind!r}："
                f"没有免费可达的真实源，不假装有（U96）")
        text = (subject or "").strip()
        place: GeoPoint | None = None
        if text:
            head = text.split(",", 1)
            try:
                latitude, longitude = float(head[0]), float(head[1])
            except (IndexError, ValueError):
                point = await self._weather.geocode(text)
                if point is None:
                    raise CollectError(f"地名 {text!r} 解析不到坐标")
                place, latitude, longitude = point, point.latitude, point.longitude
        else:
            raise CollectError("天气采集必须有地名或坐标")
        fact = await self._weather.current(latitude=latitude, longitude=longitude)
        evidence_id = f"{fact.provider}:{fact.fetched_at}"
        return CollectedFact(
            kind="weather",
            subject=text or f"{latitude:.3f},{longitude:.3f}",
            payload={**fact.as_payload(),
                     **({"place_name": place.name} if place else {})},
            provider=fact.provider,
            evidence_id=evidence_id,
            low_confidence=bool(place and place.ambiguous),
        )
