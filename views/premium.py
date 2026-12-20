# -*- coding: utf-8 -*-
# radiko プレミアム（エリアフリー）会員セッション管理

import base64
import datetime
import threading
from logging import getLogger

import requests
import constants

LOGIN_URL = "https://radiko.jp/v4/api/member/login"
LOGOUT_URL = "https://radiko.jp/v4/api/member/logout"
# radiko の Web サイトが使うログイン状態の確認 API。Cookie の radiko_session を検証する
LOGIN_CHECK_URL = "https://radiko.jp/ap/member/webapi/v2/member/login/check"
# ブラウザでログインするときに開くページ
WEB_LOGIN_URL = "https://radiko.jp/member/login"

# ログイン方法
METHOD_PASSWORD = "password"
METHOD_BROWSER = "browser"

CONFIG_SECTION = "premium"

# 契約プラン。ログインの応答の privileges（"1": エリアフリー、"2": タイムフリー30）から判定する
PLAN_FREE = "free"
PLAN_AREAFREE = "areafree"
PLAN_TIMEFREE30 = "timefree30"
PLAN_DOUBLE = "double"
PRIVILEGE_AREAFREE = "1"
PRIVILEGE_TIMEFREE30 = "2"

# 聴き逃し（タイムフリー）で聴ける期間（日）。放送日（朝5時区切り）単位で数える
TIMEFREE_DAYS = 7
TIMEFREE30_DAYS = 30


class PremiumAuthError(Exception):
    """ログイン失敗。kind で原因を区別する"""
    INVALID_CREDENTIALS = "invalid_credentials"
    NOT_AREAFREE = "not_areafree"
    NETWORK = "network"
    # Cloudflare 等のボット対策で弾かれた。認証情報の誤りとは区別する
    BLOCKED = "blocked"
    # ブラウザでログインしたセッションの期限が切れた（自動では再ログインできない）
    SESSION_EXPIRED = "session_expired"

    def __init__(self, kind, message="", plan=None):
        super().__init__(message or kind)
        self.kind = kind
        # NOT_AREAFREE のとき、判明した契約プラン（PLAN_*）。説明の文言を変えるために使う
        self.plan = plan


def _is_bot_challenge(response):
    """Cloudflare のチャレンジ・ブロック応答かどうか

    API は本来 JSON を返すため、Cloudflare の印が付いた HTML 応答はブロックとみなす。
    radiko 自体が Cloudflare 経由の場合に備え、Server ヘッダーだけでは判定しない。
    """
    headers = response.headers
    if headers.get("cf-mitigated"):
        return True
    is_html = "text/html" in headers.get("Content-Type", "").lower()
    from_cloudflare = "cloudflare" in headers.get("Server", "").lower() or "cf-ray" in headers
    return is_html and from_cloudflare


def is_areafree_flag(value):
    return str(value).strip().lower() in ("1", "true")


def parse_plan_flags(data):
    """ログイン・ログイン確認 API の応答から (エリアフリー, タイムフリー30) の契約状況を返す

    privileges（["1", "2"] のような配列）があればそれを使い、なければ areafree・timefreeplus を見る。
    privileges がなくても areafree が 1 ならエリアフリーとみなす（従来どおりの判定）。
    """
    data = data or {}
    privileges = data.get("privileges")
    if isinstance(privileges, (list, tuple)):
        values = {str(v).strip() for v in privileges}
    elif isinstance(privileges, str) and privileges.strip():
        values = {v.strip() for v in privileges.split(",")}
    else:
        values = set()
    areafree = PRIVILEGE_AREAFREE in values or is_areafree_flag(data.get("areafree"))
    timefree30 = PRIVILEGE_TIMEFREE30 in values or is_areafree_flag(data.get("timefreeplus"))
    return areafree, timefree30


def plan_from_flags(areafree, timefree30):
    if areafree and timefree30:
        return PLAN_DOUBLE
    if areafree:
        return PLAN_AREAFREE
    if timefree30:
        return PLAN_TIMEFREE30
    return PLAN_FREE


def describe_plan(plan):
    """契約プランの表示名"""
    if plan == PLAN_DOUBLE:
        return _("ダブルプラン（エリアフリー＋タイムフリー30）")
    if plan == PLAN_AREAFREE:
        return _("エリアフリープラン")
    if plan == PLAN_TIMEFREE30:
        return _("タイムフリー30プラン")
    return _("無料会員（有料プランの契約なし）")


