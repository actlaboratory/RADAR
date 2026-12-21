# -*- coding: utf-8 -*-
# 番組表キャッシュ管理モジュール

import sqlite3
import os
import datetime
import threading
from logging import getLogger
import constants
import globalVars
from tcutil import CalendarUtil, parse_datetime
from views import programmanager
from views import premium

# 番組が無かった（放送休止など）ことを記録するメタデータのキー。タイムフリー30の補完で取り直さないため
EMPTY_STATION_DATE_PREFIX = "empty:"
# 放送局ごとの収集済みマーカー（値は収集時のラジオ基準日）。中断後の再開時に取得済みの局を飛ばす
COLLECTED_KEY_PREFIX = "collected:"

class ProgramCacheManager:
    """番組表データのSQLite3キャッシュ管理クラス"""
    
    def __init__(self, db_path=None):
        self.log = getLogger(f"{constants.LOG_PREFIX}.ProgramCacheManager")
        self.db_path = db_path or constants.PROGRAM_CACHE_DB_NAME
        self.lock = threading.Lock()
        self.conn = None
        self._init_database()
    
    def _init_database(self):
        """データベースの初期化"""
        try:
            self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row  # 辞書形式でアクセス可能に
            self._create_tables()
            self._create_indexes()
            self.log.info(f"Database initialized: {self.db_path}")
        except sqlite3.Error as e:
            self.log.error(f"Database initialization failed: {e}")
            raise
    
    def _create_tables(self):
        """テーブル作成"""
        cursor = self.conn.cursor()
        
        # 番組データテーブル
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS programs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                station_id TEXT NOT NULL,
                station_name TEXT NOT NULL,
                title TEXT NOT NULL,
                performer TEXT,
                start_time DATETIME NOT NULL,
                end_time DATETIME NOT NULL,
                description TEXT,
                date TEXT NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        
        # キャッシュメタデータテーブル
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS cache_metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        
        self.conn.commit()
    
    def _create_indexes(self):
        """検索用インデックス作成"""
        cursor = self.conn.cursor()
        
        # 検索用インデックス
        indexes = [
            "CREATE INDEX IF NOT EXISTS idx_title ON programs(title)",
            "CREATE INDEX IF NOT EXISTS idx_performer ON programs(performer)",
            "CREATE INDEX IF NOT EXISTS idx_time_range ON programs(start_time, end_time)",
            "CREATE INDEX IF NOT EXISTS idx_station_date ON programs(station_id, date)",
            "CREATE INDEX IF NOT EXISTS idx_station_name ON programs(station_name)",
            "CREATE INDEX IF NOT EXISTS idx_fulltext ON programs(title, performer, description)"
        ]
        
        for index_sql in indexes:
            cursor.execute(index_sql)
        
        self.conn.commit()
    
    def replace_station_programs(self, station_id, station_name, programs_by_date):
        """1放送局分の番組を日付ごとに置き換える（programs_by_date: {日付: [番組]}）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                
                dates = list(programs_by_date.keys())
                placeholders = ",".join("?" for _ in dates)
                cursor.execute(
                    f"DELETE FROM programs WHERE station_id = ? AND date IN ({placeholders})",
                    [station_id] + dates,
                )
                
                insert_data = []
                for date, programs in programs_by_date.items():
                    for program in programs:
                        insert_data.append((
                            station_id,
                            station_name,
                            program.get('title', ''),
                            program.get('performer', ''),
                            program.get('start_time', ''),
                            program.get('end_time', ''),
                            program.get('description', ''),
                            date
                        ))
                
                cursor.executemany('''
                    INSERT INTO programs 
                    (station_id, station_name, title, performer, start_time, end_time, description, date)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ''', insert_data)
                
                self.conn.commit()
                self.log.debug(f"Updated {len(insert_data)} programs for station {station_id} ({len(dates)} days)")
                
            except sqlite3.Error as e:
                self.log.error(f"Failed to update programs for station {station_id}: {e}")
                self.conn.rollback()
                raise

    def save_date_programs(self, date, stations):
        """1日分の番組を複数の放送局についてまとめて置き換える（stations: [(放送局ID, 局名, [番組])]）。

        局ごとに確定すると書き込みに時間がかかるため、1つのトランザクションで保存する。
        番組の無い局（放送休止・404 など）は、取り直さないよう記録する。
        """
        with self.lock:
            try:
                cursor = self.conn.cursor()
                for station_id, station_name, programs in stations:
                    if not programs:
                        cursor.execute(
                            "INSERT OR REPLACE INTO cache_metadata (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
                            (f"{EMPTY_STATION_DATE_PREFIX}{station_id}:{date}", date),
                        )
                        continue
                    cursor.execute("DELETE FROM programs WHERE station_id = ? AND date = ?", (station_id, date))
                    cursor.executemany('''
                        INSERT INTO programs
                        (station_id, station_name, title, performer, start_time, end_time, description, date)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ''', [
                        (
                            station_id, station_name, program['title'], program['performer'],
                            program['start_time'], program['end_time'], program['description'], date,
                        )
                        for program in programs
                    ])
                self.conn.commit()
                self.log.debug(f"Saved programs of {len(stations)} stations on {date}")
            except sqlite3.Error as e:
                self.log.error(f"Failed to save programs on {date}: {e}")
                self.conn.rollback()
                raise

    def get_cached_station_dates(self, first_date, last_date):
        """first_date〜last_date（YYYYMMDD）で、取得済みの (放送局ID, 日付) の集合を返す（番組が無かった日も含む）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute(
                    "SELECT DISTINCT station_id, date FROM programs WHERE date BETWEEN ? AND ?",
                    (first_date, last_date),
                )
                cached = {(row[0], row[1]) for row in cursor.fetchall()}
                cursor.execute(
                    "SELECT key FROM cache_metadata WHERE key LIKE ?",
                    (EMPTY_STATION_DATE_PREFIX + "%",),
                )
                for (key,) in cursor.fetchall():
                    station_id, _sep, date_str = key[len(EMPTY_STATION_DATE_PREFIX):].rpartition(":")
                    if station_id and first_date <= date_str <= last_date:
                        cached.add((station_id, date_str))
                return cached
            except sqlite3.Error as e:
                self.log.error(f"Failed to get cached station dates: {e}")
                return set()

    def delete_programs_except_stations(self, station_ids):
        """指定した放送局以外の番組を削除（ログアウト等で対象外になった局のデータを消す）"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                placeholders = ",".join("?" for _ in station_ids)
                cursor.execute(f"DELETE FROM programs WHERE station_id NOT IN ({placeholders})", list(station_ids))
                deleted_count = cursor.rowcount
                # 収集済みマーカーも消す。残すと、同じ日に再びログインしたとき、番組を消した局が取得済みとみなされる
                cursor.execute(
                    f"DELETE FROM cache_metadata WHERE key LIKE ? AND key NOT IN ({placeholders})",
                    [COLLECTED_KEY_PREFIX + "%"] + [COLLECTED_KEY_PREFIX + station_id for station_id in station_ids],
                )
                self.conn.commit()
                if deleted_count:
                    self.log.info(f"Deleted {deleted_count} programs of stations no longer listed")
                return deleted_count
            except sqlite3.Error as e:
                self.log.error(f"Failed to delete programs of unlisted stations: {e}")
                self.conn.rollback()
                return 0
    
    def search_programs(self, search_criteria):
        """番組検索実行"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                
                # 検索条件の構築
                where_conditions = []
                params = []
                
                if search_criteria.get('title'):
                    where_conditions.append("title LIKE ?")
                    params.append(f"%{search_criteria['title']}%")
                
                if search_criteria.get('performer'):
                    where_conditions.append("performer LIKE ?")
                    params.append(f"%{search_criteria['performer']}%")
                
                if search_criteria.get('start_time'):
                    where_conditions.append("start_time >= ?")
                    params.append(search_criteria['start_time'])
                
                if search_criteria.get('end_time'):
                    where_conditions.append("end_time <= ?")
                    params.append(search_criteria['end_time'])
                
                if search_criteria.get('station_name'):
                    where_conditions.append("station_name LIKE ?")
                    params.append(f"%{search_criteria['station_name']}%")
                
                if search_criteria.get('date'):
                    where_conditions.append("date = ?")
                    params.append(search_criteria['date'])

                where_clause = " AND ".join(where_conditions) if where_conditions else "1=1"
                requested_limit = search_criteria.get('limit', 100)
                if search_criteria.get('date'):
                    query_limit = requested_limit
                    order_clause = "ORDER BY date, start_time"
                else:
                    # 日付未指定時は新しい表記日を優先して取得し、呼び出し側の
                    # 「未来のみ」等の後処理で枯渇しないようにする
                    query_limit = max(requested_limit * 50, 10000)
                    order_clause = "ORDER BY date DESC, start_time DESC"
                
                query = f'''
                    SELECT station_id, station_name, title, performer, 
                           start_time, end_time, description, date
                    FROM programs 
                    WHERE {where_clause}
                    {order_clause}
                    LIMIT ?
                '''
                params.append(query_limit)
                
                cursor.execute(query, params)
                results = cursor.fetchall()
                
                # 辞書形式に変換
                programs = []
                for row in results:
                    programs.append({
                        'station_id': row['station_id'],
                        'station_name': row['station_name'],
                        'title': row['title'],
                        'performer': row['performer'],
                        'start_time': row['start_time'],
                        'end_time': row['end_time'],
                        'description': row['description'],
                        'date': row['date']
                    })
                
                programs = self._filter_search_time_window(programs)
                
                # 日付指定時のみここで件数制限。日付未指定は呼び出し側が絞り込み後に limit する。
                if search_criteria.get('date') and len(programs) > requested_limit:
                    programs = programs[:requested_limit]
                
                self.log.info(f"Search completed: {len(programs)} results found (requested limit: {requested_limit}, date specified: {bool(search_criteria.get('date'))})")
                return programs
                
            except sqlite3.Error as e:
                self.log.error(f"Search failed: {e}")
                return []
    
    def _filter_search_time_window(self, programs):
        """
        番組表の表記日(date=YYYYMMDD)が古すぎる行を除く。
        ラジオ日付(5時切替)の「今日」から見て、聴き逃しで聴ける日数（ダブルプランは30日、
        それ以外は7日）より前の日付は除外する。
        ※ 開始時刻と「現在-7日時刻」を比較すると、同一日の午前番組まで落ちるため日付のみで比較する。
        """
        import datetime as dt

        if not programs:
            return programs

        now = dt.datetime.now()
        if now.hour < 5:
            now -= dt.timedelta(days=1)
        reference_date = now.date()
        oldest_allowed_date = reference_date - dt.timedelta(days=premium.session.get_timefree_days())

        out = []
        for program in programs:
            date_str = program.get("date", "") or ""
            if len(date_str) != 8:
                continue
            try:
                y = int(date_str[:4])
                m = int(date_str[4:6])
                d = int(date_str[6:8])
                listing_date = dt.date(y, m, d)
            except (ValueError, TypeError):
                continue
            if listing_date >= oldest_allowed_date:
                out.append(program)
        return out
    
    def get_program_count(self, date=None):
        """キャッシュされた番組数を取得"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                if date:
                    cursor.execute("SELECT COUNT(*) FROM programs WHERE date = ?", (date,))
                else:
                    cursor.execute("SELECT COUNT(*) FROM programs")
                return cursor.fetchone()[0]
            except sqlite3.Error as e:
                self.log.error(f"Failed to get program count: {e}")
                return 0
    
    def get_last_update_time(self):
        """最終更新時刻を取得"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute("SELECT value FROM cache_metadata WHERE key = 'last_update'")
                result = cursor.fetchone()
                return result[0] if result else None
            except sqlite3.Error as e:
                self.log.error(f"Failed to get last update time: {e}")
                return None
    
    def get_metadata(self, key):
        """キャッシュメタデータの値を取得"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute("SELECT value FROM cache_metadata WHERE key = ?", (key,))
                result = cursor.fetchone()
                return result[0] if result else None
            except sqlite3.Error as e:
                self.log.error(f"Failed to get metadata {key}: {e}")
                return None

    def get_collected_station_ids(self, base_date_str):
        """ラジオ基準日 base_date_str の週間の収集が済んでいる放送局IDの集合を返す"""
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT key FROM cache_metadata WHERE key LIKE ? AND value = ?",
                (COLLECTED_KEY_PREFIX + "%", base_date_str),
            )
            return {row[0][len(COLLECTED_KEY_PREFIX):] for row in cursor.fetchall()}

    def get_last_update_datetime(self):
        """すべての放送局の週間の収集が最後に完了した日時（パソコンの時刻）。無ければ None"""
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute("SELECT updated_at FROM cache_metadata WHERE key = 'last_update'")
            row = cursor.fetchone()
        if not row or not row[0]:
            return None
        # CURRENT_TIMESTAMP は UTC で記録される
        utc = parse_datetime(row[0], '%Y-%m-%d %H:%M:%S').replace(tzinfo=datetime.timezone.utc)
        return utc.astimezone().replace(tzinfo=None)

    def set_metadata(self, key, value):
        """キャッシュメタデータの値を保存"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('''
                    INSERT OR REPLACE INTO cache_metadata (key, value, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                ''', (key, value))
                self.conn.commit()
            except sqlite3.Error as e:
                self.log.error(f"Failed to set metadata {key}: {e}")
                self.conn.rollback()

    def cleanup_old_data(self, days=premium.TIMEFREE30_DAYS):
        """古いデータの削除

        過去の番組表は変わらないため、タイムフリー30で聴ける30日前までは、プランにかかわらず残す
        （ダブルプランになったとき、取り直さずに検索できるようにするため）。
        """
        with self.lock:
            try:
                cursor = self.conn.cursor()
                base_date = CalendarUtil().get_radio_base_datetime()
                cutoff_date = (base_date - datetime.timedelta(days=days)).strftime('%Y%m%d')
                cursor.execute("DELETE FROM programs WHERE date < ?", (cutoff_date,))
                deleted_count = cursor.rowcount
                cursor.execute(
                    "DELETE FROM cache_metadata WHERE key LIKE ? AND value < ?",
                    (EMPTY_STATION_DATE_PREFIX + "%", cutoff_date),
                )
                self.conn.commit()
                self.log.info(f"Cleaned up {deleted_count} old program records")
                return deleted_count
            except sqlite3.Error as e:
                self.log.error(f"Failed to cleanup old data: {e}")
                return 0
    
    def is_cache_valid(self, date, max_age_hours=1):
        """キャッシュの有効性をチェック"""
        try:
            last_update = self.get_last_update_time()
            if not last_update:
                self.log.debug("No last update time found, cache invalid")
                return False
            
            # 日付の形式をチェック
            if len(last_update) < 8:
                self.log.warning(f"Invalid last update format: {last_update}")
                return False
            
            # 指定された日付のデータが存在するかチェック
            program_count = self.get_program_count(date)
            if program_count == 0:
                self.log.debug(f"No programs found for date {date}, cache invalid")
                return False
            
            last_update_time = parse_datetime(last_update[:8], '%Y%m%d')
            age = datetime.datetime.now() - last_update_time
            is_valid = age.total_seconds() < (max_age_hours * 3600)
            
            self.log.debug(f"Cache validity check: last_update={last_update}, age={age.total_seconds()/3600:.1f}h, valid={is_valid}")
            return is_valid
            
        except Exception as e:
            self.log.error(f"Failed to check cache validity: {e}")
            return False
    
    def get_weekly_data_summary(self):
        """キャッシュ対象日付帯（過去7日〜先7日）のサマリーを取得"""
        with self.lock:
            try:
                cursor = self.conn.cursor()

                base_date = CalendarUtil().get_radio_base_datetime()
                week_dates = []
                for i in range(-7, 8):
                    target_date = base_date + datetime.timedelta(days=i)
                    week_dates.append(target_date.strftime('%Y%m%d'))
                
                # 各日付のデータ数を取得
                summary = {}
                for date_str in week_dates:
                    cursor.execute("SELECT COUNT(*) FROM programs WHERE date = ?", (date_str,))
                    count = cursor.fetchone()[0]
                    summary[date_str] = count
                
                # 総データ数
                cursor.execute("SELECT COUNT(*) FROM programs")
                total_count = cursor.fetchone()[0]
                
                # 放送局数
                cursor.execute("SELECT COUNT(DISTINCT station_id) FROM programs")
                station_count = cursor.fetchone()[0]
                
                return {
                    'weekly_summary': summary,
                    'total_programs': total_count,
                    'total_stations': station_count,
                    'date_range': week_dates
                }
                
            except sqlite3.Error as e:
                self.log.error(f"Failed to get weekly data summary: {e}")
                return None
    
    def is_weekly_cache_complete(self):
        """過去7日〜先7日の各日に最低件数あるか（簡易チェック）"""
        try:
            summary = self.get_weekly_data_summary()
            if not summary:
                return False

            min_programs_per_day = 10
            for date_str, count in summary['weekly_summary'].items():
                if count < min_programs_per_day:
                    self.log.debug(f"Insufficient data for {date_str}: {count} programs")
                    return False

            self.log.info(
                f"Program cache window complete: {summary['total_programs']} programs, {summary['total_stations']} stations"
            )
            return True

        except Exception as e:
            self.log.error(f"Failed to check weekly cache completeness: {e}")
            return False
    
    def get_available_date_range(self):
        """利用可能な日付範囲を取得"""
        with self.lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute("SELECT MIN(date), MAX(date) FROM programs")
                result = cursor.fetchone()
                
                if result and result[0] and result[1]:
                    return {
                        'start_date': result[0],
                        'end_date': result[1],
                        'days_available': (parse_datetime(result[1], '%Y%m%d') - 
                                         parse_datetime(result[0], '%Y%m%d')).days + 1
                    }
                else:
                    return None
                    
            except sqlite3.Error as e:
                self.log.error(f"Failed to get available date range: {e}")
                return None
    
    def close(self):
        """データベース接続を閉じる（複数回呼んでも安全）

        別スレッドが読み書きしている最中に閉じると、sqlite の中でアクセス違反になりプロセスごと落ちる。
        ロックを取り、実行中の処理が終わるのを待ってから閉じる。
        """
        with self.lock:
            if not self.conn:
                self.log.info("Program cache DB: connection already closed path=%s", self.db_path)
                return
            path = self.db_path
            try:
                self.conn.close()
                self.log.info("Program cache DB: sqlite connection closed path=%s", path)
            except Exception as e:
                self.log.error("Program cache DB: failed to close path=%s error=%s", path, e)
                raise
            finally:
                self.conn = None
    
    def __del__(self):
        """デストラクタ"""
        self.close()
