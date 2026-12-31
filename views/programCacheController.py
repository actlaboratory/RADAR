# -*- coding: utf-8 -*-
# 番組キャッシュ制御モジュール

import os
import datetime
import threading
import time
import sqlite3
from logging import getLogger
import constants
import globalVars
from notification_util import notify as notification_notify
from tcutil import CalendarUtil
from views import premium
from views import programDataCollector
from views.programCacheManager import ProgramCacheManager
from views.programDataCollector import ProgramDataCollector
from views.programSearchEngine import ProgramSearchEngine

# キャッシュがどの放送局範囲で収集されたか（"area": 自エリアのみ / "areafree": 全国）
STATION_SCOPE_KEY = "station_scope"
STATION_SCOPE_AREA = "area"
STATION_SCOPE_AREAFREE = "areafree"

# バックグラウンド収集が打ち切り・一部失敗で終わったときに自動で再試行する回数と、
# 再試行までの待ち時間（収集器の打ち切り後の待機が明けてから始める）
MAX_AUTO_RETRIES = 3
AUTO_RETRY_DELAY_SEC = programDataCollector.ABORT_COOLDOWN_SEC + 5
# 起動したまま朝5時をまたいだか（ラジオの日付が変わったか）を確かめる間隔
DATE_CHECK_INTERVAL_SEC = 60