class PremiumSession:
    """プロセス全体で共有するプレミアム会員セッション。

    ProgramManager はアプリ内の各所で個別に生成されるため、
    セッションはこのシングルトンに保持して auth2 から参照する。
    """

    def __init__(self):
        self.log = getLogger("%s.%s" % (constants.LOG_PREFIX, "PremiumSession"))
        self._lock = threading.Lock()
        self._radiko_session = None
        self._areafree = False
        self._timefree30 = False
        # 契約状況をサーバーで確認できたか（ブラウザのセッションをボット対策で検証できなかったときは False）
        self._plan_verified = False
        self._plan_checked_at = None
        self._logged_in_at = None
        self._mail = None
        self._password = None
        # ログアウトのたびに進める。ログアウト前に始まった再ログインの結果を捨てるために使う
        self._generation = 0
        # ユーザー操作以外（再ログイン失敗）でセッションが無効化されたときに呼ぶコールバック。
        # 認証処理のスレッドから呼ばれるため、UI 操作は呼び出し側で UI スレッドへ回すこと
        self._invalidated_listeners = []

    def add_invalidated_listener(self, listener):
        """listener(error) をセッションが無効化されたときに呼ぶよう登録する

        error は無効化の原因の PremiumAuthError（不明なら None）。
        """
        with self._lock:
            self._invalidated_listeners.append(listener)

    def _notify_invalidated(self, error):
        with self._lock:
            listeners = list(self._invalidated_listeners)
        for listener in listeners:
            try:
                listener(error)
            except Exception as e:
                self.log.warning("premium invalidated listener failed: %s", e)

    def login(self, mail, password, _generation=None, _logout_old=True):
        """ログインしてエリアフリー契約を検証する。失敗時は PremiumAuthError

        _generation を渡した場合、その間にログアウトされていたら結果を破棄して False を返す。
        """
        try:
            response = requests.post(
                LOGIN_URL,
                data={"mail": mail, "pass": password},
                headers={"User-Agent": constants.BROWSER_USER_AGENT},
                timeout=15,
            )
        except requests.RequestException as e:
            self.log.warning("premium login request failed: %s", e)
            raise PremiumAuthError(PremiumAuthError.NETWORK, str(e))

        # 403 等をそのまま認証情報の誤りとして扱わないよう、ステータスより先に判定する
        if _is_bot_challenge(response):
            self.log.warning(
                "premium login blocked by bot protection: status=%s, cf-mitigated=%s, cf-ray=%s",
                response.status_code,
                response.headers.get("cf-mitigated"),
                response.headers.get("cf-ray"),
            )
            raise PremiumAuthError(PremiumAuthError.BLOCKED, "HTTP %s" % response.status_code)
        if response.status_code in (400, 401, 403):
            self.log.info("premium login rejected: status=%s", response.status_code)
            raise PremiumAuthError(PremiumAuthError.INVALID_CREDENTIALS)
        if not response.ok:
            self.log.warning("premium login failed: status=%s", response.status_code)
            raise PremiumAuthError(PremiumAuthError.NETWORK, "HTTP %s" % response.status_code)

        try:
            data = response.json()
        except ValueError:
            self.log.warning("premium login response is not json")
            raise PremiumAuthError(PremiumAuthError.NETWORK, "invalid response")

        radiko_session = str(data.get("radiko_session") or "").strip()
        areafree, timefree30 = parse_plan_flags(data)
        if not radiko_session:
            raise PremiumAuthError(PremiumAuthError.INVALID_CREDENTIALS)
        self.log.info(
            "premium login response: areafree=%s, timefree30=%s, privileges=%s",
            areafree, timefree30, data.get("privileges"),
        )
        if not areafree:
            # 無料会員/タイムフリー30のみ等。セッションは使わないので破棄する
            self.log.info("premium login succeeded but areafree is not enabled")
            self._post_logout(radiko_session)
            raise PremiumAuthError(PremiumAuthError.NOT_AREAFREE, plan=plan_from_flags(areafree, timefree30))

        if not self._store(radiko_session, mail, password, _generation, _logout_old,
                           timefree30=timefree30, plan_verified=True):
            return False
        self.log.info("premium login succeeded (plan=%s)", plan_from_flags(areafree, timefree30))
        return True

    def login_with_session(self, radiko_session, assume_areafree=False):
        """ブラウザでログイン済みの radiko_session を検証して使う。失敗時は PremiumAuthError

        assume_areafree が True のとき、検証がボット対策で拒否されたら
        エリアフリーが有効なセッションとみなして受け入れる（期限切れは再生時に検出する）。
        """
        timefree30 = False
        verified = False
        try:
            _areafree, timefree30 = self.check_session(radiko_session)
            verified = True
        except PremiumAuthError as e:
            if e.kind == PremiumAuthError.NOT_AREAFREE:
                # 使わないセッションは破棄する。ブラウザに残ったままだと次回も同じアカウントになってしまう
                self._post_logout(radiko_session)
            if not (assume_areafree and e.kind == PremiumAuthError.BLOCKED):
                raise
            # 契約状況は確かめられないため、タイムフリー30は使えないものとして扱う（アカウント情報から確認し直せる）
            self.log.warning("premium session check was blocked; accepting the session without verification")
        self._store(radiko_session, None, None, timefree30=timefree30, plan_verified=verified)
        self.log.info("premium login with browser session succeeded (timefree30=%s, verified=%s)", timefree30, verified)
        return True

    def check_session(self, radiko_session):
        """radiko_session がログイン中かつエリアフリー有効か確かめる。そうでなければ PremiumAuthError

        有効なら (エリアフリー, タイムフリー30) の契約状況を返す。
        """
        try:
            response = requests.get(
                LOGIN_CHECK_URL,
                cookies={"radiko_session": radiko_session},
                headers={"User-Agent": constants.BROWSER_USER_AGENT},
                timeout=15,
            )
        except requests.RequestException as e:
            self.log.warning("premium session check request failed: %s", e)
            raise PremiumAuthError(PremiumAuthError.NETWORK, str(e))

        if _is_bot_challenge(response):
            self.log.warning(
                "premium session check blocked by bot protection: status=%s, cf-mitigated=%s, cf-ray=%s",
                response.status_code,
                response.headers.get("cf-mitigated"),
                response.headers.get("cf-ray"),
            )
            raise PremiumAuthError(PremiumAuthError.BLOCKED, "HTTP %s" % response.status_code)
        if response.status_code in (400, 401, 403):
            # 未ログイン・期限切れのセッションには 400 (session error) が返る
            self.log.info("premium session is not logged in: status=%s", response.status_code)
            raise PremiumAuthError(PremiumAuthError.SESSION_EXPIRED)
        if not response.ok:
            self.log.warning("premium session check failed: status=%s", response.status_code)
            raise PremiumAuthError(PremiumAuthError.NETWORK, "HTTP %s" % response.status_code)
        try:
            data = response.json()
        except ValueError:
            self.log.warning("premium session check response is not json")
            raise PremiumAuthError(PremiumAuthError.NETWORK, "invalid response")
        if str(data.get("status")) != "200":
            self.log.info("premium session is not logged in: status=%s", data.get("status"))
            raise PremiumAuthError(PremiumAuthError.SESSION_EXPIRED)
        areafree, timefree30 = parse_plan_flags(data)
        self.log.info("premium session check: areafree=%s, timefree30=%s", areafree, timefree30)
        if not areafree:
            self.log.info("premium session is valid but areafree is not enabled")
            raise PremiumAuthError(PremiumAuthError.NOT_AREAFREE, plan=plan_from_flags(areafree, timefree30))
        return areafree, timefree30

    def refresh_plan(self):
        """ログイン中のセッションの契約状況をサーバーに問い合わせ直す。失敗時は PremiumAuthError

        radiko のサイトでプランを変更したとき、ログインし直さずに反映するために使う。
        エリアフリーが無効になっていた・セッションが切れていた場合は、セッションを無効化して送出する。
        戻り値は契約プラン（PLAN_*）。
        """
        with self._lock:
            radiko_session = self._radiko_session
            generation = self._generation
        if not radiko_session:
            raise PremiumAuthError(PremiumAuthError.SESSION_EXPIRED)
        try:
            areafree, timefree30 = self.check_session(radiko_session)
        except PremiumAuthError as e:
            if e.kind in (PremiumAuthError.NOT_AREAFREE, PremiumAuthError.SESSION_EXPIRED):
                self.invalidate(generation, e)
            raise
        with self._lock:
            if generation != self._generation:
                # 確認中にログアウトされた
                raise PremiumAuthError(PremiumAuthError.SESSION_EXPIRED)
            changed = self._timefree30 != timefree30
            self._timefree30 = timefree30
            self._plan_verified = True
            self._plan_checked_at = datetime.datetime.now()
        if changed:
            self.log.info("premium plan changed: timefree30=%s", timefree30)
        return plan_from_flags(areafree, timefree30)

    def _store(self, radiko_session, mail, password, _generation=None, _logout_old=True,
               timefree30=False, plan_verified=True):
        """ログイン結果を保持する。途中でログアウトされていたら破棄して False"""
        with self._lock:
            if _generation is not None and _generation != self._generation:
                discarded = True
            else:
                discarded = False
                old_session = self._radiko_session
                now = datetime.datetime.now()
                # 再ログイン（セッションの更新）ではログインした日時を変えない
                if old_session is None or self._logged_in_at is None:
                    self._logged_in_at = now
                self._radiko_session = radiko_session
                self._areafree = True
                self._timefree30 = bool(timefree30)
                self._plan_verified = bool(plan_verified)
                self._plan_checked_at = now if plan_verified else None
                self._mail = mail
                self._password = password
        if discarded:
            # 再ログイン中にユーザーがログアウトした。復活させずに破棄する
            self.log.info("premium relogin result discarded (logged out meanwhile)")
            self._post_logout(radiko_session)
            return False
        if _logout_old and old_session and old_session != radiko_session:
            self._post_logout(old_session)
        return True

    def relogin(self):
        """保持している認証情報で再ログインする。成功すれば True

        ブラウザでログインしたセッションは認証情報がないため、再ログインせずにセッションがまだ有効か確かめる。
        期限が切れていれば無効化し、利用者に再度ログインしてもらう。
        """
        with self._lock:
            mail, password = self._mail, self._password
            radiko_session = self._radiko_session
            generation = self._generation
        if (not mail or not password) and not radiko_session:
            return False
        try:
            if not mail or not password:
                _areafree, timefree30 = self.check_session(radiko_session)
                with self._lock:
                    if generation == self._generation:
                        self._timefree30 = timefree30
                        self._plan_verified = True
                        self._plan_checked_at = datetime.datetime.now()
                self.log.info("premium browser session is still valid")
                return True
            # 旧セッションはサーバーへログアウトしない。
            # 再生中・録音中のトークンに影響しないよう、期限切れに任せる
            return self.login(mail, password, _generation=generation, _logout_old=False)
        except PremiumAuthError as e:
            self.log.warning("premium relogin failed: %s", e.kind)
            # 通信障害・ブロックは一時的な可能性があるため、セッションと認証情報を残しておく
            if e.kind not in (PremiumAuthError.NETWORK, PremiumAuthError.BLOCKED):
                self.invalidate(generation, e)
            return False

    def logout(self, keep_browser_session=False):
        """ログアウトする

        keep_browser_session が True のとき、ブラウザでログインしたセッションはサーバーへログアウトしない。
        アプリ終了時に使う（保存したセッションを次回起動時の自動ログインに使うため）。
        """
        with self._lock:
            radiko_session = self._radiko_session
            is_browser_session = not self._mail or not self._password
            self._radiko_session = None
            self._areafree = False
            self._timefree30 = False
            self._plan_verified = False
            self._plan_checked_at = None
            self._logged_in_at = None
            self._mail = None
            self._password = None
            self._generation += 1
        if not radiko_session:
            return
        if keep_browser_session and is_browser_session:
            self.log.info("premium session released (browser session kept on server)")
            return
        self._post_logout(radiko_session)
        self.log.info("premium logout")

    def invalidate(self, _generation=None, error=None):
        """セッションを無効化する（サーバーへのログアウトは行わない）"""
        with self._lock:
            if _generation is not None and _generation != self._generation:
                return
            was_areafree = bool(self._radiko_session) and self._areafree
            self._radiko_session = None
            self._areafree = False
            self._timefree30 = False
            self._plan_verified = False
            self._plan_checked_at = None
            self._logged_in_at = None
        if was_areafree:
            self.log.warning("premium session invalidated")
            self._notify_invalidated(error)

    def get_session(self):
        with self._lock:
            return self._radiko_session

    def is_areafree(self):
        with self._lock:
            return bool(self._radiko_session) and self._areafree

    def has_timefree30(self):
        """タイムフリー30（過去30日間の聴き逃し）が使えるか。ログイン中かつ契約が確認できたときだけ True"""
        with self._lock:
            return bool(self._radiko_session) and self._areafree and self._timefree30

    def get_plan(self):
        """ログイン中の契約プラン（PLAN_*）。ログインしていなければ None"""
        with self._lock:
            if not (self._radiko_session and self._areafree):
                return None
            return plan_from_flags(True, self._timefree30)

    def get_account_info(self):
        """アカウント情報ダイアログに表示する情報（セッション・パスワードは含めない）"""
        with self._lock:
            logged_in = bool(self._radiko_session) and self._areafree
            if not logged_in:
                return {"logged_in": False}
            return {
                "logged_in": True,
                "method": METHOD_PASSWORD if self._mail and self._password else METHOD_BROWSER,
                "mail": self._mail,
                "plan": plan_from_flags(True, self._timefree30),
                "timefree30": self._timefree30,
                "plan_verified": self._plan_verified,
                "plan_checked_at": self._plan_checked_at,
                "logged_in_at": self._logged_in_at,
            }

    def get_timefree_days(self):
        """聴き逃し（タイムフリー）で聴ける日数"""
        return TIMEFREE30_DAYS if self.has_timefree30() else TIMEFREE_DAYS

    def _post_logout(self, radiko_session):
        try:
            requests.post(
                LOGOUT_URL,
                data={"radiko_session": radiko_session},
                headers={"User-Agent": constants.BROWSER_USER_AGENT},
                timeout=10,
            )
        except requests.RequestException as e:
            self.log.debug("premium logout request failed: %s", e)


