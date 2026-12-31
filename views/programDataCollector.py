# -*- coding: utf-8 -*-
# 番組データ収集モジュール

import threading
import datetime
import gzip
import time
import zlib
from logging import getLogger
import lxml.etree as ET
import requests
import urllib3
import constants
from tcutil import parse_datetime
from views import premium
from views import programmanager
from views import radioManager
from views.programCacheManager import COLLECTED_KEY_PREFIX, ProgramCacheManager

# 1放送局分の約2週間（過去7日〜6日先）を1リクエストで返す
WEEKLY_PROGRAM_URL = programmanager.RADIKO_API_BASE + "/program/station/weekly/{station_id}.xml"
DATE_PROGRAM_URL = programmanager.RADIKO_API_BASE + "/program/station/date/{date}/{station_id}.xml"
# 同じ内容を gzip で圧縮して返す API。通信量が約6分の1になる（週間 約700KB → 約110KB、1日分 約50KB → 約8KB）。
# radiko.jp/v3 は圧縮しないため、こちらを先に使い、使えないときだけ上の URL で取り直す
COMPRESSED_WEEKLY_PROGRAM_URL = programmanager.RADIKO_PROGRAM_API_BASE + "/weekly/{station_id}.xml"
COMPRESSED_DATE_PROGRAM_URL = programmanager.RADIKO_PROGRAM_API_BASE + "/date/{date}/station/{station_id}.xml"
# 1日分を都道府県（エリア）単位でまとめて返す API。タイムフリー30の補完で使う。
# エリアフリーの全110局は約40エリアの取得でそろうため、局ごとに取るよりリクエスト数が約3分の1になる
AREA_DATE_PROGRAM_URL = programmanager.RADIKO_API_BASE + "/program/date/{date}/{area_id}.xml"
COMPRESSED_AREA_DATE_PROGRAM_URL = programmanager.RADIKO_PROGRAM_API_BASE + "/date/{date}/area/{area_id}.xml"

# エリア単位の応答には、ほかのエリアと共通の局も入っていて、必要な局が少ないと局ごとに取るより通信量が増える。
# 週間APIに無い日を補うときは、そのエリアを本拠地とする未取得の局がこの数以上あるときだけエリア単位で取得する
AREA_REQUEST_MIN_STATIONS = 3
# タイムフリー30の補完では、応答に含まれる局のうち必要な局がこの割合以上のエリアだけを使う
# （首都圏・関西圏の各県は応答が大きく、残った1、2局のために取ると局ごとの数倍になる）
BACKFILL_AREA_MIN_RATIO = 0.25

# radiko への負荷を抑えるため、リクエストを送る間隔を最低これだけ空ける（前のリクエストを送った時刻から数える）。
# 前後1週間分と8〜30日前の取得は並行して行うが、間隔はすべての収集器で共有する（合計でこの頻度を超えない）
REQUEST_INTERVAL_SEC = 0.5
# 通信エラーや 429・5xx が返ったら、この時間は間隔を広げて負荷を下げる
SLOW_REQUEST_INTERVAL_SEC = 1.0
SLOW_DOWN_SEC = 600
REQUEST_TIMEOUT_SEC = 15
# 1リクエストあたりの再試行回数と、再試行前の待機（指数的に伸ばす）
MAX_RETRIES = 2
RETRY_BASE_DELAY_SEC = 5
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
# この数の放送局で続けて失敗したら、radiko 側の不調とみなして収集を打ち切る
MAX_CONSECUTIVE_FAILURES = 3
# 打ち切った後、この時間は新たな収集を始めない
ABORT_COOLDOWN_SEC = 600

# collect_weekly_data の結果（last_outcome）
OUTCOME_UP_TO_DATE = "up_to_date"  # 全局収集済みで通信しなかった
OUTCOME_COMPLETED = "completed"  # 取得すべき局をすべて取得した
OUTCOME_PARTIAL = "partial"  # 通信エラーで取得できなかった局がある
OUTCOME_ABORTED = "aborted"  # 失敗が続いたため打ち切った
OUTCOME_STOPPED = "stopped"  # アプリ終了などで停止した
OUTCOME_NOT_STARTED = "not_started"  # 局一覧が無い・打ち切り後の待機中などで始めなかった

# タイムフリー30（ダブルプラン）用に、8〜30日前の番組を補う収集の結果を通知する件数の目安。
# 毎日起動していれば補う日付はほとんど無い（7日前だった日付は前日までに週間APIで取得済み）ため、
# 少ないときは通知しない
BACKFILL_NOTIFY_THRESHOLD = 30
# 圧縮 API で取れず、従来の API では取れたことがこの回数続いたら、その収集の間は圧縮 API を使わない
# （1回の 404 などで切り替えると、残りすべてが圧縮なしになって通信量が増えるため）
COMPRESSED_API_MAX_MISSES = 3

