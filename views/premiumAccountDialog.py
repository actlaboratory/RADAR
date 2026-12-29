# -*- coding: utf-8 -*-
# radiko アカウント情報ダイアログ
#
# ログイン状態・契約プラン・聴き逃しで聴ける期間を表示する。
# radiko のウェブサイトでプランを変更したときに、ログインし直さずに最新の情報に更新できる。

import threading

import wx

import globalVars
import simpleDialog
import views.ViewCreator
from views.baseDialog import *
from views import premium


def _format_datetime(value):
	if not value:
		return _("不明")
	return value.strftime("%Y/%m/%d %H:%M")


def build_account_rows(info, auto_login):
	"""表示する (項目, 内容) の一覧を作る"""
	rows = []
	if not info.get("logged_in"):
		rows.append((_("ログイン状態"), _("ログインしていません")))
		rows.append((_("エリアフリー"), _("利用できません（お住まいのエリアの放送局のみ聴取できます）")))
		rows.append((_("聴き逃しで聴ける期間"), _("過去7日間")))
		return rows

	rows.append((_("ログイン状態"), _("ログイン中")))
	if info.get("mail"):
		rows.append((_("メールアドレス"), info["mail"]))
	if info.get("plan_verified"):
		rows.append((_("契約プラン"), premium.describe_plan(info.get("plan"))))
	else:
		rows.append((_("契約プラン"), _("確認できませんでした（エリアフリーとして利用中）")))
	rows.append((_("エリアフリー"), _("利用できます（全国の放送局を聴取できます）")))
	if info.get("timefree30"):
		rows.append((_("聴き逃しで聴ける期間"), _("過去30日間（タイムフリー30）")))
	else:
		rows.append((_("聴き逃しで聴ける期間"), _("過去7日間")))
	rows.append((_("起動時の自動ログイン"), _("有効") if auto_login else _("無効")))
	rows.append((_("ログインした日時"), _format_datetime(info.get("logged_in_at"))))
	rows.append((_("最終更新日時"), _format_datetime(info.get("plan_checked_at"))))
	return rows