session = PremiumSession()


def _protect(text):
    """DPAPI で現在の Windows ユーザーに紐づけて暗号化する"""
    import win32crypt
    blob = win32crypt.CryptProtectData(text.encode("utf-8"), None, None, None, None, 0)
    return base64.b64encode(blob).decode("ascii")


def _unprotect(text):
    import win32crypt
    blob = base64.b64decode(text.encode("ascii"))
    return win32crypt.CryptUnprotectData(blob, None, None, None, 0)[1].decode("utf-8")


def save_credentials(config, mail, password):
    config[CONFIG_SECTION]["method"] = METHOD_PASSWORD
    config[CONFIG_SECTION]["mail"] = mail
    config[CONFIG_SECTION]["password"] = _protect(password)
    config[CONFIG_SECTION]["session"] = ""
    config[CONFIG_SECTION]["autoLogin"] = True


def save_browser_session(config, radiko_session):
    """ブラウザでログインしたセッションを保存する（パスワードは保持しない）"""
    config[CONFIG_SECTION]["method"] = METHOD_BROWSER
    config[CONFIG_SECTION]["password"] = ""
    config[CONFIG_SECTION]["session"] = _protect(radiko_session)
    config[CONFIG_SECTION]["autoLogin"] = True


def clear_credentials(config):
    config[CONFIG_SECTION]["mail"] = ""
    config[CONFIG_SECTION]["password"] = ""
    config[CONFIG_SECTION]["session"] = ""
    config[CONFIG_SECTION]["autoLogin"] = False


