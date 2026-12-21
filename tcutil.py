#rpb time&calenderUtil
import ConfigManager
import getCalendar
import datetime
import re

# parse_datetime で使える書式指定子
_DATETIME_FIELDS = {
    "%Y": r"(?P<year>[0-9]{4})",
    "%m": r"(?P<month>[0-9]{2})",
    "%d": r"(?P<day>[0-9]{2})",
    "%H": r"(?P<hour>[0-9]{2})",
    "%M": r"(?P<minute>[0-9]{2})",
    "%S": r"(?P<second>[0-9]{2})",
    "%z": r"(?P<tz>Z|[+-][0-9]{2}:?[0-9]{2})",
}


def parse_datetime(text, fmt):
    """datetime.datetime.strptime の代わり。使える書式は %Y %m %d %H %M %S %z だけ（桁数は固定）。

    アプリは起動時にロケールを ja-JP に設定するが、strptime はこの名前を解釈できず、
    正しい日時でも必ず ValueError（unknown locale）になる。そのためロケールを使わずに読み取る。
    読み取れなければ、strptime と同じく ValueError（文字列でなければ TypeError）を送出する。
    """
    pattern = "".join(
        _DATETIME_FIELDS[part] if part in _DATETIME_FIELDS else re.escape(part)
        for part in re.split(r"(%[A-Za-z])", fmt)
    )
    match = re.fullmatch(pattern, text)
    if not match:
        raise ValueError(f"time data {text!r} does not match format {fmt!r}")
    values = match.groupdict()
    tz = values.pop("tz", None)
    tzinfo = None
    if tz == "Z":
        tzinfo = datetime.timezone.utc
    elif tz:
        offset = datetime.timedelta(hours=int(tz[1:3]), minutes=int(tz[-2:]))
        tzinfo = datetime.timezone(-offset if tz[0] == "-" else offset)
    return datetime.datetime(**{name: int(value) for name, value in values.items()}, tzinfo=tzinfo)


class TimeManager:
    def __init__(self):
        """時間を管理する"""
        self.config = ConfigManager.ConfigManager()

    def replace_milliseconds(self, minutes):
        """
        引数の分数をミリ秒に変換して返す関数

        Args:
            minutes (int): 変換したい分数
        
        Returns:
            int: 分数をミリ秒に変換した値
        """
        milliseconds = minutes * 60 * 1000
        return int(milliseconds)

    def calculate_time_difference(self, current_time, program_start_time):
        """
        現在時刻と番組開始時間の差をミリ秒で返す関数
        Args:
            current_time (datetime.datetime): 現在の日時
            program_start_time (datetime.datetime): 番組の開始時間
        Returns:
            int: 現在時刻と番組開始時間の差をミリ秒で表した値
        """
        time_difference = program_start_time - current_time
        return int(time_difference.total_seconds() * 1000)


class CalendarUtil:
    def __init__(self):
        """カレンダーを扱う"""
        self.dateData = getCalendar.Calendar()

    def getDateValue(self):
        """日付データを取得（ラジオの日付ルール: 翌朝5時までを今日として扱う）"""
        current = datetime.datetime.now()
        
        # ラジオの日付ルール: 翌朝5時までを今日として扱う
        # 現在時刻が5時未満の場合は、前日の日付を使用
        if current.hour < 5:
            # 5時未満の場合は前日の日付を基準とする
            base_date = current.date() - datetime.timedelta(days=1)
        else:
            # 5時以降の場合は当日の日付を基準とする
            base_date = current.date()
        
        year = base_date.year
        calendar = self.dateData.generate_calendar(year)
        start_date = base_date
        week_data = self.dateData.get_week_dates(start_date)

        results = []
        for date in week_data:
            year, month, day = date
            # 月末・年末処理
            if day > 31:
                month += 1
                year, month = self.dateData.adjust_date(year, month)                
            formatted_data = f"{year}/{month}/{day}"
            results.append(formatted_data)
        return results

    def transform_date(self, date):
        """日付データをYYYYMMDD形式に変換して返す"""
        if "/" in date:
            # "2026/1/1" -> "20260101"
            parts = date.split("/")
            if len(parts) >= 3:
                year = parts[0]
                month = parts[1].zfill(2)
                day = parts[2].zfill(2)
                return f"{year}{month}{day}"
            else:
                # フォールバック: カンマ区切り形式に変換（後方互換性のため）
                return date.replace("/", ",")
        if "-" in date:
            # "2026-1-1" -> "20260101"
            parts = date.split("-")
            if len(parts) >= 3:
                year = parts[0]
                month = parts[1].zfill(2)
                day = parts[2].zfill(2)
                return f"{year}{month}{day}"
            else:
                return date.replace("-", "")
        if "," in date:
            # "2026,1,1" -> "20260101"
            parts = date.split(",")
            if len(parts) >= 3:
                year = parts[0].strip()
                month = parts[1].strip().zfill(2)
                day = parts[2].strip().zfill(2)
                return f"{year}{month}{day}"
        # 既にYYYYMMDD形式の場合
        if len(date) == 8 and date.isdigit():
            return date
        # その他の形式はそのまま返す（後方互換性のため）
        return date

    def get_radio_date(self):
        """ラジオの日付ルールに従った日付を取得（翌朝5時までを今日として扱う）"""
        current = datetime.datetime.now()
        
        # ラジオの日付ルール: 翌朝5時までを今日として扱う
        # 現在時刻が5時未満の場合は、前日の日付を使用
        if current.hour < 5:
            # 5時未満の場合は前日の日付を基準とする
            base_date = current.date() - datetime.timedelta(days=1)
        else:
            # 5時以降の場合は当日の日付を基準とする
            base_date = current.date()
        
        return base_date.strftime('%Y%m%d')

    def get_radio_base_datetime(self):
        """ラジオ基準日の0:00:00 datetimeを返す"""
        radio_date = self.get_radio_date()
        return datetime.datetime(
            int(radio_date[:4]),
            int(radio_date[4:6]),
            int(radio_date[6:8]),
        )

    def format_now(self):
        now = datetime.datetime.now()

        # 年・月・日・時・分・秒を取得
        year = now.year
        month = now.month
        day = now.day
        hour = now.hour
        minute = now.minute

        # 結果を出力
        return int(f"{year}{month}{day}{hour}{minute}")