class ProgramCacheController:
    """番組キャッシュの制御クラス（起動時チェック・例外処理）"""

    def __init__(self, radio_manager=None):
        self.log = getLogger(f"{constants.LOG_PREFIX}.ProgramCacheController")
        self.radio_manager = radio_manager
        
        # キャッシュ関連の初期化
        self.cache_manager = None
        self.data_collector = None
        self.search_engine = None
        
        # 起動時のラジオ基準日を記録
        self.startup_date = CalendarUtil().get_radio_date()
        self.last_update_date = None
        
        # データベースファイルのパス
        self.db_path = constants.PROGRAM_CACHE_DB_NAME
        self._cleanup_done = False
        # 週間収集の同時実行を防ぐ（ログイン直後の再収集と起動時収集が重ならないように）
        self._weekly_collect_lock = threading.Lock()
        # タイムフリー30の補完の同時実行を防ぐ。補完は週間収集と並行して動き、結果や通信量の記録が
        # 混ざらないよう専用の収集器を使う（リクエストの間隔は収集器の間で共有される）
        self._backfill_lock = threading.Lock()
        self._backfill_collector = None
        # バックグラウンド収集の自動再試行（何回目か・待機中のタイマー）
        self._retry_count = 0
        self._retry_timer = None
        # タイムフリー30の補完の開始を通知したか（完了の通知を出すかどうかに使う）
        self._backfill_notified = False
        # タイムフリー30の補完の自動再試行（何回目か・待機中のタイマー・予定時刻）
        self._backfill_retry_count = 0
        self._backfill_retry_timer = None
        self._backfill_retry_at = None
        # 終了処理で、ラジオの日付の監視を止める
        self._stop_event = threading.Event()
        # 取得状況の表示用。いま行っている収集・自動再試行の予定時刻・直近の結果（OUTCOME_*）
        self._weekly_active = False
        self._backfill_active = False
        self._retry_at = None
        self._weekly_outcome = None
        self._backfill_outcome = None
        
        # 初期化を実行
        self._initialize_cache_system()
        self._start_radio_date_watcher()
    
    def _initialize_cache_system(self):
        """キャッシュシステムの初期化"""
        try:
            # データベースファイルの存在チェック
            if os.path.exists(self.db_path):
                self.log.info(f"Database file found: {self.db_path}")
                self._check_and_update_database()
            else:
                self.log.info("Database file not found, creating new one")
                self._create_fresh_database()
            
        except Exception as e:
            self.log.error(f"Failed to initialize cache system: {e}")
            self._handle_database_error(e)
    
    def _check_and_update_database(self):
        """データベースの存在チェックと更新（今日基準）"""
        try:
            if not self._validate_database_integrity():
                self.log.warning("Database integrity check failed, recreating database")
                self._create_fresh_database()
                return
            
            self.cache_manager = ProgramCacheManager(self.db_path)
            self._set_last_update_date()
            
            if self._needs_database_update():
                self._perform_database_update()
            else:
                self.log.info("Weekly cache is complete, using existing database")
                self._initialize_services()
                # 週間分はそろっていても、ダブルプランなら8〜30日前の抜けを補う（抜けが無ければ通信しない）
                self.schedule_timefree30_backfill()
            
        except Exception as e:
            self.log.error(f"Failed to check database: {e}")
            self._handle_database_error(e)
    
    def _set_last_update_date(self):
        """最終更新日を設定"""
        last_update_str = self.cache_manager.get_last_update_time()
        if last_update_str and len(last_update_str) >= 8:
            self.last_update_date = last_update_str[:8]
            self.log.info(f"Last update date: {self.last_update_date}")
        else:
            self.last_update_date = None
            self.log.info("No previous update date found")
    
    def _needs_database_update(self):
        """データベース更新が必要かチェック"""
        today_date = CalendarUtil().get_radio_date()
        is_weekly_complete = self.cache_manager.is_weekly_cache_complete()
        
        return (
            self.last_update_date is None or
            self.last_update_date != today_date or
            not is_weekly_complete or
            self._station_scope_mismatch()
        )

    @staticmethod
    def _current_station_scope():
        return STATION_SCOPE_AREAFREE if premium.session.is_areafree() else STATION_SCOPE_AREA

    def _station_scope_mismatch(self):
        """キャッシュの収集範囲が現在のログイン状態と一致しないか"""
        if not self.cache_manager:
            return False
        stored = self.cache_manager.get_metadata(STATION_SCOPE_KEY) or STATION_SCOPE_AREA
        return stored != self._current_station_scope()

    def on_station_scope_changed(self):
        """ログイン/ログアウトで放送局一覧が変わったときに呼ぶ。

        キャッシュの収集範囲が変わる場合はバックグラウンドで再収集し、True を返す。
        """
        if not self._station_scope_mismatch():
            return False
        self.log.info(f"Station scope changed to {self._current_station_scope()}; recollecting program cache")
        if not self.data_collector:
            self._initialize_services()
        self._schedule_weekly_update_background()
        return True
    
    def _perform_database_update(self):
        """データベース更新を実行"""
        today_date = CalendarUtil().get_radio_date()
        is_weekly_complete = self.cache_manager.is_weekly_cache_complete()
        
        reasons = []
        if self.last_update_date is None:
            reasons.append("初回起動")
        if self.last_update_date != today_date:
            reasons.append(f"基準日変更 ({self.last_update_date} → {today_date})")
        if not is_weekly_complete:
            reasons.append("週間データ不完全")
        if self._station_scope_mismatch():
            reasons.append(f"収集範囲変更 ({self._current_station_scope()})")
        
        self.log.info(f"Database update needed: {', '.join(reasons)}")
        self._update_database()
    
    def _create_fresh_database(self):
        """新しいデータベースを作成"""
        try:
            self.log.info("Creating fresh database")
            
            # 既存のデータベースファイルを削除（存在する場合）
            if os.path.exists(self.db_path):
                os.remove(self.db_path)
                self.log.info("Removed existing database file")
            
            # 新しいデータベースを作成
            self.cache_manager = ProgramCacheManager(self.db_path)
            self._update_database()
            
        except Exception as e:
            self.log.error(f"Failed to create fresh database: {e}")
            self._handle_database_error(e)
    
    def _update_database(self):
        """データベースを更新（1週間分のデータを取得）"""
        try:
            if not self.radio_manager:
                self.log.warning("RadioManager not available, skipping database update")
                self._initialize_services()
                return
            
            # 放送局リストが初期化されているかチェック
            if not hasattr(self.radio_manager, 'stid') or not self.radio_manager.stid:
                self.log.warning("Radio station list not initialized. Scheduling background update after area determination.")
                self._initialize_services()
                self._schedule_wait_and_update()
                return
            
            self.log.info(f"Scheduling background database update with {len(self.radio_manager.stid)} stations")
            
            if not self.data_collector:
                self.data_collector = ProgramDataCollector(self.cache_manager)
                self.data_collector.set_radio_manager(self.radio_manager)
            
            self._initialize_services()
            self._schedule_weekly_update_background()
            
        except Exception as e:
            self.log.error(f"Failed to update database: {e}")
            self._handle_database_error(e)
    
    def force_weekly_update(self, progress=None, force_refresh=True):
        """1週間分のデータを強制的に更新（force_refresh が False なら収集済みの局は取得しない）"""
        try:
            if not self.radio_manager or not hasattr(self.radio_manager, 'stid') or not self.radio_manager.stid:
                self.log.error("RadioManager or station list not available for weekly update")
                return False
            
            self.log.info("Starting forced weekly data update")
            
            # データ収集器を初期化
            if not self.data_collector:
                self.data_collector = ProgramDataCollector(self.cache_manager)
                self.data_collector.set_radio_manager(self.radio_manager)
            
            radio_date = CalendarUtil().get_radio_date()
            self.log.info(f"Starting forced weekly data collection from radio base date {radio_date}")
            
            success = self._collect_weekly_data(progress=progress, force_refresh=force_refresh)
            
            if success:
                self.log.info("Forced weekly database update completed successfully")
                if self.cache_manager:
                    self.cache_manager.cleanup_old_data()
                return True
            else:
                self.log.warning("Forced weekly database update failed")
                return False
            
        except Exception as e:
            self.log.error(f"Failed to force weekly update: {e}")
            return False

    def _collect_weekly_data(self, progress=None, force_refresh=False):
        """週間データ収集を実行（progress 指定時のみ進捗UI）。

        progress が無いバックグラウンド収集では、開始・完了・失敗をアクションセンターに通知し、
        打ち切りや一部失敗で終わったら時間をおいて自動で再試行する。
        ダブルプランなら、8〜30日前の番組の抜けの取得も並行して始める（完了は待たない）。
        """
        success = False
        # 手動更新は進捗ダイアログに結果が出るので通知しない
        notify = progress is None
        self.schedule_timefree30_backfill()
        with self._weekly_collect_lock:
            # 収集中にログイン状態が変わった場合は、次回のチェックで再収集されるよう開始時点の範囲を記録する
            scope = self._current_station_scope()
            self._weekly_active = True
            try:
                if progress and self.data_collector:
                    self.data_collector.set_progress_callback(progress.report)
                success = self.data_collector.collect_weekly_data(
                    force_refresh=force_refresh,
                    on_start=self._notify_collection_started if notify else None,
                )
                self._weekly_outcome = self.data_collector.last_outcome
                if success:
                    self.last_update_date = CalendarUtil().get_radio_date()
                    if self.cache_manager:
                        self.cache_manager.set_metadata(STATION_SCOPE_KEY, scope)
                if notify:
                    self._handle_collection_outcome()
            finally:
                self._weekly_active = False
                if self.data_collector:
                    self.data_collector.set_progress_callback(None)
        return success

    def _run_timefree30_backfill(self):
        """（_backfill_lock を持って呼ぶ）ダブルプランなら8〜30日前の番組の抜けを取得する"""
        if not self.cache_manager or not premium.session.has_timefree30():
            return False
        self._backfill_notified = False
        collector = ProgramDataCollector(self.cache_manager)
        collector.set_radio_manager(self.radio_manager)
        self._backfill_collector = collector
        if self._cleanup_done:
            # 終了処理が、いま作った収集器を止めずに終わっている
            return False
        self._backfill_active = True
        try:
            collected = collector.collect_timefree30_backfill(on_start=self._notify_backfill_started)
        except Exception as e:
            self._log_background_error("Timefree30 backfill", e)
            return False
        finally:
            self._backfill_active = False
            self._backfill_collector = None
            collector.cleanup()
        outcome = collector.last_outcome
        if outcome != programDataCollector.OUTCOME_NOT_STARTED:
            self._backfill_outcome = outcome
        if collected and self.search_engine is None:
            self._initialize_services()
        retry_message = self._handle_backfill_outcome(outcome)
        if self._backfill_notified:
            if outcome == programDataCollector.OUTCOME_COMPLETED:
                self._notify(_("過去30日間の番組情報の取得が完了しました。番組検索で過去30日間の番組を検索できます。"))
            elif outcome in (programDataCollector.OUTCOME_ABORTED, programDataCollector.OUTCOME_PARTIAL):
                self._notify(_("過去30日間の番組情報の一部を取得できませんでした。") + retry_message)
        self._backfill_notified = False
        return collected

    def _handle_backfill_outcome(self, outcome):
        """（_backfill_lock を持って呼ぶ）補完が打ち切り・一部失敗で終わったら、時間をおいて再試行を予約する。

        戻り値は、失敗の通知に添える再試行の予定の説明。
        """
        if outcome in (programDataCollector.OUTCOME_COMPLETED, programDataCollector.OUTCOME_UP_TO_DATE):
            self._cancel_backfill_retry()
            self._backfill_retry_count = 0
            return ""
        if outcome not in (programDataCollector.OUTCOME_ABORTED, programDataCollector.OUTCOME_PARTIAL):
            # 停止要求・ログアウトや、始められなかった場合は再試行しない
            return ""
        if self._cleanup_done:
            return ""
        if self._backfill_retry_count < MAX_AUTO_RETRIES:
            self._cancel_backfill_retry()
            self._backfill_retry_count += 1
            self._start_backfill_retry_timer(AUTO_RETRY_DELAY_SEC)
            return _("%(minutes)d分後に再試行します。") % {"minutes": round(AUTO_RETRY_DELAY_SEC / 60)}
        self.log.warning(f"Timefree30 backfill still failing after {MAX_AUTO_RETRIES} auto retries; giving up until next startup")
        self._cancel_backfill_retry()
        self._backfill_retry_count = 0
        return _("次回起動時に続きを取得します。")

    def _start_backfill_retry_timer(self, delay):
        self.log.info(f"Scheduling timefree30 backfill retry {self._backfill_retry_count}/{MAX_AUTO_RETRIES} in {delay:.0f}s")
        timer = threading.Timer(delay, self._run_backfill_retry)
        timer.daemon = True
        self._backfill_retry_at = datetime.datetime.now() + datetime.timedelta(seconds=delay)
        self._backfill_retry_timer = timer
        timer.start()

    def _cancel_backfill_retry(self):
        timer = self._backfill_retry_timer
        self._backfill_retry_timer = None
        self._backfill_retry_at = None
        if timer:
            timer.cancel()

    def _run_backfill_retry(self):
        self._backfill_retry_timer = None
        self._backfill_retry_at = None
        if self._cleanup_done:
            return
        remaining = programDataCollector.cooldown_remaining()
        if remaining > 0:
            # 並行している前後1週間の取得が打ち切られて待機中になった。明けてから再試行する
            self._start_backfill_retry_timer(remaining + 5)
            return
        self.log.info(f"Retrying timefree30 backfill ({self._backfill_retry_count}/{MAX_AUTO_RETRIES})")
        if not self.schedule_timefree30_backfill():
            # ログアウト・プラン変更でタイムフリー30が使えなくなった
            self._backfill_retry_count = 0

    def _notify_backfill_started(self, pending_count):
        self._backfill_notified = True
        self._notify(
            _("ダブルプランのため、過去30日間の番組情報を取得しています（%(count)d件）。完了までしばらく時間がかかります。")
            % {"count": pending_count}
        )

    def schedule_timefree30_backfill(self):
        """ダブルプランなら、8〜30日前の番組の抜けをバックグラウンドで取得する。始めたら True

        週間の収集とは並行して動く。すでに補完中なら、終わってから抜けが残っていないか確かめる。
        """
        if self._cleanup_done or not premium.session.has_timefree30():
            return False

        def run():
            try:
                # 起動直後は放送局一覧ができるまで待つ
                for _i in range(60):
                    if getattr(self.radio_manager, 'stid', None) or self._cleanup_done:
                        break
                    time.sleep(1)
                if self._cleanup_done:
                    return
                with self._backfill_lock:
                    collected = self._run_timefree30_backfill()
                    # 終了処理で止まったときは、DB がもう閉じられている
                    if collected and not self._cleanup_done:
                        self.cache_manager.cleanup_old_data()
            except Exception as e:
                self._log_background_error("Background timefree30 backfill", e)

        threading.Thread(target=run, name="Timefree30Backfill", daemon=True).start()
        return True

    def _start_radio_date_watcher(self):
        """起動したまま朝5時をまたいだら（ラジオの日付が変わったら）、番組情報を取得し直すよう監視を始める"""
        threading.Thread(target=self._watch_radio_date, name="ProgramCacheDateWatcher", daemon=True).start()

    def _watch_radio_date(self):
        current = self.startup_date
        while not self._stop_event.wait(DATE_CHECK_INTERVAL_SEC):
            try:
                today = CalendarUtil().get_radio_date()
                if today == current:
                    continue
                self.log.info(f"Radio date changed ({current} -> {today}); recollecting program cache")
                current = today
                self._on_radio_date_changed()
            except Exception as e:
                self._log_background_error("Radio date check", e)

    def _on_radio_date_changed(self):
        """ラジオの日付が変わったとき、前後1週間の番組を取得し直す（8〜30日前の抜けの確認も続けて行われる）"""
        if self._cleanup_done or not self.cache_manager or not self.data_collector:
            return
        # 前日の基準日での再試行の予定は、新しい日付での取得に置き換える
        self._cancel_auto_retry()
        self._retry_count = 0
        self._cancel_backfill_retry()
        self._backfill_retry_count = 0
        self._schedule_weekly_update_background()

    def _log_background_error(self, name, error):
        if self._cleanup_done:
            # 終了処理が DB を閉じた直後に、保存しようとしただけ。残りは次回起動時に取得する
            self.log.info(f"{name} stopped by shutdown: {error}")
        else:
            self.log.error(f"{name} failed: {error}")

    def _notify(self, message):
        try:
            notification_notify(title=_("番組情報の更新"), message=message, timeout=10)
        except Exception as e:
            self.log.error(f"Failed to send program cache notification: {e}")

    def _notify_collection_started(self, pending_count, total_count):
        """収集器が通信を始める直前に呼ばれる"""
        if self._retry_count:
            message = _("番組情報の更新を再試行しています（%(attempt)d回目、残り%(count)d局）。") % {
                "attempt": self._retry_count,
                "count": pending_count,
            }
        elif pending_count < total_count:
            message = _("前回の続きから番組情報の更新を再開しました（残り%(count)d局）。") % {"count": pending_count}
        else:
            message = _("番組情報の更新を開始しました（%(count)d局）。") % {"count": pending_count}
        self._notify(message)

    def _handle_collection_outcome(self):
        """バックグラウンド収集の結果を通知し、必要なら再試行を予約する"""
        outcome = self.data_collector.last_outcome
        if outcome == programDataCollector.OUTCOME_COMPLETED:
            self._notify(_("番組情報の更新が完了しました。"))
        if outcome in (programDataCollector.OUTCOME_COMPLETED, programDataCollector.OUTCOME_UP_TO_DATE):
            self._cancel_auto_retry()
            self._retry_count = 0
            return
        if outcome == programDataCollector.OUTCOME_ABORTED:
            message = _("radikoとの通信に失敗が続いたため、番組情報の更新を中断しました。")
        elif outcome == programDataCollector.OUTCOME_PARTIAL:
            message = _("番組情報の更新で、%(count)d局の取得に失敗しました。") % {
                "count": self.data_collector.last_failed_count,
            }
        else:
            # 停止要求や、始められなかった場合は知らせない
            return
        if self._retry_count < MAX_AUTO_RETRIES:
            self._schedule_auto_retry()
            message += _("%(minutes)d分後に再試行します。") % {"minutes": round(AUTO_RETRY_DELAY_SEC / 60)}
        else:
            self.log.warning(f"Program collection still failing after {MAX_AUTO_RETRIES} auto retries; giving up until next startup")
            self._retry_count = 0
            message += _("次回起動時に再試行します。")
        self._notify(message)

    def _schedule_auto_retry(self):
        self._cancel_auto_retry()
        self._retry_count += 1
        self._start_retry_timer(AUTO_RETRY_DELAY_SEC)

    def _start_retry_timer(self, delay):
        self.log.info(f"Scheduling program collection retry {self._retry_count}/{MAX_AUTO_RETRIES} in {delay:.0f}s")
        timer = threading.Timer(delay, self._run_auto_retry)
        timer.daemon = True
        self._retry_at = datetime.datetime.now() + datetime.timedelta(seconds=delay)
        self._retry_timer = timer
        timer.start()

    def _cancel_auto_retry(self):
        timer = self._retry_timer
        self._retry_timer = None
        self._retry_at = None
        if timer:
            timer.cancel()

    def _run_auto_retry(self):
        self._retry_timer = None
        self._retry_at = None
        if self._cleanup_done:
            return
        remaining = programDataCollector.cooldown_remaining()
        if remaining > 0:
            # 並行している8〜30日前の取得が、あとから打ち切られて待機中になった。明けてから再試行する
            self._start_retry_timer(remaining + 5)
            return
        try:
            self.log.info(f"Retrying program collection ({self._retry_count}/{MAX_AUTO_RETRIES})")
            if self._collect_weekly_data() and self.cache_manager:
                self.cache_manager.cleanup_old_data()
        except Exception as e:
            self._log_background_error("Program collection retry", e)

    def _schedule_weekly_update_background(self):
        """週間データ更新をバックグラウンドで実行"""
        try:
            def background_weekly_update():
                try:
                    radio_date = CalendarUtil().get_radio_date()
                    self.log.info(f"Starting background weekly data collection from radio base date {radio_date}")
                    success = self._collect_weekly_data()
                    if success:
                        self.log.info("Background weekly database update completed successfully")
                        if self.cache_manager:
                            self.cache_manager.cleanup_old_data()
                    else:
                        self.log.warning("Background weekly database update failed")
                except Exception as e:
                    self._log_background_error("Background weekly update", e)

            threading.Thread(target=background_weekly_update, daemon=True).start()
        except Exception as e:
            self.log.error(f"Failed to schedule background weekly update: {e}")
    
    def _initialize_services(self):
        """検索サービスを初期化"""
        try:
            if not self.cache_manager:
                self.cache_manager = ProgramCacheManager(self.db_path)
            
            self.search_engine = ProgramSearchEngine(self.cache_manager)
            
            if not self.data_collector:
                self.data_collector = ProgramDataCollector(self.cache_manager)
                if self.radio_manager:
                    self.data_collector.set_radio_manager(self.radio_manager)
            
            self.log.info("Cache services initialized successfully")
            
        except Exception as e:
            self.log.error(f"Failed to initialize services: {e}")
            self._handle_database_error(e)
    
    def ensure_weekly_data(self):
        """1週間分のデータが存在することを保証"""
        try:
            if not self.radio_manager or not hasattr(self.radio_manager, 'stid') or not self.radio_manager.stid:
                self.log.warning("RadioManager not available for weekly data check")
                return False
            
            # 1週間分のキャッシュが完全かチェック
            if self.cache_manager and self.cache_manager.is_weekly_cache_complete():
                self.log.info("Weekly cache is already complete")
                return True
            
            # 不完全な場合は強制更新
            self.log.info("Weekly cache is incomplete, forcing update")
            return self.force_weekly_update(force_refresh=False)
            
        except Exception as e:
            self.log.error(f"Failed to ensure weekly data: {e}")
            return False
    
    def _handle_database_error(self, error):
        """データベースエラーの処理"""
        self.log.error(f"Handling database error: {error}")
        
        try:
            # データベースファイルを完全に削除
            if os.path.exists(self.db_path):
                os.remove(self.db_path)
                self.log.info("Database file removed due to error")
            
            # 新しいデータベースを作成
            self.cache_manager = ProgramCacheManager(self.db_path)
            self.search_engine = ProgramSearchEngine(self.cache_manager)
            
            if self.radio_manager:
                self.data_collector = ProgramDataCollector(self.cache_manager)
                self.data_collector.set_radio_manager(self.radio_manager)
                
                # バックグラウンドでデータ収集を試行
                self._schedule_background_update()
            
            self.log.info("Database reset completed")
            
        except Exception as reset_error:
            self.log.error(f"Failed to reset database: {reset_error}")
            # 最後の手段として、空のサービスを提供
            self._create_empty_services()
    
    def handle_critical_error(self, error):
        """致命的エラーの処理（データベースを完全にリセット）"""
        self.log.critical(f"Critical error occurred: {error}")
        
        try:
            # データベースファイルを削除
            if os.path.exists(self.db_path):
                os.remove(self.db_path)
                self.log.info("Database file removed due to critical error")
            
            # 関連ファイルも削除
            backup_files = [f"{self.db_path}.backup", f"{self.db_path}.old"]
            for backup_file in backup_files:
                if os.path.exists(backup_file):
                    os.remove(backup_file)
                    self.log.info(f"Removed backup file: {backup_file}")
            
            # 新しいデータベースを作成
            self.cache_manager = ProgramCacheManager(self.db_path)
            self.search_engine = ProgramSearchEngine(self.cache_manager)
            
            if self.radio_manager:
                self.data_collector = ProgramDataCollector(self.cache_manager)
                self.data_collector.set_radio_manager(self.radio_manager)
            
            self.log.info("Critical error recovery completed")
            
        except Exception as recovery_error:
            self.log.critical(f"Failed to recover from critical error: {recovery_error}")
            # 完全に無効化
            self.cache_manager = None
            self.search_engine = None
            self.data_collector = None
    
    def _validate_database_integrity(self):
        """データベースの整合性を検証（削除・改変・接続失敗の検出）"""
        try:
            # データベースファイルの存在チェック
            if not os.path.exists(self.db_path):
                self.log.warning("Database file does not exist")
                return False
            
            # ファイルサイズチェック（空ファイルや破損ファイルの検出）
            file_size = os.path.getsize(self.db_path)
            if file_size == 0:
                self.log.warning("Database file is empty")
                return False
            
            # SQLiteデータベースとして開けるかチェック
            try:
                test_conn = sqlite3.connect(self.db_path, check_same_thread=False)
                cursor = test_conn.cursor()
                
                # 基本的なテーブル構造の存在チェック
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
                tables = [row[0] for row in cursor.fetchall()]
                
                required_tables = ['programs', 'cache_metadata']
                missing_tables = [table for table in required_tables if table not in tables]
                
                if missing_tables:
                    self.log.warning(f"Missing required tables: {missing_tables}")
                    test_conn.close()
                    return False
                
                # テーブル構造の整合性チェック
                cursor.execute("PRAGMA table_info(programs)")
                programs_columns = [row[1] for row in cursor.fetchall()]
                required_columns = ['station_id', 'station_name', 'title', 'performer', 'start_time', 'end_time', 'description', 'date']
                missing_columns = [col for col in required_columns if col not in programs_columns]
                
                if missing_columns:
                    self.log.warning(f"Missing required columns in programs table: {missing_columns}")
                    test_conn.close()
                    return False
                
                # データベースの整合性チェック
                cursor.execute("PRAGMA integrity_check")
                integrity_result = cursor.fetchone()
                if integrity_result and integrity_result[0] != 'ok':
                    self.log.warning(f"Database integrity check failed: {integrity_result[0]}")
                    test_conn.close()
                    return False
                
                test_conn.close()
                self.log.info("Database integrity validation passed")
                return True
                
            except sqlite3.Error as e:
                self.log.warning(f"Database connection/validation failed: {e}")
                return False
                
        except Exception as e:
            self.log.warning(f"Database integrity check failed with exception: {e}")
            return False

    def _create_empty_services(self):
        """空のサービスを作成（最後の手段）"""
        try:
            self.cache_manager = ProgramCacheManager(self.db_path)
            self.search_engine = ProgramSearchEngine(self.cache_manager)
            self.data_collector = ProgramDataCollector(self.cache_manager)
            
            if self.radio_manager:
                self.data_collector.set_radio_manager(self.radio_manager)
            
            self.log.warning("Created empty services as fallback")
            
        except Exception as e:
            self.log.error(f"Failed to create empty services: {e}")
    
    def _schedule_background_update(self):
        """バックグラウンドでのデータ更新をスケジュール"""
        try:
            def background_update():
                try:
                    self.log.info("Starting background database update")
                    today = datetime.datetime.now().strftime('%Y%m%d')
                    success = self.data_collector.collect_all_stations_data(today, force_refresh=True)
                    
                    if success:
                        self.log.info("Background update completed successfully")
                    else:
                        self.log.warning("Background update failed")
                        
                except Exception as e:
                    self.log.error(f"Background update failed: {e}")
            
            # バックグラウンドスレッドで実行
            update_thread = threading.Thread(target=background_update, daemon=True)
            update_thread.start()
            
        except Exception as e:
            self.log.error(f"Failed to schedule background update: {e}")

    def _schedule_wait_and_update(self):
        """放送局リストが利用可能になるまで待機してから週間更新を実行"""
        try:
            def wait_and_update():
                try:
                    self.log.info("Waiting for station list to be initialized...")
                    for _ in range(60):  # 最大約60秒待機
                        try:
                            if hasattr(self.radio_manager, 'stid') and self.radio_manager.stid:
                                break
                        except Exception:
                            pass
                        import time
                        time.sleep(1)
                    if not getattr(self.radio_manager, 'stid', None):
                        self.log.warning("Station list still not available. Aborting weekly update.")
                        return
                    # 収集器を用意
                    if not self.data_collector:
                        self.data_collector = ProgramDataCollector(self.cache_manager)
                        self.data_collector.set_radio_manager(self.radio_manager)
                    radio_date = CalendarUtil().get_radio_date()
                    self.log.info(f"Starting deferred weekly data collection from radio base date {radio_date}")
                    ok = self._collect_weekly_data()
                    if ok:
                        self.log.info("Deferred weekly database update completed successfully")
                    else:
                        self.log.warning("Deferred weekly database update failed")
                except Exception as e:
                    self._log_background_error("Deferred update", e)
            t = threading.Thread(target=wait_and_update, daemon=True)
            t.start()
        except Exception as e:
            self.log.error(f"Failed to schedule wait-and-update: {e}")
    
    def get_search_engine(self):
        """検索エンジンを取得"""
        return self.search_engine
    
    def get_data_collector(self):
        """データ収集器を取得"""
        return self.data_collector
    
    def get_cache_manager(self):
        """キャッシュマネージャーを取得"""
        return self.cache_manager
    
    def force_update(self):
        """強制的にデータベースを更新"""
        try:
            self.log.info("Force update requested")
            self._update_database()
            return True
        except Exception as e:
            self.log.error(f"Force update failed: {e}")
            return False
    
    def get_collection_status(self):
        """番組データの取得状況を返す（通信はしない）。データベースを使えないときは None"""
        cache_manager = self.cache_manager
        if self._cleanup_done or not cache_manager:
            return None
        try:
            station_ids = set(getattr(self.radio_manager, 'stid', None) or {})
            base_date = CalendarUtil().get_radio_base_datetime()
            timefree30 = premium.session.has_timefree30()
            status = {
                'weekly_active': self._weekly_active,
                'backfill_active': self._backfill_active,
                'weekly_done': len(station_ids & cache_manager.get_collected_station_ids(base_date.strftime('%Y%m%d'))),
                'weekly_total': len(station_ids),
                'weekly_outcome': self._weekly_outcome,
                'timefree30': timefree30,
                'backfill_done': 0,
                'backfill_total': 0,
                'backfill_outcome': self._backfill_outcome,
                'last_updated_at': cache_manager.get_last_update_datetime(),
                'retry_at': self._retry_at,
                'backfill_retry_at': self._backfill_retry_at,
            }
            if timefree30:
                dates = ProgramDataCollector.timefree30_backfill_dates(base_date)
                cached = cache_manager.get_cached_station_dates(dates[-1], dates[0])
                status['backfill_done'] = sum(1 for station_id, _date in cached if station_id in station_ids)
                status['backfill_total'] = len(station_ids) * len(dates)
            return status
        except Exception as e:
            self.log.error(f"Failed to get collection status: {e}")
            return None

    def get_database_status(self):
        """データベースの状態を取得"""
        try:
            if not self.cache_manager:
                return {
                    'status': 'not_initialized',
                    'last_update': None,
                    'program_count': 0,
                    'database_exists': os.path.exists(self.db_path)
                }
            
            last_update = self.cache_manager.get_last_update_time()
            program_count = self.cache_manager.get_program_count()
            
            return {
                'status': 'initialized',
                'last_update': last_update,
                'program_count': program_count,
                'database_exists': os.path.exists(self.db_path),
                'startup_date': self.startup_date,
                'last_update_date': self.last_update_date
            }
            
        except Exception as e:
            self.log.error(f"Failed to get database status: {e}")
            return {
                'status': 'error',
                'error': str(e),
                'database_exists': os.path.exists(self.db_path)
            }
    
    def cleanup(self):
        """リソースのクリーンアップ"""
        if self._cleanup_done:
            return
        self._cleanup_done = True
        self.log.info("ProgramCacheController.cleanup: starting (stop collection, close DB)")
        try:
            self._stop_event.set()
            self._cancel_auto_retry()
            self._cancel_backfill_retry()
            if self.data_collector:
                self.data_collector.cleanup()
            backfill_collector = self._backfill_collector
            if backfill_collector:
                backfill_collector.cleanup()

            if self.cache_manager:
                self.log.info("ProgramCacheController: closing sqlite connection db=%s", self.db_path)
                self.cache_manager.close()
            else:
                self.log.info("ProgramCacheController: cache_manager not initialized; skipping DB")

            self.log.info("ProgramCacheController.cleanup: completed")

        except Exception as e:
            self.log.error("ProgramCacheController.cleanup: failed: %s", e, exc_info=True)
    
    def __del__(self):
        """デストラクタ"""
        self.cleanup()