def clear_saved_session(config):
    """使えなくなった保存済みセッションを削除する（ログイン方法とメールアドレスは残す）"""
    config[CONFIG_SECTION]["session"] = ""
    config[CONFIG_SECTION]["autoLogin"] = False


def get_saved_method(config):
    """前回のログイン方法を返す"""
    if config[CONFIG_SECTION]["method"] == METHOD_BROWSER:
        return METHOD_BROWSER
    return METHOD_PASSWORD


def _load_protected(config, key):
    encrypted = config[CONFIG_SECTION][key]
    if not encrypted:
        return None
    try:
        return _unprotect(encrypted)
    except Exception as e:
        getLogger("%s.%s" % (constants.LOG_PREFIX, "PremiumSession")).warning(
            "failed to decrypt saved premium %s: %s", key, e
        )
        return None


def load_credentials(config):
    """保存済みの (mail, password) を返す。なければ None"""
    if not config.getboolean(CONFIG_SECTION, "autoLogin", False):
        return None
    if get_saved_method(config) != METHOD_PASSWORD:
        return None
    mail = config[CONFIG_SECTION]["mail"]
    if not mail:
        return None
    password = _load_protected(config, "password")
    if not password:
        return None
    return mail, password


def load_browser_session(config):
    """保存済みのブラウザログインのセッションを返す。なければ None"""
    if not config.getboolean(CONFIG_SECTION, "autoLogin", False):
        return None
    if get_saved_method(config) != METHOD_BROWSER:
        return None
    return _load_protected(config, "session")