# 収集を打ち切った後の待機期限（time.monotonic 基準）。収集器のインスタンスをまたいで共有する
_cooldown_lock = threading.Lock()
_cooldown_until = 0.0


def cooldown_remaining():
    """収集を打ち切った後の待機の残り秒数（待機中でなければ 0）"""
    with _cooldown_lock:
        return max(0.0, _cooldown_until - time.monotonic())


class _RequestPacer:
    """リクエストを送る間隔を、並行して動くすべての収集器で共有して守る"""

    def __init__(self):
        self._lock = threading.Lock()
        self._next_at = 0.0
        self._slow_until = 0.0

    def reserve(self):
        """次に送れる時刻を予約し、それまでの秒数を返す"""
        with self._lock:
            now = time.monotonic()
            send_at = max(now, self._next_at)
            interval = SLOW_REQUEST_INTERVAL_SEC if now < self._slow_until else REQUEST_INTERVAL_SEC
            self._next_at = send_at + interval
            return send_at - now

    def slow_down(self, retry_after=0):
        """しばらく間隔を広げる。retry_after（秒）の指定があれば、その間はどの収集器も送らない"""
        with self._lock:
            now = time.monotonic()
            self._slow_until = now + SLOW_DOWN_SEC
            self._next_at = max(self._next_at, now + retry_after)


_pacer = _RequestPacer()


class RequestFailed(Exception):
    """再試行しても radiko から応答を得られなかった"""


class CollectionAborted(Exception):
    """収集の停止が要求された"""


class _BackfillEnded(Exception):
    """タイムフリー30が使えなくなったため補完を終える"""


