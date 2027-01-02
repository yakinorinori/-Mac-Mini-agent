"""天気予報（Open-Meteo。無料、APIキー不要）。

送るのは地点の緯度・経度と日付だけ（予定や依頼文は送らない）。地名から緯度・経度への変換は
/weather 地名 の設定時に1回だけ行い、結果を assistant.db に保存する。
"""
import httpx

GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
TIMEOUT_SECONDS = 10
MAX_FORECAST_DAYS = 14

# WMOの天気コード → 日本語
CODES = {
    0: "快晴", 1: "晴れ", 2: "晴れ時々曇り", 3: "曇り", 45: "霧", 48: "霧",
    51: "弱い霧雨", 53: "霧雨", 55: "強い霧雨", 56: "着氷性の霧雨", 57: "着氷性の霧雨",
    61: "小雨", 63: "雨", 65: "大雨", 66: "着氷性の雨", 67: "着氷性の雨",
    71: "小雪", 73: "雪", 75: "大雪", 77: "霧雪", 80: "にわか雨", 81: "にわか雨", 82: "激しいにわか雨",
    85: "にわか雪", 86: "激しいにわか雪", 95: "雷雨", 96: "雷雨（ひょう）", 99: "激しい雷雨（ひょう）",
}
UMBRELLA_PERCENT = 50


class WeatherError(Exception):
    pass


def fetch_json(url, params):
    try:
        response = httpx.get(url, params=params, timeout=TIMEOUT_SECONDS)
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError) as e:
        raise WeatherError(f"天気の取得に失敗しました（{type(e).__name__}）") from None


def geocode(name: str, fetch=None) -> dict:
    data = (fetch or fetch_json)(GEOCODE_URL, {"name": name, "count": 1, "language": "ja", "format": "json"})
    results = data.get("results") or []
    if not results:
        raise WeatherError(f"地点が見つかりません: {name}")
    first = results[0]
    label = "、".join(p for p in (first.get("admin1"), first.get("name")) if p)
    return {"name": label or name, "latitude": first["latitude"], "longitude": first["longitude"]}


def forecast(latitude, longitude, day, fetch=None) -> dict:
    data = (fetch or fetch_json)(FORECAST_URL, {
        "latitude": latitude, "longitude": longitude, "timezone": "Asia/Tokyo",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "start_date": day.isoformat(), "end_date": day.isoformat(),
    })
    daily = data.get("daily") or {}
    try:
        return {
            "code": daily["weather_code"][0],
            "max": daily["temperature_2m_max"][0],
            "min": daily["temperature_2m_min"][0],
            "rain": daily.get("precipitation_probability_max", [None])[0],
        }
    except (KeyError, IndexError, TypeError):
        raise WeatherError("天気の形式が読めませんでした") from None


def describe(place: str, value: dict) -> str:
    sky = CODES.get(value["code"], "不明")
    text = f"🌤 {place}の天気: {sky}、最高{round(value['max'])}℃ / 最低{round(value['min'])}℃"
    if value.get("rain") is not None:
        text += f"、降水確率{value['rain']}%"
        if value["rain"] >= UMBRELLA_PERCENT:
            text += "\n☔ 傘を持って出かけましょう"
    return text