def auto_login(config):
    """保存済み認証情報またはセッションで自動ログインする。

    保存されていなければ False。ログインに失敗した場合は PremiumAuthError を送出する
    （ユーザーに知らせないと、保存済みの認証情報で毎回黙って失敗し続けるため）。
    """
    log = getLogger("%s.%s" % (constants.LOG_PREFIX, "PremiumSession"))
    radiko_session = load_browser_session(config)
    if radiko_session:
        try:
            return session.login_with_session(radiko_session, assume_areafree=True)
        except PremiumAuthError as e:
            log.warning("premium auto login with browser session failed: %s", e.kind)
            if e.kind in (PremiumAuthError.SESSION_EXPIRED, PremiumAuthError.NOT_AREAFREE):
                # 使えないセッションで毎回失敗しないよう削除する
                clear_saved_session(config)
                config.write()
            raise

    credentials = load_credentials(config)
    if not credentials:
        return False
    try:
        return session.login(*credentials)
    except PremiumAuthError as e:
        log.warning("premium auto login failed: %s", e.kind)
        raise


def describe_auth_error(error):
    """PremiumAuthError をユーザー向けの説明に変換する"""
    if error.kind == PremiumAuthError.NOT_AREAFREE:
        if error.plan == PLAN_TIMEFREE30:
            return _("ログインには成功しましたが、このアカウントの契約はタイムフリー30プランのみで、エリアフリーが有効になっていません。\nradarでradikoプレミアムにログインして使うには、エリアフリープラン、またはダブルプラン（エリアフリー＋タイムフリー30）の契約が必要です。\nログインしなくても、お住まいのエリアの放送局と、過去7日間の聴き逃しは利用できます。")
        if error.plan == PLAN_FREE:
            return _("ログインには成功しましたが、このアカウントは有料プランを契約していないため、エリアフリーが有効になっていません。\nradarでradikoプレミアムにログインして使うには、エリアフリープラン、またはダブルプラン（エリアフリー＋タイムフリー30）の契約が必要です。\nプランの契約・変更は、radikoのウェブサイトで行ってください。")
        return _("ログインには成功しましたが、このアカウントではエリアフリーが有効になっていません。\nエリアフリープランの契約状況をご確認ください。")
    if error.kind == PremiumAuthError.INVALID_CREDENTIALS:
        return _("ログインに失敗しました。メールアドレスとパスワードをご確認ください。")
    if error.kind == PremiumAuthError.SESSION_EXPIRED:
        return _("セッションが切れました。再度ログインを行ってください。")
    if error.kind == PremiumAuthError.BLOCKED:
        return _("radikoへのログインが、サーバー側の不正アクセス対策によって拒否されました。\nメールアドレスやパスワードの誤りではありません。\n時間をおいて再度お試しいただくか、ブラウザでのログインをお試しください。")
    return _("radikoへの接続に失敗しました。インターネットの接続状況をご確認ください。")


