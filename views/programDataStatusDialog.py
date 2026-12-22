# -*- coding: utf-8 -*-
# 番組データの取得状況ダイアログ
#
# 番組検索に使う番組情報を、どこまで取得できたかを表示する。通信はしない。
# 読んでいる途中で内容が変わらないよう、自動では更新せず、ボタンを押したときだけ更新する。

import wx

import globalVars
import views.ViewCreator
from views import programDataCollector
from views.baseDialog import *

_FAILED_OUTCOMES = (programDataCollector.OUTCOME_ABORTED, programDataCollector.OUTCOME_PARTIAL)


def describe_state(status):
	"""現在の状態の説明"""
	if status is None:
		return _("番組検索用のデータを読み込めないため、取得状況を表示できません。RADARを再起動してください")
	if status["weekly_active"] and status["backfill_active"]:
		return _("前後1週間と、過去30日間の番組情報を取得しています")
	if status["weekly_active"]:
		return _("前後1週間の番組情報を取得しています")
	if status["backfill_active"]:
		return _("過去30日間の番組情報を取得しています")
	if not status["weekly_total"]:
		return _("放送局の一覧がまだ取得できていないため、番組情報を取得できません")
	if status["weekly_done"] < status["weekly_total"]:
		if status["retry_at"]:
			return _("通信エラーのため一部を取得できませんでした。再試行を待っています")
		if status["weekly_outcome"] in _FAILED_OUTCOMES:
			return _("通信エラーのため一部を取得できませんでした。次回起動時に続きを取得します")
		if not status["weekly_done"] and status["last_updated_at"]:
			return _("今日の分にまだ更新していません。番組検索の[データ更新]ボタンで更新できます")
		return _("まだ取得していない番組情報があります。次回起動時に続きを取得します")
	if status["timefree30"] and status["backfill_done"] < status["backfill_total"]:
		if status["backfill_retry_at"]:
			return _("通信エラーのため過去30日間の番組情報の一部を取得できませんでした。再試行を待っています")
		if status["backfill_outcome"] in _FAILED_OUTCOMES:
			return _("通信エラーのため過去30日間の番組情報の一部を取得できませんでした。次回起動時に続きを取得します")
		return _("過去30日間の番組情報に、まだ取得していない分があります。次回起動時に続きを取得します")
	return _("取得が完了しています")


def build_status_rows(status):
	"""表示する (項目, 内容) の一覧を作る"""
	rows = [(_("現在の状態"), describe_state(status))]
	if status is None:
		return rows
	if status["weekly_total"]:
		rows.append((
			_("前後1週間の番組情報"),
			_("%(total)d局中 %(done)d局 取得済み") % {"total": status["weekly_total"], "done": status["weekly_done"]},
		))
	if status["backfill_total"]:
		rows.append((
			_("過去30日間の番組情報"),
			_("%(total)d件中 %(done)d件 取得済み、%(percent)dパーセント") % {
				"total": status["backfill_total"],
				"done": status["backfill_done"],
				# 残りがあるうちに100と表示しないよう、切り捨てる
				"percent": status["backfill_done"] * 100 // status["backfill_total"],
			},
		))
	updated_at = status["last_updated_at"]
	rows.append((
		_("最終更新日時"),
		updated_at.strftime("%Y/%m/%d %H:%M") if updated_at else _("まだ完了していません"),
	))
	if status["retry_at"] and status["weekly_done"] < status["weekly_total"]:
		rows.append((_("前後1週間の次の再試行の予定"), status["retry_at"].strftime("%H:%M")))
	if status["backfill_retry_at"] and status["backfill_done"] < status["backfill_total"]:
		rows.append((_("過去30日間の次の再試行の予定"), status["backfill_retry_at"].strftime("%H:%M")))
	return rows


class Dialog(BaseDialog):
	def __init__(self):
		super().__init__("programDataStatusDialog")

	def Initialize(self):
		self.log.debug("created")
		super().Initialize(self.app.hMainView.hFrame, _("番組データの取得状況"))
		self.InstallControls()
		return True

	def InstallControls(self):
		"""いろんなwidgetを設置する。"""
		self.creator = views.ViewCreator.ViewCreator(self.viewMode, self.panel, self.sizer, wx.VERTICAL, 20, style=wx.ALL | wx.EXPAND, margin=20)
		self.lst, _label = self.creator.listCtrl(_("取得状況"), size=(800, 200), sizerFlag=wx.ALL | wx.EXPAND)
		self.lst.InsertColumn(0, _("項目"), width=220)
		self.lst.InsertColumn(1, _("内容"), width=560)

		self.creator = views.ViewCreator.ViewCreator(self.viewMode, self.panel, self.sizer, wx.HORIZONTAL, 20, style=wx.ALIGN_RIGHT)
		self.bRefresh = self.creator.button(_("最新の状態に更新(&R)"), self.refresh)
		self.bClose = self.creator.closebutton(_("閉じる"))
		self.bClose.SetDefault()
		self.update_view()
		self.lst.SetFocus()

	def update_view(self):
		"""取得状況を表示し直し、現在の状態の説明を返す"""
		controller = getattr(globalVars.app.hMainView, "program_cache_controller", None)
		rows = build_status_rows(controller.get_collection_status() if controller else None)
		focused = self.lst.GetFocusedItem()
		self.lst.DeleteAllItems()
		for row, (name, value) in enumerate(rows):
			self.lst.InsertItem(row, name)
			self.lst.SetItem(row, 1, value)
		index = min(max(focused, 0), len(rows) - 1)
		self.lst.Focus(index)
		self.lst.Select(index)
		return rows[0][1]

	def refresh(self, event):
		state = self.update_view()
		self.app.say(_("更新しました。%(state)s") % {"state": state}, interrupt=True)
