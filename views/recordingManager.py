# -*- coding: utf-8 -*-
# recording manager dialog
# 録音管理・予約録音管理ダイアログ（タブ統合）

import wx
import datetime
import os
from logging import getLogger
from views.baseDialog import *
import views.ViewCreator
from recorder import (
    recorder_manager,
    schedule_manager,
    resolve_recording_display_names,
    RECORDING_STATUS_SCHEDULED,
    RECORDING_STATUS_RECORDING,
    RECORDING_STATUS_COMPLETED,
    RECORDING_STATUS_CANCELLED,
    RECORDING_STATUS_FAILED,
)
from notification_util import notify as notification_notify
import simpleDialog
import globalVars


class RecordingManagerDialog(BaseDialog):
    """録音管理・予約録音管理ダイアログ"""

    def __init__(self, initial_tab="recordings"):
        super().__init__("RecordingManagerDialog")
        self.log = getLogger("recording_manager")
        self.recorder_manager = recorder_manager
        self.initial_tab = initial_tab
        self.active_recorders = []
        self.schedules = []
        self.timer = None
        self.selected_active_index = -1
        self.selected_schedule_index = -1
        self.selected_schedule_id = None
        # 一覧ごとの前回の表示内容。中身が変わったときだけ作り直すのに使う
        self._list_rows = {}
        # 開始時刻が分からない録音に表示する時刻
        self._fallback_start_times = {}

    def Initialize(self):
        """ダイアログを初期化"""
        self.log.debug("created")
        super().Initialize(globalVars.app.hMainView.hFrame, _("録音管理"))
        self.InstallControls()
        self.load_all_data()

        # 自動更新タイマーを開始（5秒ごと）
        self.timer = wx.Timer()
        self.timer.Bind(wx.EVT_TIMER, self.onRefresh)
        self.timer.Start(5000)
        return True

    def InstallControls(self):
        """コントロールを配置"""
        self.creator = views.ViewCreator.ViewCreator(self.viewMode, self.panel, self.sizer, wx.VERTICAL, 10, style=wx.EXPAND|wx.ALL, margin=10)
        self.notebook = self.creator.tabCtrl(_("録音管理"), sizerFlag=wx.EXPAND|wx.ALL, proportion=1)

        self._create_recordings_tab()
        self._create_schedules_tab()

        bottom_creator = views.ViewCreator.ViewCreator(self.viewMode, self.creator.GetPanel(), self.creator.GetSizer(), wx.HORIZONTAL, style=wx.ALIGN_RIGHT|wx.ALL, margin=10)
        self.close_btn = bottom_creator.closebutton(_("閉じる(&X)"), self.onClose)
        self.close_btn.SetDefault()

        self.active_lst.Bind(wx.EVT_LIST_ITEM_SELECTED, self.onActiveListSelected)
        self.schedule_lst.Bind(wx.EVT_LIST_ITEM_SELECTED, self.onScheduleListSelected)

        if self.initial_tab == "schedules":
            self.notebook.SetSelection(1)
        else:
            self.notebook.SetSelection(0)

    def _create_recordings_tab(self):
        tab = views.ViewCreator.ViewCreator(self.viewMode, self.notebook, None, wx.VERTICAL, 10, label=_("録音管理"), style=wx.EXPAND|wx.ALL, margin=10)

        self.active_lst, _lbl = tab.listCtrl(_("現在の録音一覧"), size=(800, 200), sizerFlag=wx.ALL|wx.EXPAND)
        self.active_lst.InsertColumn(0, _("放送局"), width=200)
        self.active_lst.InsertColumn(1, _("番組名"), width=330)
        self.active_lst.InsertColumn(2, _("開始時刻"), width=120)
        self.active_lst.InsertColumn(3, _("状態"), width=120)
        self.active_lst.InsertColumn(4, _("進捗"), width=180)
        self.active_lst.InsertColumn(5, _("ファイル名"), width=360)
        # 文字の大きさによっては固定の幅では収まらないため、表示しうる文字列の幅に合わせて広げる
        self._fit_column_width(self.active_lst, 2, [_("開始時刻"), "00:00:00"])
        self._fit_column_width(self.active_lst, 3, [_("状態"), _("録音中"), _("結合中"), _("変換中")])
        self._fit_column_width(self.active_lst, 4, [_("進捗"), _("{percent}% ({done}分/{total}分)").format(percent=100, done=999, total=999)])

        self.completed_lst, _lbl = tab.listCtrl(_("完了した録音"), size=(800, 200), sizerFlag=wx.ALL|wx.EXPAND)
        self.completed_lst.InsertColumn(0, _("放送局"), width=200)
        self.completed_lst.InsertColumn(1, _("番組名"), width=330)
        self.completed_lst.InsertColumn(2, _("開始時刻"), width=150)
        self.completed_lst.InsertColumn(3, _("終了時刻"), width=150)
        self.completed_lst.InsertColumn(4, _("ファイル名"), width=360)

        btn_creator = views.ViewCreator.ViewCreator(self.viewMode, tab.GetPanel(), tab.GetSizer(), wx.HORIZONTAL, style=wx.ALL, margin=10)
        self.refresh_btn = btn_creator.button(_("更新(&R)"), self.onRefresh)
        btn_creator.AddSpace(-1)
        self.stop_btn = btn_creator.button(_("選択した録音を停止(&S)"), self.onStop)
        self.stop_all_btn = btn_creator.button(_("全て停止(&A)"), self.onStopAll)

    def _create_schedules_tab(self):
        tab = views.ViewCreator.ViewCreator(self.viewMode, self.notebook, None, wx.VERTICAL, 10, label=_("予約録音管理"), style=wx.EXPAND|wx.ALL, margin=10, proportion=1)

        self.schedule_lst, _lbl = tab.listCtrl(_("スケジュール録音一覧"), size=(800, 300), sizerFlag=wx.ALL|wx.EXPAND, proportion=1)
        self.schedule_lst.InsertColumn(0, _("番組タイトル"), width=280)
        self.schedule_lst.InsertColumn(1, _("放送局"), width=180)
        self.schedule_lst.InsertColumn(2, _("開始時間"), width=140)
        self.schedule_lst.InsertColumn(3, _("終了時間"), width=140)
        self.schedule_lst.InsertColumn(4, _("ステータス"), width=120)
        self.schedule_lst.InsertColumn(5, _("出力パス"), width=380)

        tab.staticText(
            _(
                "「予約を取り消す」は、予約済み・録音中の予約をキャンセル済みにします。\n"
                "開始時刻までは「予約を復活」で予約済みに戻せます。\n"
                "キャンセル済み・失敗の行では同じボタンで一覧から削除します。"
            ),
            sizerFlag=wx.ALL | wx.EXPAND,
            margin=10,
        )

        btn_creator = views.ViewCreator.ViewCreator(self.viewMode, tab.GetPanel(), tab.GetSizer(), wx.HORIZONTAL, style=wx.ALL, margin=10)
        self.schedule_refresh_btn = btn_creator.button(_("更新(&R)"), self.onRefresh)
        btn_creator.AddSpace(-1)
        self.schedule_revoke_btn = btn_creator.button(_("予約を取り消す(&C)"), self.onScheduleRevoke)
        self.schedule_reactivate_btn = btn_creator.button(_("予約を復活(&U)"), self.onScheduleReactivate)
        self.schedule_clear_all_btn = btn_creator.button(_("すべて一覧から削除(&A)"), self.onScheduleClearAll)

    def onActiveListSelected(self, event):
        self.selected_active_index = event.GetIndex()
        event.Skip()

    def onScheduleListSelected(self, event):
        self.selected_schedule_index = event.GetIndex()
        if 0 <= self.selected_schedule_index < len(self.schedules):
            self.selected_schedule_id = self.schedules[self.selected_schedule_index].id
        event.Skip()

    def _get_station_name_map(self):
        try:
            radio_manager = globalVars.app.hMainView.radio_manager
            return getattr(radio_manager, "stid", {}) or {}
        except Exception:
            return {}

    def _resolve_recording_display(self, entry):
        return resolve_recording_display_names(
            info=entry.get("info"),
            station_id=entry.get("station_id"),
            program_title=entry.get("program_title"),
            station_names=self._get_station_name_map(),
            unknown_label=_("不明"),
        )

    def _set_list_row(self, list_ctrl, row_idx, values):
        list_ctrl.InsertItem(row_idx, str(values[0]))
        for col, value in enumerate(values[1:], start=1):
            list_ctrl.SetItem(row_idx, col, str(value))

    def _get_selected_active_index(self):
        selected = self.active_lst.GetFirstSelected()
        if selected >= 0:
            self.selected_active_index = selected
            return selected
        if 0 <= self.selected_active_index < len(self.active_recorders):
            return self.selected_active_index
        return -1

    def load_all_data(self):
        self.load_recordings()
        self.load_schedules()

    def load_recordings(self):
        """録音一覧を読み込み"""
        try:
            self.active_recorders = self.recorder_manager.get_active_recorders()
            self._update_active_list()
            self._load_completed_recordings()
        except Exception as e:
            self.log.error(f"Failed to load recordings: {e}")

    def _replace_list_rows(self, list_ctrl, rows):
        """一覧の中身が前回と違うときだけ作り直す。作り直したら True を返す。

        自動更新のたびに作り直すと、スクリーンリーダーが同じ行を読み直したり、
        読んでいる位置を見失ったりするため。
        """
        rows = [tuple(str(value) for value in row) for row in rows]
        if self._list_rows.get(id(list_ctrl)) == rows:
            return False
        self._list_rows[id(list_ctrl)] = rows
        list_ctrl.DeleteAllItems()
        for idx, values in enumerate(rows):
            self._set_list_row(list_ctrl, idx, values)
        return True

    def _fallback_start_time(self, recorder):
        """開始時刻が分からない録音は、最初に見た時刻を開始時刻として表示し続ける"""
        key = id(recorder)
        if key not in self._fallback_start_times:
            self._fallback_start_times[key] = datetime.datetime.now().strftime("%H:%M:%S")
        return self._fallback_start_times[key]

    def _fit_column_width(self, list_ctrl, col, samples):
        """samples のどれもが省略されずに収まるよう、列の幅を広げる（狭めはしない）"""
        try:
            text_width = max(list_ctrl.GetTextExtent(s)[0] for s in samples)
            width = text_width + list_ctrl.FromDIP(20)
            if width > list_ctrl.GetColumnWidth(col):
                list_ctrl.SetColumnWidth(col, width)
        except Exception as e:
            self.log.debug(f"Failed to fit column width: {e}")

    def _update_list_cells(self, list_ctrl, rows, fixed_columns):
        """行の並びが前回と同じ（fixed_columns の列が一致する）なら、変わったセルだけ書き換えて True を返す"""
        rows = [tuple(str(value) for value in row) for row in rows]
        old_rows = self._list_rows.get(id(list_ctrl))
        if old_rows is None or len(old_rows) != len(rows) or list_ctrl.GetItemCount() != len(rows):
            return False
        for old, new in zip(old_rows, rows):
            if len(old) != len(new) or any(old[c] != new[c] for c in fixed_columns):
                return False
        for row_idx, (old, new) in enumerate(zip(old_rows, rows)):
            for col, value in enumerate(new):
                if old[col] != value:
                    list_ctrl.SetItem(row_idx, col, value)
        self._list_rows[id(list_ctrl)] = rows
        return True

    def _format_progress(self, progress):
        """録音の進み具合を (状態, 進捗) の表示文字列にする"""
        if not progress:
            # ライブ録音は終わりまでの長さが決まっていない
            return _("録音中"), "-"
        phase, done, total = progress
        percent = int(done * 100 / total) if total > 0 else 0
        percent = max(0, min(percent, 100))
        if phase == "merging":
            return _("結合中"), "-"
        if phase == "converting":
            return _("変換中"), f"{percent}%"
        return _("録音中"), _("{percent}% ({done}分/{total}分)").format(
            percent=percent,
            done=int(done // 60),
            total=int((total + 59) // 60),
        )

    def _update_active_list(self):
        rows = []
        for entry in self.active_recorders:
            recorder = entry["recorder"]
            station_name, program_title = self._resolve_recording_display(entry)
            file_name = f"{recorder.output_path}.{recorder.filetype}".split("\\")[-1]
            start_ts = entry.get("start_time")
            if start_ts:
                try:
                    start_time = datetime.datetime.fromtimestamp(start_ts).strftime("%H:%M:%S")
                except (TypeError, ValueError, OSError):
                    start_time = self._fallback_start_time(recorder)
            else:
                start_time = self._fallback_start_time(recorder)
            status, progress = self._format_progress(entry.get("progress"))
            rows.append((station_name, program_title, start_time, status, progress, file_name))
        # 進捗だけが変わったときは行を作り直さず、変わったセルだけ書き換える。
        # 作り直すと選択位置が戻り、スクリーンリーダーが一覧を読み直してしまうため
        if self._update_list_cells(self.active_lst, rows, fixed_columns=(0, 1, 2, 5)):
            return
        if not self._replace_list_rows(self.active_lst, rows):
            return

        # フォーカス移動後も停止できるよう、前回選択を可能な範囲で復元
        if self.active_recorders:
            if not (0 <= self.selected_active_index < len(self.active_recorders)):
                self.selected_active_index = 0
            self.active_lst.Select(self.selected_active_index)
            self.active_lst.Focus(self.selected_active_index)
        else:
            self.selected_active_index = -1

    def _load_completed_recordings(self):
        schedules = schedule_manager.get_schedules()
        completed_schedules = [s for s in schedules if s.status == RECORDING_STATUS_COMPLETED]
        rows = []
        for schedule in completed_schedules:
            file_name = os.path.basename(f"{schedule.output_path}.{schedule.filetype}")
            rows.append(
                (
                    schedule.end_time,
                    (
                        schedule.station_name,
                        schedule.program_title,
                        schedule.start_time.strftime("%Y-%m-%d %H:%M"),
                        schedule.end_time.strftime("%Y-%m-%d %H:%M"),
                        file_name,
                    ),
                )
            )
        for m in recorder_manager.get_manual_completed_recordings():
            station_name, program_title = resolve_recording_display_names(
                info=m.get("info"),
                station_id=m.get("station_id"),
                program_title=m.get("program_title"),
                station_names=self._get_station_name_map(),
                unknown_label=_("不明"),
            )
            try:
                st = datetime.datetime.fromtimestamp(m["start_time"])
                et = datetime.datetime.fromtimestamp(m["end_time"])
            except (TypeError, ValueError, OSError):
                continue
            file_name = os.path.basename(f"{m['output_path']}.{m['filetype']}")
            rows.append(
                (
                    et,
                    (
                        station_name,
                        program_title,
                        st.strftime("%Y-%m-%d %H:%M"),
                        et.strftime("%Y-%m-%d %H:%M"),
                        file_name,
                    ),
                )
            )
        rows.sort(key=lambda x: x[0], reverse=True)

        # 作り直す前に選んでいた行を覚えておき、同じ行を選び直す
        old_rows = self._list_rows.get(id(self.completed_lst)) or []
        selected = self.completed_lst.GetFirstSelected()
        selected_row = old_rows[selected] if 0 <= selected < len(old_rows) else None
        # ループ変数に _ を使うと、この関数内の _() (翻訳) が使えなくなるため別名にする
        if not self._replace_list_rows(self.completed_lst, [vals for _end_time, vals in rows]):
            return
        if selected < 0:
            return
        new_rows = self._list_rows[id(self.completed_lst)]
        if selected_row in new_rows:
            restore_index = new_rows.index(selected_row)
        else:
            restore_index = min(selected, len(new_rows) - 1)
        if restore_index >= 0:
            self.completed_lst.Select(restore_index)
            self.completed_lst.Focus(restore_index)

    def load_schedules(self):
        """予約一覧を読み込み"""
        try:
            all_schedules = schedule_manager.get_schedules()
            self.schedules = [s for s in all_schedules if s.status != RECORDING_STATUS_COMPLETED]
            self._update_schedule_list()
        except Exception as e:
            self.log.error(f"Failed to load schedules: {e}")

    def _update_schedule_list(self):
        rows = []
        for schedule in self.schedules:
            rows.append(
                (
                    schedule.program_title,
                    schedule.station_name,
                    schedule.start_time.strftime("%Y-%m-%d %H:%M"),
                    schedule.end_time.strftime("%Y-%m-%d %H:%M"),
                    schedule.get_status_display_name(),
                    schedule.output_path,
                )
            )
        if not self._replace_list_rows(self.schedule_lst, rows):
            return

        # フォーカス移動や自動更新後も選択状態を維持
        if self.schedules:
            restore_index = -1
            if self.selected_schedule_id:
                for i, schedule in enumerate(self.schedules):
                    if schedule.id == self.selected_schedule_id:
                        restore_index = i
                        break
            if restore_index < 0 and 0 <= self.selected_schedule_index < len(self.schedules):
                restore_index = self.selected_schedule_index
            if restore_index < 0:
                restore_index = 0

            self.selected_schedule_index = restore_index
            self.selected_schedule_id = self.schedules[restore_index].id
            self.schedule_lst.Select(restore_index)
            self.schedule_lst.Focus(restore_index)
        else:
            self.selected_schedule_index = -1
            self.selected_schedule_id = None

    def onRefresh(self, event):
        """リストを更新"""
        self.load_all_data()

    def onStop(self, event):
        """選択された録音を停止"""
        try:
            selected = self._get_selected_active_index()
            if selected < 0:
                simpleDialog.errorDialog(_("録音を選択してください。"), self.wnd)
                return
            if selected >= len(self.active_recorders):
                simpleDialog.errorDialog(_("選択された録音が見つかりません。"), self.wnd)
                return

            recorder = self.active_recorders[selected]["recorder"]
            info = self.active_recorders[selected].get("info", "")
            result = simpleDialog.yesNoDialog(
                _("確認"),
                f"'{info}' の録音を停止しますか？",
                self.wnd,
            )
            if result == wx.ID_YES:
                self.recorder_manager.stop_recorder(recorder)
                notification_notify(
                    title='録音停止',
                    message=f'{info} の録音を停止しました。',
                    app_name='rpb',
                    timeout=10
                )
                self.load_recordings()
        except Exception as e:
            self.log.error(f"Error stopping recording: {e}")
            simpleDialog.errorDialog(_("録音の停止に失敗しました。") + f"\n{e}", self.wnd)

    def onStopAll(self, event):
        """全ての録音を停止"""
        try:
            if not self.active_recorders:
                simpleDialog.dialog(_("情報"), _("停止する録音がありません。"), self.wnd)
                return
            result = simpleDialog.yesNoDialog(
                _("確認"),
                f"全ての録音（{len(self.active_recorders)}件）を停止しますか？",
                self.wnd,
            )
            if result == wx.ID_YES:
                self.recorder_manager.stop_all()
                notification_notify(
                    title='録音停止',
                    message='全ての録音を停止しました。',
                    app_name='rpb',
                    timeout=10
                )
                self.load_recordings()
        except Exception as e:
            self.log.error(f"Error stopping all recordings: {e}")
            simpleDialog.errorDialog(_("録音の停止に失敗しました。") + f"\n{e}", self.wnd)

    def _get_selected_schedule(self):
        selected = self.schedule_lst.GetFirstSelected()
        if selected >= 0 and selected < len(self.schedules):
            self.selected_schedule_index = selected
            self.selected_schedule_id = self.schedules[selected].id
            return self.schedules[selected]

        # 選択表示が外れていても、直前選択をフォールバック
        if self.selected_schedule_id:
            for i, schedule in enumerate(self.schedules):
                if schedule.id == self.selected_schedule_id:
                    self.selected_schedule_index = i
                    return schedule
        if 0 <= self.selected_schedule_index < len(self.schedules):
            schedule = self.schedules[self.selected_schedule_index]
            self.selected_schedule_id = schedule.id
            return schedule
        return None

    def onScheduleRevoke(self, event):
        """予約済み・録音中はキャンセル済みにする。キャンセル済み・失敗なら一覧から削除する。"""
        try:
            schedule = self._get_selected_schedule()
            if schedule is None:
                simpleDialog.errorDialog(_("予約を選択してください。"), self.wnd)
                return

            st = schedule.status
            if st in (RECORDING_STATUS_SCHEDULED, RECORDING_STATUS_RECORDING):
                if st == RECORDING_STATUS_RECORDING:
                    confirm = (
                        f"'{schedule.program_title}' の録音を停止し、この予約をキャンセル済みにしますか？\n\n"
                        + _("開始時刻前であれば、のちほど「予約を復活」で予約済みに戻せます。")
                    )
                else:
                    confirm = (
                        f"'{schedule.program_title}' の録音予約を取り消しますか？\n\n"
                        + _("開始時刻までは「予約を復活」から取り消しを取りやめられます。")
                    )
                result = simpleDialog.yesNoDialog(_("確認"), confirm, self.wnd)
                if result != wx.ID_YES:
                    return
                if not schedule_manager.cancel_schedule(schedule.id):
                    simpleDialog.errorDialog(_("予約の取り消しに失敗しました。"), self.wnd)
                    return
                self.load_all_data()
                globalVars.app.sayLater(_("予約を取り消しました。"))

            elif st in (RECORDING_STATUS_CANCELLED, RECORDING_STATUS_FAILED):
                result = simpleDialog.yesNoDialog(
                    _("確認"),
                    f"'{schedule.program_title}' を一覧から削除しますか？\n\n"
                    + _("予約データから行が取り除かれます。この操作は取り消せません。"),
                    self.wnd,
                )
                if result != wx.ID_YES:
                    return
                schedule_manager.remove_schedule(schedule.id)
                self.load_all_data()
                globalVars.app.sayLater(_("一覧から削除しました。"))
            else:
                simpleDialog.errorDialog(_("この予約はこの操作では処理できません。"), self.wnd)
        except Exception as e:
            self.log.error(f"Error in schedule revoke/remove: {e}")
            simpleDialog.errorDialog(_("予約の処理に失敗しました。") + f"\n{e}", self.wnd)

    def onScheduleReactivate(self, event):
        """キャンセル済み・開始時刻前の予約を予約済みに戻す"""
        try:
            schedule = self._get_selected_schedule()
            if schedule is None:
                simpleDialog.errorDialog(_("予約を選択してください。"), self.wnd)
                return
            if schedule.status != RECORDING_STATUS_CANCELLED:
                simpleDialog.errorDialog(_("キャンセル済みの予約だけ復活できます。"), self.wnd)
                return
            if datetime.datetime.now() >= schedule.start_time:
                simpleDialog.errorDialog(_("開始時刻を過ぎたため、復活できません。"), self.wnd)
                return

            result = simpleDialog.yesNoDialog(
                _("確認"),
                f"'{schedule.program_title}' を予約済みに戻しますか？",
                self.wnd,
            )
            if result != wx.ID_YES:
                return

            err = schedule_manager.reactivate_schedule(schedule.id)
            if err is None:
                self.load_all_data()
                globalVars.app.sayLater(_("予約を復活し、予約済みに戻しました。"))
                return

            err_messages = {
                "not_found": _("対象の予約が見つかりません。"),
                "not_cancelled": _("キャンセル済みの予約だけ復活できます。"),
                "too_late": _("開始時刻を過ぎたため、復活できません。"),
            }
            simpleDialog.errorDialog(err_messages.get(err, _("復活に失敗しました。")), self.wnd)
        except Exception as e:
            self.log.error(f"Error reactivating schedule: {e}")
            simpleDialog.errorDialog(_("復活に失敗しました。") + f"\n{e}", self.wnd)

    def onScheduleClearAll(self, event):
        """すべての予約を削除"""
        try:
            if not self.schedules:
                simpleDialog.dialog(_("情報"), _("削除する予約がありません。"), self.wnd)
                return
            result = simpleDialog.yesNoDialog(
                _("確認"),
                f"すべての録音予約（{len(self.schedules)}件）を一覧から削除しますか？\n"
                "録音中の予約は先に中止され、その後すべての行がデータから取り除かれます。\n"
                "（この操作は取り消せません）",
                self.wnd,
            )
            if result == wx.ID_YES:
                removed_count = schedule_manager.clear_all_schedules()
                self.load_schedules()
                globalVars.app.sayLater(f"すべて一覧から削除しました。{removed_count}件")
        except Exception as e:
            self.log.error(f"Error clearing all schedules: {e}")
            simpleDialog.errorDialog(_("すべて削除に失敗しました。") + f"\n{e}", self.wnd)

    def onClose(self, event):
        """ダイアログを閉じる"""
        if self.timer:
            self.timer.Stop()
        if self.wnd and self.wnd.IsModal():
            self.wnd.EndModal(wx.ID_CANCEL)
        elif self.wnd:
            self.wnd.Destroy()