class TimefreeUnavailable(Exception):
    """番組を聴き逃し（タイムフリー）で再生・録音できない。message は利用者向けの説明"""
    # 配信期間（ダブルプランでも30日）を過ぎた
    EXPIRED = "expired"
    # 8〜30日前の番組で、タイムフリー30を使えない
    NEEDS_TIMEFREE30 = "needs_timefree30"
    # 権利の都合などで、聴き逃しで配信されていない番組
    NOT_PROVIDED = "not_provided"

    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind
        self.message = message


# 番組表の XML で、聴き逃しで配信しない番組に付く値
TIMEFREE_NG_VALUE = "2"


def broadcast_date(dt):
    """日時が属する放送日（朝5時区切り）"""
    return (dt - datetime.timedelta(hours=5)).date()


def timefree_age_days(start_dt, now=None):
    """番組の放送日が、今日の放送日の何日前か（今日の番組は 0）"""
    now = now or datetime.datetime.now()
    return (broadcast_date(now) - broadcast_date(start_dt)).days


def is_timefree30_program(start_dt, now=None):
    """タイムフリー30でないと聴けない（8〜30日前の）番組か"""
    age = timefree_age_days(start_dt, now)
    return TIMEFREE_DAYS < age <= TIMEFREE30_DAYS


