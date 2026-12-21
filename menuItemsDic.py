
import re

def getValueString(ref_id):
	""" ナビキーとダイアログ文字列を消去した文字列を取り出し """
	dicVal = dic[ref_id]
	s = re.sub("\.\.\.$", "", dicVal)
	s = re.sub("\(&.\)$", "", s)
	return re.sub("&", "", s)

dic={
	"EXIT": _("終了(&X)"),
	"FILE_RELOAD":_("画面をリロード"),

	"FUNCTION_PLAY_PLAY":_("再生"),
	"FUNCTION_TIMEFREE_TOGGLE":_("聴き逃し配信の再生/停止"),
	"FUNCTION_PLAY_MUTE":_("ミュート"),
	"FUNCTION_VOLUME_UP":_("音量を上げる"),
	"FUNCTION_VOLUME_DOWN":_("音量を下げる"),
	"FUNCTION_OUTPUT_CHANGEDEVICE":_("出力先デバイスの変更"),

	"SHOW_PROGRAMLIST":_("番組表の表示"),
	"HIDE_PROGRAMINFO":_("番組情報を非表示(&H)"),
	"UPDATE_PROGRAMLIST":_("放送局の一覧を再描画"),
	"PROGRAM_SEARCH":_("番組検索(&F)")+"...",
	"PROGRAM_DATA_STATUS":_("番組データの取得状況(&S)")+"...",

	"RECORDING_IMMEDIATELY":_("今すぐ録音(&r)"),
	"RECORDING_SCHEDULE_MANAGE":_("スケジュール管理(&M)")+"...",
	"RECORDING_MANAGE":_("録音管理(&R)")+"...",
	"RECORDING_OPTION":_("録音品質の選択"),
	"RECORDING_MP3":_("MP3(&M)"),
	"RECORDING_WAV":_("WAV(&W)"),
	"RECORDING_M4A":_("M4A(&A)"),

	"OPTION_OPTION":_("設定(&O)")+"...",
	"OPTION_KEY_CONFIG":_("ショートカットキーの設定(&K)")+"...",
	"OPTION_STARTUP":_("Windows起動時の自動起動を有効化(&W)"),
	"OPTION_PREMIUM_LOGIN":_("radikoプレミアムにログイン(&L)")+"...",
	"OPTION_PREMIUM_ACCOUNT":_("radikoアカウント情報(&I)")+"...",

	"HELP_UPDATE":_("最新バージョンを確認(&U)")+"...",
	"HELP_VERSIONINFO":_("バージョン情報(&V)")+"...",

	"SHOW":_("表示(&S)"),
	"HIDE":_("最小化(&H)"),

}