class Dialog(BaseDialog):
	def __init__(self):
		super().__init__("premiumAccountDialog")
		# 最新の情報への更新の通信中は True
		self._refreshing = False
		# ダイアログを閉じたあと、ログイン・ログアウトを始めるか
		self.request_login_toggle = False

	def Initialize(self):
		self.log.debug("created")
		super().Initialize(self.app.hMainView.hFrame, _("radikoアカウント情報"))
		self.InstallControls()
		return True

	def InstallControls(self):
		"""いろんなwidgetを設置する。"""
		self.creator = views.ViewCreator.ViewCreator(self.viewMode, self.panel, self.sizer, wx.VERTICAL, 20, style=wx.ALL | wx.EXPAND, margin=20)
		self.lst, _label = self.creator.listCtrl(_("アカウント情報"), size=(640, 230), sizerFlag=wx.ALL | wx.EXPAND)
		self.lst.InsertColumn(0, _("項目"), width=200)
		self.lst.InsertColumn(1, _("内容"), width=480)
		self.creator.staticText(
			_("radikoのウェブサイトでプランを変更した場合は、\n[最新の情報に更新]を押すと反映されます。\n反映されない場合は、一度ログアウトしてから、\n再度ログインしてください。"),
			x=720,
			proportion=1,
			sizerFlag=wx.EXPAND|wx.ALL
		)

		self.creator = views.ViewCreator.ViewCreator(self.viewMode, self.panel, self.sizer, wx.HORIZONTAL, 20, style=wx.ALIGN_RIGHT)
		self.bRefresh = self.creator.button(_("最新の情報に更新(&R)"), self.refresh)
		self.bLogin = self.creator.button(self._login_button_label(), self.loginToggle)
		self.bClose = self.creator.closebutton(_("閉じる"))
		self.bClose.SetDefault()
		self.update_view()
		self.lst.SetFocus()

	def _login_button_label(self):
		if premium.session.is_areafree():
			return _("ログアウト(&L)")
		return _("ログイン(&L)...")

	def update_view(self):
		"""ログイン状態・契約状況を表示し直す"""
		config = globalVars.app.config
		info = premium.session.get_account_info()
		auto_login = config.getboolean(premium.CONFIG_SECTION, "autoLogin", False)
		focused = self.lst.GetFocusedItem()
		self.lst.DeleteAllItems()
		for row, (name, value) in enumerate(build_account_rows(info, auto_login)):
			self.lst.InsertItem(row, name)
			self.lst.SetItem(row, 1, value)
		count = self.lst.GetItemCount()
		if count:
			index = min(max(focused, 0), count - 1)
			self.lst.Focus(index)
			self.lst.Select(index)
		self.bRefresh.Enable(bool(info.get("logged_in")))
		self.bLogin.SetLabel(self._login_button_label())
		self.panel.Layout()

	def _is_alive(self):
		try:
			return bool(self.wnd) and self.wnd.IsModal()
		except RuntimeError:
			return False

	def refresh(self, event):
		if self._refreshing:
			self.app.say(_("更新しています"), interrupt=True)
			return
		if not premium.session.is_areafree():
			self.update_view()
			return
		# 通信には最大で十数秒かかるため、別スレッドで行い画面を止めない
		self._refreshing = True
		self.app.say(_("最新の情報に更新しています"), interrupt=True)
		before = premium.session.get_plan()
		threading.Thread(target=self._refresh_worker, args=(before,), name="PremiumPlanRefresh", daemon=True).start()

	def _refresh_worker(self, before):
		"""（別スレッド）契約状況を問い合わせ、結果を UI スレッドへ渡す"""
		try:
			plan = premium.session.refresh_plan()
			error = None
		except Exception as e:
			plan = None
			error = e
		wx.CallAfter(self._finish_refresh, before, plan, error)

	def _finish_refresh(self, before, plan, error):
		"""（UI スレッド）契約状況の確認の結果を反映する"""
		self._refreshing = False
		if not self._is_alive():
			return
		self.update_view()
		if error is None:
			message = _("最新の情報に更新しました。契約プラン: %(plan)s") % {"plan": premium.describe_plan(plan)}
			if before != plan:
				message += "\n" + describe_plan_change(plan)
				if plan == premium.PLAN_DOUBLE:
					# 番組検索でも過去30日間の番組を探せるよう、番組情報を取得する
					controller = getattr(globalVars.app.hMainView, "program_cache_controller", None)
					if controller:
						controller.schedule_timefree30_backfill()
				simpleDialog.dialog(_("契約状況"), message, self.wnd)
			else:
				self.app.say(message, interrupt=True)
			return
		if isinstance(error, premium.PremiumAuthError) and error.kind in (
			premium.PremiumAuthError.NOT_AREAFREE, premium.PremiumAuthError.SESSION_EXPIRED,
		):
			# セッションは無効化され、メイン画面がその旨を知らせて放送局一覧を作り直す
			return
		if isinstance(error, premium.PremiumAuthError):
			simpleDialog.errorDialog(_("最新の情報に更新できませんでした。") + "\n" + premium.describe_auth_error(error), self.wnd)
			return
		self.log.error(f"Unexpected error during premium plan refresh: {error!r}")
		simpleDialog.errorDialog(_("最新の情報に更新できませんでした。") + f"\n{error}", self.wnd)

	def loginToggle(self, event):
		if self._refreshing:
			self.app.say(_("更新しています"), interrupt=True)
			return
		# ログイン・ログアウトはメイン画面の処理で行う（ダイアログを閉じてから始める）
		self.request_login_toggle = True
		self.wnd.EndModal(wx.ID_OK)


def describe_plan_change(plan):
	"""契約プランが変わったときの説明"""
	if plan == premium.PLAN_DOUBLE:
		return _("タイムフリー30が有効になりました。過去30日間の番組を聴き逃しで再生・録音できます。\n番組表で過去30日間の日付を選ぶには、番組表を開き直してください。番組検索用の過去30日間の番組情報は、バックグラウンドで取得します。")
	return _("タイムフリー30が使えなくなりました。聴き逃しで再生・録音できるのは過去7日間の番組です。")
