import wx
import time
import datetime
import re
import threading
from logging import getLogger
from notification_util import notify as notification_notify
import globalVars
import simpleDialog
from views import showRadioProgramScheduleListBase
import views.ViewCreator
from views import programmanager
from views import radioManager
from views import premium
import tcutil
from recorder import (
    RECORDING_END_TIME_BUFFER,
    RecordingSchedule,
    create_recording_dir,
    recorder_manager,
    schedule_manager,
)
import os


class RecordingWizzard(showRadioProgramScheduleListBase.ShowSchedule):
    def __init__(self, stid, radioname):
        super().__init__(stid, radioname)
        self.config = globalVars.app.config
        self.stid = stid
        self.radioname = radioname
        self.clutl = tcutil.CalendarUtil()
        self.progs = programmanager.ProgramManager()
        from recorder import get_file_type_from_config
        self.filetype = get_file_type_from_config()
        self.current_schedule = None
        self._is_disposed = False
        # 録音の準備（通信）を別スレッドで行っている間は、続けて押されても始めない
        self._recording_preparing = False
        self._main_window = globalVars.app.hMainView.hFrame
        super().Initialize()
        self.log = getLogger("recording_wizzard")
        self._main_window.Bind(wx.EVT_CLOSE, self.on_application_close)

    def _refresh_selected_filetype(self):
        """録音形式設定を最新化して返す"""
        from recorder import get_file_type_from_config
        self.filetype = get_file_type_from_config()
        return self.filetype

    def _is_timefree_playing(self):
        main_view = globalVars.app.hMainView
        if not hasattr(main_view, "radio_manager"):
            return False
        return main_view.radio_manager.is_timefree_playing()

    def _is_selected_program_currently_playing_timefree(self):
        """一覧で選んだ番組が、いま聴き逃し再生中の番組かどうか"""
        main_view = globalVars.app.hMainView
        if not hasattr(main_view, "radio_manager"):
            return False
        rm = main_view.radio_manager
        if not rm.is_timefree_playing():
            return False
        try:
            _, start_dt, end_dt = self._get_selected_program_range()
        except ValueError:
            return True
        return rm.is_playing_timefree_program(self.stid, start_dt, end_dt)

    def _update_timefree_button_label(self):
        main_view = globalVars.app.hMainView
        if self._is_selected_program_currently_playing_timefree():
            self.timefree_play_btn.SetLabel(_("聴き逃し停止(&P)"))
            self.timefree_play_btn.Enable(True)
        else:
            self.timefree_play_btn.SetLabel(_("聴き逃し再生(&P)"))
            self.timefree_play_btn.Enable(True)
        if hasattr(main_view, "radio_manager"):
            main_view.radio_manager.update_timefree_command_ui()

    def _on_timefree_playback_start_finished(self, started):
        """聴き逃し再生の開始結果をボタンに反映する（開始処理の完了時に UI スレッドで呼ばれる）"""
        if self._is_disposed:
            return
        self._update_timefree_button_label()

    def onDialogActivated(self, event):
        """ダイアログ再アクティブ時にボタン状態を再同期"""
        if self._is_disposed:
            event.Skip()
            return
        self._update_timefree_button_label()
        event.Skip()

    def _is_dialog_alive(self):
        """別スレッドでの処理が終わったとき、ダイアログがまだ開いているか"""
        try:
            return not self._is_disposed and bool(self.wnd)
        except RuntimeError:
            return False

    def _check_timefree_allowed(self, idx, start_dt):
        """選んだ番組を聴き逃しで再生・録音できるか確かめ、できなければ理由を知らせて False を返す"""
        ng_flags = self.nglst[idx] if 0 <= idx < len(self.nglst) else None
        main_progs = getattr(globalVars.app.hMainView, "progs", None)
        try:
            programmanager.check_timefree_program(
                self.stid, start_dt, ng_flags=ng_flags, area_id=getattr(main_progs, "area_id", None)
            )
        except premium.TimefreeUnavailable as e:
            self.log.info(f"timefree not available: station={self.stid}, start={start_dt}, reason={e.kind}")
            simpleDialog.errorDialog(e.message, self.wnd)
            return False
        return True

    def _begin_recording_preparation(self, announce_text):
        """録音の準備（通信）を始めてよいか。準備中なら知らせて False を返す"""
        if self._recording_preparing:
            globalVars.app.say(_("録音準備中です。"), interrupt=True)
            return False
        self._recording_preparing = True
        try:
            globalVars.app.say(announce_text, interrupt=True)
        except Exception as e:
            self.log.error(f"Failed to announce recording preparation: {e}")
        return True

    def _start_live_remainder_recording(self, program_title, start_dt, end_dt):
        """放送中の番組を、終了時刻までライブストリームで録音する。

        認証などの通信には数秒かかるため、別スレッドで行い画面を止めない。
        結果は _finish_live_remainder_recording で知らせ、開始できたらダイアログを閉じる。

        Returns:
            False: 開始前の確認で失敗した
            None: 録音の準備を始めた、または同一番組の録音を停止した
        """
        current = datetime.datetime.now()
        if current >= end_dt:
            simpleDialog.errorDialog(_("この番組はすでに終了しています。"))
            return False

        safe_title = re.sub(r'[<>:"/\\|?*]', '_', program_title).strip()
        if not safe_title:
            simpleDialog.errorDialog(_("番組タイトルを取得できませんでした。"))
            return False

        rh = getattr(globalVars.app.hMainView, "recording_handler", None)
        if rh and rh.stop_duplicate_program_recording_toggle(
            self.stid, safe_title, announce_station_name=self.radioname
        ):
            return None

        if not self._begin_recording_preparation(f"録音準備中: {self.radioname}"):
            return None
        filetype = self._refresh_selected_filetype()
        threading.Thread(
            target=self._live_remainder_worker,
            args=(safe_title, start_dt, end_dt, filetype),
            name="RemainderRecordStart",
            daemon=True,
        ).start()
        return None

    def _live_remainder_worker(self, safe_title, start_dt, end_dt, filetype):
        """（別スレッド）ストリームの認証と録音の開始を行い、結果を UI スレッドへ渡す"""
        result = {"status": "error", "detail": ""}
        try:
            # 再生に使う self.progs の認証情報を書き換えないよう、録音用に別の ProgramManager を使う
            progs = programmanager.ProgramManager()
            try:
                stream_url, http_headers = progs.get_authenticated_stream_url(self.stid)
            except Exception as e:
                self.log.error(f"Failed to get live stream URL for remainder recording: {e}")
                result["status"] = "no_stream"
                return

            replace = safe_title.replace(" ", "-")
            station_dir = self.radioname.replace(" ", "_")
            dirs = create_recording_dir(station_dir, safe_title)
            timestamp = start_dt.strftime("%Y%m%d_%H%M%S")
            output_path = os.path.join(dirs, f"{timestamp}_{replace}")

            end_wall = time.mktime(end_dt.timetuple()) + RECORDING_END_TIME_BUFFER
            info = f"{self.radioname} {safe_title}"

            def on_recording_complete(recorder):
                try:
                    notification_notify(
                        title=_("録音完了"),
                        message=f"{safe_title} の録音が完了しました。",
                        app_name="rpb",
                        timeout=10,
                    )
                except Exception as ex:
                    self.log.error(f"Failed to send remainder recording completion notification: {ex}")

            recorder = recorder_manager.start_recording(
                stream_url,
                output_path,
                info,
                end_wall,
                filetype,
                on_recording_complete,
                self.stid,
                safe_title,
                http_headers=http_headers,
            )
            if recorder:
                result["status"] = "started"
            else:
                result["status"] = "start_failed"
                result["detail"] = recorder_manager.get_last_start_error()
        except Exception as e:
            self.log.error(f"Error during remainder recording start: {e}")
        finally:
            wx.CallAfter(self._finish_live_remainder_recording, safe_title, end_dt, result)

    def _finish_live_remainder_recording(self, safe_title, end_dt, result):
        """（UI スレッド）放送中番組の録音開始の結果を知らせ、開始できたらダイアログを閉じる"""
        self._recording_preparing = False
        status = result["status"]
        if status == "no_stream":
            simpleDialog.errorDialog(_("ストリームURLの取得に失敗しました。"))
            return
        if status == "start_failed":
            msg = _("録音の開始に失敗しました。")
            if result["detail"]:
                msg += f"\n\n{result['detail']}"
            simpleDialog.errorDialog(msg)
            return
        if status != "started":
            simpleDialog.errorDialog(_("録音の開始中にエラーが発生しました。"))
            return

        try:
            station_name = self.radioname
            globalVars.app.say(f"録音開始: {station_name} {safe_title}", interrupt=True)
        except Exception as ex:
            self.log.error(f"Failed to announce remainder recording start: {ex}")

        try:
            notification_notify(
                title=_("録音開始"),
                message=_("放送終了までライブ録音を開始しました。") + f"\n{safe_title}",
                app_name="rpb",
                timeout=10,
            )
        except Exception as ex:
            self.log.error(f"Failed to send remainder recording start notification: {ex}")

        self.log.info(f"Live remainder recording started: {safe_title} until {end_dt}")
        # 録音を開始できたら番組表を閉じる（準備中に閉じられていれば何もしない）
        if self._is_dialog_alive():
            self.Destroy()

    def onFinishButton(self, event):
        """録音予約を確定"""
        try:
            self._refresh_selected_filetype()
            program_title, start_dt, end_dt = self._get_selected_program_range()

            self.stdt = start_dt
            self.endt = end_dt
            current = datetime.datetime.now()

            if current >= end_dt:
                simpleDialog.errorDialog(_("この番組はすでに終了しています。"))
                self.log.error(f"Failed to schedule program: Program already ended ({end_dt}).")
                return

            if start_dt <= current < end_dt:
                # 開始できたかは別スレッドでの準備のあとで分かり、そのときにダイアログを閉じる
                self._start_live_remainder_recording(program_title, start_dt, end_dt)
                return
            
            safe_title = re.sub(r'[<>:"/\\|?*]', '_', program_title).strip()
            replace = safe_title.replace(" ", "-")
            station_dir = self.radioname.replace(" ", "_")
            dirs = create_recording_dir(station_dir, program_title)
            
            timestamp = self.stdt.strftime("%Y%m%d_%H%M%S")
            output_path = os.path.join(dirs, f"{timestamp}_{replace}")
            
            schedule = RecordingSchedule(
                station_id=self.stid,
                station_name=self.radioname,
                program_title=program_title,
                start_time=self.stdt,
                end_time=self.endt,
                output_path=output_path,
                filetype=self.filetype
            )
            
            added = schedule_manager.add_schedule(schedule)
            if not added:
                simpleDialog.dialog(_("情報"), _("同一番組の予約が既に存在します。"))
                return
            self.current_schedule = schedule
            
            schedule_manager.start_monitoring()
            
            total_schedules = len(schedule_manager.schedules)
            
            if total_schedules == 1:
                message = f'録音がスケジュールされました。録音は、{self.stdt}に開始されます。'
            else:
                message = f'録音がスケジュールされました。録音は、{self.stdt}に開始されます。（{total_schedules}件の録音予約中）'
            
            try:
                notification_notify(
                    title='録音準備', 
                    message=message, 
                    app_name='rpb', 
                    timeout=10
                )
                self.log.info(f"Recording schedule notification sent successfully: {program_title}")
            except Exception as e:
                self.log.error(f"Failed to send recording schedule notification: {e}")
            
            self.log.info(f"Recording scheduled successfully: {program_title}")
            self.Destroy()
            return

        except Exception as e:
            self.log.error(f"Error in onFinishButton: {e}")
            simpleDialog.errorDialog(f"録音スケジュールに失敗しました: {e}")

    def onPlayTimeFree(self, event):
        """選択番組の聴き逃し再生/停止をトグル"""
        try:
            main_view = globalVars.app.hMainView
            if self._is_selected_program_currently_playing_timefree():
                main_view.radio_manager.stop_timefree()
                self._update_timefree_button_label()
                return

            idx = self.lst.GetFocusedItem()
            title, start_dt, end_dt = self._get_selected_program_range()
            now = datetime.datetime.now()
            if start_dt > now:
                simpleDialog.errorDialog("未来の番組は聴き逃し再生できません。")
                return
            # 放送中はタイムフリーではなくライブストリームで再生する
            if start_dt <= now < end_dt:
                performer = self.pfmlst[idx] if 0 <= idx < len(self.pfmlst) else ""
                description = self.dsclst[idx] if 0 <= idx < len(self.dsclst) else ""
                program_info = {
                    "station_id": self.stid,
                    "station_name": self.radioname,
                    "title": title,
                    "performer": performer,
                    "description": description,
                }
                main_view.radio_manager.play(self.stid, self.progs, program_info=program_info)
                self._update_timefree_button_label()
                return
            if not self._check_timefree_allowed(idx, start_dt):
                return
            if hasattr(main_view, "radio_manager") and main_view.radio_manager.is_live_playing():
                if simpleDialog.yesNoDialog(
                    _("確認"),
                    _("ライブ再生を終了し、聴き逃し再生を開始しますか？"),
                    self.wnd,
                ) != wx.ID_YES:
                    return
            announce = f"聴き逃し再生: {self.radioname} {title}"
            duration_sec = int(max(1, (end_dt - start_dt).total_seconds()))
            performer = self.pfmlst[idx] if 0 <= idx < len(self.pfmlst) else ""
            description = self.dsclst[idx] if 0 <= idx < len(self.dsclst) else ""
            timefree_info = {
                "station_id": self.stid,
                "station_name": self.radioname,
                "title": title,
                "performer": performer,
                "description": description,
                "start_time": start_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "end_time": end_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "ft_dt": start_dt,
                "to_dt": end_dt,
                "stream_type": "b",
                "duration_sec": duration_sec,
            }
            # 認証・接続は別スレッドで行い、開始できなければ RadioManager がダイアログで知らせる
            main_view.radio_manager.play_timefree_program(
                self.progs, self.stid, start_dt, end_dt, announce, timefree_info,
                error_message="聴き逃し再生に失敗しました。",
                on_finished=self._on_timefree_playback_start_finished,
            )
            self._update_timefree_button_label()
        except Exception as e:
            self.log.error(f"Error in onPlayTimeFree: {e!r}", exc_info=not isinstance(e, radioManager.PlaybackError))
            simpleDialog.errorDialog(f"聴き逃し再生に失敗しました。\n{radioManager.describe_playback_exception(e)}")
            self._update_timefree_button_label()

    def onRecordTimeFree(self, event):
        """選択番組を聴き逃し録音"""
        try:
            from recorder import recorder_manager, create_recording_dir
            filetype = self._refresh_selected_filetype()

            title, start_dt, end_dt = self._get_selected_program_range()
            now = datetime.datetime.now()
            if start_dt > now:
                simpleDialog.errorDialog("未来の番組は聴き逃し録音できません。")
                return
            if end_dt > now:
                simpleDialog.errorDialog("この番組はまだ放送中のため、聴き逃し録音は開始できません。")
                return
            if not self._check_timefree_allowed(self.lst.GetFocusedItem(), start_dt):
                return

            rh = getattr(globalVars.app.hMainView, "recording_handler", None)
            if rh and rh.stop_duplicate_program_recording_toggle(
                self.stid, title, announce_station_name=self.radioname
            ):
                return

            # 認証などの通信には数秒かかるため、別スレッドで行い画面を止めない
            if not self._begin_recording_preparation(f"聴き逃し録音準備中: {title}"):
                return
            threading.Thread(
                target=self._timefree_record_worker,
                args=(title, start_dt, end_dt, filetype),
                name="TimefreeRecordStart",
                daemon=True,
            ).start()
        except Exception as e:
            self.log.error(f"Error in onRecordTimeFree: {e}")
            simpleDialog.errorDialog(f"聴き逃し録音に失敗しました: {e}")

    def _timefree_record_worker(self, title, start_dt, end_dt, filetype):
        """（別スレッド）聴き逃し録音の準備と開始を行い、結果を UI スレッドへ渡す"""
        result = {"status": "error", "detail": ""}
        try:
            # 再生に使う self.progs の認証情報を書き換えないよう、録音用に別の ProgramManager を使う
            progs = programmanager.ProgramManager()
            segments = progs.get_timefree_recording_segments(self.stid, start_dt, end_dt)

            safe_title = re.sub(r'[<>:"/\\|?*]', '_', title).strip()
            replace = safe_title.replace(" ", "-")
            station_dir = self.radioname.replace(" ", "_")
            dirs = create_recording_dir(station_dir, title)
            timestamp = start_dt.strftime("%Y%m%d_%H%M%S")
            output_path = os.path.join(dirs, f"{timestamp}_{replace}")

            info = f"{self.radioname} {title}"
            total_audio_sec = sum(s[2] for s in segments)
            end_time = time.time() + total_audio_sec + 600 + len(segments) * 60

            recorder = recorder_manager.start_timefree_recording_segments(
                segments,
                output_path,
                info,
                end_time,
                filetype,
                station_id=self.stid,
                program_title=title,
                input_options=["-http_seekable", "0", "-seekable", "0"],
            )
            if recorder:
                result["status"] = "started"
            else:
                result["status"] = "start_failed"
                result["detail"] = recorder_manager.get_last_start_error()
        except Exception as e:
            self.log.error(f"Error in onRecordTimeFree: {e}")
            result["detail"] = str(e)
        finally:
            wx.CallAfter(self._finish_timefree_record, title, result)

    def _finish_timefree_record(self, title, result):
        """（UI スレッド）聴き逃し録音の開始の結果を知らせる"""
        self._recording_preparing = False
        status = result["status"]
        if status == "started":
            globalVars.app.say(f"聴き逃し録音を開始しました。 {title}", interrupt=True)
            try:
                notification_notify(
                    title="録音開始",
                    message=f"{title} の聴き逃し録音を開始しました。",
                    app_name="rpb",
                    timeout=10,
                )
            except Exception as e:
                self.log.error(f"Failed to send timefree recording start notification: {e}")
            return
        if status == "start_failed":
            msg = "聴き逃し録音の開始に失敗しました。"
            if result["detail"]:
                msg += f"\n\n{result['detail']}"
            simpleDialog.errorDialog(msg)
            return
        simpleDialog.errorDialog(f"聴き逃し録音に失敗しました: {result['detail']}")

    def _get_selected_program_range(self):
        """選択番組のタイトルと開始/終了日時を返す"""
        idx = self.lst.GetFocusedItem()
        if idx < 0:
            raise ValueError("番組を選択してください。")

        selection = self.cmb.GetSelection()
        if selection < 0 or selection >= len(self.date_values):
            raise ValueError("日付が選択されていません。")
        date_str = self.date_values[selection]
        if not date_str:
            raise ValueError("日付が選択されていません。")

        try:
            year, month, day = [int(v) for v in date_str.split("/")]
            base_date = datetime.date(year, month, day)
        except Exception as e:
            raise ValueError(f"日付の解析に失敗しました: {date_str} ({e})")

        title = self.lst.GetItemText(idx, 0)
        if not title:
            raise ValueError("番組タイトルを取得できませんでした。")

        start_text = self.lst.GetItemText(idx, 2)
        end_text = self.lst.GetItemText(idx, 3)

        start_dt = self._parse_program_time(base_date, start_text)
        end_dt = self._parse_program_time(base_date, end_text)
        if end_dt <= start_dt:
            end_dt += datetime.timedelta(days=1)
        return title, start_dt, end_dt

    def _parse_program_time(self, base_date, time_text):
        """番組時刻(24+時対応)をdatetimeに変換"""
        parts = time_text.split(":")
        if len(parts) != 2:
            raise ValueError(f"Invalid time format: {time_text}")
        hour = int(parts[0])
        minute = int(parts[1])
        day_offset = hour // 24
        hour = hour % 24
        target_date = base_date + datetime.timedelta(days=day_offset)
        return datetime.datetime.combine(target_date, datetime.time(hour, minute))

    def on_application_close(self, event):
        """アプリケーション終了時の処理"""
        try:
            self._cleanup_dialog_resources()
        except Exception as e:
            self.log.error(f"Error during application close: {e}")
        event.Skip()

    def _cleanup_dialog_resources(self):
        if self._is_disposed:
            return
        self._is_disposed = True
        try:
            if self._main_window:
                self._main_window.Unbind(wx.EVT_CLOSE, handler=self.on_application_close)
        except Exception:
            pass

    def onCloseBtn(self, event):
        """閉じる操作時のクリーンアップ"""
        self._cleanup_dialog_resources()
        event.Skip()

    def show_programlist(self, event=None, focus_program_list=True):
        super().show_programlist(event, focus_program_list)
        wx.CallAfter(self._update_timefree_button_label)

    def _on_programlist_loaded(self):
        # 番組表は別スレッドで取得するため、表示し終えたあとにもボタンの表示を合わせる
        wx.CallAfter(self._update_timefree_button_label)

    def on_program_list_selection(self, event):
        """過去番組行を選んだとき、ライブ×別局時のメニュー再開許可フラグを更新"""
        self._notify_past_program_focus_if_applicable()
        self._update_timefree_button_label()
        event.Skip()

    def _notify_past_program_focus_if_applicable(self):
        """現在フォーカスが「過去の放送済み番組」なら聴き逃しメニュー用 ACK を立てる"""
        try:
            idx = self.lst.GetFocusedItem()
            if idx < 0:
                return
            _, start_dt, end_dt = self._get_selected_program_range()
            now = datetime.datetime.now()
            if start_dt > now or end_dt > now:
                return
            main_view = globalVars.app.hMainView
            if not hasattr(main_view, "radio_manager"):
                return
            rm = main_view.radio_manager
            rm.set_timefree_menu_live_ack(self.stid)
            rm.update_timefree_command_ui()
        except Exception:
            pass

    def InstallControls(self):
        """コントロールを配置"""
        super().InstallControls()

        self.lst.Bind(wx.EVT_LIST_ITEM_SELECTED, self.on_program_list_selection)
        wx.CallAfter(self._notify_past_program_focus_if_applicable)

        btn_creator = views.ViewCreator.ViewCreator(
            self.viewMode,
            self.creator.GetPanel(),
            self.creator.GetSizer(),
            wx.HORIZONTAL,
            style=wx.ALL,
            margin=5
        )
        self.record_btn = btn_creator.button(_("録音予約(&R)"), self.onFinishButton)
        self.timefree_play_btn = btn_creator.button(_("聴き逃し再生(&P)"), self.onPlayTimeFree)
        self.timefree_record_btn = btn_creator.button(_("聴き逃し録音(&T)"), self.onRecordTimeFree)
        self._update_timefree_button_label()
        self.wnd.Bind(wx.EVT_ACTIVATE, self.onDialogActivated)

