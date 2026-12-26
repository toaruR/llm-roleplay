"""家の中のスマホなど、この PC で許可した機器。

機器が許可を求めると番号を出し、同じ番号を PC の画面で確かめて許可する。
許可した機器には長い目印を渡し、こちらにはそのハッシュだけを残す。
"""

import hashlib
import ipaddress
import secrets
import socket
import threading
import time

WAIT = 300  # 許可を待つ秒数
MAX_WAITING = 5
KINDS = (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"), ("Macintosh", "Mac"))


class TooMany(Exception):
    pass


def home_address() -> str:
    """家のネットワークでの、この PC のアドレス。相手を決めるだけで、実際には何も送らない。"""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.0.2.1", 9))
        return probe.getsockname()[0]


def is_home(address: str) -> bool:
    """家の中だけで使われるアドレスか。インターネットから直接届くものや、全部のアドレスは使わせない。"""
    try:
        ip = ipaddress.IPv4Address(address)
    except ValueError:
        return False
    return any(ip in ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Devices:
    def __init__(self, store):
        self.store = store
        self._waiting: dict[str, dict] = {}  # 機器だけが知る文字列ごと
        self._lock = threading.Lock()

    def known(self, token: str) -> bool:
        return bool(token) and self.store.use_device(_hash(token))

    def _drop_old(self) -> None:
        for secret in [s for s, w in self._waiting.items() if time.time() - w["at"] > WAIT]:
            del self._waiting[secret]

    def ask(self, ip: str, agent: str) -> dict:
        """許可を求める。同じ機器から求め直したら、前の求めは消す。"""
        with self._lock:
            self._drop_old()
            for secret in [s for s, w in self._waiting.items() if w["ip"] == ip]:
                del self._waiting[secret]
            if len(self._waiting) >= MAX_WAITING:
                raise TooMany
            used = {w["code"] for w in self._waiting.values()}
            code = secrets.choice([c for c in (f"{n:04d}" for n in range(10000)) if c not in used])
            secret = secrets.token_urlsafe(32)
            # 機器が名乗った文字は、そのままでは見せない
            name = next((label for word, label in KINDS if word in agent), "その他の機器")
            self._waiting[secret] = {"code": code, "name": name, "ip": ip, "at": time.time(), "allowed": False}
            return {"secret": secret, "code": code}

    def waiting(self) -> list[dict]:
        with self._lock:
            self._drop_old()
            return [{k: w[k] for k in ("code", "name", "ip")} for w in self._waiting.values() if not w["allowed"]]

    def answer(self, code: str, allow: bool) -> bool:
        with self._lock:
            self._drop_old()
            for secret, w in self._waiting.items():
                if w["code"] == code and not w["allowed"]:
                    if allow:
                        w["allowed"] = True
                    else:
                        del self._waiting[secret]
                    return True
        return False

    def claim(self, secret: str) -> tuple[str, str]:
        """許可を待っている機器が様子を聞く。許可されていれば、目印を一度だけ渡す。"""
        with self._lock:
            self._drop_old()
            w = self._waiting.get(secret)
            if not w:
                return "gone", ""
            if not w["allowed"]:
                return "waiting", ""
            del self._waiting[secret]
        token = secrets.token_urlsafe(32)
        self.store.add_device(w["name"], _hash(token))
        return "allowed", token