class ProgramDataCollector:
    """全放送局の番組データを収集・管理するクラス"""

    def __init__(self, cache_manager=None):
        self.log = getLogger(f"{constants.LOG_PREFIX}.ProgramDataCollector")
        self.cache_manager = cache_manager or ProgramCacheManager()
        self.radio_manager = None  # 後で設定
        self.collection_thread = None
        self.is_collecting = False
        self.collection_interval = 3600  # 1時間ごと
        self.progress_callback = None
        self._stop_event = threading.Event()
        # 接続を使い回し、リクエストごとの TLS 接続の確立を省く（1件あたり約0.7秒 → 約0.2秒）
        self._session = requests.Session()
        # 1回の収集で送ったリクエスト数と開始時刻（ログ用。再試行も1回と数える）
        self._request_count = 0
        # 1回の収集で受け取ったバイト数（圧縮されていれば圧縮後の大きさ。ログ用）
        self._received_bytes = 0
        self._collection_started_at = 0.0
        # 圧縮 API が使えなかったら、その収集の間は従来の API だけを使う
        self._compressed_api_unavailable = False
        self._compressed_api_misses = 0
        # 週間APIに無い日付を補うために取得した、エリア単位の番組表（週間の収集のたびに空にする）
        self._station_areas = {}
        self._area_programs = {}  # {日付: {放送局ID: [番組]}}
        self._tried_areas = set()  # 取得を試みた (エリアID, 日付)
        self._weekly_remaining = set()  # 週間の収集で、まだ処理が終わっていない放送局ID
        # 直近の collect_weekly_data の結果と、取得に失敗した局数
        self.last_outcome = None
        self.last_failed_count = 0

    def set_radio_manager(self, radio_manager):
        """RadioManagerを設定"""
        self.radio_manager = radio_manager

    def set_progress_callback(self, callback):
        """進捗通知コールバック (current, total, status_text) を設定"""
        self.progress_callback = callback

    def _report_progress(self, current, total, status_text=None):
        if self.progress_callback:
            try:
                self.progress_callback(current, total, status_text)
            except Exception as e:
                self.log.warning(f"Progress callback failed: {e}")

    def _get_station_name(self, station_id):
        if self.radio_manager and hasattr(self.radio_manager, 'stid'):
            return self.radio_manager.stid.get(station_id, station_id)
        return station_id

    def _reset_request_stats(self):
        self._request_count = 0
        self._received_bytes = 0
        self._collection_started_at = time.monotonic()

    def _request_stats(self):
        elapsed = time.monotonic() - self._collection_started_at
        return f"{self._request_count} requests, {self._received_bytes / 1024 / 1024:.1f}MB received in {elapsed:.1f}s"

    def _get(self, url):
        """GET して (応答, 本文) を返す。本文は展開したもの。

        通信量を正確に数えるため、圧縮されたままの本文を読んでから自分で展開する
        （圧縮した応答は Content-Length が無く、requests からは展開後の大きさしか分からないため）。
        """
        headers = {"User-Agent": constants.BROWSER_USER_AGENT, "Accept-Encoding": "gzip, deflate"}
        with self._session.get(url, headers=headers, timeout=REQUEST_TIMEOUT_SEC, stream=True) as response:
            try:
                body = response.raw.read(decode_content=False)
            except (urllib3.exceptions.HTTPError, OSError) as e:
                # 本文の読み込み中の切断・タイムアウトは requests の例外にそろえ、再試行の対象にする
                raise requests.RequestException(f"failed to read response: {e!r}")
        self._received_bytes += len(body)
        encoding = response.headers.get("Content-Encoding", "").strip().lower()
        try:
            if encoding == "gzip":
                body = gzip.decompress(body)
            elif encoding == "deflate":
                try:
                    body = zlib.decompress(body)
                except zlib.error:
                    body = zlib.decompress(body, -zlib.MAX_WBITS)
        except (OSError, EOFError, zlib.error) as e:
            raise requests.RequestException(f"failed to decode {encoding} response: {e}")
        return response, body

    def _fetch_program_xml(self, compressed_url, fallback_url):
        """番組表 XML を圧縮 API から取得し、使えなければ従来の API で取り直す"""
        if self._compressed_api_unavailable:
            return self._fetch_xml(fallback_url)
        try:
            root = self._fetch_xml(compressed_url)
        except RequestFailed as e:
            # 再試行しても応答が無い。圧縮 API のサーバーの不調とみなし、この収集の間は使わない
            self.log.warning(f"Compressed program API failed ({e}); using {programmanager.RADIKO_API_BASE}")
            self._compressed_api_unavailable = True
            return self._fetch_xml(fallback_url)
        if root is not None:
            self._compressed_api_misses = 0
            return root
        root = self._fetch_xml(fallback_url)
        if root is not None:
            # 従来の API では取れた。続くようなら圧縮 API の仕様変更とみなす
            self._compressed_api_misses += 1
            if self._compressed_api_misses >= COMPRESSED_API_MAX_MISSES:
                self.log.warning(
                    f"Compressed program API missed {self._compressed_api_misses} times in a row; "
                    f"using {programmanager.RADIKO_API_BASE} for the rest of this collection"
                )
                self._compressed_api_unavailable = True
        return root

    def _reset_compressed_api_state(self):
        self._compressed_api_unavailable = False
        self._compressed_api_misses = 0

    def _in_cooldown(self):
        remaining = cooldown_remaining()
        if remaining > 0:
            self.log.warning(f"Program collection was aborted recently; skipping for another {remaining:.0f}s")
            return True
        return False

    def _start_cooldown(self):
        global _cooldown_until
        with _cooldown_lock:
            _cooldown_until = time.monotonic() + ABORT_COOLDOWN_SEC
        self.log.warning(
            f"{MAX_CONSECUTIVE_FAILURES} stations failed in a row; aborting collection "
            f"and pausing for {ABORT_COOLDOWN_SEC}s ({self._request_stats()})"
        )

    def _wait(self, seconds):
        """停止要求があれば CollectionAborted を送出する待機"""
        if self._stop_event.wait(max(0.0, seconds)):
            raise CollectionAborted()

    def _fetch_xml(self, url):
        """radiko から XML を取得する。

        リトライしても意味のない応答（404 など・XML 不正）は None を返し、
        タイムアウトや 5xx が再試行後も続く場合は RequestFailed を送出する。
        """
        reason = ""
        for attempt in range(MAX_RETRIES + 1):
            # 応答を待った時間も間隔に含める
            self._wait(_pacer.reserve())
            retry_after = 0
            self._request_count += 1
            try:
                response, body = self._get(url)
            except requests.RequestException as e:
                reason = str(e)
            else:
                if response.status_code == 200:
                    try:
                        return ET.fromstring(body)
                    except ET.ParseError as e:
                        self.log.warning(f"Failed to parse XML from {url}: {e}")
                        return None
                if response.status_code not in RETRYABLE_STATUS_CODES:
                    self.log.warning(f"HTTP {response.status_code} from {url}; skipping")
                    return None
                reason = f"HTTP {response.status_code}"
                retry_after_header = response.headers.get("Retry-After", "")
                if retry_after_header.isdigit():
                    retry_after = int(retry_after_header)

            _pacer.slow_down(retry_after)
            if attempt < MAX_RETRIES:
                delay = max(RETRY_BASE_DELAY_SEC * (2 ** attempt), retry_after)
                self.log.info(f"Request to {url} failed ({reason}); retrying in {delay}s")
                self._wait(delay)
        raise RequestFailed(f"{url}: {reason}")

    def _parse_programs_by_date(self, root):
        """番組表 XML を {日付: [番組]} に変換する"""
        programs_by_date = {}
        for progs in root.iter("progs"):
            date_str = (progs.findtext("date") or "").strip()
            if not date_str:
                continue
            programs = programs_by_date.setdefault(date_str, [])
            for prog in progs.findall("prog"):
                title = (prog.findtext("title") or "").strip()
                if not title:
                    continue
                programs.append({
                    'title': title,
                    'performer': (prog.findtext("pfm") or "").strip(),
                    'start_time': self._format_time(prog.get("ftl") or ""),
                    'end_time': self._format_time(prog.get("tol") or ""),
                    'description': (prog.findtext("desc") or "").strip(),
                })
        return programs_by_date

    def _collect_area_date(self, area_id, date):
        """1エリア・1日分の番組を取得する。戻り値は {放送局ID: [番組]}。取得できなければ None"""
        root = self._fetch_program_xml(
            COMPRESSED_AREA_DATE_PROGRAM_URL.format(date=date, area_id=area_id),
            AREA_DATE_PROGRAM_URL.format(date=date, area_id=area_id),
        )
        if root is None:
            return None
        programs_by_station = {}
        for station in root.iter("station"):
            station_id = station.get("id")
            if station_id:
                programs_by_station[station_id] = self._parse_programs_by_date(station).get(date, [])
        return programs_by_station

    @staticmethod
    def _pick_backfill_area(remaining, station_areas, area_members, tried_areas):
        """remaining の局を最も多く含むエリアを選ぶ。選べなければ None。

        area_members はこの補完の中でエリアの応答に含まれていた局（2日目以降に使う）。
        まだ取得していないエリアは、そこを本拠地とする局だけを含むとみなす。
        """
        scores = {}
        for station_id in remaining:
            area_id = station_areas.get(station_id)
            if area_id and area_id not in tried_areas and area_id not in area_members:
                scores[area_id] = scores.get(area_id, 0) + 1
        for area_id, members in area_members.items():
            if area_id not in tried_areas:
                needed = len(members.intersection(remaining))
                scores[area_id] = needed if needed >= len(members) * BACKFILL_AREA_MIN_RATIO else 0
        best = max(scores, key=lambda area_id: scores[area_id], default=None)
        if best is None or scores[best] == 0:
            return None
        return best

    def _collect_station_date(self, station_id, date):
        """単一放送局・単一日付の番組を取得する。取得できなければ None"""
        root = self._fetch_program_xml(
            COMPRESSED_DATE_PROGRAM_URL.format(date=date, station_id=station_id),
            DATE_PROGRAM_URL.format(date=date, station_id=station_id),
        )
        if root is None:
            return None
        return self._parse_programs_by_date(root).get(date, [])

    def _collect_station_date_via_area(self, station_id, date):
        """単一放送局・単一日付の番組を、できるだけエリア単位の取得を使い回して返す。取得できなければ None

        週間APIは14日分で、収集範囲の最後の日（7日先）を含まない。局ごとに補うとリクエスト数が2倍になるため、
        未取得の局が多いエリアは1日分をまとめて取得し、同じ応答に含まれるほかの局にも使う。
        """
        programs_by_station = self._area_programs.setdefault(date, {})
        area_id = self._station_areas.get(station_id)
        if (
            station_id not in programs_by_station
            and area_id
            and (area_id, date) not in self._tried_areas
            and self._count_area_stations_to_collect(area_id, programs_by_station) >= AREA_REQUEST_MIN_STATIONS
        ):
            self._tried_areas.add((area_id, date))
            try:
                programs_by_station.update(self._collect_area_date(area_id, date) or {})
            except RequestFailed as e:
                # エリア単位の API の不調とみなし、この収集の残りは局ごとに取得する
                self.log.warning(f"Failed to collect area {area_id} on {date} ({e}); using per-station requests")
                self._station_areas = {}
        if station_id in programs_by_station:
            return programs_by_station[station_id]
        return self._collect_station_date(station_id, date)

    def _count_area_stations_to_collect(self, area_id, collected):
        """area_id を本拠地とする局のうち、この週間の収集でまだ取得していない局の数"""
        return sum(
            1 for station_id in self._weekly_remaining
            if self._station_areas.get(station_id) == area_id and station_id not in collected
        )

    def _collect_station_weekly(self, station_id, date_list):
        """単一放送局の date_list 分の番組を取得する。

        戻り値は (programs_by_date, complete)。週間APIで足りない日付だけ日付APIで補う。
        complete は通信エラーで取れなかった日付があれば False（404 などで番組表が無い日は取り直さない）。
        週間APIの取得自体が再試行後も失敗した場合は RequestFailed を送出する。
        """
        root = self._fetch_program_xml(
            COMPRESSED_WEEKLY_PROGRAM_URL.format(station_id=station_id),
            WEEKLY_PROGRAM_URL.format(station_id=station_id),
        )
        programs_by_date = {}
        if root is None:
            # 週間APIが使えない局は、従来どおり日付ごとに取得する
            self.log.warning(f"Weekly listings unavailable for {station_id}; falling back to per-date requests")
        else:
            wanted = set(date_list)
            programs_by_date = {
                date_str: programs
                for date_str, programs in self._parse_programs_by_date(root).items()
                if date_str in wanted
            }
        complete = True
        for date_str in date_list:
            if date_str in programs_by_date:
                continue
            try:
                programs = self._collect_station_date_via_area(station_id, date_str)
            except RequestFailed as e:
                self.log.warning(f"Failed to collect {station_id} on {date_str}: {e}")
                complete = False
                break
            if programs is None:
                continue
            programs_by_date[date_str] = programs
        return programs_by_date, complete

    def collect_all_stations_data(self, date=None, force_refresh=False):
        """全放送局の番組データを収集"""
        if not self.radio_manager:
            self.log.error("RadioManager not set")
            return False

        if date is None:
            # ラジオの日付ルールに従った日付を取得
            from tcutil import CalendarUtil
            calendar_util = CalendarUtil()
            date = calendar_util.get_radio_date()

        # キャッシュの有効性をチェック
        if not force_refresh and self.cache_manager.is_cache_valid(date):
            self.log.info(f"Cache is valid for date {date}, skipping collection")
            return True

        if self._in_cooldown():
            return False

        self.log.info(f"Starting data collection for date {date}")
        self._reset_request_stats()
        self._reset_compressed_api_state()

        try:
            # 全放送局のIDを取得
            if not self.radio_manager or not hasattr(self.radio_manager, 'stid') or not self.radio_manager.stid:
                self.log.error("RadioManager or station list not available")
                return False

            station_ids = list(self.radio_manager.stid.keys())
            self.log.info(f"Found {len(station_ids)} stations to collect: {station_ids[:5]}...")  # first 5

            success_count = 0
            consecutive_failures = 0
            total = len(station_ids)

            for index, station_id in enumerate(station_ids, start=1):
                station_name = self._get_station_name(station_id)
                self._report_progress(
                    index,
                    total,
                    _("%(date)s %(station)s を取得中") % {"date": date, "station": station_name},
                )
                try:
                    programs = self._collect_station_date(station_id, date)
                except RequestFailed as e:
                    self.log.warning(f"Failed to collect data for station {station_id}: {e}")
                    consecutive_failures += 1
                    if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                        self._start_cooldown()
                        return False
                    continue
                consecutive_failures = 0
                if programs is None:
                    continue
                self.cache_manager.replace_station_programs(station_id, station_name, {date: programs})
                success_count += 1

            self.log.info(
                f"Collected data for {success_count}/{len(station_ids)} stations on {date} ({self._request_stats()})"
            )
            return success_count > 0

        except CollectionAborted:
            self.log.info(f"Data collection stopped ({self._request_stats()})")
            return False
        except Exception as e:
            self.log.error(f"Data collection failed: {e}")
            return False

    def collect_weekly_data(self, start_date=None, force_refresh=False, on_start=None):
        """ラジオ基準日の前後1週間分のデータを放送局ごとにまとめて収集する。

        force_refresh が False なら、同じ基準日で収集済みの放送局は取得しない（中断後の再開用）。
        on_start(pending_count, total_count) は、取得する局があるときに通信を始める前に呼ぶ。
        結果の詳細は last_outcome / last_failed_count に残す。
        """
        self.last_outcome = OUTCOME_NOT_STARTED
        self.last_failed_count = 0
        if not self.radio_manager:
            self.log.error("RadioManager not set")
            return False

        if start_date is None:
            from tcutil import CalendarUtil
            base_date = CalendarUtil().get_radio_base_datetime()
        elif isinstance(start_date, str):
            base_date = parse_datetime(start_date, '%Y%m%d')
        else:
            base_date = start_date.replace(hour=0, minute=0, second=0, microsecond=0)
        base_date_str = base_date.strftime('%Y%m%d')

        # ラジオ基準日から過去7日 + 基準日から7日先まで（計15日）。
        # 番組表・番組検索の日付選択肢（過去1週 + 番組表8日分）と一致させる。
        first_day = base_date - datetime.timedelta(days=7)
        date_list = []
        for i in range(15):
            target_date = first_day + datetime.timedelta(days=i)
            date_list.append(target_date.strftime('%Y%m%d'))

        # 全放送局のIDを取得
        if not self.radio_manager or not hasattr(self.radio_manager, 'stid') or not self.radio_manager.stid:
            self.log.error("RadioManager or station list not available")
            return False

        if self._in_cooldown():
            return False

        station_ids = list(self.radio_manager.stid.keys())
        pending_ids = [
            station_id for station_id in station_ids
            if force_refresh or self.cache_manager.get_metadata(COLLECTED_KEY_PREFIX + station_id) != base_date_str
        ]
        skipped_count = len(station_ids) - len(pending_ids)
        self.log.info(
            f"Starting program cache collection from {date_list[0]} to {date_list[-1]} "
            f"for {len(pending_ids)}/{len(station_ids)} stations (force_refresh={force_refresh})"
        )
        self._reset_request_stats()
        self._reset_compressed_api_state()
        if pending_ids and on_start:
            try:
                on_start(len(pending_ids), len(station_ids))
            except Exception as e:
                self.log.warning(f"on_start callback failed: {e}")
        self._station_areas = programmanager.get_station_area_ids() if pending_ids else {}
        self._area_programs = {}
        self._tried_areas = set()
        self._weekly_remaining = set(pending_ids)

        success_count = 0
        failed_count = 0
        consecutive_failures = 0
        total = len(pending_ids)

        try:
            for index, station_id in enumerate(pending_ids, start=1):
                station_name = self._get_station_name(station_id)
                self._report_progress(
                    index,
                    total,
                    _("%(station)s の番組表を取得中") % {"station": station_name},
                )
                try:
                    try:
                        programs_by_date, complete = self._collect_station_weekly(station_id, date_list)
                    finally:
                        self._weekly_remaining.discard(station_id)
                except RequestFailed as e:
                    self.log.warning(f"Failed to collect weekly data for station {station_id}: {e}")
                    failed_count += 1
                    consecutive_failures += 1
                    if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                        self._start_cooldown()
                        self.last_outcome = OUTCOME_ABORTED
                        self.last_failed_count = len(pending_ids) - success_count
                        return False
                    continue
                consecutive_failures = 0

                # 応答を待つ間に停止要求があれば、保存しない（DB はもう閉じられている）
                self._wait(0)
                if programs_by_date:
                    self.cache_manager.replace_station_programs(station_id, station_name, programs_by_date)
                if complete:
                    self.cache_manager.set_metadata(COLLECTED_KEY_PREFIX + station_id, base_date_str)
                    success_count += 1
                else:
                    failed_count += 1
        except CollectionAborted:
            self.log.info(f"Weekly data collection stopped ({self._request_stats()})")
            self.last_outcome = OUTCOME_STOPPED
            return False

        self.log.info(
            f"Weekly data collection finished: {success_count} collected, "
            f"{skipped_count} already up to date, {failed_count} failed ({self._request_stats()})"
        )
        self.last_failed_count = failed_count
        if not pending_ids:
            self.last_outcome = OUTCOME_UP_TO_DATE
        elif failed_count:
            self.last_outcome = OUTCOME_PARTIAL
        else:
            self.last_outcome = OUTCOME_COMPLETED
        # ログアウト等で一覧から外れた局の番組は、検索に出ないよう失敗の有無にかかわらず消す。
        # 収集中にログインなどで一覧が変わったときは、並行して取得した8〜30日前の番組まで消さないよう、
        # 新しい一覧での再収集に任せる
        if set(self.radio_manager.stid or {}) == set(station_ids):
            self.cache_manager.delete_programs_except_stations(station_ids)
        if failed_count == 0:
            # 全局そろったときだけ更新済みとする（失敗した局は次回起動時に取り直す）
            self.cache_manager.set_metadata('last_update', base_date_str)
        if success_count + skipped_count > 0:
            return True
        self.log.error("Weekly data collection failed for all stations")
        return False

    @staticmethod
    def timefree30_backfill_dates(base_date):
        """タイムフリー30で補う日付（ラジオ基準日の8日前〜30日前。新しい順）"""
        return [
            (base_date - datetime.timedelta(days=days)).strftime('%Y%m%d')
            for days in range(premium.TIMEFREE_DAYS + 1, premium.TIMEFREE30_DAYS + 1)
        ]

    def collect_timefree30_backfill(self, on_start=None):
        """タイムフリー30（ダブルプラン）用に、8〜30日前の番組のうちキャッシュに無いものだけを取得する。

        過去の番組表は変わらないため、一度取得した日付は取り直さない。毎日起動していれば、
        8日前になった日付は前日までに週間APIで取得済みなので、通信は発生しない。
        取得するのは、初めてダブルプランで使うときと、起動しなかった日がある場合の抜けだけ。
        on_start(pending_count) は、取得するものが BACKFILL_NOTIFY_THRESHOLD 件以上あるときに通信の前に呼ぶ。
        結果は last_outcome / last_failed_count に残す。戻り値は取得したものがあれば True。
        """
        self.last_outcome = OUTCOME_NOT_STARTED
        self.last_failed_count = 0
        if not premium.session.has_timefree30():
            return False
        if not self.radio_manager or not getattr(self.radio_manager, 'stid', None):
            return False
        if self._in_cooldown():
            return False
        from tcutil import CalendarUtil
        base_date = CalendarUtil().get_radio_base_datetime()
        dates = self.timefree30_backfill_dates(base_date)
        station_ids = list(self.radio_manager.stid.keys())
        cached = self.cache_manager.get_cached_station_dates(dates[-1], dates[0])
        # 日付を優先して新しい順に（途中で止まっても、新しい日付から検索できるように）
        pending = [
            (station_id, date_str)
            for date_str in dates
            for station_id in station_ids
            if (station_id, date_str) not in cached
        ]
        if not pending:
            self.last_outcome = OUTCOME_UP_TO_DATE
            return False

        self.log.info(
            f"Starting timefree30 backfill: {len(pending)} station-days missing "
            f"({len(station_ids)} stations, {dates[-1]}-{dates[0]})"
        )
        self._reset_request_stats()
        self._reset_compressed_api_state()
        if on_start and len(pending) >= BACKFILL_NOTIFY_THRESHOLD:
            try:
                on_start(len(pending))
            except Exception as e:
                self.log.warning(f"on_start callback failed: {e}")

        # 局の本拠地のエリア。取れなければ、従来どおり局ごとに取得する
        station_areas = programmanager.get_station_area_ids()
        if not station_areas:
            self.log.warning("Station area list unavailable; backfilling per station")
        area_members = {}
        pending_by_date = {}
        for station_id, date_str in pending:
            pending_by_date.setdefault(date_str, []).append(station_id)

        collected = 0
        failed = 0
        consecutive_failures = 0
        done = 0

        def save(date_str, programs_by_station):
            # 応答を待つ間に停止要求があれば、保存しない（DB はもう閉じられている）
            self._wait(0)
            if not premium.session.has_timefree30():
                # 応答を待つ間にログアウトした。週間の収集が消した局の番組を書き戻さない
                raise _BackfillEnded()
            self.cache_manager.save_date_programs(date_str, [
                (station_id, self._get_station_name(station_id), programs)
                for station_id, programs in programs_by_station.items()
            ])

        try:
            for date_str in dates:
                remaining = pending_by_date.get(date_str)
                tried_areas = set()
                while remaining:
                    if not premium.session.has_timefree30():
                        # 収集中にログアウト・プラン変更があった
                        self.log.info("timefree30 is no longer available; stopping backfill")
                        raise _BackfillEnded()
                    area_id = self._pick_backfill_area(remaining, station_areas, area_members, tried_areas)
                    try:
                        if area_id:
                            tried_areas.add(area_id)
                            self._report_progress(
                                done + 1,
                                len(pending),
                                _("%(date)s の番組表を取得中") % {"date": date_str},
                            )
                            programs_by_station = self._collect_area_date(area_id, date_str)
                            if programs_by_station is None:
                                # このエリアでは取れなかった。本拠地の局は別のエリアか局ごとの取得に回る
                                area_members[area_id] = set()
                                consecutive_failures = 0
                                continue
                            area_members[area_id] = set(programs_by_station)
                            got = [station_id for station_id in remaining if station_id in programs_by_station]
                            save(date_str, {station_id: programs_by_station[station_id] for station_id in got})
                            remaining = [station_id for station_id in remaining if station_id not in programs_by_station]
                            collected += len(got)
                            done += len(got)
                        else:
                            # どのエリアの応答にも無い局は、局ごとに取得する
                            station_id = remaining.pop(0)
                            self._report_progress(
                                done + 1,
                                len(pending),
                                _("%(date)s %(station)s を取得中")
                                % {"date": date_str, "station": self._get_station_name(station_id)},
                            )
                            done += 1
                            save(date_str, {station_id: self._collect_station_date(station_id, date_str)})
                            collected += 1
                    except RequestFailed as e:
                        if area_id:
                            # エリア単位の API の不調とみなし、この補完の残りは局ごとに取得する
                            # （局ごとの API まで不調なら、そちらの失敗が続いて打ち切られる）
                            self.log.warning(
                                f"Failed to backfill area {area_id} on {date_str} ({e}); backfilling per station"
                            )
                            station_areas = {}
                            area_members = {}
                            continue
                        self.log.warning(f"Failed to backfill {station_id} on {date_str}: {e}")
                        consecutive_failures += 1
                        failed += 1
                        if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                            self._start_cooldown()
                            self.last_outcome = OUTCOME_ABORTED
                            self.last_failed_count = len(pending) - collected
                            return collected > 0
                        continue
                    consecutive_failures = 0
        except _BackfillEnded:
            # ログアウト・プラン変更で途中で終えた。完了とは扱わない（完了の通知を出さない）
            self.log.info(f"Timefree30 backfill ended: {collected} collected ({self._request_stats()})")
            self.last_failed_count = failed
            self.last_outcome = OUTCOME_STOPPED
            return collected > 0
        except CollectionAborted:
            self.log.info(f"Timefree30 backfill stopped ({self._request_stats()})")
            self.last_outcome = OUTCOME_STOPPED
            return collected > 0

        self.log.info(f"Timefree30 backfill finished: {collected} collected, {failed} failed ({self._request_stats()})")
        self.last_failed_count = failed
        self.last_outcome = OUTCOME_PARTIAL if failed else OUTCOME_COMPLETED
        return collected > 0

    def _format_time(self, time_str):
        """時間文字列をフォーマット"""
        if not time_str or len(time_str) < 4:
            return ''

        # HHMM形式をHH:MM:SS形式に変換
        if len(time_str) == 4:
            return f"{time_str[:2]}:{time_str[2:4]}:00"
        return time_str

    def start_background_collection(self):
        """バックグラウンドでの定期データ収集を開始"""
        if self.is_collecting:
            self.log.warning("Background collection already running")
            return

        self.is_collecting = True
        self.collection_thread = threading.Thread(target=self._background_collection_loop, daemon=True)
        self.collection_thread.start()
        self.log.info("Background collection started")

    def stop_background_collection(self):
        """バックグラウンド収集を停止"""
        self.is_collecting = False
        if self.collection_thread and self.collection_thread.is_alive():
            self.collection_thread.join(timeout=0.2)
        self.collection_thread = None
        self.log.info("Background collection stopped")

    def _background_collection_loop(self):
        """バックグラウンド収集ループ"""
        while self.is_collecting:
            try:
                # ラジオの日付ルールに従った日付を取得
                from tcutil import CalendarUtil
                calendar_util = CalendarUtil()
                today = calendar_util.get_radio_date()
                tomorrow = (parse_datetime(today, '%Y%m%d') + datetime.timedelta(days=1)).strftime('%Y%m%d')

                self.log.debug(f"Collecting data for today: {today}, tomorrow: {tomorrow}")

                self.collect_all_stations_data(today)
                self.collect_all_stations_data(tomorrow)

                # 古いデータをクリーンアップ
                self.cache_manager.cleanup_old_data()

                # 次の収集まで待機
                if self._stop_event.wait(self.collection_interval):
                    break

            except Exception as e:
                self.log.error(f"Background collection error: {e}")
                if self._stop_event.wait(60):  # エラー時は1分待機
                    break

    def get_available_dates(self):
        """利用可能な日付のリストを取得"""
        try:
            cursor = self.cache_manager.conn.cursor()
            cursor.execute("SELECT DISTINCT date FROM programs ORDER BY date DESC")
            dates = [row[0] for row in cursor.fetchall()]
            return dates
        except Exception as e:
            self.log.error(f"Failed to get available dates: {e}")
            return []

    def get_station_list(self):
        """収集済みの放送局リストを取得"""
        try:
            cursor = self.cache_manager.conn.cursor()
            cursor.execute("SELECT DISTINCT station_id, station_name FROM programs ORDER BY station_name")
            stations = [(row[0], row[1]) for row in cursor.fetchall()]
            return stations
        except Exception as e:
            self.log.error(f"Failed to get station list: {e}")
            return []

    def cleanup(self):
        """リソースのクリーンアップ"""
        self.log.info("ProgramDataCollector.cleanup: stopping background collection")
        self._stop_event.set()
        self.stop_background_collection()
        self._session.close()
        self.log.info("ProgramDataCollector.cleanup: done")