def _timefree_ng(ng_flags, age, in_area):
    """番組表の ts_in_ng / tsplus_in_ng などから、聴き逃しで配信されていないか判定する"""
    if not ng_flags:
        return False
    suffix = "_in_ng" if in_area else "_out_ng"
    keys = ["ts" + suffix]
    if age > TIMEFREE_DAYS:
        keys.append("tsplus" + suffix)
    return any(str(ng_flags.get(key) or "").strip() == TIMEFREE_NG_VALUE for key in keys)


def check_timefree_available(start_dt, now=None, ng_flags=None, in_area=True):
    """放送済みの番組を聴き逃しで再生・録音できるか確かめる。できなければ TimefreeUnavailable

    ng_flags は番組表の XML の ts_in_ng・tsplus_in_ng・ts_out_ng・tsplus_out_ng（分かる場合だけ）。
    in_area は放送局がお住まいのエリア内か（エリアフリーで聴く局なら False）。
    """
    age = timefree_age_days(start_dt, now)
    if age > TIMEFREE30_DAYS:
        raise TimefreeUnavailable(
            TimefreeUnavailable.EXPIRED,
            _("この番組は、聴き逃し（タイムフリー）の配信期間を過ぎています。\n聴き逃しで聴けるのは、ダブルプランでは過去30日間、それ以外では過去7日間に放送された番組です。"),
        )
    if age > TIMEFREE_DAYS and not session.has_timefree30():
        raise TimefreeUnavailable(TimefreeUnavailable.NEEDS_TIMEFREE30, describe_timefree30_required())
    if _timefree_ng(ng_flags, age, in_area):
        raise TimefreeUnavailable(
            TimefreeUnavailable.NOT_PROVIDED,
            _("この番組は、権利の都合などにより聴き逃し（タイムフリー）では配信されていません。"),
        )


def describe_timefree30_required():
    """8日以上前の番組を聴こうとしたが、タイムフリー30が使えないときの説明"""
    head = _("この番組は8日以上前に放送されたため、聴き逃しで聴くにはタイムフリー30の契約が必要です。")
    info = session.get_account_info()
    if not info.get("logged_in"):
        return head + "\n" + _("過去8日〜30日前の番組を聴き逃しで再生・録音するには、ダブルプラン（エリアフリー＋タイムフリー30）を契約したアカウントで、[オプション]→[radikoプレミアムにログイン]からログインしてください。")
    if not info.get("plan_verified"):
        return head + "\n" + _("ログイン中のアカウントの契約状況を確認できていません。[オプション]→[radikoアカウント情報]の[契約状況を再確認]を押してから、もう一度お試しください。")
    return head + "\n" + (
        _("ログイン中のアカウントの契約は「%(plan)s」で、聴き逃しで聴けるのは過去7日間の番組です。") % {"plan": describe_plan(info.get("plan"))}
    ) + "\n" + _("radikoのウェブサイトでダブルプランに変更した場合は、[オプション]→[radikoアカウント情報]の[契約状況を再確認]を押してください。")


def describe_timefree30_failure():
    """8〜30日前の番組の再生・録音に失敗したときに添える説明"""
    return _("8日以上前の番組は、タイムフリー30の契約がないと再生・録音できません。radikoのウェブサイトでプランを変更・解約した場合は、[オプション]→[radikoアカウント情報]の[契約状況を再確認]を押すか、ログインし直してください。")
